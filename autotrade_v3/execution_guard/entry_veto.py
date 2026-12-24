"""Pure entry-veto helpers: D6 cross-asset BTC/ETH ATR guard and C1 NO_SUN weekday filter.

Source of truth: ``_local_d6_c1_nosun/SPEC_D6_C1_NOSUN.md`` (lab-approved, Owner sign-off required
before enabling ``V3_ENTRY_VETO_MODE=live``). This module performs no IO, DB or network access.

Rules
-----
D6 (7 combos): look at the *peer* coin's closed M15 bars aligned on ``signal_close_ms``.
    TR[k]          = max(high[k], close[k-1]) - min(low[k], close[k-1])
    ATR14_prior    = mean(TR[i-17 : i-3])          (14 TR values, SMA)
    peer_atr       = sign * (close[i] - close[i-4]) / ATR14_prior     (sign: BUY=+1, SELL=-1)
    veto when peer_atr <= -1.0. Missing/gapped/misaligned bars or ATR14_prior <= 0 -> fail-open.

NO_SUN (1 combo): veto when the decision timestamp ``signal_close_ms + 1`` is a Sunday in UTC.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from .features import M15_MS, _normalize_m15_frame

REASON_D6 = "D6_CROSS_ATR"
REASON_NO_SUN = "C1_NO_SUN"
REASON_PEER_UNAVAILABLE = "D6_PEER_UNAVAILABLE"

D6_STRATEGY_KEYS: frozenset[str] = frozenset({
    "BTC-USDT/104",
    "ETH-USDT/31007",
    "ETH-USDT/31008",
    "ETH-USDT/31009",
    # ETH-USDT/31017 (TV17) removed in PLUS61 PR 2a: lab 330602e has no D6 veto for TV17.
    "ETH-USDT/31022",
    "ETH-USDT/31030",
})
NO_SUN_STRATEGY_KEYS: frozenset[str] = frozenset({"ETH-USDT/1"})

PEER_SYMBOL: dict[str, str] = {"BTC-USDT": "ETH-USDT", "ETH-USDT": "BTC-USDT"}

D6_ATR_PERIOD = 14
D6_MOMENTUM_BARS = 4
D6_LOOKBACK_BARS = 19  # i-18 .. i
D6_THRESHOLD = -1.0

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class EntryVetoDecision:
    """Outcome of an entry-veto rule for one signal.

    ``blocked`` is the rule verdict. ``reason`` is set when a block applies, or when D6 fails open
    (``REASON_PEER_UNAVAILABLE``). ``peer_atr`` is populated for D6 only when it was computed.
    """

    strategy_key: str
    signal_close_ms: int
    blocked: bool
    reason: str | None
    peer_atr: float | None = None


def strategy_key_of(symbol: str, combo_id: int) -> str:
    return f"{str(symbol).strip().upper()}/{int(combo_id)}"


def is_sunday_utc_ms(ts_ms: int) -> bool:
    """True when the epoch-millisecond timestamp falls on a Sunday in UTC (weekday() == 6)."""
    return (_EPOCH + timedelta(milliseconds=int(ts_ms))).weekday() == 6


def has_closed_bar(bars: pd.DataFrame | None, close_ms: int) -> bool:
    """True when ``bars`` contains an M15 bar whose ``close_ms`` equals ``close_ms``."""
    if bars is None or bars.empty:
        return False
    try:
        _df, _open_ms, closes = _normalize_m15_frame(bars)
    except (ValueError, KeyError):
        return False
    return bool(np.any(closes == int(close_ms)))


def d6_peer_atr(
    peer_bars: pd.DataFrame | None,
    *,
    side: str,
    signal_close_ms: int,
) -> float | None:
    """Return the D6 ``peer_atr`` ratio, or ``None`` when it cannot be computed (fail-open).

    ``peer_bars`` must hold closed M15 bars of the peer coin with columns ``high``, ``low``,
    ``close`` and ``close_time`` or ``open_time`` (or a UTC DatetimeIndex).
    """
    sign = {"BUY": 1.0, "SELL": -1.0}.get(str(side).strip().upper())
    if sign is None or peer_bars is None or peer_bars.empty:
        return None
    if not {"high", "low", "close"}.issubset(peer_bars.columns):
        return None
    try:
        df, _open_ms, close_ms = _normalize_m15_frame(peer_bars)
    except (ValueError, KeyError):
        return None

    t0 = int(signal_close_ms)
    matches = np.nonzero(close_ms == t0)[0]
    if matches.size != 1:
        return None
    i = int(matches[0])
    if i < D6_LOOKBACK_BARS - 1:
        return None
    window = close_ms[i - (D6_LOOKBACK_BARS - 1): i + 1]
    if not np.all(np.diff(window) == M15_MS):
        return None  # gap or duplicate bar inside the lookback window

    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    if not np.all(np.isfinite(highs[i - 18: i + 1])) or not np.all(np.isfinite(lows[i - 18: i + 1])) \
            or not np.all(np.isfinite(closes[i - 18: i + 1])):
        return None

    # TR[k] for k in [i-17, i-4] (python slice TR[i-17 : i-3]) uses close[k-1].
    tr_values = []
    for k in range(i - 17, i - 3):
        prev_close = closes[k - 1]
        tr_values.append(max(highs[k], prev_close) - min(lows[k], prev_close))
    atr_prior = float(np.mean(tr_values))
    if not math.isfinite(atr_prior) or atr_prior <= 0.0:
        return None  # ATR=0 -> fail-open per spec

    momentum = closes[i] - closes[i - D6_MOMENTUM_BARS]
    value = sign * float(momentum) / atr_prior
    return value if math.isfinite(value) else None


def evaluate_entry_veto(
    *,
    symbol: str,
    combo_id: int,
    side: str,
    signal_close_ms: int,
    peer_bars: pd.DataFrame | None = None,
) -> EntryVetoDecision | None:
    """Evaluate D6 or NO_SUN for one signal. Returns ``None`` when no rule covers the strategy key."""
    skey = strategy_key_of(symbol, combo_id)
    t0 = int(signal_close_ms)

    if skey in NO_SUN_STRATEGY_KEYS:
        blocked = is_sunday_utc_ms(t0 + 1)
        return EntryVetoDecision(
            strategy_key=skey,
            signal_close_ms=t0,
            blocked=blocked,
            reason=REASON_NO_SUN if blocked else None,
        )

    if skey in D6_STRATEGY_KEYS:
        atr_value = d6_peer_atr(peer_bars, side=side, signal_close_ms=t0)
        if atr_value is None:
            return EntryVetoDecision(
                strategy_key=skey,
                signal_close_ms=t0,
                blocked=False,
                reason=REASON_PEER_UNAVAILABLE,
            )
        blocked = atr_value <= D6_THRESHOLD
        return EntryVetoDecision(
            strategy_key=skey,
            signal_close_ms=t0,
            blocked=blocked,
            reason=REASON_D6 if blocked else None,
            peer_atr=atr_value,
        )

    return None


def peer_symbol_for(symbol: str) -> str | None:
    return PEER_SYMBOL.get(str(symbol).strip().upper())


__all__ = [
    "D6_STRATEGY_KEYS",
    "EntryVetoDecision",
    "NO_SUN_STRATEGY_KEYS",
    "PEER_SYMBOL",
    "REASON_D6",
    "REASON_NO_SUN",
    "REASON_PEER_UNAVAILABLE",
    "d6_peer_atr",
    "evaluate_entry_veto",
    "has_closed_bar",
    "is_sunday_utc_ms",
    "peer_symbol_for",
    "strategy_key_of",
]
