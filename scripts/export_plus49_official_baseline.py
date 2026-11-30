"""Create the deterministic PLUS49 official baseline/dashboard dataset.

This is a packaging step only: it verifies the frozen research artifacts and
selects P3/P8 (PLUS43 GUARD17 unchanged + six ICT strategies on M0).  It does
not run a backtest or optimize any parameter.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd

from autotrade_v3.execution_guard.config import GUARD17_MODES, canonical_strategy_key

VERSION = "PLUS49_GUARD17_V1"
PORTFOLIO = "P3_PLUS49_GUARD17"
SOURCE_EXPECTED = {
    "FROZEN_CONFIG.json": "912a915b8a0505491d724ca2fd35b934bf0197b6e044e47dc516d258cddfa933",
    "FORWARD_NOVEMBER_2026.csv": "37a49f7ef2aeef3471b206d47c2280ca5a3e1ab713f673866687458029d2136a",
    "FORWARD_TRADE_LEDGER.parquet": "ea0ba15f990fbd2dc54a892e09dd529b64128ac587df10d6d031973c12b4ff51",
    "GATE_PORTFOLIO_TRADES.parquet": "b0e9560c5a83cd6b22b25021fa41b2d8430a9c964b08db337d715748c0c07954",
    "GUARD_MODE_COMPARISON_RAW_588.csv": "8e0b14aef8dc7c2df27a32afe611088c53e7a9543a4e6a71f8280560df4277ca",
    "L2_INDICATOR_PARITY.csv": "d80ddf36e973131d7d1f8b08258be9480293448d3c65ae999762e5eb68fcba29",
    "L2_ROLLING_SIGNAL_PARITY.csv": "95e36c0895851a8553766b1095f3290929cbd7a70063ecfe776cc65b335b1b0b",
    "PORTFOLIO_COMPARISON.csv": "cf46ba451476207bc1a8cc238dfcff1e934225e21e107611f7240013acafdeea",
    "RESEARCH_REGISTRY_49.csv": "232e63c6ff5869d55e62cc08f50dc7c11e3bed671fa8de4d99cc8ef1f47f2542",
    "SIGNAL_LEDGER.parquet": "2d31d71992dcac8344654490b28da8df1e6bd480e898070a357ce08eefb5aac2",
    "YEARLY_BREAKDOWN.csv": "77f21d4ec7b7b7d9f13d399eb4684e469a1628b9a65aa16a17c0b64c66465569",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _profit_factor(values: pd.Series) -> float:
    gains = float(values[values > 0].sum())
    losses = abs(float(values[values < 0].sum()))
    return gains / losses if losses else float("inf")


def build(source: Path, output: Path) -> None:
    for name, expected in SOURCE_EXPECTED.items():
        actual = sha256_file(source / name)
        if actual != expected:
            raise RuntimeError(f"Official artifact hash mismatch: {name}: {actual} != {expected}")

    output.mkdir(parents=True, exist_ok=True)
    registry = pd.read_csv(source / "RESEARCH_REGISTRY_49.csv")
    registry["strategy_key"] = [
        canonical_strategy_key(symbol, combo_id)
        for symbol, combo_id in zip(registry["symbol"], registry["combo_id"], strict=True)
    ]
    registry["guard_mode"] = registry["strategy_key"].map(GUARD17_MODES).fillna("M0")
    registry["exit_mode"] = registry["source_group"].map(
        lambda group: "STRUCTURE_FIXED_RR" if group == "ICT6" else "FIXED_TP_SL"
    )
    registry["rr_ratio"] = registry["source_group"].map(lambda group: 2.0 if group == "ICT6" else None)
    registry["sl_buffer_atr"] = registry["source_group"].map(lambda group: 0.25 if group == "ICT6" else None)
    registry = registry[
        [
            "symbol", "combo_id", "combo_name", "display_id", "strategy_key", "source_group",
            "timeframe", "guard_mode", "exit_mode", "rr_ratio", "sl_buffer_atr", "tp_pct", "sl_pct",
        ]
    ].sort_values(["symbol", "combo_id"], kind="mergesort")
    if len(registry) != 49 or registry["strategy_key"].nunique() != 49:
        raise RuntimeError("PLUS49 registry must contain 49 unique symbol/combo identities")
    if registry.groupby("symbol").size().to_dict() != {"BTC-USDT": 21, "ETH-USDT": 28}:
        raise RuntimeError("PLUS49 symbol distribution must be BTC=21, ETH=28")
    if registry["guard_mode"].value_counts().to_dict() != {"M0": 32, "M3": 7, "M2": 6, "M1": 4}:
        raise RuntimeError("PLUS49 guard distribution must be M0/M1/M2/M3 = 32/4/6/7")
    new6 = registry.loc[registry["source_group"].eq("ICT6")]
    if len(new6) != 6 or set(new6["guard_mode"]) != {"M0"}:
        raise RuntimeError("All six PLUS49 ICT strategies must use M0")
    registry.to_csv(output / "REGISTRY_49.csv", index=False)

    portfolio_all = pd.read_csv(source / "PORTFOLIO_COMPARISON.csv")
    summary = portfolio_all.loc[portfolio_all["portfolio"].eq(PORTFOLIO)].copy()
    p8 = portfolio_all.loc[
        portfolio_all["portfolio"].eq("P8_PLUS49_GUARD17_PLUS_ICT_SELECTED")
    ].set_index("profile")
    for column in (
        "dev_trades", "dev_net", "dev_pf", "val_trades", "val_net", "val_pf",
        "hold_trades", "hold_net", "hold_pf",
    ):
        summary[column] = summary.apply(
            lambda row: p8.loc[row["profile"], column] if pd.isna(row[column]) else row[column], axis=1
        )
    profile_order = pd.Categorical(summary["profile"], ["IDEAL", "BASE", "STRESS"], ordered=True)
    summary = summary.assign(_profile_order=profile_order).sort_values("_profile_order").drop(columns="_profile_order")
    if len(summary) != 3 or not summary["accounting_pass"].all() or summary["trades"].tolist() != [7405] * 3:
        raise RuntimeError("P3 PLUS49 portfolio reference is incomplete")
    summary.to_csv(output / "PORTFOLIO_SUMMARY.csv", index=False)

    trades_all = pd.read_parquet(source / "GATE_PORTFOLIO_TRADES.parquet")
    trades = trades_all.loc[trades_all["portfolio"].eq(PORTFOLIO)].copy()
    if len(trades) != 22_215 or trades.groupby("profile").size().to_dict() != {
        "BASE": 7405, "IDEAL": 7405, "STRESS": 7405
    }:
        raise RuntimeError("PLUS49 P3 trade ledger must contain 7,405 rows per profile")

    mode_lookup = registry.set_index("strategy_key")["guard_mode"].to_dict()
    raw_strategy = pd.read_csv(source / "GUARD_MODE_COMPARISON_RAW_588.csv")
    raw_selected = raw_strategy.loc[
        raw_strategy.apply(lambda row: row["mode"] == mode_lookup.get(row["strategy_key"]), axis=1)
    ][["profile", "strategy_key", "m2m_dd", "guard_compatible", "compatibility_reason"]].copy()
    raw_selected = raw_selected.rename(columns={"m2m_dd": "standalone_m2m_dd"})
    strategy_stats: list[dict[str, Any]] = []
    for (profile, strategy_key), group in trades.groupby(["profile", "strategy_key"], sort=False):
        group = group.sort_values(["exit_time_ms", "signal_id"], kind="mergesort")
        pnl = group["pnl_own_entry"].astype(float)
        cumulative = pnl.cumsum()
        closed_dd = cumulative.cummax() - cumulative
        entry_ms = group["entry_time_ms"].astype("int64")
        dev_mask = entry_ms < int(pd.Timestamp("2025-11-01", tz="UTC").timestamp() * 1000)
        val_mask = (entry_ms >= int(pd.Timestamp("2025-11-01", tz="UTC").timestamp() * 1000)) & (
            entry_ms < int(pd.Timestamp("2026-05-01", tz="UTC").timestamp() * 1000)
        )
        hold_mask = entry_ms >= int(pd.Timestamp("2026-05-01", tz="UTC").timestamp() * 1000)
        first = group.iloc[0]
        strategy_stats.append({
            "profile": profile,
            "strategy_key": strategy_key,
            "symbol": first["symbol"],
            "combo_id": int(first["combo_id"]),
            "combo_name": first["combo_name"],
            "mode": mode_lookup[strategy_key],
            "trades": int(len(group)),
            "net_own": float(pnl.sum()),
            "profit_factor": _profit_factor(pnl),
            "expectancy": float(pnl.mean()),
            "closed_dd": float(closed_dd.max()) if len(closed_dd) else 0.0,
            "fees": float(group["fee_total"].sum()),
            "funding": float(group["funding_cost"].sum()),
            "slippage": float(group["slippage_cost"].sum()),
            "buy_net": float(group.loc[group["side"].eq("BUY"), "pnl_own_entry"].sum()),
            "sell_net": float(group.loc[group["side"].eq("SELL"), "pnl_own_entry"].sum()),
            "buy_trades": int(group["side"].eq("BUY").sum()),
            "sell_trades": int(group["side"].eq("SELL").sum()),
            "wins": int((pnl > 0).sum()),
            "win_rate_pct": float((pnl > 0).mean() * 100.0),
            "tp_count": int(group["exit_reason"].eq("TP").sum()),
            "sl_count": int(group["exit_reason"].eq("SL").sum()),
            "force_close_count": int(group["exit_reason"].eq("FORCE_CLOSE").sum()),
            "dev_net": float(pnl.loc[dev_mask].sum()),
            "val_net": float(pnl.loc[val_mask].sum()),
            "hold_net": float(pnl.loc[hold_mask].sum()),
        })
    per_strategy = pd.DataFrame(strategy_stats).merge(
        registry[["strategy_key", "display_id", "source_group", "timeframe", "exit_mode", "rr_ratio", "sl_buffer_atr", "tp_pct", "sl_pct"]],
        on="strategy_key",
        how="left",
        validate="many_to_one",
    ).merge(
        raw_selected,
        on=["profile", "strategy_key"],
        how="left",
        validate="one_to_one",
    )
    per_strategy = per_strategy.sort_values(["profile", "symbol", "combo_id"], kind="mergesort")
    if len(per_strategy) != 147 or per_strategy["strategy_key"].nunique() != 49:
        raise RuntimeError("Expected 49 strategy rows for each of three profiles")
    per_strategy.to_csv(output / "PER_STRATEGY.csv", index=False)

    yearly_rows: list[dict[str, Any]] = []
    trade_years = pd.to_datetime(trades["entry_time_ms"], unit="ms", utc=True).dt.year
    for (profile, strategy_key, year), group in trades.assign(year=trade_years).groupby(
        ["profile", "strategy_key", "year"], sort=True
    ):
        pnl = group["pnl_own_entry"].astype(float)
        yearly_rows.append({
            "strategy_key": strategy_key,
            "display_id": group.iloc[0]["display_id"],
            "mode": mode_lookup[strategy_key],
            "profile": profile,
            "year": int(year),
            "trades": int(len(group)),
            "net": float(pnl.sum()),
            "mean": float(pnl.mean()),
        })
    yearly = pd.DataFrame(yearly_rows)
    yearly.to_csv(output / "YEARLY_STRATEGY.csv", index=False)

    forward = pd.read_csv(source / "FORWARD_NOVEMBER_2026.csv")
    portfolio_forward = forward.loc[forward["scope"].eq("PORTFOLIO") & forward["name"].eq(PORTFOLIO)]
    forward_trades = pd.read_parquet(source / "FORWARD_TRADE_LEDGER.parquet")
    p3_forward_trades = forward_trades.loc[
        forward_trades["scope"].eq("PORTFOLIO") & forward_trades["name"].eq(PORTFOLIO)
    ].copy()
    forward_rows: list[dict[str, Any]] = []
    for profile in ("IDEAL", "BASE", "STRESS"):
        for rec in registry.to_dict("records"):
            group = p3_forward_trades.loc[
                p3_forward_trades["profile"].eq(profile)
                & p3_forward_trades["strategy_key"].eq(rec["strategy_key"])
            ].sort_values(["exit_time_ms", "signal_id"], kind="mergesort")
            pnl = group["pnl_own_entry"].astype(float)
            cumulative = pnl.cumsum()
            drawdown = cumulative.cummax() - cumulative
            forward_rows.append({
                "scope": "STRATEGY",
                "name": rec["display_id"],
                "mode": rec["guard_mode"],
                "profile": profile,
                "forward_start_ms": int(forward["forward_start_ms"].min()),
                "forward_end_ms": int(forward["forward_end_ms"].max()),
                "signals": int(len(group)),
                "trades": int(len(group)),
                "net_own": float(pnl.sum()),
                "profit_factor": _profit_factor(pnl),
                "win_rate_pct": float((pnl > 0).mean() * 100.0) if len(pnl) else 0.0,
                "closed_dd": float(drawdown.max()) if len(drawdown) else 0.0,
                "buy_net": float(group.loc[group["side"].eq("BUY"), "pnl_own_entry"].sum()),
                "sell_net": float(group.loc[group["side"].eq("SELL"), "pnl_own_entry"].sum()),
                "strategy_key": rec["strategy_key"],
                "source_group": rec["source_group"],
                "recommended_mode": rec["guard_mode"],
            })
    strategy_forward = pd.DataFrame(forward_rows)
    forward_selected = pd.concat([portfolio_forward, strategy_forward], ignore_index=True, sort=False)
    if len(portfolio_forward) != 3 or len(strategy_forward) != 147:
        raise RuntimeError("PLUS49 forward reference must include portfolio and all 49 strategies")
    forward_selected.to_csv(output / "FORWARD_SELECTED.csv", index=False)

    trades.to_parquet(output / "TRADE_LEDGER_PLUS49.parquet", index=False)

    curve_rows: list[dict[str, Any]] = []
    for profile, group in trades.groupby("profile", sort=False):
        by_exit = (
            group.groupby("exit_time_ms", as_index=False)["pnl_own_entry"]
            .sum()
            .sort_values("exit_time_ms", kind="mergesort")
        )
        cumulative = by_exit["pnl_own_entry"].cumsum()
        for timestamp_ms, net in zip(by_exit["exit_time_ms"], cumulative, strict=True):
            curve_rows.append({
                "profile": profile,
                "timestamp_ms": int(timestamp_ms),
                "cumulative_net_pnl": float(net),
                "equity": 1000.0 + float(net),
            })
    pd.DataFrame(curve_rows).to_csv(output / "CUMULATIVE_PNL.csv", index=False)

    for source_name, output_name in (
        ("L2_INDICATOR_PARITY.csv", "L2_INDICATOR_PARITY.csv"),
        ("L2_ROLLING_SIGNAL_PARITY.csv", "L2_ROLLING_SIGNAL_PARITY.csv"),
    ):
        (output / output_name).write_bytes((source / source_name).read_bytes())

    backtest_reference = {
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "historical_window": {"start": "2023-11-01", "end_exclusive": "2026-11-01"},
        "initial_equity_usd": 1000.0,
        "notional_per_trade_usd": 100.0,
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "allow_multiple_per_combo": True,
        "profiles": {row["profile"]: row for row in summary.to_dict("records")},
    }
    write_json(output / "BACKTEST_REFERENCE.json", backtest_reference)
    write_json(output / "FROZEN_CONFIG.json", {
        "version": VERSION,
        "supersedes": "PLUS43_GUARD17_V1",
        "strategy_input": "DIRECT_CLOSED_M15",
        "rolling_window_bars": 3400,
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "allow_multiple_per_combo": True,
        "strategy_count": 49,
        "symbol_counts": {"BTC-USDT": 21, "ETH-USDT": 28},
        "guard_counts": {"M0": 32, "M1": 4, "M2": 6, "M3": 7},
        "new_strategy_exit": {"mode": "E2_STRUCTURE_FIXED_RR", "sl_buffer_atr": 0.25, "rr_ratio": 2.0},
        "initial_equity_usd": 1000.0,
        "notional_per_trade_usd": 100.0,
        "leverage": {"BTC-USDT": 100, "ETH-USDT": 50},
    })
    write_json(output / "historical_PLUS43_REFERENCE.json", {
        "version": "PLUS43_GUARD17_V1",
        "status": "HISTORICAL_BASELINE_RETAINED",
        "tracked_artifact": "research/v3_lab_11_plus31/outputs/plus43_guard17_all_signals",
        "official_source_portfolio": "P0_PLUS43_GUARD17",
    })

    output_files: dict[str, dict[str, Any]] = {}
    for path in sorted(output.iterdir()):
        if path.name == "RUN_MANIFEST.json" or not path.is_file():
            continue
        rows = None
        if path.suffix == ".csv":
            rows = sum(1 for _ in path.open("r", encoding="utf-8")) - 1
        elif path.suffix == ".parquet":
            rows = len(pd.read_parquet(path, columns=["profile"]))
        output_files[path.name] = {"sha256": sha256_file(path), "rows": rows}

    write_json(output / "RUN_MANIFEST.json", {
        "status": "OFFICIAL_BASELINE",
        "version": VERSION,
        "portfolio": PORTFOLIO,
        "supersedes": "PLUS43_GUARD17_V1",
        "owner_decision_date": "2026-11-30",
        "research_git_commit": "b69b95438e9cc8badf7766d1ae258316a1fbae7e",
        "source_artifacts": SOURCE_EXPECTED,
        "registry_sha256": sha256_file(output / "REGISTRY_49.csv"),
        "accounting_all_pass": True,
        "output_files": output_files,
    })


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.source.resolve(), args.output.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
