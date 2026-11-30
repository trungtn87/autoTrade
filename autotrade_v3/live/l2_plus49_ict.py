"""Live L2 adapter for the six frozen PLUS49 ICT strategies.

The adapter consumes each symbol's own closed M15 frame directly, enforces the
3,400-bar reconstruction window, and maps the frozen research signals to L3.
No resampling, cross-symbol synchronization, or strategy logic lives here.
"""
from __future__ import annotations

import pandas as pd

from autotrade_v3.strategy.plus49.runtime import ROLLING_WINDOW_BARS, generate_plus49_ict_signals

from .l3_execution import V3Signal
from .strategy_registry import ComboSpec


class Plus49ICTEngine:
    def __init__(self, specs: list[ComboSpec], registry_version: str) -> None:
        self.registry_version = registry_version
        self.specs = {(c.symbol, int(c.combo_id)): c for c in specs}
        if len(self.specs) != 6 or any(c.signal_variant != "PLUS49_ICT" for c in specs):
            raise ValueError("PLUS49 ICT engine requires exactly six frozen registry specs")

    @staticmethod
    def _to_direct_m15(frame: pd.DataFrame) -> pd.DataFrame:
        data = frame.copy()
        if not isinstance(data.index, pd.DatetimeIndex):
            data.index = pd.to_datetime(data["open_time"].astype("int64"), unit="ms", utc=True)
        data.index = pd.DatetimeIndex(data.index).as_unit("ns")
        return data[["open", "high", "low", "close", "volume"]].astype(float)

    def calculate(self, symbol: str, frame: pd.DataFrame) -> list[V3Signal]:
        symbol = str(symbol).upper()
        allowed = {key for key in self.specs if key[0] == symbol}
        if not allowed or frame is None or frame.empty:
            return []
        data = self._to_direct_m15(frame.tail(ROLLING_WINDOW_BARS))
        frozen = generate_plus49_ict_signals(
            {symbol: data}, only_latest_closed=True, rolling_window_bars=ROLLING_WINDOW_BARS
        )
        output: list[V3Signal] = []
        for signal in frozen:
            key = (signal.symbol, int(signal.combo_id))
            spec = self.specs.get(key)
            if key not in allowed or spec is None:
                continue
            output.append(
                V3Signal(
                    event_id=f"{signal.symbol}|M15|{spec.token}|{signal.side}|{int(signal.signal_close_ms)}",
                    symbol=signal.symbol,
                    combo=int(signal.combo_id),
                    combo_name=spec.combo_name or spec.token,
                    side=signal.side,
                    timeframe="M15",
                    close_time=int(signal.signal_close_ms),
                    entry=float(signal.entry_price),
                    tp=float(signal.tp_price),
                    sl=float(signal.sl_price),
                    tp_pct=float(signal.tp_pct),
                    sl_pct=float(signal.sl_pct),
                    registry_version=self.registry_version,
                    spec_hash=spec.spec_hash,
                    signal_variant="PLUS49_ICT",
                    exit_mode="STRUCTURE_FIXED_RR",
                    rr_ratio=float(spec.rr_ratio or 2.0),
                )
            )
        return output
