from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from autotrade_v3.dashboard import plus49_source
from autotrade_v3.strategy.plus49.hybrid import HybridSetup, hybrid_setups_to_signals
from autotrade_v3.strategy.plus49.ict_core import StrategyLabConfig
from autotrade_v3.strategy.plus49.runtime import ICT_IDS, generate_plus49_ict_signals

OFFICIAL = Path(__file__).resolve().parents[2] / "research" / "v3_plus49_official"


def test_official_registry_and_full_precision_reference() -> None:
    registry = pd.read_csv(OFFICIAL / "REGISTRY_49.csv")
    assert len(registry) == 49
    assert registry["strategy_key"].nunique() == 49
    assert registry.groupby("symbol").size().to_dict() == {"BTC-USDT": 21, "ETH-USDT": 28}
    assert registry["guard_mode"].value_counts().to_dict() == {"M0": 32, "M3": 7, "M2": 6, "M1": 4}
    new6 = registry.loc[registry["combo_id"].isin(ICT_IDS.values())]
    assert len(new6) == 6
    assert set(new6["guard_mode"]) == {"M0"}
    assert new6["strategy_key"].nunique() == 6

    reference = json.loads((OFFICIAL / "BACKTEST_REFERENCE.json").read_text(encoding="utf-8"))
    assert reference["mode"] == "ALL_SIGNALS_PORTFOLIO"
    assert reference["allow_multiple_per_combo"] is True
    assert reference["profiles"]["BASE"]["net_own"] == 2148.9208267332733
    assert reference["profiles"]["BASE"]["profit_factor"] == 1.4178301837341416
    assert reference["profiles"]["BASE"]["m2m_dd"] == 177.01170000000002
    assert reference["profiles"]["STRESS"]["net_own"] == 1649.173582777045
    assert reference["profiles"]["STRESS"]["m2m_dd"] == pytest.approx(202.13189999999986)


def test_official_dashboard_contract_passes_all_profiles() -> None:
    runs = plus49_source.list_runs()
    assert [run.cost_profile for run in runs] == ["IDEAL", "BASE", "STRESS"]
    for run in runs:
        assert plus49_source.verify(run).passed
        payload = plus49_source.load_payload(run)
        assert payload is not None
        assert len(payload["breakdowns"]["combos"]) == 49
        assert payload["metrics"]["executed_trades"] == 7405


@pytest.mark.parametrize(
    ("side", "expected_sl", "expected_tp"),
    [("BUY", 97.0, 106.0), ("SELL", 103.0, 94.0)],
)
def test_structure_exit_applies_buffer_once_and_fixed_rr2(
    side: str, expected_sl: float, expected_tp: float
) -> None:
    setup = HybridSetup(
        setup_id=f"setup-{side}",
        strategy="HY08_PO3_ADX_REGIME",
        symbol="BTC-USDT",
        side=side,  # type: ignore[arg-type]
        feature_timestamp=1_700_000_000_000,
        confirmation_timestamp=1_700_000_900_000,
        signal_id=f"sig-{side}",
        entry_reference=100.0,
        invalidation_level=98.0 if side == "BUY" else 102.0,
        target_reference=110.0 if side == "BUY" else 90.0,
        atr_at_signal=4.0,
        reason_code="TEST",
    )
    signals, rows = hybrid_setups_to_signals(
        [setup], "E2_STRUCTURE_FIXED_RR", StrategyLabConfig(), rr_override=2.0
    )
    assert rows[0]["status"] == "EMITTED"
    assert len(signals) == 1
    assert signals[0].sl_price == pytest.approx(expected_sl)
    assert signals[0].tp_price == pytest.approx(expected_tp)
    assert abs(signals[0].tp_price - 100.0) == pytest.approx(
        2.0 * abs(100.0 - signals[0].sl_price)
    )


def _synthetic_m15(rows: int = 320) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=rows, freq="15min", tz="UTC")
    x = np.arange(rows, dtype=float)
    close = 100.0 + 0.015 * x + np.sin(x / 8.0)
    open_ = close - np.sin(x / 3.0) * 0.15
    high = np.maximum(open_, close) + 0.5
    low = np.minimum(open_, close) - 0.5
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": 100.0 + x},
        index=index,
    )


def test_direct_m15_gap_fails_closed_and_restart_is_deterministic() -> None:
    frame = _synthetic_m15()
    first = generate_plus49_ict_signals({"BTC-USDT": frame}, rolling_window_bars=3400)
    second = generate_plus49_ict_signals({"BTC-USDT": frame.copy()}, rolling_window_bars=3400)
    assert [signal.signal_id for signal in first] == [signal.signal_id for signal in second]

    with pytest.raises(ValueError, match="gap or non-M15 cadence"):
        generate_plus49_ict_signals({"BTC-USDT": frame.drop(frame.index[100])})
