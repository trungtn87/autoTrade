"""Stage 3 Deep Audit: exact M2M DD (step=1), Execution Guard M0/M1/M2/M3 check,
optional BE check for N3, causality truncation verification, +/-15% TP/SL sensitivity,
independence vs all 49 existing strategies, and pairwise deduplication.

HARD RULE: Everything strictly DEV+VAL (< 2026-05-01T00:00:00Z). HOLD is NEVER touched!
"""
from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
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

CANDIDATES: list[dict[str, Any]] = [
    # N1: VWAP Z-Score Mean-Reversion (near-misses -> test guard)
    {
        "tag": "N1_BTC_30m_VWSTD",
        "family": "N1",
        "registry_key": "N1_VWAP_ZSCORE",
        "symbol": "BTC-USDT",
        "params": {
            "adx_max": 24.0, "confirm": "rsi_turn", "cooldown_bars": 12,
            "norm_mode": "vw_std", "rr": 1.8, "rsi_len": 14, "rsi_os": 32.0,
            "sl_atr_mult": 1.8, "sl_cap": 0.03, "sl_floor": 0.012,
            "timeframe": "30m", "tp_mode": "rr", "vwap_hours": 48, "z_thresh": 2.2,
        },
        "test_be": [None],
    },
    {
        "tag": "N1_ETH_30m_ATRZ",
        "family": "N1",
        "registry_key": "N1_VWAP_ZSCORE",
        "symbol": "ETH-USDT",
        "params": {
            "adx_max": 24.0, "confirm": "rsi_turn", "cooldown_bars": 12,
            "norm_mode": "atr", "rr": 2.2, "rsi_len": 14, "rsi_os": 32.0,
            "sl_atr_mult": 1.8, "sl_cap": 0.03, "sl_floor": 0.008,
            "timeframe": "30m", "tp_mode": "rr", "vwap_hours": 24, "z_thresh": 2.8,
        },
        "test_be": [None],
    },
    # N2: Liquidity Sweep / SFP Reversal
    {
        "tag": "N2_ETH_H2_LB48",
        "family": "N2",
        "registry_key": "N2_SFP_SWEEP",
        "symbol": "ETH-USDT",
        "params": {
            "cooldown_bars": 5, "lookback": 48, "min_pierce_atr": 0.05,
            "min_range_atr": 0.6, "rr": 2.5, "rsi_extreme": 38.0,
            "rvol_min": 1.6, "sl_atr_buf": 0.25, "sl_atr_mult": 1.6,
            "sl_cap": 0.035, "sl_floor": 0.012, "sl_mode": "atr",
            "timeframe": "H2", "use_rsi_filter": False, "vol_win": 20, "wick_min": 0.5,
        },
        "test_be": [None],
    },
    {
        "tag": "N2_ETH_H2_LB60",
        "family": "N2",
        "registry_key": "N2_SFP_SWEEP",
        "symbol": "ETH-USDT",
        "params": {
            "cooldown_bars": 5, "lookback": 60, "min_pierce_atr": 0.05,
            "min_range_atr": 0.6, "rr": 2.5, "rsi_extreme": 38.0,
            "rvol_min": 1.6, "sl_atr_buf": 0.25, "sl_atr_mult": 1.6,
            "sl_cap": 0.035, "sl_floor": 0.012, "sl_mode": "atr",
            "timeframe": "H2", "use_rsi_filter": False, "vol_win": 20, "wick_min": 0.5,
        },
        "test_be": [None],
    },
    {
        "tag": "N2_BTC_H2_LB24",
        "family": "N2",
        "registry_key": "N2_SFP_SWEEP",
        "symbol": "BTC-USDT",
        "params": {
            "cooldown_bars": 5, "lookback": 24, "min_pierce_atr": 0.05,
            "min_range_atr": 0.6, "rr": 2.5, "rsi_extreme": 38.0,
            "rvol_min": 1.9, "sl_atr_buf": 0.25, "sl_atr_mult": 1.6,
            "sl_cap": 0.035, "sl_floor": 0.008, "sl_mode": "atr",
            "timeframe": "H2", "use_rsi_filter": True, "vol_win": 20, "wick_min": 0.5,
        },
        "test_be": [None],
    },
    # N3: Volatility Squeeze -> Volume-Thrust Breakout
    {
        "tag": "N3_ETH_H2_BBKC12",
        "family": "N3",
        "registry_key": "N3_SQUEEZE_BREAKOUT",
        "symbol": "ETH-USDT",
        "params": {
            "bb_len": 20, "bb_mult": 2.0, "bbw_pct_max": 0.25, "body_min": 0.48,
            "cooldown_bars": 5, "ema_fast": 20, "ema_slow": 50, "kc_mult": 1.5,
            "min_squeeze_bars": 12, "pct_win": 100, "rr": 3.0, "rvol_min": 1.4,
            "sl_atr_mult": 2.0, "sl_cap": 0.035, "sl_floor": 0.01,
            "squeeze_mode": "bb_kc", "timeframe": "H2", "use_ema_trend": False,
        },
        "test_be": [None, 0.5, 0.6],
    },
    {
        "tag": "N3_BTC_H2_BBKC12",
        "family": "N3",
        "registry_key": "N3_SQUEEZE_BREAKOUT",
        "symbol": "BTC-USDT",
        "params": {
            "bb_len": 20, "bb_mult": 2.0, "bbw_pct_max": 0.25, "body_min": 0.48,
            "cooldown_bars": 5, "ema_fast": 20, "ema_slow": 50, "kc_mult": 1.5,
            "min_squeeze_bars": 12, "pct_win": 100, "rr": 3.0, "rvol_min": 1.4,
            "sl_atr_mult": 2.0, "sl_cap": 0.035, "sl_floor": 0.01,
            "squeeze_mode": "bb_kc", "timeframe": "H2", "use_ema_trend": False,
        },
        "test_be": [None, 0.5, 0.6],
    },
    {
        "tag": "N3_ETH_30m_BBKC8",
        "family": "N3",
        "registry_key": "N3_SQUEEZE_BREAKOUT",
        "symbol": "ETH-USDT",
        "params": {
            "bb_len": 20, "bb_mult": 2.0, "bbw_pct_max": 0.22, "body_min": 0.55,
            "cooldown_bars": 12, "ema_fast": 20, "ema_slow": 50, "kc_mult": 1.5,
            "min_squeeze_bars": 8, "pct_win": 100, "rr": 2.8, "rvol_min": 1.4,
            "sl_atr_mult": 2.0, "sl_cap": 0.03, "sl_floor": 0.01,
            "squeeze_mode": "bb_kc", "timeframe": "30m", "use_ema_trend": True,
        },
        "test_be": [None, 0.5, 0.6],
    },
    # N4: Deep Trend Pullback Exhaustion (causal H4 trend)
    {
        "tag": "N4_BTC_H1_RSI4",
        "family": "N4",
        "registry_key": "N4_TREND_PULLBACK",
        "symbol": "BTC-USDT",
        "params": {
            "cooldown_bars": 8, "exh_window": 2, "h4_adx_min": 0.0,
            "h4_ema_fast": 20, "h4_ema_slow": 50, "osc": "rsi4", "osc_os": 15.0,
            "reclaim": "prev_hl", "require_h4_price": True, "rr": 2.6,
            "sl_atr_mult": 1.8, "sl_cap": 0.03, "sl_floor": 0.008,
            "sl_mode": "pullback", "timeframe": "H1",
        },
        "test_be": [None],
    },
    {
        "tag": "N4_BTC_H1_WILLR14",
        "family": "N4",
        "registry_key": "N4_TREND_PULLBACK",
        "symbol": "BTC-USDT",
        "params": {
            "cooldown_bars": 8, "exh_window": 2, "h4_adx_min": 0.0,
            "h4_ema_fast": 20, "h4_ema_slow": 50, "osc": "willr14", "osc_os": 15.0,
            "reclaim": "prev_hl", "require_h4_price": True, "rr": 2.6,
            "sl_atr_mult": 1.8, "sl_cap": 0.03, "sl_floor": 0.008,
            "sl_mode": "pullback", "timeframe": "H1",
        },
        "test_be": [None],
    },
]

SENS_PERTURBATIONS = [(0.85, 1.0), (1.15, 1.0), (1.0, 0.85), (1.0, 1.15)]


def main() -> None:
    t0 = time.time()
    m1 = load_m1_arrays()
    funding = load_funding_arrays()
    m15_raw = load_m15_frames()
    m15_dv = {s: df.loc[df.index < HOLD_TS].copy() for s, df in m15_raw.items()}
    m15_ind = load_m15_indicators(m15_dv)
    base_ledger = load_baseline_ledger(profile="STRESS")
    base_ledger = base_ledger.loc[base_ledger["entry_time_ms"] < HOLD_START_MS].copy()
    print(f"Loaded data & indicators in {time.time()-t0:.1f}s (M15 strictly < HOLD)\n", flush=True)

    audit_rows: list[dict[str, Any]] = []
    passing_trades: dict[str, pd.DataFrame] = {}
    passing_meta: dict[str, dict[str, Any]] = {}

    for c in CANDIDATES:
        tag = c["tag"]
        fam = c["family"]
        rkey = c["registry_key"]
        sym = c["symbol"]
        params = dict(c["params"])
        skey = f"{sym}/{tag}"
        params["strategy_key"] = skey
        params["display_id"] = tag
        tf = params["timeframe"]
        fn = INTRADAY_STRATEGY_REGISTRY[rkey]
        sigs = fn(sym, m15_dv[sym], params)

        print(f"================ {tag} ({sym} {tf}, raw_sigs={len(sigs)}) ================", flush=True)

        # 1. Causality check
        caus_ok, caus_msg = verify_causality(lambda df_in, _fn=fn, _s=sym, _p=params: _fn(_s, df_in, _p), m15_dv[sym])
        print(f"  Causality: {caus_ok} ({caus_msg})")

        # 2. Evaluate M0 + optional BE, then guards M1/M2/M3
        tr_m0_base = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="STRESS", guard_mode="M0", end_ms_exclusive=HOLD_START_MS)
        ev_m0 = evaluate_trades_split(tr_m0_base, m1, include_hold=False, compute_m2m=True, m2m_step=1)
        m0_trades = ev_m0["dev_val"]["trades"]
        m0_dv_net = ev_m0["dev_val"]["net_own"]
        print(f"  M0 (BE=None): tr={m0_trades} DEV={ev_m0['dev']['net_own']:+.2f}(PF={ev_m0['dev']['profit_factor']:.2f}) VAL={ev_m0['val']['net_own']:+.2f}(PF={ev_m0['val']['profit_factor']:.2f}) DV={m0_dv_net:+.2f} M2M_DD={ev_m0['dev_val']['m2m_dd']:.2f} Net/DD={m0_dv_net/max(ev_m0['dev_val']['m2m_dd'],1e-9):.2f}")

        # Optional BE check for N3
        best_be = None
        best_be_net = m0_dv_net
        for be in c["test_be"]:
            if be is None:
                continue
            tr_be = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="STRESS", guard_mode="M0", be_trigger_ratio=be, be_offset_pct=0.0012, end_ms_exclusive=HOLD_START_MS)
            ev_be = evaluate_trades_split(tr_be, m1, include_hold=False, compute_m2m=True, m2m_step=1)
            print(f"  M0 (BE={be:.1f}): tr={ev_be['dev_val']['trades']} DEV={ev_be['dev']['net_own']:+.2f}(PF={ev_be['dev']['profit_factor']:.2f}) VAL={ev_be['val']['net_own']:+.2f}(PF={ev_be['val']['profit_factor']:.2f}) DV={ev_be['dev_val']['net_own']:+.2f} M2M_DD={ev_be['dev_val']['m2m_dd']:.2f}")
            if ev_be["dev_val"]["net_own"] > best_be_net and ev_be["dev"]["net_own"] > 0 and ev_be["val"]["net_own"] > 0:
                best_be = be
                best_be_net = ev_be["dev_val"]["net_own"]

        # Guard upgrade check (keep only if improves DEV+VAL STRESS without >10% trade drop)
        guard_modes = ["M0", "M1", "M2", "M3"] if tf != "M15" else ["M0"]
        chosen_gm = "M0"
        chosen_tr_s = None
        chosen_ev_s = None
        best_gm_net = -1e9
        ref_tr_s = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="STRESS", guard_mode="M0", be_trigger_ratio=best_be, be_offset_pct=0.0012, end_ms_exclusive=HOLD_START_MS)
        ref_ev_s = evaluate_trades_split(ref_tr_s, m1, include_hold=False, compute_m2m=True, m2m_step=1)
        ref_trades = ref_ev_s["dev_val"]["trades"]
        ref_dv_net = ref_ev_s["dev_val"]["net_own"]

        gm_results = {}
        for gm in guard_modes:
            tr_g = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="STRESS", guard_mode=gm, be_trigger_ratio=best_be, be_offset_pct=0.0012, end_ms_exclusive=HOLD_START_MS)
            ev_g = evaluate_trades_split(tr_g, m1, include_hold=False, compute_m2m=True, m2m_step=1)
            gt = ev_g["dev_val"]["trades"]
            gn = ev_g["dev_val"]["net_own"]
            gmdd = ev_g["dev_val"]["m2m_dd"]
            drop_pct = (1.0 - gt / ref_trades) * 100.0 if ref_trades > 0 else 0.0
            gm_results[gm] = (tr_g, ev_g, drop_pct)
            print(f"  Guard {gm} (BE={best_be}): tr={gt} (drop={drop_pct:.1f}%) DEV={ev_g['dev']['net_own']:+.2f}(PF={ev_g['dev']['profit_factor']:.2f}) VAL={ev_g['val']['net_own']:+.2f}(PF={ev_g['val']['profit_factor']:.2f}) DV={gn:+.2f} M2M_DD={gmdd:.2f} Net/DD={gn/max(gmdd,1e-9):.2f}")

            if gm == "M0":
                chosen_gm, chosen_tr_s, chosen_ev_s, best_gm_net = "M0", tr_g, ev_g, gn
            else:
                if drop_pct <= 10.0 and gn > best_gm_net and ev_g["dev"]["net_own"] > 0 and ev_g["val"]["net_own"] > 0:
                    chosen_gm, chosen_tr_s, chosen_ev_s, best_gm_net = gm, tr_g, ev_g, gn

        print(f"  --> Selected guard={chosen_gm}, be_trigger_ratio={best_be}")

        # 3. BASE simulation on chosen config
        tr_b = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="BASE", guard_mode=chosen_gm, be_trigger_ratio=best_be, be_offset_pct=0.0012, end_ms_exclusive=HOLD_START_MS)
        ev_b = evaluate_trades_split(tr_b, m1, include_hold=False, compute_m2m=False)

        # 4. Independence vs all 49 existing strategies
        ind = compute_independence_vs_baseline(chosen_tr_s, base_ledger, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
        print(f"  Independence: corr_port={ind['corr_vs_portfolio']:.4f}, max_corr={ind['max_corr_vs_existing']:.4f} ({ind['max_corr_key']}), max_ov={ind['max_overlap_vs_existing']:.4f} ({ind['max_overlap_key']}), max_lj={ind['max_loss_jaccard_vs_existing']:.4f}")

        # 5. +/-15% TP/SL Sensitivity Test on DEV+VAL STRESS
        sens_nets = {}
        sens_ok = True
        for tpm, slm in SENS_PERTURBATIONS:
            tr_p = simulate_signals(sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile="STRESS", guard_mode=chosen_gm, tp_mult=tpm, sl_mult=slm, be_trigger_ratio=best_be, be_offset_pct=0.0012, end_ms_exclusive=HOLD_START_MS)
            ev_p = evaluate_trades_split(tr_p, m1, include_hold=False, compute_m2m=False)
            sn = ev_p["dev_val"]["net_own"]
            sens_nets[f"tp{tpm}_sl{slm}"] = round(sn, 4)
            if sn <= 0:
                sens_ok = False
        print(f"  Sensitivity (±15%): {sens_nets} -> {'PASS' if sens_ok else 'FAIL'}")

        # 6. Full Gate Check
        dev_s = chosen_ev_s["dev"]
        val_s = chosen_ev_s["val"]
        dv_s = chosen_ev_s["dev_val"]
        net_m2m = dv_s["net_own"] / dv_s["m2m_dd"] if dv_s["m2m_dd"] > 0 else 0.0
        min_tr = 45 if (tf == "H2" and dv_s["profit_factor"] >= 1.30 and net_m2m >= 2.0) else 60

        gates = {
            "base_dev_val_pos": ev_b["dev"]["net_own"] > 0 and ev_b["val"]["net_own"] > 0,
            "stress_dev_val_pos": dev_s["net_own"] > 0 and val_s["net_own"] > 0,
            "dev_pf_120": dev_s["profit_factor"] >= 1.20,
            "val_pf_108": val_s["profit_factor"] >= 1.08,
            "min_trades": dv_s["trades"] >= min_tr,
            "net_over_m2m_15": net_m2m >= 1.5,
            "m2m_dd_le_25": dv_s["m2m_dd"] <= 25.0,
            "max_corr_lt_045": ind["max_corr_vs_existing"] < 0.45,
            "max_ov_lt_030": ind["max_overlap_vs_existing"] < 0.30,
            "corr_port_lt_035": ind["corr_vs_portfolio"] < 0.35,
            "causality_pass": caus_ok,
            "sensitivity_pass": sens_ok,
        }
        all_pass = all(gates.values())
        failed = [k for k, v in gates.items() if not v]
        print(f"  GATES: {'*** PASS ALL ***' if all_pass else 'FAIL -> ' + ', '.join(failed)}\n")

        row = {
            "tag": tag, "family": fam, "registry_key": rkey, "symbol": sym, "timeframe": tf,
            "guard_mode": chosen_gm, "be_trigger_ratio": best_be,
            "dev_net_b": ev_b["dev"]["net_own"], "val_net_b": ev_b["val"]["net_own"],
            "dv_trades": dv_s["trades"], "dev_trades": dev_s["trades"], "val_trades": val_s["trades"],
            "dev_net_s": dev_s["net_own"], "dev_pf_s": dev_s["profit_factor"],
            "val_net_s": val_s["net_own"], "val_pf_s": val_s["profit_factor"],
            "dv_net_s": dv_s["net_own"], "dv_pf_s": dv_s["profit_factor"],
            "dv_wr_s": dv_s["win_rate_pct"], "closed_dd_s": dv_s["closed_dd"],
            "m2m_dd_s": dv_s["m2m_dd"], "net_over_m2m": net_m2m,
            "buy_net_s": dv_s["buy_net"], "sell_net_s": dv_s["sell_net"],
            "corr_port": ind["corr_vs_portfolio"],
            "max_corr": ind["max_corr_vs_existing"], "max_corr_key": ind["max_corr_key"],
            "max_ov": ind["max_overlap_vs_existing"], "max_ov_key": ind["max_overlap_key"],
            "causality_pass": caus_ok, "sensitivity_pass": sens_ok,
            "sens_json": json.dumps(sens_nets),
            "pass_all": all_pass, "failed_gates": ",".join(failed),
            "params_json": json.dumps(c["params"], sort_keys=True),
        }
        audit_rows.append(row)
        if all_pass:
            passing_trades[tag] = chosen_tr_s
            passing_meta[tag] = row

    # Pairwise dedup matrix among passing candidates
    ptags = list(passing_trades.keys())
    if len(ptags) > 1:
        print("=== PAIRWISE DEDUP MATRIX (Pearson / Signed Overlap) ===")
        for i in range(len(ptags)):
            for j in range(i + 1, len(ptags)):
                a, b = ptags[i], ptags[j]
                sa = daily_pnl_series(passing_trades[a], DEV_START_MS, HOLD_START_MS)
                sb = daily_pnl_series(passing_trades[b], DEV_START_MS, HOLD_START_MS)
                corr = float(sa.corr(sb)) if (sa.nunique() > 1 and sb.nunique() > 1) else 0.0
                ov = signed_position_overlap(passing_trades[a], passing_trades[b])
                dup = "DUP!" if (corr >= 0.55 or ov >= 0.40) else "ok"
                print(f"  {a} vs {b}: corr={corr:.3f}, ov={ov:.3f} -> {dup}")

    pd.DataFrame(audit_rows).to_csv(LAB_DIR / "new_intraday_audit.csv", index=False)
    print(f"\nAudit complete in {time.time()-t0:.1f}s -> new_intraday_audit.csv")


if __name__ == "__main__":
    main()
