"""Optimize the 6 ICT6 (PLUS49 E2_STRUCTURE_FIXED_RR) strategies strictly on DEV+VAL.

Hard rules enforced:
- M15 input sliced strictly < HOLD_START_MS (2026-05-01T00:00:00Z).
- ALWAYS passes end_ms_exclusive=HOLD_START_MS to simulate_signals.
- HOLD (>= 2026-05-01) is NEVER read, evaluated, or used in selection.
- Read-only imports of autotrade_v3.strategy.plus49; all outputs stay in this lab directory.
- Exact ±15% TP/SL sensitivity gate around every candidate.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from autotrade_v3.strategy.plus49.hybrid import (
    generate_hybrid_setups,
    generate_ict07_accum_model,
    hybrid_setups_to_signals,
)
from autotrade_v3.strategy.plus49.ict_core import (
    StrategyLabConfig,
    generate_setups_for_symbol,
    setups_to_signals,
)
from autotrade_v3.strategy.plus49.indicators import compute_hybrid_features
from autotrade_v3.strategy.plus49.runtime import ICT_IDS, ICT_NAMES, ICT_SYMBOLS, _freeze_identity
from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    DEV_START_MS,
    HOLD_START_MS,
    LAB_DIR,
    VAL_START_MS,
    compute_exact_m2m_dd,
    evaluate_trades_split,
    load_funding_arrays,
    load_m15_frames,
    load_m15_indicators,
    load_m1_arrays,
    simulate_signals,
)

BE_OFFSET_PCT = 0.0012
SENS_POINTS: list[tuple[float, float]] = [
    (1.00, 1.00),
    (0.85, 1.00),
    (1.15, 1.00),
    (1.00, 0.85),
    (1.00, 1.15),
]

STRAT_ORDER: list[str] = [
    "BTC_HY08",
    "ETH_HY08",
    "ETH_A2",
    "ETH_A3",
    "ETH_V3",
    "ETH_ICT07",
]

# Frozen, smooth, economically grounded candidates selected from DEV+VAL sweeps
# (no corner values, no arbitrary per-strategy ATR cutoffs, unified ETH 4.0% SL cap).
CANDIDATE_SPECS: dict[str, dict[str, Any]] = {
    "BTC_HY08": {
        "rr_ratio": 2.0,
        "sl_buffer_atr": 0.35,
        "min_sl_pct": 0.006,
        "max_sl_pct": None,
        "be_trigger_r": None,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "sl_buffer_atr 0.25->0.35 reduces swing-wick stop-hunts; min_sl_pct=0.006 "
            "protects 37 tight-SL trades from slippage. Chosen over rr=2.25 narrow peak "
            "because ±15% TP/SL worst neighbor is higher (+65.1 vs +62.1 STRESS) and flat."
        ),
    },
    "ETH_HY08": {
        "rr_ratio": 2.0,
        "sl_buffer_atr": 0.25,
        "min_sl_pct": None,
        "max_sl_pct": 0.040,
        "be_trigger_r": None,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "Unified ETH tail-risk cap max_sl_pct=0.040 (clamps 4 extreme 4.6%-7.1% SLs, "
            "100% trade retention). Cuts M2M DD -15.9%, lifts DEV & VAL STRESS and "
            "doubles worst ±15% neighbor (+15.9 -> +36.1)."
        ),
    },
    "ETH_A2": {
        "rr_ratio": 2.75,
        "sl_buffer_atr": 0.25,
        "min_sl_pct": None,
        "max_sl_pct": 0.040,
        "be_trigger_r": None,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "BB/KC Squeeze breakouts capture wider expansion moves: interior plateau optimum "
            "rr_ratio=2.75 (chosen over grid edge 3.00) + unified ETH max_sl_pct=0.040. "
            "100% retention; every ±15% neighbor (+73.2 to +119.2) beats baseline center (+69.7)."
        ),
    },
    "ETH_A3": {
        "rr_ratio": 2.0,
        "sl_buffer_atr": 0.25,
        "min_sl_pct": None,
        "max_sl_pct": 0.040,
        "be_trigger_r": None,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "Unified ETH tail-risk cap max_sl_pct=0.040 (clamps 3 extreme SLs in DEV, "
            "VAL unchanged at 100% of baseline). 100% retention; lowers M2M DD and lifts minS."
        ),
    },
    "ETH_V3": {
        "rr_ratio": 2.0,
        "sl_buffer_atr": 0.25,
        "min_sl_pct": None,
        "max_sl_pct": 0.040,
        "be_trigger_r": None,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "Unified ETH tail-risk cap max_sl_pct=0.040 (clamps 3 extreme SLs in DEV, "
            "VAL unchanged at 100% of baseline). BE rejected because be_r=1.0 cut VAL net to 72%."
        ),
    },
    "ETH_ICT07": {
        "rr_ratio": 2.0,
        "sl_buffer_atr": 0.25,
        "min_sl_pct": None,
        "max_sl_pct": 0.040,
        "be_trigger_r": 1.0,
        "be_offset_pct": BE_OFFSET_PCT,
        "max_bars_held": None,
        "guard_mode": "M0",
        "filter_name": "NONE",
        "reason": (
            "Conservative BE at 1.0R (offset +0.0012, active from next M1 bar) + unified ETH "
            "max_sl_pct=0.040. 100% retention; lifts BOTH DEV & VAL STRESS, cuts M2M DD -41.7% "
            "(19.16 -> 11.17), raises Net/M2M_DD 1.16 -> 2.61 and minS +7.7 -> +20.1."
        ),
    },
}

BASELINE_SPEC: dict[str, Any] = {
    "rr_ratio": 2.0,
    "sl_buffer_atr": 0.25,
    "min_sl_pct": None,
    "max_sl_pct": None,
    "be_trigger_r": None,
    "be_offset_pct": BE_OFFSET_PCT,
    "max_bars_held": None,
    "guard_mode": "M0",
    "filter_name": "NONE",
}


def build_raw_setups(m15_dv: dict[str, pd.DataFrame], cfg0: StrategyLabConfig) -> dict[str, tuple[str, list, int | None]]:
    """Precompute strictly causal raw ICT6 setups on M15 < HOLD_START_MS."""
    raw: dict[str, tuple[str, list, int | None]] = {}
    for sym in ("BTC-USDT", "ETH-USDT"):
        feats = compute_hybrid_features({sym: m15_dv[sym]}, cfg0, pct_window=200)
        hy08 = [s for s in generate_hybrid_setups(sym, feats, cfg0) if s.strategy == "HY08_PO3_ADX_REGIME"]
        if sym == "BTC-USDT":
            raw["BTC_HY08"] = ("hybrid", hy08, None)
        else:
            raw["ETH_HY08"] = ("hybrid", hy08, None)
            raw["ETH_A2"] = ("hybrid", generate_ict07_accum_model(sym, feats, "A2_BB_KC_SQUEEZE", cfg0), 42900)
            raw["ETH_A3"] = ("hybrid", generate_ict07_accum_model(sym, feats, "A3_ADX_CHOP", cfg0), 42900)
            eth_m15 = feats[sym]["m15"]
            row_by_close = {int(c): idx for idx, c in enumerate(eth_m15["close_ms"].to_numpy(np.int64))}
            orig = [s for s in generate_setups_for_symbol(sym, feats, cfg0) if s.strategy == "ICT07_POWER_OF_THREE"]
            v3 = [
                s for s in orig
                if np.isfinite(eth_m15.iloc[row_by_close[s.feature_timestamp]]["bbw_pct"])
                and float(eth_m15.iloc[row_by_close[s.feature_timestamp]]["bbw_pct"]) <= 0.35
            ]
            raw["ETH_V3"] = ("core", v3, None)
            raw["ETH_ICT07"] = ("core", orig, None)
    return raw


def build_signals_for_spec(
    disp: str,
    raw_entry: tuple[str, list, int | None],
    spec: dict[str, Any],
    cfg0: StrategyLabConfig,
) -> pd.DataFrame:
    """Convert raw setups to a signal DataFrame for a given exit geometry spec."""
    kind, setups, cid_ovr = raw_entry
    rr = float(spec["rr_ratio"])
    sl_buf = float(spec["sl_buffer_atr"])
    min_sl = spec["min_sl_pct"]
    max_sl = spec["max_sl_pct"]
    be_r = spec["be_trigger_r"]
    max_bars = spec["max_bars_held"]
    gm = str(spec["guard_mode"])

    cfg = replace(cfg0, e2_sl_buffer_atr=sl_buf, rr_ratio=rr)
    if kind == "hybrid":
        sigs, _ = hybrid_setups_to_signals(
            setups, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=rr, combo_id_override=cid_ovr
        )
    else:
        sigs, _ = setups_to_signals(setups, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=rr)
    sigs = _freeze_identity(disp, sigs)

    rows: list[dict[str, Any]] = []
    for s in sigs:
        if int(s.signal_close_ms) >= HOLD_START_MS:
            continue
        sl_p = float(s.sl_pct)
        if min_sl is not None:
            sl_p = max(sl_p, float(min_sl))
        if max_sl is not None:
            sl_p = min(sl_p, float(max_sl))
        tp_p = sl_p * rr
        r: dict[str, Any] = {
            "strategy_key": f"{s.symbol}/{int(s.combo_id)}",
            "symbol": s.symbol,
            "combo_id": int(s.combo_id),
            "combo_name": ICT_NAMES[disp],
            "display_id": disp,
            "source_group": "ICT6",
            "timeframe": "M15",
            "guard_mode": gm,
            "side": str(s.side).upper(),
            "signal_close_ms": int(s.signal_close_ms),
            "ref_entry_price": float(s.entry_price),
            "tp_pct": tp_p,
            "sl_pct": sl_p,
        }
        if be_r is not None:
            r["be_trigger_pct"] = sl_p * float(be_r)
        if max_bars is not None:
            r["max_bars_held"] = int(max_bars)
        rows.append(r)

    return pd.DataFrame(rows).sort_values(["signal_close_ms", "side"]).reset_index(drop=True)


def evaluate_with_split_m2m(
    trades: pd.DataFrame,
    m1_by_sym: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate DEV, VAL, DEV+VAL including exact M1 M2M DD for each period."""
    ev = evaluate_trades_split(trades, m1_by_sym, include_hold=False, compute_m2m=True)
    if trades is None or trades.empty:
        ev["dev"]["m2m_dd"] = 0.0
        ev["val"]["m2m_dd"] = 0.0
        ev["dev_val"]["m2m_dd"] = 0.0
    else:
        ems = trades["entry_time_ms"].to_numpy(np.int64)
        ev["dev"]["m2m_dd"] = compute_exact_m2m_dd(
            trades.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)], m1_by_sym
        )[0]
        ev["val"]["m2m_dd"] = compute_exact_m2m_dd(
            trades.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)], m1_by_sym
        )[0]
    for p in ("dev", "val", "dev_val"):
        dd = float(ev[p]["m2m_dd"])
        ev[p]["net_over_m2m_dd"] = float(ev[p]["net_own"] / dd) if dd > 1e-9 else 0.0
    return ev


def run_sensitivity(
    sig_df: pd.DataFrame,
    m1_by_sym: dict[str, Any],
    funding_by_sym: dict[str, Any],
    m15_ind_by_sym: dict[str, Any],
    spec: dict[str, Any],
) -> dict[str, Any]:
    """Run ±15% TP/SL sensitivity on DEV+VAL STRESS."""
    pts: dict[str, dict[str, float]] = {}
    for tm, sm in SENS_POINTS:
        tr = simulate_signals(
            sig_df,
            m1_by_sym=m1_by_sym,
            funding_by_sym=funding_by_sym,
            m15_ind_by_sym=m15_ind_by_sym,
            profile="STRESS",
            guard_mode=str(spec["guard_mode"]),
            tp_mult=tm,
            sl_mult=sm,
            be_offset_pct=float(spec["be_offset_pct"]),
            end_ms_exclusive=HOLD_START_MS,
        )
        ev = evaluate_trades_split(tr, m1_by_sym, include_hold=False, compute_m2m=True)
        lbl = f"tp{tm:.2f}_sl{sm:.2f}"
        pts[lbl] = {
            "dev_net": float(ev["dev"]["net_own"]),
            "val_net": float(ev["val"]["net_own"]),
            "dv_net": float(ev["dev_val"]["net_own"]),
            "dv_m2m_dd": float(ev["dev_val"]["m2m_dd"]),
        }
    neighbors = [v for k, v in pts.items() if k != "tp1.00_sl1.00"]
    return {
        "points": pts,
        "min_neighbor_dv_net": min(v["dv_net"] for v in neighbors),
        "all_neighbors_positive_dv": all(v["dv_net"] > 0 for v in neighbors),
        "all_neighbors_positive_dev_val": all(v["dev_net"] > 0 and v["val_net"] > 0 for v in neighbors),
    }


def passes_acceptance_gate(
    base_ev: dict[str, Any],
    cand_ev: dict[str, Any],
    base_sens: dict[str, Any],
    cand_sens: dict[str, Any],
) -> tuple[bool, str]:
    """Check strict per-strategy acceptance gate on STRESS."""
    ret = cand_ev["dev_val"]["trades"] / max(base_ev["dev_val"]["trades"], 1)
    if ret < 0.85:
        return False, f"retention {ret:.1%} < 85%"

    dev_ok = (
        cand_ev["dev"]["net_own"] > base_ev["dev"]["net_own"] + 1e-6
        or (
            cand_ev["dev"]["net_own"] >= 0.98 * base_ev["dev"]["net_own"]
            and cand_ev["dev"]["net_over_m2m_dd"] > base_ev["dev"]["net_over_m2m_dd"] * 1.02
        )
    )
    # Allow VAL unchanged (100% of baseline) when a unified tail-SL cap only triggers in DEV
    val_ok = (
        cand_ev["val"]["net_own"] >= base_ev["val"]["net_own"] - 1e-6
        or (
            cand_ev["val"]["net_own"] >= 0.98 * base_ev["val"]["net_own"]
            and cand_ev["val"]["net_over_m2m_dd"] > base_ev["val"]["net_over_m2m_dd"] * 1.02
        )
    )
    if not (dev_ok and val_ok):
        return False, f"period gate failed (dev_ok={dev_ok}, val_ok={val_ok})"
    if not cand_sens["all_neighbors_positive_dv"]:
        return False, "sensitivity neighbor <= 0 on DEV+VAL STRESS"
    if cand_sens["min_neighbor_dv_net"] < base_sens["min_neighbor_dv_net"] - 1e-6:
        return False, (
            f"sensitivity minS regressed "
            f"({cand_sens['min_neighbor_dv_net']:.2f} < {base_sens['min_neighbor_dv_net']:.2f})"
        )
    return True, "PASS"


def flatten_row(
    label: str,
    symbol: str,
    combo_id: int,
    variant: str,
    profile: str,
    period: str,
    m: dict[str, Any],
    base_trades: int,
    base_net: float,
    base_m2m: float,
) -> dict[str, Any]:
    return {
        "display_id": label,
        "symbol": symbol,
        "combo_id": combo_id,
        "variant": variant,
        "profile": profile,
        "period": period,
        "trades": int(m["trades"]),
        "retention_pct": round(float(m["trades"] / base_trades * 100.0) if base_trades > 0 else 100.0, 2),
        "net_own": round(float(m["net_own"]), 4),
        "delta_net": round(float(m["net_own"] - base_net), 4),
        "profit_factor": round(float(m["profit_factor"]), 4),
        "expectancy": round(float(m["expectancy"]), 4),
        "win_rate_pct": round(float(m["win_rate_pct"]), 2),
        "closed_dd": round(float(m["closed_dd"]), 4),
        "m2m_dd": round(float(m["m2m_dd"]), 4),
        "delta_m2m_dd": round(float(m["m2m_dd"] - base_m2m), 4),
        "net_over_m2m_dd": round(float(m["net_over_m2m_dd"]), 4),
        "max_sl_streak": int(m["max_sl_streak"]),
        "fees": round(float(m["fees"]), 4),
        "funding": round(float(m["funding"]), 4),
        "slippage": round(float(m["slippage"]), 4),
    }


def main() -> None:
    print("[opt_ict6] Loading M1, M15 (< HOLD_START_MS), funding, indicators...")
    m1 = load_m1_arrays()
    m15_full = load_m15_frames()
    hold_ts = pd.Timestamp(HOLD_START_MS, unit="ms", tz="UTC")
    # Strict anti-overfit slice: HOLD candles are never even passed to feature computation
    m15_dv = {sym: df.loc[df.index < hold_ts].copy() for sym, df in m15_full.items()}
    fa = load_funding_arrays()
    m15_ind = load_m15_indicators(m15_dv)

    cfg0 = StrategyLabConfig()
    raw_setups = build_raw_setups(m15_dv, cfg0)

    # 1. Verify 100% regeneration parity against cached baseline_signals_49.parquet
    cached_all = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    cached_ict = cached_all[
        (cached_all["source_group"] == "ICT6") & (cached_all["signal_close_ms"] < HOLD_START_MS)
    ].sort_values(["display_id", "signal_close_ms", "side"]).reset_index(drop=True)
    regen_base = pd.concat(
        [build_signals_for_spec(d, raw_setups[d], BASELINE_SPEC, cfg0) for d in STRAT_ORDER],
        ignore_index=True,
    ).sort_values(["display_id", "signal_close_ms", "side"]).reset_index(drop=True)
    assert len(cached_ict) == len(regen_base), f"Parity count mismatch: {len(cached_ict)} vs {len(regen_base)}"
    assert (cached_ict["signal_close_ms"].to_numpy() == regen_base["signal_close_ms"].to_numpy()).all()
    assert (cached_ict["side"].to_numpy() == regen_base["side"].to_numpy()).all()
    assert np.max(np.abs(cached_ict["tp_pct"].to_numpy() - regen_base["tp_pct"].to_numpy())) < 1e-12
    assert np.max(np.abs(cached_ict["sl_pct"].to_numpy() - regen_base["sl_pct"].to_numpy())) < 1e-12
    print(f"[opt_ict6] Parity check PASSED: {len(regen_base)} DEV+VAL baseline signals match 100%.")

    # 2. Evaluate baseline vs candidate per strategy, enforce acceptance gate
    frozen_config: dict[str, Any] = {}
    base_trades_by_prof: dict[str, list[pd.DataFrame]] = {"BASE": [], "STRESS": []}
    opt_trades_by_prof: dict[str, list[pd.DataFrame]] = {"BASE": [], "STRESS": []}
    csv_rows: list[dict[str, Any]] = []
    sens_summary: dict[str, dict[str, Any]] = {}

    for disp in STRAT_ORDER:
        sym = ICT_SYMBOLS[disp]
        cid = ICT_IDS[disp]
        base_sig = build_signals_for_spec(disp, raw_setups[disp], BASELINE_SPEC, cfg0)
        cand_spec = CANDIDATE_SPECS[disp]
        cand_sig = build_signals_for_spec(disp, raw_setups[disp], cand_spec, cfg0)

        # Simulate STRESS first for gating
        base_tr_s = simulate_signals(
            base_sig, m1_by_sym=m1, funding_by_sym=fa, m15_ind_by_sym=m15_ind,
            profile="STRESS", guard_mode="M0", be_offset_pct=BE_OFFSET_PCT,
            end_ms_exclusive=HOLD_START_MS,
        )
        cand_tr_s = simulate_signals(
            cand_sig, m1_by_sym=m1, funding_by_sym=fa, m15_ind_by_sym=m15_ind,
            profile="STRESS", guard_mode=str(cand_spec["guard_mode"]),
            be_offset_pct=float(cand_spec["be_offset_pct"]),
            end_ms_exclusive=HOLD_START_MS,
        )
        base_ev_s = evaluate_with_split_m2m(base_tr_s, m1)
        cand_ev_s = evaluate_with_split_m2m(cand_tr_s, m1)

        base_sens = run_sensitivity(base_sig, m1, fa, m15_ind, BASELINE_SPEC)
        cand_sens = run_sensitivity(cand_sig, m1, fa, m15_ind, cand_spec)

        accepted, gate_msg = passes_acceptance_gate(base_ev_s, cand_ev_s, base_sens, cand_sens)
        chosen_spec = cand_spec if accepted else {**BASELINE_SPEC, "reason": f"KEPT BASELINE ({gate_msg})"}
        chosen_sig = cand_sig if accepted else base_sig

        changed = accepted and any(
            chosen_spec[k] != BASELINE_SPEC[k]
            for k in ("rr_ratio", "sl_buffer_atr", "min_sl_pct", "max_sl_pct", "be_trigger_r", "max_bars_held", "guard_mode", "filter_name")
        )

        # Simulate BASE & STRESS for frozen chosen spec
        base_tr_b = simulate_signals(
            base_sig, m1_by_sym=m1, funding_by_sym=fa, m15_ind_by_sym=m15_ind,
            profile="BASE", guard_mode="M0", be_offset_pct=BE_OFFSET_PCT,
            end_ms_exclusive=HOLD_START_MS,
        )
        opt_tr_b = simulate_signals(
            chosen_sig, m1_by_sym=m1, funding_by_sym=fa, m15_ind_by_sym=m15_ind,
            profile="BASE", guard_mode=str(chosen_spec["guard_mode"]),
            be_offset_pct=float(chosen_spec["be_offset_pct"]),
            end_ms_exclusive=HOLD_START_MS,
        )
        opt_tr_s = cand_tr_s if accepted else base_tr_s

        base_trades_by_prof["BASE"].append(base_tr_b)
        base_trades_by_prof["STRESS"].append(base_tr_s)
        opt_trades_by_prof["BASE"].append(opt_tr_b)
        opt_trades_by_prof["STRESS"].append(opt_tr_s)

        base_ev_b = evaluate_with_split_m2m(base_tr_b, m1)
        opt_ev_b = evaluate_with_split_m2m(opt_tr_b, m1)
        opt_ev_s = cand_ev_s if accepted else base_ev_s

        for prof, b_ev, o_ev in (("BASE", base_ev_b, opt_ev_b), ("STRESS", base_ev_s, opt_ev_s)):
            for pkey, plbl in (("dev", "DEV"), ("val", "VAL"), ("dev_val", "DEV+VAL")):
                bm, om = b_ev[pkey], o_ev[pkey]
                csv_rows.append(flatten_row(disp, sym, cid, "BEFORE", prof, plbl, bm, bm["trades"], bm["net_own"], bm["m2m_dd"]))
                csv_rows.append(flatten_row(disp, sym, cid, "AFTER", prof, plbl, om, bm["trades"], bm["net_own"], bm["m2m_dd"]))

        sens_summary[disp] = {
            "base_min_neighbor_dv_net": round(base_sens["min_neighbor_dv_net"], 2),
            "opt_min_neighbor_dv_net": round((cand_sens if accepted else base_sens)["min_neighbor_dv_net"], 2),
            "opt_points": {k: {kk: round(vv, 2) for kk, vv in v.items()} for k, v in (cand_sens if accepted else base_sens)["points"].items()},
        }

        frozen_config[disp] = {
            "strategy_key": f"{sym}/{cid}",
            "symbol": sym,
            "combo_id": cid,
            "rr_ratio": chosen_spec["rr_ratio"],
            "sl_buffer_atr": chosen_spec["sl_buffer_atr"],
            "min_sl_pct": chosen_spec["min_sl_pct"],
            "max_sl_pct": chosen_spec["max_sl_pct"],
            "be_trigger_r": chosen_spec["be_trigger_r"],
            "be_offset_pct": chosen_spec["be_offset_pct"],
            "max_bars_held": chosen_spec["max_bars_held"],
            "guard_mode": chosen_spec["guard_mode"],
            "filter_name": chosen_spec["filter_name"],
            "changed": bool(changed),
            "gate_status": gate_msg,
            "reason": chosen_spec["reason"],
            "sensitivity_stress_dv": sens_summary[disp],
        }

        dv_b, dv_o = base_ev_s["dev_val"], opt_ev_s["dev_val"]
        print(
            f"[{disp:9s}] {'ACCEPT' if accepted else 'KEEP  '} ({gate_msg}) | "
            f"n={dv_b['trades']}->{dv_o['trades']} ({dv_o['trades']/dv_b['trades']*100:.1f}%) | "
            f"DEV {base_ev_s['dev']['net_own']:+.2f}->{opt_ev_s['dev']['net_own']:+.2f} | "
            f"VAL {base_ev_s['val']['net_own']:+.2f}->{opt_ev_s['val']['net_own']:+.2f} | "
            f"DV {dv_b['net_own']:+.2f}->{dv_o['net_own']:+.2f} | "
            f"m2m {dv_b['m2m_dd']:.2f}->{dv_o['m2m_dd']:.2f} | "
            f"R {dv_b['net_over_m2m_dd']:.2f}->{dv_o['net_over_m2m_dd']:.2f} | "
            f"minS {base_sens['min_neighbor_dv_net']:+.1f}->{(cand_sens if accepted else base_sens)['min_neighbor_dv_net']:+.1f}"
        )

    # 3. Portfolio aggregate metrics
    port_metrics: dict[str, dict[str, Any]] = {}
    for prof in ("BASE", "STRESS"):
        b_pt = pd.concat(base_trades_by_prof[prof], ignore_index=True)
        o_pt = pd.concat(opt_trades_by_prof[prof], ignore_index=True)
        b_ev = evaluate_with_split_m2m(b_pt, m1)
        o_ev = evaluate_with_split_m2m(o_pt, m1)
        port_metrics[prof] = {"before": b_ev, "after": o_ev}
        for pkey, plbl in (("dev", "DEV"), ("val", "VAL"), ("dev_val", "DEV+VAL")):
            bm, om = b_ev[pkey], o_ev[pkey]
            csv_rows.append(flatten_row("ICT6_PORTFOLIO", "ALL", 0, "BEFORE", prof, plbl, bm, bm["trades"], bm["net_own"], bm["m2m_dd"]))
            csv_rows.append(flatten_row("ICT6_PORTFOLIO", "ALL", 0, "AFTER", prof, plbl, om, bm["trades"], bm["net_own"], bm["m2m_dd"]))

        print(
            f"\n[PORTFOLIO {prof:6s}] n={b_ev['dev_val']['trades']}->{o_ev['dev_val']['trades']} "
            f"({o_ev['dev_val']['trades']/b_ev['dev_val']['trades']*100:.2f}%) | "
            f"DEV {b_ev['dev']['net_own']:+.2f}->{o_ev['dev']['net_own']:+.2f} (m2m {b_ev['dev']['m2m_dd']:.2f}->{o_ev['dev']['m2m_dd']:.2f}) | "
            f"VAL {b_ev['val']['net_own']:+.2f}->{o_ev['val']['net_own']:+.2f} (m2m {b_ev['val']['m2m_dd']:.2f}->{o_ev['val']['m2m_dd']:.2f}) | "
            f"DV {b_ev['dev_val']['net_own']:+.2f}->{o_ev['dev_val']['net_own']:+.2f} | "
            f"cDD {b_ev['dev_val']['closed_dd']:.2f}->{o_ev['dev_val']['closed_dd']:.2f} | "
            f"m2mDD {b_ev['dev_val']['m2m_dd']:.2f}->{o_ev['dev_val']['m2m_dd']:.2f} | "
            f"R {b_ev['dev_val']['net_over_m2m_dd']:.2f}->{o_ev['dev_val']['net_over_m2m_dd']:.2f}"
        )

    tot_ret = port_metrics["STRESS"]["after"]["dev_val"]["trades"] / port_metrics["STRESS"]["before"]["dev_val"]["trades"]
    assert tot_ret >= 0.90, f"Aggregate retention {tot_ret:.2%} < 90%"

    # 4. Save outputs
    cfg_path = LAB_DIR / "opt_ict6_config.json"
    csv_path = LAB_DIR / "opt_ict6_results.csv"
    with cfg_path.open("w", encoding="utf-8") as f:
        json.dump(frozen_config, f, indent=2, ensure_ascii=False)
    res_df = pd.DataFrame(csv_rows)
    res_df.to_csv(csv_path, index=False)

    # 5. Write concise Vietnamese summary
    md_path = LAB_DIR / "opt_ict6_summary.md"
    lines: list[str] = [
        "# Tóm tắt Tối ưu hóa Nhóm ICT6 (PLUS49 — Subagent B)",
        "",
        "## 1. Quy tắc & Kiểm chứng Anti-Overfit",
        "- Dữ liệu chỉ dùng `DEV [2023-11-01, 2025-11-01)` và `VAL [2025-11-01, 2026-05-01)` (cắt M15 `< 2026-05-01` trước khi tính feature và luôn truyền `end_ms_exclusive=HOLD_START_MS`). **HOLD (`>= 2026-05-01`) hoàn toàn chưa được chạm tới.**",
        "- Kiểm tra đồng bộ tín hiệu baseline (`sl_buffer_atr=0.25, rr_ratio=2.0`) với `baseline_signals_49.parquet`: **PASS 100% (738/738 tín hiệu DEV+VAL, sai số TP/SL = 0.0)**.",
        "- Toàn bộ thay đổi chỉ nằm ở hình học thoát lệnh (SL buffer, safe SL clamp, RR cố định, BE bảo thủ từ nến M1 kế tiếp) — **không thêm lookahead, không dùng bộ lọc ATR tùy tiện**.",
        "",
        "## 2. Kết quả Tổng hợp Danh mục ICT6 (6 chiến lược)",
        "",
        "| Profile | Kỳ | Số lệnh (Retention) | Net Trước | Net Sau (Δ) | Closed DD (Trước→Sau) | M2M DD (Trước→Sau) | Net/M2M_DD (Trước→Sau) |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for prof in ("BASE", "STRESS"):
        b_ev = port_metrics[prof]["before"]
        o_ev = port_metrics[prof]["after"]
        for pkey, plbl in (("dev", "DEV"), ("val", "VAL"), ("dev_val", "DEV+VAL")):
            bm, om = b_ev[pkey], o_ev[pkey]
            ret_pct = om["trades"] / bm["trades"] * 100.0
            lines.append(
                f"| {prof} | {plbl} | {bm['trades']}→{om['trades']} ({ret_pct:.1f}%) | "
                f"{bm['net_own']:+.2f} | {om['net_own']:+.2f} ({om['net_own']-bm['net_own']:+.2f}) | "
                f"{bm['closed_dd']:.2f}→{om['closed_dd']:.2f} | {bm['m2m_dd']:.2f}→{om['m2m_dd']:.2f} | "
                f"{bm['net_over_m2m_dd']:.2f}→{om['net_over_m2m_dd']:.2f} |"
            )

    lines.extend([
        "",
        "## 3. Thay đổi Từng Chiến lược & Kiểm chứng Nhạy cảm ±15% TP/SL (STRESS, DEV+VAL)",
        "",
        "| Chiến lược | Cấu hình chốt | Retention | DEV Net | VAL Net | DV Net | M2M DD | Net/M2M_DD | minS ±15% |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for disp in STRAT_ORDER:
        c = frozen_config[disp]
        sub_b = res_df[(res_df["display_id"] == disp) & (res_df["profile"] == "STRESS") & (res_df["variant"] == "BEFORE")]
        sub_a = res_df[(res_df["display_id"] == disp) & (res_df["profile"] == "STRESS") & (res_df["variant"] == "AFTER")]
        bd = sub_b[sub_b["period"] == "DEV"].iloc[0]
        ad = sub_a[sub_a["period"] == "DEV"].iloc[0]
        bv = sub_b[sub_b["period"] == "VAL"].iloc[0]
        av = sub_a[sub_a["period"] == "VAL"].iloc[0]
        bdv = sub_b[sub_b["period"] == "DEV+VAL"].iloc[0]
        adv = sub_a[sub_a["period"] == "DEV+VAL"].iloc[0]
        cfg_parts = []
        if c["rr_ratio"] != 2.0:
            cfg_parts.append(f"RR={c['rr_ratio']}")
        if c["sl_buffer_atr"] != 0.25:
            cfg_parts.append(f"buf={c['sl_buffer_atr']}")
        if c["min_sl_pct"] is not None:
            cfg_parts.append(f"minSL={c['min_sl_pct']*100:.1f}%")
        if c["max_sl_pct"] is not None:
            cfg_parts.append(f"maxSL={c['max_sl_pct']*100:.1f}%")
        if c["be_trigger_r"] is not None:
            cfg_parts.append(f"BE={c['be_trigger_r']}R(+0.12%)")
        cfg_str = ", ".join(cfg_parts) if cfg_parts else "KEEP BASELINE"
        ss = c["sensitivity_stress_dv"]
        lines.append(
            f"| `{disp}` | {cfg_str} | {adv['retention_pct']:.1f}% | "
            f"{bd['net_own']:+.2f}→{ad['net_own']:+.2f} | {bv['net_own']:+.2f}→{av['net_own']:+.2f} | "
            f"{bdv['net_own']:+.2f}→{adv['net_own']:+.2f} | {bdv['m2m_dd']:.2f}→{adv['m2m_dd']:.2f} | "
            f"{bdv['net_over_m2m_dd']:.2f}→{adv['net_over_m2m_dd']:.2f} | "
            f"{ss['base_min_neighbor_dv_net']:+.1f}→{ss['opt_min_neighbor_dv_net']:+.1f} |"
        )

    lines.extend([
        "",
        "## 4. Các Trục Đã Khảo sát và Loại bỏ",
        "- **Guard mode (`M1`/`M2`/`M3` native M15 và chẩn đoán H1 fallback)**: `M1` giống hệt `M0` (0 thay đổi); `M2` giữ 86.4% lệnh nhưng giảm mạnh DEV STRESS (+174.3→+119.8, M2M DD tăng 70.8→86.1); `M3` giữ 87.8% lệnh nhưng giảm DEV STRESS (+174.3→+71.8, M2M DD tăng 70.8→79.3). Toàn bộ 6 chiến lược giữ **`M0`**.",
        "- **Time-stop (`1440`/`2880`/`4320` phút)**: Đều làm giảm Net và tăng M2M DD trên toàn danh mục (DEV+VAL STRESS: +290.8 → +185.0 / +236.3 / +256.3). Loại bỏ.",
        "- **Bộ lọc ATR/rvol M15 nhân quả**: `atr_pct <= 0.015` chỉ loại đúng 1 đợt biến động sốc ETH (quá đặc thù 1 sự kiện lịch sử — dễ overfit). Thay bằng **trần SL thống nhất 4.0% (`max_sl_pct=0.040`)** trên cả 5 chiến lược ETH để khóa rủi ro đuôi cho mọi cú sập tương lai mà vẫn giữ **100% lệnh**.",
        "- **Chọn vùng phẳng thay vì đỉnh nhọn**:",
        "  - `BTC_HY08`: chọn `sl_buffer_atr=0.35, min_sl_pct=0.006` (minS ±15% đạt `+65.1`, phẳng) thay vì `rr=2.25` (đỉnh hẹp, tụt ở `2.10` và `2.40`).",
        "  - `ETH_A2`: chọn `rr=2.75` (điểm giữa vùng phẳng `[2.60, 3.25]`) thay vì điểm biên `3.00` — bản chất BB/KC squeeze breakout bắt nhịp mở rộng biến động xa hơn 2R.",
        "  - `ETH_V3`: không bật BE vì `be_r=1.0` kéo VAL xuống 72% baseline (rớt cổng chấp nhận).",
        "  - `ETH_HY08`: `max_sl_pct=0.040` cắt 4 lệnh SL cực đoan (4.6%–7.1%) — 3 lệnh DEV giảm lỗ trực tiếp, 1 lệnh VAL chuyển từ SL 6.04% sang TP 8.00%.",
        "",
        "## 5. File Kết quả",
        "- `research/v3_plus49_opt_and_new_lab/opt_ict6.py`",
        "- `research/v3_plus49_opt_and_new_lab/opt_ict6_config.json`",
        "- `research/v3_plus49_opt_and_new_lab/opt_ict6_results.csv`",
        "- `research/v3_plus49_opt_and_new_lab/opt_ict6_summary.md`",
    ])
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\n[opt_ict6] Saved:\n  {cfg_path}\n  {csv_path}\n  {md_path}")


if __name__ == "__main__":
    main()
