"""PLUS63: O8 BTC H6 and O2 ETH H4 (which also reads BTC candles) on top of the 61 live strategies.

``fixtures/lab_plus63_ortho_signals.json`` holds [close_ms, side, tp_pct, sl_pct] produced by the lab code
(``research/v3_plus61_orthogonal_lab/orthogonal_strategies.py``) on the candles built by ``synthetic_m15``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest

from autotrade_v3.live import app as app_module
from autotrade_v3.live.app import Runtime
from autotrade_v3.live.l2_plus61_new import Plus61NewEngine, generate_new_signals
from autotrade_v3.live.strategy_registry import REGISTRY_PLUS61_FINAL, REGISTRY_PLUS63, load_registry
from autotrade_v3.live.tests import fakes
from autotrade_v3.live.tests.test_v3_plus61_step2 import FIXTURES, _live, _until, synthetic_m15

BTC, ETH, M15 = "BTC-USDT", "ETH-USDT", 900_000
EXPECTED = json.loads((FIXTURES / "lab_plus63_ortho_signals.json").read_text(encoding="utf-8"))
REG = load_registry(REGISTRY_PLUS63)
O2, O8 = REG.get(ETH, 63001), REG.get(BTC, 63002)
LAST_O2 = EXPECTED["O2_ETH_H4_44"][-1]


def test_registry_adds_exactly_two_strategies_to_the_61() -> None:
    old = load_registry(REGISTRY_PLUS61_FINAL)
    assert [c.spec_hash for c in REG.combos[:61]] == [c.spec_hash for c in old.combos]
    assert [c.token for c in REG.combos[61:]] == ["O2_ETH_H4_44", "O8_BTC_H6_176"]
    assert REG.guard_registry_hash == old.guard_registry_hash
    assert REG.summary()["symbol_counts"] == {BTC: 27, ETH: 36}
    for c, tf, rr in ((O2, "H4", 1.8), (O8, "H6", 2.0)):
        assert (c.native_timeframe, c.guard_mode, c.rr_ratio, c.min_sl_pct, c.max_sl_pct) == (tf, "M0", rr, 0.008, 0.035)


@pytest.mark.parametrize("spec", [O2, O8], ids=lambda c: c.token)
def test_signals_and_levels_equal_the_lab(spec) -> None:
    peer = synthetic_m15(BTC) if spec is O2 else None
    got = generate_new_signals(spec, synthetic_m15(spec.symbol), peer=peer)
    want = EXPECTED[spec.token]
    assert [(s.close_ms, s.side) for s in got] == [(w[0], w[1]) for w in want]
    np.testing.assert_allclose([(s.tp_pct, s.sl_pct) for s in got], [w[2:] for w in want], atol=2e-10)


def test_o8_is_emitted_by_the_normal_engine_and_o2_is_not() -> None:
    engine = Plus61NewEngine([O2, O8], REG.version)
    close_ms, side = EXPECTED[O8.token][-1][:2]
    (sig,) = engine.calculate(BTC, _live(_until(synthetic_m15(BTC), close_ms)))
    assert (sig.combo, sig.side, sig.close_time) == (63002, side, close_ms)
    assert engine.calculate(ETH, _live(_until(synthetic_m15(ETH), LAST_O2[0]))) == []


def _frames(btc_until: int = LAST_O2[0]) -> dict:
    return {BTC: _live(_until(synthetic_m15(BTC), btc_until)), ETH: _live(_until(synthetic_m15(ETH), LAST_O2[0]))}


def test_o2_needs_the_same_closed_btc_candle() -> None:
    engine = Plus61NewEngine([O2, O8], REG.version)
    assert engine.calculate_cross(_frames(LAST_O2[0] - M15)) == []
    frames = _frames()
    (sig,) = engine.calculate_cross(frames)
    assert (sig.combo, sig.symbol, sig.side, sig.close_time) == (63001, ETH, LAST_O2[1], LAST_O2[0])
    assert (sig.tp_pct, sig.sl_pct) == (pytest.approx(LAST_O2[2], abs=1e-7), pytest.approx(LAST_O2[3], abs=1e-7))
    assert engine.calculate_cross(frames) == []


def test_o2_order_levels_reach_the_exchange() -> None:
    (sig,) = Plus61NewEngine([O2], REG.version).calculate_cross(_frames())
    env = fakes.build()
    env[7].execute(sig)
    posted = {o["type"]: float(o["stopPrice"]) for o in env[2].order_posts}
    px, d = fakes.PRICE[ETH], 1 if sig.side == "BUY" else -1
    assert posted["TAKE_PROFIT_MARKET"] == pytest.approx(px * (1 + d * LAST_O2[2]), rel=1e-5)
    assert posted["STOP_MARKET"] == pytest.approx(px * (1 - d * LAST_O2[3]), rel=1e-5)


# ---- runtime: the two coins close at different moments ----------------------

@pytest.fixture()
def rt(monkeypatch):
    clock = SimpleNamespace(now=(LAST_O2[0] - 60_000) / 1000)
    monkeypatch.setattr(app_module, "time", SimpleNamespace(time=lambda: clock.now))
    runtime = Runtime(settings=fakes.settings(bingx_api_key="", bingx_api_secret="", strategy_registry=REGISTRY_PLUS63),
                      client=fakes.FakeBingX())
    clock.now = (LAST_O2[0] + 5_000) / 1000
    runtime.clock, runtime.sent = clock, []
    runtime.l2.executor = SimpleNamespace(submit=runtime.sent.append)
    runtime.l2.calculate = lambda snapshot, **kwargs: []  # the single-coin strategies are covered elsewhere
    frames = _frames()
    runtime.snap = {s: SimpleNamespace(symbol=s, candles=f, latest_open_time=LAST_O2[0] + 1 - M15,
                                       latest_close_time=LAST_O2[0]) for s, f in frames.items()}
    return runtime


@pytest.mark.parametrize("order", [(ETH, BTC), (BTC, ETH)])
def test_o2_runs_once_when_the_second_coin_closes(rt, order) -> None:
    first, second = order
    rt._run_strategy(first, rt.snap[first])
    assert rt.sent == [] and rt._l2_last_success[first] == LAST_O2[0] + 1 - M15
    rt._run_strategy(second, rt.snap[second])
    assert [s.combo for s in rt.sent] == [63001]
    rt._run_cross()
    assert len(rt.sent) == 1


def test_o2_is_dropped_when_btc_arrives_after_the_next_candle(rt) -> None:
    rt._run_strategy(ETH, rt.snap[ETH])
    rt._snapshots[BTC] = rt.snap[BTC]
    rt.clock.now += 900
    rt._run_cross()
    assert rt.sent == []


def test_o2_failure_is_reported_retried_and_never_blocks_other_strategies(rt) -> None:
    real, rt.l2.calculate_cross = rt.l2.calculate_cross, lambda snaps: 1 / 0
    rt._run_strategy(ETH, rt.snap[ETH])
    rt._run_strategy(BTC, rt.snap[BTC])
    assert set(rt._l2_last_success) == {BTC, ETH} and rt._l2_pending == {}
    assert any(r.get("step") == "cross_calculate" for r in rt.control.recent)
    rt.l2.calculate_cross = real
    rt.retry_pending(ETH)
    assert rt.sent == []  # one minute between attempts
    rt.clock.now += 61
    rt.retry_pending(ETH)
    assert [s.combo for s in rt.sent] == [63001]


def test_older_registries_never_run_the_cross_step(rt) -> None:
    rt.l2.lab5.new_engine = None
    rt._run_strategy(ETH, rt.snap[ETH])
    rt._run_strategy(BTC, rt.snap[BTC])
    assert rt.sent == []
