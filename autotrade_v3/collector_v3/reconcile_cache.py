"""Fetch bounded Live data and atomically publish one reconciliation generation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile

from .sources.live_api import LiveAPIClient, LiveAPIError, SOURCES

DAY = 86_400_000
BAR = 900_000
SYMBOLS = ("BTC-USDT", "ETH-USDT")
WARMUP = {"BTC-USDT": 13_440, "ETH-USDT": 25_920}
# Daily re-sweep allows events updated with delayed timestamps to be recovered.
OVERLAP = DAY
SWEEP_INTERVAL = DAY
EVENT_HISTORY = 31 * DAY
CLOCKS = {
    "candles": "close_time", "strategy_signals": "signal_time",
    "execution_guard_orders": "updated_at", "execution_orders": "updated_at",
    "execution_results": "recorded_at", "execution_finances": "updated_at",
}
KEYS = {
    "candles": ("symbol", "timeframe", "open_time"), "strategy_signals": ("event_id",),
    "execution_guard_orders": ("signal_id",), "execution_orders": ("event_id",),
    "execution_results": ("close_order_id",), "execution_finances": ("execution_order_id",),
}
CACHE_DIR = Path("data/reconcile_nhanhoa")
CACHE_NAME = "current.json"
CONSISTENCY = "bounded_keyset_not_point_in_time"


def epoch_ms(value: str | int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ValueError("Invalid time")
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Expected timezone-aware timestamp")
    return (instant - datetime(1970, 1, 1, tzinfo=timezone.utc)) // (
        datetime.resolution * 1000
    )


@contextmanager
def cache_writer(path: Path):
    """An OS-held lock releases automatically after cancellation or a crash."""
    path.mkdir(parents=True, exist_ok=True)
    with (path / ".writer.lock").open("a+b") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LiveAPIError("Reconciliation cache is busy") from None
        yield


def _encode(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def read_cache(path: Path) -> dict | None:
    try:
        document = json.loads((path / CACHE_NAME).read_bytes())
    except FileNotFoundError:
        return None
    try:
        payload = document["payload"]
        if hashlib.sha256(_encode(payload)).hexdigest() == document["sha256"]:
            return payload
    except (KeyError, TypeError, ValueError):
        pass
    raise LiveAPIError("Invalid reconciliation cache checksum")


def publish_cache(path: Path, payload: dict) -> None:
    encoded = _encode(payload)
    document = _encode({"sha256": hashlib.sha256(encoded).hexdigest(), "payload": payload})
    path.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path / CACHE_NAME)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _identity(source: str, row: dict) -> tuple:
    key = tuple(row[column] for column in KEYS[source])
    if any(type(value) not in {str, int} or value == "" for value in key):
        raise ValueError("Invalid stable key")
    return key


def _validate_row(source: str, row: dict, start: int, end: int) -> tuple:
    key = _identity(source, row)
    time = epoch_ms(row[CLOCKS[source]])
    if not start <= time < end:
        raise ValueError("Row outside server window")
    if source == "candles":
        symbol, timeframe, opened = key
        o, h, l, c, v = (float(row[col]) for col in ("open", "high", "low", "close", "volume"))
        if (symbol not in SYMBOLS or timeframe != "15m" or type(opened) is not int
                or opened % BAR or time != opened + BAR - 1 or not all(map(math.isfinite, (o, h, l, c, v)))
                or l <= 0 or l > min(o, c) or h < max(o, c) or v < 0):
            raise ValueError("Invalid closed M15 OHLCV")
    return key


def stage_snapshot(client: LiveAPIClient, previous: dict | None, *, compare_hours: int = 1,
                   progress=lambda source: None) -> dict:
    if not 1 <= compare_hours <= 24:
        raise ValueError("Compare window must be 1–24 hours")
    meta = client.meta()
    upper = meta["server_time_ms"]
    if (type(upper) is not int or upper <= EVENT_HISTORY
            or meta.get("source_clocks") != CLOCKS or meta.get("consistency") != CONSISTENCY
            or meta.get("provenance") != "persisted_postgresql"
            or not (meta.get("registry") or {}).get("spec_hash")):
        raise LiveAPIError("Invalid reconciliation metadata")
    compare_from = (upper - compare_hours * 3_600_000) // BAR * BAR
    if previous and previous["source_id"] != meta["source_id"]:
        raise LiveAPIError("Cache belongs to another source")
    if previous and previous["upper_ms"] > upper:
        raise LiveAPIError("Source clock moved backwards")
    sweep = not previous or upper - previous["last_sweep_ms"] >= SWEEP_INTERVAL
    snapshot = {
        "source_id": meta["source_id"], "meta": meta, "upper_ms": upper, "compare_from_ms": compare_from,
        "last_sweep_ms": previous["last_sweep_ms"] if previous and not sweep else upper,
        "watermarks": {}, "coverage": {}, "rows": {},
    }
    for source in SOURCES:
        progress(source)
        cutoff = compare_from - max(WARMUP.values()) * BAR if source == "candles" else upper - EVENT_HISTORY
        start = max(cutoff, previous["watermarks"][source] - OVERLAP) if previous and not sweep else cutoff
        old_rows = previous["rows"][source] if previous else []
        by_key = {
            _identity(source, row): row for row in old_rows
            if epoch_ms(row[CLOCKS[source]]) >= cutoff
        }
        previous_rows = by_key.copy()
        checked = set()
        for lo in range(start, upper, EVENT_HISTORY):
            hi = min(lo + EVENT_HISTORY, upper)
            for row in client.fetch_window(source, lo, hi, limit=1000):
                try:
                    key = _validate_row(source, row, lo, hi)
                except (KeyError, ValueError, TypeError, OverflowError):
                    raise LiveAPIError(f"Invalid row in {source}") from None
                if key in checked and row != by_key[key]:
                    # A mutable row may move ahead during traversal. Use the
                    # most recent version received and re-sweep on the next run.
                    if epoch_ms(row[CLOCKS[source]]) < epoch_ms(by_key[key][CLOCKS[source]]):
                        continue
                checked.add(key)
                by_key[key] = row
        result = list(by_key.values())
        snapshot["rows"][source] = result
        snapshot["watermarks"][source] = upper
        snapshot["coverage"][source] = {
            "from_ms": start, "to_ms": upper, "rows": len(result), "seen": len(checked),
            "changed": sum(by_key[key] != previous_rows.get(key) for key in checked),
            "latest_ms": max((epoch_ms(row[CLOCKS[source]]) for row in result), default=None),
        }
    return snapshot
