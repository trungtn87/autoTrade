"""PLUS61 step 1: H4 ATR entry filter and per-combo ICT exit geometry."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
import pytest

from autotrade_v3.live.l2_entry_filters import NO_H4_ATR_Q90, allows_entry
from autotrade_v3.live.l2_lab5 import Lab5Engine
from autotrade_v3.live.strategy_registry import REGISTRY_PLUS61_STEP1, load_registry
from autotrade_v3.live.tests.test_v3_registry_exit_end_to_end import _AllCombosStrategy
from autotrade_v3.strategy.plus49 import ExitGeometry
from autotrade_v3.strategy.plus49.models import ExitPolicy
from autotrade_v3.strategy.plus49.runtime import _clamp_exit


def _m15(last_range: float, days: int = 40, end: str = "2026-06-01 23:45") -> pd.DataFrame:
    idx = pd.date_range(end=end, periods=days * 96, freq="15min", tz="UTC")
    rng = np.full(len(idx), 0.004)
    rng[-16:] = last_range  # the last closed H4 bar
    return pd.DataFrame({"open": 3000.0, "high": 3000 * (1 + rng), "low": 3000 * (1 - rng), "close": 3000.0,
                         "volume": 1.0}, index=idx)


def test_h4_atr_filter_blocks_high_volatility_and_allows_without_history() -> None:
    assert not allows_entry(NO_H4_ATR_Q90, _m15(0.05))
    assert allows_entry(NO_H4_ATR_Q90, _m15(0.0001))
    assert allows_entry(NO_H4_ATR_Q90, _m15(0.05, days=5))
    with pytest.raises(ValueError):
        allows_entry("TYPO", _m15(0.05))


def test_h4_atr_filter_ignores_the_forming_h4_bar() -> None:
    frame = _m15(0.0001)
    spike = frame.tail(1).copy()
    spike.index = spike.index + pd.Timedelta(minutes=15)
    spike[["high", "low"]] = [4000.0, 2000.0]
    assert allows_entry(NO_H4_ATR_Q90, pd.concat([frame, spike]))


def test_filter_removes_only_eth_c7() -> None:
    engine = Lab5Engine(load_registry(REGISTRY_PLUS61_STEP1), strategy=_AllCombosStrategy("BUY"))
    engine.tv21_configs, engine.ict_engine = {}, None
    calm = {s.combo for s in engine.calculate("ETH-USDT", {"ETH-USDT": _m15(0.0001, days=125)})}
    wild = {s.combo for s in engine.calculate("ETH-USDT", {"ETH-USDT": _m15(0.05, days=125)})}
    assert calm - wild == {7} and wild < calm


@dataclass(frozen=True)
class _Sig:
    side: str
    entry_price: float
    tp_pct: float
    sl_pct: float
    tp_price: float = 0.0
    sl_price: float = 0.0
    exit_policy: ExitPolicy = ExitPolicy(tp_pct=0.1, sl_pct=0.05, split_legs=False, leg_weights=(1.0,))
    exit_policy_hash: str = ""


@pytest.mark.parametrize("side,d", [("BUY", 1), ("SELL", -1)])
def test_ict_stop_is_clamped_before_the_target(side, d) -> None:
    raw = _Sig(side, 100.0, 0.10, 0.05)
    out = _clamp_exit(raw, ExitGeometry(rr_ratio=2.75, max_sl_pct=0.04))
    assert (out.sl_pct, out.tp_pct) == (pytest.approx(0.04), pytest.approx(0.11))
    assert out.sl_price == pytest.approx(100 * (1 - d * 0.04)) and out.tp_price == pytest.approx(100 * (1 + d * 0.11))
    assert _clamp_exit(_Sig(side, 100.0, 0.004, 0.002), ExitGeometry(min_sl_pct=0.006)).sl_pct == pytest.approx(0.006)
    assert _clamp_exit(raw, ExitGeometry()) is raw


def test_registry_geometry_reaches_the_ict_engine() -> None:
    engine = Lab5Engine(load_registry(REGISTRY_PLUS61_STEP1), strategy=_AllCombosStrategy("BUY"))
    exits = engine.ict_engine.exits
    assert exits[49001] == ExitGeometry(sl_buffer_atr=0.35, min_sl_pct=0.006)
    assert exits[49003] == ExitGeometry(rr_ratio=2.75, max_sl_pct=0.04)
    assert exits[49006] == ExitGeometry()  # waits for breakeven support
