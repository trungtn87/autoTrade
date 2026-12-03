"""CLI entrypoint for local live reconciliation and PLUS49 forward updates."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pandas as pd

from autotrade_v3.collector_v3.reconcile_cache import (
    CACHE_DIR, cache_writer, publish_cache, read_cache, stage_snapshot,
)
from autotrade_v3.collector_v3.sources.live_api import LiveAPIClient, LiveAPIError
from autotrade_v3.reconcile_v3.live_report import build_report, replay

BASELINE_END_MS = int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _progress_path() -> Path | None:
    raw = os.environ.get("AUTOTRADE_TASK_PROGRESS_PATH", "").strip()
    return Path(raw) if raw else None


def _read_progress() -> dict[str, Any]:
    path = _progress_path()
    if path is None or not path.is_file():
        return {"stage_results": []}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"stage_results": []}
    except (OSError, json.JSONDecodeError):
        return {"stage_results": []}


def _progress(stage: str, message_vi: str, *, completed: bool = False, **fields: Any) -> None:
    path = _progress_path()
    if path is None:
        return
    value = _read_progress()
    previous_stage = value.get("stage")
    if previous_stage != stage:
        value["stage_started_at_utc"] = _utc_now()
    value.update(stage=stage, message_vi=message_vi, updated_at_utc=_utc_now(), **fields)
    if completed:
        results = list(value.get("stage_results") or [])
        results.append({"stage": stage, "status": "SUCCESS", "finished_at_utc": _utc_now()})
        value["stage_results"] = results
    _atomic_json(path, value)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def cmd_refresh(
    *,
    data_root: Path,
    output_dir: Path,
    repo_root: Path,
    skip_collector: bool = False,
) -> int:
    """Stage and validate an HTTPS snapshot before replacing the current cache."""
    path = (repo_root / CACHE_DIR).resolve()
    if data_root.resolve() != path or output_dir.resolve() != path:
        print("Đồng bộ Live yêu cầu thư mục cache riêng data/reconcile_nhanhoa.", file=sys.stderr)
        return 2
    try:
        with cache_writer(path):
            previous = read_cache(path)
            if skip_collector:
                if previous is None:
                    raise LiveAPIError("No existing verified HTTPS cache")
                print("Cache HTTPS đã xác minh. Không tải dữ liệu mới.")
                return 0
            _progress("collector", "Đang tải dữ liệu Live qua HTTPS...")
            snapshot = stage_snapshot(
                LiveAPIClient(), previous, compare_hours=int(os.getenv("RECONCILE_COMPARE_HOURS", "1")),
                progress=lambda source: _progress("collector", f"Đang đọc nguồn {source}..."),
            )
            _progress("collector", "Đã tải đủ sáu nguồn.", completed=True)
            _progress("integrity", "Đang kiểm tra độ phủ M15...")
            report = build_report(snapshot, None)
            _progress("integrity", "Đã kiểm tra độ phủ.", completed=True)
            _progress("reconcile", "Đang đối chiếu PLUS49 và Execution Guard...")
            checkout, sha = os.getenv("RECONCILE_LIVE_CODE_ROOT"), os.getenv("RECONCILE_LIVE_SHA")
            if checkout and sha:
                try:
                    report = build_report(snapshot, replay(snapshot, Path(checkout), sha))
                except LiveAPIError as error:
                    report["L2"]["replay_error"] = str(error)
            else:
                report["L2"]["replay_error"] = "Thiếu checkout/SHA của Live."
            snapshot["report"] = report
            publish_cache(path, snapshot)
            latest_ms = max(s["latest_close_ms"] for s in report["L1"]["symbols"].values())
            latest = datetime.fromtimestamp(latest_ms / 1000, tz=timezone.utc).isoformat()
            _progress("reconcile", "Đã lưu cache Nhân Hòa.", completed=True, latest_data_utc=latest,
                      records_new=sum(src["changed"] for src in snapshot["coverage"].values()))
            print(f"Đồng bộ {snapshot['source_id']} hoàn tất. L2: {report['L2']['status']}.")
            return 0
    except (LiveAPIError, OSError, ValueError, TypeError, KeyError) as error:
        detail = str(error) if isinstance(error, LiveAPIError) else "Dữ liệu hoặc cấu hình không hợp lệ"
        print(f"LỖI ĐỒNG BỘ LIVE: {detail}", file=sys.stderr)
        return 2


def _validate_forward_output(run_dir: Path, repo_root: Path) -> dict[str, Any]:
    csv_path = run_dir / "FORWARD_NOVEMBER_2026.csv"
    ledger_path = run_dir / "FORWARD_TRADE_LEDGER.parquet"
    contract_path = run_dir / "FORWARD_DATA_CONTRACT.json"
    if not all(path.is_file() for path in (csv_path, ledger_path, contract_path)):
        raise RuntimeError("Pipeline PLUS49 thiếu CSV, ledger hoặc data contract")
    frame = pd.read_csv(csv_path)
    registry_path = repo_root / "research" / "v3_plus49_official" / "REGISTRY_49.csv"
    registry = pd.read_csv(registry_path)
    portfolios = frame[(frame["scope"] == "PORTFOLIO") & (frame["name"] == "P3_PLUS49_GUARD17")]
    strategies = frame[frame["scope"] == "STRATEGY"]
    if set(portfolios["profile"]) != {"IDEAL", "BASE", "STRESS"} or len(portfolios) != 3:
        raise RuntimeError("Forward thiếu ba profile của P3_PLUS49_GUARD17")
    if len(strategies) != 147 or strategies["strategy_key"].nunique() != 49:
        raise RuntimeError("Forward không có đúng 49 chiến lược × 3 profile")
    mode_check = registry[["strategy_key", "guard_mode"]].merge(
        strategies[strategies["profile"] == "BASE"][["strategy_key", "mode"]],
        on="strategy_key", how="outer", validate="one_to_one",
    )
    if mode_check.isna().any().any() or not mode_check["guard_mode"].eq(mode_check["mode"]).all():
        raise RuntimeError("Forward không dùng đúng Guard mode của registry PLUS49 official")
    start_ms = int(frame["forward_start_ms"].min())
    end_ms = int(frame["forward_end_ms"].max())
    if start_ms != BASELINE_END_MS or end_ms < start_ms:
        raise RuntimeError("Forward không bắt đầu chính xác sau baseline 3 năm")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    if contract.get("strategy_feature_input") != "DIRECT_CLOSED_M15":
        raise RuntimeError("Forward không dùng direct closed M15")
    return {
        "status": "VALIDATED",
        "version": "PLUS49_GUARD17_FORWARD_V1",
        "portfolio": "P3_PLUS49_GUARD17",
        "generated_at_utc": _utc_now(),
        "forward_start_ms": start_ms,
        "forward_end_ms": end_ms,
        "registry_sha256": _sha256(registry_path),
        "files": {
            csv_path.name: _sha256(csv_path),
            ledger_path.name: _sha256(ledger_path),
            contract_path.name: _sha256(contract_path),
        },
        "portfolio_results": portfolios.to_dict("records"),
    }


def cmd_forward_plus49(*, data_root: Path, repo_root: Path) -> int:
    """Run and publish the official PLUS49 forward without touching baseline artifacts."""
    forward_root = data_root / "dashboard" / "plus49_forward"
    run_id = datetime.now(timezone.utc).strftime("run_%Y%m%dT%H%M%S_%fZ")
    run_dir = forward_root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    script = repo_root / "research" / "v3_plus49_execution_guard_lab" / "run_plus49.py"
    if not script.is_file():
        print("LỖI: không tìm thấy pipeline forward PLUS49.", file=sys.stderr)
        return 2

    _progress("forward_plus49", "Đang mô phỏng forward đúng 49 chiến lược và Guard official...")
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "AUTOTRADE_PLUS49_DATA_ROOT": str(data_root),
        "AUTOTRADE_PLUS49_FORWARD_OUTPUT": str(run_dir),
    }
    proc = subprocess.run([sys.executable, str(script), "forward"], cwd=str(repo_root), env=env, check=False)
    if proc.returncode != 0:
        print(f"LỖI PIPELINE FORWARD PLUS49 (exit={proc.returncode}).", file=sys.stderr)
        return proc.returncode or 1
    _progress("forward_plus49", "Mô phỏng forward PLUS49 hoàn tất.", completed=True)

    _progress("forward_validate", "Đang kiểm tra registry 49, Guard, M15 và biên baseline...")
    try:
        manifest = _validate_forward_output(run_dir, repo_root)
    except (OSError, ValueError, KeyError, RuntimeError, pd.errors.ParserError) as exc:
        print(f"LỖI XÁC MINH FORWARD PLUS49: {exc}", file=sys.stderr)
        return 3
    _atomic_json(run_dir / "RUN_MANIFEST.json", manifest)
    _progress("forward_validate", "Forward PLUS49 đạt kiểm tra cấu hình và dữ liệu.", completed=True)

    _progress("forward_publish", "Đang cập nhật con trỏ cache Dashboard...")
    pointer = {
        "run_id": run_id,
        "run_dir": str(Path("runs") / run_id).replace("\\", "/"),
        "manifest_sha256": _sha256(run_dir / "RUN_MANIFEST.json"),
        "published_at_utc": _utc_now(),
    }
    _atomic_json(forward_root / "latest.json", pointer)
    _progress(
        "forward_publish", "Cache Forward PLUS49 đã cập nhật.", completed=True,
        latest_data_utc=datetime.fromtimestamp(manifest["forward_end_ms"] / 1000, tz=timezone.utc)
        .isoformat().replace("+00:00", "Z"),
    )
    base = next(row for row in manifest["portfolio_results"] if row["profile"] == "BASE")
    print(
        f"FORWARD PLUS49 HOÀN TẤT | run={run_id} | trades={int(base['trades'])} | "
        f"net_BASE={float(base['net_own']):.12f} | end_ms={manifest['forward_end_ms']}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m autotrade_v3.reconcile_v3")
    sub = parser.add_subparsers(dest="command", required=True)
    refresh = sub.add_parser("refresh", help="Đồng bộ DB chỉ-đọc, verify và đối soát live.")
    refresh.add_argument("--data-root", type=Path, default=CACHE_DIR)
    refresh.add_argument("--output-dir", type=Path, default=CACHE_DIR)
    refresh.add_argument("--repo-root", type=Path, default=Path.cwd())
    refresh.add_argument("--skip-collector", action="store_true")
    # Kept only to fail clearly for old shortcuts; it can never trigger a backtest.
    refresh.add_argument("--with-backtest", action="store_true", help=argparse.SUPPRESS)

    forward = sub.add_parser("forward-plus49", help="Cập nhật forward PLUS49 official sau baseline.")
    forward.add_argument("--data-root", type=Path, default=Path("D:/AutoTrade/data/bingx"))
    forward.add_argument("--repo-root", type=Path, default=Path.cwd())

    args = parser.parse_args(argv)
    if args.command == "refresh":
        if args.with_backtest:
            print("LỖI: refresh không được chạy backtest; dùng forward-plus49.", file=sys.stderr)
            return 2
        return cmd_refresh(
            data_root=args.data_root,
            output_dir=args.output_dir,
            repo_root=args.repo_root,
            skip_collector=bool(args.skip_collector),
        )
    if args.command == "forward-plus49":
        return cmd_forward_plus49(data_root=args.data_root, repo_root=args.repo_root)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
