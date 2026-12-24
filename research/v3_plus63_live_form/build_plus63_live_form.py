"""Part 1: Build PLUS63_LIVE_FORM (no BE, no time-stop) matching live main 55b05de execution semantics.

- Keeps all 63 strategies from PLUS63_OPT_V1: exact same signals, guard modes, TP/SL,
  SL caps, and NO_H4_ATR_Q90 filter.
- Removes ALL breakeven (BE) and time-stop (max_bars_held) order edits.
- Strict hard gates:
  1. The 61 old strategies MUST match ALL_17_B in research/v3_plus61_no_order_edit/
     (trade count, PnL, PF, M2M DD across IDEAL/BASE/STRESS and FULL/DEV/VAL/HOLD).
  2. O2_ETH_H4_44 and O8_BTC_H6_176 MUST match PLUS63_OPT_V1 exactly.
- Does NOT modify v3_plus61_official, v3_plus63_official, main, live, DB, or BingX.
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    DEV_START_MS,
    FULL_END_MS,
    HOLD_START_MS,
    LAB_DIR,
    VAL_START_MS,
    compute_exact_m2m_dd,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
)
from research.v3_plus49_opt_and_new_lab.evaluate_final_portfolio import (
    build_ict6_signals_full,
    generate_new_strategy_signals,
)
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import load_all_new12_specs
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import build_causal_filter_frame
from research.v3_plus61_no_order_edit.run_no_order_edit import (
    NEW_N3_KEYS,
    _build_variant_signals_and_sim,
)

P61_DIR = REPO_ROOT / "research" / "v3_plus61_official"
P63_DIR = REPO_ROOT / "research" / "v3_plus63_official"
NO_EDIT_DIR = REPO_ROOT / "research" / "v3_plus61_no_order_edit"
OUT_DIR = REPO_ROOT / "research" / "v3_plus63_live_form"

PROFILES = ("IDEAL", "BASE", "STRESS")
PERIODS = ("FULL", "DEV", "VAL", "HOLD")
NEW2_KEYS = ("ETH-USDT/O2_ETH_H4_44", "BTC-USDT/O8_BTC_H6_176")

SEMANTICS_COLS = [
    "symbol", "combo_id", "display_id", "source_group", "timeframe",
    "guard_mode", "exit_mode", "tp_mode", "tp_pct", "sl_pct",
    "rr_ratio", "sl_buffer_atr", "min_sl_pct", "max_sl_pct",
    "be_trigger_ratio", "be_offset_pct", "max_bars_held", "filter_name",
    "changed_from_plus49",
]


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


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("=== PART 1: Building PLUS63_LIVE_FORM (no BE, no time-stop) ===")

    frozen61 = json.loads((P61_DIR / "FROZEN_CONFIG.json").read_text(encoding="utf-8"))
    reg61 = pd.read_csv(P61_DIR / "REGISTRY_61.csv")
    reg63 = pd.read_csv(P63_DIR / "REGISTRY_63.csv")
    l61 = pd.read_parquet(P61_DIR / "TRADE_LEDGER_PLUS61.parquet")
    l63 = pd.read_parquet(P63_DIR / "TRADE_LEDGER_PLUS63.parquet")
    ref_b_port = pd.read_csv(NO_EDIT_DIR / "no_order_edit_portfolio.csv")
    ref_b_ps = pd.read_csv(NO_EDIT_DIR / "no_order_edit_per_strategy.csv")

    target_reg = reg61.loc[
        reg61["be_trigger_ratio"].notna() | reg61["max_bars_held"].notna()
    ].sort_values(["symbol", "source_group", "combo_id"], kind="mergesort").reset_index(drop=True)
    assert len(target_reg) == 17, f"Expected 17 BE/TS strategies in PLUS61, got {len(target_reg)}"
    target_keys = set(target_reg["strategy_key"].tolist())

    # Sanity check: the 2 new orthogonal strategies have NO BE / time-stop in REGISTRY_63
    for sk in NEW2_KEYS:
        r = reg63.loc[reg63["strategy_key"].eq(sk)].iloc[0]
        assert pd.isna(r["be_trigger_ratio"]) and pd.isna(r["max_bars_held"]), f"{sk} unexpectedly has BE/TS!"

    # Load cached M1/M15/funding and simulate the 17 strategies with variant B (no BE, no TS)
    p43_strats = frozen61["embedded_configs"]["prune23_tv20_tv04base"]
    ict_cfg = frozen61["embedded_configs"]["ict6"]
    new_exit_strats = frozen61["embedded_configs"]["new12_exit"]

    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}
    ict_sigs_a = build_ict6_signals_full(m15, ict_cfg)
    ict_cfg_d = json.loads(json.dumps(ict_cfg))
    ict_cfg_d["ETH_ICT07"] = {**ict_cfg_d["ETH_ICT07"], "max_sl_pct": None, "be_trigger_r": None, "max_bars_held": None}
    ict_sigs_d = build_ict6_signals_full(m15, ict_cfg_d)

    all_new_specs = load_all_new12_specs()
    all_new_map = {str(spec["strategy_key"]): (src_tag, spec) for src_tag, spec in all_new_specs}
    new_sig_map = {
        skey: generate_new_strategy_signals(all_new_map[skey][1], m15[str(all_new_map[skey][1]["symbol"])], all_new_map[skey][0])
        for skey in NEW_N3_KEYS
    }

    sim_b_17: dict[tuple[str, str], pd.DataFrame] = {}
    for row in target_reg.itertuples(index=False):
        skey = str(row.strategy_key)
        reg_series = target_reg.loc[target_reg["strategy_key"].eq(skey)].iloc[0]
        for prof in PROFILES:
            tr, _ = _build_variant_signals_and_sim(
                skey=skey,
                reg_row=reg_series,
                variant="B",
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
            assert int(tr["exit_reason"].eq("BE").sum()) == 0, f"Unexpected BE exit in {skey} {prof}"
            assert int(tr["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0, f"Unexpected TS exit in {skey} {prof}"
            sim_b_17[(skey, prof)] = tr

    # Compose 61-strategy ALL_17_B and 63-strategy PLUS63_LIVE_FORM across all 3 profiles
    p61_b_parts: list[pd.DataFrame] = []
    p63_live_parts: list[pd.DataFrame] = []
    summary_rows: list[dict[str, Any]] = []

    print("\n=== STRICT PARITY CHECK: 61 old vs ALL_17_B & 2 new vs PLUS63_OPT_V1 ===")
    for prof in PROFILES:
        keep_44 = l61.loc[l61["profile"].eq(prof) & ~l61["strategy_key"].isin(target_keys)].copy()
        assert int(keep_44["exit_reason"].eq("BE").sum()) == 0
        assert int(keep_44["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0
        b17_list = [sim_b_17[(sk, prof)] for sk in sorted(target_keys)]
        p61_b = pd.concat([keep_44] + b17_list, ignore_index=True).sort_values(
            ["entry_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort"
        ).reset_index(drop=True)
        p61_b["portfolio"] = "PLUS61_LIVE_FORM_ALL_17_B"
        assert p61_b["strategy_key"].nunique() == 61

        # Per-strategy parity check against no_order_edit_per_strategy.csv (variant B, FULL)
        ref_b_p = ref_b_ps.loc[
            ref_b_ps["profile"].eq(prof) & ref_b_ps["variant"].eq("B") & ref_b_ps["period"].eq("FULL")
        ]
        for rref in ref_b_p.itertuples(index=False):
            sk = str(rref.strategy_key)
            g = p61_b.loc[p61_b["strategy_key"].eq(sk)]
            n_g = len(g)
            pnl_g = float(g["pnl_own_entry"].sum())
            assert n_g == int(rref.trades), f"Strategy {sk} {prof} trade mismatch: {n_g} != {rref.trades}"
            assert abs(pnl_g - float(rref.pnl)) <= 1e-6, f"Strategy {sk} {prof} PnL mismatch: {pnl_g} != {rref.pnl}"

        # Portfolio parity check against ALL_17_B across all 4 periods
        for per in PERIODS:
            sub_b = _slice_period(p61_b, per)
            mb = _metrics_for_df(sub_b, m1)
            rref = ref_b_port.loc[
                ref_b_port["portfolio_case"].eq("ALL_17_B")
                & ref_b_port["profile"].eq(prof)
                & ref_b_port["period"].eq(per)
            ].iloc[0]
            assert mb["trades"] == int(rref["trades"]), f"ALL_17_B {prof} {per} trades mismatch: {mb['trades']} != {rref['trades']}"
            assert abs(mb["pnl"] - float(rref["pnl"])) <= 1e-6, f"ALL_17_B {prof} {per} pnl mismatch: {mb['pnl']} != {rref['pnl']}"
            assert abs(mb["max_dd_m2m"] - float(rref["max_dd_m2m"])) <= 1e-6, f"ALL_17_B {prof} {per} m2m mismatch: {mb['max_dd_m2m']} != {rref['max_dd_m2m']}"
        print(f"  [PASS] 61 old == ALL_17_B ({prof}: trades={len(p61_b)}, FULL PnL={p61_b['pnl_own_entry'].sum():.4f})")

        # Append the 2 new orthogonal strategies directly from PLUS63_OPT_V1 ledger
        new2_df = l63.loc[l63["profile"].eq(prof) & l63["strategy_key"].isin(NEW2_KEYS)].copy()
        assert new2_df["strategy_key"].nunique() == 2
        assert int(new2_df["exit_reason"].eq("BE").sum()) == 0
        assert int(new2_df["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0

        # Confirm exact match against PLUS63_OPT_V1 for each of the 2 new strategies
        for sk in NEW2_KEYS:
            g_new = new2_df.loc[new2_df["strategy_key"].eq(sk)]
            g_ref = l63.loc[l63["profile"].eq(prof) & l63["strategy_key"].eq(sk)]
            assert len(g_new) == len(g_ref)
            assert abs(float(g_new["pnl_own_entry"].sum()) - float(g_ref["pnl_own_entry"].sum())) <= 1e-9
        print(f"  [PASS] 2 new == PLUS63_OPT_V1 ({prof}: trades={len(new2_df)}, FULL PnL={new2_df['pnl_own_entry'].sum():.4f})")

        p63_live = pd.concat([p61_b, new2_df], ignore_index=True).sort_values(
            ["entry_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort"
        ).reset_index(drop=True)
        p63_live["portfolio"] = "PLUS63_LIVE_FORM"
        assert p63_live["strategy_key"].nunique() == 63
        assert int(p63_live["exit_reason"].eq("BE").sum()) == 0
        assert int(p63_live["exit_reason"].eq("MAX_BARS_HELD").sum()) == 0

        p61_b_parts.append(p61_b)
        p63_live_parts.append(p63_live)

        # Compute summary rows vs PLUS63_OPT_V1 for FULL/DEV/VAL/HOLD
        l63_p = l63.loc[l63["profile"].eq(prof)]
        for per in PERIODS:
            m_live = _metrics_for_df(_slice_period(p63_live, per), m1)
            m_opt = _metrics_for_df(_slice_period(l63_p, per), m1)
            summary_rows.append({
                "portfolio": "PLUS63_LIVE_FORM",
                "profile": prof,
                "period": per,
                "strategies": 63,
                **m_live,
                "plus63_opt_pnl": m_opt["pnl"],
                "plus63_opt_m2m_dd": m_opt["max_dd_m2m"],
                "delta_pnl_vs_plus63_opt": m_live["pnl"] - m_opt["pnl"],
                "delta_m2m_dd_vs_plus63_opt": m_live["max_dd_m2m"] - m_opt["max_dd_m2m"],
            })

    # Save trade ledger
    ledger_live = pd.concat(p63_live_parts, ignore_index=True)
    ledger_path = OUT_DIR / "TRADE_LEDGER_PLUS63_LIVE_FORM.parquet"
    ledger_live.to_parquet(ledger_path, index=False)

    # Save portfolio summary
    sum_df = pd.DataFrame(summary_rows)
    sum_df.to_csv(OUT_DIR / "PORTFOLIO_SUMMARY.csv", index=False)

    # Save REGISTRY_63_LIVE_FORM.csv (clear BE and max_bars_held; preserve exact strings otherwise)
    with (P63_DIR / "REGISTRY_63.csv").open("r", encoding="utf-8", newline="") as f:
        r63_reader = csv.DictReader(f)
        reg_cols = list(r63_reader.fieldnames or [])
        r63_rows = list(r63_reader)

    reg_live_rows = []
    for r in r63_rows:
        rr = dict(r)
        rr["be_trigger_ratio"] = ""
        rr["be_offset_pct"] = ""
        rr["max_bars_held"] = ""
        reg_live_rows.append(rr)

    reg_live_path = OUT_DIR / "REGISTRY_63_LIVE_FORM.csv"
    with reg_live_path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=reg_cols, lineterminator="\n")
        w.writeheader()
        w.writerows(reg_live_rows)

    # Save combo_semantics.csv (exact 19 columns, BE and max_bars_held empty)
    sem_path = OUT_DIR / "combo_semantics.csv"
    with sem_path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=SEMANTICS_COLS, lineterminator="\n")
        w.writeheader()
        for r in reg_live_rows:
            w.writerow({col: r[col] for col in SEMANTICS_COLS})

    # Print clean summary table
    print("\n=== PLUS63_LIVE_FORM PORTFOLIO SUMMARY ===")
    cols = ["profile", "period", "trades", "pnl", "profit_factor", "max_dd_m2m", "net_over_m2m", "delta_pnl_vs_plus63_opt", "delta_m2m_dd_vs_plus63_opt", "tp_count", "sl_count", "be_count", "time_stop_count"]
    print(sum_df[cols].to_string(index=False))

    # Save compact manifest
    man = {
        "version": "PLUS63_LIVE_FORM",
        "base_local_version": "PLUS63_OPT_V1",
        "live_reference": "main@55b05de (V3_LIVE_61_PLUS61_OPT_V1)",
        "be_enabled": False,
        "time_stop_enabled": False,
        "filter_kept": ["ETH-USDT/7: NO_H4_ATR_Q90"],
        "parity_61_vs_all_17_b": "PASS",
        "parity_2_new_vs_plus63_opt_v1": "PASS",
        "output_files": {
            "TRADE_LEDGER_PLUS63_LIVE_FORM.parquet": {"sha256": sha256_file(ledger_path), "rows": int(len(ledger_live))},
            "REGISTRY_63_LIVE_FORM.csv": {"sha256": sha256_file(reg_live_path), "rows": len(reg_live_rows)},
            "combo_semantics.csv": {"sha256": sha256_file(sem_path), "rows": len(reg_live_rows)},
            "PORTFOLIO_SUMMARY.csv": {"sha256": sha256_file(OUT_DIR / "PORTFOLIO_SUMMARY.csv"), "rows": len(sum_df)},
        },
    }
    (OUT_DIR / "PART1_MANIFEST.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nSaved Part 1 outputs to {OUT_DIR}")


if __name__ == "__main__":
    main()
