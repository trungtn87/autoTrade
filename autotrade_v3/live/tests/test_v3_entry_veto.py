"""Tests for the D6 / ETH-C1 NO_SUN entry veto (pure rules + ExecutionGuardLive wiring).

Rules follow _local_d6_c1_nosun/SPEC_D6_C1_NOSUN.md. Parity against the lab SIGNAL_LEDGER is NOT
covered here because that ledger is not present in this checkout.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone

import pandas as pd
import pytest

from autotrade_v3.execution_guard.entry_veto import (
    D6_STRATEGY_KEYS,
    NO_SUN_STRATEGY_KEYS,
    REASON_D6,
    REASON_NO_SUN,
    REASON_PEER_UNAVAILABLE,
    d6_peer_atr,
    evaluate_entry_veto,
    is_sunday_utc_ms,
)
from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.l3_execution import V3Signal
from autotrade_v3.live.strategy_registry import DEFAULT_REGISTRY, load_registry
from autotrade_v3.live.tests.test_v3_guard17_execution_safety import BASE_OPEN_MS, M15_MS, _make_guard_env

N_BARS = 30  # signal index i = N_BARS - 1


def _peer_frame(
    *,
    n: int = N_BARS,
    last_close: float = 99.0,
    base_close: float = 100.0,
    half_range: float = 0.5,
    closes_override: dict[int, float] | None = None,
) -> pd.DataFrame:
    """Peer M15 bars: every bar has TR == 1.0 (high-low == 1.0, closes inside the range).

    Only the last bar's close is changed from the base, so ATR14_prior == 1.0 and
    close[i] - close[i-4] == last_close - base_close.
    """
    closes = [base_close] * n
    closes[n - 1] = last_close
    for idx, val in (closes_override or {}).items():
        closes[idx] = val
    rows = []
    for i in range(n):
        open_ms = BASE_OPEN_MS + i * M15_MS
        c = closes[i]
        rows.append({
            "open_time": open_ms,
            "close_time": open_ms + M15_MS - 1,
            "open": c,
            "high": base_close + half_range,
            "low": base_close - half_range,
            "close": c,
            "volume": 100.0,
        })
    return pd.DataFrame(rows)


def _sig_close_ms(frame: pd.DataFrame, idx: int | None = None) -> int:
    row = frame.iloc[-1 if idx is None else idx]
    return int(row["close_time"])


# --------------------------------------------------------------------------- D6 boundaries


@pytest.mark.parametrize(
    ("symbol", "combo", "peer_move", "side", "expect_block"),
    [
        ("BTC-USDT", 104, -1.0, "BUY", True),    # peer_atr == -1.0 -> block
        ("BTC-USDT", 104, -0.999, "BUY", False),  # just above threshold -> keep
        ("ETH-USDT", 31007, -1.0, "BUY", True),
        ("ETH-USDT", 31030, -1.0, "BUY", True),
        ("BTC-USDT", 104, 1.0, "SELL", True),    # SELL: peer rising by 1 ATR -> block
        ("BTC-USDT", 104, 0.999, "SELL", False),
        ("ETH-USDT", 31022, 1.0, "SELL", True),
        ("BTC-USDT", 104, 1.0, "BUY", False),    # peer rising is favourable for BUY
        ("ETH-USDT", 31008, -1.0, "SELL", False),  # peer falling is favourable for SELL
    ],
)
def test_d6_threshold_and_direction(symbol: str, combo: int, peer_move: float, side: str, expect_block: bool) -> None:
    peer = _peer_frame(last_close=100.0 + peer_move)
    decision = evaluate_entry_veto(
        symbol=symbol, combo_id=combo, side=side, signal_close_ms=_sig_close_ms(peer), peer_bars=peer,
    )
    assert decision is not None
    assert decision.blocked is expect_block
    assert decision.reason == (REASON_D6 if expect_block else None)
    assert decision.peer_atr is not None
    assert decision.strategy_key == f"{symbol}/{combo}"


def test_d6_peer_atr_value_is_exact_ratio() -> None:
    peer = _peer_frame(last_close=99.0)
    value = d6_peer_atr(peer, side="BUY", signal_close_ms=_sig_close_ms(peer))
    assert value == pytest.approx(-1.0)


# --------------------------------------------------------------------------- D6 fail-open


def test_d6_fail_open_when_peer_missing() -> None:
    decision = evaluate_entry_veto(
        symbol="BTC-USDT", combo_id=104, side="BUY", signal_close_ms=1_000, peer_bars=None,
    )
    assert decision is not None
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


def test_d6_fail_open_when_fewer_than_19_bars() -> None:
    peer = _peer_frame(n=18, last_close=99.0)
    decision = evaluate_entry_veto(
        symbol="BTC-USDT", combo_id=104, side="BUY", signal_close_ms=_sig_close_ms(peer), peer_bars=peer,
    )
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


def test_d6_fail_open_on_gap_inside_lookback() -> None:
    peer = _peer_frame(last_close=99.0)
    gapped = peer.drop(index=N_BARS - 10).reset_index(drop=True)
    decision = evaluate_entry_veto(
        symbol="BTC-USDT", combo_id=104, side="BUY", signal_close_ms=_sig_close_ms(gapped), peer_bars=gapped,
    )
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


def test_d6_fail_open_when_signal_close_not_in_peer_frame() -> None:
    peer = _peer_frame(last_close=99.0)
    decision = evaluate_entry_veto(
        symbol="BTC-USDT", combo_id=104, side="BUY",
        signal_close_ms=_sig_close_ms(peer) + 1, peer_bars=peer,
    )
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


def test_d6_fail_open_when_atr_is_zero() -> None:
    flat = _peer_frame(last_close=100.0, half_range=0.0)
    decision = evaluate_entry_veto(
        symbol="ETH-USDT", combo_id=31030, side="SELL", signal_close_ms=_sig_close_ms(flat), peer_bars=flat,
    )
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


def test_d6_fail_open_on_unknown_side() -> None:
    peer = _peer_frame(last_close=99.0)
    decision = evaluate_entry_veto(
        symbol="BTC-USDT", combo_id=104, side="HOLD", signal_close_ms=_sig_close_ms(peer), peer_bars=peer,
    )
    assert decision.blocked is False
    assert decision.reason == REASON_PEER_UNAVAILABLE


# --------------------------------------------------------------------------- NO_SUN


def _ms(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0, ms: int = 0) -> int:
    dt = datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
    return int(dt.timestamp()) * 1000 + ms


def test_no_sun_utc_boundaries() -> None:
    # 2026-01-04 is a Sunday (UTC). Decision ts = signal_close_ms + 1.
    sat_last = _ms(2026, 1, 3, 23, 59, 59, 999)   # Saturday 23:59:59.999 -> keep
    sun_first = _ms(2026, 1, 4, 0, 0, 0, 0)        # Sunday 00:00:00.000 -> block
    sun_last = _ms(2026, 1, 4, 23, 59, 59, 999)    # Sunday 23:59:59.999 -> block
    mon_first = _ms(2026, 1, 5, 0, 0, 0, 0)        # Monday 00:00:00.000 -> keep

    def verdict(decision_ts: int) -> bool:
        d = evaluate_entry_veto(symbol="ETH-USDT", combo_id=1, side="BUY", signal_close_ms=decision_ts - 1)
        assert d is not None
        return d.blocked

    assert verdict(sat_last) is False
    assert verdict(sun_first) is True
    assert verdict(sun_last) is True
    assert verdict(mon_first) is False
    assert is_sunday_utc_ms(sun_first) is True
    decision = evaluate_entry_veto(symbol="ETH-USDT", combo_id=1, side="BUY", signal_close_ms=sun_first - 1)
    assert decision.reason == REASON_NO_SUN


def test_no_sun_ignores_side_and_peer() -> None:
    sunday_sig = _ms(2026, 1, 4, 12, 0, 0, 0) - 1
    for side in ("BUY", "SELL"):
        decision = evaluate_entry_veto(
            symbol="ETH-USDT", combo_id=1, side=side, signal_close_ms=sunday_sig, peer_bars=None,
        )
        assert decision.blocked is True


# --------------------------------------------------------------------------- scope


def test_other_41_combos_are_untouched() -> None:
    reg = load_registry(DEFAULT_REGISTRY)
    covered = D6_STRATEGY_KEYS | NO_SUN_STRATEGY_KEYS
    assert len(covered) == 7  # PR 2a: TV17 (ETH-USDT/31017) removed from D6 to match lab
    assert "ETH-USDT/31017" not in covered
    checked = 0
    for c in reg.combos:
        key = f"{c.symbol}/{int(c.combo_id)}"
        if key in covered:
            continue
        assert evaluate_entry_veto(
            symbol=c.symbol, combo_id=int(c.combo_id), side="BUY",
            signal_close_ms=_ms(2026, 1, 4, 12), peer_bars=_peer_frame(last_close=50.0),
        ) is None, key
        checked += 1
    assert checked == len(reg.combos) - 7


# --------------------------------------------------------------------------- config


def test_entry_veto_mode_defaults_to_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("V3_ENTRY_VETO_MODE", raising=False)
    assert V3Settings().entry_veto_mode == "live"


@pytest.mark.parametrize("mode", ["shadow", "live", " LIVE "])
def test_entry_veto_mode_reads_env(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("V3_ENTRY_VETO_MODE", mode)
    assert V3Settings().entry_veto_mode == mode.strip().lower()


# --------------------------------------------------------------------------- submit() wiring


class _RecordingExecutor:
    def __init__(self) -> None:
        self.calls: list[V3Signal] = []

    def submit(self, sig: V3Signal):
        self.calls.append(sig)
        return None


def _signal(close_ms: int, *, symbol: str = "BTC-USDT", combo: int = 104, side: str = "BUY") -> V3Signal:
    return V3Signal(
        event_id=f"evt-{combo}-{close_ms}", symbol=symbol, combo=combo, combo_name=f"C{combo}",
        side=side, timeframe="1h", close_time=close_ms, entry=100.0, tp=102.0, sl=98.0,
    )


@pytest.mark.parametrize(
    ("mode", "expect_forwarded", "expect_log"),
    [
        ("off", True, False),
        ("shadow", True, True),
        ("live", False, True),
    ],
)
def test_submit_respects_entry_veto_mode(
    mode: str, expect_forwarded: bool, expect_log: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    _s, _reg, _store, _client, _executor, guard, _now = _make_guard_env()
    recorder = _RecordingExecutor()
    guard.executor = recorder
    guard.entry_veto_mode = mode

    peer = _peer_frame(last_close=99.0)  # ETH falls 1 ATR -> D6 veto for BTC-USDT/104 BUY
    guard.update_candles("ETH-USDT", peer)
    sig = _signal(_sig_close_ms(peer))

    with caplog.at_level(logging.WARNING, logger="autotrade_v3.l3_guard"):
        guard.submit(sig)

    assert (len(recorder.calls) == 1) is expect_forwarded
    veto_logs = [r for r in caplog.records if "V3_ENTRY_VETO" in r.getMessage()]
    assert bool(veto_logs) is expect_log
    if expect_log:
        msg = veto_logs[0].getMessage()
        assert "reason=D6_CROSS_ATR" in msg
        assert "strategy_key=BTC-USDT/104" in msg
        assert ("action=BLOCKED" if mode == "live" else "action=WOULD_BLOCK") in msg


def test_submit_passes_non_vetoed_signal_in_live_mode() -> None:
    _s, _reg, _store, _client, _executor, guard, _now = _make_guard_env()
    recorder = _RecordingExecutor()
    guard.executor = recorder
    guard.entry_veto_mode = "live"

    peer = _peer_frame(last_close=99.5)  # -0.5 ATR: above threshold, keep
    guard.update_candles("ETH-USDT", peer)
    guard.submit(_signal(_sig_close_ms(peer)))
    assert len(recorder.calls) == 1


# --------------------------------------------------------------------------- stale peer cache + status


def _guard_with_loader(loader_frames: list[pd.DataFrame | None], mode: str = "live"):
    _s, _reg, _store, _client, _executor, guard, _now = _make_guard_env()
    recorder = _RecordingExecutor()
    guard.executor = recorder
    guard.entry_veto_mode = mode
    guard._sleep = lambda _sec: None
    calls: list[str] = []

    def loader(symbol: str):
        calls.append(symbol)
        idx = min(len(calls) - 1, len(loader_frames) - 1)
        return loader_frames[idx]

    guard.candle_loader = loader
    return guard, recorder, calls


# --------------------------------------------------------------------------- waiting for a late peer candle

FRESH = _peer_frame(last_close=99.0)              # has the signal bar, D6 veto for a BUY
STALE = FRESH.iloc[:-1].reset_index(drop=True)    # the just-closed bar has not arrived yet
CLOSE_MS = _sig_close_ms(FRESH)


def _late_guard(loader_frames, *, since_close_ms: int = 1_000, mode: str = "live"):
    """Guard whose clock starts just after the signal candle and only moves when it sleeps."""
    guard, recorder, calls = _guard_with_loader(loader_frames, mode)
    guard.enabled = False                           # every signal straight to the recorder, veto still applies
    clock = [CLOSE_MS + since_close_ms]
    release = threading.Event()

    def sleep(sec: float) -> None:
        assert release.wait(5)
        clock[0] += int(sec * 1000)

    guard.clock_ms, guard._sleep = lambda: clock[0], sleep
    guard.update_candles("BTC-USDT", STALE)
    return guard, recorder, clock, release, calls


def _eth_signal(combo: int = 31007) -> V3Signal:
    return _signal(CLOSE_MS, symbol="ETH-USDT", combo=combo)


@pytest.mark.parametrize(("peer", "orders"), [(FRESH, 0), (_peer_frame(last_close=99.5), 1)])
def test_late_peer_candle_is_waited_for_in_the_background_then_the_rule_applies(peer, orders) -> None:
    guard, recorder, clock, release, _calls = _late_guard([STALE, STALE, STALE, peer])
    waiting = guard.submit(_eth_signal())
    assert waiting is not None and waiting.is_alive() and waiting.name.startswith("v3-l3-")
    assert recorder.calls == []                     # submit returned at once; nothing decided yet

    release.set()
    waiting.join(5)
    assert len(recorder.calls) == orders
    st = guard.status()["entry_veto"]
    assert (st["blocked_d6"], st["peer_unavailable"]) == (1 - orders, 0)
    assert clock[0] < CLOSE_MS + 90_000


def test_peer_candle_that_never_comes_fails_open_after_the_time_limit() -> None:
    guard, recorder, clock, release, _calls = _late_guard([STALE])
    release.set()
    guard.submit(_eth_signal()).join(5)
    assert len(recorder.calls) == 1
    assert guard.status()["entry_veto"]["peer_unavailable"] == 1
    assert CLOSE_MS + 90_000 <= clock[0] < CLOSE_MS + 100_000


def test_a_signal_that_is_already_old_does_not_wait() -> None:
    guard, recorder, _clock, _release, _calls = _late_guard([STALE], since_close_ms=120_000)
    assert guard.submit(_eth_signal()) is None
    assert len(recorder.calls) == 1


def test_other_strategies_are_not_delayed_while_one_waits() -> None:
    guard, recorder, _clock, release, _calls = _late_guard([STALE])
    waiting = guard.submit(_eth_signal())
    guard.submit(_eth_signal(combo=103))            # no D6 rule
    assert [s.combo for s in recorder.calls] == [103]
    release.set()
    waiting.join(5)
    assert [s.combo for s in recorder.calls] == [103, 31007]


def test_veto_off_never_waits() -> None:
    guard, recorder, _clock, _release, calls = _late_guard([STALE], mode="off")
    assert guard.submit(_eth_signal()) is None
    assert len(recorder.calls) == 1 and calls == []


def test_fresh_peer_cache_does_not_call_loader() -> None:
    fresh = _peer_frame(last_close=99.5)
    guard, recorder, calls = _guard_with_loader([fresh])
    guard.update_candles("ETH-USDT", fresh)
    guard.submit(_signal(_sig_close_ms(fresh)))
    assert calls == []
    assert len(recorder.calls) == 1


def test_status_exposes_entry_veto_counters_and_control_events() -> None:
    peer = _peer_frame(last_close=99.0)
    guard, recorder, _calls = _guard_with_loader([peer], mode="shadow")
    guard.update_candles("ETH-USDT", peer)
    guard.submit(_signal(_sig_close_ms(peer)))  # shadow: WOULD_BLOCK, still forwarded
    assert len(recorder.calls) == 1

    st = guard.status()["entry_veto"]
    assert st == {"mode": "shadow", "blocked_d6": 0, "blocked_no_sun": 0, "would_block": 1, "peer_unavailable": 0}
    events = [r for r in guard.control.recent if r["step"] == "entry_veto"]
    assert events and events[-1]["error_code"] == REASON_D6
    assert events[-1]["details"]["action"] == "WOULD_BLOCK"


def test_no_sun_block_counts_and_control_event() -> None:
    _s, _reg, _store, _client, _executor, guard, _now = _make_guard_env()
    recorder = _RecordingExecutor()
    guard.executor = recorder
    guard.entry_veto_mode = "live"
    sunday_sig = _ms(2026, 1, 4, 12) - 1
    guard.submit(_signal(sunday_sig, symbol="ETH-USDT", combo=1))
    assert recorder.calls == []
    st = guard.status()["entry_veto"]
    assert st["blocked_no_sun"] == 1 and st["mode"] == "live"
    assert any(r["error_code"] == REASON_NO_SUN for r in guard.control.recent)


def test_engine_status_endpoint_includes_entry_veto() -> None:
    import os
    if any(os.getenv(k) for k in ("DATABASE_URL", "BINGX_API_KEY")):
        pytest.skip("offline only")
    from fastapi.testclient import TestClient
    from autotrade_v3.live.app import Runtime, create_app
    from autotrade_v3.live.tests import fakes

    rt = Runtime(settings=fakes.settings(bingx_api_key="", bingx_api_secret=""), client=fakes.FakeBingX())
    with TestClient(create_app(rt)) as c:
        ev = c.get("/status").json()["execution_guard"]["entry_veto"]
    assert set(ev) == {"mode", "blocked_d6", "blocked_no_sun", "would_block", "peer_unavailable"}
    assert ev["mode"] in ("off", "shadow", "live")
