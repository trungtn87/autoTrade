"""Live L2 for the new PLUS61 strategies (lab ``research/v3_plus49_opt_and_new_lab``, commit 330602e)
and the two PLUS63 ones (lab ``research/v3_plus61_orthogonal_lab``).

Entry rules are the lab's frozen variants, computed from closed M15 candles resampled to H1..H6. Every
number comes from the registry ``entry`` block. TP/SL are sized per signal: SL = ATR or pullback distance
clamped to [min_sl_pct, max_sl_pct], TP = rr_ratio x SL, both as a fraction of the fill price.

Families: N2 failed sweep of a swing high/low, N3 breakout after a volatility squeeze, N4 pullback in an H4 trend, N5 narrow-range breakout,
N6 band rejection in a ranging market, N7 impulse then shallow pullback, N8 range breakout, O8 new extreme
not confirmed by RSI, O2 spike with a rejection wick that the other coin did not follow.

O2 is the only family that reads a second coin (``entry["peer"]``). It runs through ``calculate_cross`` once
both coins have the same closed candle, so no other strategy ever waits for it.
"""
from __future__ import annotations

from typing import Callable, NamedTuple

import numpy as np
import pandas as pd

from .l2_resampler import (
    TimeframeCloseGate, _extract_open_ms, is_timeframe_close, latest_closed_htf_close_ms, resample_m15_closed,
    timeframe_ms,
)
from .l3_execution import V3Signal
from .strategy_registry import ComboSpec

VARIANT = "PLUS61_NEW"
M15_MS = 900_000


class NewSignal(NamedTuple):
    close_ms: int
    side: str
    entry: float
    tp_pct: float
    sl_pct: float


class Rule(NamedTuple):
    buy: pd.Series
    sell: pd.Series
    raw_sl_buy: pd.Series
    raw_sl_sell: pd.Series


def _true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    return pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)


def _rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return _rma(_true_range(df), n)


def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def _rvol(df: pd.DataFrame, n: int = 20) -> pd.Series:
    return df["volume"] / df["volume"].shift(1).rolling(n, min_periods=n).mean().replace(0.0, np.nan)


def _rsi(close: pd.Series, n: int) -> pd.Series:
    delta = close.diff()
    gain, loss = _rma(delta.clip(lower=0.0), n), _rma((-delta).clip(lower=0.0), n)
    rsi = 100.0 - 100.0 / (1.0 + gain / loss.replace(0.0, np.nan))
    return rsi.where(loss != 0.0, 100.0).where((gain != 0.0) | (loss != 0.0), 50.0)


def _range(df: pd.DataFrame) -> pd.Series:
    return (df["high"] - df["low"]).replace(0.0, np.nan)


def _body(df: pd.DataFrame) -> pd.Series:
    return (df["close"] - df["open"]).abs() / _range(df)


def _atr_rule(df: pd.DataFrame, p: dict, buy: pd.Series, sell: pd.Series) -> Rule:
    sl = p["sl_atr_mult"] * _atr(df) / df["close"]
    return Rule(buy, sell, sl, sl)


def _n2_sweep(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    high, low, open_, close = df["high"], df["low"], df["open"], df["close"]
    n, atr, rng = int(p["lookback"]), _atr(df), _range(df)
    top = high.shift(1).rolling(n, min_periods=n).max()
    bottom = low.shift(1).rolling(n, min_periods=n).min()
    ok = (_rvol(df, int(p["vol_win"])) >= p["rvol_min"]) & ((high - low) >= p["min_range_atr"] * atr)
    pierce = p["min_pierce_atr"] * atr
    buy = ok & (low < bottom - pierce) & (close > bottom) & ((np.minimum(open_, close) - low) / rng >= p["wick_min"])
    sell = ok & (high > top + pierce) & (close < top) & ((high - np.maximum(open_, close)) / rng >= p["wick_min"])
    return _atr_rule(df, p, buy, sell)


def _n3_squeeze(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    open_, close, n, squeezed = df["open"], df["close"], int(p["bb_len"]), int(p["min_squeeze_bars"])
    mid, std = close.rolling(n, min_periods=n).mean(), close.rolling(n, min_periods=n).std(ddof=0)
    up, dn = mid + p["bb_mult"] * std, mid - p["bb_mult"] * std
    centre, width = _ema(close, n), p["kc_mult"] * _atr(df, n)
    inside = ((up < centre + width) & (dn > centre - width)).astype(float)
    ok = ((inside.shift(1).rolling(squeezed, min_periods=squeezed).sum() >= squeezed)
          & (_body(df) >= p["body_min"]) & (_rvol(df) >= p["rvol_min"]))
    return _atr_rule(df, p, ok & (close > up) & (close > open_), ok & (close < dn) & (close < open_))


def _n4_pullback(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    """H1 bars only."""
    high, low, open_, close = df["high"], df["low"], df["open"], df["close"]
    h4 = resample_m15_closed(m15, "H4")
    fast, slow = _ema(h4["close"], int(p["h4_ema_fast"])), _ema(h4["close"], int(p["h4_ema_slow"]))
    trend = ((fast > slow) & (h4["close"] > slow)).astype(int) - ((fast < slow) & (h4["close"] < slow)).astype(int)
    # Only H4 bars already closed when this bar closes.
    trend.index = trend.index + pd.Timedelta(hours=4)
    trend = pd.Series(trend.reindex(df.index + pd.Timedelta(hours=1), method="ffill").to_numpy(), index=df.index)
    rsi, n = _rsi(close, 4), int(p["exh_window"])

    def recent(hit: pd.Series) -> pd.Series:
        return hit.astype(float).shift(1).rolling(n, min_periods=1).max() > 0.5

    buy = (trend > 0) & recent(rsi <= p["osc_os"]) & (close > high.shift(1)) & (close > open_)
    sell = (trend < 0) & recent(rsi >= 100.0 - p["osc_os"]) & (close < low.shift(1)) & (close < open_)
    buffer = 0.2 * _atr(df)
    lowest, highest = low.rolling(n + 1, min_periods=1).min(), high.rolling(n + 1, min_periods=1).max()
    return Rule(buy, sell, (close - (lowest - buffer)) / close, ((highest + buffer) - close) / close)


def _n5_narrow_range(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    high, low, open_, close, rng = df["high"], df["low"], df["open"], df["close"], df["high"] - df["low"]
    n = int(p["nr_len"])
    narrow = (rng <= rng.rolling(n, min_periods=n).min()).shift(1, fill_value=False)
    ok = narrow & (_body(df) >= p["body_min"]) & (_rvol(df) >= p["rvol_min"])
    buy = ok & (close > open_) & (close > high.shift(1))
    sell = ok & (close < open_) & (close < low.shift(1))
    if p["mode"] == "nr_vol":
        buy &= (close - low) / _range(df) >= p["close_loc_min"]
        sell &= (high - close) / _range(df) >= p["close_loc_min"]
    return _atr_rule(df, p, buy, sell)


def _n6_band_rejection(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    high, low, open_, close = df["high"], df["low"], df["open"], df["close"]
    n, r = int(p["band_len"]), int(p["reg_len"])
    mid = close.rolling(n, min_periods=n).mean()
    width = p["band_mult"] * close.rolling(n, min_periods=n).std(ddof=0)
    up, dn = mid + width, mid - width
    if p["regime"] == "chop":
        span = (high.rolling(r, min_periods=r).max() - low.rolling(r, min_periods=r).min()).replace(0.0, np.nan)
        ratio = (_true_range(df).rolling(r, min_periods=r).sum() / span).clip(lower=1e-9)
        ranging = (100.0 * np.log10(ratio) / np.log10(float(r))).shift(1) >= p["chop_min"]
    else:
        path = close.diff().abs().rolling(r, min_periods=r).sum().replace(0.0, np.nan)
        ranging = ((close - close.shift(r)).abs() / path).clip(0.0, 1.0).shift(1) <= p["er_max"]
    buy = ranging & (close > dn) & (close < mid) & (close > open_)
    sell = ranging & (close < up) & (close > mid) & (close < open_)
    if p["confirm"] == "reject":
        buy &= (low <= dn) & ((close - low) / _range(df) >= p["wick_min"])
        sell &= (high >= up) & ((high - close) / _range(df) >= p["wick_min"])
    else:
        buy &= (low.shift(1) <= dn.shift(1)) & (close > close.shift(1))
        sell &= (high.shift(1) >= up.shift(1)) & (close < close.shift(1))
    return _atr_rule(df, p, buy, sell)


def _n7_impulse(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    op, hi, lo, cl, vol = (df[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close", "volume"))
    strong = (_body(df) >= p["imp_body_min"]) & (_rvol(df) >= p["imp_rvol_min"])
    move, need = df["close"] - df["open"], p["imp_atr_mult"] * _atr(df)
    impulse = np.where(strong & (move >= need), 1, np.where(strong & (-move >= need), -1, 0))
    n, shortest, longest = len(df), int(p["min_pb_bars"]), int(p["max_pb_bars"])
    out = np.zeros(n, dtype=int)
    candidates = {j + pb + 1 for j in np.flatnonzero(impulse) for pb in range(shortest, longest + 1)}
    for i in sorted(c for c in candidates if c < n):
        # The most recent impulse that qualifies decides.
        for pb in range(shortest, longest + 1):
            j = i - pb - 1
            d = int(impulse[j]) if j >= 0 else 0
            if not d:
                continue
            pull = slice(j + 1, i)
            hold = lo[j] + p["hold_frac"] * (hi[j] - lo[j]) if d > 0 else hi[j] - p["hold_frac"] * (hi[j] - lo[j])
            far = hi[j] if d > 0 else lo[j]
            if not (np.all(d * (cl[pull] - hold) >= 0) and np.all(d * (cl[pull] - far) <= 0)
                    and np.mean(vol[pull]) <= p["pb_vol_ratio"] * vol[j] and d * (cl[i] - op[i]) > 0):
                continue
            if p["cont_mode"] == "prev_hl":
                go = cl[i] > hi[i - 1] if d > 0 else cl[i] < lo[i - 1]
            else:
                go = d * (cl[i] - hold) >= 0 and d * (cl[i] - cl[i - 1]) > 0
            if go:
                out[i] = d
                break
    signal = pd.Series(out, index=df.index)
    return _atr_rule(df, p, signal > 0, signal < 0)


def _n8_range_breakout(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    open_, close, n = df["open"], df["close"], int(p["chan_len"])
    up = df["high"].rolling(n, min_periods=n).max().shift(1)
    dn = df["low"].rolling(n, min_periods=n).min().shift(1)
    ratio = _atr(df, int(p["atr_fast"])) / _atr(df, int(p["atr_slow"])).replace(0.0, np.nan)
    ok = ((ratio >= p["ratio_min"]) & (ratio <= p["ratio_max"]) & (_body(df) >= p["body_min"])
          & (_rvol(df) >= p["rvol_min"]))
    buy = ok & (close > up) & (close > open_) & (close.shift(1) <= up.shift(1))
    sell = ok & (close < dn) & (close < open_) & (close.shift(1) >= dn.shift(1))
    return _atr_rule(df, p, buy, sell)


def _o8_unconfirmed_extreme(df: pd.DataFrame, p: dict, m15: pd.DataFrame) -> Rule:
    high, low, open_, close, n = df["high"], df["low"], df["open"], df["close"], int(p["lookback"])
    rsi = _rsi(close, 14)
    before, rsi_before = df.shift(1).rolling(n, min_periods=n), rsi.shift(1).rolling(n, min_periods=n)
    buy = ((low <= before["low"].min()) & (rsi > rsi_before.min() + p["margin"]) & (close > open_)
           & ((close - low) / _range(df) >= 0.55))
    sell = ((high >= before["high"].max()) & (rsi < rsi_before.max() - p["margin"]) & (close < open_)
            & ((high - close) / _range(df) >= 0.55))
    return _atr_rule(df, p, buy, sell)


def _o2_unfollowed_spike(df: pd.DataFrame, p: dict, peer: pd.DataFrame) -> Rule:
    """``df`` and ``peer`` hold the same bars of the two coins."""
    high, low, open_, close, atr, rng = df["high"], df["low"], df["open"], df["close"], _atr(df), _range(df)
    peer_move = peer["close"] - peer["open"]
    sell = (((high - open_) / atr >= p["imp_th"]) & ((high - np.maximum(open_, close)) / rng >= p["wick_min"])
            & (peer_move <= 0.0))
    buy = (((open_ - low) / atr >= p["imp_th"]) & ((np.minimum(open_, close) - low) / rng >= p["wick_min"])
           & (peer_move >= 0.0))
    return _atr_rule(df, p, buy, sell)


FAMILIES: dict[str, Callable[[pd.DataFrame, dict, pd.DataFrame], Rule]] = {
    "N2": _n2_sweep, "N3": _n3_squeeze, "N4": _n4_pullback, "N5": _n5_narrow_range,
    "N6": _n6_band_rejection, "N7": _n7_impulse, "N8": _n8_range_breakout,
    "O8": _o8_unconfirmed_extreme, "O2": _o2_unfollowed_spike,
}


def generate_new_signals(spec: ComboSpec, m15: pd.DataFrame, bars: pd.DataFrame | None = None,
                         peer: pd.DataFrame | None = None) -> list[NewSignal]:
    """All signals of one combo on closed M15 candles, after the lab's cooldown between signals.

    ``peer``: M15 candles of the other coin, only for a combo with ``entry["peer"]``."""
    p = spec.entry
    df = resample_m15_closed(m15, spec.native_timeframe) if bars is None else bars
    other = m15
    if p.get("peer"):
        other = resample_m15_closed(peer, spec.native_timeframe)
        common = df.index.intersection(other.index)
        df, other = df.loc[common], other.loc[common]
    if len(df) < 60:
        return []
    rule = FAMILIES[p["family"]](df, p, other)
    buy, sell = rule.buy.to_numpy(dtype=bool), rule.sell.to_numpy(dtype=bool)
    # BTC N7/N8 keep the TP of the lab's original, wider SL cap.
    tp_cap = float(p.get("tp_basis_max_sl_pct", spec.max_sl_pct))
    raw = {"BUY": rule.raw_sl_buy.to_numpy(dtype=float), "SELL": rule.raw_sl_sell.to_numpy(dtype=float)}
    close, tf_ms = df["close"].to_numpy(dtype=float), timeframe_ms(spec.native_timeframe)
    open_ms = df.index.as_unit("ms").asi8
    out: list[NewSignal] = []
    last = -10**9
    for i in np.flatnonzero(buy != sell):
        side = "BUY" if buy[i] else "SELL"
        if i - last < int(p["cooldown_bars"]) or not np.isfinite(raw[side][i]):
            continue
        last = i
        out.append(NewSignal(
            int(open_ms[i]) + tf_ms - 1, side, float(close[i]),
            float(np.clip(raw[side][i], spec.min_sl_pct, tp_cap)) * float(spec.rr_ratio),
            float(np.clip(raw[side][i], spec.min_sl_pct, spec.max_sl_pct))))
    return out


class Plus61NewEngine:
    """Emits a combo's signal once, on the M15 candle that closes its own timeframe."""

    def __init__(self, specs: list[ComboSpec], registry_version: str) -> None:
        self.registry_version = registry_version
        self.specs = {(c.symbol, int(c.combo_id)): c for c in specs}
        bad = [c.key for c in specs if c.signal_variant != VARIANT or c.entry.get("family") not in FAMILIES
               or not (c.min_sl_pct and c.max_sl_pct and c.rr_ratio)
               or (c.entry["family"] == "O2") != bool(c.entry.get("peer"))]
        if bad or len(self.specs) != len(specs):
            raise ValueError(f"{registry_version}: invalid {VARIANT} combos {bad}")
        self.gate = TimeframeCloseGate()

    def calculate(self, symbol: str, frame: pd.DataFrame, *, use_gate: bool = True) -> list[V3Signal]:
        """Strategies that read only this coin; the ones with a peer run through ``calculate_cross``."""
        specs = [c for (sym, _), c in sorted(self.specs.items()) if sym == symbol and not c.entry.get("peer")]
        return self._run(specs, symbol, frame, use_gate=use_gate)

    def calculate_cross(self, frames: dict[str, pd.DataFrame], *, use_gate: bool = True) -> list[V3Signal]:
        """Strategies that read both coins. Emits only when both frames end on the same closed candle."""
        out: list[V3Signal] = []
        for (symbol, _), spec in sorted(self.specs.items()):
            peer = frames.get(spec.entry.get("peer"))
            if peer is not None and not peer.empty:
                out += self._run([spec], symbol, frames.get(symbol), peer=peer, use_gate=use_gate)
        return out

    def _run(self, specs: list[ComboSpec], symbol: str, frame: pd.DataFrame | None, *,
             peer: pd.DataFrame | None = None, use_gate: bool = True) -> list[V3Signal]:
        if not specs or frame is None or frame.empty:
            return []
        close_ms = int(_extract_open_ms(frame).max()) + M15_MS - 1
        out: list[V3Signal] = []
        cache: dict[tuple[int, str], tuple[pd.DataFrame, pd.DataFrame]] = {}
        for spec in specs:
            tf = spec.native_timeframe
            if not is_timeframe_close(close_ms, tf):
                continue
            key = (spec.effective_window_bars, tf)
            if key not in cache:
                m15 = frame.tail(spec.effective_window_bars)
                cache[key] = (m15, resample_m15_closed(m15, tf))
            m15, bars = cache[key]
            if latest_closed_htf_close_ms(bars, tf) != close_ms:
                continue  # the closing bar misses an M15 candle
            signals = generate_new_signals(spec, m15, bars, peer)
            if not signals or signals[-1].close_ms != close_ms:
                continue
            if use_gate and not self.gate.try_acquire(symbol, tf, close_ms, close_ms, scope=spec.token):
                continue
            s = signals[-1]
            d = 1.0 if s.side == "BUY" else -1.0
            out.append(V3Signal(
                event_id=f"{symbol}|{tf}|{spec.token}|{s.side}|{close_ms}", symbol=symbol, combo=int(spec.combo_id),
                combo_name=spec.token, side=s.side, timeframe=tf, close_time=close_ms, entry=s.entry,
                tp=s.entry * (1.0 + d * s.tp_pct), sl=s.entry * (1.0 - d * s.sl_pct), tp_pct=s.tp_pct, sl_pct=s.sl_pct,
                registry_version=self.registry_version, spec_hash=spec.spec_hash, signal_variant=VARIANT))
        return out
