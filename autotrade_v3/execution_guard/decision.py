"""Pure causal Execution Guard decision state transitions (shared by LAB and LIVE)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .config import (
    FROZEN_GUARD_PARAMS,
    GuardMode,
    GuardParams,
    get_timeframe_guard_spec,
    round_limit_price_to_tick,
)
from .features import M15_MS, FomoFeatures, M15IndicatorArrays, adverse_wick_ratio


@dataclass(frozen=True)
class InitialGuardAction:
    """Initial deterministic decision at closed signal timestamp T0."""

    signal_id: str
    strategy_key: str
    mode: GuardMode
    action: Literal["MARKET_NOW", "CANCELLED", "WAIT_CONFIRM", "PENDING_LIMIT"]
    reason: str
    is_fomo_shock: bool
    raw_limit_price: float | None = None
    limit_price: float | None = None
    invalidation_price: float | None = None
    confirm_target_open_ms: int | None = None
    expire_time_ms: int | None = None


@dataclass(frozen=True)
class M2ConfirmResult:
    """Result of M2 confirmation check on the closed cooldown M15 bar."""

    resolved: bool
    confirmed: bool
    reason: str
    confirm_bar_close_ms: int | None
    confirm_adverse_wick: float | None
    confirm_hold_ok: bool | None


def evaluate_initial_guard(
    *,
    signal_id: str,
    strategy_key: str,
    mode: GuardMode,
    side: Literal["BUY", "SELL"],
    timeframe: str,
    entry_price: float,
    features: FomoFeatures,
    tick_size: float | None = None,
    params: GuardParams = FROZEN_GUARD_PARAMS,
) -> InitialGuardAction:
    """Compute initial guard decision strictly from closed T0 signal and M15 features."""
    t0 = int(features.signal_close_ms)
    if mode == "M0":
        return InitialGuardAction(
            signal_id=signal_id,
            strategy_key=strategy_key,
            mode="M0",
            action="MARKET_NOW",
            reason="M0_PASSTHROUGH",
            is_fomo_shock=features.is_fomo_shock,
        )

    if not features.is_fomo_shock:
        return InitialGuardAction(
            signal_id=signal_id,
            strategy_key=strategy_key,
            mode=mode,
            action="MARKET_NOW",
            reason="NO_FOMO_MARKET_NOW",
            is_fomo_shock=False,
        )

    if mode == "M1":
        if features.adverse_wick_ratio >= params.wick_threshold:
            return InitialGuardAction(
                signal_id=signal_id,
                strategy_key=strategy_key,
                mode="M1",
                action="CANCELLED",
                reason="FOMO_WICK_VETO",
                is_fomo_shock=True,
            )
        return InitialGuardAction(
            signal_id=signal_id,
            strategy_key=strategy_key,
            mode="M1",
            action="MARKET_NOW",
            reason="FOMO_WICK_OK",
            is_fomo_shock=True,
        )

    if mode == "M2":
        # Wait for the next M15 bar: opens at T0+1ms, closes at T0 + 15m
        confirm_open = t0 + 1
        confirm_close = confirm_open + M15_MS - 1
        return InitialGuardAction(
            signal_id=signal_id,
            strategy_key=strategy_key,
            mode="M2",
            action="WAIT_CONFIRM",
            reason="M2_WAIT_NEXT_M15_CLOSE",
            is_fomo_shock=True,
            confirm_target_open_ms=confirm_open,
            expire_time_ms=confirm_close + M15_MS,
        )

    if mode == "M3":
        if features.cluster_range <= 0.0:
            return InitialGuardAction(
                signal_id=signal_id,
                strategy_key=strategy_key,
                mode="M3",
                action="MARKET_NOW",
                reason="M3_ZERO_RANGE_FALLBACK",
                is_fomo_shock=True,
            )
        tf_spec = get_timeframe_guard_spec(timeframe)
        if side.upper() == "BUY":
            raw_limit = features.cluster_high - tf_spec.retracement * features.cluster_range
            inv_px = features.cluster_low
        else:
            raw_limit = features.cluster_low + tf_spec.retracement * features.cluster_range
            inv_px = features.cluster_high

        limit_px = round_limit_price_to_tick(
            raw_limit,
            features.symbol,
            side,
            tick_size=tick_size,
        )
        # Ensure invalidation level matches spike cluster origin and TTL is absolute time
        ttl_end_ms = t0 + 1 + int(tf_spec.ttl_min) * 60_000
        return InitialGuardAction(
            signal_id=signal_id,
            strategy_key=strategy_key,
            mode="M3",
            action="PENDING_LIMIT",
            reason="M3_PULLBACK_LIMIT",
            is_fomo_shock=True,
            raw_limit_price=float(raw_limit),
            limit_price=float(limit_px),
            invalidation_price=float(inv_px),
            expire_time_ms=ttl_end_ms,
        )

    raise ValueError(f"Unknown guard mode: {mode!r}")


def evaluate_m2_confirmation(
    *,
    side: Literal["BUY", "SELL"],
    features: FomoFeatures,
    m15: M15IndicatorArrays,
    params: GuardParams = FROZEN_GUARD_PARAMS,
) -> M2ConfirmResult:
    """Check whether the next closed M15 bar immediately following T0 confirms entry."""
    i1 = features.m15_idx + 1
    expected_open = int(features.signal_close_ms) + 1
    if i1 >= m15.n_bars:
        return M2ConfirmResult(
            resolved=False,
            confirmed=False,
            reason="COOLDOWN_WAITING_NEXT_M15",
            confirm_bar_close_ms=None,
            confirm_adverse_wick=None,
            confirm_hold_ok=None,
        )
    if int(m15.open_ms[i1]) != expected_open:
        return M2ConfirmResult(
            resolved=True,
            confirmed=False,
            reason="COOLDOWN_MISSING_EXPECTED_M15_BAR",
            confirm_bar_close_ms=int(m15.close_ms[i1]),
            confirm_adverse_wick=None,
            confirm_hold_ok=False,
        )

    c1_open = float(m15.opens[i1])
    c1_high = float(m15.highs[i1])
    c1_low = float(m15.lows[i1])
    c1_close = float(m15.closes[i1])
    c1_close_ms = int(m15.close_ms[i1])

    if side.upper() == "BUY":
        hold_level = features.cluster_low + params.cooldown_hold_ratio * features.cluster_range
        hold_ok = c1_close >= hold_level
    else:
        hold_level = features.cluster_high - params.cooldown_hold_ratio * features.cluster_range
        hold_ok = c1_close <= hold_level

    c1_wick = adverse_wick_ratio(c1_open, c1_high, c1_low, c1_close, side)
    wick_ok = c1_wick < params.wick_threshold

    if hold_ok and wick_ok:
        return M2ConfirmResult(
            resolved=True,
            confirmed=True,
            reason="COOLDOWN_CONFIRMED",
            confirm_bar_close_ms=c1_close_ms,
            confirm_adverse_wick=c1_wick,
            confirm_hold_ok=hold_ok,
        )
    reason = "COOLDOWN_HOLD_FAILED" if not hold_ok else "COOLDOWN_WICK_FAILED"
    return M2ConfirmResult(
        resolved=True,
        confirmed=False,
        reason=reason,
        confirm_bar_close_ms=c1_close_ms,
        confirm_adverse_wick=c1_wick,
        confirm_hold_ok=hold_ok,
    )


def check_m3_inv_a_bar(
    *,
    side: Literal["BUY", "SELL"],
    m15_close: float,
    cluster_low: float,
    cluster_high: float,
) -> bool:
    """Return True if closed M15 bar closes strictly beyond spike cluster origin (INV_A)."""
    if side.upper() == "BUY":
        return float(m15_close) < float(cluster_low)
    return float(m15_close) > float(cluster_high)
