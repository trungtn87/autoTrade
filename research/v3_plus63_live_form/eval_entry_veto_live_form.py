"""Part 2: Evaluate live entry vetoes (D6 & NO_SUN) from main@55b05de on PLUS63_LIVE_FORM.

Hard rules:
- Calls the EXACT untouched functions from 55b05de:autotrade_v3/execution_guard/entry_veto.py
  (extracted via git archive into conversation scratch dir). Does NOT rewrite veto rules.
- Evaluates the 7 strategies covered by entry_veto.py on main@55b05de:
  - D6 (6): BTC-USDT/104, ETH-USDT/31007, ETH-USDT/31008, ETH-USDT/31009, ETH-USDT/31022, ETH-USDT/31030
  - NO_SUN (1): ETH-USDT/1
- Compares ON vs OFF on FULL/DEV/VAL/HOLD for STRESS and BASE (plus IDEAL for completeness).
- Computes portfolio (63 strategies):
  1. NO_VETO (0 filters)
  2. ALL_7_VETO (all 7 filters on)
  3. DEV_VAL_BETTER_ONLY (strictly better on BOTH DEV and VAL STRESS PnL — ZERO HOLD peeking!)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
SCRATCH_55B = Path(r"C:\Users\TCGamingCB\.gemini\antigravity\brain\76d8e0ec-7aff-47ff-a7b6-9748476e497c\scratch\main_55b05de")

# Insert 55b05de scratch FIRST so we import the exact untouched main@55b05de entry_veto.py
sys.path.insert(0, str(SCRATCH_55B))

import autotrade_v3.execution_guard.entry_veto as entry_veto  # noqa: E402

assert str(SCRATCH_55B).lower() in str(entry_veto.__file__).lower(), (
    f"Wrong entry_veto imported: {entry_veto.__file__}"
)

from autotrade_v3.execution_guard.entry_veto import (  # noqa: E402
    D6_STRATEGY_KEYS,
    NO_SUN_STRATEGY_KEYS,
    REASON_PEER_UNAVAILABLE,
    evaluate_entry_veto,
    peer_symbol_for,
)

CACHE_DIR = REPO_ROOT / "research" / "v3_plus49_opt_and_new_lab" / "cache"
OUT_DIR = REPO_ROOT / "research" / "v3_plus63_live_form"

DEV_START_MS = int(pd.Timestamp("2023-11-01T00:00:00Z").timestamp() * 1000)
VAL_START_MS = int(pd.Timestamp("2025-11-01T00:00:00Z").timestamp() * 1000)
HOLD_START_MS = int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000)
FULL_END_MS = int(pd.Timestamp("2026-11-01T00:00:00Z").timestamp() * 1000)
INITIAL_EQUITY_USD = 1000.0

PERIODS = ("FULL", "DEV", "VAL", "HOLD")
PROFILES = ("STRESS", "BASE", "IDEAL")

TARGET_7 = [
    ("BTC-USDT/104", "BTC C14", "D6"),
    ("ETH-USDT/31007", "ETH TV07", "D6"),
    ("ETH-USDT/31008", "ETH TV08", "D6"),
    ("ETH-USDT/31009", "ETH TV09", "D6"),
    ("ETH-USDT/31022", "ETH TV22", "D6"),
    ("ETH-USDT/31030", "ETH TV30", "D6"),
    ("ETH-USDT/1", "ETH C1", "NO_SUN"),
]
TARGET_KEYS = [x[0] for x in TARGET_7]


def _slice_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    if df is None or df.empty or period == "FULL":
        return df if df is not None else pd.DataFrame()
    ems = df["entry_time_ms"].to_numpy(dtype=np.int64)
    if period == "DEV":
        return df.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)]
    if period == "VAL":
        return df.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)]
    if period == "HOLD":
        return df.loc[(ems >= HOLD_START_MS) & (ems < FULL_END_MS)]
    raise ValueError(period)


def compute_exact_m2m_dd(trades: pd.DataFrame, m1_closes: dict[str, np.ndarray]) -> float:
    """Exact 1m M2M DD formula matching backtest_harness.compute_exact_m2m_dd (sample_step_m1=1)."""
    if trades is None or trades.empty:
        return 0.0
    ref_sym = "BTC-USDT" if "BTC-USDT" in m1_closes else next(iter(m1_closes))
    n = len(m1_closes[ref_sym])
    t = trades.sort_values(["entry_time_ms", "exit_time_ms"], kind="mergesort")

    d_realized = np.zeros(n + 1, dtype=np.float64)
    d_fee_open = np.zeros(n + 1, dtype=np.float64)
    sym_qty = {s: np.zeros(n + 1, dtype=np.float64) for s in t["symbol"].unique()}
    sym_cost = {s: np.zeros(n + 1, dtype=np.float64) for s in t["symbol"].unique()}

    entry_idx = t["entry_idx"].to_numpy(dtype=np.int64)
    exit_idx = t["exit_idx"].to_numpy(dtype=np.int64)
    qty_arr = t["qty"].to_numpy(dtype=np.float64)
    epx_arr = t["entry_px_fill"].to_numpy(dtype=np.float64)
    pnl_arr = t["pnl_own_entry"].to_numpy(dtype=np.float64)
    is_buy_arr = t["side"].eq("BUY").to_numpy()
    sym_arr = t["symbol"].to_numpy()
    notional_arr = t["notional"].to_numpy(dtype=np.float64)
    maker_arr = t["is_maker"].to_numpy(dtype=bool) if "is_maker" in t.columns else np.zeros(len(t), dtype=bool)
    e_fee_arr = notional_arr * np.where(maker_arr, 0.0002, 0.0005)

    for k in range(len(t)):
        ei = int(entry_idx[k])
        xi = int(exit_idx[k])
        if ei < 0 or xi < 0 or ei >= n or xi >= n:
            continue
        sgn = 1.0 if is_buy_arr[k] else -1.0
        sq = sgn * qty_arr[k]
        sc = sq * epx_arr[k]
        sym = str(sym_arr[k])
        if xi > ei:
            sym_qty[sym][ei] += sq
            sym_qty[sym][xi] -= sq
            sym_cost[sym][ei] += sc
            sym_cost[sym][xi] -= sc
            d_fee_open[ei] += e_fee_arr[k]
            d_fee_open[xi] -= e_fee_arr[k]
        d_realized[xi] += pnl_arr[k]

    lo_i = max(0, int(entry_idx.min()))
    hi_i = min(n - 1, int(exit_idx.max()))
    realized = np.cumsum(d_realized)[lo_i : hi_i + 1]
    fee_open = np.cumsum(d_fee_open)[lo_i : hi_i + 1]
    unreal = np.zeros(hi_i - lo_i + 1, dtype=np.float64)
    for sym, dq in sym_qty.items():
        q_cum = np.cumsum(dq)[lo_i : hi_i + 1]
        c_cum = np.cumsum(sym_cost[sym])[lo_i : hi_i + 1]
        cl = m1_closes[sym][lo_i : hi_i + 1]
        unreal += q_cum * cl - c_cum
    eq = INITIAL_EQUITY_USD + realized + unreal - fee_open
    peak = np.maximum.accumulate(np.maximum(eq, INITIAL_EQUITY_USD))
    return float(np.max(peak - eq)) if len(eq) else 0.0


def _metrics(df: pd.DataFrame, m1_closes: dict[str, np.ndarray]) -> dict[str, Any]:
    if df is None or df.empty:
        return {"trades": 0, "pnl": 0.0, "pf": 0.0, "wr_pct": 0.0, "m2m_dd": 0.0, "net_over_m2m": 0.0}
    pnl = df["pnl_own_entry"].to_numpy(dtype=np.float64)
    gains = float(pnl[pnl > 0].sum())
    losses = float(np.abs(pnl[pnl < 0].sum()))
    pf = gains / losses if losses > 0 else (999.0 if gains > 0 else 0.0)
    m2m = compute_exact_m2m_dd(df, m1_closes)
    tot = float(pnl.sum())
    return {
        "trades": int(len(df)),
        "pnl": tot,
        "pf": float(pf),
        "wr_pct": float((pnl > 0).mean() * 100.0),
        "m2m_dd": float(m2m),
        "net_over_m2m": float(tot / m2m) if m2m > 0 else 0.0,
    }


def main() -> None:
    print(f"Using exact main@55b05de entry_veto.py: {entry_veto.__file__}")
    print(f"  D6_STRATEGY_KEYS     = {sorted(D6_STRATEGY_KEYS)}")
    print(f"  NO_SUN_STRATEGY_KEYS = {sorted(NO_SUN_STRATEGY_KEYS)}")
    assert set(TARGET_KEYS) == (set(D6_STRATEGY_KEYS) | set(NO_SUN_STRATEGY_KEYS))

    # Load M1 closes directly from lab cache
    m1_closes = {
        "BTC-USDT": np.load(CACHE_DIR / "btc_m1.npz")["closes"],
        "ETH-USDT": np.load(CACHE_DIR / "eth_m1.npz")["closes"],
    }

    # Load closed M15 frames for peer_bars (exact UTC DatetimeIndex)
    m15_frames: dict[str, pd.DataFrame] = {}
    for sym, tag in (("BTC-USDT", "btc"), ("ETH-USDT", "eth")):
        df15 = pd.read_parquet(CACHE_DIR / f"{tag}_m15.parquet")
        idx = pd.DatetimeIndex(df15.index)
        df15.index = (idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")).as_unit("ns")
        m15_frames[sym] = df15

    # Load Part 1 ledger and verify our M2M DD formula matches PORTFOLIO_SUMMARY.csv to < 1e-6
    ledger = pd.read_parquet(OUT_DIR / "TRADE_LEDGER_PLUS63_LIVE_FORM.parquet")
    p1_sum = pd.read_csv(OUT_DIR / "PORTFOLIO_SUMMARY.csv")
    for prof in ("STRESS", "BASE"):
        ref_row = p1_sum.loc[p1_sum["profile"].eq(prof) & p1_sum["period"].eq("FULL")].iloc[0]
        check_dd = compute_exact_m2m_dd(ledger.loc[ledger["profile"].eq(prof)], m1_closes)
        assert abs(check_dd - float(ref_row["max_dd_m2m"])) < 1e-6, (
            f"M2M DD formula mismatch {prof}: {check_dd} vs {ref_row['max_dd_m2m']}"
        )
    print("  [PASS] Exact 1m M2M DD formula matches Part 1 PORTFOLIO_SUMMARY.csv (< 1e-6)")

    # Evaluate entry_veto.evaluate_entry_veto ONCE per unique (strategy_key, side, signal_close_ms)
    stress_7 = ledger.loc[ledger["profile"].eq("STRESS") & ledger["strategy_key"].isin(TARGET_KEYS)]
    uniq_sigs = stress_7[["strategy_key", "symbol", "combo_id", "side", "signal_close_ms"]].drop_duplicates()

    veto_map: dict[tuple[str, str, int], dict[str, Any]] = {}
    peer_unavail_cnt = 0
    for r in uniq_sigs.itertuples(index=False):
        skey = str(r.strategy_key)
        sym = str(r.symbol)
        cid = int(r.combo_id)
        side = str(r.side).upper()
        t0 = int(r.signal_close_ms)
        peer_sym = peer_symbol_for(sym)
        peer_df = None
        if skey in D6_STRATEGY_KEYS and peer_sym is not None:
            # Causal slice of peer M15 strictly up to t0 (last 60 bars easily covers 19-bar D6 window)
            p_full = m15_frames[peer_sym]
            p_cms = (p_full.index.asi8 // 1_000_000).astype(np.int64) + 900_000 - 1
            hi = int(np.searchsorted(p_cms, t0, side="right"))
            peer_df = p_full.iloc[max(0, hi - 60) : hi]
        dec = evaluate_entry_veto(
            symbol=sym, combo_id=cid, side=side, signal_close_ms=t0, peer_bars=peer_df
        )
        assert dec is not None, f"Expected non-None veto decision for {skey}"
        if dec.reason == REASON_PEER_UNAVAILABLE:
            peer_unavail_cnt += 1
        veto_map[(skey, side, t0)] = {
            "blocked": bool(dec.blocked),
            "reason": dec.reason,
            "peer_atr": dec.peer_atr,
        }
    print(f"Evaluated {len(veto_map)} unique trades across 7 strategies (peer_unavailable={peer_unavail_cnt})")

    # Save detailed blocked-trade log (STRESS)
    blk_detail_rows = []
    for r in stress_7.itertuples(index=False):
        info = veto_map[(str(r.strategy_key), str(r.side).upper(), int(r.signal_close_ms))]
        if info["blocked"]:
            ems = int(r.entry_time_ms)
            per = "DEV" if ems < VAL_START_MS else ("VAL" if ems < HOLD_START_MS else "HOLD")
            blk_detail_rows.append({
                "strategy_key": str(r.strategy_key),
                "symbol": str(r.symbol),
                "side": str(r.side),
                "signal_close_ms": int(r.signal_close_ms),
                "entry_time_ms": ems,
                "period": per,
                "reason": info["reason"],
                "peer_atr": round(info["peer_atr"], 6) if info["peer_atr"] is not None else None,
                "exit_reason": str(r.exit_reason),
                "pnl_stress": round(float(r.pnl_own_entry), 4),
            })
    pd.DataFrame(blk_detail_rows).to_csv(OUT_DIR / "entry_veto_blocked_trades_stress.csv", index=False)

    # Per-strategy comparison (NO_VETO vs WITH_VETO) across STRESS, BASE, IDEAL & FULL/DEV/VAL/HOLD
    ps_rows: list[dict[str, Any]] = []
    dev_val_selected: list[str] = []
    dev_val_rejected: list[str] = []

    for skey, label, rule in TARGET_7:
        for prof in PROFILES:
            g_off = ledger.loc[ledger["profile"].eq(prof) & ledger["strategy_key"].eq(skey)].copy()
            blk_mask = np.array(
                [veto_map[(skey, str(s).upper(), int(t))]["blocked"] for s, t in zip(g_off["side"], g_off["signal_close_ms"])],
                dtype=bool,
            )
            g_on = g_off.loc[~blk_mask].copy()
            g_blk = g_off.loc[blk_mask].copy()
            for per in PERIODS:
                so = _slice_period(g_off, per)
                sn = _slice_period(g_on, per)
                sb = _slice_period(g_blk, per)
                mo = _metrics(so, m1_closes)
                mn = _metrics(sn, m1_closes)
                blk_pnl = float(sb["pnl_own_entry"].sum()) if not sb.empty else 0.0
                blk_w = int((sb["pnl_own_entry"] > 0).sum()) if not sb.empty else 0
                blk_l = int((sb["pnl_own_entry"] <= 0).sum()) if not sb.empty else 0
                ps_rows.append({
                    "strategy_key": skey,
                    "label": label,
                    "rule": rule,
                    "profile": prof,
                    "period": per,
                    "off_trades": mo["trades"],
                    "off_pnl": round(mo["pnl"], 4),
                    "off_pf": round(mo["pf"], 4),
                    "off_m2m_dd": round(mo["m2m_dd"], 4),
                    "on_trades": mn["trades"],
                    "on_pnl": round(mn["pnl"], 4),
                    "on_pf": round(mn["pf"], 4),
                    "on_m2m_dd": round(mn["m2m_dd"], 4),
                    "delta_pnl_on_minus_off": round(mn["pnl"] - mo["pnl"], 4),
                    "delta_m2m_on_minus_off": round(mn["m2m_dd"] - mo["m2m_dd"], 4),
                    "blocked_trades": int(len(sb)),
                    "blocked_wins": blk_w,
                    "blocked_losses": blk_l,
                    "blocked_pnl": round(blk_pnl, 4),
                })

    ps_df = pd.DataFrame(ps_rows)
    ps_df.to_csv(OUT_DIR / "entry_veto_per_strategy.csv", index=False)

    # STRICT DEV+VAL selection (ZERO HOLD peeking!): better PnL on BOTH DEV and VAL (STRESS)
    print("\n=== STRICT DEV+VAL STRESS SELECTION (NO HOLD PEEKING) ===")
    for skey, label, rule in TARGET_7:
        rd = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("STRESS") & ps_df["period"].eq("DEV")].iloc[0]
        rv = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("STRESS") & ps_df["period"].eq("VAL")].iloc[0]
        rh = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("STRESS") & ps_df["period"].eq("HOLD")].iloc[0]
        rf = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("STRESS") & ps_df["period"].eq("FULL")].iloc[0]
        ok_dv = (float(rd["delta_pnl_on_minus_off"]) > 0.0) and (float(rv["delta_pnl_on_minus_off"]) > 0.0)
        if ok_dv:
            dev_val_selected.append(skey)
        else:
            dev_val_rejected.append(skey)
        print(
            f"  {skey:15s} ({rule:6s}) | DEV Δ={float(rd['delta_pnl_on_minus_off']):+6.2f} (blk={int(rd['blocked_trades']):2d}) | "
            f"VAL Δ={float(rv['delta_pnl_on_minus_off']):+6.2f} (blk={int(rv['blocked_trades']):2d}) | "
            f"DV_SEL={str(ok_dv):5s} || HOLD Δ={float(rh['delta_pnl_on_minus_off']):+6.2f} (blk={int(rh['blocked_trades']):2d}) | "
            f"FULL Δ={float(rf['delta_pnl_on_minus_off']):+6.2f} (blk={int(rf['blocked_trades']):2d}, {int(rf['blocked_wins'])}W/{int(rf['blocked_losses'])}L)"
        )

    # Also check BASE DEV+VAL agreement
    print("\n=== BASE DEV+VAL CHECK ===")
    for skey, label, rule in TARGET_7:
        rd = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("BASE") & ps_df["period"].eq("DEV")].iloc[0]
        rv = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("BASE") & ps_df["period"].eq("VAL")].iloc[0]
        rh = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("BASE") & ps_df["period"].eq("HOLD")].iloc[0]
        rf = ps_df.loc[ps_df["strategy_key"].eq(skey) & ps_df["profile"].eq("BASE") & ps_df["period"].eq("FULL")].iloc[0]
        ok_dv_b = (float(rd["delta_pnl_on_minus_off"]) > 0.0) and (float(rv["delta_pnl_on_minus_off"]) > 0.0)
        print(
            f"  {skey:15s} ({rule:6s}) | DEV Δ={float(rd['delta_pnl_on_minus_off']):+6.2f} | "
            f"VAL Δ={float(rv['delta_pnl_on_minus_off']):+6.2f} | BASE_DV={str(ok_dv_b):5s} || "
            f"HOLD Δ={float(rh['delta_pnl_on_minus_off']):+6.2f} | FULL Δ={float(rf['delta_pnl_on_minus_off']):+6.2f}"
        )

    # Portfolio comparison (63 strategies): NO_VETO, ALL_7_VETO, DEV_VAL_BETTER_ONLY
    cases = [
        ("NO_VETO", set(), "Không bật bộ lọc nào (khớp local thuần)"),
        ("ALL_7_VETO", set(TARGET_KEYS), "Bật cả 7 bộ lọc (D6: 6 + NO_SUN: 1, giống main@55b05de)"),
        ("DEV_VAL_BETTER_ONLY", set(dev_val_selected), f"Chỉ bật các bộ lọc tốt hơn ở cả DEV & VAL STRESS: {sorted(dev_val_selected)}"),
    ]
    port_rows: list[dict[str, Any]] = []
    for prof in PROFILES:
        base_p = ledger.loc[ledger["profile"].eq(prof)].copy()
        is_blocked_all = np.array(
            [
                veto_map.get((str(sk), str(s).upper(), int(t)), {}).get("blocked", False)
                for sk, s, t in zip(base_p["strategy_key"], base_p["side"], base_p["signal_close_ms"])
            ],
            dtype=bool,
        )
        base_p["_blocked"] = is_blocked_all
        m_ref_cache = {per: _metrics(_slice_period(base_p, per), m1_closes) for per in PERIODS}

        for cname, active_set, desc in cases:
            drop_mask = base_p["_blocked"].to_numpy() & base_p["strategy_key"].isin(active_set).to_numpy()
            df_c = base_p.loc[~drop_mask]
            df_d = base_p.loc[drop_mask]
            for per in PERIODS:
                mc = _metrics(_slice_period(df_c, per), m1_closes)
                mr = m_ref_cache[per]
                md = _slice_period(df_d, per)
                port_rows.append({
                    "portfolio_case": cname,
                    "description": desc,
                    "active_veto_count": len(active_set),
                    "profile": prof,
                    "period": per,
                    "trades": mc["trades"],
                    "blocked_trades": int(len(md)),
                    "blocked_pnl": round(float(md["pnl_own_entry"].sum()) if not md.empty else 0.0, 4),
                    "pnl": round(mc["pnl"], 4),
                    "pf": round(mc["pf"], 4),
                    "m2m_dd": round(mc["m2m_dd"], 4),
                    "net_over_m2m": round(mc["net_over_m2m"], 4),
                    "delta_pnl_vs_no_veto": round(mc["pnl"] - mr["pnl"], 4),
                    "delta_m2m_vs_no_veto": round(mc["m2m_dd"] - mr["m2m_dd"], 4),
                })

    port_df = pd.DataFrame(port_rows)
    port_df.to_csv(OUT_DIR / "entry_veto_portfolio.csv", index=False)

    print("\n=== PORTFOLIO 63 COMPARISON (STRESS) ===")
    sp_st = port_df.loc[port_df["profile"].eq("STRESS")]
    print(sp_st[["portfolio_case", "active_veto_count", "period", "trades", "blocked_trades", "pnl", "pf", "m2m_dd", "delta_pnl_vs_no_veto", "delta_m2m_vs_no_veto"]].to_string(index=False))

    print("\n=== PORTFOLIO 63 COMPARISON (BASE) ===")
    sp_ba = port_df.loc[port_df["profile"].eq("BASE")]
    print(sp_ba[["portfolio_case", "active_veto_count", "period", "trades", "blocked_trades", "pnl", "pf", "m2m_dd", "delta_pnl_vs_no_veto", "delta_m2m_vs_no_veto"]].to_string(index=False))

    meta = {
        "entry_veto_source": "main@55b05de:autotrade_v3/execution_guard/entry_veto.py",
        "peer_unavailable_count": peer_unavail_cnt,
        "dev_val_selected_stress": dev_val_selected,
        "dev_val_rejected_stress": dev_val_rejected,
    }
    (OUT_DIR / "PART2_META.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nSaved Part 2 outputs to {OUT_DIR}")


if __name__ == "__main__":
    main()
