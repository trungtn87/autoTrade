"""Genuinely differentiated single-symbol swing strategies (N5-N8) on closed M15 -> H2/H4/H6/H8 candles.

Hard guarantees:
- Consumes ONLY closed M15 OHLCV resampled strictly causally via `resample_m15_to_tf`.
- ZERO M1 feature usage, ZERO lookahead, ZERO future normalization.
- All indicators use backward-looking rolling/EWM windows on closed bars.
- Every strategy returns a canonical signal DataFrame compatible with `simulate_signals`.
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

SignalFn = Callable[[str, pd.DataFrame, dict[str, Any]], pd.DataFrame]

EMPTY_SIGNAL_COLS = [
    "symbol",
    "strategy_key",
    "display_id",
    "source_group",
    "timeframe",
    "side",
    "signal_close_ms",
    "ref_entry_price",
    "tp_pct",
    "sl_pct",
]


# ---------------------------------------------------------------------------
# Strictly causal technical primitives (closed bars only)
# ---------------------------------------------------------------------------
def _true_range(df: pd.DataFrame) -> pd.Series:
    prev_c = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_c).abs()
    tr3 = (df["low"] - prev_c).abs()
    return pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = _true_range(df)
    return tr.ewm(alpha=1.0 / float(period), adjust=False, min_periods=period).mean()


def _ema(s: pd.Series, period: int) -> pd.Series:
    return s.ewm(span=period, adjust=False, min_periods=period).mean()


def _sma(s: pd.Series, period: int) -> pd.Series:
    return s.rolling(period, min_periods=period).mean()


def _rvol(df: pd.DataFrame, period: int = 20) -> pd.Series:
    # Strictly compare current volume against prior `period` closed bars
    base = df["volume"].rolling(period, min_periods=period).mean().shift(1)
    return df["volume"] / base.replace(0.0, np.nan)


def _choppiness(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr_sum = _true_range(df).rolling(period, min_periods=period).sum()
    hh = df["high"].rolling(period, min_periods=period).max()
    ll = df["low"].rolling(period, min_periods=period).min()
    rng = (hh - ll).replace(0.0, np.nan)
    ratio = (tr_sum / rng).clip(lower=1e-9)
    return 100.0 * np.log10(ratio) / np.log10(float(period))


def _efficiency_ratio(close: pd.Series, period: int = 14) -> pd.Series:
    net_chg = (close - close.shift(period)).abs()
    path = close.diff().abs().rolling(period, min_periods=period).sum().replace(0.0, np.nan)
    return (net_chg / path).clip(0.0, 1.0)


def _apply_cooldown(buy_mask: np.ndarray, sell_mask: np.ndarray, cooldown_bars: int) -> list[tuple[int, str]]:
    """Strictly causal sequential cooldown filter returning (bar_idx, side) events."""
    n = len(buy_mask)
    events: list[tuple[int, str]] = []
    last_idx = -10**9
    for i in range(n):
        b = bool(buy_mask[i])
        s = bool(sell_mask[i])
        if b == s:
            # Skip simultaneous ambiguous or empty signals
            continue
        if (i - last_idx) < cooldown_bars:
            continue
        events.append((i, "BUY" if b else "SELL"))
        last_idx = i
    return events


def _bars_close_ms(df: pd.DataFrame, tf: str) -> np.ndarray:
    tf_ms = normalize_tf_minutes(tf) * M1_MS
    open_ms = (pd.DatetimeIndex(df.index).as_unit("ns").asi8 // 1_000_000).astype(np.int64)
    return open_ms + tf_ms - 1


def _build_signals_from_events(
    *,
    symbol: str,
    df: pd.DataFrame,
    tf: str,
    events: list[tuple[int, str]],
    atr_arr: np.ndarray,
    params: dict[str, Any],
    default_strategy_key: str,
    default_tp_arr: np.ndarray | None = None,
) -> pd.DataFrame:
    if not events:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)

    close_ms = _bars_close_ms(df, tf)
    closes = df["close"].to_numpy(dtype=np.float64)

    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    sl_min = float(params.get("sl_min", 0.010))
    sl_max = float(params.get("sl_max", 0.035))
    rr = float(params.get("rr", 2.0))
    skey = str(params.get("strategy_key", default_strategy_key))
    disp = str(params.get("display_id", skey))
    sgrp = str(params.get("source_group", "NEW_SWING"))

    rows: list[dict[str, Any]] = []
    for idx, side in events:
        c = float(closes[idx])
        a = float(atr_arr[idx])
        if not (np.isfinite(c) and c > 0.0 and np.isfinite(a) and a > 0.0):
            continue
        sl_pct = float(np.clip(sl_atr_mult * a / c, sl_min, sl_max))
        if default_tp_arr is not None:
            raw_tp = float(default_tp_arr[idx])
            if not np.isfinite(raw_tp) or raw_tp <= 0.0:
                continue
            tp_pct = float(np.clip(raw_tp, sl_pct * 1.0, sl_pct * 3.0))
        else:
            tp_pct = sl_pct * rr
        rows.append(
            {
                "symbol": symbol,
                "strategy_key": skey,
                "display_id": disp,
                "source_group": sgrp,
                "timeframe": tf,
                "side": side,
                "signal_close_ms": int(close_ms[idx]),
                "ref_entry_price": c,
                "tp_pct": tp_pct,
                "sl_pct": sl_pct,
            }
        )
    if not rows:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)
    return pd.DataFrame(rows)


def _apply_optional_htf_filter(
    df: pd.DataFrame,
    m15_df: pd.DataFrame,
    tf: str,
    buy_mask: np.ndarray,
    sell_mask: np.ndarray,
    htf_mode: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal trend context filter mapped by confirmed closed bar close timestamp."""
    if not htf_mode or htf_mode == "none":
        return buy_mask, sell_mask

    if htf_mode == "ema50":
        e = _ema(df["close"], 50).to_numpy(dtype=np.float64)
        c = df["close"].to_numpy(dtype=np.float64)
        valid = np.isfinite(e)
        return buy_mask & valid & (c > e), sell_mask & valid & (c < e)
    if htf_mode == "ema100":
        e = _ema(df["close"], 100).to_numpy(dtype=np.float64)
        c = df["close"].to_numpy(dtype=np.float64)
        valid = np.isfinite(e)
        return buy_mask & valid & (c > e), sell_mask & valid & (c < e)
    if htf_mode == "counter_ema50":
        e = _ema(df["close"], 50).to_numpy(dtype=np.float64)
        c = df["close"].to_numpy(dtype=np.float64)
        valid = np.isfinite(e)
        return buy_mask & valid & (c < e), sell_mask & valid & (c > e)

    if htf_mode in ("d1_ema20", "d1_ema50"):
        span = 20 if htf_mode == "d1_ema20" else 50
        d1 = resample_m15_to_tf(m15_df, "D1")
        if len(d1) < span + 2:
            return np.zeros_like(buy_mask, dtype=bool), np.zeros_like(sell_mask, dtype=bool)
        d1_close_ms = _bars_close_ms(d1, "D1")
        d1_c = d1["close"].to_numpy(dtype=np.float64)
        d1_e = _ema(d1["close"], span).to_numpy(dtype=np.float64)
        d1_dir = np.where(np.isfinite(d1_e), np.where(d1_c > d1_e, 1, -1), 0)

        tf_close_ms = _bars_close_ms(df, tf)
        # Only use D1 bars strictly closed at or before current TF bar close
        pos = np.searchsorted(d1_close_ms, tf_close_ms, side="right") - 1
        ctx = np.where(pos >= 0, d1_dir[np.clip(pos, 0, len(d1_dir) - 1)], 0)
        return buy_mask & (ctx > 0), sell_mask & (ctx < 0)

    return buy_mask, sell_mask


# ---------------------------------------------------------------------------
# Family N5: Pure Price-Action Range Contraction Breakout (NR7 / Inside Bar)
# ---------------------------------------------------------------------------
def n5_range_contraction_breakout(symbol: str, m15_df: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
    """NR7 / Inside-Bar volatility compression breakout with body & causal volume confirmation."""
    tf = str(params.get("timeframe", "H4"))
    df = resample_m15_to_tf(m15_df, tf)
    min_bars = max(35, int(params.get("atr_len", 14)) + 25)
    if len(df) < min_bars:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)

    mode = str(params.get("mode", "nr"))  # "nr", "ib", "nr_vol"
    nr_len = int(params.get("nr_len", 7))
    comp_bars = int(params.get("comp_bars", 1))  # 1 or 2 consecutive compression bars
    body_min = float(params.get("body_min", 0.55))
    rvol_min = float(params.get("rvol_min", 1.15))
    rvol_len = int(params.get("rvol_len", 20))
    atr_len = int(params.get("atr_len", 14))
    cooldown = int(params.get("cooldown_bars", 4))
    close_loc_min = float(params.get("close_loc_min", 0.65))
    trend_filter = str(params.get("trend_filter", "none"))
    side_mode = str(params.get("side_mode", "both"))
    range_cap_atr = float(params.get("range_cap_atr", 0.0))  # 0 disables cap

    op = df["open"].to_numpy(dtype=np.float64)
    hi = df["high"].to_numpy(dtype=np.float64)
    lo = df["low"].to_numpy(dtype=np.float64)
    cl = df["close"].to_numpy(dtype=np.float64)
    rng = hi - lo
    safe_rng = np.where(rng > 0.0, rng, np.nan)
    body = np.abs(cl - op)
    body_ratio = body / safe_rng
    close_loc_buy = (cl - lo) / safe_rng
    close_loc_sell = (hi - cl) / safe_rng

    atr_s = _atr(df, atr_len)
    atr_arr = atr_s.to_numpy(dtype=np.float64)
    rvol_arr = _rvol(df, rvol_len).to_numpy(dtype=np.float64)

    rng_s = pd.Series(rng, index=df.index)
    hi_s = df["high"]
    lo_s = df["low"]

    if mode in ("nr", "nr_vol"):
        # Prior bar t-1 is narrowest range of rolling nr_len bars ending at t-1
        is_nr = (rng_s <= rng_s.rolling(nr_len, min_periods=nr_len).min())
        if comp_bars == 1:
            comp_ok = is_nr.shift(1, fill_value=False).to_numpy(dtype=bool)
            brk_hi = hi_s.shift(1).to_numpy(dtype=np.float64)
            brk_lo = lo_s.shift(1).to_numpy(dtype=np.float64)
        else:
            # At least `comp_bars` of previous `comp_bars` bars are in bottom 30% of nr_len range OR one NR + tight bar
            pct_rank = rng_s.rolling(nr_len, min_periods=nr_len).apply(
                lambda x: float(np.mean(x <= x[-1])), raw=True
            )
            tight = (pct_rank <= 0.35)
            comp_ok = (
                is_nr.shift(1, fill_value=False) | is_nr.shift(2, fill_value=False)
            ) & (tight.shift(1, fill_value=False) & tight.shift(2, fill_value=False))
            comp_ok = comp_ok.to_numpy(dtype=bool)
            brk_hi = hi_s.rolling(2, min_periods=2).max().shift(1).to_numpy(dtype=np.float64)
            brk_lo = lo_s.rolling(2, min_periods=2).min().shift(1).to_numpy(dtype=np.float64)
    elif mode == "ib":
        # Inside bar compression: mother bar at t-2, inside bar at t-1 (or 2 inside bars: mother at t-3)
        if comp_bars <= 1:
            ib1 = (hi_s.shift(1) <= hi_s.shift(2)) & (lo_s.shift(1) >= lo_s.shift(2))
            comp_ok = ib1.fillna(False).to_numpy(dtype=bool)
            brk_hi = hi_s.shift(2).to_numpy(dtype=np.float64)
            brk_lo = lo_s.shift(2).to_numpy(dtype=np.float64)
        else:
            ib1 = (hi_s.shift(1) <= hi_s.shift(3)) & (lo_s.shift(1) >= lo_s.shift(3))
            ib2 = (hi_s.shift(2) <= hi_s.shift(3)) & (lo_s.shift(2) >= lo_s.shift(3))
            comp_ok = (ib1 & ib2).fillna(False).to_numpy(dtype=bool)
            brk_hi = hi_s.shift(3).to_numpy(dtype=np.float64)
            brk_lo = lo_s.shift(3).to_numpy(dtype=np.float64)
    else:
        raise ValueError(f"Unknown N5 mode: {mode!r}")

    valid = np.isfinite(atr_arr) & np.isfinite(rvol_arr) & np.isfinite(brk_hi) & np.isfinite(brk_lo) & np.isfinite(body_ratio)
    conf = valid & comp_ok & (body_ratio >= body_min) & (rvol_arr >= rvol_min)
    if range_cap_atr > 0.0:
        conf = conf & (rng <= range_cap_atr * atr_arr)

    buy_mask = conf & (cl > op) & (cl > brk_hi)
    sell_mask = conf & (cl < op) & (cl < brk_lo)

    if mode == "nr_vol":
        buy_mask = buy_mask & (close_loc_buy >= close_loc_min)
        sell_mask = sell_mask & (close_loc_sell >= close_loc_min)

    buy_mask, sell_mask = _apply_optional_htf_filter(df, m15_df, tf, buy_mask, sell_mask, trend_filter)
    if side_mode == "long":
        sell_mask = np.zeros_like(sell_mask, dtype=bool)
    elif side_mode == "short":
        buy_mask = np.zeros_like(buy_mask, dtype=bool)

    events = _apply_cooldown(buy_mask, sell_mask, cooldown)
    return _build_signals_from_events(
        symbol=symbol,
        df=df,
        tf=tf,
        events=events,
        atr_arr=atr_arr,
        params=params,
        default_strategy_key=f"{symbol}/N5_{tf}",
    )


# ---------------------------------------------------------------------------
# Family N6: Choppiness / Efficiency-Ratio Adaptive Band Mean-Reversion
# ---------------------------------------------------------------------------
def n6_chop_band_mean_reversion(symbol: str, m15_df: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
    """Ranging-regime (high CHOP or low ER) outer BB/KC band fade on rejection/reversal close."""
    tf = str(params.get("timeframe", "H4"))
    df = resample_m15_to_tf(m15_df, tf)
    band_len = int(params.get("band_len", 20))
    atr_len = int(params.get("atr_len", 14))
    reg_len = int(params.get("reg_len", 14))
    min_bars = max(40, band_len + reg_len + 15)
    if len(df) < min_bars:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)

    regime = str(params.get("regime", "chop"))  # "chop", "er", "both"
    chop_min = float(params.get("chop_min", 58.0))
    er_max = float(params.get("er_max", 0.28))
    band_type = str(params.get("band_type", "bb"))  # "bb", "kc"
    band_mult = float(params.get("band_mult", 2.0))
    confirm = str(params.get("confirm", "reject"))  # "reject", "two_bar"
    wick_min = float(params.get("wick_min", 0.45))
    body_min = float(params.get("body_min", 0.0))
    cooldown = int(params.get("cooldown_bars", 4))
    tp_mode = str(params.get("tp_mode", "rr"))  # "rr", "mid"
    side_mode = str(params.get("side_mode", "both"))
    reg_shift = int(params.get("reg_shift", 1))  # 1 = confirm regime before pierce bar

    op = df["open"].to_numpy(dtype=np.float64)
    hi = df["high"].to_numpy(dtype=np.float64)
    lo = df["low"].to_numpy(dtype=np.float64)
    cl = df["close"].to_numpy(dtype=np.float64)
    rng = hi - lo
    safe_rng = np.where(rng > 0.0, rng, np.nan)
    body_ratio = np.abs(cl - op) / safe_rng

    atr_s = _atr(df, atr_len)
    atr_arr = atr_s.to_numpy(dtype=np.float64)

    if band_type == "bb":
        mid_s = _sma(df["close"], band_len)
        std_s = df["close"].rolling(band_len, min_periods=band_len).std(ddof=0)
        up_s = mid_s + band_mult * std_s
        dn_s = mid_s - band_mult * std_s
    elif band_type == "kc":
        mid_s = _ema(df["close"], band_len)
        up_s = mid_s + band_mult * atr_s
        dn_s = mid_s - band_mult * atr_s
    else:
        raise ValueError(f"Unknown N6 band_type: {band_type!r}")

    mid = mid_s.to_numpy(dtype=np.float64)
    up = up_s.to_numpy(dtype=np.float64)
    dn = dn_s.to_numpy(dtype=np.float64)

    chop_s = _choppiness(df, reg_len).shift(reg_shift)
    er_s = _efficiency_ratio(df["close"], reg_len).shift(reg_shift)
    chop_arr = chop_s.to_numpy(dtype=np.float64)
    er_arr = er_s.to_numpy(dtype=np.float64)

    if regime == "chop":
        reg_ok = np.isfinite(chop_arr) & (chop_arr >= chop_min)
    elif regime == "er":
        reg_ok = np.isfinite(er_arr) & (er_arr <= er_max)
    elif regime == "both":
        reg_ok = np.isfinite(chop_arr) & np.isfinite(er_arr) & (chop_arr >= chop_min) & (er_arr <= er_max)
    else:
        raise ValueError(f"Unknown N6 regime: {regime!r}")

    valid = reg_ok & np.isfinite(atr_arr) & np.isfinite(up) & np.isfinite(dn) & np.isfinite(mid)

    if confirm == "reject":
        # Lower/upper band sweep & rejection close back inside
        buy_wick = (cl - lo) / safe_rng
        sell_wick = (hi - cl) / safe_rng
        buy_mask = valid & (lo <= dn) & (cl > dn) & (cl < mid) & (cl > op) & (buy_wick >= wick_min) & (body_ratio >= body_min)
        sell_mask = valid & (hi >= up) & (cl < up) & (cl > mid) & (cl < op) & (sell_wick >= wick_min) & (body_ratio >= body_min)
    elif confirm == "two_bar":
        prev_lo = df["low"].shift(1).to_numpy(dtype=np.float64)
        prev_hi = df["high"].shift(1).to_numpy(dtype=np.float64)
        prev_dn = dn_s.shift(1).to_numpy(dtype=np.float64)
        prev_up = up_s.shift(1).to_numpy(dtype=np.float64)
        prev_cl = df["close"].shift(1).to_numpy(dtype=np.float64)
        buy_mask = (
            valid
            & np.isfinite(prev_dn)
            & (prev_lo <= prev_dn)
            & (cl > dn)
            & (cl < mid)
            & (cl > op)
            & (cl > prev_cl)
            & (body_ratio >= body_min)
        )
        sell_mask = (
            valid
            & np.isfinite(prev_up)
            & (prev_hi >= prev_up)
            & (cl < up)
            & (cl > mid)
            & (cl < op)
            & (cl < prev_cl)
            & (body_ratio >= body_min)
        )
    else:
        raise ValueError(f"Unknown N6 confirm: {confirm!r}")

    if side_mode == "long":
        sell_mask = np.zeros_like(sell_mask, dtype=bool)
    elif side_mode == "short":
        buy_mask = np.zeros_like(buy_mask, dtype=bool)

    default_tp_arr = None
    if tp_mode == "mid":
        # Distance to band midline as fraction of close price
        default_tp_arr = np.abs(mid - cl) / np.where(cl > 0.0, cl, np.nan)

    events = _apply_cooldown(buy_mask, sell_mask, cooldown)
    return _build_signals_from_events(
        symbol=symbol,
        df=df,
        tf=tf,
        events=events,
        atr_arr=atr_arr,
        params=params,
        default_strategy_key=f"{symbol}/N6_{tf}",
        default_tp_arr=default_tp_arr,
    )


# ---------------------------------------------------------------------------
# Family N7: Impulse Bar + Shallow Flag Continuation
# ---------------------------------------------------------------------------
def n7_impulse_flag_continuation(symbol: str, m15_df: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
    """Strong impulse bar + 1..3 shallow lower-volume pullback bars holding >hold_frac -> continuation close."""
    tf = str(params.get("timeframe", "H4"))
    df = resample_m15_to_tf(m15_df, tf)
    atr_len = int(params.get("atr_len", 14))
    rvol_len = int(params.get("rvol_len", 20))
    min_bars = max(40, rvol_len + atr_len + 10)
    if len(df) < min_bars:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)

    imp_atr_mult = float(params.get("imp_atr_mult", 1.4))
    imp_body_min = float(params.get("imp_body_min", 0.55))
    imp_rvol_min = float(params.get("imp_rvol_min", 1.3))
    max_pb_bars = int(params.get("max_pb_bars", 3))  # 1, 2, or 3
    min_pb_bars = int(params.get("min_pb_bars", 1))
    hold_frac = float(params.get("hold_frac", 0.50))
    pb_vol_ratio = float(params.get("pb_vol_ratio", 0.95))
    cont_mode = str(params.get("cont_mode", "prev_hl"))  # "prev_hl", "imp_cl", "dir_close"
    hold_mode = str(params.get("hold_mode", "close"))  # "close", "wick"
    cooldown = int(params.get("cooldown_bars", 4))
    trend_filter = str(params.get("trend_filter", "none"))
    side_mode = str(params.get("side_mode", "both"))

    op = df["open"].to_numpy(dtype=np.float64)
    hi = df["high"].to_numpy(dtype=np.float64)
    lo = df["low"].to_numpy(dtype=np.float64)
    cl = df["close"].to_numpy(dtype=np.float64)
    vol = df["volume"].to_numpy(dtype=np.float64)
    rng = hi - lo
    safe_rng = np.where(rng > 0.0, rng, np.nan)
    body_signed = cl - op
    body_abs = np.abs(body_signed)
    body_ratio = body_abs / safe_rng

    atr_arr = _atr(df, atr_len).to_numpy(dtype=np.float64)
    rvol_arr = _rvol(df, rvol_len).to_numpy(dtype=np.float64)

    valid_imp = np.isfinite(atr_arr) & np.isfinite(rvol_arr) & np.isfinite(body_ratio)
    bull_imp = valid_imp & (body_signed >= imp_atr_mult * atr_arr) & (body_ratio >= imp_body_min) & (rvol_arr >= imp_rvol_min)
    bear_imp = valid_imp & (-body_signed >= imp_atr_mult * atr_arr) & (body_ratio >= imp_body_min) & (rvol_arr >= imp_rvol_min)

    n = len(df)
    buy_mask = np.zeros(n, dtype=bool)
    sell_mask = np.zeros(n, dtype=bool)

    start_i = max(rvol_len + 2, max_pb_bars + 2)
    for i in range(start_i, n):
        if not np.isfinite(atr_arr[i]):
            continue
        # Search for most recent valid impulse bar at j = i - pb - 1
        found_buy = False
        found_sell = False
        for pb in range(min_pb_bars, max_pb_bars + 1):
            j = i - pb - 1
            if j < 0:
                continue
            if bull_imp[j]:
                # Impulse midpoint (range-based holds >hold_frac of impulse range)
                if hold_mode == "wick":
                    floor_px = lo[j] + hold_frac * (hi[j] - lo[j])
                    pb_hold = bool(np.all(lo[j + 1 : i] >= floor_px))
                else:
                    floor_px = lo[j] + hold_frac * (hi[j] - lo[j])
                    pb_hold = bool(np.all(cl[j + 1 : i] >= floor_px))
                pb_vol_ok = bool(np.mean(vol[j + 1 : i]) <= pb_vol_ratio * vol[j])
                # Ensure pullback isn't already another breakout bar above impulse high before i
                pb_not_runaway = bool(np.all(cl[j + 1 : i] <= hi[j]))
                if pb_hold and pb_vol_ok and pb_not_runaway and cl[i] > op[i]:
                    if cont_mode == "prev_hl":
                        ok = cl[i] > hi[i - 1]
                    elif cont_mode == "imp_cl":
                        ok = cl[i] > cl[j]
                    else:
                        ok = cl[i] >= floor_px and cl[i] > cl[i - 1]
                    if ok:
                        found_buy = True
                        break
            if bear_imp[j]:
                if hold_mode == "wick":
                    ceil_px = hi[j] - hold_frac * (hi[j] - lo[j])
                    pb_hold = bool(np.all(hi[j + 1 : i] <= ceil_px))
                else:
                    ceil_px = hi[j] - hold_frac * (hi[j] - lo[j])
                    pb_hold = bool(np.all(cl[j + 1 : i] <= ceil_px))
                pb_vol_ok = bool(np.mean(vol[j + 1 : i]) <= pb_vol_ratio * vol[j])
                pb_not_runaway = bool(np.all(cl[j + 1 : i] >= lo[j]))
                if pb_hold and pb_vol_ok and pb_not_runaway and cl[i] < op[i]:
                    if cont_mode == "prev_hl":
                        ok = cl[i] < lo[i - 1]
                    elif cont_mode == "imp_cl":
                        ok = cl[i] < cl[j]
                    else:
                        ok = cl[i] <= ceil_px and cl[i] < cl[i - 1]
                    if ok:
                        found_sell = True
                        break
        buy_mask[i] = found_buy
        sell_mask[i] = found_sell

    buy_mask, sell_mask = _apply_optional_htf_filter(df, m15_df, tf, buy_mask, sell_mask, trend_filter)
    if side_mode == "long":
        sell_mask = np.zeros_like(sell_mask, dtype=bool)
    elif side_mode == "short":
        buy_mask = np.zeros_like(buy_mask, dtype=bool)

    events = _apply_cooldown(buy_mask, sell_mask, cooldown)
    return _build_signals_from_events(
        symbol=symbol,
        df=df,
        tf=tf,
        events=events,
        atr_arr=atr_arr,
        params=params,
        default_strategy_key=f"{symbol}/N7_{tf}",
    )


# ---------------------------------------------------------------------------
# Family N8: H6 Volatility-Normalized Breakout (designed for BE protection)
# ---------------------------------------------------------------------------
def n8_h6_vol_breakout(symbol: str, m15_df: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
    """Clean H6 range or ATR-channel breakout gated by causal ATR expansion ratio."""
    tf = str(params.get("timeframe", "H6"))
    df = resample_m15_to_tf(m15_df, tf)
    atr_fast = int(params.get("atr_fast", 7))
    atr_slow = int(params.get("atr_slow", 28))
    chan_len = int(params.get("chan_len", 16))
    min_bars = max(45, atr_slow + chan_len + 10)
    if len(df) < min_bars:
        return pd.DataFrame(columns=EMPTY_SIGNAL_COLS)

    channel = str(params.get("channel", "atr_ema"))  # "atr_ema", "range"
    chan_mult = float(params.get("chan_mult", 1.8))
    ratio_min = float(params.get("ratio_min", 0.85))
    ratio_max = float(params.get("ratio_max", 1.45))
    body_min = float(params.get("body_min", 0.40))
    rvol_min = float(params.get("rvol_min", 0.0))
    rvol_len = int(params.get("rvol_len", 20))
    cooldown = int(params.get("cooldown_bars", 4))
    trend_filter = str(params.get("trend_filter", "none"))
    side_mode = str(params.get("side_mode", "both"))
    fresh_cross = bool(params.get("fresh_cross", True))

    op = df["open"].to_numpy(dtype=np.float64)
    hi = df["high"].to_numpy(dtype=np.float64)
    lo = df["low"].to_numpy(dtype=np.float64)
    cl = df["close"].to_numpy(dtype=np.float64)
    rng = hi - lo
    safe_rng = np.where(rng > 0.0, rng, np.nan)
    body_ratio = np.abs(cl - op) / safe_rng

    atr_f = _atr(df, atr_fast)
    atr_s = _atr(df, atr_slow)
    atr_ratio = (atr_f / atr_s.replace(0.0, np.nan)).to_numpy(dtype=np.float64)
    atr_arr = _atr(df, int(params.get("atr_len", 14))).to_numpy(dtype=np.float64)
    rvol_arr = _rvol(df, rvol_len).to_numpy(dtype=np.float64)

    if channel == "atr_ema":
        mid_s = _ema(df["close"], chan_len)
        up_s = mid_s + chan_mult * atr_s
        dn_s = mid_s - chan_mult * atr_s
    elif channel == "range":
        up_s = df["high"].rolling(chan_len, min_periods=chan_len).max().shift(1)
        dn_s = df["low"].rolling(chan_len, min_periods=chan_len).min().shift(1)
    else:
        raise ValueError(f"Unknown N8 channel: {channel!r}")

    up = up_s.to_numpy(dtype=np.float64)
    dn = dn_s.to_numpy(dtype=np.float64)
    prev_cl = df["close"].shift(1).to_numpy(dtype=np.float64)
    prev_up = up_s.shift(1).to_numpy(dtype=np.float64)
    prev_dn = dn_s.shift(1).to_numpy(dtype=np.float64)

    valid = np.isfinite(atr_arr) & np.isfinite(atr_ratio) & np.isfinite(up) & np.isfinite(dn) & np.isfinite(body_ratio)
    vol_gate = (atr_ratio >= ratio_min) & (atr_ratio <= ratio_max)
    conf = valid & vol_gate & (body_ratio >= body_min)
    if rvol_min > 0.0:
        conf = conf & np.isfinite(rvol_arr) & (rvol_arr >= rvol_min)

    buy_mask = conf & (cl > up) & (cl > op)
    sell_mask = conf & (cl < dn) & (cl < op)
    if fresh_cross:
        buy_mask = buy_mask & np.isfinite(prev_up) & (prev_cl <= prev_up)
        sell_mask = sell_mask & np.isfinite(prev_dn) & (prev_cl >= prev_dn)

    buy_mask, sell_mask = _apply_optional_htf_filter(df, m15_df, tf, buy_mask, sell_mask, trend_filter)
    if side_mode == "long":
        sell_mask = np.zeros_like(sell_mask, dtype=bool)
    elif side_mode == "short":
        buy_mask = np.zeros_like(buy_mask, dtype=bool)

    events = _apply_cooldown(buy_mask, sell_mask, cooldown)
    return _build_signals_from_events(
        symbol=symbol,
        df=df,
        tf=tf,
        events=events,
        atr_arr=atr_arr,
        params=params,
        default_strategy_key=f"{symbol}/N8_{tf}",
    )


# ---------------------------------------------------------------------------
# Family registry (Step 3 imports SWING_STRATEGY_REGISTRY directly)
# ---------------------------------------------------------------------------
SWING_FAMILY_MAP: dict[str, SignalFn] = {
    "N5": n5_range_contraction_breakout,
    "N6": n6_chop_band_mean_reversion,
    "N7": n7_impulse_flag_continuation,
    "N8": n8_h6_vol_breakout,
}

# Populated with frozen selected strategy_key / display_id -> callable mappings (plus family keys)
SWING_STRATEGY_REGISTRY: dict[str, SignalFn] = {
    **SWING_FAMILY_MAP,
    # Frozen selected swing strategies (DEV+VAL validated; HOLD untouched)
    "BTC-USDT/N5_H6_M3": n5_range_contraction_breakout,
    "BTC_N5_H6": n5_range_contraction_breakout,
    "ETH-USDT/N5_H6_M2": n5_range_contraction_breakout,
    "ETH_N5_H6": n5_range_contraction_breakout,
    "ETH-USDT/N6_H2_M0": n6_chop_band_mean_reversion,
    "ETH_N6_H2": n6_chop_band_mean_reversion,
    "ETH-USDT/N6_H6_M0": n6_chop_band_mean_reversion,
    "ETH_N6_H6": n6_chop_band_mean_reversion,
    "BTC-USDT/N7_H6_M1": n7_impulse_flag_continuation,
    "BTC_N7_H6": n7_impulse_flag_continuation,
    "ETH-USDT/N7_H2_M2": n7_impulse_flag_continuation,
    "ETH_N7_H2": n7_impulse_flag_continuation,
    "ETH-USDT/N7_H4_M2": n7_impulse_flag_continuation,
    "ETH_N7_H4": n7_impulse_flag_continuation,
    "BTC-USDT/N8_H6_M2": n8_h6_vol_breakout,
    "BTC_N8_H6": n8_h6_vol_breakout,
}
