"""Frozen PLUS49 ICT signal adapter for direct closed-M15 runtime input.

The strategy and feature functions are the audited research sources copied into
this package.  This module only selects the six Owner-approved variants, assigns
their production identities and keeps the E2 structure stop / fixed RR2 exit.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Mapping

import numpy as np
import pandas as pd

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
from .models import Signal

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


@dataclass(frozen=True)
class ExitGeometry:
    """E2 structure exit of one variant. Defaults are the frozen PLUS49 values."""

    rr_ratio: float = 2.0
    sl_buffer_atr: float = 0.25
    min_sl_pct: float | None = None
    max_sl_pct: float | None = None


def _clamp_exit(signal: Signal, geometry: ExitGeometry) -> Signal:
    """Lab ``opt_ict6`` order: raise to min SL, cap at max SL, then TP = SL x RR."""
    if geometry.min_sl_pct is None and geometry.max_sl_pct is None:
        return signal
    sl_pct = float(signal.sl_pct)
    if geometry.min_sl_pct is not None:
        sl_pct = max(sl_pct, geometry.min_sl_pct)
    if geometry.max_sl_pct is not None:
        sl_pct = min(sl_pct, geometry.max_sl_pct)
    tp_pct = sl_pct * geometry.rr_ratio
    direction = 1.0 if signal.side == "BUY" else -1.0
    policy = replace(signal.exit_policy, tp_pct=tp_pct, sl_pct=sl_pct)
    return replace(
        signal, tp_pct=tp_pct, sl_pct=sl_pct,
        tp_price=signal.entry_price * (1.0 + direction * tp_pct),
        sl_price=signal.entry_price * (1.0 - direction * sl_pct),
        exit_policy=policy, exit_policy_hash=policy.get_policy_hash(),
    )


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
    exits: Mapping[int, ExitGeometry] | None = None,
) -> list[Signal]:
    selected: dict[str, list[Signal]] = {}

    def geometry(key: str) -> tuple[StrategyLabConfig, float]:
        g = (exits or {}).get(ICT_IDS[key]) or ExitGeometry()
        return replace(cfg, e2_sl_buffer_atr=g.sl_buffer_atr, rr_ratio=g.rr_ratio), g.rr_ratio

    hy08 = [
        setup
        for setup in generate_hybrid_setups(symbol, features, cfg)
        if setup.strategy == "HY08_PO3_ADX_REGIME"
    ]
    hy08_key = "BTC_HY08" if symbol == "BTC-USDT" else "ETH_HY08"
    exit_cfg, rr = geometry(hy08_key)
    hy08_signals, _ = hybrid_setups_to_signals(
        hy08, "E2_STRUCTURE_FIXED_RR", exit_cfg, rr_override=rr
    )
    selected[hy08_key] = hy08_signals

    if symbol == "ETH-USDT":
        for key, model in (
            ("ETH_A2", "A2_BB_KC_SQUEEZE"),
            ("ETH_A3", "A3_ADX_CHOP"),
        ):
            setups = generate_ict07_accum_model(symbol, features, model, cfg)
            exit_cfg, rr = geometry(key)
            signals, _ = hybrid_setups_to_signals(
                setups,
                "E2_STRUCTURE_FIXED_RR",
                exit_cfg,
                rr_override=rr,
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
        for key, setups in (("ETH_V3", v3), ("ETH_ICT07", original)):
            exit_cfg, rr = geometry(key)
            selected[key] = setups_to_signals(
                setups, "E2_STRUCTURE_FIXED_RR", exit_cfg, rr_override=rr
            )[0]

    output: list[Signal] = []
    for key, signals in selected.items():
        g = (exits or {}).get(ICT_IDS[key]) or ExitGeometry()
        output.extend(_clamp_exit(signal, g) for signal in _freeze_identity(key, signals))
    return output


def generate_plus49_ict_signals(
    m15_by_symbol: dict[str, pd.DataFrame],
    *,
    only_latest_closed: bool = False,
    rolling_window_bars: int | None = None,
    exits: Mapping[int, ExitGeometry] | None = None,
) -> list[Signal]:
    """Generate the six frozen strategies from direct, closed M15 candles.

    Symbols are evaluated independently.  A gap, duplicate or non-M15 cadence
    fails closed in the inherited input validator.  ``rolling_window_bars`` is
    used by live L2 to reconstruct state from the enforced 3,400-bar window.
    ``exits`` maps combo_id to its exit geometry; missing ids keep the frozen one.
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
        signals = _signals_for_symbol(symbol, features, cfg, exits)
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
