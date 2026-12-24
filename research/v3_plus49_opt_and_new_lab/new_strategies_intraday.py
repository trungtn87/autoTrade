"""Modular single-symbol intraday strategy library for PLUS49 expansion lab.

Hard rules enforced:
- Every strategy consumes ONLY closed M15 candles (and timeframes resampled strictly
  causally from closed M15 via ``resample_m15_to_tf``).
- NO M1 candles are ever read or used for features or signals.
- Causal HTF context (H4) is merged strictly using confirmed closed H4 bar close
  timestamps (``h4_close_ms <= ltf_close_ms``) via ``merge_asof(direction='backward')``.
- ``INTRADAY_STRATEGY_REGISTRY`` maps ``strategy_id -> callable(symbol, m15_df, params) -> DataFrame``.
"""
from __future__ import annotations

from typing import Any, Callable

import numpy as np
import pandas as pd

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    M1_MS,
    normalize_tf_minutes,
    resample_m15_to_tf,
)

SIGNAL_COLUMNS = [
    "strategy_key",
    "symbol",
    "display_id",
    "timeframe",
    "side",
    "signal_close_ms",
    "ref_entry_price",
    "tp_pct",
    "sl_pct",
]


# ---------------------------------------------------------------------------
# Strictly causal technical indicators (pure numpy / pandas)
# ---------------------------------------------------------------------------
def _bar_open_ms(df: pd.DataFrame) -> np.ndarray:
    idx = pd.DatetimeIndex(df.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    return (idx.as_unit("ns").asi8 // 1_000_000).astype(np.int64)


def _ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False, min_periods=span).mean()


def _rma(s: pd.Series, length: int) -> pd.Series:
    return s.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()


def _true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_close).abs()
    tr3 = (df["low"] - prev_close).abs()
    return pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)


def _atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    return _rma(_true_range(df), length)


def _rsi(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = _rma(gain, length)
    avg_loss = _rma(loss, length)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss != 0.0, 100.0)
    rsi = rsi.where((avg_gain != 0.0) | (avg_loss != 0.0), 50.0)
    return rsi


def _adx(df: pd.DataFrame, length: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    up = high.diff()
    down = -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0.0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0.0), down, 0.0), index=df.index)
    atr = _atr(df, length).replace(0.0, np.nan)
    plus_di = 100.0 * (_rma(plus_dm, length) / atr)
    minus_di = 100.0 * (_rma(minus_dm, length) / atr)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return _rma(dx.fillna(0.0), length)


def _williams_r(df: pd.DataFrame, length: int = 14) -> pd.Series:
    hh = df["high"].rolling(length, min_periods=length).max()
    ll = df["low"].rolling(length, min_periods=length).min()
    rng = (hh - ll).replace(0.0, np.nan)
    return -100.0 * (hh - df["close"]) / rng


def _rolling_vwap_stats(df: pd.DataFrame, window: int) -> tuple[pd.Series, pd.Series]:
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].clip(lower=0.0)
    tpv = tp * vol
    sum_vol = vol.rolling(window, min_periods=window).sum().replace(0.0, np.nan)
    vwap = tpv.rolling(window, min_periods=window).sum() / sum_vol
    std = tp.rolling(window, min_periods=window).std(ddof=0).replace(0.0, np.nan)
    return vwap, std


def _rolling_vwap_vol_weighted_std(df: pd.DataFrame, window: int) -> tuple[pd.Series, pd.Series]:
    """Causal rolling VWAP and price std around VWAP (volume-weighted)."""
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].clip(lower=0.0)
    sum_vol = vol.rolling(window, min_periods=window).sum().replace(0.0, np.nan)
    vwap = (tp * vol).rolling(window, min_periods=window).sum() / sum_vol
    # E[tp^2] - E[tp]^2 using volume weights (numerically clipped >= 0)
    vwap2 = ((tp * tp) * vol).rolling(window, min_periods=window).sum() / sum_vol
    var = (vwap2 - vwap * vwap).clip(lower=0.0)
    std = np.sqrt(var).replace(0.0, np.nan)
    return vwap, std


def _rvol(volume: pd.Series, window: int = 20) -> pd.Series:
    avg_vol = volume.shift(1).rolling(window, min_periods=window).mean().replace(0.0, np.nan)
    return volume / avg_vol


def _rolling_rank_pct(s: pd.Series, window: int) -> pd.Series:
    """Fast strictly causal rolling percentile rank (fraction of values <= current)."""
    arr = s.to_numpy(dtype=np.float64)
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window:
        return pd.Series(out, index=s.index)
    win = np.lib.stride_tricks.sliding_window_view(arr, window)
    last = win[:, -1:]
    valid_row = np.isfinite(win).all(axis=1)
    # Process in chunks to keep memory tiny
    chunk = 8192
    for start in range(0, len(win), chunk):
        end = min(len(win), start + chunk)
        vr = valid_row[start:end]
        if not vr.any():
            continue
        w = win[start:end]
        cur = last[start:end]
        out[window - 1 + start : window - 1 + end] = np.where(vr, (w <= cur).mean(axis=1), np.nan)
    return pd.Series(out, index=s.index)


def _empty_signals() -> pd.DataFrame:
    return pd.DataFrame(columns=SIGNAL_COLUMNS)


def _apply_cooldown(
    indices: np.ndarray,
    sides: np.ndarray,
    cooldown_bars: int,
    same_side_only: bool = False,
) -> list[int]:
    """Strictly causal cooldown filter returning kept positions in ``indices``."""
    kept: list[int] = []
    last_any = -10**9
    last_by_side = {"BUY": -10**9, "SELL": -10**9}
    for pos in range(len(indices)):
        i = int(indices[pos])
        s = str(sides[pos])
        if same_side_only:
            if i - last_by_side[s] < cooldown_bars:
                continue
        else:
            if i - last_any < cooldown_bars:
                continue
        kept.append(pos)
        last_any = i
        last_by_side[s] = i
    return kept


def _build_signals_df(
    *,
    symbol: str,
    timeframe: str,
    strategy_key: str,
    display_id: str,
    close_ms_arr: np.ndarray,
    close_arr: np.ndarray,
    buy_mask: np.ndarray,
    sell_mask: np.ndarray,
    sl_pct_buy: np.ndarray,
    tp_pct_buy: np.ndarray,
    sl_pct_sell: np.ndarray,
    tp_pct_sell: np.ndarray,
    cooldown_bars: int = 4,
    same_side_cooldown: bool = False,
    min_bar_idx: int = 0,
) -> pd.DataFrame:
    n = len(close_ms_arr)
    valid = np.arange(n) >= min_bar_idx
    bm = buy_mask & valid & np.isfinite(sl_pct_buy) & np.isfinite(tp_pct_buy) & (sl_pct_buy > 0) & (tp_pct_buy > 0)
    sm = sell_mask & valid & np.isfinite(sl_pct_sell) & np.isfinite(tp_pct_sell) & (sl_pct_sell > 0) & (tp_pct_sell > 0)
    # Conflict guard: never fire both BUY and SELL on the same bar
    both = bm & sm
    if both.any():
        bm = bm & ~both
        sm = sm & ~both

    idx_buy = np.flatnonzero(bm)
    idx_sell = np.flatnonzero(sm)
    if len(idx_buy) == 0 and len(idx_sell) == 0:
        return _empty_signals()

    all_idx = np.concatenate([idx_buy, idx_sell])
    all_sides = np.concatenate([
        np.full(len(idx_buy), "BUY", dtype=object),
        np.full(len(idx_sell), "SELL", dtype=object),
    ])
    order = np.argsort(all_idx, kind="mergesort")
    all_idx = all_idx[order]
    all_sides = all_sides[order]

    kept = _apply_cooldown(all_idx, all_sides, cooldown_bars=cooldown_bars, same_side_only=same_side_cooldown)
    if not kept:
        return _empty_signals()

    sel_idx = all_idx[kept]
    sel_sides = all_sides[kept]
    is_buy = sel_sides == "BUY"
    tp_out = np.where(is_buy, tp_pct_buy[sel_idx], tp_pct_sell[sel_idx]).astype(np.float64)
    sl_out = np.where(is_buy, sl_pct_buy[sel_idx], sl_pct_sell[sel_idx]).astype(np.float64)

    return pd.DataFrame({
        "strategy_key": strategy_key,
        "symbol": symbol,
        "display_id": display_id,
        "timeframe": timeframe,
        "side": sel_sides.astype(str),
        "signal_close_ms": close_ms_arr[sel_idx].astype(np.int64),
        "ref_entry_price": close_arr[sel_idx].astype(np.float64),
        "tp_pct": tp_out,
        "sl_pct": sl_out,
    })


def _causal_h4_context(
    m15_df: pd.DataFrame,
    ltf_close_ms: np.ndarray,
    ema_fast: int = 20,
    ema_slow: int = 50,
    adx_len: int = 14,
) -> pd.DataFrame:
    """Build causal H4 trend features aligned strictly to closed H4 bars <= ltf_close_ms."""
    h4 = resample_m15_to_tf(m15_df, "H4")
    if len(h4) < max(ema_slow, adx_len) + 5:
        return pd.DataFrame({
            "h4_close": np.full(len(ltf_close_ms), np.nan),
            "h4_ema_fast": np.full(len(ltf_close_ms), np.nan),
            "h4_ema_slow": np.full(len(ltf_close_ms), np.nan),
            "h4_ema_slow_slope": np.full(len(ltf_close_ms), np.nan),
            "h4_adx": np.full(len(ltf_close_ms), np.nan),
        })
    h4_close_ms = _bar_open_ms(h4) + 240 * M1_MS - 1
    ef = _ema(h4["close"], ema_fast)
    es = _ema(h4["close"], ema_slow)
    es_slope = es - es.shift(3)
    h4_adx = _adx(h4, adx_len)
    h4_tbl = pd.DataFrame({
        "h4_close_ms": h4_close_ms.astype(np.int64),
        "h4_close": h4["close"].to_numpy(dtype=np.float64),
        "h4_ema_fast": ef.to_numpy(dtype=np.float64),
        "h4_ema_slow": es.to_numpy(dtype=np.float64),
        "h4_ema_slow_slope": es_slope.to_numpy(dtype=np.float64),
        "h4_adx": h4_adx.to_numpy(dtype=np.float64),
    }).sort_values("h4_close_ms", kind="mergesort")
    ltf_tbl = pd.DataFrame({"ltf_close_ms": ltf_close_ms.astype(np.int64)})
    merged = pd.merge_asof(
        ltf_tbl,
        h4_tbl,
        left_on="ltf_close_ms",
        right_on="h4_close_ms",
        direction="backward",
    )
    return merged


# ---------------------------------------------------------------------------
# Family N1: Rolling VWAP Z-Score Mean-Reversion (M15, 30m, H1)
# ---------------------------------------------------------------------------
def generate_n1_vwap_zscore(
    symbol: str,
    m15_df: pd.DataFrame,
    params: dict[str, Any],
) -> pd.DataFrame:
    tf = str(params["timeframe"])
    tf_min = normalize_tf_minutes(tf)
    df = resample_m15_to_tf(m15_df, tf)
    bars_per_hour = 60 // tf_min
    vwap_hours = int(params.get("vwap_hours", 24))
    vwap_win = int(params.get("vwap_win", vwap_hours * bars_per_hour))
    if len(df) < vwap_win + 30:
        return _empty_signals()

    norm_mode = str(params.get("norm_mode", "std"))
    z_thresh = float(params.get("z_thresh", 2.0))
    adx_max = float(params.get("adx_max", 25.0))
    confirm = str(params.get("confirm", "turn"))  # "turn", "rsi_turn", "reclaim_bar"
    rsi_len = int(params.get("rsi_len", 14))
    rsi_os = float(params.get("rsi_os", 35.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.8))
    sl_floor = float(params.get("sl_floor", 0.006))
    sl_cap = float(params.get("sl_cap", 0.025))
    tp_mode = str(params.get("tp_mode", "rr"))  # "rr" or "vwap"
    rr = float(params.get("rr", 1.8))
    vwap_tp_frac = float(params.get("vwap_tp_frac", 0.85))
    cooldown_bars = int(params.get("cooldown_bars", max(4, 2 * bars_per_hour)))

    close = df["close"]
    open_ = df["open"]
    atr = _atr(df, 14)
    adx = _adx(df, 14)
    rsi = _rsi(close, rsi_len)

    if norm_mode == "vw_std":
        vwap, scale = _rolling_vwap_vol_weighted_std(df, vwap_win)
    elif norm_mode == "atr":
        vwap, _ = _rolling_vwap_stats(df, vwap_win)
        scale = atr.replace(0.0, np.nan)
    else:
        vwap, scale = _rolling_vwap_stats(df, vwap_win)

    z = (close - vwap) / scale
    z_prev = z.shift(1)
    adx_ok = adx < adx_max

    if confirm == "turn":
        buy_cond = adx_ok & (z_prev <= -z_thresh) & (z > z_prev) & (close > open_)
        sell_cond = adx_ok & (z_prev >= z_thresh) & (z < z_prev) & (close < open_)
    elif confirm == "rsi_turn":
        rsi_prev = rsi.shift(1)
        buy_cond = adx_ok & (z_prev <= -z_thresh) & (rsi_prev <= rsi_os) & (rsi > rsi_prev) & (close > open_)
        sell_cond = adx_ok & (z_prev >= z_thresh) & (rsi_prev >= 100.0 - rsi_os) & (rsi < rsi_prev) & (close < open_)
    elif confirm == "reclaim_bar":
        # Current bar reverses past prior close toward VWAP after extreme deviation
        buy_cond = adx_ok & (z_prev <= -z_thresh) & (close > df["close"].shift(1)) & (close > open_) & (z < -0.3)
        sell_cond = adx_ok & (z_prev >= z_thresh) & (close < df["close"].shift(1)) & (close < open_) & (z > 0.3)
    else:
        raise ValueError(f"Unknown N1 confirm mode: {confirm!r}")

    atr_pct = (atr / close).to_numpy(dtype=np.float64)
    sl_pct = np.clip(sl_atr_mult * atr_pct, sl_floor, sl_cap)
    if tp_mode == "vwap":
        dist_vwap = ((vwap - close).abs() / close).to_numpy(dtype=np.float64) * vwap_tp_frac
        tp_pct = np.clip(dist_vwap, np.maximum(sl_pct * 1.0, 0.008), sl_pct * 3.0)
    else:
        tp_pct = sl_pct * rr

    close_ms = _bar_open_ms(df) + tf_min * M1_MS - 1
    return _build_signals_df(
        symbol=symbol,
        timeframe=tf,
        strategy_key=str(params.get("strategy_key", f"{symbol}/N1_{tf}")),
        display_id=str(params.get("display_id", f"N1_{symbol[:3]}_{tf}")),
        close_ms_arr=close_ms,
        close_arr=close.to_numpy(dtype=np.float64),
        buy_mask=buy_cond.fillna(False).to_numpy(dtype=bool),
        sell_mask=sell_cond.fillna(False).to_numpy(dtype=bool),
        sl_pct_buy=sl_pct,
        tp_pct_buy=tp_pct,
        sl_pct_sell=sl_pct,
        tp_pct_sell=tp_pct,
        cooldown_bars=cooldown_bars,
        min_bar_idx=vwap_win + 10,
    )


# ---------------------------------------------------------------------------
# Family N2: Liquidity Sweep / Swing Failure Pattern (SFP) Reversal (30m, H1, H2)
# ---------------------------------------------------------------------------
def generate_n2_sfp_sweep(
    symbol: str,
    m15_df: pd.DataFrame,
    params: dict[str, Any],
) -> pd.DataFrame:
    tf = str(params["timeframe"])
    tf_min = normalize_tf_minutes(tf)
    df = resample_m15_to_tf(m15_df, tf)
    lookback = int(params.get("lookback", 20))
    vol_win = int(params.get("vol_win", 20))
    if len(df) < max(lookback, vol_win) + 30:
        return _empty_signals()

    wick_min = float(params.get("wick_min", 0.45))
    rvol_min = float(params.get("rvol_min", 1.3))
    min_pierce_atr = float(params.get("min_pierce_atr", 0.05))
    min_range_atr = float(params.get("min_range_atr", 0.5))
    sl_mode = str(params.get("sl_mode", "struct"))  # "struct" or "atr"
    sl_atr_buf = float(params.get("sl_atr_buf", 0.25))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    sl_floor = float(params.get("sl_floor", 0.006))
    sl_cap = float(params.get("sl_cap", 0.025))
    rr = float(params.get("rr", 2.0))
    use_rsi_filter = bool(params.get("use_rsi_filter", False))
    rsi_extreme = float(params.get("rsi_extreme", 40.0))
    cooldown_bars = int(params.get("cooldown_bars", 6))

    high = df["high"]
    low = df["low"]
    open_ = df["open"]
    close = df["close"]
    atr = _atr(df, 14)
    rvol = _rvol(df["volume"], vol_win)
    prev_hh = high.shift(1).rolling(lookback, min_periods=lookback).max()
    prev_ll = low.shift(1).rolling(lookback, min_periods=lookback).min()

    bar_rng = (high - low).replace(0.0, np.nan)
    lower_wick = (np.minimum(open_, close) - low) / bar_rng
    upper_wick = (high - np.maximum(open_, close)) / bar_rng

    rng_ok = (high - low) >= (min_range_atr * atr)
    vol_ok = rvol >= rvol_min

    # Optional RSI exhaustion guard on prior/current extreme
    if use_rsi_filter:
        rsi = _rsi(close, 14)
        rsi_buy_ok = (rsi.shift(1) <= rsi_extreme) | (rsi <= rsi_extreme + 8.0)
        rsi_sell_ok = (rsi.shift(1) >= 100.0 - rsi_extreme) | (rsi >= 100.0 - rsi_extreme - 8.0)
    else:
        rsi_buy_ok = pd.Series(True, index=df.index)
        rsi_sell_ok = pd.Series(True, index=df.index)

    buy_cond = (
        (low < prev_ll - min_pierce_atr * atr)
        & (close > prev_ll)
        & (lower_wick >= wick_min)
        & vol_ok
        & rng_ok
        & rsi_buy_ok
    )
    sell_cond = (
        (high > prev_hh + min_pierce_atr * atr)
        & (close < prev_hh)
        & (upper_wick >= wick_min)
        & vol_ok
        & rng_ok
        & rsi_sell_ok
    )

    atr_arr = atr.to_numpy(dtype=np.float64)
    close_arr = close.to_numpy(dtype=np.float64)
    if sl_mode == "struct":
        raw_buy_sl = (close_arr - (low.to_numpy(dtype=np.float64) - sl_atr_buf * atr_arr)) / close_arr
        raw_sell_sl = ((high.to_numpy(dtype=np.float64) + sl_atr_buf * atr_arr) - close_arr) / close_arr
        sl_buy = np.clip(raw_buy_sl, sl_floor, sl_cap)
        sl_sell = np.clip(raw_sell_sl, sl_floor, sl_cap)
    else:
        sl_atr = np.clip(sl_atr_mult * atr_arr / close_arr, sl_floor, sl_cap)
        sl_buy = sl_atr
        sl_sell = sl_atr

    tp_buy = sl_buy * rr
    tp_sell = sl_sell * rr

    close_ms = _bar_open_ms(df) + tf_min * M1_MS - 1
    return _build_signals_df(
        symbol=symbol,
        timeframe=tf,
        strategy_key=str(params.get("strategy_key", f"{symbol}/N2_{tf}")),
        display_id=str(params.get("display_id", f"N2_{symbol[:3]}_{tf}")),
        close_ms_arr=close_ms,
        close_arr=close_arr,
        buy_mask=buy_cond.fillna(False).to_numpy(dtype=bool),
        sell_mask=sell_cond.fillna(False).to_numpy(dtype=bool),
        sl_pct_buy=sl_buy,
        tp_pct_buy=tp_buy,
        sl_pct_sell=sl_sell,
        tp_pct_sell=tp_sell,
        cooldown_bars=cooldown_bars,
        min_bar_idx=max(lookback, vol_win) + 10,
    )


# ---------------------------------------------------------------------------
# Family N3: Volatility Squeeze -> Volume-Thrust Breakout (30m, H2)
# ---------------------------------------------------------------------------
def generate_n3_squeeze_breakout(
    symbol: str,
    m15_df: pd.DataFrame,
    params: dict[str, Any],
) -> pd.DataFrame:
    tf = str(params["timeframe"])
    tf_min = normalize_tf_minutes(tf)
    df = resample_m15_to_tf(m15_df, tf)
    bb_len = int(params.get("bb_len", 20))
    pct_win = int(params.get("pct_win", 100))
    if len(df) < max(bb_len, pct_win) + 30:
        return _empty_signals()

    squeeze_mode = str(params.get("squeeze_mode", "bb_kc"))  # "bb_kc" or "bbw_pct"
    bb_mult = float(params.get("bb_mult", 2.0))
    kc_mult = float(params.get("kc_mult", 1.5))
    bbw_pct_max = float(params.get("bbw_pct_max", 0.25))
    min_squeeze_bars = int(params.get("min_squeeze_bars", 4))
    body_min = float(params.get("body_min", 0.50))
    rvol_min = float(params.get("rvol_min", 1.4))
    use_ema_trend = bool(params.get("use_ema_trend", False))
    ema_fast_len = int(params.get("ema_fast", 20))
    ema_slow_len = int(params.get("ema_slow", 50))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    sl_floor = float(params.get("sl_floor", 0.006))
    sl_cap = float(params.get("sl_cap", 0.025))
    rr = float(params.get("rr", 2.2))
    cooldown_bars = int(params.get("cooldown_bars", 6))

    close = df["close"]
    open_ = df["open"]
    high = df["high"]
    low = df["low"]

    mid = close.rolling(bb_len, min_periods=bb_len).mean()
    std = close.rolling(bb_len, min_periods=bb_len).std(ddof=0)
    bb_upper = mid + bb_mult * std
    bb_lower = mid - bb_mult * std

    atr_bb = _atr(df, bb_len)
    atr_14 = _atr(df, 14)
    kc_mid = _ema(close, bb_len)
    kc_upper = kc_mid + kc_mult * atr_bb
    kc_lower = kc_mid - kc_mult * atr_bb

    if squeeze_mode == "bb_kc":
        is_sq = (bb_upper < kc_upper) & (bb_lower > kc_lower)
    elif squeeze_mode == "bbw_pct":
        bbw = (bb_upper - bb_lower) / mid.replace(0.0, np.nan)
        bbw_rank = _rolling_rank_pct(bbw, pct_win)
        is_sq = bbw_rank <= bbw_pct_max
    else:
        raise ValueError(f"Unknown N3 squeeze_mode: {squeeze_mode!r}")

    # At least min_squeeze_bars consecutive squeeze bars ending at prior bar i-1
    sq_prev_count = is_sq.astype(np.float64).shift(1).rolling(min_squeeze_bars, min_periods=min_squeeze_bars).sum()
    was_squeezed = sq_prev_count >= min_squeeze_bars

    bar_rng = (high - low).replace(0.0, np.nan)
    body_ratio = (close - open_).abs() / bar_rng
    rvol = _rvol(df["volume"], 20)
    thrust_ok = (body_ratio >= body_min) & (rvol >= rvol_min)

    if use_ema_trend:
        ef = _ema(close, ema_fast_len)
        es = _ema(close, ema_slow_len)
        trend_buy = ef > es
        trend_sell = ef < es
    else:
        trend_buy = pd.Series(True, index=df.index)
        trend_sell = pd.Series(True, index=df.index)

    buy_cond = was_squeezed & (close > bb_upper) & (close > open_) & thrust_ok & trend_buy
    sell_cond = was_squeezed & (close < bb_lower) & (close < open_) & thrust_ok & trend_sell

    close_arr = close.to_numpy(dtype=np.float64)
    atr_pct = atr_14.to_numpy(dtype=np.float64) / close_arr
    sl_pct = np.clip(sl_atr_mult * atr_pct, sl_floor, sl_cap)
    tp_pct = sl_pct * rr

    close_ms = _bar_open_ms(df) + tf_min * M1_MS - 1
    return _build_signals_df(
        symbol=symbol,
        timeframe=tf,
        strategy_key=str(params.get("strategy_key", f"{symbol}/N3_{tf}")),
        display_id=str(params.get("display_id", f"N3_{symbol[:3]}_{tf}")),
        close_ms_arr=close_ms,
        close_arr=close_arr,
        buy_mask=buy_cond.fillna(False).to_numpy(dtype=bool),
        sell_mask=sell_cond.fillna(False).to_numpy(dtype=bool),
        sl_pct_buy=sl_pct,
        tp_pct_buy=tp_pct,
        sl_pct_sell=sl_pct,
        tp_pct_sell=tp_pct,
        cooldown_bars=cooldown_bars,
        min_bar_idx=max(bb_len, pct_win if squeeze_mode == "bbw_pct" else ema_slow_len) + 10,
    )


# ---------------------------------------------------------------------------
# Family N4: Deep Trend Pullback Exhaustion (30m, H1) with causal H4 trend
# ---------------------------------------------------------------------------
def generate_n4_trend_pullback(
    symbol: str,
    m15_df: pd.DataFrame,
    params: dict[str, Any],
) -> pd.DataFrame:
    tf = str(params["timeframe"])
    tf_min = normalize_tf_minutes(tf)
    df = resample_m15_to_tf(m15_df, tf)
    if len(df) < 120:
        return _empty_signals()

    h4_fast = int(params.get("h4_ema_fast", 20))
    h4_slow = int(params.get("h4_ema_slow", 50))
    h4_adx_min = float(params.get("h4_adx_min", 0.0))
    require_h4_price = bool(params.get("require_h4_price", True))
    osc = str(params.get("osc", "rsi4"))  # "rsi4" or "willr14"
    osc_os = float(params.get("osc_os", 20.0))  # for rsi4: <= osc_os; for willr14: <= -100+osc_os (e.g. -85 when 15)
    exh_window = int(params.get("exh_window", 2))  # exhaustion seen in last exh_window closed bars [i-exh_window..i-1]
    reclaim = str(params.get("reclaim", "prev_hl"))  # "prev_hl" or "ema10"
    sl_mode = str(params.get("sl_mode", "atr"))  # "atr" or "pullback"
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    sl_floor = float(params.get("sl_floor", 0.006))
    sl_cap = float(params.get("sl_cap", 0.025))
    rr = float(params.get("rr", 2.0))
    cooldown_bars = int(params.get("cooldown_bars", 8))

    close = df["close"]
    open_ = df["open"]
    high = df["high"]
    low = df["low"]
    atr = _atr(df, 14)

    close_ms = _bar_open_ms(df) + tf_min * M1_MS - 1
    ctx = _causal_h4_context(m15_df, close_ms, ema_fast=h4_fast, ema_slow=h4_slow, adx_len=14)
    h4_ef = pd.Series(ctx["h4_ema_fast"].to_numpy(dtype=np.float64), index=df.index)
    h4_es = pd.Series(ctx["h4_ema_slow"].to_numpy(dtype=np.float64), index=df.index)
    h4_cl = pd.Series(ctx["h4_close"].to_numpy(dtype=np.float64), index=df.index)
    h4_adx = pd.Series(ctx["h4_adx"].to_numpy(dtype=np.float64), index=df.index)

    up_trend = (h4_ef > h4_es) & (h4_adx >= h4_adx_min)
    dn_trend = (h4_ef < h4_es) & (h4_adx >= h4_adx_min)
    if require_h4_price:
        up_trend = up_trend & (h4_cl > h4_es)
        dn_trend = dn_trend & (h4_cl < h4_es)

    if osc == "rsi4":
        ind = _rsi(close, 4)
        os_hit = ind <= osc_os
        ob_hit = ind >= (100.0 - osc_os)
    elif osc == "willr14":
        ind = _williams_r(df, 14)
        os_hit = ind <= (-100.0 + osc_os)
        ob_hit = ind >= (-osc_os)
    else:
        raise ValueError(f"Unknown N4 osc: {osc!r}")

    recent_os = os_hit.shift(1).rolling(exh_window, min_periods=1).max() > 0.5
    recent_ob = ob_hit.shift(1).rolling(exh_window, min_periods=1).max() > 0.5

    if reclaim == "prev_hl":
        reclaim_buy = (close > high.shift(1)) & (close > open_)
        reclaim_sell = (close < low.shift(1)) & (close < open_)
    elif reclaim == "ema10":
        ema10 = _ema(close, 10)
        reclaim_buy = (close > ema10) & (close.shift(1) <= ema10.shift(1)) & (close > open_)
        reclaim_sell = (close < ema10) & (close.shift(1) >= ema10.shift(1)) & (close < open_)
    else:
        raise ValueError(f"Unknown N4 reclaim: {reclaim!r}")

    buy_cond = up_trend & recent_os & reclaim_buy
    sell_cond = dn_trend & recent_ob & reclaim_sell

    close_arr = close.to_numpy(dtype=np.float64)
    atr_arr = atr.to_numpy(dtype=np.float64)
    if sl_mode == "pullback":
        pb_low = low.rolling(exh_window + 1, min_periods=1).min().to_numpy(dtype=np.float64)
        pb_high = high.rolling(exh_window + 1, min_periods=1).max().to_numpy(dtype=np.float64)
        sl_buy = np.clip((close_arr - (pb_low - 0.2 * atr_arr)) / close_arr, sl_floor, sl_cap)
        sl_sell = np.clip(((pb_high + 0.2 * atr_arr) - close_arr) / close_arr, sl_floor, sl_cap)
    else:
        sl_atr = np.clip(sl_atr_mult * atr_arr / close_arr, sl_floor, sl_cap)
        sl_buy = sl_atr
        sl_sell = sl_atr

    tp_buy = sl_buy * rr
    tp_sell = sl_sell * rr

    return _build_signals_df(
        symbol=symbol,
        timeframe=tf,
        strategy_key=str(params.get("strategy_key", f"{symbol}/N4_{tf}")),
        display_id=str(params.get("display_id", f"N4_{symbol[:3]}_{tf}")),
        close_ms_arr=close_ms,
        close_arr=close_arr,
        buy_mask=buy_cond.fillna(False).to_numpy(dtype=bool),
        sell_mask=sell_cond.fillna(False).to_numpy(dtype=bool),
        sl_pct_buy=sl_buy,
        tp_pct_buy=tp_buy,
        sl_pct_sell=sl_sell,
        tp_pct_sell=tp_sell,
        cooldown_bars=cooldown_bars,
        min_bar_idx=30,
    )


# ---------------------------------------------------------------------------
# Strategy Registry (used by Step 3 for full 3y + HOLD evaluation)
# ---------------------------------------------------------------------------
StrategyCallable = Callable[[str, pd.DataFrame, dict[str, Any]], pd.DataFrame]

INTRADAY_STRATEGY_REGISTRY: dict[str, StrategyCallable] = {
    "N1_VWAP_ZSCORE": generate_n1_vwap_zscore,
    "N2_SFP_SWEEP": generate_n2_sfp_sweep,
    "N3_SQUEEZE_BREAKOUT": generate_n3_squeeze_breakout,
    "N4_TREND_PULLBACK": generate_n4_trend_pullback,
}
