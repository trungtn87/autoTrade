"""PLUS61 new strategies (nine in step 2, all twelve in the final registry) with fixed per-signal TP/SL.

``fixtures/lab_plus61_new_signals.json`` holds [close_ms, side, tp_pct, sl_pct] produced by the lab code
(v3_lab 330602e, including its P3 exit caps) on the candles built by ``synthetic_m15``.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from autotrade_v3.execution_guard import get_timeframe_guard_spec
from autotrade_v3.live.l2_plus61_new import Plus61NewEngine, generate_new_signals
from autotrade_v3.live.strategy_registry import REGISTRY_PLUS61_FINAL, REGISTRY_PLUS61_STEP1, REGISTRY_PLUS61_STEP2, load_registry
from autotrade_v3.live.tests.fakes import PRICE, build

FIXTURES = Path(__file__).parent / "fixtures"
EXPECTED = json.loads((FIXTURES / "lab_plus61_new_signals.json").read_text(encoding="utf-8"))
STEP2 = load_registry(REGISTRY_PLUS61_STEP2)
REG = load_registry(REGISTRY_PLUS61_FINAL)
NEW = [c for c in REG.combos if c.signal_variant == "PLUS61_NEW"]


def synthetic_m15(symbol, bars=24_000):
    """Deterministic candles with calm and violent regimes, so every strategy family fires."""
    rng = np.random.RandomState(61 if symbol.startswith("BTC") else 62)
    hours = bars // 4
    regime = np.repeat(np.exp(rng.normal(0.0, 0.8, hours // 24 + 1)), 96)[:bars]
    step = rng.standard_t(4, bars) * 0.0016 * regime
    burst = rng.rand(bars) < 0.01
    step[burst] *= 6.0
    close = 2_000.0 * np.exp(np.cumsum(step - step.mean()))
    open_ = np.r_[2_000.0, close[:-1]]
    wick = np.abs(rng.normal(0.0, 0.0012, (2, bars))) * regime * np.where(rng.rand(bars) < 0.04, 7.0, 1.0)
    volume = np.exp(rng.normal(0.0, 0.35, bars)) * (1.0 + 400.0 * np.abs(step))
    idx = pd.date_range("2026-01-01", periods=bars, freq="15min", tz="UTC").as_unit("ns")
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * (1 + wick[0]),
                         "low": np.minimum(open_, close) * (1 - wick[1]), "close": close, "volume": volume}, index=idx)


def _live(frame: pd.DataFrame) -> pd.DataFrame:
    """Candle table as the store returns it."""
    return frame.reset_index(drop=True).assign(open_time=frame.index.as_unit("ms").asi8)


def _until(frame: pd.DataFrame, close_ms: int) -> pd.DataFrame:
    return frame[frame.index <= pd.Timestamp(close_ms + 1 - 900_000, unit="ms", tz="UTC")]


def test_step2_adds_exactly_the_nine_lab_strategies() -> None:
    lab = {(r["symbol"], int(r["combo_id"])): r
           for r in csv.DictReader((FIXTURES / "lab_plus61_semantics.csv").open(encoding="utf-8"))
           if int(r["combo_id"]) > 60_000 and not r["be_trigger_ratio"] and not r["max_bars_held"]}
    new = [c for c in STEP2.combos if c.signal_variant == "PLUS61_NEW"]
    assert {(c.symbol, c.combo_id) for c in new} == set(lab) and len(new) == 9
    for c in new:
        r = lab[(c.symbol, c.combo_id)]
        assert (c.token, c.combo_name, c.native_timeframe, c.guard_mode) == (
            r["display_id"], r["display_id"], r["timeframe"], r["guard_mode"])
        assert (c.rr_ratio, c.min_sl_pct, c.max_sl_pct) == tuple(
            float(r[k]) for k in ("rr_ratio", "min_sl_pct", "max_sl_pct"))
    old = load_registry(REGISTRY_PLUS61_STEP1)
    assert [c.spec_hash for c in STEP2.combos[:49]] == [c.spec_hash for c in old.combos]
    assert STEP2.summary()["symbol_counts"] == {"BTC-USDT": 25, "ETH-USDT": 33}


@pytest.mark.parametrize("spec", NEW, ids=lambda c: c.token)
def test_signals_and_levels_equal_the_lab(spec) -> None:
    got = generate_new_signals(spec, synthetic_m15(spec.symbol))
    want = EXPECTED[spec.token]
    assert [(s.close_ms, s.side) for s in got] == [(w[0], w[1]) for w in want]
    np.testing.assert_allclose([(s.tp_pct, s.sl_pct) for s in got], [w[2:] for w in want], atol=2e-10)


@pytest.mark.parametrize("spec", NEW, ids=lambda c: c.token)
def test_engine_emits_only_on_the_closing_candle_and_once(spec) -> None:
    close_ms, side, tp_pct, sl_pct = EXPECTED[spec.token][-1]
    frame = synthetic_m15(spec.symbol)
    engine = Plus61NewEngine([spec], REG.version)
    early = _live(_until(frame, close_ms - 900_000))
    assert engine.calculate(spec.symbol, early) == []
    now = _live(_until(frame, close_ms))
    (sig,) = engine.calculate(spec.symbol, now)
    assert (sig.combo, sig.combo_name, sig.side, sig.close_time, sig.timeframe) == (
        spec.combo_id, spec.token, side, close_ms, spec.native_timeframe)
    assert (sig.tp_pct, sig.sl_pct) == (pytest.approx(tp_pct, abs=1e-7), pytest.approx(sl_pct, abs=1e-7))
    assert engine.calculate(spec.symbol, now) == []
    assert engine.calculate(spec.symbol, now, use_gate=False) == [sig]


def test_missing_candle_inside_the_closing_bar_gives_no_signal() -> None:
    spec = next(c for c in NEW if c.token == "BTC_N8_H6")
    frame = _until(synthetic_m15(spec.symbol), EXPECTED[spec.token][-1][0])
    broken = _live(frame.drop(frame.index[-3]))
    assert Plus61NewEngine([spec], REG.version).calculate(spec.symbol, broken) == []


def test_order_levels_use_the_signal_not_the_registry_nominal() -> None:
    spec = next(c for c in NEW if c.token == "ETH_N6_H2")
    close_ms, side, tp_pct, sl_pct = EXPECTED[spec.token][-1]
    (sig,) = Plus61NewEngine([spec], REG.version).calculate(
        spec.symbol, _live(_until(synthetic_m15(spec.symbol), close_ms)))
    env = build()
    env[7].execute(sig)
    posted = {o["type"]: float(o["stopPrice"]) for o in env[2].order_posts}
    px, d = PRICE[spec.symbol], 1 if side == "BUY" else -1
    assert posted["TAKE_PROFIT_MARKET"] == pytest.approx(px * (1 + d * tp_pct), rel=1e-5)
    assert posted["STOP_MARKET"] == pytest.approx(px * (1 - d * sl_pct), rel=1e-5)


def test_guard_uses_the_lab_proxy_frames_for_h2_and_h6() -> None:
    for tf, proxy in (("H2", "H1"), ("H6", "H4")):
        a, b = get_timeframe_guard_spec(tf), get_timeframe_guard_spec(proxy)
        assert (a.k, a.retracement, a.ttl_min, a.tf_minutes) == (b.k, b.retracement, b.ttl_min, b.tf_minutes)
