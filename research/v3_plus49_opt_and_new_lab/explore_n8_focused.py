"""Focused Stage 1b check for N8 (H6 Volatility-Normalized Breakout with BE Protection).

HOLD (>= 2026-05-01 UTC) is strictly truncated out before signal generation and excluded
via end_ms_exclusive=HOLD_START_MS.
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from pathlib import Path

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
from research.v3_plus49_opt_and_new_lab.new_strategies_swing import n8_h6_vol_breakout

HOLD_CUT_TS = pd.Timestamp("2026-05-01T00:00:00Z")


def main() -> None:
    t0 = time.time()
    m1 = load_m1_arrays()
    m15 = {s: d.loc[d.index < HOLD_CUT_TS].copy() for s, d in load_m15_frames().items()}
    funding = load_funding_arrays()

    base = load_baseline_ledger("STRESS")
    base = base.loc[(base["entry_time_ms"] >= DEV_START_MS) & (base["entry_time_ms"] < HOLD_START_MS)].copy()
    sb_all = daily_pnl_series(base, DEV_START_MS, HOLD_START_MS)
    base_daily_map = {
        str(k): daily_pnl_series(g, DEV_START_MS, HOLD_START_MS)
        for k, g in base.groupby("strategy_key", sort=False)
    }

    rows = []
    # Focused principled H6 grid: tighter SL (clamped <=0.025 or 0.030), stronger vol gate & BE
    for sym in ("BTC-USDT", "ETH-USDT"):
        for channel, chan_len, chan_mult, ratio_pair, body_min, rvol_min, cd in itertools.chain(
            itertools.product(
                ("atr_ema",), (16, 22), (1.8, 2.2), ((0.90, 1.40),), (0.50,), (0.0, 1.15), (4, 6)
            ),
            itertools.product(
                ("range",), (14, 20, 28), (0.0,), ((0.90, 1.40), (0.95, 1.35)), (0.50,), (1.0, 1.25), (4, 6)
            ),
        ):
            p_base = {
                "timeframe": "H6", "channel": channel, "chan_len": chan_len, "chan_mult": chan_mult,
                "atr_fast": 7, "atr_slow": 28, "ratio_min": ratio_pair[0], "ratio_max": ratio_pair[1],
                "body_min": body_min, "rvol_min": rvol_min, "fresh_cross": True,
                "sl_atr_mult": 1.1, "sl_min": 0.010, "sl_max": 0.025, "rr": 2.5,
                "cooldown_bars": cd, "trend_filter": "none",
            }
            base_sigs = n8_h6_vol_breakout(sym, m15[sym], p_base)
            if len(base_sigs) < 40:
                continue
            for rr, be_r in itertools.product((2.0, 2.5, 3.0), (None, 0.50, 0.65)):
                p = dict(p_base)
                p["rr"] = rr
                sigs = base_sigs.copy()
                sigs["tp_pct"] = sigs["sl_pct"] * rr
                tr = simulate_signals(
                    sigs, m1_by_sym=m1, funding_by_sym=funding,
                    profile="STRESS", guard_mode="M0",
                    be_trigger_ratio=be_r, be_offset_pct=0.0012,
                    end_ms_exclusive=HOLD_START_MS,
                )
                if len(tr) < 40:
                    continue
                sp = evaluate_trades_split(tr, m1, include_hold=False, compute_m2m=False)
                d, v, dv = sp["dev"], sp["val"], sp["dev_val"]
                ok_pf = (d["net_own"] > 0 and v["net_own"] > 0 and d["profit_factor"] >= 1.20 and v["profit_factor"] >= 1.08)
                m2m_dd = ret_m2m = corr_port = max_corr = np.nan
                s1_ok = False
                if ok_pf:
                    sp2 = evaluate_trades_split(tr, m1, include_hold=False, compute_m2m=True, m2m_step=15)
                    m2m_dd = float(sp2["dev_val"]["m2m_dd"])
                    ret_m2m = dv["net_own"] / m2m_dd if m2m_dd > 0 else 0.0
                    sc = daily_pnl_series(tr, DEV_START_MS, HOLD_START_MS)
                    corr_port = float(sc.corr(sb_all)) if sc.nunique() > 1 else 0.0
                    max_corr = max(
                        (float(sc.corr(sg)) if (sc.nunique() > 1 and sg.nunique() > 1) else 0.0 for sg in base_daily_map.values()),
                        default=0.0,
                    )
                    s1_ok = (m2m_dd <= 25.0) and (ret_m2m >= 1.5) and (corr_port < 0.35) and (max_corr < 0.45)
                rows.append({
                    "family": "N8", "symbol": sym, "timeframe": "H6",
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

    df = pd.DataFrame(rows)
    df.to_csv(LAB_DIR / "stage1b_n8_screen.csv", index=False)
    print(f"DONE in {time.time()-t0:.1f}s | rows={len(df)} | ok_pf={int(df['ok_pf'].sum()) if not df.empty else 0} | s1_pass={int(df['stage1_pass'].sum()) if not df.empty else 0}", flush=True)
    if not df.empty:
        cols = ["symbol", "be_trigger_ratio", "trades", "dev_net", "val_net", "dv_net", "dev_pf", "val_pf", "dv_m2m_dd", "ret_m2m", "buy_net", "sell_net", "corr_port", "max_corr", "ok_pf", "stage1_pass"]
        print("\n=== N8 TOP 12 (ok_pf first, then dv_net) ===")
        print(df.sort_values(["stage1_pass", "ok_pf", "dv_net"], ascending=[False, False, False]).head(12)[cols].to_string(index=False))
        ps = df[df["stage1_pass"]].sort_values("dv_net", ascending=False)
        if not ps.empty:
            print("\n=== N8 PASS PARAMS ===")
            for _, r in ps.head(3).iterrows():
                print(r.symbol, r.be_trigger_ratio, r.params_json)


if __name__ == "__main__":
    main()
