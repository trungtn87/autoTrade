"""Final portfolio assembly, cross-agent deduplication (DEV+VAL only),
untouched HOLD verification, full independence audit, and exports.

Hard rules:
- Zero parameter tuning here; all configs loaded frozen from Step 2 JSONs.
- Cross-agent deduplication of the 12 new strategies runs STRICTLY on DEV+VAL (< HOLD_START_MS).
- Untouched HOLD [2026-05-01, 2026-11-01) is evaluated ONCE on frozen selections.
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
from autotrade_v3.strategy.plus49.runtime import ICT_NAMES, _freeze_identity

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    DEV_START_MS,
    FULL_END_MS,
    HOLD_START_MS,
    LAB_DIR,
    OFFICIAL_DIR,
    VAL_START_MS,
    compute_exact_m2m_dd,
    compute_independence_vs_baseline,
    daily_pnl_series,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    loss_day_jaccard,
    signed_position_overlap,
    simulate_signals,
    verify_causality,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_intraday import (
    INTRADAY_STRATEGY_REGISTRY,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_swing import (
    SWING_STRATEGY_REGISTRY,
)
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import (
    apply_causal_filter,
    build_causal_filter_frame,
    verify_filter_causality,
)


def build_ict6_signals_full(
    m15_full: dict[str, pd.DataFrame],
    ict_cfg: dict[str, Any],
) -> pd.DataFrame:
    """Regenerate ICT6 signals on FULL 3y M15 using frozen opt_ict6_config.json."""
    cfg0 = StrategyLabConfig()
    raw: dict[str, tuple[str, list, int | None]] = {}
    for sym in ("BTC-USDT", "ETH-USDT"):
        feats = compute_hybrid_features({sym: m15_full[sym]}, cfg0, pct_window=200)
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

    rows: list[dict[str, Any]] = []
    for disp, spec in ict_cfg.items():
        kind, setups, cid_ovr = raw[disp]
        rr = float(spec["rr_ratio"])
        sl_buf = float(spec["sl_buffer_atr"])
        min_sl = spec.get("min_sl_pct")
        max_sl = spec.get("max_sl_pct")
        be_r = spec.get("be_trigger_r")
        be_off = float(spec.get("be_offset_pct", 0.0012))
        max_bars = spec.get("max_bars_held")
        gm = str(spec["guard_mode"])

        cfg = replace(cfg0, e2_sl_buffer_atr=sl_buf, rr_ratio=rr)
        if kind == "hybrid":
            sigs, _ = hybrid_setups_to_signals(
                setups, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=rr, combo_id_override=cid_ovr
            )
        else:
            sigs, _ = setups_to_signals(setups, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=rr)
        sigs = _freeze_identity(disp, sigs)

        for s in sigs:
            sl_p = float(s.sl_pct)
            if min_sl is not None:
                sl_p = max(sl_p, float(min_sl))
            if max_sl is not None:
                sl_p = min(sl_p, float(max_sl))
            tp_p = sl_p * rr
            rows.append({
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
                "be_trigger_pct": (sl_p * float(be_r)) if be_r is not None else np.nan,
                "be_offset_pct": be_off,
                "max_bars_held": int(max_bars) if max_bars is not None else np.nan,
            })
    return pd.DataFrame(rows).sort_values(["signal_close_ms", "strategy_key", "side"]).reset_index(drop=True)


def simulate_opt_existing_49(
    base_sigs: pd.DataFrame,
    p43_cfg: dict[str, Any],
    ict_sigs_opt: pd.DataFrame,
    filter_frames: dict[str, pd.DataFrame],
    *,
    m1: dict,
    funding: dict,
    m15_ind: dict,
    profile: str,
) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    # 1. PRUNE23 + TV20 (43 strategies)
    p43_base = base_sigs.loc[base_sigs["source_group"].isin(["PRUNE23", "TV20"])]
    strats = p43_cfg["strategies"]
    for skey, spec in sorted(strats.items()):
        sub = p43_base.loc[p43_base["strategy_key"].eq(skey)].copy()
        if sub.empty:
            continue
        fn = str(spec.get("filter_name", "NONE"))
        if fn != "NONE":
            sub = apply_causal_filter(sub, fn, filter_frames)
        gm = str(spec["guard_mode"])
        sub["guard_mode"] = gm
        tp_m = float(spec.get("tp_mult", 1.0))
        sl_m = float(spec.get("sl_mult", 1.0))
        be_r = spec.get("be_trigger_ratio")
        be_off = float(spec.get("be_offset_pct") or 0.0012)
        mh = spec.get("max_bars_held")
        tr = simulate_signals(
            sub,
            m1_by_sym=m1,
            funding_by_sym=funding,
            m15_ind_by_sym=m15_ind,
            profile=profile,
            guard_modes_by_key={skey: gm},  # type: ignore[dict-item]
            tp_mult=tp_m,
            sl_mult=sl_m,
            be_trigger_ratio=float(be_r) if be_r is not None else None,
            be_offset_pct=be_off,
            max_bars_held=int(mh) if mh is not None else None,
            end_ms_exclusive=FULL_END_MS,
        )
        if not tr.empty:
            parts.append(tr)

    # 2. ICT6 (6 strategies) — simulate per-strategy for exact be_offset_pct / max_bars_held
    for skey, sub in ict_sigs_opt.groupby("strategy_key", sort=True):
        be_off_val = float(sub["be_offset_pct"].iloc[0])
        tr = simulate_signals(
            sub.copy(),
            m1_by_sym=m1,
            funding_by_sym=funding,
            m15_ind_by_sym=m15_ind,
            profile=profile,
            be_offset_pct=be_off_val,
            end_ms_exclusive=FULL_END_MS,
        )
        if not tr.empty:
            parts.append(tr)

    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)


def generate_new_strategy_signals(
    spec: dict[str, Any],
    m15_df: pd.DataFrame,
    source_tag: str,
) -> pd.DataFrame:
    sym = str(spec["symbol"])
    params = dict(spec["params"])
    if source_tag == "NEW_INTRADAY":
        reg_key = str(spec["registry_key"])
        fn = INTRADAY_STRATEGY_REGISTRY[reg_key]
        sig = fn(sym, m15_df, params)
    else:
        skey = str(spec["strategy_key"])
        fn = SWING_STRATEGY_REGISTRY[skey]
        sig = fn(sym, m15_df, params)

    if sig is None or sig.empty:
        return pd.DataFrame()
    sig = sig.copy()
    sig["strategy_key"] = str(spec["strategy_key"])
    sig["display_id"] = str(spec["display_id"])
    sig["combo_name"] = str(spec["display_id"])
    sig["source_group"] = source_tag
    sig["timeframe"] = str(spec["timeframe"])
    sig["guard_mode"] = str(spec["guard_mode"])
    sig["combo_id"] = 0
    return sig


def simulate_new_strategy(
    sig: pd.DataFrame,
    spec: dict[str, Any],
    *,
    m1: dict,
    funding: dict,
    m15_ind: dict,
    profile: str,
    end_ms_exclusive: int = FULL_END_MS,
) -> pd.DataFrame:
    if sig.empty:
        return pd.DataFrame()
    skey = str(spec["strategy_key"])
    gm = str(spec["guard_mode"])
    be_r = spec.get("be_trigger_ratio")
    be_off = float(spec.get("be_offset_pct") or 0.0012)
    mh = spec.get("max_bars_held")
    return simulate_signals(
        sig,
        m1_by_sym=m1,
        funding_by_sym=funding,
        m15_ind_by_sym=m15_ind,
        profile=profile,
        guard_modes_by_key={skey: gm},  # type: ignore[dict-item]
        be_trigger_ratio=float(be_r) if be_r is not None else None,
        be_offset_pct=be_off,
        max_bars_held=int(mh) if mh is not None else None,
        end_ms_exclusive=end_ms_exclusive,
    )


def summarize_portfolio(
    name: str,
    trades: pd.DataFrame,
    m1: dict,
    profile: str,
) -> dict[str, Any]:
    sp = evaluate_trades_split(trades, m1, include_hold=True, compute_m2m=True, m2m_step=1)
    f = sp["full"]
    dv = sp["dev_val"]
    d = sp["dev"]
    v = sp["val"]
    h = sp["hold"]
    return {
        "portfolio": name,
        "profile": profile,
        "strategies": int(trades["strategy_key"].nunique()) if not trades.empty else 0,
        "full_trades": f["trades"],
        "full_net": f["net_own"],
        "full_pf": f["profit_factor"],
        "full_exp": f["expectancy"],
        "full_wr_pct": f["win_rate_pct"],
        "full_closed_dd": f["closed_dd"],
        "full_m2m_dd": f["m2m_dd"],
        "full_net_over_m2m": f["net_own"] / f["m2m_dd"] if f["m2m_dd"] > 0 else 0.0,
        "full_max_sl_streak": f["max_sl_streak"],
        "peak_concurrent_legs": f["peak_concurrent_legs"],
        "peak_margin": f["peak_margin"],
        "buy_net": f["buy_net"],
        "sell_net": f["sell_net"],
        "fees": f["fees"],
        "funding": f["funding"],
        "slippage": f["slippage"],
        "dev_trades": d["trades"],
        "dev_net": d["net_own"],
        "dev_pf": d["profit_factor"],
        "val_trades": v["trades"],
        "val_net": v["net_own"],
        "val_pf": v["profit_factor"],
        "dv_trades": dv["trades"],
        "dv_net": dv["net_own"],
        "dv_m2m_dd": dv["m2m_dd"],
        "hold_trades": h["trades"],
        "hold_net": h["net_own"],
        "hold_pf": h["profit_factor"],
        "hold_closed_dd": h["closed_dd"],
        "hold_m2m_dd": h["m2m_dd"],
    }


def main() -> None:
    print("Loading data & frozen configs...")
    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")

    p43_cfg = json.loads((LAB_DIR / "opt_prune23_tv20_config.json").read_text(encoding="utf-8"))
    ict_cfg = json.loads((LAB_DIR / "opt_ict6_config.json").read_text(encoding="utf-8"))
    new_intra_specs = json.loads((LAB_DIR / "new_intraday_selected.json").read_text(encoding="utf-8"))
    new_swing_specs = json.loads((LAB_DIR / "new_swing_selected.json").read_text(encoding="utf-8"))

    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}
    ict_sigs_opt = build_ict6_signals_full(m15, ict_cfg)

    all_new_candidates: list[tuple[str, dict[str, Any]]] = (
        [("NEW_INTRADAY", s) for s in new_intra_specs]
        + [("NEW_SWING", s) for s in new_swing_specs]
    )
    print(f"Loaded {len(all_new_candidates)} new candidate strategies ({len(new_intra_specs)} intraday + {len(new_swing_specs)} swing)")

    # Generate full 3y signals for all new candidates (frozen params!)
    new_sigs_full: dict[str, pd.DataFrame] = {}
    new_trades_dv_stress: dict[str, pd.DataFrame] = {}
    for src_tag, spec in all_new_candidates:
        skey = str(spec["strategy_key"])
        sym = str(spec["symbol"])
        sig_df = generate_new_strategy_signals(spec, m15[sym], src_tag)
        new_sigs_full[skey] = sig_df
        # For dedup, simulate strictly DEV+VAL (< HOLD_START_MS)
        tr_dv = simulate_new_strategy(
            sig_df, spec, m1=m1, funding=funding, m15_ind=m15_ind,
            profile="STRESS", end_ms_exclusive=HOLD_START_MS,
        )
        new_trades_dv_stress[skey] = tr_dv

    # ------------------------------------------------------------------
    # Cross-agent deduplication STRICTLY on DEV+VAL STRESS
    # ------------------------------------------------------------------
    print("\n=== CROSS-AGENT DEDUPLICATION (DEV+VAL STRESS ONLY) ===")
    ordered = sorted(
        all_new_candidates,
        key=lambda x: float(new_trades_dv_stress[str(x[1]["strategy_key"])]["pnl_own_entry"].sum()),
        reverse=True,
    )
    dedup_rows: list[dict[str, Any]] = []
    kept: list[tuple[str, dict[str, Any]]] = []
    dropped_keys: dict[str, str] = {}
    new_daily_dv = {
        str(spec["strategy_key"]): daily_pnl_series(new_trades_dv_stress[str(spec["strategy_key"])], DEV_START_MS, HOLD_START_MS)
        for _, spec in all_new_candidates
    }
    for i in range(len(ordered)):
        _, sa = ordered[i]
        ka = str(sa["strategy_key"])
        for j in range(i + 1, len(ordered)):
            _, sb = ordered[j]
            kb = str(sb["strategy_key"])
            c = float(new_daily_dv[ka].corr(new_daily_dv[kb]))
            if not np.isfinite(c):
                c = 0.0
            ov = signed_position_overlap(new_trades_dv_stress[ka], new_trades_dv_stress[kb])
            lj = loss_day_jaccard(new_daily_dv[ka], new_daily_dv[kb])
            flag = (c >= 0.55) or (ov >= 0.40)
            dedup_rows.append({
                "strat_a": sa["display_id"], "key_a": ka,
                "strat_b": sb["display_id"], "key_b": kb,
                "dv_pearson": c, "dv_signed_overlap": ov, "dv_loss_jaccard": lj,
                "high_similarity": flag,
            })
            if flag and ka not in dropped_keys and kb not in dropped_keys:
                dropped_keys[kb] = f"HIGH_SIM_WITH_{sa['display_id']} (r={c:.3f}, ov={ov:.3f})"
                print(f"  DROP {sb['display_id']} ({kb}) -> {dropped_keys[kb]}")

    pd.DataFrame(dedup_rows).to_csv(LAB_DIR / "FINAL_DEDUP_NEW_MATRIX.csv", index=False)
    for src_tag, spec in ordered:
        k = str(spec["strategy_key"])
        if k not in dropped_keys:
            kept.append((src_tag, spec))
    print(f"Kept {len(kept)} / {len(all_new_candidates)} independent new strategies.")

    # ------------------------------------------------------------------
    # Full 3y Causality check (including HOLD period) for filter + kept new
    # ------------------------------------------------------------------
    print("\n=== CAUSALITY TRUNCATION CHECK (FULL 3Y) ===")
    filt_ok, filt_msgs = verify_filter_causality(m15, {"NO_H4_ATR_Q90"})
    print(f"  NO_H4_ATR_Q90: {filt_ok} -> {len(filt_msgs)} checks")
    caus_results: dict[str, str] = {"NO_H4_ATR_Q90": "PASS" if filt_ok else "FAIL"}
    cutoffs_full = ["2024-06-15T00:00:00Z", "2025-03-01T00:00:00Z", "2026-08-01T00:00:00Z"]
    for src_tag, spec in kept:
        skey = str(spec["strategy_key"])
        sym = str(spec["symbol"])
        ok, msg = verify_causality(
            lambda df, sp=spec, st=src_tag: generate_new_strategy_signals(sp, df, st),
            m15[sym],
            cutoff_timestamps=cutoffs_full,
        )
        caus_results[spec["display_id"]] = msg
        print(f"  {spec['display_id']}: {msg}")

    # ------------------------------------------------------------------
    # Full 3-Year Portfolio Simulation across IDEAL / BASE / STRESS
    # ------------------------------------------------------------------
    print("\n=== FULL 3Y SIMULATION (INCLUDING UNTOUCHED HOLD) ===")
    port_summary_rows: list[dict[str, Any]] = []
    ledger_parts: list[pd.DataFrame] = []
    per_strat_delta_rows: list[dict[str, Any]] = []
    indep_rows: list[dict[str, Any]] = []

    p0_trades_by_prof: dict[str, pd.DataFrame] = {}
    p1_trades_by_prof: dict[str, pd.DataFrame] = {}
    p2_trades_by_prof: dict[str, pd.DataFrame] = {}

    for prof in ("IDEAL", "BASE", "STRESS"):
        p0 = simulate_signals(base_sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind, profile=prof, end_ms_exclusive=FULL_END_MS)
        p1 = simulate_opt_existing_49(base_sigs, p43_cfg, ict_sigs_opt, filter_frames, m1=m1, funding=funding, m15_ind=m15_ind, profile=prof)
        new_parts = []
        for src_tag, spec in kept:
            skey = str(spec["strategy_key"])
            tr = simulate_new_strategy(new_sigs_full[skey], spec, m1=m1, funding=funding, m15_ind=m15_ind, profile=prof, end_ms_exclusive=FULL_END_MS)
            if not tr.empty:
                new_parts.append(tr)
        p2 = pd.concat(new_parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True) if new_parts else pd.DataFrame()
        p0_plus_new = pd.concat([p0, p2], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p3 = pd.concat([p1, p2], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)

        p0_trades_by_prof[prof] = p0
        p1_trades_by_prof[prof] = p1
        p2_trades_by_prof[prof] = p2

        for pname, df in (
            ("P0_BASELINE_PLUS49", p0),
            ("P1_OPT_EXISTING_49", p1),
            ("P2_NEW_ONLY", p2),
            ("P0_BASE_PLUS_NEW", p0_plus_new),
            ("P3_COMBINED_OPT_PLUS_NEW", p3),
        ):
            row = summarize_portfolio(pname, df, m1, prof)
            port_summary_rows.append(row)
            print(
                f"  [{prof:6s}] {pname:24s} | n={row['full_trades']:4d} | FULL={row['full_net']:7.2f} (PF {row['full_pf']:.3f}) "
                f"| cDD={row['full_closed_dd']:6.2f} m2m={row['full_m2m_dd']:6.2f} (R={row['full_net_over_m2m']:.2f}) "
                f"| DEV={row['dev_net']:7.2f} VAL={row['val_net']:6.2f} HOLD={row['hold_net']:6.2f} (PF {row['hold_pf']:.2f})"
            )

        # Save P3 & P0 ledgers (STRESS + BASE + IDEAL)
        for pname, df in (("P0_BASELINE_PLUS49", p0), ("P1_OPT_EXISTING_49", p1), ("P2_NEW_ONLY", p2)):
            tmp = df.copy()
            tmp["portfolio"] = pname
            ledger_parts.append(tmp)

        # Per-strategy delta table (existing 49 before vs after, + kept new)
        all_existing_keys = sorted(base_sigs["strategy_key"].unique())
        for skey in all_existing_keys:
            g0 = p0.loc[p0["strategy_key"].eq(skey)]
            g1 = p1.loc[p1["strategy_key"].eq(skey)]
            s0 = evaluate_trades_split(g0, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            s1 = evaluate_trades_split(g1, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            disp = str(g0["display_id"].iloc[0]) if not g0.empty else skey
            sg = str(g0["source_group"].iloc[0]) if not g0.empty else ""
            changed = (
                bool(p43_cfg["strategies"][skey]["changed"])
                if skey in p43_cfg["strategies"]
                else bool(ict_cfg[disp]["changed"])
            )
            per_strat_delta_rows.append({
                "profile": prof, "category": "EXISTING", "source_group": sg,
                "strategy_key": skey, "display_id": disp, "changed": changed,
                "base_trades": s0["full"]["trades"], "opt_trades": s1["full"]["trades"],
                "retention_pct": (s1["full"]["trades"] / s0["full"]["trades"] * 100.0) if s0["full"]["trades"] else 0.0,
                "base_full_net": s0["full"]["net_own"], "opt_full_net": s1["full"]["net_own"],
                "delta_full_net": s1["full"]["net_own"] - s0["full"]["net_own"],
                "base_m2m_dd": s0["full"]["m2m_dd"], "opt_m2m_dd": s1["full"]["m2m_dd"],
                "base_dev_net": s0["dev"]["net_own"], "opt_dev_net": s1["dev"]["net_own"],
                "base_val_net": s0["val"]["net_own"], "opt_val_net": s1["val"]["net_own"],
                "base_hold_net": s0["hold"]["net_own"], "opt_hold_net": s1["hold"]["net_own"],
                "opt_full_pf": s1["full"]["profit_factor"], "opt_hold_pf": s1["hold"]["profit_factor"],
            })
        for src_tag, spec in kept:
            skey = str(spec["strategy_key"])
            g2 = p2.loc[p2["strategy_key"].eq(skey)]
            s2 = evaluate_trades_split(g2, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            per_strat_delta_rows.append({
                "profile": prof, "category": "NEW", "source_group": src_tag,
                "strategy_key": skey, "display_id": spec["display_id"], "changed": True,
                "base_trades": 0, "opt_trades": s2["full"]["trades"], "retention_pct": 100.0,
                "base_full_net": 0.0, "opt_full_net": s2["full"]["net_own"], "delta_full_net": s2["full"]["net_own"],
                "base_m2m_dd": 0.0, "opt_m2m_dd": s2["full"]["m2m_dd"],
                "base_dev_net": 0.0, "opt_dev_net": s2["dev"]["net_own"],
                "base_val_net": 0.0, "opt_val_net": s2["val"]["net_own"],
                "base_hold_net": 0.0, "opt_hold_net": s2["hold"]["net_own"],
                "opt_full_pf": s2["full"]["profit_factor"], "opt_hold_pf": s2["hold"]["profit_factor"],
            })

    # Also include official P3_PLUS49_GUARD17 reference rows in FINAL_PORTFOLIO_COMPARISON.csv
    off_port = pd.read_csv(OFFICIAL_DIR / "PORTFOLIO_SUMMARY.csv")
    for r in off_port.itertuples():
        port_summary_rows.append({
            "portfolio": "OFFICIAL_REF_P3_PLUS49",
            "profile": str(r.profile),
            "strategies": 49,
            "full_trades": int(r.trades),
            "full_net": float(r.net_own),
            "full_pf": float(r.profit_factor),
            "full_exp": float(r.expectancy),
            "full_wr_pct": np.nan,
            "full_closed_dd": float(r.closed_dd),
            "full_m2m_dd": float(r.m2m_dd),
            "full_net_over_m2m": float(r.net_own / r.m2m_dd),
            "full_max_sl_streak": int(r.max_sl_streak),
            "peak_concurrent_legs": int(r.peak_concurrent_legs),
            "peak_margin": float(r.peak_margin),
            "buy_net": float(r.buy_net),
            "sell_net": float(r.sell_net),
            "fees": float(r.fees),
            "funding": float(r.funding),
            "slippage": float(r.slippage),
            "dev_trades": int(r.dev_trades),
            "dev_net": float(r.dev_net),
            "dev_pf": float(r.dev_pf),
            "val_trades": int(r.val_trades),
            "val_net": float(r.val_net),
            "val_pf": float(r.val_pf),
            "dv_trades": int(r.dev_trades + r.val_trades),
            "dv_net": float(r.dev_net + r.val_net),
            "dv_m2m_dd": np.nan,
            "hold_trades": int(r.hold_trades),
            "hold_net": float(r.hold_net),
            "hold_pf": float(r.hold_pf),
            "hold_closed_dd": np.nan,
            "hold_m2m_dd": np.nan,
        })

    # ------------------------------------------------------------------
    # Full 3Y Independence Audit (STRESS): each kept new vs P0 & P1
    # ------------------------------------------------------------------
    print("\n=== FULL 3Y INDEPENDENCE AUDIT (STRESS) ===")
    p0_s = p0_trades_by_prof["STRESS"]
    p1_s = p1_trades_by_prof["STRESS"]
    p2_s = p2_trades_by_prof["STRESS"]
    for src_tag, spec in kept:
        skey = str(spec["strategy_key"])
        g = p2_s.loc[p2_s["strategy_key"].eq(skey)]
        ind_p0_full = compute_independence_vs_baseline(g, p0_s, start_ms=DEV_START_MS, end_ms=FULL_END_MS)
        ind_p1_full = compute_independence_vs_baseline(g, p1_s, start_ms=DEV_START_MS, end_ms=FULL_END_MS)
        ind_p0_dv = compute_independence_vs_baseline(g, p0_s, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
        indep_rows.append({
            "display_id": spec["display_id"],
            "strategy_key": skey,
            "source_group": src_tag,
            "timeframe": spec["timeframe"],
            "guard_mode": spec["guard_mode"],
            "causality_3y": caus_results.get(spec["display_id"], ""),
            "dv_corr_vs_p0": ind_p0_dv["corr_vs_portfolio"],
            "full_corr_vs_p0": ind_p0_full["corr_vs_portfolio"],
            "full_max_corr_vs_p0": ind_p0_full["max_corr_vs_existing"],
            "full_max_corr_key_p0": ind_p0_full["max_corr_key"],
            "full_max_ov_vs_p0": ind_p0_full["max_overlap_vs_existing"],
            "full_max_ov_key_p0": ind_p0_full["max_overlap_key"],
            "full_max_lj_vs_p0": ind_p0_full["max_loss_jaccard_vs_existing"],
            "full_corr_vs_p1": ind_p1_full["corr_vs_portfolio"],
            "full_max_corr_vs_p1": ind_p1_full["max_corr_vs_existing"],
        })
        print(
            f"  {spec['display_id']:18s} | corr_P0={ind_p0_full['corr_vs_portfolio']:+.3f} "
            f"maxC={ind_p0_full['max_corr_vs_existing']:.3f} ({ind_p0_full['max_corr_key']}) "
            f"maxOV={ind_p0_full['max_overlap_vs_existing']:.3f} maxLJ={ind_p0_full['max_loss_jaccard_vs_existing']:.3f}"
        )

    # Also aggregate P2_NEW_ONLY vs P1_OPT_EXISTING_49
    sc_p2 = daily_pnl_series(p2_s, DEV_START_MS, FULL_END_MS)
    sc_p1 = daily_pnl_series(p1_s, DEV_START_MS, FULL_END_MS)
    sc_p0 = daily_pnl_series(p0_s, DEV_START_MS, FULL_END_MS)
    print(f"  AGGREGATE P2_NEW_ONLY daily PnL corr vs P0={float(sc_p2.corr(sc_p0)):+.3f}, vs P1={float(sc_p2.corr(sc_p1)):+.3f}")
    # Also HOLD-only correlation
    sc_p2_h = daily_pnl_series(p2_s, HOLD_START_MS, FULL_END_MS)
    sc_p1_h = daily_pnl_series(p1_s, HOLD_START_MS, FULL_END_MS)
    print(f"  HOLD-ONLY P2_NEW_ONLY daily PnL corr vs P1={float(sc_p2_h.corr(sc_p1_h)):+.3f}")

    # Save outputs
    pd.DataFrame(port_summary_rows).to_csv(LAB_DIR / "FINAL_PORTFOLIO_COMPARISON.csv", index=False)
    pd.DataFrame(per_strat_delta_rows).to_csv(LAB_DIR / "FINAL_PER_STRATEGY_DELTA.csv", index=False)
    pd.DataFrame(indep_rows).to_csv(LAB_DIR / "FINAL_INDEPENDENCE_AUDIT.csv", index=False)
    pd.concat(ledger_parts, ignore_index=True).to_parquet(LAB_DIR / "FINAL_TRADE_LEDGER.parquet", index=False)

    meta_out = {
        "kept_new_strategies": [s["display_id"] for _, s in kept],
        "kept_new_keys": [s["strategy_key"] for _, s in kept],
        "dropped_new_dedup": dropped_keys,
        "causality_results": caus_results,
        "agg_corr_p2_vs_p0_full_stress": float(sc_p2.corr(sc_p0)),
        "agg_corr_p2_vs_p1_full_stress": float(sc_p2.corr(sc_p1)),
        "agg_corr_p2_vs_p1_hold_stress": float(sc_p2_h.corr(sc_p1_h)),
    }
    (LAB_DIR / "FINAL_META.json").write_text(json.dumps(meta_out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\nSaved all FINAL_* artifacts successfully.")


if __name__ == "__main__":
    main()
