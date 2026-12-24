"""Build frozen deliverables for Subagent C (New Intraday Strategy Builder).

Outputs (inside research/v3_plus49_opt_and_new_lab/):
1. new_intraday_selected.json
2. new_intraday_results.csv  (full combined audit of Stage 1 + Stage 2 + Stage 3)

Strict anti-overfit check: HOLD (>= 2026-05-01T00:00:00Z) is NEVER touched!
"""
from __future__ import annotations

import json
from typing import Any

import pandas as pd

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    DEV_START_MS,
    HOLD_START_MS,
    LAB_DIR,
    compute_independence_vs_baseline,
    daily_pnl_series,
    evaluate_trades_split,
    load_baseline_ledger,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    signed_position_overlap,
    simulate_signals,
    verify_causality,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_intraday import (
    INTRADAY_STRATEGY_REGISTRY,
)

HOLD_TS = pd.Timestamp("2026-05-01T00:00:00Z")
SENS_PERTURBATIONS = [(0.85, 1.0), (1.15, 1.0), (1.0, 0.85), (1.0, 1.15)]

FROZEN_SELECTED: list[dict[str, Any]] = [
    {
        "strategy_key": "ETH-USDT/N2_ETH_H2_LB48",
        "display_id": "N2_ETH_H2_LB48",
        "family": "N2_SFP_SWEEP",
        "registry_key": "N2_SFP_SWEEP",
        "symbol": "ETH-USDT",
        "timeframe": "H2",
        "guard_mode": "M3",
        "be_trigger_ratio": None,
        "be_offset_pct": 0.0012,
        "max_bars_held": None,
        "description": (
            "Liquidity Sweep / Swing Failure Pattern (SFP) reversal on ETH-USDT H2 (unoccupied TF). "
            "Fades intrabar pierces of prior 48-bar high/low that close back inside with >=50% rejection wick, "
            "range >=0.6*ATR, and RVOL >=1.6. ATR SL (1.6*ATR clamped [1.2%, 3.5%]), RR=2.5, Guard M3 (H1 proxy)."
        ),
        "params": {
            "timeframe": "H2",
            "lookback": 48,
            "vol_win": 20,
            "wick_min": 0.5,
            "rvol_min": 1.6,
            "min_pierce_atr": 0.05,
            "min_range_atr": 0.6,
            "sl_mode": "atr",
            "sl_atr_buf": 0.25,
            "sl_atr_mult": 1.6,
            "sl_floor": 0.012,
            "sl_cap": 0.035,
            "rr": 2.5,
            "use_rsi_filter": False,
            "rsi_extreme": 38.0,
            "cooldown_bars": 5,
        },
    },
    {
        "strategy_key": "ETH-USDT/N3_ETH_H2_BBKC12",
        "display_id": "N3_ETH_H2_BBKC12",
        "family": "N3_SQUEEZE_BREAKOUT",
        "registry_key": "N3_SQUEEZE_BREAKOUT",
        "symbol": "ETH-USDT",
        "timeframe": "H2",
        "guard_mode": "M3",
        "be_trigger_ratio": 0.6,
        "be_offset_pct": 0.0012,
        "max_bars_held": None,
        "description": (
            "Volatility Squeeze -> Volume-Thrust Breakout on ETH-USDT H2 (unoccupied TF). "
            "BB(20,2.0) strictly inside KC(20,1.5*ATR) for >=12 prior bars, breakout close outside BB "
            "with body ratio >=0.48 and RVOL >=1.4. ATR SL (2.0*ATR clamped [1.0%, 3.5%]), RR=3.0, "
            "BE trigger at 0.6*TP (+0.12% offset), Guard M3 (H1 proxy)."
        ),
        "params": {
            "timeframe": "H2",
            "bb_len": 20,
            "bb_mult": 2.0,
            "kc_mult": 1.5,
            "pct_win": 100,
            "squeeze_mode": "bb_kc",
            "bbw_pct_max": 0.25,
            "min_squeeze_bars": 12,
            "body_min": 0.48,
            "rvol_min": 1.4,
            "use_ema_trend": False,
            "ema_fast": 20,
            "ema_slow": 50,
            "sl_atr_mult": 2.0,
            "sl_floor": 0.01,
            "sl_cap": 0.035,
            "rr": 3.0,
            "cooldown_bars": 5,
        },
    },
    {
        "strategy_key": "BTC-USDT/N3_BTC_H2_BBKC12",
        "display_id": "N3_BTC_H2_BBKC12",
        "family": "N3_SQUEEZE_BREAKOUT",
        "registry_key": "N3_SQUEEZE_BREAKOUT",
        "symbol": "BTC-USDT",
        "timeframe": "H2",
        "guard_mode": "M1",
        "be_trigger_ratio": 0.6,
        "be_offset_pct": 0.0012,
        "max_bars_held": None,
        "description": (
            "Volatility Squeeze -> Volume-Thrust Breakout on BTC-USDT H2 (unoccupied TF, identical params to ETH N3). "
            "BB(20,2.0) strictly inside KC(20,1.5*ATR) for >=12 prior bars, breakout close outside BB "
            "with body ratio >=0.48 and RVOL >=1.4. ATR SL (2.0*ATR clamped [1.0%, 3.5%]), RR=3.0, "
            "BE trigger at 0.6*TP (+0.12% offset), Guard M1 (H1 proxy)."
        ),
        "params": {
            "timeframe": "H2",
            "bb_len": 20,
            "bb_mult": 2.0,
            "kc_mult": 1.5,
            "pct_win": 100,
            "squeeze_mode": "bb_kc",
            "bbw_pct_max": 0.25,
            "min_squeeze_bars": 12,
            "body_min": 0.48,
            "rvol_min": 1.4,
            "use_ema_trend": False,
            "ema_fast": 20,
            "ema_slow": 50,
            "sl_atr_mult": 2.0,
            "sl_floor": 0.01,
            "sl_cap": 0.035,
            "rr": 3.0,
            "cooldown_bars": 5,
        },
    },
    {
        "strategy_key": "BTC-USDT/N4_BTC_H1_RSI4",
        "display_id": "N4_BTC_H1_RSI4",
        "family": "N4_TREND_PULLBACK",
        "registry_key": "N4_TREND_PULLBACK",
        "symbol": "BTC-USDT",
        "timeframe": "H1",
        "guard_mode": "M2",
        "be_trigger_ratio": None,
        "be_offset_pct": 0.0012,
        "max_bars_held": None,
        "description": (
            "Deep Trend Pullback Exhaustion on BTC-USDT H1 with causal H4 EMA(20)/EMA(50) trend alignment "
            "(strictly closed H4 bars <= H1 close). Triggers on RSI(4) exhaustion (<=15 / >=85) within last 2 bars "
            "followed by reclaim close beyond prior bar high/low. Pullback SL clamped [0.8%, 3.0%], RR=2.6, Guard M2."
        ),
        "params": {
            "timeframe": "H1",
            "h4_ema_fast": 20,
            "h4_ema_slow": 50,
            "h4_adx_min": 0.0,
            "require_h4_price": True,
            "osc": "rsi4",
            "osc_os": 15.0,
            "exh_window": 2,
            "reclaim": "prev_hl",
            "sl_mode": "pullback",
            "sl_atr_mult": 1.8,
            "sl_floor": 0.008,
            "sl_cap": 0.03,
            "rr": 2.6,
            "cooldown_bars": 8,
        },
    },
]


def _round_dict(d: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, float):
            out[k] = round(v, 4)
        elif isinstance(v, dict):
            out[k] = _round_dict(v)
        else:
            out[k] = v
    return out


def main() -> None:
    m1 = load_m1_arrays()
    funding = load_funding_arrays()
    m15_raw = load_m15_frames()
    m15_dv = {s: df.loc[df.index < HOLD_TS].copy() for s, df in m15_raw.items()}
    m15_ind = load_m15_indicators(m15_dv)
    base_ledger = load_baseline_ledger(profile="STRESS")
    base_ledger = base_ledger.loc[base_ledger["entry_time_ms"] < HOLD_START_MS].copy()

    selected_out: list[dict[str, Any]] = []
    trades_by_id: dict[str, pd.DataFrame] = {}

    for cfg in FROZEN_SELECTED:
        skey = cfg["strategy_key"]
        did = cfg["display_id"]
        rkey = cfg["registry_key"]
        sym = cfg["symbol"]
        tf = cfg["timeframe"]
        gm = cfg["guard_mode"]
        be_r = cfg["be_trigger_ratio"]
        be_off = cfg["be_offset_pct"]
        mh = cfg["max_bars_held"]
        params = dict(cfg["params"])
        run_params = dict(params)
        run_params["strategy_key"] = skey
        run_params["display_id"] = did

        fn = INTRADAY_STRATEGY_REGISTRY[rkey]
        sigs = fn(sym, m15_dv[sym], run_params)

        # Simulate BASE and STRESS (exact M2M step=1)
        tr_b = simulate_signals(
            sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
            profile="BASE", guard_mode=gm, be_trigger_ratio=be_r, be_offset_pct=be_off,
            max_bars_held=mh, end_ms_exclusive=HOLD_START_MS,
        )
        tr_s = simulate_signals(
            sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
            profile="STRESS", guard_mode=gm, be_trigger_ratio=be_r, be_offset_pct=be_off,
            max_bars_held=mh, end_ms_exclusive=HOLD_START_MS,
        )
        ev_b = evaluate_trades_split(tr_b, m1, include_hold=False, compute_m2m=True, m2m_step=1)
        ev_s = evaluate_trades_split(tr_s, m1, include_hold=False, compute_m2m=True, m2m_step=1)
        ev_s["dev_val"]["net_over_m2m_dd"] = (
            ev_s["dev_val"]["net_own"] / ev_s["dev_val"]["m2m_dd"]
            if ev_s["dev_val"]["m2m_dd"] > 0 else 0.0
        )
        ev_b["dev_val"]["net_over_m2m_dd"] = (
            ev_b["dev_val"]["net_own"] / ev_b["dev_val"]["m2m_dd"]
            if ev_b["dev_val"]["m2m_dd"] > 0 else 0.0
        )

        ind = compute_independence_vs_baseline(tr_s, base_ledger, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
        caus_ok, caus_msg = verify_causality(lambda df_in, _fn=fn, _s=sym, _p=run_params: _fn(_s, df_in, _p), m15_dv[sym])

        sens_nets: dict[str, float] = {}
        sens_ok = True
        for tpm, slm in SENS_PERTURBATIONS:
            tr_p = simulate_signals(
                sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile="STRESS", guard_mode=gm, tp_mult=tpm, sl_mult=slm,
                be_trigger_ratio=be_r, be_offset_pct=be_off, max_bars_held=mh,
                end_ms_exclusive=HOLD_START_MS,
            )
            ev_p = evaluate_trades_split(tr_p, m1, include_hold=False, compute_m2m=False)
            sn = float(ev_p["dev_val"]["net_own"])
            sens_nets[f"tp{tpm}_sl{slm}"] = round(sn, 4)
            if sn <= 0:
                sens_ok = False

        # Hard assert all gates pass
        assert ev_b["dev"]["net_own"] > 0 and ev_b["val"]["net_own"] > 0
        assert ev_s["dev"]["net_own"] > 0 and ev_s["val"]["net_own"] > 0
        assert ev_s["dev"]["profit_factor"] >= 1.20 and ev_s["val"]["profit_factor"] >= 1.08
        assert ev_s["dev_val"]["trades"] >= 60
        assert ev_s["dev_val"]["m2m_dd"] <= 25.0
        assert ev_s["dev_val"]["net_over_m2m_dd"] >= 1.5
        assert ind["max_corr_vs_existing"] < 0.45
        assert ind["max_overlap_vs_existing"] < 0.30
        assert ind["corr_vs_portfolio"] < 0.35
        assert caus_ok, caus_msg
        assert sens_ok, f"Sensitivity fail: {sens_nets}"

        # Also store exit reason breakdown
        exit_counts = tr_s["exit_reason"].value_counts().to_dict()
        # Median bars held
        med_hold_h = float(tr_s["bars_held"].median() / 60.0)

        entry = {
            "strategy_key": skey,
            "display_id": did,
            "family": cfg["family"],
            "registry_key": rkey,
            "symbol": sym,
            "timeframe": tf,
            "params": params,
            "guard_mode": gm,
            "be_trigger_ratio": be_r,
            "be_offset_pct": be_off,
            "max_bars_held": mh,
            "description": cfg["description"],
            "dev_val_metrics": _round_dict({
                "BASE": ev_b,
                "STRESS": ev_s,
                "exit_reasons_stress": exit_counts,
                "median_hold_hours": med_hold_h,
                "raw_signals_dev_val": int(len(sigs)),
            }),
            "independence": _round_dict(ind),
            "causality_pass": bool(caus_ok),
            "causality_msg": caus_msg,
            "sensitivity_pass": bool(sens_ok),
            "sensitivity_dev_val_stress_net": sens_nets,
        }
        selected_out.append(entry)
        trades_by_id[did] = tr_s
        print(
            f"[VERIFIED] {did} ({sym} {tf} {gm} BE={be_r}) | "
            f"tr={ev_s['dev_val']['trades']} | "
            f"DEV={ev_s['dev']['net_own']:+.2f}(PF={ev_s['dev']['profit_factor']:.2f}) | "
            f"VAL={ev_s['val']['net_own']:+.2f}(PF={ev_s['val']['profit_factor']:.2f}) | "
            f"DV={ev_s['dev_val']['net_own']:+.2f}(PF={ev_s['dev_val']['profit_factor']:.2f}, WR={ev_s['dev_val']['win_rate_pct']:.1f}%) | "
            f"M2M_DD={ev_s['dev_val']['m2m_dd']:.2f} Net/M2M={ev_s['dev_val']['net_over_m2m_dd']:.2f} | "
            f"B={ev_s['dev_val']['buy_net']:+.2f} S={ev_s['dev_val']['sell_net']:+.2f} | "
            f"BASE DEV={ev_b['dev']['net_own']:+.2f} VAL={ev_b['val']['net_own']:+.2f} | "
            f"corr_port={ind['corr_vs_portfolio']:+.4f} max_c={ind['max_corr_vs_existing']:.4f} max_ov={ind['max_overlap_vs_existing']:.4f} | "
            f"exits={exit_counts} med_hold={med_hold_h:.1f}h"
        )

    # Combined 4-strategy portfolio check on DEV+VAL STRESS
    comb = pd.concat(list(trades_by_id.values()), ignore_index=True)
    ev_comb = evaluate_trades_split(comb, m1, include_hold=False, compute_m2m=True, m2m_step=1)
    ind_comb = compute_independence_vs_baseline(comb, base_ledger, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
    print(
        f"\n[COMBINED 4 NEW] tr={ev_comb['dev_val']['trades']} | "
        f"DEV={ev_comb['dev']['net_own']:+.2f}(PF={ev_comb['dev']['profit_factor']:.2f}) | "
        f"VAL={ev_comb['val']['net_own']:+.2f}(PF={ev_comb['val']['profit_factor']:.2f}) | "
        f"DV={ev_comb['dev_val']['net_own']:+.2f}(PF={ev_comb['dev_val']['profit_factor']:.2f}) | "
        f"M2M_DD={ev_comb['dev_val']['m2m_dd']:.2f} Net/M2M={ev_comb['dev_val']['net_own']/ev_comb['dev_val']['m2m_dd']:.2f} | "
        f"corr_port={ind_comb['corr_vs_portfolio']:+.4f}"
    )

    ids = list(trades_by_id.keys())
    print("\n[PAIRWISE MATRIX]")
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            sa = daily_pnl_series(trades_by_id[a], DEV_START_MS, HOLD_START_MS)
            sb = daily_pnl_series(trades_by_id[b], DEV_START_MS, HOLD_START_MS)
            corr = float(sa.corr(sb))
            ov = signed_position_overlap(trades_by_id[a], trades_by_id[b])
            print(f"  {a} vs {b}: corr={corr:+.3f}, overlap={ov:.3f}")

    # Save new_intraday_selected.json
    sel_path = LAB_DIR / "new_intraday_selected.json"
    with open(sel_path, "w", encoding="utf-8") as f:
        json.dump(selected_out, f, indent=2, ensure_ascii=False)
    print(f"\nSaved {sel_path} ({len(selected_out)} strategies)")

    # Build combined new_intraday_results.csv (all tested configs across Stage 1, 2, 3)
    parts: list[pd.DataFrame] = []
    for stage, fname in [
        ("STAGE1_SCREEN", "new_intraday_screen_raw.csv"),
        ("STAGE2_FOCUSED", "new_intraday_screen_v2.csv"),
        ("STAGE3_AUDIT", "new_intraday_audit.csv"),
    ]:
        p = LAB_DIR / fname
        if p.exists():
            df = pd.read_csv(p)
            df.insert(0, "stage", stage)
            parts.append(df)
    combined_csv = pd.concat(parts, ignore_index=True, sort=False)
    res_path = LAB_DIR / "new_intraday_results.csv"
    combined_csv.to_csv(res_path, index=False)
    print(f"Saved {res_path} ({len(combined_csv)} total rows across 3 stages)")


if __name__ == "__main__":
    main()
