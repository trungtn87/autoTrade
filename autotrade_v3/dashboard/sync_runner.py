"""Background task runner for the local PLUS49 dashboard.

The dashboard has two deliberately separate tasks:

* ``sync`` reads live execution data, updates the local store and reconciles it.
* ``forward`` updates the post-baseline PLUS49 simulation artifacts.

Both tasks are local-only.  They share one cross-process lock so separate
Streamlit sessions cannot start overlapping writers.
"""
from __future__ import annotations

from collections import deque
import ctypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any, IO
import uuid

from autotrade_v3.collector_v3.sources.live_api import LiveAPIClient, LiveAPIError
from autotrade_v3.reconcile_v3.labels_vi import RECONCILE_LABELS_VI as L

VN_TZ = timezone(timedelta(hours=7))
TERMINAL_STATUSES = {"IDLE", "SUCCESS", "ERROR", "TIMEOUT", "CANCELLED", "INTERRUPTED"}

_PROCESS_LOCK = threading.RLock()
_ACTIVE_THREADS: dict[str, threading.Thread] = {}
_ACTIVE_PROCESSES: dict[str, subprocess.Popen[str]] = {}
_CANCEL_EVENTS: dict[str, threading.Event] = {}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"postgres(?:ql)?://[^\s'\"<>]+", re.IGNORECASE),
    re.compile(r"(password|passwd|pwd|secret|api_?key|token)\s*[:=]\s*[^\s,;'\"]+", re.IGNORECASE),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def redact_secrets(text: str) -> str:
    """Remove connection strings and credentials before persisting UI state."""
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[ĐÃ_CHE_BÍ_MẬT]", out)
    for env_name in ("RECONCILE_READ_TOKEN", "SUPABASE_DB_URL", "DATABASE_URL", "BINGX_API_KEY", "BINGX_API_SECRET"):
        value = os.environ.get(env_name, "")
        if value and len(value) >= 4:
            out = out.replace(value, "[ĐÃ_CHE_BÍ_MẬT]")
    return out


def format_vn_time(iso_utc: str | None) -> str:
    if not iso_utc or iso_utc == "—":
        return "Chưa có"
    try:
        dt = datetime.fromisoformat(str(iso_utc).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y")
    except ValueError:
        return "Chưa rõ"


def evaluate_sync_freshness(
    last_sync_utc: str | None,
    *,
    warn_hours: float = 6.0,
    critical_hours: float = 24.0,
    now_utc: datetime | None = None,
) -> tuple[str, str, str]:
    if not last_sync_utc or last_sync_utc == "—":
        return "RED", "Chưa có", "Chưa từng đồng bộ"
    try:
        dt = datetime.fromisoformat(str(last_sync_utc).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return "RED", "Chưa rõ", "Lỗi định dạng thời gian đồng bộ"
    age_hours = ((now_utc or datetime.now(timezone.utc)) - dt).total_seconds() / 3600.0
    vn_str = dt.astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y")
    if age_hours > critical_hours:
        return "RED", vn_str, f"Quá {critical_hours:g} giờ ({age_hours:.1f}h)"
    if age_hours > warn_hours:
        return "AMBER", vn_str, f"Quá {warn_hours:g} giờ ({age_hours:.1f}h)"
    return "GREEN", vn_str, f"Cập nhật ({age_hours:.1f}h trước)"


def _state_path(evidence_dir: Path) -> Path:
    return evidence_dir / ".sync_state.json"


def _lock_path(evidence_dir: Path) -> Path:
    return evidence_dir / ".sync.lock"


def _progress_path(evidence_dir: Path) -> Path:
    return evidence_dir / ".task_progress.json"


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_lock(path: Path) -> dict[str, Any]:
    value = _read_json(path)
    if value:
        return value
    try:
        raw = path.read_text(encoding="utf-8").strip()
        pid = int(raw)
        age = max(0.0, time.time() - path.stat().st_mtime)
        return {"legacy": True, "owner_pid": pid, "age_seconds": age}
    except (OSError, ValueError):
        return {}


def _process_start_marker(pid: int | None) -> str | None:
    """Return a stable process creation marker (protects against PID reuse)."""
    if not pid or pid <= 0:
        return None
    if os.name == "nt":
        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return None
        try:
            creation = ctypes.c_ulonglong()
            exit_time = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            ok = ctypes.windll.kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
            return str(creation.value) if ok else None
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        # Linux field 22 is the start time in clock ticks.
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[21]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
            return f"pid:{pid}"
        except OSError:
            return None


def _identity_alive(pid: int | None, marker: str | None) -> bool:
    current = _process_start_marker(pid)
    return current is not None and (not marker or current == str(marker))


def _default_state() -> dict[str, Any]:
    return {
        "status": "IDLE",
        "task_type": None,
        "message_vi": "",
        "stage": "idle",
        "started_at_utc": None,
        "heartbeat_at_utc": None,
        "finished_at_utc": None,
        "pid": None,
        "pid_started_at": None,
        "last_sync_success_utc": None,
        "last_forward_success_utc": None,
        "latest_data_utc": None,
        "records_new": None,
        "stage_results": [],
    }


def _write_sync_state(evidence_dir: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(_state_path(evidence_dir), state)


def _read_raw_state(evidence_dir: Path) -> dict[str, Any]:
    value = _read_json(_state_path(evidence_dir))
    return {**_default_state(), **value} if value else _default_state()


def _lock_identity_alive(lock: dict[str, Any]) -> bool:
    if lock.get("legacy") and float(lock.get("age_seconds") or 0.0) < 1800:
        # A fresh lock from the old format has no creation marker. Keep it for
        # one compatibility window rather than risk two concurrent writers.
        return True
    child_pid = lock.get("pid")
    if child_pid:
        return _identity_alive(int(child_pid), lock.get("pid_started_at"))
    owner_pid = lock.get("owner_pid")
    return bool(owner_pid and _identity_alive(int(owner_pid), lock.get("owner_pid_started_at")))


def _recover_state(evidence_dir: Path) -> dict[str, Any]:
    """Reconcile persistent state with the real process tree on dashboard startup."""
    with _PROCESS_LOCK:
        state = _read_raw_state(evidence_dir)
        lock_path = _lock_path(evidence_dir)
        lock = _read_lock(lock_path) if lock_path.is_file() else {}
        process_alive = _identity_alive(state.get("pid"), state.get("pid_started_at"))
        lock_alive = _lock_identity_alive(lock) if lock else False
        if state.get("status") == "RUNNING" and not process_alive and not lock_alive:
            state.update(
                status="INTERRUPTED",
                message_vi="Tác vụ trước đã dừng đột ngột; khóa đã được khôi phục.",
                stage="interrupted",
                heartbeat_at_utc=_utc_now(),
                finished_at_utc=_utc_now(),
            )
            _write_sync_state(evidence_dir, state)
        if lock and not lock_alive:
            lock_path.unlink(missing_ok=True)
        return state


def read_sync_state(evidence_dir: Path) -> dict[str, Any]:
    return _recover_state(evidence_dir)


def _acquire_lock(evidence_dir: Path, task_id: str, task_type: str) -> bool:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    path = _lock_path(evidence_dir)
    payload = {
        "task_id": task_id,
        "task_type": task_type,
        "owner_pid": os.getpid(),
        "owner_pid_started_at": _process_start_marker(os.getpid()),
        "created_at_utc": _utc_now(),
    }
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        lock = _read_lock(path)
        if lock and _lock_identity_alive(lock):
            return False
        path.unlink(missing_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    return True


def _update_lock(evidence_dir: Path, task_id: str, **updates: Any) -> None:
    path = _lock_path(evidence_dir)
    value = _read_lock(path)
    if value.get("task_id") == task_id:
        value.update(updates)
        _atomic_write_json(path, value)


def _release_lock(evidence_dir: Path, task_id: str) -> None:
    path = _lock_path(evidence_dir)
    value = _read_lock(path)
    if value.get("task_id") != task_id:
        return
    if _lock_identity_alive(value) and value.get("pid"):
        return
    path.unlink(missing_ok=True)


def _terminate_process_tree(pid: int, marker: str | None, *, force: bool = True) -> bool:
    if not _identity_alive(pid, marker):
        return False
    if sys.platform == "win32":
        args = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        result = subprocess.run(args, capture_output=True, text=True, check=False)
        return result.returncode == 0 or not _identity_alive(pid, marker)
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return not _identity_alive(pid, marker)
    return True


def _drain_pipe(pipe: IO[str] | None, sink: deque[str]) -> None:
    if pipe is None:
        return
    try:
        for line in iter(pipe.readline, ""):
            sink.append(line.rstrip())
    finally:
        pipe.close()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _task_command(
    task_type: str,
    *,
    repo_root: Path,
    data_root: Path,
    evidence_dir: Path,
    skip_collector: bool,
) -> list[str]:
    base = [sys.executable, "-m", "autotrade_v3.reconcile_v3"]
    if task_type == "sync":
        cmd = base + [
            "refresh",
            "--data-root", str(data_root),
            "--output-dir", str(evidence_dir),
            "--repo-root", str(repo_root),
        ]
        if skip_collector:
            cmd.append("--skip-collector")
        return cmd
    if task_type == "forward":
        return base + [
            "forward-plus49",
            "--data-root", str(data_root),
            "--repo-root", str(repo_root),
        ]
    raise ValueError(f"Unknown dashboard task: {task_type}")


def _start_task(
    *,
    task_type: str,
    repo_root: Path,
    data_root: Path,
    evidence_dir: Path,
    cooldown_seconds: int,
    skip_collector: bool = False,
    overall_timeout_seconds: int,
    stage_timeouts: dict[str, int],
) -> tuple[bool, str]:
    configuration_error = False
    if task_type == "sync" and not skip_collector:
        try:
            LiveAPIClient()
        except (LiveAPIError, ValueError):
            configuration_error = True
    if configuration_error:
        state = _read_raw_state(evidence_dir)
        state.update(
            status="ERROR", task_type=task_type, message_vi=L["sync_missing_env"], stage="preflight",
            started_at_utc=None, heartbeat_at_utc=_utc_now(), finished_at_utc=_utc_now(), pid=None,
            pid_started_at=None,
        )
        _write_sync_state(evidence_dir, state)
        return False, L["sync_missing_env"]

    with _PROCESS_LOCK:
        current = _recover_state(evidence_dir)
        if current.get("status") == "RUNNING":
            return False, L["sync_already_running"]
        last_finished = _parse_iso(current.get("finished_at_utc"))
        if last_finished and cooldown_seconds > 0:
            elapsed = (datetime.now(timezone.utc) - last_finished).total_seconds()
            if elapsed < cooldown_seconds:
                wait_s = int(cooldown_seconds - elapsed) + 1
                return False, L["sync_cooldown_msg"].format(sec=cooldown_seconds) + f" (còn {wait_s}s)"

        task_id = uuid.uuid4().hex
        if not _acquire_lock(evidence_dir, task_id, task_type):
            return False, L["sync_already_running"]
        now_iso = _utc_now()
        state = {**current}
        state.update(
            status="RUNNING",
            task_id=task_id,
            task_type=task_type,
            message_vi="Đang đồng bộ dữ liệu live..." if task_type == "sync" else "Đang cập nhật Forward PLUS49...",
            stage="starting",
            stage_started_at_utc=now_iso,
            stage_timeout_seconds=None,
            started_at_utc=now_iso,
            heartbeat_at_utc=now_iso,
            finished_at_utc=None,
            pid=None,
            pid_started_at=None,
            elapsed_seconds=0.0,
            records_new=None,
            stage_results=[],
            error=None,
        )
        _write_sync_state(evidence_dir, state)
        _progress_path(evidence_dir).unlink(missing_ok=True)

    cancel_event = threading.Event()
    key = str(evidence_dir.resolve())
    _CANCEL_EVENTS[key] = cancel_event
    cmd = _task_command(
        task_type,
        repo_root=repo_root,
        data_root=data_root,
        evidence_dir=evidence_dir,
        skip_collector=skip_collector,
    )

    def _worker() -> None:
        proc: subprocess.Popen[str] | None = None
        stdout_lines: deque[str] = deque(maxlen=2000)
        stderr_lines: deque[str] = deque(maxlen=2000)
        started_mono = time.monotonic()
        terminal_status = "ERROR"
        terminal_message = "Tác vụ không khởi chạy được."
        try:
            sub_env = {
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "AUTOTRADE_TASK_PROGRESS_PATH": str(_progress_path(evidence_dir).resolve()),
            }
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            proc = subprocess.Popen(
                cmd,
                cwd=str(repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=sub_env,
                creationflags=creationflags,
                start_new_session=os.name != "nt",
            )
            marker = _process_start_marker(proc.pid)
            _ACTIVE_PROCESSES[key] = proc
            _update_lock(evidence_dir, task_id, pid=proc.pid, pid_started_at=marker)
            # Lightweight fake processes used by unit tests expose only
            # communicate(); production Popen always follows the monitored path.
            if not hasattr(proc, "poll"):
                stdout, stderr = proc.communicate(timeout=overall_timeout_seconds)
                stdout_lines.extend(str(stdout or "").splitlines())
                stderr_lines.extend(str(stderr or "").splitlines())
                terminal_status = "SUCCESS" if proc.returncode == 0 else "ERROR"
                terminal_message = (
                    "Đồng bộ live hoàn tất." if proc.returncode == 0
                    else f"Lỗi: {redact_secrets(stderr or stdout or f'Mã thoát {proc.returncode}')[-600:]}"
                )
                out_thread = threading.Thread()
                err_thread = threading.Thread()
            else:
                out_thread = threading.Thread(target=_drain_pipe, args=(proc.stdout, stdout_lines), daemon=True)
                err_thread = threading.Thread(target=_drain_pipe, args=(proc.stderr, stderr_lines), daemon=True)
                out_thread.start()
                err_thread.start()

            while hasattr(proc, "poll") and proc.poll() is None:
                now_iso = _utc_now()
                elapsed = time.monotonic() - started_mono
                progress = _read_json(_progress_path(evidence_dir))
                stage = str(progress.get("stage") or "running")
                stage_started = _parse_iso(progress.get("stage_started_at_utc"))
                stage_elapsed = (
                    (datetime.now(timezone.utc) - stage_started).total_seconds() if stage_started else elapsed
                )
                stage_timeout = int(stage_timeouts.get(stage, overall_timeout_seconds))
                current_state = _read_raw_state(evidence_dir)
                current_state.update(
                    status="RUNNING",
                    task_type=task_type,
                    task_id=task_id,
                    pid=proc.pid,
                    pid_started_at=marker,
                    heartbeat_at_utc=now_iso,
                    elapsed_seconds=round(elapsed, 1),
                    stage=stage,
                    stage_started_at_utc=progress.get("stage_started_at_utc") or current_state.get("stage_started_at_utc"),
                    stage_timeout_seconds=stage_timeout,
                    message_vi=str(progress.get("message_vi") or current_state.get("message_vi") or ""),
                    records_new=progress.get("records_new", current_state.get("records_new")),
                    latest_data_utc=progress.get("latest_data_utc", current_state.get("latest_data_utc")),
                    stage_results=progress.get("stage_results", current_state.get("stage_results") or []),
                )
                _write_sync_state(evidence_dir, current_state)

                timed_out = elapsed > overall_timeout_seconds or stage_elapsed > stage_timeout
                if cancel_event.is_set() or timed_out:
                    _terminate_process_tree(proc.pid, marker, force=True)
                    terminal_status = "CANCELLED" if cancel_event.is_set() else "TIMEOUT"
                    terminal_message = (
                        "Đã hủy tác vụ và dừng cây tiến trình."
                        if cancel_event.is_set()
                        else f"Quá thời gian công đoạn {stage} ({stage_timeout}s); đã dừng cây tiến trình."
                    )
                    break
                time.sleep(0.5)

            if hasattr(proc, "wait"):
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    _terminate_process_tree(proc.pid, marker, force=True)
                    proc.wait(timeout=10)
                out_thread.join(timeout=2)
                err_thread.join(timeout=2)

            if terminal_status not in {"CANCELLED", "TIMEOUT"}:
                if proc.returncode == 0:
                    terminal_status = "SUCCESS"
                    terminal_message = "Đồng bộ live hoàn tất." if task_type == "sync" else "Cập nhật Forward PLUS49 hoàn tất."
                else:
                    raw_error = "\n".join(stderr_lines or stdout_lines) or f"Mã thoát {proc.returncode}"
                    terminal_status = "ERROR"
                    terminal_message = f"Lỗi: {redact_secrets(raw_error)[-600:]}"
        except Exception as exc:  # noqa: BLE001
            terminal_status = "ERROR"
            terminal_message = f"Lỗi: {redact_secrets(str(exc))[:600]}"
        finally:
            fin_iso = _utc_now()
            if terminal_status == "SUCCESS" and task_type == "sync" and not skip_collector:
                terminal_message = L["sync_done_at"].format(
                    time=datetime.now(VN_TZ).strftime("%H:%M")
                )
            final_state = _read_raw_state(evidence_dir)
            progress = _read_json(_progress_path(evidence_dir))
            final_state.update(
                status=terminal_status,
                message_vi=terminal_message,
                stage=terminal_status.lower(),
                heartbeat_at_utc=fin_iso,
                finished_at_utc=fin_iso,
                elapsed_seconds=round(time.monotonic() - started_mono, 1),
                stage_results=progress.get("stage_results", final_state.get("stage_results") or []),
                records_new=progress.get("records_new", final_state.get("records_new")),
                latest_data_utc=progress.get("latest_data_utc", final_state.get("latest_data_utc")),
                summary_line=redact_secrets((stdout_lines[-1] if stdout_lines else ""))[:600],
                error=None if terminal_status == "SUCCESS" else terminal_message,
            )
            if terminal_status == "SUCCESS":
                if task_type == "sync" and not skip_collector:
                    final_state["last_sync_success_utc"] = fin_iso
                elif task_type == "forward":
                    final_state["last_forward_success_utc"] = fin_iso
            _write_sync_state(evidence_dir, final_state)
            if proc is not None and _identity_alive(proc.pid, final_state.get("pid_started_at")):
                _terminate_process_tree(proc.pid, final_state.get("pid_started_at"), force=True)
            _release_lock(evidence_dir, task_id)
            _ACTIVE_PROCESSES.pop(key, None)
            _CANCEL_EVENTS.pop(key, None)

    thread = threading.Thread(target=_worker, daemon=True, name=f"ninlab-{task_type}-{task_id[:8]}")
    _ACTIVE_THREADS[str(evidence_dir)] = thread  # legacy test/API key
    _ACTIVE_THREADS[key] = thread
    thread.start()
    message = L["sync_running"] if task_type == "sync" else "Đang cập nhật Forward PLUS49..."
    return True, message


def trigger_manual_sync(
    *,
    repo_root: Path,
    data_root: Path,
    evidence_dir: Path,
    cooldown_seconds: int = 60,
    skip_collector: bool = False,
    with_backtest: bool = False,
    timeout_seconds: int = 360,
) -> tuple[bool, str]:
    """Start incremental live sync.  Backtesting is intentionally forbidden here."""
    if with_backtest:
        return False, "Đồng bộ live không được phép kích hoạt backtest; hãy dùng Cập nhật Forward."
    return _start_task(
        task_type="sync",
        repo_root=repo_root,
        data_root=data_root,
        evidence_dir=evidence_dir,
        cooldown_seconds=cooldown_seconds,
        skip_collector=skip_collector,
        overall_timeout_seconds=timeout_seconds,
        stage_timeouts={"collector": 175, "integrity": 20, "reconcile": 150},
    )


def trigger_forward_update(
    *,
    repo_root: Path,
    data_root: Path,
    evidence_dir: Path,
    cooldown_seconds: int = 60,
    timeout_seconds: int = 1800,
) -> tuple[bool, str]:
    return _start_task(
        task_type="forward",
        repo_root=repo_root,
        data_root=data_root,
        evidence_dir=evidence_dir,
        cooldown_seconds=cooldown_seconds,
        overall_timeout_seconds=timeout_seconds,
        stage_timeouts={"forward_plus49": timeout_seconds, "forward_validate": 60, "forward_publish": 30},
    )


def cancel_active_task(evidence_dir: Path) -> tuple[bool, str]:
    """Cancel only the task whose PID and creation marker match persisted state."""
    key = str(evidence_dir.resolve())
    with _PROCESS_LOCK:
        state = _recover_state(evidence_dir)
        if state.get("status") != "RUNNING":
            return False, "Không có tác vụ đang chạy để hủy."
        event = _CANCEL_EVENTS.get(key)
        if event is not None:
            event.set()
            return True, "Đang hủy tác vụ..."
        pid = state.get("pid")
        marker = state.get("pid_started_at")
        if not pid or not _identity_alive(int(pid), marker):
            state.update(
                status="INTERRUPTED", message_vi="Tác vụ đã dừng trước khi nhận lệnh hủy.",
                stage="interrupted", heartbeat_at_utc=_utc_now(), finished_at_utc=_utc_now(),
            )
            _write_sync_state(evidence_dir, state)
            _lock_path(evidence_dir).unlink(missing_ok=True)
            return False, state["message_vi"]
        stopped = _terminate_process_tree(int(pid), marker, force=True)
        if stopped:
            state.update(
                status="CANCELLED", message_vi="Đã hủy tác vụ và dừng cây tiến trình.",
                stage="cancelled", heartbeat_at_utc=_utc_now(), finished_at_utc=_utc_now(),
            )
            _write_sync_state(evidence_dir, state)
            return True, state["message_vi"]
        return False, "Không thể dừng cây tiến trình; khóa được giữ để tránh chạy trùng."
