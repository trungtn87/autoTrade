"""Compact, principled Stage 1 DEV+VAL screening for N5-N8 swing strategies.

HOLD (>= 2026-05-01 UTC) is strictly truncated out before signal generation and excluded
via end_ms_exclusive=HOLD_START_MS in simulate_signals.
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    DEV_START_MS,
    HOLD_START_MS,
    LAB_DIR,
    daily_pnl_series,
    evaluate_trades_split,
    load_baseline_ledger,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_swing import SWING_FAMILY_MAP

HOLD_CUT_TS = pd.Timestamp("2026-05-01T00:00:00Z")


def build_compact_grid() -> list[tuple[str, str, str, dict[str, Any], float | None]]:
    """Compact, economically motivated grids (~500-700 configs total)."""
    items: list[tuple[str, str, str, dict[str, Any], float | None]] = []
    symbols = ("BTC-USDT", "ETH-USDT")

    # N5: Pure Price-Action Range Contraction Breakout (NR7 / Inside-Bar) on H4, H6, H8
    for sym in symbols:
        for tf in ("H4", "H6", "H8"):
            # NR7 breakout
            for mode, rvol_min, sl_mult, rr in itertools.product(
                ("nr", "nr_vol"), (1.10, 1.30), (1.3,), (2.0, 2.5, 3.0)
            ):
                items.append(("N5", sym, tf, {
                    "timeframe": tf, "mode": mode, "nr_len": 7, "comp_bars": 1,
                    "body_min": 0.55, "rvol_min": rvol_min, "close_loc_min": 0.65,
                    "sl_atr_mult": sl_mult, "sl_min": 0.010, "sl_max": 0.035, "rr": rr,
                    "cooldown_bars": 3, "trend_filter": "none",
                }, None))
            # Inside-bar compression breakout
            for rvol_min, rr in itertools.product((1.05, 1.25), (2.0, 2.5, 3.0)):
                items.append(("N5", sym, tf, {
                    "timeframe": tf, "mode": "ib", "comp_bars": 1,
                    "body_min": 0.55, "rvol_min": rvol_min,
                    "sl_atr_mult": 1.3, "sl_min": 0.010, "sl_max": 0.035, "rr": rr,
                    "cooldown_bars": 3, "trend_filter": "none",
                }, None))

    # N6: Choppiness / Efficiency-Ratio Adaptive Band Mean-Reversion on H2, H4, H6
    for sym in symbols:
        for tf in ("H2", "H4", "H6"):
            # CHOP regime
            for band_type, band_mult, chop_min, confirm, rr in itertools.product(
                ("bb", "kc"), (0.0,), (55.0, 60.0), ("reject", "two_bar"), (1.8, 2.4)
            ):
                bm = 2.0 if band_type == "bb" else 1.6
                items.append(("N6", sym, tf, {
                    "timeframe": tf, "regime": "chop", "chop_min": chop_min,
                    "reg_len": 14, "band_type": band_type, "band_len": 20, "band_mult": bm,
                    "confirm": confirm, "wick_min": 0.40, "tp_mode": "rr", "rr": rr,
                    "sl_atr_mult": 1.3, "sl_min": 0.010, "sl_max": 0.035,
                    "cooldown_bars": 3, "reg_shift": 1,
                }, None))
            # ER regime
            for band_type, er_max, confirm, rr in itertools.product(
                ("bb", "kc"), (0.25, 0.33), ("reject", "two_bar"), (1.8, 2.4)
            ):
                bm = 2.0 if band_type == "bb" else 1.6
                items.append(("N6", sym, tf, {
                    "timeframe": tf, "regime": "er", "er_max": er_max,
                    "reg_len": 14, "band_type": band_type, "band_len": 20, "band_mult": bm,
                    "confirm": confirm, "wick_min": 0.40, "tp_mode": "rr", "rr": rr,
                    "sl_atr_mult": 1.3, "sl_min": 0.010, "sl_max": 0.035,
                    "cooldown_bars": 3, "reg_shift": 1,
                }, None))

    # N7: Impulse Bar + Shallow Flag Continuation on H2, H4, H6
    for sym in symbols:
        for tf in ("H2", "H4", "H6"):
            for imp_atr, imp_rvol, max_pb, cont_mode, rr in itertools.product(
                (1.3, 1.5), (1.3, 1.5), (2, 3), ("prev_hl", "dir_close"), (2.0, 2.5)
            ):
                items.append(("N7", sym, tf, {
                    "timeframe": tf, "imp_atr_mult": imp_atr, "imp_body_min": 0.55,
                    "imp_rvol_min": imp_rvol, "min_pb_bars": 1, "max_pb_bars": max_pb,
                    "hold_frac": 0.50, "pb_vol_ratio": 0.90, "cont_mode": cont_mode,
                    "hold_mode": "close", "sl_atr_mult": 1.4,
                    "sl_min": 0.010, "sl_max": 0.035, "rr": rr, "cooldown_bars": 3,
                    "trend_filter": "none",
                }, None))

    # N8: H6 Volatility-Normalized Breakout with Breakeven Protection
    for sym in symbols:
        tf = "H6"
        for chan_len, chan_mult, ratio_pair, rvol_min, rr, be_r in itertools.product(
            (14, 20), (1.5, 1.8), ((0.85, 1.45),), (0.0, 1.15), (2.0, 2.5, 3.0), (None, 0.50, 0.65)
        ):
            items.append(("N8", sym, tf, {
                "timeframe": tf, "channel": "atr_ema", "chan_len": chan_len, "chan_mult": chan_mult,
                "atr_fast": 7, "atr_slow": 28, "ratio_min": ratio_pair[0], "ratio_max": ratio_pair[1],
                "body_min": 0.45, "rvol_min": rvol_min, "fresh_cross": True,
                "sl_atr_mult": 1.4, "sl_min": 0.010, "sl_max": 0.035, "rr": rr,
                "cooldown_bars": 3, "trend_filter": "none",
            }, be_r))
        for chan_len, ratio_pair, rvol_min, rr, be_r in itertools.product(
            (10, 16, 22), ((0.85, 1.45),), (0.0, 1.15), (2.0, 2.5, 3.0), (None, 0.50, 0.65)
        ):
            items.append(("N8", sym, tf, {
                "timeframe": tf, "channel": "range", "chan_len": chan_len,
                "atr_fast": 7, "atr_slow": 28, "ratio_min": ratio_pair[0], "ratio_max": ratio_pair[1],
                "body_min": 0.45, "rvol_min": rvol_min, "fresh_cross": True,
                "sl_atr_mult": 1.4, "sl_min": 0.010, "sl_max": 0.035, "rr": rr,
                "cooldown_bars": 3, "trend_filter": "none",
            }, be_r))

    return items


def main() -> None:
    t_start = time.time()
    m1 = load_m1_arrays()
    m15_raw = load_m15_frames()
    m15 = {s: df.loc[df.index < HOLD_CUT_TS].copy() for s, df in m15_raw.items()}
    funding = load_funding_arrays()

    base = load_baseline_ledger("STRESS")
    base = base.loc[(base["entry_time_ms"] >= DEV_START_MS) & (base["entry_time_ms"] < HOLD_START_MS)].copy()
    sb_all = daily_pnl_series(base, DEV_START_MS, HOLD_START_MS)
    base_daily_map = {
        str(k): daily_pnl_series(g, DEV_START_MS, HOLD_START_MS)
        for k, g in base.groupby("strategy_key", sort=False)
    }

    grid = build_compact_grid()
    print(f"Total configs to screen: {len(grid)}", flush=True)

    grouped: dict[tuple[str, str, str, str], list[tuple[dict[str, Any], float | None]]] = {}
    for fam, sym, tf, p, be_r in grid:
        sig_p = {k: v for k, v in p.items() if k not in ("rr",)}
        key = (fam, sym, tf, json.dumps(sig_p, sort_keys=True))
        grouped.setdefault(key, []).append((p, be_r))

    print(f"Unique entry-rule signal sets: {len(grouped)}", flush=True)

    rows: list[dict[str, Any]] = []
    passed = 0
    for idx_g, ((fam, sym, tf, _), variants) in enumerate(grouped.items(), 1):
        fn = SWING_FAMILY_MAP[fam]
        min_tr = 60 if tf == "H2" else 40
        base_sigs = fn(sym, m15[sym], variants[0][0])
        if len(base_sigs) < min_tr:
            continue

        for p, be_r in variants:
            sigs = base_sigs.copy()
            sigs["tp_pct"] = sigs["sl_pct"] * float(p["rr"])
            trades = simulate_signals(
                sigs,
                m1_by_sym=m1,
                funding_by_sym=funding,
                profile="STRESS",
                guard_mode="M0",
                be_trigger_ratio=be_r,
                be_offset_pct=0.0012,
                end_ms_exclusive=HOLD_START_MS,
            )
            if len(trades) < min_tr:
                continue
            sp = evaluate_trades_split(trades, m1, include_hold=False, compute_m2m=False)
            d, v, dv = sp["dev"], sp["val"], sp["dev_val"]
            ok_pf = (d["net_own"] > 0 and v["net_own"] > 0 and d["profit_factor"] >= 1.20 and v["profit_factor"] >= 1.08)

            m2m_dd = np.nan
            ret_m2m = np.nan
            corr_port = np.nan
            max_corr = np.nan
            s1_ok = False
            if ok_pf:
                sp2 = evaluate_trades_split(trades, m1, include_hold=False, compute_m2m=True, m2m_step=15)
                m2m_dd = float(sp2["dev_val"]["m2m_dd"])
                ret_m2m = dv["net_own"] / m2m_dd if m2m_dd > 0 else 0.0
                sc = daily_pnl_series(trades, DEV_START_MS, HOLD_START_MS)
                corr_port = float(sc.corr(sb_all)) if sc.nunique() > 1 else 0.0
                max_corr = max(
                    (float(sc.corr(sg)) if (sc.nunique() > 1 and sg.nunique() > 1) else 0.0 for sg in base_daily_map.values()),
                    default=0.0,
                )
                s1_ok = (m2m_dd <= 25.0) and (ret_m2m >= 1.5) and (corr_port < 0.35) and (max_corr < 0.45)
                if s1_ok:
                    passed += 1

            rows.append({
                "family": fam, "symbol": sym, "timeframe": tf,
                "be_trigger_ratio": be_r, "params_json": json.dumps(p, sort_keys=True),
                "trades": dv["trades"], "dev_trades": d["trades"], "val_trades": v["trades"],
                "dev_net": round(d["net_own"], 4), "val_net": round(v["net_own"], 4), "dv_net": round(dv["net_own"], 4),
                "dev_pf": round(d["profit_factor"], 4), "val_pf": round(v["profit_factor"], 4), "dv_pf": round(dv["profit_factor"], 4),
                "dv_closed_dd": round(dv["closed_dd"], 4),
                "dv_m2m_dd": round(m2m_dd, 4) if np.isfinite(m2m_dd) else np.nan,
                "ret_m2m": round(ret_m2m, 4) if np.isfinite(ret_m2m) else np.nan,
                "buy_net": round(dv["buy_net"], 4), "sell_net": round(dv["sell_net"], 4),
                "corr_port": round(corr_port, 4) if np.isfinite(corr_port) else np.nan,
                "max_corr": round(max_corr, 4) if np.isfinite(max_corr) else np.nan,
                "ok_pf": ok_pf, "stage1_pass": s1_ok,
            })

        if idx_g % 40 == 0 or idx_g == len(grouped):
            print(f"  [{idx_g}/{len(grouped)}] elapsed={time.time()-t_start:.1f}s rows={len(rows)} s1_pass={passed}", flush=True)

    df = pd.DataFrame(rows)
    out_path = LAB_DIR / "stage1_swing_screen.csv"
    df.to_csv(out_path, index=False)
    print(f"\nDONE in {time.time()-t_start:.1f}s | rows={len(df)} | ok_pf={int(df['ok_pf'].sum()) if not df.empty else 0} | s1_pass={passed}", flush=True)
    if not df.empty:
        print("\n=== BEST 6 PER FAMILY (all rows sorted by dv_net) ===")
        for fam, grp in df.groupby("family"):
            print(f"\n--- {fam} (tested={len(grp)}, ok_pf={int(grp['ok_pf'].sum())}, s1_pass={int(grp['stage1_pass'].sum())}) ---")
            cols = ["symbol", "timeframe", "be_trigger_ratio", "trades", "dev_net", "val_net", "dv_net", "dev_pf", "val_pf", "dv_closed_dd", "dv_m2m_dd", "corr_port", "max_corr", "stage1_pass"]
            print(grp.sort_values("dv_net", ascending=False).head(6)[cols].to_string(index=False))


if __name__ == "__main__":
    main()
