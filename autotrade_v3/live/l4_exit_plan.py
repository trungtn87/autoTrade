"""PLUS61 breakeven and time-stop: decision logic and a read-only observer.

``ExitTracker`` is the whole rule set and has no I/O. ``ExitPlanObserver`` feeds it open V3
executions and live prices and only LOGS what it would do. It holds no exchange client, so it
cannot place, amend or cancel an order. Sending those orders is a separate, later change.

Lab rule (``simulate_leg_fast``): once price moves ``be_trigger`` in favour, SL goes to
entry +/- ``be_offset_pct``; the position is closed at market ``max_hold_min`` after entry.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("autotrade_v3.l4.exit_plan")
MODES = {"off", "shadow"}
M15_MS = 900_000
LOOKBACK_DAYS = 8  # longer than the longest time-stop (7 days)
_PLANS_FILE = Path(__file__).with_name("registries") / "PLUS61_EXIT_PLANS.json"


@dataclass(frozen=True)
class ExitPlan:
    be_trigger_pct: float | None = None   # move in favour, fraction of the fill price
    be_trigger_r: float | None = None     # same, as a multiple of the initial SL distance
    be_offset_pct: float = 0.0012
    max_hold_min: int | None = None

    def __post_init__(self) -> None:
        if self.be_trigger_pct is not None and self.be_trigger_r is not None:
            raise ValueError("only one breakeven trigger is allowed")
        if not any((self.be_trigger_pct, self.be_trigger_r, self.max_hold_min)):
            raise ValueError("exit plan without any rule")


def load_exit_plans(path: Path = _PLANS_FILE) -> dict[tuple[str, int], ExitPlan]:
    plans: dict[tuple[str, int], ExitPlan] = {}
    for raw in json.loads(path.read_text(encoding="utf-8"))["plans"]:
        key = (str(raw["symbol"]), int(raw["combo_id"]))
        if key in plans:
            raise ValueError(f"duplicate exit plan {key}")
        plans[key] = ExitPlan(**{k: v for k, v in raw.items() if k not in ("symbol", "combo_id", "display_id")})
    return plans


@dataclass
class ExitTracker:
    """State of one filled entry. Each action is returned exactly once."""

    plan: ExitPlan
    side: str
    entry: float
    sl: float
    filled_ms: int
    be_done: bool = False
    time_done: bool = False

    def __post_init__(self) -> None:
        self.side = self.side.upper()
        if self.side not in {"BUY", "SELL"} or self.entry <= 0 or self.sl <= 0:
            raise ValueError("invalid execution for an exit plan")

    @property
    def _d(self) -> int:
        return 1 if self.side == "BUY" else -1

    @property
    def trigger_price(self) -> float | None:
        if self.plan.be_trigger_pct is not None:
            return self.entry * (1 + self._d * self.plan.be_trigger_pct)
        if self.plan.be_trigger_r is not None:
            return self.entry + self._d * self.plan.be_trigger_r * abs(self.entry - self.sl)
        return None

    @property
    def be_price(self) -> float:
        return self.entry * (1 + self._d * self.plan.be_offset_pct)

    @property
    def deadline_ms(self) -> int | None:
        return None if self.plan.max_hold_min is None else self.filled_ms + self.plan.max_hold_min * 60_000

    def update(self, *, high: float, low: float, now_ms: int) -> list[tuple[str, float | None]]:
        """Feed the price range seen since the previous call."""
        actions: list[tuple[str, float | None]] = []
        trigger = self.trigger_price
        if not self.be_done and trigger is not None and (high >= trigger if self._d > 0 else low <= trigger):
            self.be_done = True
            better = self.be_price > self.sl if self._d > 0 else self.be_price < self.sl
            if better:  # a stop is only ever tightened
                actions.append(("MOVE_SL", self.be_price))
        if not self.time_done and self.deadline_ms is not None and now_ms >= self.deadline_ms:
            self.time_done = True
            actions.append(("CLOSE_TIME", None))
        return actions


class PriceRange:
    """Range traded since the previous tick, from the forming M15 candle of the WebSocket."""

    def __init__(self) -> None:
        self._last: dict[str, dict] = {}

    def advance(self, symbol: str, candle: dict | None) -> tuple[float, float] | None:
        if not candle:
            return None
        prev, self._last[symbol] = self._last.get(symbol), dict(candle)
        close = float(candle["close"])
        high, low = float(candle["high"]), float(candle["low"])
        if prev is None:
            return close, close  # the candle's range may predate our entry
        if int(candle["open_time"]) != int(prev["open_time"]):
            return high, low
        return (high if high > float(prev["high"]) else close, low if low < float(prev["low"]) else close)


class ExitPlanObserver:
    """Log-only runner. Reads executions, stored candles and WebSocket prices."""

    def __init__(self, store, candles, *, mode: str, forming_candle, interval_sec: float = 5.0,
                 refresh_sec: float = 30.0, now_ms=None, plans=None) -> None:
        self.store, self.candles = store, candles
        self.mode = mode if mode in MODES else "off"
        self.forming_candle = forming_candle  # symbol -> current M15 candle dict or None
        self.interval_sec, self.refresh_sec = interval_sec, refresh_sec
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.plans = load_exit_plans() if plans is None else plans
        self.trackers: dict[str, tuple[str, str, ExitTracker]] = {}
        self.events: deque[dict] = deque(maxlen=50)
        self.last_error: str | None = None
        self._logged: set[tuple[str, str]] = set()
        self._range = PriceRange()
        self._next_refresh = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- one step -------------------------------------------------------
    def step(self) -> None:
        now = self._now_ms()
        if now >= self._next_refresh:
            self._refresh(now)
            self._next_refresh = now + int(self.refresh_sec * 1000)
        ranges = {sym: self._range.advance(sym, self.forming_candle(sym)) for sym in {k[0] for k in self.plans}}
        for event_id, (symbol, combo, tracker) in list(self.trackers.items()):
            seen = ranges.get(symbol)
            if seen is not None:
                self._record(event_id, symbol, combo, tracker,
                             tracker.update(high=seen[0], low=seen[1], now_ms=now), now, "websocket")

    def _refresh(self, now: int) -> None:
        rows = self.store.executions_for_cleanup(datetime.fromtimestamp(now / 1000, timezone.utc)
                                                 - timedelta(days=LOOKBACK_DAYS))
        still_open: set[str] = set()
        for ex in rows:
            combo_id = ((ex.get("raw_entry") or {}).get("strategy") or {}).get("combo_id")
            symbol = str(ex.get("symbol"))
            plan = self.plans.get((symbol, int(combo_id))) if combo_id is not None else None
            if plan is None or not ex.get("filled_at"):
                continue
            event_id = str(ex["event_id"])
            still_open.add(event_id)
            if event_id in self.trackers:
                continue
            filled = ex["filled_at"]
            filled = datetime.fromisoformat(filled) if isinstance(filled, str) else filled
            tracker = ExitTracker(plan, str(ex["side"]), float(ex["avg_price"]), float(ex["sl_price"]),
                                  int(filled.timestamp() * 1000))
            self.trackers[event_id] = (symbol, str(ex.get("combo")), tracker)
            self._replay(event_id, symbol, str(ex.get("combo")), tracker, now)
        for event_id in set(self.trackers) - still_open:
            del self.trackers[event_id]

    def _replay(self, event_id: str, symbol: str, combo: str, tracker: ExitTracker, now: int) -> None:
        """After a restart: whole M15 candles opened after the fill. The entry candle is skipped
        because its range may predate the fill."""
        limit = min(LOOKBACK_DAYS * 96, max(0, (now - tracker.filled_ms) // M15_MS) + 1)
        frame = self.candles.load(symbol, "15m", limit=int(limit))
        if frame is None or frame.empty:
            return
        frame = frame[frame["open_time"].astype("int64") >= tracker.filled_ms]
        for row in frame.itertuples():
            at = min(now, int(row.open_time) + M15_MS)
            self._record(event_id, symbol, combo, tracker,
                         tracker.update(high=float(row.high), low=float(row.low), now_ms=at), at, "m15_replay")

    def _record(self, event_id, symbol, combo, tracker, actions, at_ms, source) -> None:
        for kind, price in actions:
            if (event_id, kind) in self._logged:
                continue
            self._logged.add((event_id, kind))
            event = {"event_id": event_id, "symbol": symbol, "combo": combo, "action": kind, "at_ms": int(at_ms),
                     "entry": tracker.entry, "old_sl": tracker.sl, "new_sl": price, "source": source, "mode": self.mode}
            self.events.append(event)
            text = (f"SHADOW: {combo} sẽ dời SL {tracker.sl} về {price:.2f}" if kind == "MOVE_SL"
                    else f"SHADOW: {combo} sẽ đóng vì hết thời gian giữ") + "; không gửi lệnh"
            log.info("V3_EXIT_PLAN_SHADOW %s", event)
            try:
                self.store.insert_control_log({"layer": "L4", "symbol": symbol, "event_id": event_id,
                                               "step": "exit_plan_shadow", "message": text, "details": event,
                                               "discord_status": "disabled"})
            except Exception as exc:
                self.last_error = f"control_log: {type(exc).__name__}"

    # ---- thread ---------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.wait(self.interval_sec):
            try:
                self.step()
                self.last_error = None
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                log.exception("V3_EXIT_PLAN_STEP_FAILED")

    def start(self) -> None:
        if self.mode == "off" or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="v3-exit-plan", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        return {"mode": self.mode, "running": bool(self._thread and self._thread.is_alive()),
                "plans": len(self.plans), "last_error": self.last_error, "events": list(self.events),
                "tracking": [{"event_id": e, "combo": c, "breakeven_reached": t.be_done, "trigger": t.trigger_price,
                              "deadline_ms": t.deadline_ms} for e, (_, c, t) in list(self.trackers.items())]}
