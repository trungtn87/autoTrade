"""Ablation experiment: Does PLUS61_OPT_V1 need BE trailing SL and time-stop?

Strictly local research / read-only against finalized registries and baselines.
Variants tested per target strategy (17 strategies using BE and/or time-stop):
  A. Local PLUS61_OPT_V1 current: exact TP, SL, BE, time-stop, guard.
  B. No order edit: same TP/SL/guard as A, NO BE, NO time-stop.
  C. Time-stop only: same TP/SL/guard/time-stop as A, NO BE. (Only BTC C1, BTC C13, ETH C1.)
  D. Live current (PLUS49_GUARD17 baseline): TP/SL/guard from REGISTRY_49 (ETH_ICT07: no 4% SL cap),
     NO BE, NO time-stop. (Not applicable to the 3 N strategies.)

Hard gate:
  Variant A MUST reproduce exact trade count and PnL of all 17 strategies in
  research/v3_plus61_official/COMPARISON_LEDGERS.parquet (across IDEAL/BASE/STRESS).
  Stops immediately with AssertionError if any mismatch is detected.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    DEV_START_MS,
    FULL_END_MS,
    HOLD_START_MS,
    LAB_DIR,
    OFFICIAL_DIR as P49_DIR,
    VAL_START_MS,
    compute_exact_m2m_dd,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.evaluate_final_portfolio import (
    build_ict6_signals_full,
    generate_new_strategy_signals,
)
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import (
    apply_exit_params,
    load_all_new12_specs,
)
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import (
    apply_causal_filter,
    build_causal_filter_frame,
)

P61_DIR = REPO_ROOT / "research" / "v3_plus61_official"
OUT_DIR = REPO_ROOT / "research" / "v3_plus61_no_order_edit"

PROFILES: tuple[str, ...] = ("IDEAL", "BASE", "STRESS")
PERIODS: tuple[str, ...] = ("FULL", "DEV", "VAL", "HOLD")
VARIANT_C_KEYS: set[str] = {"BTC-USDT/1", "BTC-USDT/103", "ETH-USDT/1"}
NEW_N3_KEYS: set[str] = {
    "BTC-USDT/N3_BTC_H2_BBKC12",
    "ETH-USDT/N3_ETH_H2_BBKC12",
    "ETH-USDT/N5_H6_M2",
}


def _slice_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    if df is None or df.empty:
        return df if df is not None else pd.DataFrame()
    if period == "FULL":
        return df
    ems = df["entry_time_ms"].to_numpy(dtype=np.int64)
    if period == "DEV":
        return df.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)]
    if period == "VAL":
        return df.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)]
    if period == "HOLD":
        return df.loc[(ems >= HOLD_START_MS) & (ems < FULL_END_MS)]
    if period == "DEV_VAL":
        return df.loc[(ems >= DEV_START_MS) & (ems < HOLD_START_MS)]
    raise ValueError(f"Unknown period: {period}")


def _metrics_for_df(df: pd.DataFrame, m1_by_sym: dict) -> dict[str, Any]:
    if df is None or df.empty:
        return {
            "trades": 0,
            "pnl": 0.0,
            "profit_factor": 0.0,
            "win_rate_pct": 0.0,
            "expectancy": 0.0,
            "closed_dd": 0.0,
            "max_dd_m2m": 0.0,
            "peak_concurrent_legs": 0,
            "peak_margin": 0.0,
            "tp_count": 0,
            "sl_count": 0,
            "be_count": 0,
            "time_stop_count": 0,
            "force_close_count": 0,
            "fees": 0.0,
            "funding": 0.0,
            "slippage": 0.0,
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
    return {
        "trades": int(len(df)),
        "pnl": float(pnl.sum()),
        "profit_factor": float(pf),
        "win_rate_pct": float((pnl > 0).mean() * 100.0),
        "expectancy": float(pnl.mean()),
        "closed_dd": closed_dd,
        "max_dd_m2m": float(m2m_dd),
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


def _build_variant_signals_and_sim(
    *,
    skey: str,
    reg_row: pd.Series,
    variant: str,
    profile: str,
    base_sigs: pd.DataFrame,
    p43_strats: dict[str, Any],
    ict_cfg: dict[str, Any],
    new_exit_strats: dict[str, Any],
    all_new_map: dict[str, tuple[str, dict[str, Any]]],
    ict_sigs_a: pd.DataFrame,
    ict_sigs_d: pd.DataFrame,
    new_sig_map: dict[str, pd.DataFrame],
    filter_frames: dict[str, pd.DataFrame],
    m1: dict,
    funding: dict,
    m15_ind: dict,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    sg = str(reg_row["source_group"])

    if sg in ("PRUNE23", "TV20"):
        sub = base_sigs.loc[base_sigs["strategy_key"].eq(skey)].copy()
        sc = p43_strats[skey]
        fn = str(sc.get("filter_name", "NONE"))
        if fn != "NONE":
            sub = apply_causal_filter(sub, fn, filter_frames)

        base_gm = str(reg_row["guard_mode"])
        if variant == "A":
            gm = str(sc["guard_mode"])
            tp_m = float(sc.get("tp_mult", 1.0))
            sl_m = float(sc.get("sl_mult", 1.0))
            be_r = sc.get("be_trigger_ratio")
            be_off = float(sc.get("be_offset_pct") or 0.0012)
            mh = sc.get("max_bars_held")
        elif variant == "B":
            gm = str(sc["guard_mode"])
            tp_m = float(sc.get("tp_mult", 1.0))
            sl_m = float(sc.get("sl_mult", 1.0))
            be_r = None
            be_off = 0.0012
            mh = None
        elif variant == "C":
            gm = str(sc["guard_mode"])
            tp_m = float(sc.get("tp_mult", 1.0))
            sl_m = float(sc.get("sl_mult", 1.0))
            be_r = None
            be_off = 0.0012
            mh = sc.get("max_bars_held")
        elif variant == "D":
            # Exact live baseline from REGISTRY_49 (base_sigs already has live tp_pct, sl_pct, guard_mode)
            gm = str(sub["guard_mode"].iloc[0])
            tp_m = 1.0
            sl_m = 1.0
            be_r = None
            be_off = 0.0012
            mh = None
        else:
            raise ValueError(f"Unsupported variant {variant}")

        sub["guard_mode"] = gm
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
        meta = {
            "guard_mode": gm,
            "tp_pct_eff": float(sub["tp_pct"].iloc[0]) * tp_m,
            "sl_pct_eff": float(sub["sl_pct"].iloc[0]) * sl_m,
            "be_trigger_ratio_eff": float(be_r) if be_r is not None else np.nan,
            "max_bars_held_eff": int(mh) if mh is not None else np.nan,
        }
        return tr, meta

    if sg == "ICT6":
        ic = ict_cfg["ETH_ICT07"]
        if variant == "A":
            sub = ict_sigs_a.loc[ict_sigs_a["strategy_key"].eq(skey)].copy()
            be_off = float(sub["be_offset_pct"].iloc[0])
            be_r_meta = float(ic["be_trigger_r"]) if ic.get("be_trigger_r") is not None else np.nan
            mh_meta = int(ic["max_bars_held"]) if ic.get("max_bars_held") is not None else np.nan
            sl_cap_meta = float(ic["max_sl_pct"]) if ic.get("max_sl_pct") is not None else np.nan
        elif variant == "B":
            sub = ict_sigs_a.loc[ict_sigs_a["strategy_key"].eq(skey)].copy()
            sub["be_trigger_pct"] = np.nan
            sub["max_bars_held"] = np.nan
            be_off = 0.0012
            be_r_meta = np.nan
            mh_meta = np.nan
            sl_cap_meta = float(ic["max_sl_pct"]) if ic.get("max_sl_pct") is not None else np.nan
        elif variant == "D":
            # Same as local ICT07 signal rules, NO 4% SL cap, NO BE, NO time-stop
            sub = ict_sigs_d.loc[ict_sigs_d["strategy_key"].eq(skey)].copy()
            sub["be_trigger_pct"] = np.nan
            sub["max_bars_held"] = np.nan
            be_off = 0.0012
            be_r_meta = np.nan
            mh_meta = np.nan
            sl_cap_meta = np.nan
        else:
            raise ValueError(f"Unsupported variant {variant} for {skey}")

        tr = simulate_signals(
            sub,
            m1_by_sym=m1,
            funding_by_sym=funding,
            m15_ind_by_sym=m15_ind,
            profile=profile,
            be_offset_pct=be_off,
            end_ms_exclusive=FULL_END_MS,
        )
        meta = {
            "guard_mode": str(sub["guard_mode"].iloc[0]),
            "tp_pct_eff": np.nan,  # structural dynamic TP
            "sl_pct_eff": np.nan,  # structural dynamic SL
            "be_trigger_ratio_eff": be_r_meta,
            "max_bars_held_eff": mh_meta,
            "sl_max_cap_eff": sl_cap_meta,
        }
        return tr, meta

    if sg in ("NEW_INTRADAY", "NEW_SWING"):
        _, spec = all_new_map[skey]
        ec = new_exit_strats[skey]
        sig_raw = new_sig_map[skey]
        if variant == "A":
            be_r = ec["be_trigger_ratio"]
            be_off = float(ec["be_offset_pct"])
            mh = ec["max_bars_held"]
        elif variant == "B":
            be_r = None
            be_off = float(ec["be_offset_pct"])
            mh = None
        else:
            raise ValueError(f"Unsupported variant {variant} for {skey}")

        sig_mod = apply_exit_params(
            sig_raw,
            sl_max_cap=ec["sl_max_cap"],
            tp_mode=ec["tp_mode"],
            be_trigger_ratio=be_r,
            be_offset_pct=be_off,
            max_bars_held=mh,
        )
        tr = simulate_signals(
            sig_mod,
            m1_by_sym=m1,
            funding_by_sym=funding,
            m15_ind_by_sym=m15_ind,
            profile=profile,
            guard_modes_by_key={skey: str(spec["guard_mode"])},  # type: ignore[dict-item]
            be_offset_pct=be_off,
            end_ms_exclusive=FULL_END_MS,
        )
        meta = {
            "guard_mode": str(spec["guard_mode"]),
            "tp_pct_eff": np.nan,  # ATR dynamic TP
            "sl_pct_eff": np.nan,  # ATR dynamic SL
            "be_trigger_ratio_eff": float(be_r) if be_r is not None else np.nan,
            "max_bars_held_eff": int(mh) if mh is not None else np.nan,
        }
        return tr, meta

    raise ValueError(f"Unexpected source_group: {sg}")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("Loading frozen PLUS61 config, registry, baseline ledgers, and cached M1/M15/funding...")
    frozen = json.loads((P61_DIR / "FROZEN_CONFIG.json").read_text(encoding="utf-8"))
    reg61 = pd.read_csv(P61_DIR / "REGISTRY_61.csv")
    reg49 = pd.read_csv(P49_DIR / "REGISTRY_49.csv")
    cmp_ledgers = pd.read_parquet(P61_DIR / "COMPARISON_LEDGERS.parquet")
    full_ledger_p61 = pd.read_parquet(P61_DIR / "TRADE_LEDGER_PLUS61.parquet")

    target_reg = reg61.loc[
        reg61["be_trigger_ratio"].notna() | reg61["max_bars_held"].notna()
    ].sort_values(["symbol", "source_group", "combo_id"], kind="mergesort").reset_index(drop=True)
    assert len(target_reg) == 17, f"Expected 17 target strategies, got {len(target_reg)}"
    target_keys = target_reg["strategy_key"].tolist()
    print(f"Target 17 strategies: {target_keys}")

    # Load frozen embedded configs (do NOT touch/modify)
    p43_strats = frozen["embedded_configs"]["prune23_tv20_tv04base"]
    ict_cfg = frozen["embedded_configs"]["ict6"]
    new_exit_strats = frozen["embedded_configs"]["new12_exit"]

    # Sanity verify ETH_ICT07 config matches opt_ict6_config.json
    ict_cfg_d = json.loads(json.dumps(ict_cfg))
    ict_cfg_d["ETH_ICT07"] = {
        **ict_cfg_d["ETH_ICT07"],
        "max_sl_pct": None,
        "be_trigger_r": None,
        "max_bars_held": None,
    }

    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}

    ict_sigs_a = build_ict6_signals_full(m15, ict_cfg)
    ict_sigs_d = build_ict6_signals_full(m15, ict_cfg_d)

    all_new_specs = load_all_new12_specs()
    all_new_map = {str(spec["strategy_key"]): (src_tag, spec) for src_tag, spec in all_new_specs}
    new_sig_map = {
        skey: generate_new_strategy_signals(all_new_map[skey][1], m15[str(all_new_map[skey][1]["symbol"])], all_new_map[skey][0])
        for skey in NEW_N3_KEYS
    }

    # Reference ledgers for parity verification (from COMPARISON_LEDGERS.parquet)
    ref_a = cmp_ledgers.loc[
        cmp_ledgers["portfolio"].isin(["PLUS49_OPT_TV04BASE", "NEW12_OPT"])
    ]
    ref_d = cmp_ledgers.loc[cmp_ledgers["portfolio"].eq("PLUS49_GUARD17")]

    # Run all (strategy, variant, profile) simulations
    sim_trades: dict[tuple[str, str, str], pd.DataFrame] = {}
    sim_meta: dict[tuple[str, str], dict[str, Any]] = {}
    parity_failures: list[str] = []

    print("\n=== STEP 1: Simulating all 17 strategies x variants x 3 profiles + parity check ===")
    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        disp = str(row.display_id)
        reg_series = target_reg.loc[target_reg["strategy_key"].eq(skey)].iloc[0]

        variants = ["A", "B"]
        if skey in VARIANT_C_KEYS:
            variants.append("C")
        if skey not in NEW_N3_KEYS:
            variants.append("D")

        for var in variants:
            for prof in PROFILES:
                tr, meta = _build_variant_signals_and_sim(
                    skey=skey,
                    reg_row=reg_series,
                    variant=var,
                    profile=prof,
                    base_sigs=base_sigs,
                    p43_strats=p43_strats,
                    ict_cfg=ict_cfg,
                    new_exit_strats=new_exit_strats,
                    all_new_map=all_new_map,
                    ict_sigs_a=ict_sigs_a,
                    ict_sigs_d=ict_sigs_d,
                    new_sig_map=new_sig_map,
                    filter_frames=filter_frames,
                    m1=m1,
                    funding=funding,
                    m15_ind=m15_ind,
                )
                sim_trades[(skey, var, prof)] = tr
                sim_meta[(skey, var)] = meta

                # Strict parity check for Variant A vs COMPARISON_LEDGERS.parquet
                if var == "A":
                    ref_sub = ref_a.loc[(ref_a["profile"].eq(prof)) & (ref_a["strategy_key"].eq(skey))]
                    got_n = len(tr)
                    ref_n = len(ref_sub)
                    got_pnl = float(tr["pnl_own_entry"].sum()) if not tr.empty else 0.0
                    ref_pnl = float(ref_sub["pnl_own_entry"].sum()) if not ref_sub.empty else 0.0
                    diff = abs(got_pnl - ref_pnl)
                    if got_n != ref_n or diff > 1e-6:
                        parity_failures.append(
                            f"A MISMATCH {disp} ({skey}) {prof}: trades {got_n} vs {ref_n}, pnl {got_pnl:.8f} vs {ref_pnl:.8f} (diff={diff:.2e})"
                        )

                # Bonus check for Variant D vs PLUS49_GUARD17 in COMPARISON_LEDGERS.parquet
                if var == "D":
                    ref_sub = ref_d.loc[(ref_d["profile"].eq(prof)) & (ref_d["strategy_key"].eq(skey))]
                    got_n = len(tr)
                    ref_n = len(ref_sub)
                    got_pnl = float(tr["pnl_own_entry"].sum()) if not tr.empty else 0.0
                    ref_pnl = float(ref_sub["pnl_own_entry"].sum()) if not ref_sub.empty else 0.0
                    diff = abs(got_pnl - ref_pnl)
                    if got_n != ref_n or diff > 1e-6:
                        parity_failures.append(
                            f"D MISMATCH {disp} ({skey}) {prof}: trades {got_n} vs {ref_n}, pnl {got_pnl:.8f} vs {ref_pnl:.8f} (diff={diff:.2e})"
                        )

    if parity_failures:
        print("PARITY CHECK FAILED:")
        for msg in parity_failures:
            print("  ", msg)
        raise SystemExit(1)

    print("PARITY CHECK PASSED 100%:")
    print("  - All 17 strategies Variant A match COMPARISON_LEDGERS.parquet (PLUS49_OPT_TV04BASE + NEW12_OPT) exactly (diff <= 1e-6) across IDEAL/BASE/STRESS.")
    print("  - All 14 old strategies Variant D match COMPARISON_LEDGERS.parquet (PLUS49_GUARD17) exactly (diff <= 1e-6) across IDEAL/BASE/STRESS.")

    # Save exact per-strategy metrics
    print("\n=== STEP 2: Exporting no_order_edit_per_strategy.csv ===")
    per_rows: list[dict[str, Any]] = []
    # Precompute A metrics lookup for deltas
    a_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        for prof in PROFILES:
            df_a = sim_trades[(skey, "A", prof)]
            for period in PERIODS:
                a_cache[(skey, period, prof)] = _metrics_for_df(_slice_period(df_a, period), m1)

    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        disp = str(row.display_id)
        sym = str(row.symbol)
        sg = str(row.source_group)
        tf = str(row.timeframe)
        variants = ["A", "B"]
        if skey in VARIANT_C_KEYS:
            variants.append("C")
        if skey not in NEW_N3_KEYS:
            variants.append("D")

        for var in variants:
            meta = sim_meta[(skey, var)]
            for prof in PROFILES:
                df_full = sim_trades[(skey, var, prof)]
                for period in PERIODS:
                    sub = _slice_period(df_full, period)
                    m = _metrics_for_df(sub, m1) if var != "A" else a_cache[(skey, period, prof)]
                    m_a = a_cache[(skey, period, prof)]
                    per_rows.append({
                        "strategy_key": skey,
                        "display_id": disp,
                        "symbol": sym,
                        "source_group": sg,
                        "timeframe": tf,
                        "variant": var,
                        "period": period,
                        "profile": prof,
                        "guard_mode": meta["guard_mode"],
                        "tp_pct": meta["tp_pct_eff"],
                        "sl_pct": meta["sl_pct_eff"],
                        "be_trigger_ratio": meta["be_trigger_ratio_eff"],
                        "max_bars_held": meta["max_bars_held_eff"],
                        "trades": m["trades"],
                        "pnl": m["pnl"],
                        "profit_factor": m["profit_factor"],
                        "win_rate_pct": m["win_rate_pct"],
                        "expectancy": m["expectancy"],
                        "closed_dd": m["closed_dd"],
                        "max_dd_m2m": m["max_dd_m2m"],
                        "tp_count": m["tp_count"],
                        "sl_count": m["sl_count"],
                        "be_count": m["be_count"],
                        "time_stop_count": m["time_stop_count"],
                        "force_close_count": m["force_close_count"],
                        "fees": m["fees"],
                        "funding": m["funding"],
                        "slippage": m["slippage"],
                        "delta_pnl_vs_a": m["pnl"] - m_a["pnl"],
                        "delta_m2m_dd_vs_a": m["max_dd_m2m"] - m_a["max_dd_m2m"],
                    })

    per_df = pd.DataFrame(per_rows)
    per_df.to_csv(OUT_DIR / "no_order_edit_per_strategy.csv", index=False)
    print(f"Saved {len(per_df)} rows to no_order_edit_per_strategy.csv")

    # STEP 3: Select B vs D strictly on DEV+VAL STRESS (never look at HOLD!)
    print("\n=== STEP 3: Selection B vs D strictly on DEV+VAL STRESS ===")
    sel_choice: dict[str, str] = {}
    sel_rows: list[dict[str, Any]] = []
    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        disp = str(row.display_id)
        if skey in NEW_N3_KEYS:
            sel_choice[skey] = "B"
            dv_b = _metrics_for_df(_slice_period(sim_trades[(skey, "B", "STRESS")], "DEV_VAL"), m1)
            sel_rows.append({
                "strategy_key": skey,
                "display_id": disp,
                "chosen_variant": "B",
                "rule": "NEW_N3_DEFAULT_B",
                "dv_stress_trades_b": dv_b["trades"],
                "dv_stress_pnl_b": dv_b["pnl"],
                "dv_stress_m2m_dd_b": dv_b["max_dd_m2m"],
                "dv_stress_pf_b": dv_b["profit_factor"],
                "dv_stress_trades_d": np.nan,
                "dv_stress_pnl_d": np.nan,
                "dv_stress_m2m_dd_d": np.nan,
                "dv_stress_pf_d": np.nan,
                "b_minus_d_dv_pnl": np.nan,
            })
        else:
            dv_b = _metrics_for_df(_slice_period(sim_trades[(skey, "B", "STRESS")], "DEV_VAL"), m1)
            dv_d = _metrics_for_df(_slice_period(sim_trades[(skey, "D", "STRESS")], "DEV_VAL"), m1)
            dv_a = _metrics_for_df(_slice_period(sim_trades[(skey, "A", "STRESS")], "DEV_VAL"), m1)
            # Selection criterion: higher DEV+VAL STRESS PnL (ties break by lower M2M DD)
            if dv_b["pnl"] > dv_d["pnl"] or (abs(dv_b["pnl"] - dv_d["pnl"]) < 1e-12 and dv_b["max_dd_m2m"] <= dv_d["max_dd_m2m"]):
                chosen = "B"
            else:
                chosen = "D"
            sel_choice[skey] = chosen
            sel_rows.append({
                "strategy_key": skey,
                "display_id": disp,
                "chosen_variant": chosen,
                "rule": "HIGHER_DEV_VAL_STRESS_PNL",
                "dv_stress_pnl_a": dv_a["pnl"],
                "dv_stress_m2m_dd_a": dv_a["max_dd_m2m"],
                "dv_stress_trades_b": dv_b["trades"],
                "dv_stress_pnl_b": dv_b["pnl"],
                "dv_stress_m2m_dd_b": dv_b["max_dd_m2m"],
                "dv_stress_pf_b": dv_b["profit_factor"],
                "dv_stress_trades_d": dv_d["trades"],
                "dv_stress_pnl_d": dv_d["pnl"],
                "dv_stress_m2m_dd_d": dv_d["max_dd_m2m"],
                "dv_stress_pf_d": dv_d["profit_factor"],
                "b_minus_d_dv_pnl": dv_b["pnl"] - dv_d["pnl"],
                "b_over_d_net_m2m_diff": (
                    (dv_b["pnl"] / dv_b["max_dd_m2m"] if dv_b["max_dd_m2m"] > 0 else 0.0)
                    - (dv_d["pnl"] / dv_d["max_dd_m2m"] if dv_d["max_dd_m2m"] > 0 else 0.0)
                ),
            })
            print(f"  {disp:16s} | A={dv_a['pnl']:+7.2f} | B={dv_b['pnl']:+7.2f} (DD {dv_b['max_dd_m2m']:5.2f}) | D={dv_d['pnl']:+7.2f} (DD {dv_d['max_dd_m2m']:5.2f}) -> {chosen}")

    sel_df = pd.DataFrame(sel_rows)
    sel_df.to_csv(OUT_DIR / "selection_dev_val_stress.csv", index=False)

    # STEP 4: Full 61-strategy portfolio comparisons (44 other strategies unchanged)
    print("\n=== STEP 4: Exporting no_order_edit_portfolio.csv ===")
    base_44 = full_ledger_p61.loc[~full_ledger_p61["strategy_key"].isin(target_keys)].copy()

    portfolio_defs: list[tuple[str, str, dict[str, str | None]]] = [
        ("ALL_17_A", "All 17 at A (PLUS61_OPT_V1 exact)", {k: "A" for k in target_keys}),
        ("ALL_17_B", "All 17 at B (no BE/time-stop)", {k: "B" for k in target_keys}),
        ("OLD14_D_N3_B", "14 old at D (live TP/SL/guard), 3 N at B", {k: ("B" if k in NEW_N3_KEYS else "D") for k in target_keys}),
        ("OLD14_D_NO_N3", "14 old at D (live TP/SL/guard), 3 N dropped (58 strats)", {k: (None if k in NEW_N3_KEYS else "D") for k in target_keys}),
        ("SELECT_BD_DEVVAL_STRESS_N3_B", "Each of 14 old picks B/D on DEV+VAL STRESS; 3 N at B", sel_choice),
    ]

    port_rows: list[dict[str, Any]] = []
    # Also save ALL_17_A metrics for delta comparison
    port_a_cache: dict[tuple[str, str], dict[str, Any]] = {}

    for pname, pdesc, mapping in portfolio_defs:
        for prof in PROFILES:
            parts = [base_44.loc[base_44["profile"].eq(prof)]]
            active_strats = int(base_44.loc[base_44["profile"].eq(prof), "strategy_key"].nunique())
            for skey in target_keys:
                v = mapping[skey]
                if v is None:
                    continue
                active_strats += 1
                df_sv = sim_trades[(skey, v, prof)]
                if not df_sv.empty:
                    parts.append(df_sv)
            comb = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"], kind="mergesort").reset_index(drop=True)

            # Verify ALL_17_A matches TRADE_LEDGER_PLUS61 exactly
            if pname == "ALL_17_A":
                ref_p = full_ledger_p61.loc[full_ledger_p61["profile"].eq(prof)]
                assert len(comb) == len(ref_p), f"Portfolio A trades mismatch {prof}: {len(comb)} vs {len(ref_p)}"
                assert abs(float(comb["pnl_own_entry"].sum()) - float(ref_p["pnl_own_entry"].sum())) < 1e-6, f"Portfolio A PnL mismatch {prof}"

            for period in PERIODS:
                sub = _slice_period(comb, period)
                m = _metrics_for_df(sub, m1)
                if pname == "ALL_17_A":
                    port_a_cache[(period, prof)] = m
                m_a = port_a_cache[(period, prof)]
                port_rows.append({
                    "portfolio_case": pname,
                    "description": pdesc,
                    "strategies": active_strats,
                    "period": period,
                    "profile": prof,
                    "trades": m["trades"],
                    "pnl": m["pnl"],
                    "profit_factor": m["profit_factor"],
                    "win_rate_pct": m["win_rate_pct"],
                    "expectancy": m["expectancy"],
                    "closed_dd": m["closed_dd"],
                    "max_dd_m2m": m["max_dd_m2m"],
                    "net_over_m2m": (m["pnl"] / m["max_dd_m2m"]) if m["max_dd_m2m"] > 0 else 0.0,
                    "peak_concurrent_legs": m["peak_concurrent_legs"],
                    "peak_margin": m["peak_margin"],
                    "tp_count": m["tp_count"],
                    "sl_count": m["sl_count"],
                    "be_count": m["be_count"],
                    "time_stop_count": m["time_stop_count"],
                    "force_close_count": m["force_close_count"],
                    "fees": m["fees"],
                    "funding": m["funding"],
                    "slippage": m["slippage"],
                    "delta_pnl_vs_all_a": m["pnl"] - m_a["pnl"],
                    "delta_m2m_dd_vs_all_a": m["max_dd_m2m"] - m_a["max_dd_m2m"],
                })

    port_df = pd.DataFrame(port_rows)
    port_df.to_csv(OUT_DIR / "no_order_edit_portfolio.csv", index=False)
    print(f"Saved {len(port_df)} rows to no_order_edit_portfolio.csv")

    # Print summary tables to stdout for inspection
    print("\n=== SUMMARY: PER-STRATEGY STRESS (FULL & HOLD) ===")
    sp = per_df.loc[per_df["profile"].eq("STRESS")]
    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        disp = str(row.display_id)
        sub = sp.loc[sp["strategy_key"].eq(skey)]
        full_bits = []
        hold_bits = []
        for v in ["A", "B", "C", "D"]:
            rf = sub.loc[(sub["variant"].eq(v)) & (sub["period"].eq("FULL"))]
            rh = sub.loc[(sub["variant"].eq(v)) & (sub["period"].eq("HOLD"))]
            if not rf.empty:
                r = rf.iloc[0]
                full_bits.append(f"{v}:{r['pnl']:+6.2f}/{r['max_dd_m2m']:4.1f}(n={int(r['trades'])},be={int(r['be_count'])},ts={int(r['time_stop_count'])})")
            if not rh.empty:
                r = rh.iloc[0]
                hold_bits.append(f"{v}:{r['pnl']:+5.2f}/{r['max_dd_m2m']:4.1f}(n={int(r['trades'])})")
        print(f"{disp:16s} | FULL: {' | '.join(full_bits)}")
        print(f"{'':16s} | HOLD: {' | '.join(hold_bits)}")

    print("\n=== SUMMARY: PORTFOLIO STRESS (FULL & HOLD) ===")
    ps = port_df.loc[port_df["profile"].eq("STRESS") & port_df["period"].isin(["FULL", "HOLD"])]
    cols = ["portfolio_case", "strategies", "period", "trades", "pnl", "profit_factor", "win_rate_pct", "max_dd_m2m", "net_over_m2m", "delta_pnl_vs_all_a", "delta_m2m_dd_vs_all_a"]
    print(ps[cols].to_string(index=False))


if __name__ == "__main__":
    main()
