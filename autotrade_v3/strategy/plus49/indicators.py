"""Causal technical indicator feature engine for V3 ICT Hybrid Lab 1.

All indicators are computed strictly from closed bars. All percentiles use a
rolling historical window (``pct_window=200``) and never touch future bars or
full-dataset distributions.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .ict_core import StrategyLabConfig, compute_lab_features


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_loss > 0, 100.0).where(avg_gain.notna())


def _cci(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 20) -> pd.Series:
    tp = (high + low + close) / 3.0
    sma = tp.rolling(period, min_periods=period).mean()
    mad = tp.rolling(period, min_periods=period).apply(lambda x: float(np.mean(np.abs(x - np.mean(x)))), raw=True)
    return (tp - sma) / (0.015 * mad.replace(0.0, np.nan))


def _macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[pd.Series, pd.Series, pd.Series]:
    ema_f = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    ema_s = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
    line = ema_f - ema_s
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    hist = line - sig
    return line, sig, hist


def _mfi(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series, period: int = 14) -> pd.Series:
    tp = (high + low + close) / 3.0
    mf = tp * volume
    diff = tp.diff()
    pos = mf.where(diff > 0, 0.0).rolling(period, min_periods=period).sum()
    neg = mf.where(diff < 0, 0.0).rolling(period, min_periods=period).sum()
    ratio = pos / neg.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + ratio))


def _adx_dmi(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> tuple[pd.Series, pd.Series, pd.Series]:
    prev_c = close.shift(1)
    tr = pd.concat([(high - low).abs(), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    up = high.diff()
    dn = -low.diff()
    plus_dm = up.where((up > dn) & (up > 0), 0.0)
    minus_dm = dn.where((dn > up) & (dn > 0), 0.0)
    atr_w = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr_w.replace(0.0, np.nan)
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr_w.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = dx.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    return adx, plus_di, minus_di


def _chop(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    prev_c = close.shift(1)
    tr = pd.concat([(high - low).abs(), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    sum_tr = tr.rolling(period, min_periods=period).sum()
    hh = high.rolling(period, min_periods=period).max()
    ll = low.rolling(period, min_periods=period).min()
    rng = (hh - ll).replace(0.0, np.nan)
    return 100.0 * np.log10(sum_tr / rng) / np.log10(float(period))


def _kaufman_er(close: pd.Series, period: int = 20) -> pd.Series:
    change = (close - close.shift(period)).abs()
    vol = close.diff().abs().rolling(period, min_periods=period).sum()
    return change / vol.replace(0.0, np.nan)


def _rolling_pct_rank(s: pd.Series, window: int = 200) -> pd.Series:
    """Strictly causal rolling historical percentile rank in [0, 1]."""
    return s.rolling(window, min_periods=min(50, window)).rank(pct=True)


def add_indicators_to_m15(m15: pd.DataFrame, h1: pd.DataFrame, pct_window: int = 200) -> pd.DataFrame:
    d = m15.copy()
    op, hi, lo, cl, vol = d["open"], d["high"], d["low"], d["close"], d["volume"]

    # Momentum / Oscillators
    d["rsi14"] = _rsi(cl, 14)
    d["cci20"] = _cci(hi, lo, cl, 20)
    macd_l, macd_s, macd_h = _macd(cl, 12, 26, 9)
    d["macd_line"] = macd_l
    d["macd_signal"] = macd_s
    d["macd_hist"] = macd_h
    d["mfi14"] = _mfi(hi, lo, cl, vol, 14)

    # Volume & VWAP
    vol_ma = vol.shift(1).rolling(20, min_periods=20).mean()
    d["rvol20"] = vol / vol_ma.replace(0.0, np.nan)
    tp = (hi + lo + cl) / 3.0
    tp_v = (tp * vol).rolling(96, min_periods=24).sum()
    v_sum = vol.rolling(96, min_periods=24).sum()
    d["vwap96"] = tp_v / v_sum.replace(0.0, np.nan)
    d["vwap_dev_atr"] = (cl - d["vwap96"]) / d["atr"].replace(0.0, np.nan)

    # Volatility & Squeeze
    bb_mid = cl.rolling(20, min_periods=20).mean()
    bb_std = cl.rolling(20, min_periods=20).std(ddof=0)
    d["bb_upper"] = bb_mid + 2.0 * bb_std
    d["bb_lower"] = bb_mid - 2.0 * bb_std
    d["bb_width"] = (d["bb_upper"] - d["bb_lower"]) / bb_mid.replace(0.0, np.nan)
    d["bbw_pct"] = _rolling_pct_rank(d["bb_width"], pct_window)

    kc_mid = cl.ewm(span=20, adjust=False, min_periods=20).mean()
    d["kc_upper"] = kc_mid + 1.5 * d["atr"]
    d["kc_lower"] = kc_mid - 1.5 * d["atr"]
    d["bb_kc_squeeze"] = (d["bb_upper"] < d["kc_upper"]) & (d["bb_lower"] > d["kc_lower"])

    d["atr_pct_rank"] = _rolling_pct_rank(d["atr"] / cl, pct_window)

    # Trend / Regime
    adx, pdi, mdi = _adx_dmi(hi, lo, cl, 14)
    d["adx14"] = adx
    d["plus_di14"] = pdi
    d["minus_di14"] = mdi
    d["chop14"] = _chop(hi, lo, cl, 14)
    d["er20"] = _kaufman_er(cl, 20)

    # Donchian Width
    dc_hi = hi.rolling(20, min_periods=20).max()
    dc_lo = lo.rolling(20, min_periods=20).min()
    d["dc_width"] = (dc_hi - dc_lo) / cl
    d["dc_width_pct"] = _rolling_pct_rank(d["dc_width"], pct_window)

    # M15 EMA20 slope & H1 EMA50/EMA200 asof
    d["ema20"] = cl.ewm(span=20, adjust=False, min_periods=20).mean()
    d["ema20_slope_atr"] = (d["ema20"] - d["ema20"].shift(4)) / d["atr"].replace(0.0, np.nan)

    h1_c = h1["close"]
    h1_ema50 = h1_c.ewm(span=50, adjust=False, min_periods=50).mean()
    h1_ema200 = h1_c.ewm(span=200, adjust=False, min_periods=200).mean()
    h1_trend = np.where(h1_ema50 > h1_ema200, 1.0, np.where(h1_ema50 < h1_ema200, -1.0, 0.0))

    m15_cms = d["close_ms"].to_numpy(np.int64)
    h1_cms = h1["close_ms"].to_numpy(np.int64)
    idx = np.searchsorted(h1_cms, m15_cms, side="right") - 1
    out_trend = np.zeros(len(d), dtype=float)
    valid = idx >= 0
    out_trend[valid] = h1_trend[idx[valid]]
    d["h1_ema_trend"] = out_trend
    return d


def compute_hybrid_features(
    m15_by_sym: dict[str, pd.DataFrame],
    cfg: StrategyLabConfig = StrategyLabConfig(),
    pct_window: int = 200,
) -> dict[str, dict[str, Any]]:
    """Build causal ICT/technical features from direct closed M15 inputs."""
    base = compute_lab_features(m15_by_sym, cfg)
    for sym, bundle in base.items():
        bundle["m15"] = add_indicators_to_m15(bundle["m15"], bundle["h1"], pct_window=pct_window)
    return base
