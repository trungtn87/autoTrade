"""Read-only adapter for the official PLUS49_GUARD17 dashboard artifacts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

from autotrade_v3.dashboard.all_signals import RunReport, VerificationResult

DEFAULT_OUTPUT = Path("research/v3_plus49_official")
DEFAULT_FORWARD_ROOT = Path("D:/AutoTrade/data/bingx/dashboard/plus49_forward")
VERSION = "PLUS49_GUARD17_V1"
PORTFOLIO = "P3_PLUS49_GUARD17"
PROFILE_ORDER = {"IDEAL": 0, "BASE": 1, "STRESS": 2}


def output_dir() -> Path:
    return Path(os.environ.get("AUTOTRADE_PLUS49_OFFICIAL_DIR") or str(DEFAULT_OUTPUT))


def _manifest(base: Path | None = None) -> dict[str, Any]:
    try:
        value = json.loads(((base or output_dir()) / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_csv(name: str) -> pd.DataFrame:
    path = output_dir() / name
    return pd.read_csv(path) if path.is_file() else pd.DataFrame()


def _read_dynamic_forward() -> tuple[pd.DataFrame, dict[str, Any]]:
    """Load the atomically published PLUS49 forward overlay, fail-closed."""
    root = Path(os.environ.get("AUTOTRADE_PLUS49_FORWARD_DIR") or DEFAULT_FORWARD_ROOT)
    pointer_path = root / "latest.json"
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        run_dir = (root / str(pointer["run_dir"])).resolve()
        if root.resolve() not in run_dir.parents:
            return pd.DataFrame(), {}
        manifest_path = run_dir / "RUN_MANIFEST.json"
        if _sha256_file(manifest_path) != str(pointer.get("manifest_sha256") or ""):
            return pd.DataFrame(), {}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "VALIDATED" or manifest.get("portfolio") != PORTFOLIO:
            return pd.DataFrame(), {}
        if str(manifest.get("registry_sha256") or "") != _sha256_file(output_dir() / "REGISTRY_49.csv"):
            return pd.DataFrame(), {}
        for name, expected in (manifest.get("files") or {}).items():
            path = run_dir / str(name)
            if not path.is_file() or _sha256_file(path) != str(expected):
                return pd.DataFrame(), {}
        frame = pd.read_csv(run_dir / "FORWARD_NOVEMBER_2026.csv")
        selected = frame.loc[
            ((frame["scope"] == "PORTFOLIO") & (frame["name"] == PORTFOLIO))
            | (frame["scope"] == "STRATEGY")
        ].copy()
        if len(selected.loc[selected["scope"] == "STRATEGY"]) != 147:
            return pd.DataFrame(), {}
        return selected, manifest
    except (OSError, ValueError, KeyError, json.JSONDecodeError, pd.errors.ParserError):
        return pd.DataFrame(), {}


def list_runs() -> list[RunReport]:
    manifest = _manifest()
    summary = _read_csv("PORTFOLIO_SUMMARY.csv")
    if not manifest or summary.empty:
        return []
    summary = summary.assign(
        _order=summary["profile"].astype(str).str.upper().map(lambda p: PROFILE_ORDER.get(p, 99))
    ).sort_values("_order")
    result: list[RunReport] = []
    for row in summary.to_dict("records"):
        profile = str(row["profile"]).upper()
        result.append(RunReport(
            run_id=f"V3PLUS49_OFFICIAL__{PORTFOLIO}__{profile}",
            run_dir=output_dir(),
            report_dir=None,
            generated_at_utc="2026-11-30T00:00:00Z",
            cost_profile=profile,
            cost_profile_hash=hashlib.sha256(f"{manifest.get('registry_sha256')}|{profile}".encode()).hexdigest(),
            git_commit=str(manifest.get("research_git_commit") or ""),
            code_dirty=False,
            validation_status="VERIFIED" if bool(row.get("accounting_pass")) else "FAILED",
            net_profit=float(row["net_own"]),
            max_drawdown_m2m_pct=float(row["m2m_dd_pct_initial"]),
            entry_count=int(row["trades"]),
        ))
    return result


def verify(run: RunReport) -> VerificationResult:
    try:
        out = output_dir()
        manifest = _manifest(out)
        if manifest.get("status") != "OFFICIAL_BASELINE" or manifest.get("version") != VERSION:
            return VerificationResult(False, "RUN_MANIFEST không phải baseline PLUS49 chính thức")
        for name, meta in (manifest.get("output_files") or {}).items():
            path = out / name
            if not path.is_file() or _sha256_file(path) != str(meta.get("sha256") or ""):
                return VerificationResult(False, f"HASH_MISMATCH: {name}")

        registry = _read_csv("REGISTRY_49.csv")
        if len(registry) != 49 or registry["strategy_key"].nunique() != 49:
            return VerificationResult(False, "Registry không có đúng 49 định danh duy nhất")
        if registry.groupby("symbol").size().to_dict() != {"BTC-USDT": 21, "ETH-USDT": 28}:
            return VerificationResult(False, "Registry không đúng BTC=21/ETH=28")
        if registry["guard_mode"].value_counts().to_dict() != {"M0": 32, "M3": 7, "M2": 6, "M1": 4}:
            return VerificationResult(False, "Registry Guard không đúng 32/4/6/7")
        new6 = registry.loc[registry["source_group"].eq("ICT6")]
        if len(new6) != 6 or set(new6["guard_mode"]) != {"M0"}:
            return VerificationResult(False, "Sáu chiến lược ICT phải là M0")

        profile = run.cost_profile.upper()
        summary = _read_csv("PORTFOLIO_SUMMARY.csv")
        row = summary.loc[summary["profile"].astype(str).str.upper().eq(profile)]
        per_strategy = _read_csv("PER_STRATEGY.csv")
        per_strategy = per_strategy.loc[per_strategy["profile"].astype(str).str.upper().eq(profile)]
        if len(row) != 1 or len(per_strategy) != 49:
            return VerificationResult(False, f"Thiếu summary/per-strategy {profile}")
        ref = row.iloc[0]
        checks = (
            bool(ref["accounting_pass"]),
            int(ref["trades"]) == 7405,
            int(per_strategy["trades"].sum()) == 7405,
            abs(float(per_strategy["net_own"].sum()) - float(ref["net_own"])) <= 1e-9,
            int(ref["skipped"]) == 0,
            int(ref["rejected"]) == 0,
        )
        return VerificationResult(
            all(checks),
            "manifest SHA-256 ↔ registry 49 ↔ portfolio ↔ per-strategy own-entry"
            if all(checks) else "PLUS49 official accounting mismatch",
        )
    except (OSError, ValueError, KeyError, json.JSONDecodeError, pd.errors.ParserError) as exc:
        return VerificationResult(False, str(exc))


def load_payload(run: RunReport) -> dict[str, Any] | None:
    if not verify(run).passed:
        return None
    manifest = _manifest()
    profile = run.cost_profile.upper()
    summary_all = _read_csv("PORTFOLIO_SUMMARY.csv")
    row = summary_all.loc[summary_all["profile"].astype(str).str.upper().eq(profile)].iloc[0]
    registry = _read_csv("REGISTRY_49.csv")
    details = _read_csv("PER_STRATEGY.csv")
    details = details.loc[details["profile"].astype(str).str.upper().eq(profile)]
    details = details.merge(
        registry[["strategy_key", "guard_mode", "exit_mode", "rr_ratio", "sl_buffer_atr", "tp_pct", "sl_pct"]],
        on="strategy_key",
        how="left",
        suffixes=("", "_registry"),
        validate="one_to_one",
    )
    yearly = _read_csv("YEARLY_STRATEGY.csv")
    yearly = yearly.loc[yearly["profile"].astype(str).str.upper().eq(profile)]
    forward, forward_manifest = _read_dynamic_forward()
    if forward.empty:
        forward = _read_csv("FORWARD_SELECTED.csv")
        forward_manifest = {
            "generated_at_utc": run.generated_at_utc,
            "forward_start_ms": int(forward["forward_start_ms"].min()) if not forward.empty else None,
            "forward_end_ms": int(forward["forward_end_ms"].max()) if not forward.empty else None,
            "source": "OFFICIAL_BASELINE_SNAPSHOT",
        }
    forward = forward.loc[forward["profile"].astype(str).str.upper().eq(profile)]
    forward_by_key = {
        str(item["strategy_key"]): item
        for item in forward.loc[forward["scope"].eq("STRATEGY")].to_dict("records")
    }
    years_by_key: dict[str, list[dict[str, Any]]] = {}
    for item in yearly.to_dict("records"):
        years_by_key.setdefault(str(item["strategy_key"]), []).append({
            "year": int(item["year"]), "trades": int(item["trades"]), "net": float(item["net"])
        })

    combos: list[dict[str, Any]] = []
    for item in details.sort_values(["symbol", "combo_id"], kind="mergesort").to_dict("records"):
        key = str(item["strategy_key"])
        fwd = forward_by_key.get(key, {})
        by_year = sorted(years_by_key.get(key, []), key=lambda x: x["year"])
        year_net = {int(y["year"]): float(y["net"]) for y in by_year}
        combos.append({
            "combo_key": str(item["display_id"]),
            "combo_id": int(item["combo_id"]),
            "combo_name": str(item["combo_name"]),
            "strategy_key": key,
            "source_group": str(item["source_group"]),
            "symbol": str(item["symbol"]),
            "timeframe": str(item["timeframe"]),
            "guard_mode": str(item["guard_mode"]),
            "exit_mode": str(item["exit_mode"]),
            "rr_ratio": None if pd.isna(item["rr_ratio"]) else float(item["rr_ratio"]),
            "sl_buffer_atr": None if pd.isna(item["sl_buffer_atr"]) else float(item["sl_buffer_atr"]),
            "tp_pct": None if pd.isna(item["tp_pct"]) else float(item["tp_pct"]),
            "sl_pct": None if pd.isna(item["sl_pct"]) else float(item["sl_pct"]),
            "own_entry_pnl": {"value": float(item["net_own"])},
            "fees": {"value": float(item["fees"])},
            "funding": {"value": float(item["funding"])},
            "slippage": {"value": float(item["slippage"])},
            "entries": {"value": int(item["trades"])},
            "buy_trades": {"value": int(item["buy_trades"])},
            "sell_trades": {"value": int(item["sell_trades"])},
            "buy_net": {"value": float(item["buy_net"])},
            "sell_net": {"value": float(item["sell_net"])},
            "leg_win_rate_pct": {"value": float(item["win_rate_pct"])},
            "net_pf_leg": {"value": float(item["profit_factor"])},
            "closed_drawdown": {"value": float(item["closed_dd"])},
            "m2m_drawdown": {"value": float(item["standalone_m2m_dd"])},
            "dev_net_own": {"value": float(item["dev_net"])},
            "val_net_own": {"value": float(item["val_net"])},
            "holdout_net_own": {"value": float(item["hold_net"])},
            "y1_net_own": {"value": year_net.get(2024, 0.0)},
            "y2_net_own": {"value": year_net.get(2025, 0.0)},
            "y3_net_own": {"value": year_net.get(2026, 0.0)},
            "yearly_results": by_year,
            "forward": {
                "trades": int(fwd.get("trades") or 0),
                "net": float(fwd.get("net_own") or 0.0),
                "win_rate_pct": float(fwd.get("win_rate_pct") or 0.0),
                "profit_factor": float(fwd.get("profit_factor") or 0.0),
                "closed_drawdown": float(fwd.get("closed_dd") or 0.0),
            },
            "execution_basis": "OWN_ENTRY_ATTRIBUTION",
        })

    curve = _read_csv("CUMULATIVE_PNL.csv")
    curve = curve.loc[curve["profile"].astype(str).str.upper().eq(profile)].sort_values("timestamp_ms")
    yearly_portfolio = (
        yearly.groupby("year", as_index=False).agg(executed_trades=("trades", "sum"), net_pnl=("net", "sum"))
    )
    portfolio_forward = forward.loc[forward["scope"].eq("PORTFOLIO")]
    fwd = portfolio_forward.iloc[0].to_dict() if len(portfolio_forward) == 1 else {}
    initial = 1000.0
    net = float(row["net_own"])
    cost_sensitivity = [
        {"profile": str(r["profile"]), "slippage_bps": {"IDEAL": 0.0, "BASE": 2.0, "STRESS": 5.0}[str(r["profile"])],
         "net_pnl": {"value": float(r["net_own"])}}
        for r in summary_all.to_dict("records")
    ]
    splits = [
        {"split": "DEVELOPMENT", "start": "2023-11-01", "end": "2025-10-31", "executed_trades": int(row["dev_trades"]), "net_pnl": float(row["dev_net"]), "roi_pct": float(row["dev_net"]) / 10.0, "m2m_dd": 0.0, "max_dd_closed": 0.0, "peak_concurrent_legs": 0, "win_rate_pct": 0.0, "profit_factor": float(row["dev_pf"])},
        {"split": "VALIDATION", "start": "2025-11-01", "end": "2026-04-30", "executed_trades": int(row["val_trades"]), "net_pnl": float(row["val_net"]), "roi_pct": float(row["val_net"]) / 10.0, "m2m_dd": 0.0, "max_dd_closed": 0.0, "peak_concurrent_legs": 0, "win_rate_pct": 0.0, "profit_factor": float(row["val_pf"])},
        {"split": "HOLDOUT", "start": "2026-05-01", "end": "2026-10-31", "executed_trades": int(row["hold_trades"]), "net_pnl": float(row["hold_net"]), "roi_pct": float(row["hold_net"]) / 10.0, "m2m_dd": 0.0, "max_dd_closed": 0.0, "peak_concurrent_legs": 0, "win_rate_pct": 0.0, "profit_factor": float(row["hold_pf"])},
    ]
    forward_start_ms = forward_manifest.get("forward_start_ms")
    forward_end_ms = forward_manifest.get("forward_end_ms")
    forward_start = (
        pd.to_datetime(int(forward_start_ms), unit="ms", utc=True).strftime("%Y-%m-%d")
        if forward_start_ms else "2026-11-01"
    )
    forward_end = (
        pd.to_datetime(int(forward_end_ms), unit="ms", utc=True).strftime("%Y-%m-%d %H:%M UTC")
        if forward_end_ms else "Chưa có"
    )
    return {
        "generated_at_utc": run.generated_at_utc,
        "run_info": {"run_id": run.run_id, "version_tag": VERSION, "time_window_utc": {"start": "2023-11-01", "end": "2026-10-31"}, "portfolio": PORTFOLIO, "mode": "ALL_SIGNALS_PORTFOLIO", "cost_profile": profile, "attribution": "OWN_ENTRY_ONLY"},
        "kpi": {"account": {"initial_capital": {"value": initial}, "final_equity_mtm": {"value": initial + net}}, "risk": {"m2m_max_dd_dollars": {"value": float(row["m2m_dd"])}, "m2m_max_dd_pct": {"value": float(row["m2m_dd_pct_initial"])}, "closed_max_dd_dollars": {"value": float(row["closed_dd"])}}},
        "series": {"equity_mtm": [float(v) for v in curve["equity"]], "timestamps_ms": [int(v) for v in curve["timestamp_ms"]]},
        "breakdowns": {
            "combos": combos,
            "cost_sensitivity": cost_sensitivity,
            "splits": splits,
            "yearly": [{"period": str(int(y["year"])), "start": f"{int(y['year'])}-01-01", "end_exclusive": f"{int(y['year']) + 1}-01-01", "executed_trades": int(y["executed_trades"]), "net_pnl": float(y["net_pnl"]), "roi_pct": float(y["net_pnl"]) / 10.0, "m2m_dd": 0.0, "max_dd_closed": 0.0, "peak_concurrent_legs": 0} for y in yearly_portfolio.to_dict("records")],
            "forward_post_3y": {"split": "FORWARD PLUS49 (sau baseline)", "start": forward_start, "end": forward_end, "generated_at_utc": forward_manifest.get("generated_at_utc"), "source": forward_manifest.get("source") or "LOCAL_VALIDATED_OVERLAY", "executed_trades": int(fwd.get("trades") or 0), "net_pnl": float(fwd.get("net_own") or 0.0), "roi_pct": float(fwd.get("net_own") or 0.0) / 10.0, "profit_factor": float(fwd.get("profit_factor") or 0.0), "m2m_dd": float(fwd.get("m2m_dd") or 0.0), "max_dd_closed": float(fwd.get("closed_dd") or 0.0), "peak_concurrent_legs": 0},
            "reconciliation": {"plus44_summary_net": net, "plus44_combo_own_entry_sum": float(details["net_own"].sum()), "plus44_splits_sum": float(row["dev_net"] + row["val_net"] + row["hold_net"]), "plus44_yearly_sum": float(yearly_portfolio["net_pnl"].sum()), "plus44_delta_vs_summary": float(details["net_own"].sum()) - net, "prune23_summary_net": None, "prune23_trades": None, "bingx_plus44_net": None, "bingx_prune23_net": None},
        },
        "metrics": {"study_group": PORTFOLIO, "profile": profile, "mode": "ALL_SIGNALS_PORTFOLIO", "executed_trades": int(row["trades"]), "skipped_signals": int(row["skipped"]), "rejected_signals": int(row["rejected"]), "net_pnl": net, "roi_pct": float(row["roi_pct"]), "fees": float(row["fees"]), "funding": float(row["funding"]), "slippage": float(row["slippage"]), "m2m_dd": float(row["m2m_dd"]), "m2m_dd_pct": float(row["m2m_dd_pct_initial"]), "max_dd_closed": float(row["closed_dd"]), "peak_concurrent_legs": int(row["peak_concurrent_legs"]), "peak_margin": float(row["peak_margin"]), "profit_factor": float(row["profit_factor"]), "accounting_pass": bool(row["accounting_pass"])},
    }


def combo_sparklines(run_id: str) -> dict[str, list[float]]:
    profile = run_id.rsplit("__", 1)[-1].upper()
    yearly = _read_csv("YEARLY_STRATEGY.csv")
    yearly = yearly.loc[yearly["profile"].astype(str).str.upper().eq(profile)]
    result: dict[str, list[float]] = {}
    for display_id, group in yearly.groupby("display_id"):
        vals = [0.0]
        total = 0.0
        for value in group.sort_values("year")["net"]:
            total += float(value)
            vals.append(round(total, 4))
        result[str(display_id)] = vals
    return result


def payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
