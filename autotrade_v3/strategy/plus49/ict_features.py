"""Causal ICT feature engine for V3 ICT Confirmation Lab 1.

All features are timestamped at the close of the bar that makes them observable.
Confirmed pivots are shifted by ``pivot_right`` bars, so a pivot is never visible
at its historical pivot timestamp.  The module is research-only and has no live
or production imports.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class ICTFeatureConfig:
    atr_period: int = 14
    pivot_left: int = 2
    pivot_right: int = 2
    equal_tolerance_atr: float = 0.10
    sweep_lookback: int = 20
    sweep_max_age: int = 8
    fvg_min_atr: float = 0.05
    displacement_body_atr: float = 1.00
    displacement_body_ratio: float = 0.65
    target_min_atr: float = 1.00
    smt_lookback: int = 20

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


TIMEFRAME_MINUTES = {"M15": 15, "H1": 60, "H4": 240, "D1": 1440}
MODEL_NAMES = {
    "M0": "Baseline",
    "M1": "Market Structure",
    "M2": "Liquidity Sweep",
    "M3": "Fair Value Gap",
    "M4": "Order Block / Breaker",
    "M5": "Premium / Discount",
    "M6": "Displacement",
    "M7": "Liquidity Target",
    "M8": "ICT duplicate confirmation",
    "M9": "SMT Divergence",
    "M10": "ICT Reversal Confirmation",
    "M11": "ICT Continuation Confirmation",
    "M12": "ICT Composite Confirmation",
}


def _atr(df: pd.DataFrame, period: int) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat(
        [(df["high"] - df["low"]).abs(), (df["high"] - prev).abs(), (df["low"] - prev).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period, min_periods=period).mean()


def _resample_closed(m1: pd.DataFrame, minutes: int) -> pd.DataFrame:
    rule = f"{minutes}min"
    out = m1.resample(rule, label="left", closed="left").agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), count=("close", "count"),
    )
    out = out[out["count"] == minutes].drop(columns="count").dropna()
    out["close_ms"] = (out.index.view("int64") // 10**6 + minutes * 60_000 - 1).astype("int64")
    return out


def _confirmed_pivots(df: pd.DataFrame, left: int, right: int) -> tuple[pd.Series, pd.Series]:
    win = left + right + 1
    # Centered recognition is permitted only after shifting to confirmation time.
    raw_hi = df["high"].eq(df["high"].rolling(win, center=True, min_periods=win).max())
    raw_lo = df["low"].eq(df["low"].rolling(win, center=True, min_periods=win).min())
    confirmed_hi = df["high"].where(raw_hi).shift(right)
    confirmed_lo = df["low"].where(raw_lo).shift(right)
    return confirmed_hi, confirmed_lo


def _age_since(mask: pd.Series) -> pd.Series:
    pos = np.arange(len(mask), dtype=float)
    last = pd.Series(np.where(mask.fillna(False), pos, np.nan), index=mask.index).ffill()
    return pd.Series(pos, index=mask.index) - last


def compute_timeframe_features(
    bars: pd.DataFrame,
    timeframe: str,
    config: ICTFeatureConfig = ICTFeatureConfig(),
) -> pd.DataFrame:
    """Compute causal features for one closed-bar timeframe."""
    d = bars.copy()
    d["atr"] = _atr(d, config.atr_period)
    rng = (d.high - d.low).replace(0.0, np.nan)
    d["body_atr"] = (d.close - d.open).abs() / d.atr
    d["body_ratio"] = (d.close - d.open).abs() / rng
    d["close_location"] = (d.close - d.low) / rng
    d["disp_bull"] = (
        (d.close > d.open)
        & (d.body_atr >= config.displacement_body_atr)
        & (d.body_ratio >= config.displacement_body_ratio)
        & (d.close_location >= 0.75)
    )
    d["disp_bear"] = (
        (d.close < d.open)
        & (d.body_atr >= config.displacement_body_atr)
        & (d.body_ratio >= config.displacement_body_ratio)
        & (d.close_location <= 0.25)
    )

    conf_hi, conf_lo = _confirmed_pivots(d, config.pivot_left, config.pivot_right)
    d["confirmed_swing_high"] = conf_hi
    d["confirmed_swing_low"] = conf_lo
    d["last_swing_high"] = conf_hi.ffill()
    d["last_swing_low"] = conf_lo.ffill()
    prev_hi = d.last_swing_high.shift(1)
    prev_lo = d.last_swing_low.shift(1)
    d["bos_bull"] = (d.close > prev_hi) & (d.close.shift(1) <= prev_hi.shift(1))
    d["bos_bear"] = (d.close < prev_lo) & (d.close.shift(1) >= prev_lo.shift(1))
    state = np.where(d.bos_bull, 1.0, np.where(d.bos_bear, -1.0, np.nan))
    d["structure_dir"] = pd.Series(state, index=d.index).ffill().fillna(0.0)
    d["mss_bull"] = d.bos_bull & d.structure_dir.shift(1).eq(-1.0)
    d["mss_bear"] = d.bos_bear & d.structure_dir.shift(1).eq(1.0)

    # Previous rolling liquidity is shifted: current bar never defines its own target.
    liq_hi = d.high.shift(1).rolling(config.sweep_lookback, min_periods=config.sweep_lookback).max()
    liq_lo = d.low.shift(1).rolling(config.sweep_lookback, min_periods=config.sweep_lookback).min()
    d["buy_liquidity"] = liq_hi
    d["sell_liquidity"] = liq_lo
    d["sweep_buy_side"] = (d.high > liq_hi) & (d.close < liq_hi)
    d["sweep_sell_side"] = (d.low < liq_lo) & (d.close > liq_lo)
    d["sweep_buy_depth_atr"] = ((d.high - liq_hi) / d.atr).where(d.sweep_buy_side)
    d["sweep_sell_depth_atr"] = ((liq_lo - d.low) / d.atr).where(d.sweep_sell_side)
    d["buy_sweep_age"] = _age_since(d.sweep_buy_side)
    d["sell_sweep_age"] = _age_since(d.sweep_sell_side)
    d["recent_buy_sweep"] = d.buy_sweep_age.le(config.sweep_max_age)
    d["recent_sell_sweep"] = d.sell_sweep_age.le(config.sweep_max_age)
    d["equal_high"] = (d.last_swing_high - d.last_swing_high.shift(1)).abs().le(config.equal_tolerance_atr * d.atr)
    d["equal_low"] = (d.last_swing_low - d.last_swing_low.shift(1)).abs().le(config.equal_tolerance_atr * d.atr)

    # FVG becomes observable on bar i close. Lifecycle is updated chronologically.
    bull_new = (d.low > d.high.shift(2)) & ((d.low - d.high.shift(2)) >= config.fvg_min_atr * d.atr)
    bear_new = (d.high < d.low.shift(2)) & ((d.low.shift(2) - d.high) >= config.fvg_min_atr * d.atr)
    n = len(d)
    bull_lo = np.full(n, np.nan); bull_hi = np.full(n, np.nan); bull_state = np.zeros(n, dtype=np.int8)
    bear_lo = np.full(n, np.nan); bear_hi = np.full(n, np.nan); bear_state = np.zeros(n, dtype=np.int8)
    active_bull: tuple[float, float] | None = None
    active_bear: tuple[float, float] | None = None
    for i in range(n):
        if active_bull is not None:
            lo, hi = active_bull
            if float(d.low.iat[i]) <= lo:
                active_bull = None
            else:
                bull_lo[i], bull_hi[i] = lo, hi
                bull_state[i] = 2 if float(d.low.iat[i]) < hi else 1
        if active_bear is not None:
            lo, hi = active_bear
            if float(d.high.iat[i]) >= hi:
                active_bear = None
            else:
                bear_lo[i], bear_hi[i] = lo, hi
                bear_state[i] = 2 if float(d.high.iat[i]) > lo else 1
        if bool(bull_new.iat[i]):
            active_bull = (float(d.high.iat[i - 2]), float(d.low.iat[i]))
            bull_lo[i], bull_hi[i], bull_state[i] = (*active_bull, 1)
        if bool(bear_new.iat[i]):
            active_bear = (float(d.high.iat[i]), float(d.low.iat[i - 2]))
            bear_lo[i], bear_hi[i], bear_state[i] = (*active_bear, 1)
    d["bull_fvg_low"], d["bull_fvg_high"], d["bull_fvg_state"] = bull_lo, bull_hi, bull_state
    d["bear_fvg_low"], d["bear_fvg_high"], d["bear_fvg_state"] = bear_lo, bear_hi, bear_state
    d["bull_fvg_distance_atr"] = ((d.close - pd.Series(bull_hi, index=d.index)) / d.atr).abs()
    d["bear_fvg_distance_atr"] = ((pd.Series(bear_lo, index=d.index) - d.close) / d.atr).abs()

    # Objective OB: last opposing candle immediately before displacement+BOS.
    new_bull_ob = d.disp_bull & d.bos_bull & (d.close.shift(1) < d.open.shift(1))
    new_bear_ob = d.disp_bear & d.bos_bear & (d.close.shift(1) > d.open.shift(1))
    d["bull_ob_low"] = d.low.shift(1).where(new_bull_ob).ffill()
    d["bull_ob_high"] = d.high.shift(1).where(new_bull_ob).ffill()
    d["bear_ob_low"] = d.low.shift(1).where(new_bear_ob).ffill()
    d["bear_ob_high"] = d.high.shift(1).where(new_bear_ob).ffill()
    bull_invalid = d.close < d.bull_ob_low
    bear_invalid = d.close > d.bear_ob_high
    bull_epoch = new_bull_ob.cumsum(); bear_epoch = new_bear_ob.cumsum()
    d["bull_ob_active"] = new_bull_ob | (~bull_invalid.groupby(bull_epoch).cummax() & bull_epoch.gt(0))
    d["bear_ob_active"] = new_bear_ob | (~bear_invalid.groupby(bear_epoch).cummax() & bear_epoch.gt(0))
    d["bull_ob_age"] = _age_since(new_bull_ob)
    d["bear_ob_age"] = _age_since(new_bear_ob)
    d["bull_ob_distance_atr"] = ((d.close - d.bull_ob_high) / d.atr).abs()
    d["bear_ob_distance_atr"] = ((d.bear_ob_low - d.close) / d.atr).abs()
    d["bull_breaker"] = bull_invalid & d.structure_dir.eq(-1)
    d["bear_breaker"] = bear_invalid & d.structure_dir.eq(1)

    lo, hi = d.last_swing_low, d.last_swing_high
    valid_range = hi.gt(lo)
    d["dealing_low"] = lo.where(valid_range)
    d["dealing_high"] = hi.where(valid_range)
    d["equilibrium"] = ((lo + hi) / 2.0).where(valid_range)
    d["range_position"] = ((d.close - lo) / (hi - lo)).where(valid_range)
    d["discount"] = d.range_position < 0.5
    d["premium"] = d.range_position > 0.5
    d["upside_target_atr"] = (d.buy_liquidity - d.close) / d.atr
    d["downside_target_atr"] = (d.close - d.sell_liquidity) / d.atr
    d["timeframe"] = timeframe
    return d


def build_feature_frames(
    m1_by_symbol: dict[str, pd.DataFrame],
    config: ICTFeatureConfig = ICTFeatureConfig(),
) -> dict[tuple[str, str], pd.DataFrame]:
    out: dict[tuple[str, str], pd.DataFrame] = {}
    for symbol, m1 in m1_by_symbol.items():
        for tf, minutes in TIMEFRAME_MINUTES.items():
            out[(symbol, tf)] = compute_timeframe_features(_resample_closed(m1, minutes), tf, config)
    return out


def _asof_row(frame: pd.DataFrame, signal_close_ms: int) -> pd.Series | None:
    close_ms = frame["close_ms"].to_numpy(np.int64)
    pos = int(np.searchsorted(close_ms, int(signal_close_ms), side="right") - 1)
    return None if pos < 0 else frame.iloc[pos]


def _tri(supportive: bool, conflicting: bool, known: bool = True) -> str:
    if not known:
        return "UNKNOWN"
    if supportive:
        return "SUPPORTIVE"
    if conflicting:
        return "CONFLICTING"
    return "NEUTRAL"


def classify_signal_features(
    signal: Any,
    frames: dict[tuple[str, str], pd.DataFrame],
    config: ICTFeatureConfig = ICTFeatureConfig(),
) -> dict[str, Any]:
    """Create one shadow row and M1..M12 statuses for an emitted signal."""
    rows = {tf: _asof_row(frames[(signal.symbol, tf)], int(signal.signal_close_ms)) for tf in TIMEFRAME_MINUTES}
    m15, h1, h4, d1 = rows["M15"], rows["H1"], rows["H4"], rows["D1"]
    side = str(signal.side).upper(); bull = side == "BUY"
    known = m15 is not None and h1 is not None and h4 is not None
    if not known:
        return {"signal_id": signal.signal_id, "M0": "SUPPORTIVE", **{f"M{i}": "UNKNOWN" for i in range(1, 13)}}
    assert m15 is not None and h1 is not None and h4 is not None

    structure_support = (h1.structure_dir > 0 and h4.structure_dir >= 0) if bull else (h1.structure_dir < 0 and h4.structure_dir <= 0)
    structure_conflict = (h1.structure_dir < 0 and h4.structure_dir < 0) if bull else (h1.structure_dir > 0 and h4.structure_dir > 0)
    sweep_support = bool(m15.recent_sell_sweep if bull else m15.recent_buy_sweep)
    sweep_conflict = bool(m15.recent_buy_sweep if bull else m15.recent_sell_sweep)
    fvg_support = bool((m15.bull_fvg_state > 0) if bull else (m15.bear_fvg_state > 0))
    fvg_conflict = bool((m15.bear_fvg_state > 0) if bull else (m15.bull_fvg_state > 0))
    ob_support = bool((h1.bull_ob_active and h1.bull_ob_distance_atr <= 1.5) if bull else (h1.bear_ob_active and h1.bear_ob_distance_atr <= 1.5))
    ob_conflict = bool((h1.bear_ob_active and h1.bear_ob_distance_atr <= 1.0) if bull else (h1.bull_ob_active and h1.bull_ob_distance_atr <= 1.0))
    pd_support = bool(h1.discount if bull else h1.premium)
    pd_conflict = bool(h1.premium if bull else h1.discount)
    disp_support = bool(m15.disp_bull if bull else m15.disp_bear)
    disp_conflict = bool(m15.disp_bear if bull else m15.disp_bull)
    target = float(m15.upside_target_atr if bull else m15.downside_target_atr)
    target_support = np.isfinite(target) and target >= config.target_min_atr
    target_conflict = np.isfinite(target) and target <= 0.25

    statuses = {
        "M1": _tri(structure_support, structure_conflict),
        "M2": _tri(sweep_support, sweep_conflict),
        "M3": _tri(fvg_support, fvg_conflict),
        "M4": _tri(ob_support, ob_conflict),
        "M5": _tri(pd_support, pd_conflict, np.isfinite(float(h1.range_position))),
        "M6": _tri(disp_support, disp_conflict),
        "M7": _tri(target_support, target_conflict, np.isfinite(target)),
    }
    reversal_support = sweep_support and (bool(m15.mss_bull) if bull else bool(m15.mss_bear)) and pd_support
    reversal_conflict = structure_conflict and pd_conflict and not sweep_support
    continuation_support = structure_support and (disp_support or fvg_support)
    continuation_conflict = structure_conflict and disp_conflict
    score = sum([structure_support, sweep_support, fvg_support, ob_support, pd_support, disp_support, target_support])
    anti = sum([structure_conflict, sweep_conflict, fvg_conflict, ob_conflict, pd_conflict, disp_conflict, target_conflict])
    statuses["M8"] = "NEUTRAL"  # overwritten after causal duplicate classification
    statuses["M9"] = "NEUTRAL"  # overwritten after cross-symbol SMT alignment
    statuses["M10"] = _tri(reversal_support, reversal_conflict)
    statuses["M11"] = _tri(continuation_support, continuation_conflict)
    statuses["M12"] = _tri(score >= 4 and score >= anti + 2, anti >= 4 and anti >= score + 2)

    er = abs(float(h1.close) - float(frames[(signal.symbol, "H1")].loc[: h1.name].iloc[-20].close)) if len(frames[(signal.symbol, "H1")].loc[: h1.name]) >= 20 else np.nan
    path = frames[(signal.symbol, "H1")].loc[: h1.name].tail(20).close.diff().abs().sum()
    efficiency = float(er / path) if np.isfinite(er) and path > 0 else np.nan
    atr_pct = float(m15.atr / m15.close) if m15.close else np.nan
    regime = "TRENDING" if np.isfinite(efficiency) and efficiency >= 0.30 else "RANGING"
    vol_regime = "HIGH" if np.isfinite(atr_pct) and atr_pct >= 0.006 else "LOW"
    row = {
        "signal_id": signal.signal_id, "symbol": signal.symbol, "combo_id": int(signal.combo_id),
        "combo_name": signal.combo_name, "strategy_key": f"{signal.symbol}/{int(signal.combo_id)}",
        "side": side, "timeframe": signal.timeframe, "signal_close_ms": int(signal.signal_close_ms),
        "entry_price": float(signal.entry_price), "regime": regime, "volatility_regime": vol_regime,
        "h1_structure_dir": int(h1.structure_dir), "h4_structure_dir": int(h4.structure_dir),
        "d1_structure_dir": int(d1.structure_dir) if d1 is not None else 0,
        "m15_recent_buy_sweep": bool(m15.recent_buy_sweep), "m15_recent_sell_sweep": bool(m15.recent_sell_sweep),
        "m15_bull_fvg_state": int(m15.bull_fvg_state), "m15_bear_fvg_state": int(m15.bear_fvg_state),
        "h1_bull_ob_active": bool(h1.bull_ob_active), "h1_bear_ob_active": bool(h1.bear_ob_active),
        "h1_range_position": float(h1.range_position) if np.isfinite(h1.range_position) else np.nan,
        "m15_body_atr": float(m15.body_atr) if np.isfinite(m15.body_atr) else np.nan,
        "target_atr": target, "efficiency_ratio_h1": efficiency, "atr_pct_m15": atr_pct,
        "M0": "SUPPORTIVE", **statuses,
    }
    return row


def add_smt_status(shadow: pd.DataFrame, config: ICTFeatureConfig = ICTFeatureConfig()) -> pd.DataFrame:
    """Attach causal BTC/ETH structural divergence using synchronized closed M15 rows."""
    out = shadow.copy()
    out["M9"] = "UNKNOWN"
    # A signal sees only features already attached at or before its own timestamp.
    by_sym = {s: g.sort_values("signal_close_ms") for s, g in out.groupby("symbol")}
    if set(by_sym) != {"BTC-USDT", "ETH-USDT"}:
        return out
    other = {"BTC-USDT": "ETH-USDT", "ETH-USDT": "BTC-USDT"}
    for idx, r in out.iterrows():
        o = by_sym[other[r.symbol]]
        pos = np.searchsorted(o.signal_close_ms.to_numpy(np.int64), int(r.signal_close_ms), side="right") - 1
        if pos < 0:
            continue
        rr = o.iloc[int(pos)]
        if int(r.h1_structure_dir) == int(rr.h1_structure_dir):
            out.at[idx, "M9"] = "NEUTRAL"
        elif r.side == "BUY":
            out.at[idx, "M9"] = "SUPPORTIVE" if int(r.h1_structure_dir) > int(rr.h1_structure_dir) else "CONFLICTING"
        else:
            out.at[idx, "M9"] = "SUPPORTIVE" if int(r.h1_structure_dir) < int(rr.h1_structure_dir) else "CONFLICTING"
    return out


def filter_signal_ids(shadow: pd.DataFrame, model: str, mechanism: str) -> set[str]:
    if model == "M0":
        return set(shadow.signal_id.astype(str))
    status = shadow[model].astype(str)
    if mechanism == "CONFLICT_ONLY":
        keep = status.ne("CONFLICTING")
    elif mechanism == "REQUIRE_CONFIRMATION":
        keep = status.eq("SUPPORTIVE")
    else:
        raise ValueError(f"Unknown mechanism: {mechanism}")
    return set(shadow.loc[keep, "signal_id"].astype(str))
