"""Registry -> L2 engine -> L3 order prices, for every combo of the default registry (empty env).

Registry values alone prove nothing: PR #210 changed them while the engine kept emitting its own
TP/SL. These tests compare the stop/take-profit prices that L3 posts to the exchange.
"""
from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.l2_lab5 import BTC, DYNAMIC_SL_KEYS, ETH, Lab5Engine, M15_MS
from autotrade_v3.live.l2_lab10 import V3Lab10Strategy
from autotrade_v3.live.l2_plus61_new import NewSignal
from autotrade_v3.live.strategy_registry import KNOWN_REGISTRIES, load_registry
from autotrade_v3.live.tests.fakes import PRICE, build

NEW_SL = 0.0173  # per-signal ATR stop of the PLUS61_NEW strategies
DYNAMIC_SL = 0.0104  # what the strategy code computed for this signal; differs from the nominal SL


class _AllCombosStrategy:
    """Real combo list and exit policies, but every requested combo signals on the last bar."""

    def __init__(self, side: str) -> None:
        self._real, self._side = V3Lab10Strategy(), side

    def spec(self):
        return self._real.spec()

    def get_spec_hash(self) -> str:
        return "test"

    def generate_signals_for_combos(self, data, *, allowed_combos, symbols, **_):
        sym = symbols[0]
        close_ms = int(data[sym].index[-1].value // 1_000_000) + M15_MS - 1
        out = []
        for c in self.spec().combos:
            if (c.symbol, int(c.combo_id)) not in allowed_combos:
                continue
            ep = self._real.get_exit_policy(c.symbol, int(c.combo_id))
            sl = DYNAMIC_SL if (c.symbol, int(c.combo_id)) in DYNAMIC_SL_KEYS else ep.sl_pct
            out.append(SimpleNamespace(
                symbol=sym, combo_id=c.combo_id, combo_name=c.combo_name, side=self._side,
                timeframe=c.native_timeframe, signal_close_ms=close_ms, entry_price=PRICE[sym],
                tp_price=0.0, sl_price=0.0, tp_pct=ep.tp_pct, sl_pct=sl))
        return out


def _frame(symbol: str) -> pd.DataFrame:
    # Ends at midnight UTC so H4, H8, H12 and D1 bars all close on the last M15 candle.
    idx = pd.date_range(end="2026-06-01 23:45", periods=12_000, freq="15min", tz="UTC")
    px = PRICE[symbol]
    return pd.DataFrame({"open": px, "high": px * 1.001, "low": px * 0.999, "close": px, "volume": 10.0}, index=idx)


def _signals(monkeypatch, registry, side: str):
    sign = 1 if side == "BUY" else -1

    def last_bar_signal(bars, config):
        out = bars.copy()
        out["signal"] = 0
        out.iloc[-1, out.columns.get_loc("signal")] = sign
        return out

    def ict(data, **_):
        ((sym, d),) = data.items()
        px, close_ms = PRICE[sym], int(d.index[-1].value // 1_000_000) + M15_MS - 1
        return [SimpleNamespace(symbol=sym, combo_id=c.combo_id, side=side, signal_close_ms=close_ms, entry_price=px,
                                tp_price=px * (1 + sign * 0.02), sl_price=px * (1 - sign * 0.01), tp_pct=0.02, sl_pct=0.01)
                for c in registry.combos if c.signal_variant == "PLUS49_ICT" and c.symbol == sym]

    def new_strategies(spec, m15, bars=None, peer=None):
        close_ms = int(m15["open_time"].iloc[-1]) + M15_MS - 1 if "open_time" in m15 else (
            int(m15.index[-1].value // 1_000_000) + M15_MS - 1)
        return [NewSignal(close_ms, side, PRICE[spec.symbol], NEW_SL * spec.rr_ratio, NEW_SL)]

    monkeypatch.setattr("autotrade_v3.live.l2_plus61_new.generate_new_signals", new_strategies)
    monkeypatch.setattr("autotrade_v3.live.l2_tv21.evaluate_tv21_bars", last_bar_signal)
    monkeypatch.setattr("autotrade_v3.live.l2_plus49_ict.generate_plus49_ict_signals", ict)
    engine = Lab5Engine(registry, strategy=_AllCombosStrategy(side))
    frames = {sym: _frame(sym) for sym in (BTC, ETH)}
    signals = [s for sym in frames for s in engine.calculate(sym, {sym: frames[sym]})]
    return signals + (engine.new_engine.calculate_cross(frames) if engine.new_engine else [])


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_default_registry_levels_reach_the_exchange_orders(monkeypatch, side) -> None:
    monkeypatch.delenv("V3_STRATEGY_REGISTRY", raising=False)
    registry = load_registry(V3Settings().strategy_registry)
    signals = _signals(monkeypatch, registry, side)
    assert {(s.symbol, s.combo) for s in signals} == {(c.symbol, c.combo_id) for c in registry.combos}
    assert len(signals) == len(registry.combos)

    d = 1 if side == "BUY" else -1
    for s in signals:
        spec = registry.get(s.symbol, s.combo)
        client, executor = (lambda env: (env[2], env[7]))(build())
        executor.execute(s)
        posted = {o["type"]: float(o["stopPrice"]) for o in client.order_posts}
        px = PRICE[s.symbol]
        if spec.exit_mode == "STRUCTURE_FIXED_RR":
            tp, sl = px * (1 + d * 0.01 * spec.rr_ratio), px * (1 - d * 0.01)
        elif spec.signal_variant == "PLUS61_NEW":
            tp, sl = px * (1 + d * NEW_SL * spec.rr_ratio), px * (1 - d * NEW_SL)
        else:
            sl_pct = DYNAMIC_SL if (s.symbol, s.combo) in DYNAMIC_SL_KEYS else spec.sl_pct
            tp, sl = px * (1 + d * spec.tp_pct), px * (1 - d * sl_pct)
            assert (s.tp, s.sl) == (pytest.approx(tp), pytest.approx(sl)), spec.key
        assert posted["TAKE_PROFIT_MARKET"] == pytest.approx(tp, rel=2e-6), spec.key
        assert posted["STOP_MARKET"] == pytest.approx(sl, rel=2e-6), spec.key
        assert s.timeframe == spec.native_timeframe or spec.exit_mode == "STRUCTURE_FIXED_RR", spec.key


@pytest.mark.parametrize("name", KNOWN_REGISTRIES)
def test_every_known_registry_drives_engine_levels(monkeypatch, name) -> None:
    """A new registry name can no longer select stale TV parameters."""
    registry = load_registry(name)
    for s in _signals(monkeypatch, registry, "BUY"):
        spec = registry.get(s.symbol, s.combo)
        if spec.exit_mode == "STRUCTURE_FIXED_RR" or spec.signal_variant == "PLUS61_NEW":
            continue  # sized per signal
        assert s.tp_pct == pytest.approx(spec.tp_pct), spec.key
        if (s.symbol, s.combo) not in DYNAMIC_SL_KEYS:
            assert s.sl_pct == pytest.approx(spec.sl_pct), spec.key
        assert s.timeframe == spec.native_timeframe, spec.key


def test_guard_version_and_dashboard_counts_follow_the_registry(monkeypatch) -> None:
    from autotrade_v3.execution_guard import guard_version_for_registry

    monkeypatch.delenv("V3_STRATEGY_REGISTRY", raising=False)
    version = load_registry(V3Settings().strategy_registry).version
    assert guard_version_for_registry(version) == "PLUS43_GUARD17_V3"
    assert guard_version_for_registry("V3_LIVE_58_PLUS61_STEP2_V1@1.0.0") == "PLUS43_GUARD17_V2"
    assert guard_version_for_registry("V3_LIVE_49_PLUS49_GUARD17_V1@1.0.0") == "PLUS43_GUARD17_V1"
    assert guard_version_for_registry(None) == "PLUS43_GUARD17_V1"

    from autotrade_v3.dashboard.payload import build_payload

    payload = build_payload(orders=[], results=[], finances={}, signals=[], errors=[], candle_last_close={},
                            now_ms=0, days=30, public=False)
    assert payload["execution_guard"]["strategy_counts"] == {"M3": 12, "M2": 10, "M1": 5}
