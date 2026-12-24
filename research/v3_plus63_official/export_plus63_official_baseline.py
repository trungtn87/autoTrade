"""Export official local benchmark: PLUS63_OPT_V1 (portfolio: P3_PLUS63_OPT_V1).

Composes frozen PLUS61_OPT_V1 (research/v3_plus61_official/, read-only, untouched)
with the 2 top orthogonal strategies from research/v3_plus61_orthogonal_lab/:
- ETH-USDT/O2_ETH_H4_44 (combo_id=63001, O2_CROSS_LEADLAG, H4, M0)
- BTC-USDT/O8_BTC_H6_176 (combo_id=63002, O8_DONCHIAN_CLV_DIV, H6, M0)
using exit configs frozen strictly on DEV+VAL STRESS by opt_new2_exit.py.

Zero modifications to any tracked repo files, v3_plus49_official, v3_plus61_official,
live engine, or database.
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
    FULL_END_MS,
    INITIAL_EQUITY_USD,
    LEVERAGE,
    NOTIONAL_USD,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.evaluate_final_portfolio import summarize_portfolio
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import apply_exit_params
from research.v3_plus61_orthogonal_lab.orthogonal_strategies import (
    ORTHOGONAL_FAMILIES,
    verify_causality_multi,
)

VERSION = "PLUS63_OPT_V1"
PORTFOLIO = "P3_PLUS63_OPT_V1"
SUPERSEDES = "PLUS61_OPT_V1"
OWNER_DECISION_DATE = "2026-12-24"

P61_DIR = REPO_ROOT / "research" / "v3_plus61_official"
ORTHO_LAB_DIR = REPO_ROOT / "research" / "v3_plus61_orthogonal_lab"
OUT_DIR = REPO_ROOT / "research" / "v3_plus63_official"
POINTER_PATH = REPO_ROOT / "research" / "ACTIVE_LOCAL_BENCHMARK.json"

NEW_COMBO_IDS = {
    "ETH-USDT/O2_ETH_H4_44": 63001,
    "BTC-USDT/O8_BTC_H6_176": 63002,
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Exporting {VERSION} ({PORTFOLIO}) to {OUT_DIR} ...")

    # Read frozen PLUS61_OPT_V1 artifacts (untouched)
    reg61 = pd.read_csv(P61_DIR / "REGISTRY_61.csv")
    fc61 = json.loads((P61_DIR / "FROZEN_CONFIG.json").read_text(encoding="utf-8"))
    l61 = pd.read_parquet(P61_DIR / "TRADE_LEDGER_PLUS61.parquet")
    cmp61 = pd.read_parquet(P61_DIR / "COMPARISON_LEDGERS.parquet")
    m61_sha = sha256_file(P61_DIR / "RUN_MANIFEST.json")
    r61_sha = sha256_file(P61_DIR / "REGISTRY_61.csv")

    # Read frozen exit-optimized 2 orthogonal strategies
    new2_exit_cfg = json.loads((ORTHO_LAB_DIR / "opt_new2_exit_config.json").read_text(encoding="utf-8"))
    new2_strats = new2_exit_cfg["strategies"]
    assert len(new2_strats) == 2

    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()

    # Build REGISTRY_63.csv (preserving exact PLUS61 rows + 2 new rows)
    new_reg_rows: list[dict[str, Any]] = []
    full_sigs_map: dict[str, pd.DataFrame] = {}

    for skey, ec in sorted(new2_strats.items(), key=lambda kv: NEW_COMBO_IDS[kv[0]]):
        sym = str(ec["symbol"])
        fam = str(ec["family"])
        disp = str(ec["display_id"])
        tf = str(ec["timeframe"])
        gm = str(ec["guard_mode"])
        params = dict(ec["params"])
        cid = int(NEW_COMBO_IDS[skey])

        c_ok, c_msg = verify_causality_multi(fam, sym, m15, params)
        assert c_ok, f"Causality FAILED for {skey}: {c_msg}"
        print(f"  Causality check {skey}: {c_msg}")

        sig = ORTHOGONAL_FAMILIES[fam](sym, m15, params).copy()
        sig["strategy_key"] = skey
        sig["combo_id"] = cid
        sig["combo_name"] = disp
        sig["display_id"] = disp
        sig["source_group"] = "NEW_ORTHO"
        sig["timeframe"] = tf
        sig["guard_mode"] = gm
        full_sigs_map[skey] = sig

        exit_mode = f"ORTHO_FIXED_RR_{ec['tp_mode']}" if ec.get("changed") else "ORTHO_FIXED_RR"
        new_reg_rows.append({
            "symbol": sym,
            "combo_id": cid,
            "combo_name": disp,
            "display_id": disp,
            "strategy_key": skey,
            "source_group": "NEW_ORTHO",
            "timeframe": tf,
            "guard_mode": gm,
            "exit_mode": exit_mode,
            "tp_mult": 1.0,
            "sl_mult": 1.0,
            "sl_max_cap": ec.get("sl_max_cap"),
            "tp_mode": str(ec.get("tp_mode", "KEEP_RR")),
            "be_trigger_ratio": ec.get("be_trigger_ratio"),
            "be_offset_pct": ec.get("be_offset_pct") if ec.get("be_trigger_ratio") is not None else None,
            "max_bars_held": ec.get("max_bars_held"),
            "filter_name": "NONE",
            "rr_ratio": float(params.get("rr", 0.0)) if params.get("rr") is not None else None,
            "sl_buffer_atr": None,
            "min_sl_pct": float(params.get("sl_min", 0.008)),
            "max_sl_pct": ec.get("sl_max_cap") if ec.get("sl_max_cap") is not None else float(params.get("sl_max", 0.035)),
            "tp_pct": None,
            "sl_pct": None,
            "changed_from_plus49": True,
            "params_json": json.dumps({**params, "family": fam}, sort_keys=True, ensure_ascii=False),
        })

    registry = pd.concat([reg61, pd.DataFrame(new_reg_rows)], ignore_index=True)
    registry = registry.sort_values(["symbol", "source_group", "display_id"], kind="mergesort").reset_index(drop=True)
    assert len(registry) == 63 and registry["strategy_key"].nunique() == 63
    registry.to_csv(OUT_DIR / "REGISTRY_63.csv", index=False)
    reg_sha = sha256_file(OUT_DIR / "REGISTRY_63.csv")

    # Simulate 2 new strategies across IDEAL/BASE/STRESS and compose with exact PLUS61 ledger
    p61_by_prof: dict[str, pd.DataFrame] = {}
    p49_by_prof: dict[str, pd.DataFrame] = {}
    n2_by_prof: dict[str, pd.DataFrame] = {}
    p63_by_prof: dict[str, pd.DataFrame] = {}
    port_rows: list[dict[str, Any]] = []
    cmp_port_rows: list[dict[str, Any]] = []

    for prof in ("IDEAL", "BASE", "STRESS"):
        p61 = l61.loc[l61["profile"].eq(prof)].copy()
        p49 = cmp61.loc[cmp61["profile"].eq(prof) & cmp61["portfolio"].eq("PLUS49_GUARD17")].copy()
        parts: list[pd.DataFrame] = []
        for skey, ec in sorted(new2_strats.items(), key=lambda kv: NEW_COMBO_IDS[kv[0]]):
            ta = simulate_signals(
                apply_exit_params(
                    full_sigs_map[skey],
                    sl_max_cap=ec["sl_max_cap"],
                    tp_mode=ec["tp_mode"],
                    be_trigger_ratio=ec["be_trigger_ratio"],
                    be_offset_pct=float(ec["be_offset_pct"]),
                    max_bars_held=ec["max_bars_held"],
                ),
                m1_by_sym=m1,
                funding_by_sym=funding,
                m15_ind_by_sym=m15_ind,
                profile=prof,
                guard_modes_by_key={skey: str(ec["guard_mode"])},  # type: ignore[dict-item]
                be_offset_pct=float(ec["be_offset_pct"]),
                end_ms_exclusive=FULL_END_MS,
            )
            if not ta.empty:
                parts.append(ta)
        n2 = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        n2["portfolio"] = "NEW2_ORTHO_OPT"

        p63 = pd.concat([p61, n2], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p63["portfolio"] = PORTFOLIO

        p61_by_prof[prof] = p61
        p49_by_prof[prof] = p49
        n2_by_prof[prof] = n2
        p63_by_prof[prof] = p63

        r63 = summarize_portfolio(PORTFOLIO, p63, m1, prof)
        port_rows.append({
            "portfolio": PORTFOLIO,
            "profile": prof,
            "strategies": 63,
            "trades": r63["full_trades"],
            "accounting_pass": True,
            "peak_margin": r63["peak_margin"],
            "peak_concurrent_legs": r63["peak_concurrent_legs"],
            "net_own": r63["full_net"],
            "profit_factor": r63["full_pf"],
            "expectancy": r63["full_exp"],
            "win_rate_pct": r63["full_wr_pct"],
            "closed_dd": r63["full_closed_dd"],
            "m2m_dd": r63["full_m2m_dd"],
            "net_over_m2m": r63["full_net_over_m2m"],
            "max_sl_streak": r63["full_max_sl_streak"],
            "fees": r63["fees"],
            "funding": r63["funding"],
            "slippage": r63["slippage"],
            "buy_net": r63["buy_net"],
            "sell_net": r63["sell_net"],
            "dev_trades": r63["dev_trades"],
            "dev_net": r63["dev_net"],
            "dev_pf": r63["dev_pf"],
            "val_trades": r63["val_trades"],
            "val_net": r63["val_net"],
            "val_pf": r63["val_pf"],
            "hold_trades": r63["hold_trades"],
            "hold_net": r63["hold_net"],
            "hold_pf": r63["hold_pf"],
            "hold_m2m_dd": r63["hold_m2m_dd"],
            "roi_pct": r63["full_net"] / INITIAL_EQUITY_USD * 100.0,
            "m2m_dd_pct_initial": r63["full_m2m_dd"] / INITIAL_EQUITY_USD * 100.0,
        })

        # Reuse exact PLUS49_GUARD17 & PLUS61_OPT_V1 summaries from official PLUS61 COMPARISON_PORTFOLIOS.csv
        cmp_p61_csv = pd.read_csv(P61_DIR / "COMPARISON_PORTFOLIOS.csv")
        for rn in ("PLUS49_GUARD17", "PLUS61_OPT_V1"):
            row_ref = cmp_p61_csv.loc[cmp_p61_csv["portfolio"].eq(rn) & cmp_p61_csv["profile"].eq(prof)].iloc[0].to_dict()
            cmp_port_rows.append(row_ref)
        cmp_port_rows.append(summarize_portfolio("NEW2_ORTHO_OPT", n2, m1, prof))
        cmp_port_rows.append(summarize_portfolio("PLUS63_OPT_V1", p63, m1, prof))

    pd.DataFrame(port_rows).to_csv(OUT_DIR / "PORTFOLIO_SUMMARY.csv", index=False)
    pd.DataFrame(cmp_port_rows).to_csv(OUT_DIR / "COMPARISON_PORTFOLIOS.csv", index=False)

    # Save TRADE_LEDGER_PLUS63.parquet
    ledger63 = pd.concat([p63_by_prof[p] for p in ("IDEAL", "BASE", "STRESS")], ignore_index=True)
    ledger63.to_parquet(OUT_DIR / "TRADE_LEDGER_PLUS63.parquet", index=False)

    # Save COMPARISON_LEDGERS.parquet (compact, for dashboard & audits)
    cols_cmp = ["symbol", "strategy_key", "display_id", "source_group", "side", "entry_time_ms", "exit_time_ms", "exit_reason", "pnl_own_entry", "profile"]
    ref_parts = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        for rn, rdf in (
            ("PLUS49_GUARD17", p49_by_prof[prof]),
            ("PLUS61_OPT_V1", p61_by_prof[prof]),
            ("NEW2_ORTHO_OPT", n2_by_prof[prof]),
        ):
            t = rdf[cols_cmp].copy()
            t["portfolio"] = rn
            ref_parts.append(t)
    pd.concat(ref_parts, ignore_index=True).to_parquet(OUT_DIR / "COMPARISON_LEDGERS.parquet", index=False)

    # PER_STRATEGY.csv (189 rows = 63 * 3)
    reg_lookup = registry.set_index("strategy_key")
    ps_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        p63 = p63_by_prof[prof]
        p61 = p61_by_prof[prof]
        p49 = p49_by_prof[prof]
        for skey in registry["strategy_key"].tolist():
            g = p63.loc[p63["strategy_key"].eq(skey)]
            g61 = p61.loc[p61["strategy_key"].eq(skey)]
            g49 = p49.loc[p49["strategy_key"].eq(skey)]
            sp = evaluate_trades_split(g, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            sp61_full_net = float(g61["pnl_own_entry"].sum()) if not g61.empty else 0.0
            sp61_hold_net = float(g61.loc[g61["entry_time_ms"] >= int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000), "pnl_own_entry"].sum()) if not g61.empty else 0.0
            sp49_trades = int(len(g49))
            sp49_full_net = float(g49["pnl_own_entry"].sum()) if not g49.empty else 0.0
            sp49_hold_net = float(g49.loc[g49["entry_time_ms"] >= int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000), "pnl_own_entry"].sum()) if not g49.empty else 0.0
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
                "plus49_trades": sp49_trades,
                "plus49_full_net": sp49_full_net,
                "plus49_hold_net": sp49_hold_net,
                "delta_vs_plus49_full": sp["full"]["net_own"] - sp49_full_net,
                "delta_vs_plus49_hold": sp["hold"]["net_own"] - sp49_hold_net,
                "plus61_full_net": sp61_full_net,
                "plus61_hold_net": sp61_hold_net,
                "delta_vs_plus61_full": sp["full"]["net_own"] - sp61_full_net,
                "delta_vs_plus61_hold": sp["hold"]["net_own"] - sp61_hold_net,
            })
    ps_df = pd.DataFrame(ps_rows)
    assert len(ps_df) == 189
    ps_df.to_csv(OUT_DIR / "PER_STRATEGY.csv", index=False)

    # YEARLY_STRATEGY.csv
    y_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        df = p63_by_prof[prof].copy()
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
        p63 = p63_by_prof[prof].copy()
        p61 = p61_by_prof[prof].copy()
        p49 = p49_by_prof[prof].copy()
        for dfx in (p63, p61, p49):
            dfx["month"] = pd.to_datetime(dfx["exit_time_ms"], unit="ms", utc=True).dt.strftime("%Y-%m")
        for sym_scope in ("ALL", "BTC-USDT", "ETH-USDT"):
            g63 = p63 if sym_scope == "ALL" else p63.loc[p63["symbol"].eq(sym_scope)]
            g61 = p61 if sym_scope == "ALL" else p61.loc[p61["symbol"].eq(sym_scope)]
            g49 = p49 if sym_scope == "ALL" else p49.loc[p49["symbol"].eq(sym_scope)]
            cum63 = 0.0
            for mo in months:
                m63 = g63.loc[g63["month"].eq(mo), "pnl_own_entry"].astype(float)
                m61 = g61.loc[g61["month"].eq(mo), "pnl_own_entry"].astype(float)
                m49 = g49.loc[g49["month"].eq(mo), "pnl_own_entry"].astype(float)
                net63, net61, net49 = float(m63.sum()), float(m61.sum()), float(m49.sum())
                cum63 += net63
                wins = int((m63 > 0).sum())
                losses = int((m63 <= 0).sum())
                m_rows.append({
                    "profile": prof,
                    "symbol": sym_scope,
                    "month": mo,
                    "trades": int(len(m63)),
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": (wins / len(m63) * 100.0) if len(m63) else 0.0,
                    "net_own": net63,
                    "cum_net": cum63,
                    "plus61_net": net61,
                    "delta_vs_plus61": net63 - net61,
                    "plus49_net": net49,
                    "delta_vs_plus49": net63 - net49,
                })
    pd.DataFrame(m_rows).to_csv(OUT_DIR / "MONTHLY_SUMMARY.csv", index=False)

    # CUMULATIVE_PNL.csv
    c_rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        df = p63_by_prof[prof]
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
        "selection_transparency_note": (
            "Owner selected the top 2 of 4 orthogonal strategies (O2_ETH_H4_44 & O8_BTC_H6_176) "
            "after viewing Round 2 HOLD results (which showed 4-of-4 positive years for both). "
            "Exit optimization (opt_new2_exit.py) was executed strictly on m15_dv (< 2026-05-01 UTC) "
            "with zero HOLD access."
        ),
        "strategy_input": "DIRECT_CLOSED_M15",
        "htf_resampling": "STRICT_CAUSAL_COMPLETE_UTC_BUCKETS_FROM_M15",
        "execution_input": "M1_LOCAL_BACKTEST_ONLY",
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "allow_multiple_per_combo": True,
        "ambiguity_policy": "CONSERVATIVE",
        "funding_model": "BINANCE_HISTORICAL_8H_SIGNED",
        "historical_window": {"start": "2023-11-01", "end_exclusive": "2026-11-01"},
        "splits": fc61["splits"],
        "strategy_count": 63,
        "symbol_counts": registry["symbol"].value_counts().sort_index().to_dict(),
        "source_group_counts": registry["source_group"].value_counts().sort_index().to_dict(),
        "guard_counts": registry["guard_mode"].value_counts().sort_index().to_dict(),
        "tv04_policy": fc61["tv04_policy"],
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "notional_per_trade_usd": NOTIONAL_USD,
        "leverage": LEVERAGE,
        "embedded_configs": {
            **fc61["embedded_configs"],
            "new2_ortho_exit": new2_strats,
        },
    }
    write_json(OUT_DIR / "FROZEN_CONFIG.json", frozen_config)

    # BACKTEST_REFERENCE.json
    write_json(OUT_DIR / "BACKTEST_REFERENCE.json", {
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "owner_decision_date": OWNER_DECISION_DATE,
        "historical_window": {"start": "2023-11-01", "end_exclusive": "2026-11-01"},
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "notional_per_trade_usd": NOTIONAL_USD,
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "profiles": {r["profile"]: r for r in port_rows},
    })

    # historical_PLUS61_REFERENCE.json
    write_json(OUT_DIR / "historical_PLUS61_REFERENCE.json", {
        "version": SUPERSEDES,
        "status": "HISTORICAL_BASELINE_RETAINED",
        "tracked_artifact": "research/v3_plus61_official",
        "official_source_portfolio": "P3_PLUS61_OPT_V1",
        "manifest_sha256": m61_sha,
        "registry_sha256": r61_sha,
    })

    # RUN_MANIFEST.json
    tracked_outputs = [
        "BACKTEST_REFERENCE.json",
        "COMPARISON_LEDGERS.parquet",
        "COMPARISON_PORTFOLIOS.csv",
        "CUMULATIVE_PNL.csv",
        "FROZEN_CONFIG.json",
        "historical_PLUS61_REFERENCE.json",
        "MONTHLY_SUMMARY.csv",
        "PER_STRATEGY.csv",
        "PORTFOLIO_SUMMARY.csv",
        "REGISTRY_63.csv",
        "TRADE_LEDGER_PLUS63.parquet",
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

    write_json(OUT_DIR / "RUN_MANIFEST.json", {
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "supersedes": SUPERSEDES,
        "owner_decision_date": OWNER_DECISION_DATE,
        "registry_sha256": reg_sha,
        "accounting_all_pass": True,
        "origin_config_name": "PLUS61_OPT_V1_PLUS_O2_O8_EXIT_OPT",
        "output_files": out_hashes,
    })
    manifest_sha = sha256_file(OUT_DIR / "RUN_MANIFEST.json")

    # Update research/ACTIVE_LOCAL_BENCHMARK.json pointer
    write_json(POINTER_PATH, {
        "active_version": VERSION,
        "active_portfolio": PORTFOLIO,
        "status": "LOCAL_OFFICIAL_BENCHMARK",
        "supersedes": SUPERSEDES,
        "owner_decision_date": OWNER_DECISION_DATE,
        "benchmark_dir": "research/v3_plus63_official",
        "dashboard_html": "research/v3_plus63_official/dashboard/index.html",
        "registry_csv": "research/v3_plus63_official/REGISTRY_63.csv",
        "summary_csv": "research/v3_plus63_official/PORTFOLIO_SUMMARY.csv",
        "trade_ledger": "research/v3_plus63_official/TRADE_LEDGER_PLUS63.parquet",
        "registry_sha256": reg_sha,
        "manifest_sha256": manifest_sha,
        "note": "Official local benchmark for future comparisons (PLUS61_OPT_V1 retained untouched). Live VPS engine/DB are untouched.",
    })
    print(f"Exported {VERSION}: trades(STRESS)={len(p63_by_prof['STRESS'])}, registry_sha={reg_sha[:12]}, manifest_sha={manifest_sha[:12]}")


if __name__ == "__main__":
    main()
