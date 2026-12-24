"""Eight orthogonal, strictly causal strategy families (O1-O8) distinct from
PRUNE23, TV20, ICT6, and N1-N8 (PLUS61_OPT_V1).

Hard rules:
- Consumes ONLY closed M15 candles (and HTFs resampled via complete UTC buckets).
- Zero lookahead: no negative shifts, no centered windows, no full-sample stats.
- Every signal generator accepts (symbol, m15_by_sym, params) and returns a
  DataFrame compatible with research.v3_plus49_opt_and_new_lab.backtest_harness.simulate_signals.
"""
from __future__ import annotations

from typing import Any, Callable

import numpy as np
import pandas as pd

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    M15_MS,
    normalize_tf_minutes,
    resample_m15_to_tf,
)

SignalFn = Callable[[str, dict[str, pd.DataFrame], dict[str, Any]], pd.DataFrame]

EMPTY_COLS = ["symbol", "side", "signal_close_ms", "ref_entry_price", "tp_pct", "sl_pct", "timeframe"]


def _empty_signals() -> pd.DataFrame:
    return pd.DataFrame(columns=EMPTY_COLS)


def _bar_open_ms(df: pd.DataFrame) -> np.ndarray:
    idx = pd.DatetimeIndex(df.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    return (idx.as_unit("ns").asi8 // 1_000_000).astype(np.int64)


def _bar_close_ms(df: pd.DataFrame, tf: str) -> np.ndarray:
    tf_ms = normalize_tf_minutes(tf) * 60_000
    return _bar_open_ms(df) + tf_ms - 1


def _true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift(1)
    return pd.concat(
        [df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()],
        axis=1,
    ).max(axis=1)


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return _true_range(df).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def _rvol(df: pd.DataFrame, period: int = 20) -> pd.Series:
    vol = df["volume"].astype("float64")
    sma = vol.rolling(period, min_periods=period).mean()
    return vol / sma.replace(0.0, np.nan)


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_g = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_l = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_g / avg_l.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_l > 0.0, np.where(avg_g > 0.0, 100.0, 50.0))


def _cmf(df: pd.DataFrame, period: int = 20) -> pd.Series:
    rng = (df["high"] - df["low"]).replace(0.0, np.nan)
    mfm = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / rng
    mfm = mfm.fillna(0.0)
    vol = df["volume"].astype("float64")
    return (mfm * vol).rolling(period, min_periods=period).sum() / vol.rolling(period, min_periods=period).sum().replace(0.0, np.nan)


def _efficiency_ratio(close: pd.Series, period: int = 14) -> pd.Series:
    num = (close - close.shift(period)).abs()
    den = close.diff().abs().rolling(period, min_periods=period).sum().replace(0.0, np.nan)
    return (num / den).clip(0.0, 1.0)


def _rolling_vwap_vwstd(df: pd.DataFrame, window: int) -> tuple[pd.Series, pd.Series]:
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].astype("float64")
    pv = tp * vol
    pv2 = tp * tp * vol
    sv = vol.rolling(window, min_periods=window).sum().replace(0.0, np.nan)
    rvwap = pv.rolling(window, min_periods=window).sum() / sv
    var = (pv2.rolling(window, min_periods=window).sum() / sv) - (rvwap * rvwap)
    rstd = np.sqrt(var.clip(lower=0.0))
    return rvwap, rstd


def _apply_cooldown(buy_mask: np.ndarray, sell_mask: np.ndarray, cooldown_bars: int) -> list[tuple[int, str]]:
    n = len(buy_mask)
    events: list[tuple[int, str]] = []
    last_bar = -10**9
    cd = max(0, int(cooldown_bars))
    for i in range(n):
        if (i - last_bar) < cd:
            continue
        b = bool(buy_mask[i])
        s = bool(sell_mask[i])
        if b and not s:
            events.append((i, "BUY"))
            last_bar = i
        elif s and not b:
            events.append((i, "SELL"))
            last_bar = i
    return events


def _build_signals(
    *,
    symbol: str,
    tf: str,
    bars: pd.DataFrame,
    events: list[tuple[int, str]],
    sl_pct_arr: np.ndarray | None,
    buy_sl_arr: np.ndarray | None = None,
    sell_sl_arr: np.ndarray | None = None,
    rr: float = 2.0,
    sl_min: float = 0.008,
    sl_max: float = 0.035,
) -> pd.DataFrame:
    if not events:
        return _empty_signals()
    close_ms = _bar_close_ms(bars, tf)
    closes = bars["close"].to_numpy(dtype=np.float64)
    rows: list[dict[str, Any]] = []
    for i, side in events:
        px = float(closes[i])
        if not np.isfinite(px) or px <= 0.0:
            continue
        if side == "BUY" and buy_sl_arr is not None:
            raw_sl = float(buy_sl_arr[i])
        elif side == "SELL" and sell_sl_arr is not None:
            raw_sl = float(sell_sl_arr[i])
        else:
            raw_sl = float(sl_pct_arr[i]) if sl_pct_arr is not None else np.nan
        if not np.isfinite(raw_sl) or raw_sl <= 0.0:
            continue
        sl_p = float(np.clip(raw_sl, sl_min, sl_max))
        tp_p = sl_p * float(rr)
        rows.append({
            "symbol": symbol,
            "side": side,
            "signal_close_ms": int(close_ms[i]),
            "ref_entry_price": px,
            "tp_pct": tp_p,
            "sl_pct": sl_p,
            "timeframe": tf,
        })
    if not rows:
        return _empty_signals()
    return pd.DataFrame(rows, columns=EMPTY_COLS)


def _peer_symbol(symbol: str) -> str:
    return "ETH-USDT" if symbol == "BTC-USDT" else "BTC-USDT"


# ---------------------------------------------------------------------------
# O1: Cross-asset log(ETH/BTC) ratio z-score mean-reversion
# ---------------------------------------------------------------------------
def o1_cross_ratio_mr(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    win = int(params.get("win", 48))
    z_th = float(params.get("z_th", 2.0))
    er_max = params.get("er_max")
    rr = float(params.get("rr", 2.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    cd = int(params.get("cooldown_bars", 4))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    btc = resample_m15_to_tf(m15_by_sym["BTC-USDT"], tf)
    eth = resample_m15_to_tf(m15_by_sym["ETH-USDT"], tf)
    if btc.empty or eth.empty:
        return _empty_signals()

    common = btc.index.intersection(eth.index)
    if len(common) < win + 20:
        return _empty_signals()
    btc = btc.loc[common]
    eth = eth.loc[common]
    target = eth if symbol == "ETH-USDT" else btc

    ratio = np.log(eth["close"].astype("float64") / btc["close"].astype("float64"))
    rmean = ratio.rolling(win, min_periods=win).mean()
    rstd = ratio.rolling(win, min_periods=win).std(ddof=0).replace(0.0, np.nan)
    z = (ratio - rmean) / rstd
    z_prev = z.shift(1)
    r_prev = ratio.shift(1)

    if er_max is not None:
        er_ok = _efficiency_ratio(ratio, 14).shift(1) <= float(er_max)
    else:
        er_ok = pd.Series(True, index=common)

    # ETH/BTC stretched high & ticking down -> SELL ETH / BUY BTC
    ratio_rev_dn = (z_prev >= z_th) & (ratio < r_prev) & er_ok
    # ETH/BTC stretched low & ticking up -> BUY ETH / SELL BTC
    ratio_rev_up = (z_prev <= -z_th) & (ratio > r_prev) & er_ok

    if symbol == "ETH-USDT":
        buy_mask = ratio_rev_up.fillna(False).to_numpy()
        sell_mask = ratio_rev_dn.fillna(False).to_numpy()
    else:
        buy_mask = ratio_rev_dn.fillna(False).to_numpy()
        sell_mask = ratio_rev_up.fillna(False).to_numpy()

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    sl_arr = (sl_atr_mult * _atr(target, 14) / target["close"]).to_numpy(dtype=np.float64)
    return _build_signals(symbol=symbol, tf=tf, bars=target, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O2: Cross-asset BTC<->ETH lead-lag catch-up & divergence fakeout fade
# ---------------------------------------------------------------------------
def o2_cross_leadlag(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    mode = str(params.get("mode", "catchup"))
    imp_th = float(params.get("imp_th", 1.5))
    lag_frac = float(params.get("lag_frac", 0.5))
    wick_min = float(params.get("wick_min", 0.30))
    rr = float(params.get("rr", 2.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    cd = int(params.get("cooldown_bars", 4))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    tgt = resample_m15_to_tf(m15_by_sym[symbol], tf)
    peer = resample_m15_to_tf(m15_by_sym[_peer_symbol(symbol)], tf)
    if tgt.empty or peer.empty:
        return _empty_signals()
    common = tgt.index.intersection(peer.index)
    if len(common) < 30:
        return _empty_signals()
    tgt = tgt.loc[common]
    peer = peer.loc[common]

    t_atr = _atr(tgt, 14)
    p_atr = _atr(peer, 14)
    t_ret = tgt["close"] - tgt["open"]
    p_ret = peer["close"] - peer["open"]
    t_rng = (tgt["high"] - tgt["low"]).replace(0.0, np.nan)
    p_rng = (peer["high"] - peer["low"]).replace(0.0, np.nan)
    t_body = t_ret.abs() / t_rng
    p_body = p_ret.abs() / p_rng

    if mode == "catchup":
        # Peer prints strong impulse while target lags -> enter target in peer direction
        p_up = (p_ret / p_atr.replace(0.0, np.nan) >= imp_th) & (p_body >= 0.55)
        p_dn = (-p_ret / p_atr.replace(0.0, np.nan) >= imp_th) & (p_body >= 0.55)
        t_lag_up = (t_ret / t_atr.replace(0.0, np.nan) >= 0.0) & ((t_ret / t_atr.replace(0.0, np.nan)) <= lag_frac * (p_ret / p_atr.replace(0.0, np.nan)))
        t_lag_dn = (-t_ret / t_atr.replace(0.0, np.nan) >= 0.0) & ((-t_ret / t_atr.replace(0.0, np.nan)) <= lag_frac * (-p_ret / p_atr.replace(0.0, np.nan)))
        buy_mask = (p_up & t_lag_up).fillna(False).to_numpy()
        sell_mask = (p_dn & t_lag_dn).fillna(False).to_numpy()
    elif mode == "fakeout_fade":
        # Target spikes with rejection wick while peer moves opposite -> fade target
        upper_wick = (tgt["high"] - tgt[["open", "close"]].max(axis=1)) / t_rng
        lower_wick = (tgt[["open", "close"]].min(axis=1) - tgt["low"]) / t_rng
        t_up_spike = ((tgt["high"] - tgt["open"]) / t_atr.replace(0.0, np.nan) >= imp_th) & (upper_wick >= wick_min) & (p_ret <= 0.0)
        t_dn_spike = ((tgt["open"] - tgt["low"]) / t_atr.replace(0.0, np.nan) >= imp_th) & (lower_wick >= wick_min) & (p_ret >= 0.0)
        sell_mask = t_up_spike.fillna(False).to_numpy()
        buy_mask = t_dn_spike.fillna(False).to_numpy()
    else:
        raise ValueError(f"Unknown O2 mode: {mode!r}")

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    sl_arr = (sl_atr_mult * t_atr / tgt["close"]).to_numpy(dtype=np.float64)
    return _build_signals(symbol=symbol, tf=tf, bars=tgt, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O3: Previous Closed UTC Day High/Low Sweep & Failure (PDH/PDL)
# ---------------------------------------------------------------------------
def o3_pdhl_sweep(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    pierce = float(params.get("pierce", 0.0005))
    wick_min = float(params.get("wick_min", 0.40))
    rvol_min = float(params.get("rvol_min", 1.0))
    sl_mode = str(params.get("sl_mode", "sweep_wick"))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.4))
    rr = float(params.get("rr", 2.0))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    m15 = m15_by_sym[symbol]
    d1 = resample_m15_to_tf(m15, "D1")
    bars = resample_m15_to_tf(m15, tf)
    if d1.empty or bars.empty or len(d1) < 3 or len(bars) < 30:
        return _empty_signals()

    # Map each UTC day D -> strictly previous consecutive UTC day (D-1) high/low
    d1_days = d1.index.normalize()
    prev_day = d1_days - pd.Timedelta(days=1)
    d1_hi = d1["high"].to_numpy(dtype=np.float64)
    d1_lo = d1["low"].to_numpy(dtype=np.float64)
    day_hl = {d: (h, l) for d, h, l in zip(d1_days, d1_hi, d1_lo)}

    bar_days = bars.index.normalize()
    pdh = np.array([day_hl[d - pd.Timedelta(days=1)][0] if (d - pd.Timedelta(days=1)) in day_hl else np.nan for d in bar_days], dtype=np.float64)
    pdl = np.array([day_hl[d - pd.Timedelta(days=1)][1] if (d - pd.Timedelta(days=1)) in day_hl else np.nan for d in bar_days], dtype=np.float64)

    o = bars["open"].to_numpy(dtype=np.float64)
    h = bars["high"].to_numpy(dtype=np.float64)
    l = bars["low"].to_numpy(dtype=np.float64)
    c = bars["close"].to_numpy(dtype=np.float64)
    rng = np.where((h - l) > 0.0, h - l, np.nan)
    lw = (np.minimum(o, c) - l) / rng
    uw = (h - np.maximum(o, c)) / rng
    atr = _atr(bars, 14).to_numpy(dtype=np.float64)
    rv = _rvol(bars, 20).to_numpy(dtype=np.float64)

    buy_raw = np.isfinite(pdl) & (l < pdl * (1.0 - pierce)) & (c > pdl) & (lw >= wick_min) & (rv >= rvol_min)
    sell_raw = np.isfinite(pdh) & (h > pdh * (1.0 + pierce)) & (c < pdh) & (uw >= wick_min) & (rv >= rvol_min)

    # Max 1 signal per UTC day per side
    events: list[tuple[int, str]] = []
    seen_buy: set[Any] = set()
    seen_sell: set[Any] = set()
    for i in range(len(bars)):
        d = bar_days[i]
        b = bool(buy_raw[i]) and (d not in seen_buy)
        s = bool(sell_raw[i]) and (d not in seen_sell)
        if b and not s:
            events.append((i, "BUY"))
            seen_buy.add(d)
        elif s and not b:
            events.append((i, "SELL"))
            seen_sell.add(d)

    if sl_mode == "sweep_wick":
        buy_sl = np.abs(c - l) / np.where(c > 0.0, c, np.nan) + 0.25 * atr / np.where(c > 0.0, c, np.nan)
        sell_sl = np.abs(h - c) / np.where(c > 0.0, c, np.nan) + 0.25 * atr / np.where(c > 0.0, c, np.nan)
        return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=None, buy_sl_arr=buy_sl, sell_sl_arr=sell_sl, rr=rr, sl_min=sl_min, sl_max=sl_max)
    sl_arr = sl_atr_mult * atr / np.where(c > 0.0, c, np.nan)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O4: UTC Asian Session (00:00-08:00) Range Sweep & Reclaim
# ---------------------------------------------------------------------------
def o4_asian_range_sweep(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    window_end_utc = int(params.get("window_end_utc", 18))
    min_range_atr = float(params.get("min_range_atr", 1.2))
    wick_min = float(params.get("wick_min", 0.35))
    sl_mode = str(params.get("sl_mode", "sweep_wick"))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    rr = float(params.get("rr", 2.0))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    m15 = m15_by_sym[symbol]
    if m15 is None or m15.empty:
        return _empty_signals()
    idx = pd.DatetimeIndex(m15.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    work = m15[["open", "high", "low", "close", "volume"]].astype("float64").copy()
    work.index = idx.as_unit("ns")

    # Complete UTC Asian session 00:00..08:00 (32 M15 bars)
    asian = work.loc[work.index.hour < 8]
    if asian.empty:
        return _empty_signals()
    a_days = asian.index.normalize()
    grp = asian.groupby(a_days, sort=True)
    counts = grp.size()
    complete_days = counts[counts == 32].index
    if len(complete_days) == 0:
        return _empty_signals()
    a_agg = grp.agg({"high": "max", "low": "min"}).loc[complete_days]
    a_map = {d: (float(h), float(l)) for d, h, l in zip(a_agg.index, a_agg["high"], a_agg["low"])}

    # Reference H1 ATR strictly from closed H1 bar <= signal bar close (use ATR on target tf bars for simplicity & causality)
    bars = resample_m15_to_tf(work, tf)
    if bars.empty or len(bars) < 30:
        return _empty_signals()
    b_days = bars.index.normalize()
    b_hours = bars.index.hour.to_numpy()
    a_hi = np.array([a_map[d][0] if d in a_map else np.nan for d in b_days], dtype=np.float64)
    a_lo = np.array([a_map[d][1] if d in a_map else np.nan for d in b_days], dtype=np.float64)
    a_rng = a_hi - a_lo

    o = bars["open"].to_numpy(dtype=np.float64)
    h = bars["high"].to_numpy(dtype=np.float64)
    l = bars["low"].to_numpy(dtype=np.float64)
    c = bars["close"].to_numpy(dtype=np.float64)
    rng = np.where((h - l) > 0.0, h - l, np.nan)
    lw = (np.minimum(o, c) - l) / rng
    uw = (h - np.maximum(o, c)) / rng
    atr = _atr(bars, 14).to_numpy(dtype=np.float64)

    in_win = (b_hours >= 8) & (b_hours < window_end_utc)
    rng_ok = np.isfinite(a_rng) & np.isfinite(atr) & (atr > 0.0) & (a_rng >= min_range_atr * atr)

    buy_raw = in_win & rng_ok & (l < a_lo) & (c > a_lo) & (c > o) & (lw >= wick_min)
    sell_raw = in_win & rng_ok & (h > a_hi) & (c < a_hi) & (c < o) & (uw >= wick_min)

    events: list[tuple[int, str]] = []
    seen_buy: set[Any] = set()
    seen_sell: set[Any] = set()
    for i in range(len(bars)):
        d = b_days[i]
        b = bool(buy_raw[i]) and (d not in seen_buy)
        s = bool(sell_raw[i]) and (d not in seen_sell)
        if b and not s:
            events.append((i, "BUY"))
            seen_buy.add(d)
        elif s and not b:
            events.append((i, "SELL"))
            seen_sell.add(d)

    if sl_mode == "sweep_wick":
        buy_sl = np.abs(c - l) / np.where(c > 0.0, c, np.nan) + 0.25 * atr / np.where(c > 0.0, c, np.nan)
        sell_sl = np.abs(h - c) / np.where(c > 0.0, c, np.nan) + 0.25 * atr / np.where(c > 0.0, c, np.nan)
        return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=None, buy_sl_arr=buy_sl, sell_sl_arr=sell_sl, rr=rr, sl_min=sl_min, sl_max=sl_max)
    sl_arr = sl_atr_mult * atr / np.where(c > 0.0, c, np.nan)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O5: Mother-Bar + Inside-Bar Fakeout Reversal (Fakey / Hikkake)
# ---------------------------------------------------------------------------
def o5_fakey_hikkake(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    max_ib_ratio = float(params.get("max_ib_ratio", 0.90))
    rvol_min = float(params.get("rvol_min", 1.0))
    sl_mode = str(params.get("sl_mode", "fakeout"))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.4))
    rr = float(params.get("rr", 2.0))
    cd = int(params.get("cooldown_bars", 3))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    bars = resample_m15_to_tf(m15_by_sym[symbol], tf)
    if bars.empty or len(bars) < 30:
        return _empty_signals()

    h = bars["high"]
    l = bars["low"]
    o = bars["open"]
    c = bars["close"]
    rng = h - l

    h_m = h.shift(2)
    l_m = l.shift(2)
    rng_m = rng.shift(2)
    h_ib = h.shift(1)
    l_ib = l.shift(1)
    rng_ib = rng.shift(1)

    is_ib = (h_ib <= h_m) & (l_ib >= l_m) & (rng_m > 0.0) & (rng_ib <= max_ib_ratio * rng_m)
    rv_ok = _rvol(bars, 20) >= rvol_min

    # Fakeout below mother low, closes back above mother low bullishly
    buy_mask = (is_ib & (l < l_m) & (c > l_m) & (c > o) & rv_ok).fillna(False).to_numpy()
    # Fakeout above mother high, closes back below mother high bearishly
    sell_mask = (is_ib & (h > h_m) & (c < h_m) & (c < o) & rv_ok).fillna(False).to_numpy()

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    atr = _atr(bars, 14).to_numpy(dtype=np.float64)
    ca = c.to_numpy(dtype=np.float64)
    ha = h.to_numpy(dtype=np.float64)
    la = l.to_numpy(dtype=np.float64)

    if sl_mode == "fakeout":
        buy_sl = np.abs(ca - la) / np.where(ca > 0.0, ca, np.nan) + 0.25 * atr / np.where(ca > 0.0, ca, np.nan)
        sell_sl = np.abs(ha - ca) / np.where(ca > 0.0, ca, np.nan) + 0.25 * atr / np.where(ca > 0.0, ca, np.nan)
        return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=None, buy_sl_arr=buy_sl, sell_sl_arr=sell_sl, rr=rr, sl_min=sl_min, sl_max=sl_max)
    sl_arr = sl_atr_mult * atr / np.where(ca > 0.0, ca, np.nan)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O6: Consecutive-Bar Run + Volume Climax Reversal
# ---------------------------------------------------------------------------
def o6_climax_exhaustion(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    run_len = int(params.get("run_len", 3))
    rvol_min = float(params.get("rvol_min", 1.5))
    close_loc_min = float(params.get("close_loc_min", 0.55))
    rr = float(params.get("rr", 2.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    cd = int(params.get("cooldown_bars", 4))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    bars = resample_m15_to_tf(m15_by_sym[symbol], tf)
    if bars.empty or len(bars) < 30:
        return _empty_signals()

    o = bars["open"]
    h = bars["high"]
    l = bars["low"]
    c = bars["close"]
    rng = (h - l).replace(0.0, np.nan)

    is_dn = (c < o).astype("float64")
    is_up = (c > o).astype("float64")
    prior_dn_run = is_dn.shift(1).rolling(run_len, min_periods=run_len).sum() == run_len
    prior_up_run = is_up.shift(1).rolling(run_len, min_periods=run_len).sum() == run_len

    rv = _rvol(bars, 20)
    # Volume climax either on reversal bar or final bar of run
    rv_climax = (rv >= rvol_min) | (rv.shift(1) >= rvol_min)
    clv_buy = (c - l) / rng
    clv_sell = (h - c) / rng

    buy_mask = (prior_dn_run & rv_climax & (c > o) & (clv_buy >= close_loc_min)).fillna(False).to_numpy()
    sell_mask = (prior_up_run & rv_climax & (c < o) & (clv_sell >= close_loc_min)).fillna(False).to_numpy()

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    sl_arr = (sl_atr_mult * _atr(bars, 14) / c).to_numpy(dtype=np.float64)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O7: Value Area 2-Bar Failed Breakout Rejection (AMT / Rolling VWAP VA)
# ---------------------------------------------------------------------------
def o7_value_area_rejection(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    vwap_win = int(params.get("vwap_win", 48))
    band_k = float(params.get("band_k", 1.5))
    er_max = params.get("er_max")
    rr = float(params.get("rr", 2.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.4))
    cd = int(params.get("cooldown_bars", 4))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    bars = resample_m15_to_tf(m15_by_sym[symbol], tf)
    if bars.empty or len(bars) < vwap_win + 20:
        return _empty_signals()

    rvwap, rstd = _rolling_vwap_vwstd(bars, vwap_win)
    va_hi = rvwap + band_k * rstd
    va_lo = rvwap - band_k * rstd
    c = bars["close"]
    o = bars["open"]

    if er_max is not None:
        reg_ok = _efficiency_ratio(c, 14).shift(1) <= float(er_max)
    else:
        reg_ok = pd.Series(True, index=bars.index)

    sell_mask = ((c.shift(1) > va_hi.shift(1)) & (c < va_hi) & (c < o) & reg_ok).fillna(False).to_numpy()
    buy_mask = ((c.shift(1) < va_lo.shift(1)) & (c > va_lo) & (c > o) & reg_ok).fillna(False).to_numpy()

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    sl_arr = (sl_atr_mult * _atr(bars, 14) / c).to_numpy(dtype=np.float64)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


# ---------------------------------------------------------------------------
# O8: Donchian New Extreme with Causal RSI14 / CMF20 Divergence + Reclaim
# ---------------------------------------------------------------------------
def o8_donchian_clv_div(symbol: str, m15_by_sym: dict[str, pd.DataFrame], params: dict[str, Any]) -> pd.DataFrame:
    tf = str(params["timeframe"])
    lookback = int(params.get("lookback", 20))
    osc_name = str(params.get("osc", "rsi14"))
    margin = float(params.get("margin", 3.0))
    rr = float(params.get("rr", 2.0))
    sl_atr_mult = float(params.get("sl_atr_mult", 1.5))
    cd = int(params.get("cooldown_bars", 4))
    sl_min = float(params.get("sl_min", 0.008))
    sl_max = float(params.get("sl_max", 0.035))

    bars = resample_m15_to_tf(m15_by_sym[symbol], tf)
    if bars.empty or len(bars) < lookback + 25:
        return _empty_signals()

    o = bars["open"]
    h = bars["high"]
    l = bars["low"]
    c = bars["close"]
    rng = (h - l).replace(0.0, np.nan)
    clv_buy = (c - l) / rng
    clv_sell = (h - c) / rng

    if osc_name == "rsi14":
        osc = _rsi(c, 14)
    elif osc_name == "cmf20":
        osc = _cmf(bars, 20)
    else:
        raise ValueError(f"Unknown O8 osc: {osc_name!r}")

    prev_low = l.shift(1).rolling(lookback, min_periods=lookback).min()
    prev_high = h.shift(1).rolling(lookback, min_periods=lookback).max()
    prev_osc_min = osc.shift(1).rolling(lookback, min_periods=lookback).min()
    prev_osc_max = osc.shift(1).rolling(lookback, min_periods=lookback).max()

    buy_mask = ((l <= prev_low) & (osc > prev_osc_min + margin) & (c > o) & (clv_buy >= 0.55)).fillna(False).to_numpy()
    sell_mask = ((h >= prev_high) & (osc < prev_osc_max - margin) & (c < o) & (clv_sell >= 0.55)).fillna(False).to_numpy()

    events = _apply_cooldown(buy_mask, sell_mask, cd)
    sl_arr = (sl_atr_mult * _atr(bars, 14) / c).to_numpy(dtype=np.float64)
    return _build_signals(symbol=symbol, tf=tf, bars=bars, events=events, sl_pct_arr=sl_arr, rr=rr, sl_min=sl_min, sl_max=sl_max)


ORTHOGONAL_FAMILIES: dict[str, SignalFn] = {
    "O1_CROSS_RATIO_MR": o1_cross_ratio_mr,
    "O2_CROSS_LEADLAG": o2_cross_leadlag,
    "O3_PDHL_SWEEP": o3_pdhl_sweep,
    "O4_ASIAN_RANGE_SWEEP": o4_asian_range_sweep,
    "O5_FAKEY_HIKKAKE": o5_fakey_hikkake,
    "O6_CLIMAX_EXHAUSTION": o6_climax_exhaustion,
    "O7_VALUE_AREA_REJECTION": o7_value_area_rejection,
    "O8_DONCHIAN_CLV_DIV": o8_donchian_clv_div,
}


def verify_causality_multi(
    family: str,
    symbol: str,
    m15_by_sym: dict[str, pd.DataFrame],
    params: dict[str, Any],
    cutoff_timestamps: list[str] | None = None,
) -> tuple[bool, str]:
    """Assert 100% identical signals < cutoff when BOTH BTC and ETH M15 frames are truncated."""
    if cutoff_timestamps is None:
        cutoff_timestamps = ["2024-06-15T00:00:00Z", "2025-03-01T00:00:00Z", "2026-01-15T00:00:00Z"]
    fn = ORTHOGONAL_FAMILIES[family]
    full = fn(symbol, m15_by_sym, params)
    if full is None:
        full = _empty_signals()
    cols = ["symbol", "side", "signal_close_ms"]
    for ts_str in cutoff_timestamps:
        cut_ts = pd.Timestamp(ts_str)
        cut_ms = int(cut_ts.timestamp() * 1000)
        trunc_map = {s: df.loc[df.index < cut_ts].copy() for s, df in m15_by_sym.items()}
        if any(df.empty for df in trunc_map.values()):
            continue
        trunc = fn(symbol, trunc_map, params)
        if trunc is None:
            trunc = _empty_signals()
        f_sub = full.loc[full["signal_close_ms"] < cut_ms, cols].sort_values(cols).reset_index(drop=True) if not full.empty else pd.DataFrame(columns=cols)
        t_sub = trunc.loc[trunc["signal_close_ms"] < cut_ms, cols].sort_values(cols).reset_index(drop=True) if not trunc.empty else pd.DataFrame(columns=cols)
        if len(f_sub) != len(t_sub) or not f_sub.equals(t_sub):
            return False, f"CAUSALITY_FAIL at {ts_str}: full={len(f_sub)} vs trunc={len(t_sub)}"
    return True, "PASS"
