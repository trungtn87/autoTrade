"""PLUS61 breakeven / time-stop: rules, log-only observer, and restart behaviour."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.l4_exit_plan import ExitPlan, ExitPlanObserver, ExitTracker, M15_MS, PriceRange, load_exit_plans
from autotrade_v3.live.store import MemoryStore

T0 = 1_798_000_200_000 // M15_MS * M15_MS
LAB_CSV = Path(__file__).parent / "fixtures" / "lab_plus61_semantics.csv"


def _tracker(side="BUY", sl=99.0, **plan):
    return ExitTracker(ExitPlan(**(plan or {"be_trigger_pct": 0.02})), side, 100.0, sl, T0)


def test_plans_equal_the_lab_table() -> None:
    plans = load_exit_plans()
    seen = set()
    for r in csv.DictReader(LAB_CSV.open(encoding="utf-8")):
        if int(r["combo_id"]) > 60_000 or not (r["be_trigger_ratio"] or r["max_bars_held"]):
            continue
        p = plans[(r["symbol"], int(r["combo_id"]))]
        seen.add((r["symbol"], int(r["combo_id"])))
        assert p.max_hold_min == (int(float(r["max_bars_held"])) if r["max_bars_held"] else None)
        if r["exit_mode"].startswith("STRUCTURE"):
            assert p.be_trigger_r == float(r["be_trigger_ratio"])
        elif r["be_trigger_ratio"]:
            assert p.be_trigger_pct == pytest.approx(float(r["tp_pct"]) * float(r["be_trigger_ratio"]))
            assert p.be_offset_pct == float(r["be_offset_pct"])
    assert seen == set(plans) and len(plans) == 14


@pytest.mark.parametrize("side,sl,before,at,expected", [
    ("BUY", 99.0, (101.99, 99.5), (102.0, 101.0), 100.12), ("SELL", 101.0, (100.5, 98.01), (99.0, 98.0), 99.88)])
def test_breakeven_fires_once_at_the_trigger(side, sl, before, at, expected) -> None:
    t = _tracker(side, sl)
    assert t.update(high=before[0], low=before[1], now_ms=T0) == []
    assert t.update(high=at[0], low=at[1], now_ms=T0) == [("MOVE_SL", pytest.approx(expected))]
    assert t.update(high=at[0], low=at[1], now_ms=T0) == []


def test_breakeven_in_r_uses_the_initial_stop_and_never_loosens() -> None:
    t = _tracker(sl=96.0, be_trigger_r=1.0)
    assert t.update(high=103.9, low=100, now_ms=T0) == []
    assert t.update(high=104.0, low=100, now_ms=T0)[0][0] == "MOVE_SL"
    assert _tracker(sl=100.5).update(high=103, low=100, now_ms=T0) == []


def test_time_stop_fires_once_at_the_deadline() -> None:
    t = _tracker(max_hold_min=2880)
    end = T0 + 2880 * 60_000
    assert t.update(high=100, low=100, now_ms=end - 1) == []
    assert t.update(high=100, low=100, now_ms=end) == [("CLOSE_TIME", None)]
    assert t.update(high=100, low=100, now_ms=end + 1) == []


def test_price_range_ignores_extremes_from_before_it_started_watching() -> None:
    r = PriceRange()
    c = {"open_time": T0, "high": 110.0, "low": 90.0, "close": 100.0}
    assert r.advance("X", None) is None
    assert r.advance("X", c) == (100.0, 100.0)
    assert r.advance("X", {**c, "close": 101.0}) == (101.0, 101.0)
    assert r.advance("X", {**c, "high": 111.0}) == (111.0, 100.0)
    assert r.advance("X", {"open_time": T0 + M15_MS, "high": 105.0, "low": 95.0, "close": 100.0}) == (105.0, 95.0)


class _Candles:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def load(self, symbol, timeframe, limit=None):
        return pd.DataFrame(self.rows, columns=["open_time", "high", "low"]).tail(limit)


def _observer(candles=None, now=T0 + 60_000, stage="protected"):
    store, clock, price = MemoryStore(), [now], {}
    store.executions["E1"] = {
        "id": 1, "event_id": "E1", "symbol": "BTC-USDT", "combo": "C1", "side": "BUY", "entry_order_id": "1",
        "executed_qty": "0.002", "avg_price": 100.0, "sl_price": 99.2, "stage": stage,
        "filled_at": datetime.fromtimestamp(T0 / 1000, timezone.utc), "raw_entry": {"strategy": {"combo_id": 1}}}
    obs = ExitPlanObserver(store, candles or _Candles(), mode="shadow", forming_candle=price.get, now_ms=lambda: clock[0])
    return obs, store, clock, price


def test_observer_logs_once_and_leaves_the_execution_untouched() -> None:
    obs, store, clock, price = _observer()
    before = dict(store.executions["E1"])
    price["BTC-USDT"] = {"open_time": T0, "high": 100.5, "low": 99.5, "close": 100.0}
    obs.step()
    price["BTC-USDT"] = {"open_time": T0, "high": 101.6, "low": 99.5, "close": 101.0}
    for _ in range(3):
        clock[0] += 40_000
        obs.step()
    assert [e["action"] for e in obs.events] == ["MOVE_SL"]
    assert [r["step"] for r in store.control_logs] == ["exit_plan_shadow"]
    assert store.control_logs[0]["discord_status"] == "disabled"
    assert store.executions["E1"] == before
    assert obs.status()["tracking"][0]["breakeven_reached"] is True


def test_restart_replays_only_candles_opened_after_the_fill() -> None:
    entry_bar_spike = [(T0 - M15_MS, 109.0, 99.5), (T0, 100.4, 99.6)]
    obs, *_ = _observer(_Candles(entry_bar_spike), now=T0 + M15_MS)
    obs.step()
    assert not obs.events
    obs, *_ = _observer(_Candles(entry_bar_spike + [(T0 + M15_MS, 101.6, 100.0)]), now=T0 + 2 * M15_MS)
    obs.step()
    assert [(e["action"], e["source"]) for e in obs.events] == [("MOVE_SL", "m15_replay")]


def test_closed_execution_stops_being_tracked() -> None:
    obs, store, clock, _ = _observer()
    obs.step()
    assert obs.trackers
    store.executions["E1"]["raw_protection"] = {"cleanup": {"status": "done"}}
    clock[0] += 60_000
    obs.step()
    assert not obs.trackers


def test_mode_defaults_to_shadow_and_live_is_not_available(monkeypatch) -> None:
    monkeypatch.delenv("V3_EXIT_PLAN_MODE", raising=False)
    assert V3Settings().exit_plan_mode == "shadow"
    obs = ExitPlanObserver(MemoryStore(), _Candles(), mode="live", forming_candle=lambda s: None)
    assert obs.mode == "off"
    obs.start()
    assert obs.status()["running"] is False
