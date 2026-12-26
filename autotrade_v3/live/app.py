"""AutoTrade V3 live engine: wires L1..L5 and exposes /health and /status.

Mounted by ``unified_app`` under ``/engine`` (same URL as before). Nothing
starts at import time; the FastAPI lifespan starts the runtime.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import CancelledError
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import V3Settings
from .l1_data import STEP_15M_MS, L1Data, expected_closed_open
from .l2_strategy import L2Strategy
from .l3_execution import L3Executor
from .l3_guard import ExecutionGuardLive
from .l4_leftover import LeftoverCleaner, v3_threads_busy
from .l4_sl_resize import SLResizePoller
from .l4_control import ControlLog, HourlySync, L4Reader
from .l5_alert import L5Alert
from .sanitize import clean
from .schema_gate import check_startup_schema
from .store import CandleStore, make_store
from .transport import V3BingXClient

log = logging.getLogger("autotrade_v3")
ENGINE_NAME = "autotrade-v3"
L2_RETRY_INTERVAL_MS = 60_000


@dataclass
class _GroupProgress:
    completed: set[str] = field(default_factory=set)
    event_ids: list[str] = field(default_factory=list)
    pending: tuple[str, list] | None = None


class Runtime:
    _stopping = False

    def __init__(self, settings: V3Settings | None = None, *, store=None, candle_store=None, client=None,
                 alert: L5Alert | None = None):
        self.settings = settings or V3Settings()
        s = self.settings
        self.started_ms = int(time.time() * 1000)
        self.store = store if store is not None else make_store(s.database_url)
        self.candles = candle_store if candle_store is not None else CandleStore(s.database_url)
        self.alert = alert or L5Alert(enabled=s.discord_enabled, webhook_btc=s.discord_webhook_btc,
                                      webhook_eth=s.discord_webhook_eth, webhook_error=s.discord_webhook_error,
                                      store=self.store)
        self.control = ControlLog(self.store, self.alert)
        self.client = client or V3BingXClient(s)
        self.reader = L4Reader(self.client, self.store, self.control)
        self.executor = L3Executor(s, self.client, self.store, self.reader, self.control, self.alert)
        self.l1 = L1Data(s, self.candles, self.control, on_backfilled=self.on_backfilled)
        self.l2 = L2Strategy(self.store, self.control, self.alert, None, registry=s.strategy_registry)
        self.l2.is_stopping = lambda: self._stopping
        self.guard = ExecutionGuardLive(
            settings=s,
            registry=self.l2.registry,
            executor=self.executor if s.execution_enabled else None,
            client=self.client,
            store=self.store,
            reader=self.reader,
            control=self.control,
            alert=self.alert,
            candle_loader=lambda sym: self.candles.load(sym, "15m", limit=200),
        )
        if s.execution_enabled:
            self.l2.executor = self.guard
        self.leftover = LeftoverCleaner(s, self.client, self.store, self.reader, self.control, self.alert,
                                        busy=v3_threads_busy)
        self.executor.on_settled = self.leftover.request
        self.sl_resize_poll = SLResizePoller(self.leftover, self.store, admit=self._archive_ready,
                                             interval_sec=s.sl_resize_poll_sec)
        self.hourly = HourlySync(self.store, self.control, admit=self._archive_ready, client=self.client, after_sync=self.leftover.request,
                                 after_finance=getattr(self.alert, "flush_reconciled", None))
        self.stream = None
        self._stream_lock = threading.Lock()
        self._processed: dict[str, int] = {}  # latest candle persisted by L1
        self._l2_last_success: dict[str, int] = {}  # L2 completed calculation and dispatch
        self._l2_pending: dict[str, object] = {}
        self._l2_pending_signals: dict[str, _GroupProgress] = {}
        self._l2_retry_after: dict[str, int] = {}
        self._history_preview: dict[str, dict] = {}
        # Strategies that read both coins: run once per candle, when the second coin has closed it too.
        self._snapshots: dict[str, object] = {}
        self._cross_lock = threading.Lock()
        self._cross_last_open = -1
        self._cross_retry_after = 0
        self._cross_pending: tuple[int, list] | None = None
        self._symbol_locks = {sym: threading.Lock() for sym in s.symbols}
        self.last_run: dict = {"status": "not_started"}
        self.status = "idle"

    # ---- pipeline -----------------------------------------------------
    def processed_open(self, symbol: str) -> int:
        return int(self._processed.get(symbol, 0))

    def on_closed(self, symbol, frame) -> None:
        """WebSocket closed 15m candle -> L1 -> L2 -> L3/L5."""
        symbol = str(symbol).upper()
        open_time = int(frame.iloc[-1]["open_time"])
        lock = self._symbol_locks.setdefault(symbol, threading.Lock())
        with lock:
            if self._stopping or open_time <= self.processed_open(symbol):
                return
            try:
                snapshot = self.l1.ingest(symbol, frame)
            except Exception as exc:
                self.l1.set_health(symbol, False, error=str(exc), source="pipeline")
                self.control.report("L1", "candle_ingest", f"Không lưu/kiểm tra được nến {symbol} open={open_time}: {exc}",
                                    symbol=symbol, details={"open_time": open_time})
                self.last_run = {"ok": False, "symbol": symbol, "stage": "data", "error": str(exc)}
                return
            self._processed[symbol] = open_time
            self.l1.set_health(symbol, True, latest_open_time=int(snapshot.latest_open_time), source="pipeline")
            # A delayed WebSocket event cannot replay a candle from before
            # this runtime started, or reprocess an older candle already in DB.
            if (self._stopping or int(snapshot.latest_open_time) != open_time
                    or int(snapshot.latest_close_time) < self.started_ms):
                return
            # Evaluate active M2 confirmations & M3 INV_A/TTL on newly closed bar before new L2 dispatch
            try:
                self.guard.on_closed_candle(symbol, snapshot.candles, now_ms=int(snapshot.latest_close_time))
            except Exception as exc:
                self.control.report("L3", "guard_on_closed_candle", f"Lỗi cập nhật Guard nến {symbol}: {exc}", symbol=symbol)
            self._run_strategy(symbol, snapshot)

    def on_recovered(self, symbol: str, snapshot) -> None:
        """Watchdog-repaired candle. Only candles closed after this process started are traded."""
        lock = self._symbol_locks.setdefault(symbol, threading.Lock())
        with lock:
            open_time = int(snapshot.latest_open_time)
            if self._stopping or open_time <= self.processed_open(symbol):
                return
            self._processed[symbol] = open_time
            if int(snapshot.latest_close_time) < self.started_ms:
                return  # never replay candles that closed before this process existed
            # Evaluate active M2 confirmations & M3 INV_A/TTL on newly closed bar before new L2 dispatch
            try:
                self.guard.on_closed_candle(symbol, snapshot.candles, now_ms=int(snapshot.latest_close_time))
            except Exception as exc:
                self.control.report("L3", "guard_on_closed_candle", f"Lỗi cập nhật Guard nến {symbol}: {exc}", symbol=symbol)
            self._run_strategy(symbol, snapshot)

    def _run_strategy(self, symbol: str, snapshot) -> None:
        """Retain failed L2 evaluation separately from the L1 persisted cursor.

        A calculation that succeeded is never recomputed after a dispatch error:
        the exact original signals are cached for a safe, idempotent retry.
        """
        open_time = int(snapshot.latest_open_time)
        now_ms = int(time.time() * 1000)
        if self._stopping or open_time <= self._l2_last_success.get(symbol, -1):
            return
        if (open_time != expected_closed_open(now_ms)
                or int(snapshot.latest_close_time) < self.started_ms):
            return  # no historical or superseded Entries
        with self._cross_lock:
            self._snapshots[symbol] = snapshot
        try:
            self._run_symbol(symbol, snapshot, open_time, now_ms)
        finally:
            self._run_cross()  # after this coin's own signals were handed to L3

    def _run_symbol(self, symbol: str, snapshot, open_time: int, now_ms: int) -> None:
        previous = self._l2_pending.get(symbol)
        if previous is not None and int(previous.latest_open_time) != open_time:
            self._l2_pending_signals.pop(symbol, None)
        self._l2_pending[symbol] = snapshot
        progress = self._l2_pending_signals.setdefault(symbol, _GroupProgress())

        def handoff(name, signals):
            progress.pending = (name, signals)
            if open_time != expected_closed_open(int(time.time() * 1000)):
                raise RuntimeError("M15 candle expired during calculation")
            if signals and not self._stopping:
                self.l2.dispatch(signals)
            if self._stopping:
                raise CancelledError  # stop iterating groups, including after a partial batch
            progress.completed.add(name)
            progress.event_ids.extend(s.event_id for s in signals)
            progress.pending = None

        try:
            if progress.pending is not None:
                handoff(*progress.pending)
            self.l2.calculate(snapshot, on_group=handoff, completed=progress.completed)
        except Exception as exc:
            if self._stopping:
                return  # abandon this candle without advancing success or scheduling a retry
            self._l2_retry_after[symbol] = now_ms + L2_RETRY_INTERVAL_MS
            version = self.l2.registry.version if self.l2.registry else "registry"
            self.control.report(
                "L2", "strategy_calculate", f"{version} không xử lý được cho {symbol}: {exc}",
                symbol=symbol, details={"latest_open_time": open_time,
                                        "retry_after_ms": self._l2_retry_after[symbol]})
            self.last_run = {"ok": False, "symbol": symbol, "stage": "strategy", "error": str(exc)}
            return
        self._l2_last_success[symbol] = open_time
        self._l2_pending.pop(symbol, None)
        self._l2_pending_signals.pop(symbol, None)
        self._l2_retry_after.pop(symbol, None)
        self.last_run = {"ok": True, "symbol": symbol, "latest_open_time": open_time,
                         "signals": progress.event_ids, "at_ms": int(time.time() * 1000),
                         "execution_enabled": self.settings.execution_enabled}

    def _run_cross(self) -> None:
        """Strategies that read both coins. Neither coin waits: whichever closes the candle last triggers it.

        If the second coin only arrives after the next M15 close, the signal is dropped, like any late entry.
        """
        with self._cross_lock:
            if self._stopping:
                return
            snaps = dict(self._snapshots)
            opens = {int(s.latest_open_time) for s in snaps.values()}
            now_ms = int(time.time() * 1000)
            if len(snaps) < 2 or len(opens) != 1 or now_ms < self._cross_retry_after:
                return
            open_time = opens.pop()
            if open_time <= self._cross_last_open or open_time != expected_closed_open(now_ms):
                return
            try:
                if self._cross_pending is None or self._cross_pending[0] != open_time:
                    self._cross_pending = (open_time, self.l2.calculate_cross(snaps))
                signals = self._cross_pending[1]
                if self._stopping:
                    return
                if signals and open_time == expected_closed_open(int(time.time() * 1000)):
                    self.l2.dispatch(signals)
            except Exception as exc:
                self._cross_retry_after = now_ms + L2_RETRY_INTERVAL_MS
                self.control.report("L2", "cross_calculate", f"Chiến lược dùng nến cả hai coin bị lỗi: {exc}",
                                    symbol="ETH-USDT", details={"latest_open_time": open_time})
                return
            self._cross_last_open = open_time
            self._cross_pending = None

    def retry_pending(self, symbol: str, *, force: bool = False) -> None:
        """Retry L2 without REST; discard old bars when a newer M15 has closed."""
        symbol = str(symbol).upper()
        lock = self._symbol_locks.setdefault(symbol, threading.Lock())
        with lock:
            if self._stopping:
                return
            snapshot = self._l2_pending.get(symbol)
            if snapshot is None:
                self._run_cross()
                return
            now_ms = int(time.time() * 1000)
            open_time = int(snapshot.latest_open_time)
            if open_time != expected_closed_open(now_ms):
                self._l2_pending.pop(symbol, None)
                self._l2_pending_signals.pop(symbol, None)
                self._l2_retry_after.pop(symbol, None)
                self.control.report(
                    "L2", "strategy_retry_expired",
                    f"Bỏ qua tín hiệu quá hạn {symbol} open={open_time}; không đặt lệnh nến cũ",
                    symbol=symbol, details={"latest_open_time": open_time})
                return
            if not force and now_ms < self._l2_retry_after.get(symbol, 0):
                return
            if self._l2_pending_signals[symbol].pending is None:
                try:
                    updated = self.l1.services[symbol].snapshot_from_store(symbol, now_ms)
                    if int(updated.latest_open_time) == open_time:
                        snapshot = updated
                except Exception:
                    pass  # the last validated L1 snapshot remains safe to retry
            # Evaluate active M2 confirmations & M3 INV_A/TTL on newly closed bar before new L2 dispatch
            try:
                self.guard.on_closed_candle(symbol, snapshot.candles, now_ms=int(snapshot.latest_close_time))
            except Exception as exc:
                self.control.report("L3", "guard_on_closed_candle", f"Lỗi cập nhật Guard nến {symbol}: {exc}", symbol=symbol)
            self._run_strategy(symbol, snapshot)

    def on_backfilled(self, symbol: str) -> None:
        """After REST backfill, check historical signals without placing orders."""
        symbol = str(symbol).upper()
        now_ms = int(time.time() * 1000)
        try:
            snapshot = self.l1.services[symbol].snapshot_from_store(symbol, now_ms)
        except Exception as exc:
            log.info("V3_L1_BACKFILL_PREVIEW_WAIT symbol=%s error=%s", symbol, exc)
            return
        # A newly repaired CURRENT bar can still run the live pipeline once.
        if (int(snapshot.latest_open_time) == expected_closed_open(now_ms)
                and int(snapshot.latest_close_time) >= self.started_ms):
            if int(snapshot.latest_open_time) > self.processed_open(symbol):
                self.on_recovered(symbol, snapshot)
            else:
                self.retry_pending(symbol, force=True)
        try:
            signals = self.l2.preview(snapshot)
            self._history_preview[symbol] = {
                "latest_open_time": int(snapshot.latest_open_time),
                "signals": [s.event_id for s in signals],
                "checked_at_ms": int(time.time() * 1000),
                "mode": "read_only",
            }
        except Exception as exc:
            self._history_preview[symbol] = {
                "latest_open_time": int(snapshot.latest_open_time),
                "error": str(exc), "mode": "read_only"}
            log.warning("V3_L1_BACKFILL_PREVIEW_FAILED symbol=%s error=%s", symbol, exc)

    # ---- hourly archive admission (keeps BingX headroom for trading) ---
    def _archive_ready(self) -> bool:
        now_ms = int(time.time() * 1000)
        phase = now_ms % STEP_15M_MS
        if phase < 120_000 or phase > STEP_15M_MS - 120_000:
            return False
        if any(t.is_alive() for t in threading.enumerate() if t.name.startswith("v3-l3-")):
            return False
        try:
            return bool(self.client.guard.archive_ready())
        except Exception:
            return True

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        s = self.settings
        reg = self.l2.registry_view()
        log.info("V3_START execution_enabled=%s websocket_enabled=%s symbols=%s registry=%s count=%s spec_hash=%s",
                 s.execution_enabled, s.websocket_enabled, s.symbols, reg.get("version"), reg.get("count"),
                 reg.get("spec_hash"))
        if self.l2.registry is None:
            self.control.report("L2", "strategy_registry",
                                f"Registry chiến lược không hợp lệ, KHÔNG mở lệnh mới (vị thế cũ vẫn được L4 quản lý): "
                                f"{self.l2.registry_error}", details={"V3_STRATEGY_REGISTRY": s.strategy_registry})
        if not s.discord_enabled or not (s.discord_webhook_btc and s.discord_webhook_eth and s.discord_webhook_error):
            log.warning("V3_DISCORD_CONFIG_INCOMPLETE enabled=%s btc=%s eth=%s error=%s", s.discord_enabled,
                        bool(s.discord_webhook_btc), bool(s.discord_webhook_eth), bool(s.discord_webhook_error))
        else:
            self.alert.notice("Engine V3 khởi động", [
                f"Symbols: {', '.join(s.symbols)}",
                f"Registry: {reg.get('version')} ({reg.get('count')} combo)",
                f"Execution: {'bật' if s.execution_enabled else 'tắt (chỉ tín hiệu)'}",
                f"WebSocket: {'bật' if s.websocket_enabled else 'tắt'}",
            ])
        if s.is_postgres:
            if s.execution_enabled:
                try:
                    self.guard.recover_pending()
                except Exception as exc:
                    self.control.report("L3", "guard_recover_startup", f"Lỗi khôi phục Execution Guard lúc khởi động: {exc}")
                self.guard.limit_lifecycle.start()
            self.hourly.start()
            if s.execution_enabled:
                self.sl_resize_poll.start()
        if s.websocket_enabled:
            threading.Thread(target=self._start_data, name="v3-data-start", daemon=True).start()
        else:
            self.status = "ready_no_websocket"

    def _start_data(self) -> None:
        from .exchange.websocket import BingXKlineStream
        self.status = "checking_candles"
        self.l1.startup_sync()
        # The in-memory cursor starts empty after a restart. Seed it from the persisted
        # latest candle so the watchdog does not raise a false stale alert for a complete DB.
        for symbol in self.settings.symbols:
            try:
                latest = self.candles.stats(symbol, "15m").get("latest_open_time")
            except Exception as exc:
                log.warning("V3_L1_CURSOR_SEED_FAILED symbol=%s error=%s", symbol, exc)
                continue
            if latest:
                self._processed[symbol] = max(self._processed.get(symbol, 0), int(latest))
        with self._stream_lock:
            if self._stopping:  # shutdown during startup_sync
                return
            self.stream = BingXKlineStream(self.settings.symbols, self.on_closed, url=self.settings.bingx_ws_url,
                                           on_event=self._ws_event)
            self.stream.start()
            threading.Thread(target=self.l1.watchdog, args=(self.processed_open, self.on_recovered, self.retry_pending),
                             name="v3-candle-watchdog", daemon=True).start()
            self.status = "websocket_running"

    def _ws_event(self, key, severity, message, **kwargs) -> None:
        if str(severity).upper() in {"ERROR", "CRITICAL"}:
            self.control.report("L1", "websocket", f"{key}: {message}", symbol=kwargs.get("symbol"),
                                details=kwargs.get("details") or {})

    def stop(self) -> None:
        with self._stream_lock:
            self._stopping = True
        self.l1.stop()
        if self.stream is not None:
            self.stream.stop()
        self.guard.limit_lifecycle.stop()
        self.hourly.stop()
        self.sl_resize_poll.stop()
        self.alert.stop()

    # ---- views ---------------------------------------------------------
    def status_view(self) -> dict:
        s = self.settings
        return clean({
            "engine": ENGINE_NAME,
            "runtime": {"status": self.status, "execution_enabled": s.execution_enabled,
                        "websocket_enabled": s.websocket_enabled, "symbols": list(s.symbols),
                        "store": type(self.store).__name__, "candle_backend": self.candles.backend},
            "strategy_registry": self.l2.registry_view(),
            "data_health": self.l1.health,
            "websocket": self.stream.status() if self.stream is not None else None,
            "last_run": self.last_run,
            "l2_last_success": dict(self._l2_last_success),
            "l2_pending": {sym: int(snap.latest_open_time) for sym, snap in self._l2_pending.copy().items()},
            "history_preview": self._history_preview,
            "last_signals": self.l2.last_signals[-20:],
            "last_executions": self.executor.results[-20:],
            "control_recent": self.control.recent[-20:],
            "alerts_recent": self.alert.sent[-20:],
            "hourly_sync": self.hourly.status(),
            "leftover_cleanup": self.leftover.status(),
            "sl_resize": self.sl_resize_poll.status(),
            "execution_guard": self.guard.status(),
            "legacy_v2_trading": False,
        })


def create_app(runtime: Runtime | None = None) -> FastAPI:
    holder: dict = {"rt": runtime}

    def rt() -> Runtime:
        if holder["rt"] is None:
            holder["rt"] = Runtime()
        return holder["rt"]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        r = rt()
        if runtime is None:
            check_startup_schema(r.settings.database_url, r.settings.execution_enabled)
        r.start()
        try:
            yield
        finally:
            r.stop()

    app = FastAPI(title="AutoTrade V3", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/health")
    def health():
        r = rt()
        ok_data = all(v.get("ok") for v in r.l1.health.values()) if r.l1.health else not r.settings.websocket_enabled
        reg = r.l2.registry_view()
        body = {"engine": ENGINE_NAME, "ok": bool(ok_data), "status": r.status,
                "strategy_registry": {"version": reg.get("version"), "count": reg.get("count"),
                                      "spec_hash": reg.get("spec_hash"), "guard_registry_hash": reg.get("guard_registry_hash"),
                                      "guard_mode_counts": reg.get("guard_mode_counts"),
                                      "symbol_counts": reg.get("symbol_counts"),
                                      "exit_policy": reg.get("exit_policy"),
                                      "new6_signal_mode": reg.get("new6_signal_mode"),
                                      "signal_variants": reg.get("signal_variants"), "combos": reg.get("combos"),
                                      "error": reg.get("error")},
                "execution_guard": r.guard.status(),
                "execution_enabled": r.settings.execution_enabled, "data_health": clean(r.l1.health)}
        # Liveness is always 200 so a platform health check never restarts the
        # process between an Entry and its protection; data health is in the body.
        return JSONResponse(body, status_code=200)

    @app.get("/status")
    def status():
        return rt().status_view()

    return app


app = create_app()
