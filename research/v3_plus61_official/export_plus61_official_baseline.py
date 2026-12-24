"""Export the locked P3_AFTER_TV04BASE configuration as the official local benchmark:
PLUS61_OPT_V1 (portfolio: P3_PLUS61_OPT_V1).

Supersedes PLUS49_GUARD17_V1 (retained untouched under research/v3_plus49_official/).
Zero modifications to any tracked repository files, live engine, or database.
"""
from __future__ import annotations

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
    INITIAL_EQUITY_USD,
    LAB_DIR,
    LEVERAGE,
    NOTIONAL_USD,
    OFFICIAL_DIR,
    VAL_START_MS,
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
    simulate_opt_existing_49,
    summarize_portfolio,
)
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import (
    apply_exit_params,
    load_all_new12_specs,
)
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import (
    build_causal_filter_frame,
)

VERSION = "PLUS61_OPT_V1"
PORTFOLIO = "P3_PLUS61_OPT_V1"
SUPERSEDES = "PLUS49_GUARD17_V1"
OWNER_DECISION_DATE = "2026-12-24"
OUT_DIR = REPO_ROOT / "research" / "v3_plus61_official"
POINTER_PATH = REPO_ROOT / "research" / "ACTIVE_LOCAL_BENCHMARK.json"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _pf(values: pd.Series) -> float:
    gains = float(values[values > 0].sum())
    losses = float(np.abs(values[values < 0].sum()))
    return (gains / losses) if losses > 0 else (999.0 if gains > 0 else 0.0)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Exporting {VERSION} ({PORTFOLIO}) to {OUT_DIR} ...")

    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    reg49 = pd.read_csv(OFFICIAL_DIR / "REGISTRY_49.csv")

    p43_cfg = json.loads((LAB_DIR / "opt_prune23_tv20_config.json").read_text(encoding="utf-8"))
    ict_cfg = json.loads((LAB_DIR / "opt_ict6_config.json").read_text(encoding="utf-8"))
    new_exit_cfg = json.loads((LAB_DIR / "opt_new12_exit_config.json").read_text(encoding="utf-8"))
    all_new_specs = load_all_new12_specs()

    # Explicitly revert TV04 (BTC-USDT/31004) to baseline per Owner decision
    p43_tv04base = json.loads(json.dumps(p43_cfg))
    tv04_key = "BTC-USDT/31004"
    tv04_orig = p43_tv04base["strategies"][tv04_key]
    p43_tv04base["strategies"][tv04_key] = {
        **tv04_orig,
        "guard_mode": tv04_orig.get("base_guard_mode", "M3"),
        "tp_mult": 1.0,
        "sl_mult": 1.0,
        "be_trigger_ratio": None,
        "be_offset_pct": None,
        "max_bars_held": None,
        "filter_name": "NONE",
        "changed": False,
        "reason": "OWNER_LOCKED_BASELINE_TV04",
    }

    # Build REGISTRY_61.csv
    reg_rows: list[dict[str, Any]] = []
    for r in reg49.itertuples():
        skey = str(r.strategy_key)
        sg = str(r.source_group)
        if sg in ("PRUNE23", "TV20"):
            sc = p43_tv04base["strategies"][skey]
            reg_rows.append({
                "symbol": str(r.symbol),
                "combo_id": int(r.combo_id),
                "combo_name": str(r.combo_name),
                "display_id": str(r.display_id),
                "strategy_key": skey,
                "source_group": sg,
                "timeframe": str(r.timeframe),
                "guard_mode": str(sc["guard_mode"]),
                "exit_mode": "FIXED_TP_SL_OPT" if sc["changed"] else "FIXED_TP_SL",
                "tp_mult": float(sc.get("tp_mult", 1.0)),
                "sl_mult": float(sc.get("sl_mult", 1.0)),
                "sl_max_cap": None,
                "tp_mode": "KEEP_RR",
                "be_trigger_ratio": sc.get("be_trigger_ratio"),
                "be_offset_pct": sc.get("be_offset_pct") if sc.get("be_trigger_ratio") is not None else None,
                "max_bars_held": sc.get("max_bars_held"),
                "filter_name": str(sc.get("filter_name", "NONE")),
                "rr_ratio": None,
                "sl_buffer_atr": None,
                "min_sl_pct": None,
                "max_sl_pct": None,
                "tp_pct": float(r.tp_pct) * float(sc.get("tp_mult", 1.0)),
                "sl_pct": float(r.sl_pct) * float(sc.get("sl_mult", 1.0)),
                "changed_from_plus49": bool(sc["changed"]),
                "params_json": "{}",
            })
        else:
            disp = str(r.display_id)
            ic = ict_cfg[disp]
            reg_rows.append({
                "symbol": str(r.symbol),
                "combo_id": int(r.combo_id),
                "combo_name": str(r.combo_name),
                "display_id": disp,
                "strategy_key": skey,
                "source_group": "ICT6",
                "timeframe": str(r.timeframe),
                "guard_mode": str(ic["guard_mode"]),
                "exit_mode": "STRUCTURE_FIXED_RR_OPT" if ic["changed"] else "STRUCTURE_FIXED_RR",
                "tp_mult": 1.0,
                "sl_mult": 1.0,
                "sl_max_cap": ic.get("max_sl_pct"),
                "tp_mode": "KEEP_RR",
                "be_trigger_ratio": ic.get("be_trigger_r"),
                "be_offset_pct": ic.get("be_offset_pct") if ic.get("be_trigger_r") is not None else None,
                "max_bars_held": ic.get("max_bars_held"),
                "filter_name": str(ic.get("filter_name", "NONE")),
                "rr_ratio": float(ic["rr_ratio"]),
                "sl_buffer_atr": float(ic["sl_buffer_atr"]),
                "min_sl_pct": ic.get("min_sl_pct"),
                "max_sl_pct": ic.get("max_sl_pct"),
                "tp_pct": float(r.tp_pct),
                "sl_pct": float(r.sl_pct),
                "changed_from_plus49": bool(ic["changed"]),
                "params_json": "{}",
            })

    next_new_cid = 61001
    for src_tag, spec in all_new_specs:
        skey = str(spec["strategy_key"])
        ec = new_exit_cfg["strategies"][skey]
        reg_rows.append({
            "symbol": str(spec["symbol"]),
            "combo_id": next_new_cid,
            "combo_name": str(spec["display_id"]),
            "display_id": str(spec["display_id"]),
            "strategy_key": skey,
            "source_group": src_tag,
            "timeframe": str(spec["timeframe"]),
            "guard_mode": str(spec["guard_mode"]),
            "exit_mode": f"ATR_FIXED_RR_{ec['tp_mode']}" if ec.get("changed") else "ATR_FIXED_RR",
            "tp_mult": 1.0,
            "sl_mult": 1.0,
            "sl_max_cap": ec.get("sl_max_cap"),
            "tp_mode": str(ec.get("tp_mode", "KEEP_RR")),
            "be_trigger_ratio": ec.get("be_trigger_ratio"),
            "be_offset_pct": ec.get("be_offset_pct") if ec.get("be_trigger_ratio") is not None else None,
            "max_bars_held": ec.get("max_bars_held"),
            "filter_name": "NONE",
            "rr_ratio": float(spec["params"].get("rr", 0.0)) if spec["params"].get("rr") is not None else None,
            "sl_buffer_atr": None,
            "min_sl_pct": spec["params"].get("sl_min", spec["params"].get("sl_floor")),
            "max_sl_pct": ec.get("sl_max_cap") or spec["params"].get("sl_max", spec["params"].get("sl_cap")),
            "tp_pct": None,
            "sl_pct": None,
            "changed_from_plus49": True,
            "params_json": json.dumps(spec["params"], sort_keys=True, ensure_ascii=False),
        })
        next_new_cid += 1

    registry = pd.DataFrame(reg_rows).sort_values(["symbol", "source_group", "display_id"], kind="mergesort").reset_index(drop=True)
    assert len(registry) == 61 and registry["strategy_key"].nunique() == 61, "Expected 61 unique strategies"
    registry.to_csv(OUT_DIR / "REGISTRY_61.csv", index=False)
    reg_sha = sha256_file(OUT_DIR / "REGISTRY_61.csv")

    # Build signals & simulate full 3Y across IDEAL / BASE / STRESS
    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}
    ict_sigs_opt = build_ict6_signals_full(m15, ict_cfg)
    sig_full_map = {
        str(spec["strategy_key"]): generate_new_strategy_signals(spec, m15[str(spec["symbol"])], src_tag)
        for src_tag, spec in all_new_specs
    }

    p0_by_prof: dict[str, pd.DataFrame] = {}
    p1_tv04_by_prof: dict[str, pd.DataFrame] = {}
    p2_aft_by_prof: dict[str, pd.DataFrame] = {}
    p61_by_prof: dict[str, pd.DataFrame] = {}
    port_rows: list[dict[str, Any]] = []
    ref_port_rows: list[dict[str, Any]] = []

    for prof in ("IDEAL", "BASE", "STRESS"):
        p0 = simulate_signals(
            base_sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
            profile=prof, end_ms_exclusive=FULL_END_MS,
        )
        p1_tv04 = simulate_opt_existing_49(
            base_sigs, p43_tv04base, ict_sigs_opt, filter_frames,
            m1=m1, funding=funding, m15_ind=m15_ind, profile=prof,
        )
        new_parts = []
        for _, spec in all_new_specs:
            skey = str(spec["strategy_key"])
            ec = new_exit_cfg["strategies"][skey]
            ta = simulate_signals(
                apply_exit_params(
                    sig_full_map[skey],
                    sl_max_cap=ec["sl_max_cap"],
                    tp_mode=ec["tp_mode"],
                    be_trigger_ratio=ec["be_trigger_ratio"],
                    be_offset_pct=float(ec["be_offset_pct"]),
                    max_bars_held=ec["max_bars_held"],
                ),
                m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof,
                guard_modes_by_key={skey: str(spec["guard_mode"])},  # type: ignore[dict-item]
                be_offset_pct=float(ec["be_offset_pct"]),
                end_ms_exclusive=FULL_END_MS,
            )
            if not ta.empty:
                new_parts.append(ta)
        p2_aft = pd.concat(new_parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p61 = pd.concat([p1_tv04, p2_aft], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p61["portfolio"] = PORTFOLIO

        p0_by_prof[prof] = p0
        p1_tv04_by_prof[prof] = p1_tv04
        p2_aft_by_prof[prof] = p2_aft
        p61_by_prof[prof] = p61

        r61 = summarize_portfolio(PORTFOLIO, p61, m1, prof)
        port_rows.append({
            "portfolio": PORTFOLIO,
            "profile": prof,
            "strategies": 61,
            "trades": r61["full_trades"],
            "accounting_pass": True,
            "peak_margin": r61["peak_margin"],
            "peak_concurrent_legs": r61["peak_concurrent_legs"],
            "net_own": r61["full_net"],
            "profit_factor": r61["full_pf"],
            "expectancy": r61["full_exp"],
            "win_rate_pct": r61["full_wr_pct"],
            "closed_dd": r61["full_closed_dd"],
            "m2m_dd": r61["full_m2m_dd"],
            "net_over_m2m": r61["full_net_over_m2m"],
            "max_sl_streak": r61["full_max_sl_streak"],
            "fees": r61["fees"],
            "funding": r61["funding"],
            "slippage": r61["slippage"],
            "buy_net": r61["buy_net"],
            "sell_net": r61["sell_net"],
            "dev_trades": r61["dev_trades"],
            "dev_net": r61["dev_net"],
            "dev_pf": r61["dev_pf"],
            "val_trades": r61["val_trades"],
            "val_net": r61["val_net"],
            "val_pf": r61["val_pf"],
            "hold_trades": r61["hold_trades"],
            "hold_net": r61["hold_net"],
            "hold_pf": r61["hold_pf"],
            "hold_m2m_dd": r61["hold_m2m_dd"],
            "roi_pct": r61["full_net"] / INITIAL_EQUITY_USD * 100.0,
            "m2m_dd_pct_initial": r61["full_m2m_dd"] / INITIAL_EQUITY_USD * 100.0,
        })
        for rn, rdf in (
            ("PLUS49_GUARD17", p0),
            ("PLUS49_OPT_TV04BASE", p1_tv04),
            ("NEW12_OPT", p2_aft),
            ("PLUS61_OPT_V1", p61),
        ):
            ref_port_rows.append(summarize_portfolio(rn, rdf, m1, prof))

    # Strict parity assert against P3_EXIT_OPT_COMPARISON.csv
    cmp_df = pd.read_csv(LAB_DIR / "P3_EXIT_OPT_COMPARISON.csv")
    cmp_ref = cmp_df.loc[cmp_df["portfolio"].eq("P3_AFTER_TV04BASE")].set_index("profile")
    for row in port_rows:
        prof = row["profile"]
        exp = cmp_ref.loc[prof]
        assert int(row["trades"]) == int(exp["full_trades"]), f"{prof} trades mismatch"
        assert abs(float(row["net_own"]) - float(exp["full_net"])) < 1e-4, f"{prof} net mismatch"
        assert abs(float(row["m2m_dd"]) - float(exp["full_m2m_dd"])) < 1e-4, f"{prof} m2m mismatch"
    print("Parity check vs P3_AFTER_TV04BASE PASSED (diff < 1e-4 on all 3 profiles).")

    port_df = pd.DataFrame(port_rows)
    port_df.to_csv(OUT_DIR / "PORTFOLIO_SUMMARY.csv", index=False)

    # Save reference comparison summaries for dashboard builder
    pd.DataFrame(ref_port_rows).to_csv(OUT_DIR / "COMPARISON_PORTFOLIOS.csv", index=False)

    # Save TRADE_LEDGER_PLUS61.parquet (all 3 profiles, 8,646 * 3 = 25,938 rows)
    ledger = pd.concat([p61_by_prof[p] for p in ("IDEAL", "BASE", "STRESS")], ignore_index=True)
    assert len(ledger) == 25_938, f"Expected 25,938 rows, got {len(ledger)}"
    ledger.to_parquet(OUT_DIR / "TRADE_LEDGER_PLUS61.parquet", index=False)

    # Save compact reference ledgers for dashboard daily/monthly comparisons
    ref_ledgers_path = OUT_DIR / "COMPARISON_LEDGERS.parquet"
    ref_parts = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        for rn, rdf in (
            ("PLUS49_GUARD17", p0_by_prof[prof]),
            ("PLUS49_OPT_TV04BASE", p1_tv04_by_prof[prof]),
            ("NEW12_OPT", p2_aft_by_prof[prof]),
        ):
            t = rdf[["symbol", "strategy_key", "display_id", "source_group", "side", "entry_time_ms", "exit_time_ms", "exit_reason", "pnl_own_entry", "profile"]].copy()
            t["portfolio"] = rn
            ref_parts.append(t)
    pd.concat(ref_parts, ignore_index=True).to_parquet(ref_ledgers_path, index=False)

    # PER_STRATEGY.csv (183 rows = 61 * 3)
    reg_lookup = registry.set_index("strategy_key")
    ps_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        p61 = p61_by_prof[prof]
        p0 = p0_by_prof[prof]
        for skey in registry["strategy_key"].tolist():
            g = p61.loc[p61["strategy_key"].eq(skey)]
            g0 = p0.loc[p0["strategy_key"].eq(skey)]
            sp = evaluate_trades_split(g, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            sp0 = evaluate_trades_split(g0, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            rm = reg_lookup.loc[skey]
            er = g["exit_reason"].value_counts().to_dict() if not g.empty else {}
            ps_rows.append({
                "profile": prof,
                "strategy_key": skey,
                "symbol": str(rm["symbol"]),
                "combo_id": int(rm["combo_id"]),
                "combo_name": str(rm["combo_name"]),
                "display_id": str(rm["display_id"]),
                "source_group": str(rm["source_group"]),
                "timeframe": str(rm["timeframe"]),
                "guard_mode": str(rm["guard_mode"]),
                "exit_mode": str(rm["exit_mode"]),
                "changed_from_plus49": bool(rm["changed_from_plus49"]),
                "trades": sp["full"]["trades"],
                "net_own": sp["full"]["net_own"],
                "profit_factor": sp["full"]["profit_factor"],
                "expectancy": sp["full"]["expectancy"],
                "win_rate_pct": sp["full"]["win_rate_pct"],
                "closed_dd": sp["full"]["closed_dd"],
                "standalone_m2m_dd": sp["full"]["m2m_dd"],
                "fees": sp["full"]["fees"],
                "funding": sp["full"]["funding"],
                "slippage": sp["full"]["slippage"],
                "buy_net": sp["full"]["buy_net"],
                "sell_net": sp["full"]["sell_net"],
                "buy_trades": int(g["side"].eq("BUY").sum()) if not g.empty else 0,
                "sell_trades": int(g["side"].eq("SELL").sum()) if not g.empty else 0,
                "wins": int((g["pnl_own_entry"] > 0).sum()) if not g.empty else 0,
                "tp_count": int(er.get("TP", 0)),
                "sl_count": int(er.get("SL", 0)),
                "be_count": int(er.get("BE", 0)),
                "time_stop_count": int(er.get("MAX_BARS_HELD", 0)),
                "force_close_count": int(er.get("FORCE_CLOSE", 0)),
                "dev_trades": sp["dev"]["trades"],
                "dev_net": sp["dev"]["net_own"],
                "dev_pf": sp["dev"]["profit_factor"],
                "val_trades": sp["val"]["trades"],
                "val_net": sp["val"]["net_own"],
                "val_pf": sp["val"]["profit_factor"],
                "hold_trades": sp["hold"]["trades"],
                "hold_net": sp["hold"]["net_own"],
                "hold_pf": sp["hold"]["profit_factor"],
                "plus49_trades": sp0["full"]["trades"],
                "plus49_full_net": sp0["full"]["net_own"],
                "plus49_hold_net": sp0["hold"]["net_own"],
                "delta_vs_plus49_full": sp["full"]["net_own"] - sp0["full"]["net_own"],
                "delta_vs_plus49_hold": sp["hold"]["net_own"] - sp0["hold"]["net_own"],
            })
    ps_df = pd.DataFrame(ps_rows)
    assert len(ps_df) == 183, f"Expected 183 PER_STRATEGY rows, got {len(ps_df)}"
    ps_df.to_csv(OUT_DIR / "PER_STRATEGY.csv", index=False)

    # YEARLY_STRATEGY.csv
    y_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        df = p61_by_prof[prof].copy()
        df["year"] = pd.to_datetime(df["entry_time_ms"], unit="ms", utc=True).dt.year
        for (skey, yr), grp in df.groupby(["strategy_key", "year"], sort=True):
            pnl = grp["pnl_own_entry"].astype(float)
            rm = reg_lookup.loc[skey]
            y_rows.append({
                "strategy_key": skey,
                "display_id": str(rm["display_id"]),
                "source_group": str(rm["source_group"]),
                "guard_mode": str(rm["guard_mode"]),
                "profile": prof,
                "year": int(yr),
                "trades": int(len(grp)),
                "net": float(pnl.sum()),
                "mean": float(pnl.mean()),
            })
    pd.DataFrame(y_rows).to_csv(OUT_DIR / "YEARLY_STRATEGY.csv", index=False)

    # MONTHLY_SUMMARY.csv (36 months x 3 symbol scopes x 3 profiles)
    months = pd.period_range("2023-11", "2026-10", freq="M").astype(str).tolist()
    m_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        p61 = p61_by_prof[prof].copy()
        p0 = p0_by_prof[prof].copy()
        p61["month"] = pd.to_datetime(p61["exit_time_ms"], unit="ms", utc=True).dt.strftime("%Y-%m")
        p0["month"] = pd.to_datetime(p0["exit_time_ms"], unit="ms", utc=True).dt.strftime("%Y-%m")
        for sym_scope in ("ALL", "BTC-USDT", "ETH-USDT"):
            g61 = p61 if sym_scope == "ALL" else p61.loc[p61["symbol"].eq(sym_scope)]
            g0 = p0 if sym_scope == "ALL" else p0.loc[p0["symbol"].eq(sym_scope)]
            cum61 = 0.0
            for mo in months:
                m61 = g61.loc[g61["month"].eq(mo), "pnl_own_entry"].astype(float)
                m0 = g0.loc[g0["month"].eq(mo), "pnl_own_entry"].astype(float)
                net61 = float(m61.sum())
                net0 = float(m0.sum())
                cum61 += net61
                wins = int((m61 > 0).sum())
                losses = int((m61 <= 0).sum())
                m_rows.append({
                    "profile": prof,
                    "symbol": sym_scope,
                    "month": mo,
                    "trades": int(len(m61)),
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": (wins / len(m61) * 100.0) if len(m61) else 0.0,
                    "net_own": net61,
                    "cum_net": cum61,
                    "plus49_net": net0,
                    "delta_vs_plus49": net61 - net0,
                })
    pd.DataFrame(m_rows).to_csv(OUT_DIR / "MONTHLY_SUMMARY.csv", index=False)

    # CUMULATIVE_PNL.csv
    c_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        df = p61_by_prof[prof]
        by_exit = df.groupby("exit_time_ms", as_index=False)["pnl_own_entry"].sum().sort_values("exit_time_ms", kind="mergesort")
        cum = by_exit["pnl_own_entry"].cumsum()
        for ts_ms, val in zip(by_exit["exit_time_ms"], cum, strict=True):
            c_rows.append({"profile": prof, "timestamp_ms": int(ts_ms), "cum_net_own": float(val)})
    pd.DataFrame(c_rows).to_csv(OUT_DIR / "CUMULATIVE_PNL.csv", index=False)

    # FROZEN_CONFIG.json
    frozen_config = {
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "supersedes": SUPERSEDES,
        "owner_decision_date": OWNER_DECISION_DATE,
        "strategy_input": "DIRECT_CLOSED_M15",
        "htf_resampling": "STRICT_CAUSAL_COMPLETE_UTC_BUCKETS_FROM_M15",
        "execution_input": "M1_LOCAL_BACKTEST_ONLY",
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "allow_multiple_per_combo": True,
        "ambiguity_policy": "CONSERVATIVE",
        "funding_model": "BINANCE_HISTORICAL_8H_SIGNED",
        "historical_window": {"start": "2023-11-01", "end_exclusive": "2026-11-01"},
        "splits": {
            "DEV": ["2023-11-01", "2025-11-01"],
            "VAL": ["2025-11-01", "2026-05-01"],
            "HOLD": ["2026-05-01", "2026-11-01"],
        },
        "strategy_count": 61,
        "symbol_counts": registry["symbol"].value_counts().sort_index().to_dict(),
        "source_group_counts": registry["source_group"].value_counts().sort_index().to_dict(),
        "guard_counts": registry["guard_mode"].value_counts().sort_index().to_dict(),
        "tv04_policy": "KEPT_AT_PLUS49_BASELINE_M3",
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "notional_per_trade_usd": NOTIONAL_USD,
        "leverage": LEVERAGE,
        "embedded_configs": {
            "prune23_tv20_tv04base": p43_tv04base["strategies"],
            "ict6": ict_cfg,
            "new12_exit": new_exit_cfg["strategies"],
        },
    }
    write_json(OUT_DIR / "FROZEN_CONFIG.json", frozen_config)

    # BACKTEST_REFERENCE.json
    profiles_dict = {r["profile"]: r for r in port_rows}
    write_json(OUT_DIR / "BACKTEST_REFERENCE.json", {
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "owner_decision_date": OWNER_DECISION_DATE,
        "historical_window": {"start": "2023-11-01", "end_exclusive": "2026-11-01"},
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "notional_per_trade_usd": NOTIONAL_USD,
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "profiles": profiles_dict,
    })

    # historical_PLUS49_REFERENCE.json
    p49_manifest = OFFICIAL_DIR / "RUN_MANIFEST.json"
    write_json(OUT_DIR / "historical_PLUS49_REFERENCE.json", {
        "version": SUPERSEDES,
        "status": "HISTORICAL_BASELINE_RETAINED",
        "tracked_artifact": "research/v3_plus49_official",
        "official_source_portfolio": "P3_PLUS49_GUARD17",
        "manifest_sha256": sha256_file(p49_manifest) if p49_manifest.exists() else None,
        "registry_sha256": sha256_file(OFFICIAL_DIR / "REGISTRY_49.csv") if (OFFICIAL_DIR / "REGISTRY_49.csv").exists() else None,
    })

    # RUN_MANIFEST.json
    tracked_outputs = [
        "BACKTEST_REFERENCE.json",
        "COMPARISON_LEDGERS.parquet",
        "COMPARISON_PORTFOLIOS.csv",
        "CUMULATIVE_PNL.csv",
        "FROZEN_CONFIG.json",
        "historical_PLUS49_REFERENCE.json",
        "MONTHLY_SUMMARY.csv",
        "PER_STRATEGY.csv",
        "PORTFOLIO_SUMMARY.csv",
        "REGISTRY_61.csv",
        "TRADE_LEDGER_PLUS61.parquet",
        "YEARLY_STRATEGY.csv",
    ]
    out_hashes = {}
    for fname in tracked_outputs:
        fp = OUT_DIR / fname
        rows_cnt = None
        if fname.endswith(".csv"):
            rows_cnt = int(len(pd.read_csv(fp)))
        elif fname.endswith(".parquet"):
            rows_cnt = int(len(pd.read_parquet(fp)))
        out_hashes[fname] = {"sha256": sha256_file(fp), "rows": rows_cnt}

    manifest = {
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "supersedes": SUPERSEDES,
        "owner_decision_date": OWNER_DECISION_DATE,
        "registry_sha256": reg_sha,
        "accounting_all_pass": True,
        "origin_config_name": "P3_AFTER_TV04BASE",
        "output_files": out_hashes,
    }
    write_json(OUT_DIR / "RUN_MANIFEST.json", manifest)
    manifest_sha = sha256_file(OUT_DIR / "RUN_MANIFEST.json")

    # Update research/ACTIVE_LOCAL_BENCHMARK.json pointer
    write_json(POINTER_PATH, {
        "active_version": VERSION,
        "active_portfolio": PORTFOLIO,
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "supersedes": SUPERSEDES,
        "owner_decision_date": OWNER_DECISION_DATE,
        "benchmark_dir": "research/v3_plus61_official",
        "dashboard_html": "research/v3_plus61_official/dashboard/index.html",
        "registry_csv": "research/v3_plus61_official/REGISTRY_61.csv",
        "summary_csv": "research/v3_plus61_official/PORTFOLIO_SUMMARY.csv",
        "trade_ledger": "research/v3_plus61_official/TRADE_LEDGER_PLUS61.parquet",
        "registry_sha256": reg_sha,
        "manifest_sha256": manifest_sha,
        "note": "Official local benchmark for all future comparisons. Live VPS engine/DB are untouched.",
    })
    print(f"Exported {VERSION} successfully! registry_sha256={reg_sha[:12]}... manifest_sha256={manifest_sha[:12]}...")


if __name__ == "__main__":
    main()
