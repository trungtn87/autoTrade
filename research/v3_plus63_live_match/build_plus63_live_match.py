"""Build PLUS63_LIVE_MATCH_V1 local benchmark matching live main@6075e4b.

Specification (Owner decision 2026-12-24):
- Base: PLUS63_LIVE_FORM (commit 163513d: 63 strategies, NO breakeven, NO time-stop).
- Adds the 7 live entry vetoes by calling the EXACT untouched functions from
  main@6075e4b:autotrade_v3/execution_guard/entry_veto.py BEFORE guard evaluation:
    - D6 (6): BTC-USDT/104, ETH-USDT/31007, ETH-USDT/31008, ETH-USDT/31009,
              ETH-USDT/31022, ETH-USDT/31030
    - NO_SUN (1): ETH-USDT/1
- Records column `entry_veto` (`D6`, `NO_SUN`, or `NONE`) in trade ledger,
  registry, combo_semantics, and per-strategy tables.
- Exports BLOCKED_SIGNALS.csv listing all blocked candidate signals with reason.
- Does NOT modify main, live, DB, BingX, v3_plus61_official, v3_plus63_official,
  or v3_plus63_live_form.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
SCRATCH_6075 = Path(
    r"C:\Users\TCGamingCB\.gemini\antigravity\brain\76d8e0ec-7aff-47ff-a7b6-9748476e497c\scratch\main_6075e4b"
)

# Import exact untouched main@6075e4b entry_veto.py FIRST
sys.path.insert(0, str(SCRATCH_6075))
import autotrade_v3.execution_guard.entry_veto as entry_veto  # noqa: E402

assert str(SCRATCH_6075).lower() in str(entry_veto.__file__).lower(), (
    f"Wrong entry_veto imported: {entry_veto.__file__}"
)

from autotrade_v3.execution_guard.entry_veto import (  # noqa: E402
    D6_STRATEGY_KEYS,
    NO_SUN_STRATEGY_KEYS,
    REASON_PEER_UNAVAILABLE,
    evaluate_entry_veto,
    peer_symbol_for,
)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(1, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (  # noqa: E402
    CACHE_DIR,
    DEV_START_MS,
    FULL_END_MS,
    HOLD_START_MS,
    VAL_START_MS,
    compute_exact_m2m_dd,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import (  # noqa: E402
    apply_causal_filter,
    build_causal_filter_frame,
)

P61_DIR = REPO_ROOT / "research" / "v3_plus61_official"
P63_OPT_DIR = REPO_ROOT / "research" / "v3_plus63_official"
P63_LF_DIR = REPO_ROOT / "research" / "v3_plus63_live_form"
OUT_DIR = REPO_ROOT / "research" / "v3_plus63_live_match"

PROFILES = ("IDEAL", "BASE", "STRESS")
PERIODS = ("FULL", "DEV", "VAL", "HOLD")
TOL = 1e-3

EXPECTED_D6 = frozenset({
    "BTC-USDT/104",
    "ETH-USDT/31007",
    "ETH-USDT/31008",
    "ETH-USDT/31009",
    "ETH-USDT/31022",
    "ETH-USDT/31030",
})
EXPECTED_NO_SUN = frozenset({"ETH-USDT/1"})
VETO_KEYS = EXPECTED_D6 | EXPECTED_NO_SUN

PROMPT_STRESS_REF = {
    "FULL": (8716, 3309.559, 252.990),
    "DEV": (5642, 2447.001, 101.542),
    "VAL": (1531, 607.890, 142.460),
    "HOLD": (1543, 254.669, 233.632),
}

SEMANTICS_COLS_20 = [
    "symbol", "combo_id", "display_id", "source_group", "timeframe",
    "guard_mode", "exit_mode", "tp_mode", "tp_pct", "sl_pct",
    "rr_ratio", "sl_buffer_atr", "min_sl_pct", "max_sl_pct",
    "be_trigger_ratio", "be_offset_pct", "max_bars_held", "filter_name",
    "changed_from_plus49", "entry_veto",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def veto_label_for(strategy_key: str) -> str:
    if strategy_key in D6_STRATEGY_KEYS:
        return "D6"
    if strategy_key in NO_SUN_STRATEGY_KEYS:
        return "NO_SUN"
    return "NONE"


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
    raise ValueError(f"Unknown period: {period}")


def _metrics_for_df(df: pd.DataFrame, m1_by_sym: dict) -> dict[str, Any]:
    if df is None or df.empty:
        return {
            "trades": 0, "pnl": 0.0, "profit_factor": 0.0, "win_rate_pct": 0.0,
            "expectancy": 0.0, "closed_dd": 0.0, "max_dd_m2m": 0.0, "net_over_m2m": 0.0,
            "peak_concurrent_legs": 0, "peak_margin": 0.0,
            "tp_count": 0, "sl_count": 0, "be_count": 0, "time_stop_count": 0, "force_close_count": 0,
            "fees": 0.0, "funding": 0.0, "slippage": 0.0,
        }
    t = df.sort_values(["exit_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort")
    pnl = t["pnl_own_entry"].to_numpy(dtype=np.float64)
    gains = float(pnl[pnl > 0].sum())
    losses = float(np.abs(pnl[pnl < 0].sum()))
    pf = gains / losses if losses > 0 else (999.0 if gains > 0 else 0.0)
    cum = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
    closed_dd = float(np.max(peak - cum)) if len(cum) else 0.0
    m2m_dd, peak_legs, peak_margin = compute_exact_m2m_dd(df, m1_by_sym, sample_step_m1=1)
    er = df["exit_reason"].value_counts().to_dict()
    total_pnl = float(pnl.sum())
    return {
        "trades": int(len(df)),
        "pnl": total_pnl,
        "profit_factor": float(pf),
        "win_rate_pct": float((pnl > 0).mean() * 100.0),
        "expectancy": float(pnl.mean()),
        "closed_dd": closed_dd,
        "max_dd_m2m": float(m2m_dd),
        "net_over_m2m": float(total_pnl / m2m_dd) if m2m_dd > 0 else 0.0,
        "peak_concurrent_legs": int(peak_legs),
        "peak_margin": float(peak_margin),
        "tp_count": int(er.get("TP", 0)),
        "sl_count": int(er.get("SL", 0)),
        "be_count": int(er.get("BE", 0)),
        "time_stop_count": int(er.get("MAX_BARS_HELD", 0)),
        "force_close_count": int(er.get("FORCE_CLOSE", 0)),
        "fees": float(df["fee_total"].sum()),
        "funding": float(df["funding_cost"].sum()),
        "slippage": float(df["slippage_cost"].sum()),
    }


def _period_of_ms(ts_ms: int) -> str:
    if ts_ms < VAL_START_MS:
        return "DEV"
    if ts_ms < HOLD_START_MS:
        return "VAL"
    return "HOLD"


def _iso_utc(ts_ms: int) -> str:
    return pd.Timestamp(int(ts_ms), unit="ms", tz="UTC").strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    entry_veto_file = Path(entry_veto.__file__)
    entry_veto_sha = sha256_file(entry_veto_file)

    print("=== Building PLUS63_LIVE_MATCH_V1 ===")
    print(f"Using exact main@6075e4b entry_veto.py: {entry_veto_file}")
    print(f"entry_veto.py SHA-256: {entry_veto_sha}")
    assert D6_STRATEGY_KEYS == EXPECTED_D6, f"Unexpected D6 keys: {D6_STRATEGY_KEYS}"
    assert NO_SUN_STRATEGY_KEYS == EXPECTED_NO_SUN, f"Unexpected NO_SUN keys: {NO_SUN_STRATEGY_KEYS}"

    # Load frozen configs & upstream untouched reference artifacts
    frozen61 = json.loads((P61_DIR / "FROZEN_CONFIG.json").read_text(encoding="utf-8"))
    p43_strats = frozen61["embedded_configs"]["prune23_tv20_tv04base"]
    l_lf = pd.read_parquet(P63_LF_DIR / "TRADE_LEDGER_PLUS63_LIVE_FORM.parquet")
    l_opt = pd.read_parquet(P63_OPT_DIR / "TRADE_LEDGER_PLUS63.parquet")
    ref_all7 = pd.read_csv(P63_LF_DIR / "entry_veto_portfolio.csv")
    ref_all7 = ref_all7.loc[ref_all7["portfolio_case"].eq("ALL_7_VETO")].copy()

    # Load market data & candidate signals
    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}

    # Prepare UTC DatetimeIndex M15 frames for entry_veto.evaluate_entry_veto
    m15_peer_frames: dict[str, pd.DataFrame] = {}
    m15_peer_close_ms: dict[str, np.ndarray] = {}
    for sym, tag in (("BTC-USDT", "btc"), ("ETH-USDT", "eth")):
        df15 = pd.read_parquet(CACHE_DIR / f"{tag}_m15.parquet")
        idx = pd.DatetimeIndex(df15.index)
        df15.index = (idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")).as_unit("ns")
        m15_peer_frames[sym] = df15
        m15_peer_close_ms[sym] = (df15.index.asi8 // 1_000_000).astype(np.int64) + 900_000 - 1

    # Lookup of PLUS63_LIVE_FORM trades (ONLY used to annotate BLOCKED_SIGNALS.csv with would_fill info)
    lf_lookup: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for prof in PROFILES:
        sub_lf = l_lf.loc[l_lf["profile"].eq(prof) & l_lf["strategy_key"].isin(VETO_KEYS)]
        for r in sub_lf.itertuples(index=False):
            key = (prof, str(r.strategy_key), str(r.side).upper(), int(r.signal_close_ms))
            lf_lookup[key] = {
                "entry_time_ms": int(r.entry_time_ms),
                "exit_reason": str(r.exit_reason),
                "pnl_own_entry": float(r.pnl_own_entry),
            }

    # Step 1: Run entry_veto BEFORE guard evaluation on ALL candidate signals of the 7 strategies
    veto_filtered_sigs: dict[str, pd.DataFrame] = {}
    blocked_rows: list[dict[str, Any]] = []
    cand_stats: dict[str, dict[str, int]] = {}
    peer_unavail_total = 0

    for skey in sorted(VETO_KEYS):
        sc = p43_strats[skey]
        sub = base_sigs.loc[base_sigs["strategy_key"].eq(skey)].copy()
        fn = str(sc.get("filter_name", "NONE"))
        if fn != "NONE":
            sub = apply_causal_filter(sub, fn, filter_frames)
        # Keep only signals inside [DEV_START_MS, FULL_END_MS) decision window
        sub = sub.loc[(sub["signal_close_ms"] + 1) < FULL_END_MS].copy()
        sub["guard_mode"] = str(sc["guard_mode"])

        keep_mask = np.ones(len(sub), dtype=bool)
        n_blocked = 0
        n_peer_unavail = 0
        n_would_fill = 0
        v_label = veto_label_for(skey)

        for i, rec in enumerate(sub.itertuples(index=False)):
            sym = str(rec.symbol)
            cid = int(rec.combo_id)
            side = str(rec.side).upper()
            t0 = int(rec.signal_close_ms)
            peer_sym = peer_symbol_for(sym)
            peer_df = None
            if skey in D6_STRATEGY_KEYS and peer_sym is not None:
                p_cms = m15_peer_close_ms[peer_sym]
                hi = int(np.searchsorted(p_cms, t0, side="right"))
                peer_df = m15_peer_frames[peer_sym].iloc[max(0, hi - 60) : hi]
            dec = evaluate_entry_veto(
                symbol=sym,
                combo_id=cid,
                side=side,
                signal_close_ms=t0,
                peer_bars=peer_df,
            )
            assert dec is not None, f"Expected EntryVetoDecision for {skey}"
            if dec.reason == REASON_PEER_UNAVAILABLE:
                n_peer_unavail += 1
                peer_unavail_total += 1
            if dec.blocked:
                keep_mask[i] = False
                n_blocked += 1
                st_info = lf_lookup.get(("STRESS", skey, side, t0))
                ba_info = lf_lookup.get(("BASE", skey, side, t0))
                id_info = lf_lookup.get(("IDEAL", skey, side, t0))
                would_fill = st_info is not None
                if would_fill:
                    n_would_fill += 1
                ems_ref = st_info["entry_time_ms"] if st_info is not None else (t0 + 1)
                blocked_rows.append({
                    "strategy_key": skey,
                    "symbol": sym,
                    "combo_id": cid,
                    "display_id": str(rec.display_id),
                    "timeframe": str(rec.timeframe),
                    "guard_mode": str(sc["guard_mode"]),
                    "entry_veto": v_label,
                    "side": side,
                    "signal_close_ms": t0,
                    "signal_close_utc": _iso_utc(t0),
                    "decision_utc": _iso_utc(t0 + 1),
                    "period": _period_of_ms(ems_ref),
                    "reason": str(dec.reason),
                    "peer_atr": round(float(dec.peer_atr), 6) if dec.peer_atr is not None else "",
                    "would_fill_no_veto": bool(would_fill),
                    "entry_time_ms_if_filled": st_info["entry_time_ms"] if st_info is not None else "",
                    "exit_reason_if_filled": st_info["exit_reason"] if st_info is not None else "",
                    "pnl_stress_if_filled": round(st_info["pnl_own_entry"], 4) if st_info is not None else "",
                    "pnl_base_if_filled": round(ba_info["pnl_own_entry"], 4) if ba_info is not None else "",
                    "pnl_ideal_if_filled": round(id_info["pnl_own_entry"], 4) if id_info is not None else "",
                })

        veto_filtered_sigs[skey] = sub.loc[keep_mask].copy()
        cand_stats[skey] = {
            "rule": v_label,
            "candidates": int(len(sub)),
            "blocked_signals": n_blocked,
            "blocked_would_fill": n_would_fill,
            "blocked_guard_unfilled": n_blocked - n_would_fill,
            "peer_unavailable": n_peer_unavail,
            "passed_to_guard": int(keep_mask.sum()),
        }
        print(
            f"  [VETO->GUARD] {skey:15s} ({v_label:6s}): cand={len(sub):3d}, "
            f"blocked_sig={n_blocked:2d} (would_fill={n_would_fill:2d}, guard_unfilled={n_blocked - n_would_fill:2d}), "
            f"peer_unavail={n_peer_unavail}, passed={int(keep_mask.sum()):3d}"
        )

    # Step 2: Simulate surviving signals for the 7 strategies (NO BE, NO time-stop),
    #         and keep the 56 non-vetoed strategies verbatim from PLUS63_LIVE_FORM.
    parts_all: list[pd.DataFrame] = []
    summary_rows: list[dict[str, Any]] = []
    cmp_rows: list[dict[str, Any]] = []

    print("\n=== Simulating surviving signals (no BE, no time-stop) & checking HARD GATES ===")
    for prof in PROFILES:
        keep_56 = l_lf.loc[l_lf["profile"].eq(prof) & ~l_lf["strategy_key"].isin(VETO_KEYS)].copy()
        assert keep_56["strategy_key"].nunique() == 56

        sim_7_list: list[pd.DataFrame] = []
        for skey in sorted(VETO_KEYS):
            sc = p43_strats[skey]
            gm = str(sc["guard_mode"])
            tp_m = float(sc.get("tp_mult", 1.0))
            sl_m = float(sc.get("sl_mult", 1.0))
            tr = simulate_signals(
                veto_filtered_sigs[skey],
                m1_by_sym=m1,
                funding_by_sym=funding,
                m15_ind_by_sym=m15_ind,
                profile=prof,
                guard_modes_by_key={skey: gm},  # type: ignore[dict-item]
                tp_mult=tp_m,
                sl_mult=sl_m,
                be_trigger_ratio=None,
                be_offset_pct=0.0012,
                max_bars_held=None,
                end_ms_exclusive=FULL_END_MS,
            )
            assert int(tr["exit_reason"].eq("BE").sum()) == 0
            assert int(tr["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0
            sim_7_list.append(tr)

        df_match = pd.concat([keep_56] + sim_7_list, ignore_index=True).sort_values(
            ["entry_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort"
        ).reset_index(drop=True)
        df_match["portfolio"] = "PLUS63_LIVE_MATCH_V1"
        df_match["entry_veto"] = df_match["strategy_key"].map(veto_label_for)

        assert df_match["strategy_key"].nunique() == 63
        assert set(df_match["entry_veto"].unique()) == {"D6", "NO_SUN", "NONE"}
        assert int(df_match["exit_reason"].eq("BE").sum()) == 0
        assert int(df_match["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0

        # Hard gate: 56 non-vetoed strategies identical trade-for-trade vs PLUS63_LIVE_FORM
        lf_56 = l_lf.loc[l_lf["profile"].eq(prof) & ~l_lf["strategy_key"].isin(VETO_KEYS)].sort_values(
            ["entry_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort"
        ).reset_index(drop=True)
        mt_56 = df_match.loc[~df_match["strategy_key"].isin(VETO_KEYS)].sort_values(
            ["entry_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort"
        ).reset_index(drop=True)
        assert len(mt_56) == len(lf_56), f"56-strategy count mismatch {prof}: {len(mt_56)} != {len(lf_56)}"
        for col in ("strategy_key", "signal_close_ms", "side", "entry_time_ms", "exit_time_ms", "exit_reason"):
            assert (mt_56[col].to_numpy() == lf_56[col].to_numpy()).all(), f"56-strategy mismatch {prof} col={col}"
        assert np.allclose(
            mt_56["pnl_own_entry"].to_numpy(dtype=np.float64),
            lf_56["pnl_own_entry"].to_numpy(dtype=np.float64),
            atol=1e-12, rtol=0.0,
        ), f"56-strategy PnL mismatch {prof}"

        # Hard gate: dropped trades vs PLUS63_LIVE_FORM
        lf_p = l_lf.loc[l_lf["profile"].eq(prof)]
        key_cols = ["strategy_key", "side", "signal_close_ms"]
        lf_keys = set(zip(lf_p["strategy_key"], lf_p["side"], lf_p["signal_close_ms"]))
        mt_keys = set(zip(df_match["strategy_key"], df_match["side"], df_match["signal_close_ms"]))
        added_keys = mt_keys - lf_keys
        dropped_keys = lf_keys - mt_keys
        assert len(added_keys) == 0, f"Unexpected added trades in {prof}: {len(added_keys)}"
        assert len(dropped_keys) == 126, f"Expected 126 dropped trades in {prof}, got {len(dropped_keys)}"
        dropped_strats = {k[0] for k in dropped_keys}
        assert dropped_strats <= VETO_KEYS, f"Dropped trades outside 7 veto strategies: {dropped_strats - VETO_KEYS}"
        print(f"  [PASS] {prof}: 56 non-vetoed exact match; dropped={len(dropped_keys)} (all in 7 veto strategies), added=0")

        parts_all.append(df_match)

        # Hard gate: exact parity vs ALL_7_VETO across all 4 periods (tol <= 1e-3)
        opt_p = l_opt.loc[l_opt["profile"].eq(prof)]
        for per in PERIODS:
            m_mt = _metrics_for_df(_slice_period(df_match, per), m1)
            m_lf = _metrics_for_df(_slice_period(lf_p, per), m1)
            m_opt = _metrics_for_df(_slice_period(opt_p, per), m1)
            r_ref = ref_all7.loc[ref_all7["profile"].eq(prof) & ref_all7["period"].eq(per)].iloc[0]

            assert m_mt["trades"] == int(r_ref["trades"]), f"{prof} {per} trades {m_mt['trades']} != {r_ref['trades']}"
            assert abs(m_mt["pnl"] - float(r_ref["pnl"])) <= TOL, f"{prof} {per} pnl {m_mt['pnl']} != {r_ref['pnl']}"
            assert abs(m_mt["profit_factor"] - float(r_ref["pf"])) <= TOL, f"{prof} {per} pf {m_mt['profit_factor']} != {r_ref['pf']}"
            assert abs(m_mt["max_dd_m2m"] - float(r_ref["m2m_dd"])) <= TOL, f"{prof} {per} m2m {m_mt['max_dd_m2m']} != {r_ref['m2m_dd']}"
            assert abs(m_mt["net_over_m2m"] - float(r_ref["net_over_m2m"])) <= TOL, f"{prof} {per} net/m2m {m_mt['net_over_m2m']} != {r_ref['net_over_m2m']}"

            if prof == "STRESS":
                p_tr, p_pnl, p_dd = PROMPT_STRESS_REF[per]
                assert m_mt["trades"] == p_tr
                assert abs(m_mt["pnl"] - p_pnl) <= TOL
                assert abs(m_mt["max_dd_m2m"] - p_dd) <= TOL

            summary_rows.append({
                "portfolio": "PLUS63_LIVE_MATCH_V1",
                "profile": prof,
                "period": per,
                "strategies": 63,
                "veto_strategies": 7,
                **m_mt,
                "ref_all7_trades": int(r_ref["trades"]),
                "ref_all7_pnl": float(r_ref["pnl"]),
                "ref_all7_m2m_dd": float(r_ref["m2m_dd"]),
                "delta_pnl_vs_all7": m_mt["pnl"] - float(r_ref["pnl"]),
                "delta_m2m_vs_all7": m_mt["max_dd_m2m"] - float(r_ref["m2m_dd"]),
                "live_form_trades": m_lf["trades"],
                "live_form_pnl": m_lf["pnl"],
                "live_form_m2m_dd": m_lf["max_dd_m2m"],
                "delta_pnl_vs_live_form": m_mt["pnl"] - m_lf["pnl"],
                "delta_m2m_vs_live_form": m_mt["max_dd_m2m"] - m_lf["max_dd_m2m"],
                "plus63_opt_trades": m_opt["trades"],
                "plus63_opt_pnl": m_opt["pnl"],
                "plus63_opt_m2m_dd": m_opt["max_dd_m2m"],
                "delta_pnl_vs_plus63_opt": m_mt["pnl"] - m_opt["pnl"],
                "delta_m2m_vs_plus63_opt": m_mt["max_dd_m2m"] - m_opt["max_dd_m2m"],
                "parity_vs_all7": "PASS",
            })

        # Dashboard COMPARISON_PORTFOLIOS rows
        for pname, pdf in (
            ("PLUS63_LIVE_MATCH_V1", df_match),
            ("PLUS63_LIVE_FORM", lf_p),
            ("PLUS63_OPT_V1", opt_p),
        ):
            mf = _metrics_for_df(pdf, m1)
            mdv = _metrics_for_df(pdf.loc[pdf["entry_time_ms"] < HOLD_START_MS], m1)
            mh = _metrics_for_df(_slice_period(pdf, "HOLD"), m1)
            cmp_rows.append({
                "profile": prof,
                "portfolio": pname,
                "trades": mf["trades"],
                "net_own": mf["pnl"],
                "pf": mf["profit_factor"],
                "wr_pct": mf["win_rate_pct"],
                "closed_dd": mf["closed_dd"],
                "full_m2m_dd": mf["max_dd_m2m"],
                "dv_m2m_dd": mdv["max_dd_m2m"],
                "hold_m2m_dd": mh["max_dd_m2m"],
                "peak_margin": mf["peak_margin"],
                "peak_concurrent_legs": mf["peak_concurrent_legs"],
                "fees": mf["fees"],
                "funding": mf["funding"],
                "slippage": mf["slippage"],
            })

        print(f"  [PASS] {prof}: ALL 4 periods match ALL_7_VETO within <= {TOL}")

    # Save TRADE_LEDGER_PLUS63_LIVE_MATCH.parquet
    ledger_match = pd.concat(parts_all, ignore_index=True)
    ledger_path = OUT_DIR / "TRADE_LEDGER_PLUS63_LIVE_MATCH.parquet"
    ledger_match.to_parquet(ledger_path, index=False)

    # Save BLOCKED_SIGNALS.csv
    blocked_df = pd.DataFrame(blocked_rows).sort_values(
        ["signal_close_ms", "strategy_key"], kind="mergesort"
    ).reset_index(drop=True)
    blocked_path = OUT_DIR / "BLOCKED_SIGNALS.csv"
    blocked_df.to_csv(blocked_path, index=False, lineterminator="\n")

    # Save REGISTRY_63_LIVE_MATCH.csv (exact strings preserved + entry_veto column)
    with (P63_LF_DIR / "REGISTRY_63_LIVE_FORM.csv").open("r", encoding="utf-8", newline="") as f:
        rdr = csv.DictReader(f)
        reg_cols = list(rdr.fieldnames or []) + ["entry_veto"]
        reg_rows = []
        for r in rdr:
            rr = dict(r)
            rr["entry_veto"] = veto_label_for(str(r["strategy_key"]))
            reg_rows.append(rr)
    v_counts = pd.Series([r["entry_veto"] for r in reg_rows]).value_counts().to_dict()
    assert v_counts == {"NONE": 56, "D6": 6, "NO_SUN": 1}, f"Unexpected registry veto counts: {v_counts}"

    reg_path = OUT_DIR / "REGISTRY_63_LIVE_MATCH.csv"
    with reg_path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=reg_cols, lineterminator="\n")
        w.writeheader()
        w.writerows(reg_rows)

    # Save combo_semantics.csv (19 standard cols + entry_veto = 20 cols)
    sem_path = OUT_DIR / "combo_semantics.csv"
    with sem_path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=SEMANTICS_COLS_20, lineterminator="\n")
        w.writeheader()
        for r in reg_rows:
            w.writerow({col: r[col] for col in SEMANTICS_COLS_20})

    # Save PORTFOLIO_SUMMARY.csv & COMPARISON_PORTFOLIOS.csv
    sum_df = pd.DataFrame(summary_rows)
    sum_path = OUT_DIR / "PORTFOLIO_SUMMARY.csv"
    sum_df.to_csv(sum_path, index=False, lineterminator="\n")

    cmp_df = pd.DataFrame(cmp_rows)
    cmp_path = OUT_DIR / "COMPARISON_PORTFOLIOS.csv"
    cmp_df.to_csv(cmp_path, index=False, lineterminator="\n")

    # Save PER_STRATEGY.csv (63 x 3 profiles)
    ps_rows: list[dict[str, Any]] = []
    for prof in PROFILES:
        mt_p = ledger_match.loc[ledger_match["profile"].eq(prof)]
        lf_p = l_lf.loc[l_lf["profile"].eq(prof)]
        opt_p = l_opt.loc[l_opt["profile"].eq(prof)]
        for r in reg_rows:
            sk = str(r["strategy_key"])
            gm = mt_p.loc[mt_p["strategy_key"].eq(sk)]
            gl = lf_p.loc[lf_p["strategy_key"].eq(sk)]
            go = opt_p.loc[opt_p["strategy_key"].eq(sk)]
            mf = _metrics_for_df(gm, m1)
            md = _metrics_for_df(_slice_period(gm, "DEV"), m1)
            mv = _metrics_for_df(_slice_period(gm, "VAL"), m1)
            mh = _metrics_for_df(_slice_period(gm, "HOLD"), m1)
            pnl_arr = gm["pnl_own_entry"].to_numpy(dtype=np.float64) if not gm.empty else np.array([], dtype=np.float64)
            is_buy = gm["side"].eq("BUY").to_numpy() if not gm.empty else np.array([], dtype=bool)
            ps_rows.append({
                "profile": prof,
                "symbol": r["symbol"],
                "combo_id": r["combo_id"],
                "display_id": r["display_id"],
                "strategy_key": sk,
                "source_group": r["source_group"],
                "timeframe": r["timeframe"],
                "guard_mode": r["guard_mode"],
                "entry_veto": r["entry_veto"],
                "changed_from_plus49": r["changed_from_plus49"],
                "trades": mf["trades"],
                "trades_live_form": int(len(gl)),
                "blocked_trades": int(len(gl) - len(gm)),
                "net_own": round(mf["pnl"], 4),
                "profit_factor": round(mf["profit_factor"], 4),
                "win_rate_pct": round(mf["win_rate_pct"], 2),
                "closed_dd": round(mf["closed_dd"], 4),
                "standalone_m2m_dd": round(mf["max_dd_m2m"], 4),
                "dev_net": round(md["pnl"], 4),
                "val_net": round(mv["pnl"], 4),
                "hold_net": round(mh["pnl"], 4),
                "hold_pf": round(mh["profit_factor"], 4),
                "delta_vs_live_form_full": round(mf["pnl"] - float(gl["pnl_own_entry"].sum()), 4),
                "delta_vs_live_form_hold": round(mh["pnl"] - float(_slice_period(gl, "HOLD")["pnl_own_entry"].sum()), 4),
                "delta_vs_plus63_opt_full": round(mf["pnl"] - float(go["pnl_own_entry"].sum()), 4),
                "delta_vs_plus63_opt_hold": round(mh["pnl"] - float(_slice_period(go, "HOLD")["pnl_own_entry"].sum()), 4),
                "buy_net": round(float(pnl_arr[is_buy].sum()) if len(pnl_arr) else 0.0, 4),
                "sell_net": round(float(pnl_arr[~is_buy].sum()) if len(pnl_arr) else 0.0, 4),
                "tp_count": mf["tp_count"],
                "sl_count": mf["sl_count"],
                "be_count": mf["be_count"],
                "time_stop_count": mf["time_stop_count"],
            })
    ps_path = OUT_DIR / "PER_STRATEGY.csv"
    pd.DataFrame(ps_rows).to_csv(ps_path, index=False, lineterminator="\n")

    # Save MONTHLY_SUMMARY.csv (36 months x 3 symbols x 3 profiles)
    months = [f"{d.year:04d}-{d.month:02d}" for d in pd.date_range("2023-11-01", "2026-10-01", freq="MS", tz="UTC")]
    mo_rows: list[dict[str, Any]] = []
    for prof in PROFILES:
        mt_p = ledger_match.loc[ledger_match["profile"].eq(prof)].copy()
        lf_p = l_lf.loc[l_lf["profile"].eq(prof)].copy()
        mt_p["_month"] = pd.to_datetime(mt_p["exit_time_ms"], unit="ms", utc=True).dt.strftime("%Y-%m")
        lf_p["_month"] = pd.to_datetime(lf_p["exit_time_ms"], unit="ms", utc=True).dt.strftime("%Y-%m")
        for sym in ("ALL", "BTC-USDT", "ETH-USDT"):
            gm = mt_p if sym == "ALL" else mt_p.loc[mt_p["symbol"].eq(sym)]
            gl = lf_p if sym == "ALL" else lf_p.loc[lf_p["symbol"].eq(sym)]
            cum = 0.0
            for m in months:
                gmm = gm.loc[gm["_month"].eq(m)]
                glm = gl.loc[gl["_month"].eq(m)]
                pnl_m = float(gmm["pnl_own_entry"].sum()) if not gmm.empty else 0.0
                lf_m = float(glm["pnl_own_entry"].sum()) if not glm.empty else 0.0
                cum += pnl_m
                wins = int((gmm["pnl_own_entry"] > 0).sum()) if not gmm.empty else 0
                n_m = int(len(gmm))
                mo_rows.append({
                    "profile": prof,
                    "symbol": sym,
                    "month": m,
                    "trades": n_m,
                    "wins": wins,
                    "losses": n_m - wins,
                    "win_rate_pct": round(wins / n_m * 100.0, 2) if n_m > 0 else 0.0,
                    "net_own": round(pnl_m, 4),
                    "cum_net": round(cum, 4),
                    "live_form_net": round(lf_m, 4),
                    "delta_vs_live_form": round(pnl_m - lf_m, 4),
                })
    mo_path = OUT_DIR / "MONTHLY_SUMMARY.csv"
    pd.DataFrame(mo_rows).to_csv(mo_path, index=False, lineterminator="\n")

    # Save RUN_MANIFEST.json
    manifest = {
        "version": "PLUS63_LIVE_MATCH_V1",
        "portfolio": "PLUS63_LIVE_MATCH_V1",
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "supersedes": "PLUS63_OPT_V1",
        "base_no_veto_version": "PLUS63_LIVE_FORM",
        "base_no_veto_commit": "163513d",
        "owner_decision_date": "2026-12-24",
        "live_reference": "main@6075e4b",
        "entry_veto_source": "main@6075e4b:autotrade_v3/execution_guard/entry_veto.py",
        "entry_veto_sha256": entry_veto_sha,
        "entry_veto_runs_before_guard": True,
        "be_enabled": False,
        "time_stop_enabled": False,
        "filter_kept": ["ETH-USDT/7: NO_H4_ATR_Q90"],
        "entry_veto_counts": v_counts,
        "d6_strategy_keys": sorted(D6_STRATEGY_KEYS),
        "no_sun_strategy_keys": sorted(NO_SUN_STRATEGY_KEYS),
        "peer_unavailable_count": peer_unavail_total,
        "candidate_veto_stats": cand_stats,
        "parity_gates": {
            "all_profiles_periods_vs_all7_tol_1e3": "PASS",
            "stress_milestones_match": "PASS",
            "stress_dropped_exact_126_in_7_strategies": "PASS",
            "remaining_56_exact_trade_for_trade": "PASS",
            "zero_be_and_time_stop": "PASS",
        },
        "strategy_count": 63,
        "symbol_counts": {"BTC-USDT": 27, "ETH-USDT": 36},
        "source_group_counts": pd.Series([r["source_group"] for r in reg_rows]).value_counts().sort_index().to_dict(),
        "guard_counts": pd.Series([r["guard_mode"] for r in reg_rows]).value_counts().sort_index().to_dict(),
        "initial_equity_usd": 1000.0,
        "notional_per_trade_usd": 100.0,
        "registry_sha256": sha256_file(reg_path),
        "output_files": {
            p.name: {"sha256": sha256_file(p)}
            for p in (ledger_path, reg_path, sem_path, blocked_path, sum_path, cmp_path, ps_path, mo_path)
        },
    }
    man_path = OUT_DIR / "RUN_MANIFEST.json"
    man_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print("\n=== PLUS63_LIVE_MATCH_V1 vs ALL_7_VETO (ALL 3 PROFILES x 4 PERIODS) ===")
    cols = ["profile", "period", "trades", "pnl", "profit_factor", "max_dd_m2m", "delta_pnl_vs_all7", "delta_m2m_vs_all7", "parity_vs_all7"]
    print(sum_df[cols].to_string(index=False))
    print(f"\nBlocked candidate signals exported: {len(blocked_df)} rows -> {blocked_path}")
    print(f"  of which would_fill_no_veto=True: {int(blocked_df['would_fill_no_veto'].sum())}")
    print(f"\nSaved all outputs to {OUT_DIR}")


if __name__ == "__main__":
    main()
