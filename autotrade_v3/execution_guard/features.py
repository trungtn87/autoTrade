"""Closed-bar M15 feature extraction for Execution Guard 15m (strict zero-lookahead)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

from .config import FROZEN_GUARD_PARAMS, GuardParams, get_timeframe_guard_spec

M15_MS = 900_000


@dataclass(frozen=True)
class FomoFeatures:
    """Causal M15 FOMO features evaluated strictly at closed signal bar T0."""

    symbol: str
    timeframe: str
    tf_minutes: int
    side: Literal["BUY", "SELL"]
    signal_close_ms: int
    m15_idx: int
    k: int
    atr14: float
    ema20: float
    vol_sma20: float
    last_m15_open: float
    last_m15_high: float
    last_m15_low: float
    last_m15_close: float
    last_m15_range: float
    cluster_open: float
    cluster_high: float
    cluster_low: float
    cluster_close: float
    cluster_range: float
    htf_range: float
    range_atr: float
    spike_share: float
    vol_ratio: float
    ema_dist_atr: float
    adverse_wick_ratio: float
    fomo_branch_range: bool
    fomo_branch_ema_vol: bool
    is_fomo_shock: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "tf_minutes": self.tf_minutes,
            "side": self.side,
            "signal_close_ms": self.signal_close_ms,
            "m15_idx": self.m15_idx,
            "k": self.k,
            "atr14": self.atr14,
            "ema20": self.ema20,
            "vol_sma20": self.vol_sma20,
            "last_m15_range": self.last_m15_range,
            "cluster_low": self.cluster_low,
            "cluster_high": self.cluster_high,
            "cluster_range": self.cluster_range,
            "htf_range": self.htf_range,
            "range_atr": self.range_atr,
            "spike_share": self.spike_share,
            "vol_ratio": self.vol_ratio,
            "ema_dist_atr": self.ema_dist_atr,
            "adverse_wick_ratio": self.adverse_wick_ratio,
            "fomo_branch_range": self.fomo_branch_range,
            "fomo_branch_ema_vol": self.fomo_branch_ema_vol,
            "is_fomo_shock": self.is_fomo_shock,
        }


@dataclass
class M15IndicatorArrays:
    """Precomputed closed M15 indicator arrays aligned by open_ms / close_ms."""

    open_ms: np.ndarray
    close_ms: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volumes: np.ndarray
    atr14: np.ndarray
    ema20: np.ndarray
    vol_sma20: np.ndarray
    close_ms_to_idx: dict[int, int]
    n_bars: int


def tf_to_minutes(timeframe: str) -> int:
    return get_timeframe_guard_spec(timeframe).tf_minutes


def datetime_index_to_ms(index: pd.DatetimeIndex) -> np.ndarray:
    """Convert UTC DatetimeIndex (any resolution) to epoch milliseconds."""
    utc_idx = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    return utc_idx.as_unit("ms").asi8.astype(np.int64, copy=False)


def _normalize_m15_frame(m15_df: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    if m15_df.empty:
        raise ValueError("m15_df is empty")
    df = m15_df.copy()
    if "open_time" in df.columns:
        open_ms = df["open_time"].to_numpy(dtype=np.int64)
        order = np.argsort(open_ms, kind="mergesort")
        df = df.iloc[order].copy()
        open_ms = df["open_time"].to_numpy(dtype=np.int64)
        _, keep_idx = np.unique(open_ms, return_index=False, return_counts=False), None
        # Deduplicate keeping latest row per open_time
        df = df.loc[~df["open_time"].duplicated(keep="last")].copy()
        open_ms = df["open_time"].to_numpy(dtype=np.int64)
        if "close_time" in df.columns:
            close_ms = df["close_time"].to_numpy(dtype=np.int64)
        else:
            close_ms = open_ms + M15_MS - 1
    else:
        if not df.index.is_monotonic_increasing:
            df = df.sort_index()
        df = df.loc[~df.index.duplicated(keep="last")].copy()
        open_ms = datetime_index_to_ms(df.index)
        close_ms = open_ms + M15_MS - 1
    return df, open_ms, close_ms


def compute_m15_indicators_df(
    m15_df: pd.DataFrame,
    params: GuardParams = FROZEN_GUARD_PARAMS,
) -> M15IndicatorArrays:
    """Compute causal ATR(14), EMA(20), and volume SMA(20) on closed M15 bars."""
    df, open_ms, close_ms = _normalize_m15_frame(m15_df)

    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)

    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / params.atr_period, adjust=False, min_periods=params.atr_period).mean()
    ema20 = close.ewm(span=params.ema_period, adjust=False, min_periods=params.ema_period).mean()
    vol_sma20 = df["volume"].astype(float).rolling(params.vol_sma_period, min_periods=params.vol_sma_period).mean()

    close_ms_to_idx = {int(cm): idx for idx, cm in enumerate(close_ms)}
    return M15IndicatorArrays(
        open_ms=open_ms,
        close_ms=close_ms,
        opens=df["open"].to_numpy(dtype=float),
        highs=high.to_numpy(dtype=float),
        lows=low.to_numpy(dtype=float),
        closes=close.to_numpy(dtype=float),
        volumes=df["volume"].to_numpy(dtype=float),
        atr14=atr14.to_numpy(dtype=float),
        ema20=ema20.to_numpy(dtype=float),
        vol_sma20=vol_sma20.to_numpy(dtype=float),
        close_ms_to_idx=close_ms_to_idx,
        n_bars=len(df),
    )


def adverse_wick_ratio(bar_open: float, bar_high: float, bar_low: float, bar_close: float, side: str) -> float:
    """Adverse wick share on a single M15 bar: upper wick for BUY, lower wick for SELL."""
    rng = bar_high - bar_low
    if rng <= 0.0:
        return 0.0
    if side.upper() == "BUY":
        return max(0.0, (bar_high - max(bar_open, bar_close)) / rng)
    return max(0.0, (min(bar_open, bar_close) - bar_low) / rng)


def evaluate_fomo_features(
    *,
    symbol: str,
    timeframe: str,
    side: Literal["BUY", "SELL"],
    signal_close_ms: int,
    m15: M15IndicatorArrays,
    params: GuardParams = FROZEN_GUARD_PARAMS,
) -> FomoFeatures:
    """Evaluate causal M15 FOMO features at closed signal timestamp ``signal_close_ms``.

    - ``range_atr`` & ``adverse_wick_ratio`` use the LAST closed M15 bar ``i0``.
    - ``spike_share`` uses the ``k``-bar spike cluster relative to current HTF bar range.
    """
    t0 = int(signal_close_ms)
    tf_spec = get_timeframe_guard_spec(timeframe)
    tf_min = tf_spec.tf_minutes
    k = int(tf_spec.k)

    i0 = m15.close_ms_to_idx.get(t0)
    if i0 is None:
        i0 = int(np.searchsorted(m15.close_ms, t0, side="right") - 1)
    if i0 < 0 or int(m15.close_ms[i0]) > t0:
        raise ValueError(f"No closed M15 bar <= signal_close_ms={t0} for {symbol}")

    atr14 = float(m15.atr14[i0])
    ema20 = float(m15.ema20[i0])
    vol_sma20 = float(m15.vol_sma20[i0])

    c_start = max(0, i0 - k + 1)
    c_open = float(m15.opens[c_start])
    c_high = float(np.max(m15.highs[c_start : i0 + 1]))
    c_low = float(np.min(m15.lows[c_start : i0 + 1]))
    c_close = float(m15.closes[i0])
    cluster_range = float(c_high - c_low)

    l_open = float(m15.opens[i0])
    l_high = float(m15.highs[i0])
    l_low = float(m15.lows[i0])
    l_close = float(m15.closes[i0])
    last_m15_range = float(l_high - l_low)

    tf_ms = tf_min * 60_000
    htf_start_ms = ((t0 + 1 - tf_ms) // tf_ms) * tf_ms
    h_start = int(np.searchsorted(m15.open_ms, htf_start_ms, side="left"))
    h_start = min(max(0, h_start), i0)
    htf_range = float(np.max(m15.highs[h_start : i0 + 1]) - np.min(m15.lows[h_start : i0 + 1]))

    if not np.isfinite(atr14) or atr14 <= 0.0:
        range_atr = 0.0
        ema_dist_atr = 0.0
    else:
        range_atr = last_m15_range / atr14
        if np.isfinite(ema20):
            ema_dist_atr = (l_close - ema20) / atr14 if side == "BUY" else (ema20 - l_close) / atr14
        else:
            ema_dist_atr = 0.0

    spike_share = (cluster_range / htf_range) if htf_range > 0.0 else 0.0

    last_vol = float(m15.volumes[i0])
    vol_ratio = (last_vol / vol_sma20) if (np.isfinite(vol_sma20) and vol_sma20 > 0.0) else 0.0
    adv_wick = adverse_wick_ratio(l_open, l_high, l_low, l_close, side)

    branch_range = (range_atr >= params.range_atr_th) and (spike_share >= params.spike_share_th)
    branch_ema_vol = (ema_dist_atr >= params.ema_dist_atr_th) and (vol_ratio >= params.vol_ratio_th)
    is_fomo = bool(branch_range or branch_ema_vol)

    return FomoFeatures(
        symbol=symbol,
        timeframe=timeframe,
        tf_minutes=tf_min,
        side=side,
        signal_close_ms=t0,
        m15_idx=i0,
        k=k,
        atr14=atr14,
        ema20=ema20,
        vol_sma20=vol_sma20,
        last_m15_open=l_open,
        last_m15_high=l_high,
        last_m15_low=l_low,
        last_m15_close=l_close,
        last_m15_range=last_m15_range,
        cluster_open=c_open,
        cluster_high=c_high,
        cluster_low=c_low,
        cluster_close=c_close,
        cluster_range=cluster_range,
        htf_range=htf_range,
        range_atr=range_atr,
        spike_share=spike_share,
        vol_ratio=vol_ratio,
        ema_dist_atr=ema_dist_atr,
        adverse_wick_ratio=adv_wick,
        fomo_branch_range=branch_range,
        fomo_branch_ema_vol=branch_ema_vol,
        is_fomo_shock=is_fomo,
    )
