"""Stage 1 screen: clean, principled, low-parameter grids across N1, N2, N3, N4.

HARD ANTI-OVERFIT RULE:
- M15 data is strictly truncated to < 2026-05-01T00:00:00Z BEFORE any signal generation.
- simulate_signals is always called with end_ms_exclusive=HOLD_START_MS.
- Baseline ledger is strictly filtered to < HOLD_START_MS.
- HOLD is NEVER touched!
"""
from __future__ import annotations

import itertools
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Any

import numpy as np
import pandas as pd

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    DEV_START_MS,
    HOLD_START_MS,
    LAB_DIR,
    SYMBOLS,
    compute_independence_vs_baseline,
    evaluate_trades_split,
    load_baseline_ledger,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_intraday import (
    INTRADAY_STRATEGY_REGISTRY,
)

HOLD_TS = pd.Timestamp("2026-05-01T00:00:00Z")


def build_grids() -> list[tuple[str, str, dict[str, Any]]]:
    """Principled, compact, non-spamming grids for N1, N2, N3, N4."""
    configs: list[tuple[str, str, dict[str, Any]]] = []

    # N1: Rolling VWAP Z-Score Mean-Reversion (M15, 30m, H1)
    for tf, vwap_h, (norm, zt), adx_max, confirm, tp_mode in itertools.product(
        ["M15", "30m", "H1"],
        [24, 48],
        [("std", 2.2), ("atr", 2.8)],
        [22.0],
        ["turn", "rsi_turn"],
        ["rr", "vwap"],
    ):
        bars_per_h = {"M15": 4, "30m": 2, "H1": 1}[tf]
        configs.append(("N1", "N1_VWAP_ZSCORE", {
            "timeframe": tf,
            "vwap_hours": vwap_h,
            "norm_mode": norm,
            "z_thresh": zt,
            "adx_max": adx_max,
            "confirm": confirm,
            "rsi_len": 14,
            "rsi_os": 32.0,
            "sl_atr_mult": 1.8,
            "sl_floor": 0.006,
            "sl_cap": 0.025,
            "tp_mode": tp_mode,
            "rr": 1.8,
            "vwap_tp_frac": 0.90,
            "cooldown_bars": 6 * bars_per_h,
        }))
    # Also test slightly looser ADX=26 with rsi_turn on 30m/H1
    for tf, vwap_h, (norm, zt), tp_mode in itertools.product(
        ["30m", "H1"], [24, 48], [("std", 2.4), ("vw_std", 2.4)], ["rr", "vwap"],
    ):
        bars_per_h = {"30m": 2, "H1": 1}[tf]
        configs.append(("N1", "N1_VWAP_ZSCORE", {
            "timeframe": tf,
            "vwap_hours": vwap_h,
            "norm_mode": norm,
            "z_thresh": zt,
            "adx_max": 26.0,
            "confirm": "rsi_turn",
            "rsi_len": 14,
            "rsi_os": 30.0,
            "sl_atr_mult": 1.8,
            "sl_floor": 0.006,
            "sl_cap": 0.025,
            "tp_mode": tp_mode,
            "rr": 2.0,
            "vwap_tp_frac": 0.90,
            "cooldown_bars": 8 * bars_per_h,
        }))

    # N2: Liquidity Sweep / Swing Failure Pattern (SFP) Reversal (30m, H1, H2)
    for tf, lb, wick, rvol, sl_mode, rr, use_rsi in itertools.product(
        ["30m", "H1", "H2"],
        [20, 36, 48],
        [0.45, 0.55],
        [1.3, 1.6],
        ["struct", "atr"],
        [2.0],
        [False, True],
    ):
        if sl_mode == "atr" and wick == 0.45:
            continue
        configs.append(("N2", "N2_SFP_SWEEP", {
            "timeframe": tf,
            "lookback": lb,
            "vol_win": 20,
            "wick_min": wick,
            "rvol_min": rvol,
            "min_pierce_atr": 0.05,
            "min_range_atr": 0.6,
            "sl_mode": sl_mode,
            "sl_atr_buf": 0.25,
            "sl_atr_mult": 1.6,
            "sl_floor": 0.006,
            "sl_cap": 0.025 if tf != "H2" else 0.030,
            "rr": rr,
            "use_rsi_filter": use_rsi,
            "rsi_extreme": 35.0,
            "cooldown_bars": {"30m": 12, "H1": 8, "H2": 6}[tf],
        }))

    # N3: Volatility Squeeze -> Volume-Thrust Breakout (30m, H2)
    for tf, sq_mode, min_sq, body_min, rvol, ema_t, rr in itertools.product(
        ["30m", "H2"],
        ["bb_kc", "bbw_pct"],
        [4, 8],
        [0.50],
        [1.3, 1.6],
        [False, True],
        [2.0, 2.5],
    ):
        configs.append(("N3", "N3_SQUEEZE_BREAKOUT", {
            "timeframe": tf,
            "bb_len": 20,
            "pct_win": 100,
            "squeeze_mode": sq_mode,
            "bb_mult": 2.0,
            "kc_mult": 1.5,
            "bbw_pct_max": 0.25,
            "min_squeeze_bars": min_sq,
            "body_min": body_min,
            "rvol_min": rvol,
            "use_ema_trend": ema_t,
            "ema_fast": 20,
            "ema_slow": 50,
            "sl_atr_mult": 1.6,
            "sl_floor": 0.006,
            "sl_cap": 0.025 if tf == "30m" else 0.032,
            "rr": rr,
            "cooldown_bars": 12 if tf == "30m" else 6,
        }))

    # N4: Deep Trend Pullback Exhaustion (30m, H1) with causal H4 trend
    for tf, (osc, os_lvl), reclaim, sl_mode, rr, h4_adx in itertools.product(
        ["30m", "H1"],
        [("rsi4", 15.0), ("rsi4", 20.0), ("willr14", 10.0)],
        ["prev_hl", "ema10"],
        ["atr", "pullback"],
        [2.0],
        [0.0, 20.0],
    ):
        configs.append(("N4", "N4_TREND_PULLBACK", {
            "timeframe": tf,
            "h4_ema_fast": 20,
            "h4_ema_slow": 50,
            "h4_adx_min": h4_adx,
            "require_h4_price": True,
            "osc": osc,
            "osc_os": os_lvl,
            "exh_window": 2,
            "reclaim": reclaim,
            "sl_mode": sl_mode,
            "sl_atr_mult": 1.6,
            "sl_floor": 0.006,
            "sl_cap": 0.025,
            "rr": rr,
            "cooldown_bars": 12 if tf == "30m" else 8,
        }))

    return configs


# Global worker cache
_W: dict[str, Any] = {}


def _init_worker() -> None:
    m1 = load_m1_arrays()
    funding = load_funding_arrays()
    m15_raw = load_m15_frames()
    m15_dv = {s: df.loc[df.index < HOLD_TS].copy() for s, df in m15_raw.items()}
    base_ledger = load_baseline_ledger(profile="STRESS")
    base_ledger = base_ledger.loc[base_ledger["entry_time_ms"] < HOLD_START_MS].copy()
    _W["m1"] = m1
    _W["funding"] = funding
    _W["m15_dv"] = m15_dv
    _W["base_ledger"] = base_ledger


def _eval_family_batch(tasks: list[tuple[int, str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    m1 = _W["m1"]
    funding = _W["funding"]
    m15_dv = _W["m15_dv"]
    base_ledger = _W["base_ledger"]
    out: list[dict[str, Any]] = []

    for idx, fam, reg_key, params in tasks:
        fn = INTRADAY_STRATEGY_REGISTRY[reg_key]
        for sym in SYMBOLS:
            p = dict(params)
            skey = f"{sym}/{fam}_{idx}"
            p["strategy_key"] = skey
            p["display_id"] = f"{fam}_{sym[:3]}_{p['timeframe']}_{idx}"
            sigs = fn(sym, m15_dv[sym], p)
            n_sig = len(sigs)
            if n_sig < 35:
                continue
            tr_s = simulate_signals(
                sigs,
                m1_by_sym=m1,
                funding_by_sym=funding,
                profile="STRESS",
                guard_mode="M0",
                end_ms_exclusive=HOLD_START_MS,
            )
            if tr_s.empty:
                continue
            ev = evaluate_trades_split(tr_s, m1, include_hold=False, compute_m2m=False)
            dv_t = ev["dev_val"]["trades"]
            if dv_t < 40:
                continue
            dev_net = ev["dev"]["net_own"]
            val_net = ev["val"]["net_own"]
            dev_pf = ev["dev"]["profit_factor"]
            val_pf = ev["val"]["profit_factor"]
            dv_net = ev["dev_val"]["net_own"]
            dv_pf = ev["dev_val"]["profit_factor"]
            dv_dd = ev["dev_val"]["closed_dd"]

            row: dict[str, Any] = {
                "idx": idx,
                "family": fam,
                "registry_key": reg_key,
                "symbol": sym,
                "timeframe": p["timeframe"],
                "params_json": json.dumps(params, sort_keys=True),
                "dv_trades": dv_t,
                "dev_trades": ev["dev"]["trades"],
                "val_trades": ev["val"]["trades"],
                "dev_net_s": dev_net,
                "val_net_s": val_net,
                "dv_net_s": dv_net,
                "dev_pf_s": dev_pf,
                "val_pf_s": val_pf,
                "dv_pf_s": dv_pf,
                "dv_dd_s": dv_dd,
                "dv_wr_s": ev["dev_val"]["win_rate_pct"],
                "buy_net_s": ev["dev_val"]["buy_net"],
                "sell_net_s": ev["dev_val"]["sell_net"],
                "m2m_dd_s": None,
                "net_over_m2m": None,
                "dev_net_b": None,
                "val_net_b": None,
                "corr_port": None,
                "max_corr": None,
                "max_corr_key": None,
                "max_ov": None,
                "max_ov_key": None,
                "pass_screen": False,
            }

            if dev_net > 0 and val_net > 0 and dev_pf >= 1.10 and val_pf >= 1.02:
                ev_m2m = evaluate_trades_split(tr_s, m1, include_hold=False, compute_m2m=True, m2m_step=15)
                m2m_dd = ev_m2m["dev_val"]["m2m_dd"]
                tr_b = simulate_signals(
                    sigs,
                    m1_by_sym=m1,
                    funding_by_sym=funding,
                    profile="BASE",
                    guard_mode="M0",
                    end_ms_exclusive=HOLD_START_MS,
                )
                ev_b = evaluate_trades_split(tr_b, m1, include_hold=False, compute_m2m=False)
                ind = compute_independence_vs_baseline(tr_s, base_ledger, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
                net_m2m = dv_net / m2m_dd if m2m_dd > 0 else 0.0
                row.update({
                    "m2m_dd_s": m2m_dd,
                    "net_over_m2m": net_m2m,
                    "dev_net_b": ev_b["dev"]["net_own"],
                    "val_net_b": ev_b["val"]["net_own"],
                    "corr_port": ind["corr_vs_portfolio"],
                    "max_corr": ind["max_corr_vs_existing"],
                    "max_corr_key": ind["max_corr_key"],
                    "max_ov": ind["max_overlap_vs_existing"],
                    "max_ov_key": ind["max_overlap_key"],
                })
                min_tr = 45 if (p["timeframe"] == "H2" and dv_pf >= 1.30 and net_m2m >= 2.0) else 60
                row["pass_screen"] = bool(
                    ev_b["dev"]["net_own"] > 0
                    and ev_b["val"]["net_own"] > 0
                    and dev_net > 0
                    and val_net > 0
                    and dev_pf >= 1.20
                    and val_pf >= 1.08
                    and dv_t >= min_tr
                    and m2m_dd <= 25.0
                    and net_m2m >= 1.5
                    and ind["max_corr_vs_existing"] < 0.45
                    and ind["max_overlap_vs_existing"] < 0.30
                    and ind["corr_vs_portfolio"] < 0.35
                )
            out.append(row)
    return out


def main() -> None:
    t0 = time.time()
    configs = build_grids()
    indexed = [(i, fam, rk, p) for i, (fam, rk, p) in enumerate(configs)]
    n_workers = max(1, min(6, (os.cpu_count() or 4) - 1))
    print(f"Screening {len(indexed)} configs x 2 symbols = {len(indexed)*2} runs on {n_workers} workers...", flush=True)

    # Split into chunks of 8 configs
    chunk_size = 8
    chunks = [indexed[i : i + chunk_size] for i in range(0, len(indexed), chunk_size)]
    all_rows: list[dict[str, Any]] = []
    done = 0
    with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker) as ex:
        futs = [ex.submit(_eval_family_batch, c) for c in chunks]
        for fut in as_completed(futs):
            res = fut.result()
            all_rows.extend(res)
            done += 1
            if done % 6 == 0 or done == len(chunks):
                print(f"  progress: {done}/{len(chunks)} chunks ({time.time()-t0:.1f}s), rows={len(all_rows)}", flush=True)

    df = pd.DataFrame(all_rows).sort_values(["family", "dv_net_s"], ascending=[True, False]).reset_index(drop=True)
    out_csv = LAB_DIR / "new_intraday_screen_raw.csv"
    df.to_csv(out_csv, index=False)
    print(f"\nDone in {time.time()-t0:.1f}s. Total active rows={len(df)} -> {out_csv}", flush=True)
    if df.empty:
        return

    print("\n=== BY FAMILY SUMMARY ===")
    for fam, g in df.groupby("family"):
        both_pos = int(((g["dev_net_s"] > 0) & (g["val_net_s"] > 0)).sum())
        passed = int(g["pass_screen"].sum())
        best = g.sort_values("dv_net_s", ascending=False).iloc[0]
        print(
            f"{fam}: total={len(g)}, both_DEV_VAL_pos={both_pos}, pass_screen={passed} | "
            f"best={best['symbol']} {best['timeframe']} tr={best['dv_trades']} "
            f"DEV={best['dev_net_s']:.2f}(PF={best['dev_pf_s']:.2f}) "
            f"VAL={best['val_net_s']:.2f}(PF={best['val_pf_s']:.2f})"
        )

    print("\n=== PASSING SCREEN CANDIDATES ===")
    ps = df[df["pass_screen"]].sort_values("dv_net_s", ascending=False)
    if ps.empty:
        print("(None passed all gates in Stage 1)")
    else:
        cols = ["idx", "family", "symbol", "timeframe", "dv_trades", "dev_net_s", "dev_pf_s", "val_net_s", "val_pf_s", "dv_net_s", "m2m_dd_s", "net_over_m2m", "corr_port", "max_corr", "max_ov"]
        print(ps[cols].head(30).to_string(index=False))

    print("\n=== TOP 5 PER FAMILY (both DEV & VAL > 0, else best DV Net) ===")
    for fam, g in df.groupby("family"):
        sub = g[(g["dev_net_s"] > 0) & (g["val_net_s"] > 0)]
        if sub.empty:
            sub = g
        sub = sub.sort_values("dv_net_s", ascending=False).head(5)
        cols = ["idx", "symbol", "timeframe", "dv_trades", "dev_net_s", "dev_pf_s", "val_net_s", "val_pf_s", "dv_net_s", "dv_dd_s", "m2m_dd_s", "corr_port", "max_corr", "max_ov", "pass_screen"]
        print(f"\n--- {fam} ---")
        print(sub[cols].to_string(index=False))


if __name__ == "__main__":
    main()
