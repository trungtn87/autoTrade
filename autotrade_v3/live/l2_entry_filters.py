"""Entry filters selected per combo by ``ComboSpec.entry_filter`` (lab ``FILTER_SPECS``)."""
from __future__ import annotations

import pandas as pd

from .l2_resampler import resample_m15_closed

NO_H4_ATR_Q90 = "NO_H4_ATR_Q90"
ENTRY_FILTERS = frozenset({NO_H4_ATR_Q90})


def _wilder_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def allows_entry(name: str, m15: pd.DataFrame) -> bool:
    """Decide on the latest closed M15 bar of ``m15``. Too little history allows, as in the lab.

    NO_H4_ATR_Q90 blocks when ATR14/close of the latest closed H4 bar is above its
    rolling 100-bar 90th percentile (that bar included).
    """
    if name not in ENTRY_FILTERS:
        raise ValueError(f"unknown entry filter {name!r}")
    h4 = resample_m15_closed(m15, "H4")
    if h4.empty:
        return True
    atr_pct = _wilder_atr(h4) / h4["close"].where(h4["close"] != 0)
    threshold = atr_pct.rolling(100, min_periods=50).quantile(0.90)
    return not bool(atr_pct.iloc[-1] > threshold.iloc[-1])
