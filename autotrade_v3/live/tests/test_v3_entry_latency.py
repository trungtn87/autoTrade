"""Offline candle delivery, incremental handoff and per-group recovery."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from autotrade_v3.live import app, l2_plus61_new, l2_tv21
from autotrade_v3.live.exchange import websocket
from autotrade_v3.live.l2_lab5 import BTC, ETH, M15_MS
from autotrade_v3.live.l2_strategy import L2Strategy
from autotrade_v3.live.l3_execution import V3Signal
from autotrade_v3.live.strategy_registry import REGISTRY_PLUS63
from autotrade_v3.live.tests import fakes
from autotrade_v3.live.tests.test_v3_l2_pairing_dedupe import FakeCore, _signal, _snapshot
from autotrade_v3.live.tests.test_v3_plus44_live import UTC_MIDNIGHT_MS
from autotrade_v3.live.tests.test_v3_plus61_step2 import _live, _until, synthetic_m15

OPEN = UTC_MIDNIGHT_MS - M15_MS
CLOSE = UTC_MIDNIGHT_MS - 1


@pytest.mark.parametrize("stop_early", [False, True])
def test_socket_orders_each_coin_and_cancels_queued_closes_on_stop(monkeypatch, stop_early):
    blocked, release, peer, idle, done = (threading.Event() for _ in range(5))
    seen, errors = {BTC: [], ETH: []}, []
    messages = iter([(BTC, 0), (BTC, 1), (ETH, 0), (BTC, 2), (ETH, 1)])

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, message):
            pass

        async def recv(self):
            item = next(messages, None)
            if item is None:
                idle.set()
                await asyncio.Event().wait()
            symbol, n = item
            t = OPEN + n * M15_MS
            return json.dumps({"dataType": symbol + "@kline_15m", "K": dict(
                t=t, T=t + M15_MS - 1, o=1, h=2, l=1, c=2, v=3)})

    def deliver(symbol, frame):
        n = (int(frame.iloc[0].open_time) - OPEN) // M15_MS
        seen[symbol].append(n)
        if symbol == BTC and n == 0:
            blocked.set()
            release.wait(5)
        elif symbol == BTC and n == 1:
            raise RuntimeError("callback failed")
        elif symbol == BTC and n == 2:
            done.set()
        elif symbol == ETH and n == 1:
            peer.set()

    monkeypatch.setattr(websocket.websockets, "connect", lambda *a, **kw: Socket())
    monkeypatch.setattr(websocket, "time", SimpleNamespace(time=lambda: (OPEN + 5 * M15_MS) / 1000))
    def record(key, level, message, **kw):
        if level == "ERROR":
            errors.append((key, kw))

    stream = websocket.BingXKlineStream((BTC, ETH), deliver, on_event=record)
    stream.start()
    try:
        assert blocked.wait(2) and peer.wait(2) and idle.wait(2)
        assert seen == {BTC: [0], ETH: [0, 1]}
        if not stop_early:
            release.set()
            assert done.wait(2)
    finally:
        stream.stop()
        release.set()
        stream._workers[BTC].shutdown(wait=True)  # settle the test callback before assertions
    assert not stream._thread.is_alive() and not stream.connected and not stream.reconnects
    if stop_early:
        assert seen[BTC] == [0] and not errors
        return
    assert seen[BTC] == [0, 1, 2]
    assert errors == [("L1.DATA.CANDLE_CALLBACK_FAIL", {"symbol": BTC, "details": {"open_time": OPEN + M15_MS}})]


@pytest.fixture
def pipeline(monkeypatch):
    clock = SimpleNamespace(now=OPEN)
    monkeypatch.setattr(app, "time", SimpleNamespace(time=lambda: clock.now / 1000))
    rt = app.Runtime(fakes.settings(strategy_registry=REGISTRY_PLUS63, discord_enabled=False),
                     client=fakes.FakeBingX(), candle_store=object())
    clock.now = CLOSE + 5000
    snap = _snapshot(BTC, OPEN, 96)
    rt.l1.services[BTC].snapshot_from_store = lambda *a: snap
    rt.l1.ingest = lambda *a: snap
    calls, sent = [], []
    rt.guard.on_closed_candle = lambda *a, **kw: calls.append("guard")
    rt.l2.executor = SimpleNamespace(submit=sent.append)
    lab = rt.l2.lab5
    lab.lab_allowed = {(BTC, 1)}
    lab.strategy = FakeCore()
    lab.new_engine.specs = {k: v for k, v in lab.new_engine.specs.items() if k[1] in (61003, 61004)}
    lab.tv21_configs = {k: v for k, v in lab.tv21_configs.items() if k[1] in (31003, 31004)}

    # Exercise the real resampling, both gates and PRUNE mapping with deterministic hits.
    def new(spec, *args):
        calls.append(spec.combo_id)
        return [l2_plus61_new.NewSignal(CLOSE, "BUY", 100., .02, .01)]

    def tv(bars, cfg, **kw):
        calls.append(cfg.combo_id)
        return [_signal(BTC, OPEN, combo=cfg.combo_id)]

    monkeypatch.setattr(l2_plus61_new, "generate_new_signals", new)
    monkeypatch.setattr(l2_tv21, "generate_tv21_signals_from_htf", tv)
    lab.ict_engine.calculate = lambda *a: calls.append(49001) or [_signal(BTC, OPEN, combo=49001)]
    return rt, snap, calls, sent, clock


ORDER = [61003, 61004, 31003, 31004, 49001, 1]


def test_stop_during_startup_does_not_launch_socket(pipeline, monkeypatch):
    rt, *_ = pipeline
    rt.l1.startup_sync = rt.stop
    rt.candles = SimpleNamespace(stats=lambda *a: {})
    monkeypatch.setattr(websocket.BingXKlineStream, "start", lambda self: pytest.fail("late start"))
    rt._start_data()
    assert rt.stream is None


def test_stop_returns_while_prune_is_blocked_and_prevents_late_dispatch(pipeline):
    rt, snap, _, sent, _ = pipeline
    blocked, release = threading.Event(), threading.Event()
    core = rt.l2.lab5.strategy
    prune = core.generate_signals_for_combos

    def slow(*args, **kw):
        blocked.set()
        release.wait(5)
        return prune(*args, **kw)

    core.generate_signals_for_combos = slow
    rt._snapshots[ETH] = _snapshot(ETH, OPEN)
    rt.l2.calculate_cross = lambda snaps: [_signal(ETH, OPEN, combo=63001)]
    rt.stream = websocket.BingXKlineStream((BTC, ETH), rt.on_closed)
    rt.stream._finalize(BTC, snap.candles.iloc[-1].to_dict())
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert blocked.wait(2)
            assert [s.combo for s in sent] == ORDER[:-1]
            pool.submit(rt.stop).result(timeout=1)
        finally:
            release.set()
            rt.stream._workers[BTC].shutdown(wait=True)
    rt.retry_pending(BTC, force=True)
    rt._run_cross()
    assert [s.combo for s in sent] == ORDER[:-1]
    assert BTC not in rt._l2_last_success and not rt._l2_retry_after


def test_stop_during_batch_prevents_next_submission(pipeline):
    rt, snap, _, sent, _ = pipeline
    rt.store.insert_signal = lambda row: rt.stop()
    rt.on_recovered(BTC, snap)
    assert [s.combo for s in sent] == ORDER[:1]


def test_stop_during_cross_calculation_prevents_dispatch(pipeline):
    rt, snap, _, sent, _ = pipeline
    rt._snapshots = {BTC: snap, ETH: _snapshot(ETH, OPEN)}

    def cross(snaps):
        rt.stop()
        return [_signal(ETH, OPEN, combo=63001)]

    rt.l2.calculate_cross = cross
    rt._run_cross()
    assert not sent


def test_simultaneous_closes_cross_once_after_both_guards_and_retry_handoff(pipeline):
    rt, snap, calls, sent, clock = pipeline
    barrier = threading.Barrier(2, timeout=3)
    rt.guard.on_closed_candle = lambda sym, *a, **kw: calls.append(sym)
    rt.l2.calculate = lambda *a, **kw: barrier.wait()
    cross = _signal(ETH, OPEN, combo=63001)

    def calculate_cross(snaps):
        calls.append({s: x.latest_open_time for s, x in snaps.items()})
        return [cross]

    rt.l2.calculate_cross = calculate_cross
    dispatch = rt.l2.dispatch
    rt.l2.dispatch = lambda batch: 1 / 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(rt.on_recovered, (BTC, ETH), (snap, _snapshot(ETH, OPEN))))
    assert set(rt._l2_last_success) == {BTC, ETH} and not sent
    rt.l2.dispatch = dispatch
    clock.now += app.L2_RETRY_INTERVAL_MS
    rt.retry_pending(BTC)
    rt.retry_pending(ETH)
    assert set(calls[:2]) == {BTC, ETH} and calls[2:] == [{BTC: OPEN, ETH: OPEN}]
    assert sent == [cross]


def test_early_dispatch_matches_flat_calculate_and_preview(pipeline):
    rt, snap, calls, sent, _ = pipeline
    lab = rt.l2.lab5
    expected = lab.calculate(BTC, {BTC: snap.candles}, use_gate=False)
    assert [s.combo for s in expected] == [1, 31003, 31004, 49001, 61003, 61004]
    assert rt.l2.preview(snap) == expected and not sent and not rt.l2._last_calculated_open
    calls.clear()
    prune = lab.strategy.generate_signals_for_combos
    before_prune = []

    def observe(*a, **kw):
        before_prune.extend(sent)
        return prune(*a, **kw)

    lab.strategy.generate_signals_for_combos = observe
    rt.on_closed(BTC, snap.candles.tail(1))
    assert calls == ["guard", *ORDER[:-1]]
    assert [s.combo for s in before_prune] == ORDER[:-1]
    assert [s.combo for s in sent] == ORDER
    assert {s.event_id: s for s in sent} == {s.event_id: s for s in expected}


@pytest.mark.parametrize("fail_at", [61004, 31004, 49001, 1])
def test_group_retry_keeps_prior_dispatch_and_restores_partial_gates(pipeline, monkeypatch, fail_at):
    rt, snap, calls, sent, clock = pipeline
    lab = rt.l2.lab5
    target, method = {61004: (l2_plus61_new, "generate_new_signals"),
                      31004: (l2_tv21, "generate_tv21_signals_from_htf"),
                      49001: (lab.ict_engine, "calculate"),
                      1: (lab.strategy, "generate_signals_for_combos")}[fail_at]
    real = getattr(target, method)

    def flaky(*args, **kw):
        result = real(*args, **kw)
        if fail_at == 1 or calls[-1] == fail_at:
            monkeypatch.setattr(target, method, real)
            raise RuntimeError("transient group failure")
        return result

    monkeypatch.setattr(target, method, flaky)
    rt.on_recovered(BTC, snap)
    done = ORDER[:{61004: 0, 31004: 2, 49001: 4, 1: 5}[fail_at]]
    assert [s.combo for s in sent] == done
    assert BTC in rt._l2_pending and BTC not in rt.l2._last_calculated_open
    clock.now += app.L2_RETRY_INTERVAL_MS
    rt.retry_pending(BTC)
    rt.retry_pending(BTC, force=True)
    rt.on_closed(BTC, snap.candles.tail(1))
    assert [s.combo for s in sent] == ORDER
    assert rt.last_run["signals"] == [s.event_id for s in sent]
    assert rt._l2_last_success == {BTC: OPEN} and not rt._l2_pending
    assert calls[calls.index("guard", 1) + 1:] == ORDER[len(done):-1]
    assert len(lab.strategy.calls) == (2 if fail_at == 1 else 1)


def test_dispatch_error_reuses_exact_batch_and_continues(pipeline):
    rt, snap, calls, sent, clock = pipeline
    dispatch, attempts = rt.l2.dispatch, []

    def flaky(batch):
        attempts.append(batch)
        if len(attempts) == 2:
            dispatch(batch[:1])
            raise RuntimeError("interrupted handoff")
        return dispatch(batch)

    rt.l2.dispatch = flaky
    rt.on_recovered(BTC, snap)
    assert [s.combo for s in sent] == ORDER[:3]
    clock.now += app.L2_RETRY_INTERVAL_MS
    rt.retry_pending(BTC)
    assert attempts[1] is attempts[2]
    assert [s.combo for s in sent] == ORDER
    assert calls == ["guard", *ORDER[:4], "guard", 49001]


def test_no_late_dispatch_when_prune_finishes_after_next_close(pipeline):
    rt, snap, _, sent, clock = pipeline
    core = rt.l2.lab5.strategy
    prune = core.generate_signals_for_combos

    def slow(*a, **kw):
        clock.now += M15_MS
        return prune(*a, **kw)

    core.generate_signals_for_combos = slow
    rt.on_recovered(BTC, snap)
    rt.retry_pending(BTC, force=True)
    assert [s.combo for s in sent] == ORDER[:-1] and not rt._l2_pending


def test_grouped_real_strategies_match_4bbc1d3_calculate():
    # Complete flat output captured from 4bbc1d3 on this synthetic BTC_N8_H6 close.
    close = 1787767199999
    frame = _live(_until(synthetic_m15(BTC), close))
    lab = L2Strategy(None, None, registry=REGISTRY_PLUS63).lab5
    groups = dict(lab.calculate_groups(BTC, {BTC: frame}))
    assert list(groups) == ["PLUS61_NEW", "TV21", "ICT", "PRUNE"]
    assert [s for batch in groups.values() for s in batch] == [V3Signal(
        event_id=f"BTC-USDT|H6|BTC_N8_H6|SELL|{close}", symbol=BTC, combo=61012,
        combo_name="BTC_N8_H6", side="SELL", timeframe="H6", close_time=close,
        entry=pytest.approx(1807.2997144489927, rel=1e-12), tp=pytest.approx(1671.7522358653184, rel=1e-12),
        sl=pytest.approx(1843.4457087379726, rel=1e-12), tp_pct=0.07500000000000001, sl_pct=0.02,
        registry_version="V3_LIVE_63_PLUS63_OPT_V1@1.0.0", signal_variant="PLUS61_NEW",
        spec_hash="776e176ebc0d2cdae093efb405c0a2a97e652f6f37a81371ee57d4a9b279b39d")]
