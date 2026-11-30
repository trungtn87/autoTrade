"""Frozen PLUS49 ICT signal adapter for direct closed-M15 runtime input.

The strategy and feature functions are the audited research sources copied into
this package.  This module only selects the six Owner-approved variants, assigns
their production identities and keeps the E2 structure stop / fixed RR2 exit.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Iterable

import numpy as np
import pandas as pd

from autotrade_v3.engine.signal_engine import Signal

from .hybrid import (
    generate_hybrid_setups,
    generate_ict07_accum_model,
    hybrid_setups_to_signals,
)
from .ict_core import (
    StrategyLabConfig,
    generate_setups_for_symbol,
    setups_to_signals,
)
from .indicators import compute_hybrid_features

PLUS49_VERSION = "PLUS49_GUARD17_V1"
PROVIDER = "PLUS49_ICT_V1"
M15_MS = 15 * 60_000
ROLLING_WINDOW_BARS = 3_400

ICT_IDS: dict[str, int] = {
    "BTC_HY08": 49001,
    "ETH_HY08": 49002,
    "ETH_A2": 49003,
    "ETH_A3": 49004,
    "ETH_V3": 49005,
    "ETH_ICT07": 49006,
}
ICT_NAMES: dict[str, str] = {
    "BTC_HY08": "PLUS49_BTC_HY08_PO3_ADX_REGIME",
    "ETH_HY08": "PLUS49_ETH_HY08_PO3_ADX_REGIME",
    "ETH_A2": "PLUS49_ETH_A2_BB_KC_SQUEEZE",
    "ETH_A3": "PLUS49_ETH_A3_ADX_CHOP",
    "ETH_V3": "PLUS49_ETH_V3_BBW_PCT_35",
    "ETH_ICT07": "PLUS49_ETH_ICT07_POWER_OF_THREE",
}
ICT_SYMBOLS: dict[str, str] = {
    "BTC_HY08": "BTC-USDT",
    "ETH_HY08": "ETH-USDT",
    "ETH_A2": "ETH-USDT",
    "ETH_A3": "ETH-USDT",
    "ETH_V3": "ETH-USDT",
    "ETH_ICT07": "ETH-USDT",
}


def _freeze_identity(key: str, signals: Iterable[Signal]) -> list[Signal]:
    """Apply production IDs without changing signal or exit geometry."""
    return [
        replace(
            signal,
            combo_id=ICT_IDS[key],
            combo_name=ICT_NAMES[key],
            signal_id=f"SIG_{key}_{signal.side}_{int(signal.signal_close_ms)}",
            provider=PROVIDER,
        )
        for signal in signals
    ]


def _signals_for_symbol(
    symbol: str,
    features: dict[str, dict],
    cfg: StrategyLabConfig,
) -> list[Signal]:
    selected: dict[str, list[Signal]] = {}

    hy08 = [
        setup
        for setup in generate_hybrid_setups(symbol, features, cfg)
        if setup.strategy == "HY08_PO3_ADX_REGIME"
    ]
    hy08_signals, _ = hybrid_setups_to_signals(
        hy08, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=2.0
    )
    selected["BTC_HY08" if symbol == "BTC-USDT" else "ETH_HY08"] = hy08_signals

    if symbol == "ETH-USDT":
        for key, model in (
            ("ETH_A2", "A2_BB_KC_SQUEEZE"),
            ("ETH_A3", "A3_ADX_CHOP"),
        ):
            setups = generate_ict07_accum_model(symbol, features, model, cfg)
            signals, _ = hybrid_setups_to_signals(
                setups,
                "E2_STRUCTURE_FIXED_RR",
                cfg,
                rr_override=2.0,
                combo_id_override=42900,
            )
            selected[key] = signals

        eth_m15 = features[symbol]["m15"]
        row_by_close = {
            int(close_ms): index
            for index, close_ms in enumerate(eth_m15["close_ms"].to_numpy(np.int64))
        }
        original = [
            setup
            for setup in generate_setups_for_symbol(symbol, features, cfg)
            if setup.strategy == "ICT07_POWER_OF_THREE"
        ]
        v3 = [
            setup
            for setup in original
            if np.isfinite(eth_m15.iloc[row_by_close[setup.feature_timestamp]]["bbw_pct"])
            and float(eth_m15.iloc[row_by_close[setup.feature_timestamp]]["bbw_pct"]) <= 0.35
        ]
        selected["ETH_V3"] = setups_to_signals(
            v3, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=2.0
        )[0]
        selected["ETH_ICT07"] = setups_to_signals(
            original, "E2_STRUCTURE_FIXED_RR", cfg, rr_override=2.0
        )[0]

    output: list[Signal] = []
    for key, signals in selected.items():
        output.extend(_freeze_identity(key, signals))
    return output


def generate_plus49_ict_signals(
    m15_by_symbol: dict[str, pd.DataFrame],
    *,
    only_latest_closed: bool = False,
    rolling_window_bars: int | None = None,
) -> list[Signal]:
    """Generate the six frozen strategies from direct, closed M15 candles.

    Symbols are evaluated independently.  A gap, duplicate or non-M15 cadence
    fails closed in the inherited input validator.  ``rolling_window_bars`` is
    used by live L2 to reconstruct state from the enforced 3,400-bar window.
    """
    cfg = StrategyLabConfig()
    output: list[Signal] = []
    for raw_symbol, raw_frame in sorted(m15_by_symbol.items()):
        symbol = str(raw_symbol).upper()
        if symbol not in {"BTC-USDT", "ETH-USDT"}:
            continue
        frame = raw_frame.tail(rolling_window_bars).copy() if rolling_window_bars else raw_frame.copy()
        if frame.empty:
            continue
        features = compute_hybrid_features({symbol: frame}, cfg, pct_window=200)
        signals = _signals_for_symbol(symbol, features, cfg)
        if only_latest_closed:
            if not isinstance(frame.index, pd.DatetimeIndex):
                raise ValueError(f"{symbol} M15 requires a DatetimeIndex of bar-open times")
            latest_open_ms = int(pd.DatetimeIndex(frame.index)[-1].value // 1_000_000)
            latest_close_ms = latest_open_ms + M15_MS - 1
            signals = [s for s in signals if int(s.signal_close_ms) == latest_close_ms]
        output.extend(signals)

    output.sort(key=lambda s: (int(s.signal_close_ms), s.symbol, int(s.combo_id), s.side))
    identities = {(s.symbol, int(s.combo_id), s.side, int(s.signal_close_ms)) for s in output}
    if len(identities) != len(output):
        raise RuntimeError("PLUS49 duplicate strategy identity generated")
    signal_ids = {s.signal_id for s in output}
    if len(signal_ids) != len(output):
        raise RuntimeError("PLUS49 duplicate signal_id generated")
    return output
