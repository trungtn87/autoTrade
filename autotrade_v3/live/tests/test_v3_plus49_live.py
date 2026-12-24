from __future__ import annotations

from types import SimpleNamespace
import threading

import numpy as np
import pandas as pd
import pytest

from autotrade_v3.l2_core import hard_tp_sl
from autotrade_v3.live.l2_plus49_ict import Plus49ICTEngine
from autotrade_v3.strategy.plus49 import ExitGeometry
from autotrade_v3.live.l2_strategy import L2Strategy
from autotrade_v3.live.l3_execution import V3Signal, protection_prices
from autotrade_v3.live.strategy_registry import (
    DEFAULT_REGISTRY,
    REGISTRY_PLUS43_GUARD17,
    REGISTRY_PLUS49_GUARD17,
    load_registry,
)
from autotrade_v3.strategy.plus49.runtime import generate_plus49_ict_signals
from autotrade_v3.strategy.plus49.models import ExitPolicy as Plus49ExitPolicy
from autotrade_v3.strategy_core.api import ExitPolicy as ResearchExitPolicy


def _frame(size: int = 3400) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=size, freq="15min", tz="UTC")
    close = 100.0 + np.linspace(0.0, 10.0, size)
    return pd.DataFrame(
        {"open": close, "high": close + 1.0, "low": close - 1.0, "close": close, "volume": 10.0},
        index=index,
    )


def _signal(side: str = "BUY", close_time: int = 1, *, sl: float = 95.0) -> V3Signal:
    return V3Signal(
        event_id=f"event-{side}-{close_time}", symbol="BTC-USDT", combo=49001,
        combo_name="PLUS49_BTC_HY08_PO3_ADX_REGIME", side=side, timeframe="M15",
        close_time=close_time, entry=100.0, tp=110.0, sl=sl, tp_pct=0.1, sl_pct=0.05,
        registry_version=REGISTRY_PLUS49_GUARD17, signal_variant="PLUS49_ICT",
        exit_mode="STRUCTURE_FIXED_RR", rr_ratio=2.0,
    )


def test_plus49_registry_composes_unchanged_parent_and_six_m0() -> None:
    assert DEFAULT_REGISTRY == "V3_LIVE_49_PLUS61_STEP1_V1"
    parent = load_registry(REGISTRY_PLUS43_GUARD17)
    plus49 = load_registry(REGISTRY_PLUS49_GUARD17)
    assert len(parent.combos) == 43
    assert len(plus49.combos) == 49
    assert [c.spec_hash for c in plus49.combos[:43]] == [c.spec_hash for c in parent.combos]
    assert plus49.summary()["symbol_counts"] == {"BTC-USDT": 21, "ETH-USDT": 28}
    assert plus49.summary()["guard_mode_counts"] == {"M0": 32, "M1": 4, "M2": 6, "M3": 7}
    additions = [c for c in plus49.combos if c.signal_variant == "PLUS49_ICT"]
    assert [c.combo_id for c in additions] == [49001, 49002, 49003, 49004, 49005, 49006]
    assert all(c.guard_mode == "M0" and c.exit_mode == "STRUCTURE_FIXED_RR" for c in additions)


def test_production_exit_policy_contract_matches_research_hash() -> None:
    kwargs = {"tp_pct": 0.02, "sl_pct": 0.01, "split_legs": False, "leg_weights": (1.0,)}
    assert Plus49ExitPolicy(**kwargs).get_policy_hash() == ResearchExitPolicy(**kwargs).get_policy_hash()


def test_l2_uses_direct_latest_closed_m15_and_stable_identity(monkeypatch) -> None:
    registry = load_registry(REGISTRY_PLUS49_GUARD17)
    additions = [c for c in registry.combos if c.signal_variant == "PLUS49_ICT"]
    engine = Plus49ICTEngine(additions, registry.version)
    seen: dict = {}

    def fake_generate(data, **kwargs):
        seen.update(data=data, kwargs=kwargs)
        latest = data["BTC-USDT"].index[-1]
        close_ms = int(latest.value // 1_000_000) + 900_000 - 1
        return [SimpleNamespace(
            symbol="BTC-USDT", combo_id=49001, side="BUY", signal_close_ms=close_ms,
            entry_price=100.0, tp_price=110.0, sl_price=95.0, tp_pct=0.1, sl_pct=0.05,
        )]

    monkeypatch.setattr("autotrade_v3.live.l2_plus49_ict.generate_plus49_ict_signals", fake_generate)
    first = engine.calculate("BTC-USDT", _frame(3500))
    second = Plus49ICTEngine(additions, registry.version).calculate("BTC-USDT", _frame(3500))
    assert first == second
    assert len(first) == 1 and first[0].combo == 49001
    assert first[0].combo_name == "PLUS49_BTC_HY08_PO3_ADX_REGIME"
    assert first[0].event_id.endswith(f"|{first[0].close_time}")
    assert len(seen["data"]["BTC-USDT"]) == 3400
    assert seen["kwargs"] == {
        "only_latest_closed": True, "rolling_window_bars": 3400,
        "exits": {cid: ExitGeometry() for cid in range(49001, 49007)},  # V1 registry = frozen geometry
    }
    assert engine.calculate("ETH-USDT", {"open": []} if False else pd.DataFrame()) == []


def test_direct_m15_gap_fails_closed() -> None:
    frame = _frame(300).drop(_frame(300).index[100])
    with pytest.raises(ValueError, match="gap or non-M15 cadence"):
        generate_plus49_ict_signals({"BTC-USDT": frame}, only_latest_closed=True)


def test_structure_stop_is_not_shifted_and_rr2_uses_actual_fill() -> None:
    buy = _signal("BUY", sl=95.0)
    assert protection_prices(buy, 101.0, buy.case()) == (113.0, 95.0)
    sell = _signal("SELL", sl=105.0)
    assert protection_prices(sell, 99.0, sell.case()) == (87.0, 105.0)
    with pytest.raises(ValueError, match="not protective"):
        protection_prices(_signal("BUY", sl=102.0), 101.0, buy.case())


def test_existing_fixed_percentage_geometry_is_unchanged() -> None:
    sig = _signal()
    sig = V3Signal(**{**sig.__dict__, "exit_mode": "FIXED_TP_SL", "rr_ratio": None})
    cfg = {"tp_pct": 0.02, "sl_pct": 0.008}
    assert protection_prices(sig, 100.0, cfg) == hard_tp_sl(100.0, 1, cfg)


def test_same_combo_signals_keep_independent_event_identity() -> None:
    signals = [_signal("BUY", 1), _signal("BUY", 2), _signal("SELL", 2, sl=105.0)]
    assert len({signal.event_id for signal in signals}) == 3


def test_same_combo_different_candles_dispatch_independently() -> None:
    submitted: list[str] = []
    stored: list[str] = []
    l2 = object.__new__(L2Strategy)
    l2._dispatch_lock = threading.Lock()
    l2._last_dispatched_by_combo = {}
    l2.executor = SimpleNamespace(submit=lambda signal: submitted.append(signal.event_id))
    l2.store = SimpleNamespace(insert_signal=lambda row: stored.append(row["event_id"]))
    l2.control = SimpleNamespace(report=lambda *args, **kwargs: None)
    l2.alert = None
    l2.last_signals = []
    signals = [_signal("BUY", 1), _signal("BUY", 2)]
    l2.dispatch(signals)
    assert submitted == [signal.event_id for signal in signals]
    assert stored == submitted
