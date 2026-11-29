"""Backtest simulator adapter for canonical Execution Guard 15m (autotrade_v3.execution_guard)."""
from __future__ import annotations

from dataclasses import dataclass, replace
import heapq
from typing import Any, Literal

import numpy as np
import pandas as pd

from autotrade_v3.engine.execution_simulator import ExecutionEvent, SimulationResult, TradeRecord
from autotrade_v3.engine.risk_manager import RiskConfig
from autotrade_v3.engine.signal_engine import Signal
from autotrade_v3.sim.account import AccountLedger
from autotrade_v3.sim.admission import Portfolio
from autotrade_v3.sim.ambiguity import AmbiguityPolicy, normalize_ambiguity_policy, resolve_tp_and_sl
from autotrade_v3.sim.costs import CostModel, LegCostBreakdown, exit_reason_to_order_type
from autotrade_v3.sim.engine import (
    MODE_C_SIMULATION_LIMITS,
    _PendingPortfolioLeg,
    _build_exit_rules,
    _build_leg_specs,
    _resolve_exit_policy,
    _resolve_signal_id,
    _to_execution_event,
)
from autotrade_v3.sim.leg import simulate_leg
from autotrade_v3.sim.types import Event, ExitRules, LegOutcome, LegSpec, M1BarArrays, SignalDecision

from .config import (
    DEFAULT_SYMBOL_PRICE_TICK,
    FROZEN_GUARD_PARAMS,
    GuardMode,
    GuardParams,
    canonical_strategy_key,
    get_timeframe_guard_spec,
)
from .decision import (
    check_m3_inv_a_bar,
    evaluate_initial_guard,
    evaluate_m2_confirmation,
)
from .features import FomoFeatures, M15IndicatorArrays, evaluate_fomo_features

DEFAULT_LIMIT_MAKER_FEE = 0.0002

FillModelName = Literal["FILL_A", "FILL_B", "FILL_C"]
InvalidationPolicy = Literal["INV_A", "INV_B", "INV_C"]
GuardState = Literal[
    "IDLE",
    "MARKET_NOW",
    "WAIT_CONFIRM",
    "PENDING_LIMIT",
    "FILLED",
    "CANCELLED",
    "EXPIRED",
]


@dataclass(frozen=True)
class FillPolicy:
    """Backtest limit execution fill model & invalidation policy (FILL_B or FILL_C)."""

    fill_model: FillModelName = "FILL_C"
    invalidation_policy: InvalidationPolicy = "INV_A"
    penetration_bps: float = 2.0
    latency_m1_bars: int = 1
    no_same_bar_tp: bool = True
    entry_market_slippage_bps: float = 2.0


FILL_POLICY_B = FillPolicy(
    fill_model="FILL_B",
    invalidation_policy="INV_A",
    penetration_bps=0.0,
    latency_m1_bars=0,
    no_same_bar_tp=True,
    entry_market_slippage_bps=2.0,
)

FILL_POLICY_C = FillPolicy(
    fill_model="FILL_C",
    invalidation_policy="INV_A",
    penetration_bps=2.0,
    latency_m1_bars=1,
    no_same_bar_tp=True,
    entry_market_slippage_bps=2.0,
)


@dataclass(frozen=True)
class GuardSimDecision:
    signal_id: str
    strategy_key: str
    mode: str
    initial_state: GuardState
    terminal_state: GuardState
    filled: bool
    reason: str
    is_fomo_shock: bool
    entry_bar_idx: int | None
    entry_time_ms: int | None
    entry_order_type: Literal["entry_market", "entry_limit"] | None
    filled_at_bar_open: bool
    limit_price: float | None
    raw_limit_price: float | None
    fill_price_override: float | None
    submission_bar_idx: int | None = None
    resolution_bar_idx: int | None = None
    confirm_bar_close_ms: int | None = None
    confirm_adverse_wick: float | None = None
    confirm_hold_ok: bool | None = None


class LimitAwareSignedFundingCostModel(CostModel):
    """Signed funding model matching canonical 3Y research + passive Maker limit entries."""

    def evaluate_leg(self, *, side: str, **kwargs: Any) -> LegCostBreakdown:
        cost = super().evaluate_leg(side=side, **kwargs)
        signed = cost.funding_cost if side.upper() in ("BUY", "L") else -cost.funding_cost
        return replace(cost, funding_cost=signed, net_pnl=cost.net_pnl + cost.funding_cost - signed)

    def evaluate_leg_with_entry_type(
        self,
        *,
        symbol: str,
        side: str,
        notional: float,
        entry_px_raw: float,
        exit_px_trigger: float,
        exit_reason: str,
        entry_time_ms: int = 0,
        exit_time_ms: int = 0,
        entry_px_fill_override: float | None = None,
        entry_order_type: str = "entry_market",
        maker_fee_rate: float = DEFAULT_LIMIT_MAKER_FEE,
    ) -> LegCostBreakdown:
        if entry_order_type == "entry_market":
            return self.evaluate_leg(
                symbol=symbol,
                side=side,
                notional=notional,
                entry_px_raw=entry_px_raw,
                exit_px_trigger=exit_px_trigger,
                exit_reason=exit_reason,
                entry_time_ms=entry_time_ms,
                exit_time_ms=exit_time_ms,
                entry_px_fill_override=entry_px_fill_override,
            )

        p = self.params_for(symbol)
        is_buy = side.upper() in ("BUY", "L")
        exit_order_type = exit_reason_to_order_type(exit_reason)

        entry_px_fill = float(entry_px_fill_override) if entry_px_fill_override is not None else float(entry_px_raw)
        exit_px_fill = self.fill_price(
            exit_px_trigger, symbol=symbol, side=side, is_entry=False, order_type=exit_order_type
        )
        qty = float(notional / entry_px_fill)

        half_spread_frac = p.half_spread_bps / 10000.0
        exit_slip_frac = p.slippage_bps_for(exit_order_type) / 10000.0

        spread_cost = float((exit_px_trigger * half_spread_frac) * qty)
        slippage_cost = float((exit_px_trigger * exit_slip_frac) * qty)

        fee_entry = float(qty * entry_px_fill * maker_fee_rate)
        fee_exit = float(qty * exit_px_fill * p.fee_rate_for(exit_order_type))
        fee_total = float(fee_entry + fee_exit)

        raw_funding = self.compute_funding_cost(
            symbol=symbol,
            notional=notional,
            entry_time_ms=entry_time_ms,
            exit_time_ms=exit_time_ms,
        )
        signed_funding = raw_funding if is_buy else -raw_funding

        if is_buy:
            gross_pnl_raw = float((exit_px_trigger - entry_px_raw) * qty)
            gross_pnl_fill = float((exit_px_fill - entry_px_fill) * qty)
        else:
            gross_pnl_raw = float((entry_px_raw - exit_px_trigger) * qty)
            gross_pnl_fill = float((entry_px_fill - exit_px_fill) * qty)

        net_pnl = float(
            gross_pnl_raw - fee_entry - fee_exit - spread_cost - slippage_cost - signed_funding
        )
        return LegCostBreakdown(
            entry_px_raw=float(entry_px_raw),
            entry_px_fill=entry_px_fill,
            exit_px_trigger=float(exit_px_trigger),
            exit_px_fill=exit_px_fill,
            qty=qty,
            fee_entry=fee_entry,
            fee_exit=fee_exit,
            spread_cost=spread_cost,
            slippage_cost=slippage_cost,
            funding_cost=signed_funding,
            gross_pnl_raw=gross_pnl_raw,
            gross_pnl_fill=gross_pnl_fill,
            fee_total=fee_total,
            net_pnl=net_pnl,
        )


def resolve_guard_m1_sim(
    sig: Signal,
    mode: GuardMode,
    features: FomoFeatures,
    m15: M15IndicatorArrays,
    m1: M1BarArrays,
    *,
    params: GuardParams = FROZEN_GUARD_PARAMS,
    fill_policy: FillPolicy = FILL_POLICY_C,
) -> GuardSimDecision:
    """Resolve Execution Guard decision against historical M1 bars using shared guard rules."""
    t0 = int(sig.signal_close_ms)
    idx0 = int(np.searchsorted(m1.t_ms, t0 + 1))
    skey = canonical_strategy_key(sig.symbol, sig.combo_id)

    init = evaluate_initial_guard(
        signal_id=sig.signal_id,
        strategy_key=skey,
        mode=mode,
        side=sig.side,  # type: ignore[arg-type]
        timeframe=sig.timeframe,
        entry_price=float(sig.entry_price),
        features=features,
        params=params,
    )

    def _no_bar(init_state: GuardState) -> GuardSimDecision:
        return GuardSimDecision(
            signal_id=sig.signal_id,
            strategy_key=skey,
            mode=mode,
            initial_state=init_state,
            terminal_state="EXPIRED",
            filled=False,
            reason="NO_M1_BAR_AFTER_SIGNAL",
            is_fomo_shock=features.is_fomo_shock,
            entry_bar_idx=None,
            entry_time_ms=None,
            entry_order_type=None,
            filled_at_bar_open=False,
            limit_price=init.limit_price,
            raw_limit_price=init.raw_limit_price,
            fill_price_override=None,
            submission_bar_idx=None,
            resolution_bar_idx=None,
        )

    if init.action == "CANCELLED":
        return GuardSimDecision(
            signal_id=sig.signal_id,
            strategy_key=skey,
            mode=mode,
            initial_state="MARKET_NOW",
            terminal_state="CANCELLED",
            filled=False,
            reason=init.reason,
            is_fomo_shock=init.is_fomo_shock,
            entry_bar_idx=None,
            entry_time_ms=None,
            entry_order_type=None,
            filled_at_bar_open=False,
            limit_price=None,
            raw_limit_price=None,
            fill_price_override=None,
            submission_bar_idx=idx0 if idx0 < m1.n_bars else None,
            resolution_bar_idx=idx0 if idx0 < m1.n_bars else None,
        )

    if init.action == "MARKET_NOW":
        if idx0 < 0 or idx0 >= m1.n_bars:
            return _no_bar("MARKET_NOW")
        return GuardSimDecision(
            signal_id=sig.signal_id,
            strategy_key=skey,
            mode=mode,
            initial_state="MARKET_NOW",
            terminal_state="FILLED",
            filled=True,
            reason=init.reason,
            is_fomo_shock=init.is_fomo_shock,
            entry_bar_idx=idx0,
            entry_time_ms=int(m1.t_ms[idx0]),
            entry_order_type="entry_market",
            filled_at_bar_open=True,
            limit_price=None,
            raw_limit_price=None,
            fill_price_override=None,
            submission_bar_idx=idx0,
            resolution_bar_idx=idx0,
        )

    if init.action == "WAIT_CONFIRM":
        m2 = evaluate_m2_confirmation(side=sig.side, features=features, m15=m15, params=params)  # type: ignore[arg-type]
        if not m2.resolved or m2.confirm_bar_close_ms is None:
            return _no_bar("WAIT_CONFIRM")
        idx1 = int(np.searchsorted(m1.t_ms, int(m2.confirm_bar_close_ms) + 1))
        if not m2.confirmed:
            return GuardSimDecision(
                signal_id=sig.signal_id,
                strategy_key=skey,
                mode=mode,
                initial_state="WAIT_CONFIRM",
                terminal_state="CANCELLED",
                filled=False,
                reason=m2.reason,
                is_fomo_shock=True,
                entry_bar_idx=None,
                entry_time_ms=None,
                entry_order_type=None,
                filled_at_bar_open=False,
                limit_price=None,
                raw_limit_price=None,
                fill_price_override=None,
                submission_bar_idx=idx0 if idx0 < m1.n_bars else None,
                resolution_bar_idx=min(idx1, m1.n_bars - 1) if m1.n_bars > 0 else None,
                confirm_bar_close_ms=m2.confirm_bar_close_ms,
                confirm_adverse_wick=m2.confirm_adverse_wick,
                confirm_hold_ok=m2.confirm_hold_ok,
            )
        if idx1 < 0 or idx1 >= m1.n_bars:
            return _no_bar("WAIT_CONFIRM")
        return GuardSimDecision(
            signal_id=sig.signal_id,
            strategy_key=skey,
            mode=mode,
            initial_state="WAIT_CONFIRM",
            terminal_state="FILLED",
            filled=True,
            reason=m2.reason,
            is_fomo_shock=True,
            entry_bar_idx=idx1,
            entry_time_ms=int(m1.t_ms[idx1]),
            entry_order_type="entry_market",
            filled_at_bar_open=True,
            limit_price=None,
            raw_limit_price=None,
            fill_price_override=None,
            submission_bar_idx=idx0 if idx0 < m1.n_bars else None,
            resolution_bar_idx=idx1,
            confirm_bar_close_ms=m2.confirm_bar_close_ms,
            confirm_adverse_wick=m2.confirm_adverse_wick,
            confirm_hold_ok=m2.confirm_hold_ok,
        )

    # M3 PENDING_LIMIT
    assert init.limit_price is not None and init.expire_time_ms is not None
    limit_px = float(init.limit_price)
    raw_limit_px = float(init.raw_limit_price or limit_px)
    ttl_end_ms = int(init.expire_time_ms)
    tf_spec = get_timeframe_guard_spec(sig.timeframe)
    j_start = idx0 + max(0, int(fill_policy.latency_m1_bars))
    if j_start < 0 or j_start >= m1.n_bars or int(m1.t_ms[j_start]) >= ttl_end_ms:
        return _no_bar("PENDING_LIMIT")

    tick = DEFAULT_SYMBOL_PRICE_TICK.get(sig.symbol.upper(), 0.01)
    if fill_policy.fill_model == "FILL_A":
        req_pen = 0.0
    elif fill_policy.fill_model == "FILL_B":
        req_pen = tick
    elif fill_policy.fill_model == "FILL_C":
        bps_pen = limit_px * (float(fill_policy.penetration_bps) / 10000.0)
        req_pen = max(tick, bps_pen)
    else:
        raise ValueError(f"Unknown fill_model: {fill_policy.fill_model!r}")

    check_inv_a = fill_policy.invalidation_policy in ("INV_A", "INV_C")
    next_m15_idx = features.m15_idx + 1
    opens = m1.opens if m1.opens is not None else m1.closes
    slip_frac = float(fill_policy.entry_market_slippage_bps) / 10000.0

    j = j_start
    while j < m1.n_bars and int(m1.t_ms[j]) < ttl_end_ms:
        bar_t_ms = int(m1.t_ms[j])
        if check_inv_a:
            while next_m15_idx < m15.n_bars and int(m15.close_ms[next_m15_idx]) < bar_t_ms:
                if check_m3_inv_a_bar(
                    side=sig.side,  # type: ignore[arg-type]
                    m15_close=float(m15.closes[next_m15_idx]),
                    cluster_low=features.cluster_low,
                    cluster_high=features.cluster_high,
                ):
                    return GuardSimDecision(
                        signal_id=sig.signal_id,
                        strategy_key=skey,
                        mode=mode,
                        initial_state="PENDING_LIMIT",
                        terminal_state="CANCELLED",
                        filled=False,
                        reason="LIMIT_INVALIDATED_M15_CLOSE",
                        is_fomo_shock=True,
                        entry_bar_idx=None,
                        entry_time_ms=None,
                        entry_order_type=None,
                        filled_at_bar_open=False,
                        limit_price=limit_px,
                        raw_limit_price=raw_limit_px,
                        fill_price_override=None,
                        submission_bar_idx=j_start,
                        resolution_bar_idx=j,
                    )
                next_m15_idx += 1

        op = float(opens[j])
        hi = float(m1.highs[j])
        lo = float(m1.lows[j])

        if sig.side == "BUY":
            if j == j_start and op <= limit_px:
                if op * (1.0 + slip_frac) <= limit_px + 1e-12:
                    return GuardSimDecision(
                        signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                        initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                        reason="LIMIT_MARKETABLE_TAKER", is_fomo_shock=True,
                        entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_market",
                        filled_at_bar_open=True, limit_price=limit_px, raw_limit_price=raw_limit_px,
                        fill_price_override=None, submission_bar_idx=j_start, resolution_bar_idx=j,
                    )
            elif j > j_start and op <= limit_px - req_pen:
                return GuardSimDecision(
                    signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                    initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                    reason="LIMIT_GAP_THROUGH_RESTING", is_fomo_shock=True,
                    entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_limit",
                    filled_at_bar_open=True, limit_price=limit_px, raw_limit_price=raw_limit_px,
                    fill_price_override=min(op, limit_px), submission_bar_idx=j_start, resolution_bar_idx=j,
                )
            if lo <= (limit_px - req_pen + 1e-12):
                return GuardSimDecision(
                    signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                    initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                    reason="LIMIT_RESTING_FILL_MAKER", is_fomo_shock=True,
                    entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_limit",
                    filled_at_bar_open=False, limit_price=limit_px, raw_limit_price=raw_limit_px,
                    fill_price_override=limit_px, submission_bar_idx=j_start, resolution_bar_idx=j,
                )
        else:
            if j == j_start and op >= limit_px:
                if op * (1.0 - slip_frac) >= limit_px - 1e-12:
                    return GuardSimDecision(
                        signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                        initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                        reason="LIMIT_MARKETABLE_TAKER", is_fomo_shock=True,
                        entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_market",
                        filled_at_bar_open=True, limit_price=limit_px, raw_limit_price=raw_limit_px,
                        fill_price_override=None, submission_bar_idx=j_start, resolution_bar_idx=j,
                    )
            elif j > j_start and op >= limit_px + req_pen:
                return GuardSimDecision(
                    signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                    initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                    reason="LIMIT_GAP_THROUGH_RESTING", is_fomo_shock=True,
                    entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_limit",
                    filled_at_bar_open=True, limit_price=limit_px, raw_limit_price=raw_limit_px,
                    fill_price_override=max(op, limit_px), submission_bar_idx=j_start, resolution_bar_idx=j,
                )
            if hi >= (limit_px + req_pen - 1e-12):
                return GuardSimDecision(
                    signal_id=sig.signal_id, strategy_key=skey, mode=mode,
                    initial_state="PENDING_LIMIT", terminal_state="FILLED", filled=True,
                    reason="LIMIT_RESTING_FILL_MAKER", is_fomo_shock=True,
                    entry_bar_idx=j, entry_time_ms=bar_t_ms, entry_order_type="entry_limit",
                    filled_at_bar_open=False, limit_price=limit_px, raw_limit_price=raw_limit_px,
                    fill_price_override=limit_px, submission_bar_idx=j_start, resolution_bar_idx=j,
                )
        j += 1

    last_checked = min(j, m1.n_bars - 1) if m1.n_bars > 0 else None
    return GuardSimDecision(
        signal_id=sig.signal_id, strategy_key=skey, mode=mode,
        initial_state="PENDING_LIMIT", terminal_state="EXPIRED", filled=False,
        reason="LIMIT_TTL_EXPIRED", is_fomo_shock=True,
        entry_bar_idx=None, entry_time_ms=None, entry_order_type=None,
        filled_at_bar_open=False, limit_price=limit_px, raw_limit_price=raw_limit_px,
        fill_price_override=None, submission_bar_idx=j_start, resolution_bar_idx=last_checked,
    )


def simulate_leg_guarded(
    *,
    bars_m1: M1BarArrays,
    entry_idx: int,
    entry_price: float,
    side: str,
    leg_spec: LegSpec,
    exit_rules: ExitRules,
    ambiguity_policy: AmbiguityPolicy,
    allow_entry_bar_tp: bool,
) -> LegOutcome:
    """Simulate a fixed TP/SL leg forbidding intrabar limit TP credit on entry bar."""
    if allow_entry_bar_tp or leg_spec.is_trailing:
        return simulate_leg(
            bars_m1=bars_m1,
            entry_idx=entry_idx,
            entry_price=entry_price,
            side=side,
            leg_spec=leg_spec,
            exit_rules=exit_rules,
            ambiguity_policy=ambiguity_policy,
        )

    is_buy = side.upper() in ("BUY", "L")
    tp_price = entry_price * (1.0 + exit_rules.tp_pct) if is_buy else entry_price * (1.0 - exit_rules.tp_pct)
    sl_price = entry_price * (1.0 - exit_rules.sl_pct) if is_buy else entry_price * (1.0 + exit_rules.sl_pct)
    opens, highs, lows, closes, n_bars = bars_m1.opens, bars_m1.highs, bars_m1.lows, bars_m1.closes, bars_m1.n_bars
    ambiguous = False
    amb_type = "NONE"
    exit_price = 0.0
    exit_reason = ""
    exit_bar_idx = n_bars - 1

    for i in range(entry_idx, n_bars):
        if exit_rules.max_bars_held is not None and (i - entry_idx) >= exit_rules.max_bars_held:
            exit_price = float(opens[i]) if opens is not None else float(closes[i])
            exit_reason, exit_bar_idx = "MAX_BARS_HELD", i
            break
        if i > entry_idx and opens is not None:
            op = float(opens[i])
            if is_buy:
                if op <= sl_price:
                    exit_price, exit_reason, exit_bar_idx = op, "SL", i
                    break
                if op >= tp_price:
                    exit_price, exit_reason, exit_bar_idx = op, "TP", i
                    break
            else:
                if op >= sl_price:
                    exit_price, exit_reason, exit_bar_idx = op, "SL", i
                    break
                if op <= tp_price:
                    exit_price, exit_reason, exit_bar_idx = op, "TP", i
                    break
        h, l = float(highs[i]), float(lows[i])
        hit_tp = (h >= tp_price) if is_buy else (l <= tp_price)
        hit_sl = (l <= sl_price) if is_buy else (h >= sl_price)
        if i == entry_idx:
            if hit_sl:
                exit_price = sl_price
                exit_reason = "SL_INTRABAR_AMBIGUOUS" if hit_tp else "SL"
                ambiguous = bool(hit_tp)
                amb_type = "SAME_BAR_LIMIT_FILL_TP_SL" if hit_tp else "NONE"
                exit_bar_idx = i
                break
            continue
        if hit_tp and hit_sl:
            bar_op = float(opens[i]) if opens is not None else float(closes[i])
            res = resolve_tp_and_sl(
                policy=ambiguity_policy, is_buy=is_buy, tp_price=tp_price, sl_price=sl_price,
                bar_open=bar_op, bar_close=float(closes[i]),
            )
            ambiguous, amb_type = res.intrabar_ambiguous, res.ambiguity_type
            exit_price, exit_reason, exit_bar_idx = res.exit_price, res.exit_reason, i
            break
        elif hit_sl:
            exit_price, exit_reason, exit_bar_idx = sl_price, "SL", i
            break
        elif hit_tp:
            exit_price, exit_reason, exit_bar_idx = tp_price, "TP", i
            break
    else:
        exit_bar_idx = n_bars - 1
        exit_price = float(closes[exit_bar_idx])
        exit_reason = "FORCE_CLOSE"

    return LegOutcome(
        leg_id=leg_spec.leg_id, trade_id=leg_spec.trade_id, leg_type=leg_spec.leg_type,
        entry_idx=entry_idx, exit_bar_idx=exit_bar_idx, entry_price=entry_price,
        exit_price=exit_price, exit_reason=exit_reason, bars_held=exit_bar_idx - entry_idx,
        intrabar_ambiguous=ambiguous, intrabar_trailing_ambiguous=False,
        ambiguity_type=amb_type, ambiguity_policy=ambiguity_policy, tp_price=tp_price, sl_price=sl_price,
    )


@dataclass
class GuardSimulationOutput:
    sim_result: SimulationResult
    guard_decisions: list[GuardSimDecision]
    features_list: list[FomoFeatures]
    total_signals: int
    fomo_count: int
    filled_count: int
    cancelled_count: int
    expired_count: int
    marketable_taker_count: int
    gap_resting_count: int
    resting_maker_count: int
    inv_a_count: int
    skipped_pending_order_count: int
    peak_used_margin_usd: float
    signed_funding_total_usd: float


def run_guard_backtest(
    *,
    mode: GuardMode = "M0",
    signals: list[Signal],
    arrays_by_sym: dict[str, M1BarArrays],
    m15_by_sym: dict[str, M15IndicatorArrays],
    profile: str,
    funding_tbl: pd.DataFrame | None,
    params: GuardParams = FROZEN_GUARD_PARAMS,
    fill_policy: FillPolicy = FILL_POLICY_C,
    features_by_sig_id: dict[str, FomoFeatures] | None = None,
    mode_by_strategy_key: dict[str, GuardMode] | None = None,
    allow_multiple_per_combo: bool = True,
    maker_fee_rate: float = DEFAULT_LIMIT_MAKER_FEE,
    sample_snapshot_interval_m1: int = 1440,
    record_snapshots: bool = False,
    initial_equity: float = 1000.0,
    notional_per_trade: float = 100.0,
    leverage_btc: int = 100,
    leverage_eth: int = 50,
    ambiguity_policy: str = "CONSERVATIVE",
) -> GuardSimulationOutput:
    """Run guarded M1 simulation using canonical ``autotrade_v3.execution_guard`` rules."""
    cost_model = (
        LimitAwareSignedFundingCostModel.from_profile_name(profile, is_real_data=True, funding_table=funding_tbl)
        if funding_tbl is not None
        else LimitAwareSignedFundingCostModel.from_profile_name(profile, is_real_data=True)
    )
    prof_slip = float(cost_model.params_for("BTC-USDT").slippage_entry_market_bps)
    if fill_policy.entry_market_slippage_bps != prof_slip:
        fill_policy = FillPolicy(
            fill_model=fill_policy.fill_model,
            invalidation_policy=fill_policy.invalidation_policy,
            penetration_bps=fill_policy.penetration_bps,
            latency_m1_bars=fill_policy.latency_m1_bars,
            no_same_bar_tp=fill_policy.no_same_bar_tp,
            entry_market_slippage_bps=prof_slip,
        )

    risk = RiskConfig(
        initial_equity=initial_equity,
        notional_per_trade=notional_per_trade,
        leverage_btc=leverage_btc,
        leverage_eth=leverage_eth,
        cost_profile=profile,
        cost_model=cost_model,
    )
    amb_policy: AmbiguityPolicy = normalize_ambiguity_policy(ambiguity_policy)
    sorted_signals = sorted(signals, key=lambda s: (s.signal_close_ms, s.combo_id, s.side))
    first_sym = next(iter(arrays_by_sym.keys()))
    t_ms_array = arrays_by_sym[first_sym].t_ms
    n_bars = len(t_ms_array)
    opens_by_sym = {s: a.opens if a.opens is not None else a.closes for s, a in arrays_by_sym.items()}
    closes_by_sym = {s: a.closes for s, a in arrays_by_sym.items()}

    account = AccountLedger(
        initial_equity=risk.initial_equity,
        symbols=list(arrays_by_sym.keys()),
        opens_by_symbol=opens_by_sym,
        closes_by_symbol=closes_by_sym,
    )
    portfolio_policy = Portfolio(account, allow_multiple_per_combo=allow_multiple_per_combo)

    decisions: list[SignalDecision] = []
    guard_decisions: list[GuardSimDecision] = []
    features_list: list[FomoFeatures] = []
    entries_by_bar: dict[int, list[tuple[Signal, GuardSimDecision]]] = {}

    fomo_count = filled_count = cancelled_count = expired_count = 0
    marketable_taker_count = gap_resting_count = resting_maker_count = inv_a_count = 0
    skipped_pending_order_count = 0
    pending_until_bar_by_combo: dict[tuple[str, int], int] = {}
    signals_at_sub_bar: dict[int, list[Signal]] = {}

    if not allow_multiple_per_combo:
        for sig in sorted_signals:
            idx0 = int(np.searchsorted(t_ms_array, sig.signal_close_ms + 1))
            if idx0 < 0 or idx0 >= n_bars:
                decisions.append(SignalDecision(
                    signal_id=_resolve_signal_id(sig), symbol=sig.symbol, combo_id=sig.combo_id,
                    combo_name=sig.combo_name, timeframe=sig.timeframe, side=sig.side,
                    signal_close_ms=sig.signal_close_ms, signal_close_dt=str(sig.signal_close_dt),
                    status="UNFILLABLE", reason="NO_M1_BAR_AFTER_SIGNAL",
                ))
            else:
                signals_at_sub_bar.setdefault(idx0, []).append(sig)
    else:
        for sig in sorted_signals:
            sig_id = _resolve_signal_id(sig)
            skey = canonical_strategy_key(sig.symbol, sig.combo_id)
            eff_mode: GuardMode = mode_by_strategy_key.get(skey, mode) if mode_by_strategy_key else mode
            m15_arr, m1_arr = m15_by_sym[sig.symbol], arrays_by_sym[sig.symbol]
            feat = (
                features_by_sig_id[sig_id]
                if features_by_sig_id is not None and sig_id in features_by_sig_id
                else evaluate_fomo_features(
                    symbol=sig.symbol, timeframe=sig.timeframe, side=sig.side,  # type: ignore[arg-type]
                    signal_close_ms=sig.signal_close_ms, m15=m15_arr, params=params,
                )
            )
            features_list.append(feat)
            if feat.is_fomo_shock:
                fomo_count += 1
            gd = resolve_guard_m1_sim(sig, eff_mode, feat, m15_arr, m1_arr, params=params, fill_policy=fill_policy)
            guard_decisions.append(gd)
            if not gd.filled or gd.entry_bar_idx is None:
                if gd.terminal_state == "CANCELLED":
                    cancelled_count += 1
                elif gd.terminal_state == "EXPIRED":
                    expired_count += 1
                if gd.reason == "LIMIT_INVALIDATED_M15_CLOSE":
                    inv_a_count += 1
                decisions.append(SignalDecision(
                    signal_id=sig_id, symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name,
                    timeframe=sig.timeframe, side=sig.side, signal_close_ms=sig.signal_close_ms,
                    signal_close_dt=str(sig.signal_close_dt),
                    status="UNFILLABLE" if gd.reason == "NO_M1_BAR_AFTER_SIGNAL" else "FILTERED",
                    reason=gd.reason,
                ))
                continue
            filled_count += 1
            if gd.reason == "LIMIT_MARKETABLE_TAKER":
                marketable_taker_count += 1
            elif gd.reason == "LIMIT_GAP_THROUGH_RESTING":
                gap_resting_count += 1
            elif gd.reason == "LIMIT_RESTING_FILL_MAKER":
                resting_maker_count += 1
            entries_by_bar.setdefault(int(gd.entry_bar_idx), []).append((sig, gd))

    legs_closing_at: dict[int, dict[tuple[str, str], list[tuple[_PendingPortfolioLeg, str]]]] = {}
    active_legs: dict[str, _PendingPortfolioLeg] = {}
    closed_trades: list[TradeRecord] = []
    events: list[ExecutionEvent] = []
    accepted_sigs: list[Signal] = []
    seq = intrabar_tp_sl_count = 0
    peak_used_margin_usd = signed_funding_total_usd = 0.0

    sub_bars_sorted = sorted(signals_at_sub_bar.keys()) if not allow_multiple_per_combo else []
    sub_ptr, n_sub_bars = 0, len(sub_bars_sorted)
    sorted_entry_bars = sorted(entries_by_bar.keys()) if allow_multiple_per_combo else []
    entry_ptr, n_entry_bars = 0, len(sorted_entry_bars)
    close_heap: list[int] = []
    entry_heap: list[int] = []

    bar_idx = 0
    while bar_idx < n_bars:
        ts = int(t_ms_array[bar_idx])
        if not allow_multiple_per_combo and bar_idx in signals_at_sub_bar:
            for sig in signals_at_sub_bar[bar_idx]:
                sig_id = _resolve_signal_id(sig)
                ckey = (sig.symbol, int(sig.combo_id))
                active_for_combo = portfolio_policy._active_combos.get(ckey)
                if active_for_combo:
                    decisions.append(SignalDecision(
                        signal_id=sig_id, symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name,
                        timeframe=sig.timeframe, side=sig.side, signal_close_ms=sig.signal_close_ms,
                        signal_close_dt=str(sig.signal_close_dt), status="SKIPPED",
                        reason="SKIPPED_BY_CONCURRENCY", blocking_trade_id=active_for_combo[0][1],
                        entry_bar_idx=bar_idx, entry_time_ms=ts,
                    ))
                    continue
                if pending_until_bar_by_combo.get(ckey, -1) >= bar_idx:
                    skipped_pending_order_count += 1
                    decisions.append(SignalDecision(
                        signal_id=sig_id, symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name,
                        timeframe=sig.timeframe, side=sig.side, signal_close_ms=sig.signal_close_ms,
                        signal_close_dt=str(sig.signal_close_dt), status="SKIPPED",
                        reason="SKIPPED_BY_PENDING_ORDER", entry_bar_idx=bar_idx, entry_time_ms=ts,
                    ))
                    continue

                skey = canonical_strategy_key(sig.symbol, sig.combo_id)
                eff_mode = mode_by_strategy_key.get(skey, mode) if mode_by_strategy_key else mode
                m15_arr, m1_arr = m15_by_sym[sig.symbol], arrays_by_sym[sig.symbol]
                feat = (
                    features_by_sig_id[sig_id]
                    if features_by_sig_id is not None and sig_id in features_by_sig_id
                    else evaluate_fomo_features(
                        symbol=sig.symbol, timeframe=sig.timeframe, side=sig.side,  # type: ignore[arg-type]
                        signal_close_ms=sig.signal_close_ms, m15=m15_arr, params=params,
                    )
                )
                features_list.append(feat)
                if feat.is_fomo_shock:
                    fomo_count += 1
                gd = resolve_guard_m1_sim(sig, eff_mode, feat, m15_arr, m1_arr, params=params, fill_policy=fill_policy)
                guard_decisions.append(gd)
                if gd.resolution_bar_idx is not None:
                    pending_until_bar_by_combo[ckey] = int(gd.resolution_bar_idx)
                if not gd.filled or gd.entry_bar_idx is None:
                    if gd.terminal_state == "CANCELLED":
                        cancelled_count += 1
                    elif gd.terminal_state == "EXPIRED":
                        expired_count += 1
                    if gd.reason == "LIMIT_INVALIDATED_M15_CLOSE":
                        inv_a_count += 1
                    decisions.append(SignalDecision(
                        signal_id=sig_id, symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name,
                        timeframe=sig.timeframe, side=sig.side, signal_close_ms=sig.signal_close_ms,
                        signal_close_dt=str(sig.signal_close_dt), status="FILTERED", reason=gd.reason,
                    ))
                    continue
                filled_count += 1
                if gd.reason == "LIMIT_MARKETABLE_TAKER":
                    marketable_taker_count += 1
                elif gd.reason == "LIMIT_GAP_THROUGH_RESTING":
                    gap_resting_count += 1
                elif gd.reason == "LIMIT_RESTING_FILL_MAKER":
                    resting_maker_count += 1
                eb = int(gd.entry_bar_idx)
                entries_by_bar.setdefault(eb, []).append((sig, gd))
                if eb > bar_idx:
                    heapq.heappush(entry_heap, eb)

        for sig, gd in entries_by_bar.get(bar_idx, []):
            sig_id = _resolve_signal_id(sig)
            notional = risk.notional_per_trade
            req_margin = risk.calc_margin(sig.symbol, notional)
            decision = portfolio_policy.evaluate(
                signal_id=sig_id, symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name,
                timeframe=sig.timeframe, side=sig.side, signal_close_ms=sig.signal_close_ms,
                signal_close_dt=str(sig.signal_close_dt), entry_idx=bar_idx, entry_time_ms=ts, req_margin=req_margin,
            )
            decisions.append(decision)
            if decision.status != "ACCEPTED":
                continue

            accepted_sigs.append(sig)
            arr = arrays_by_sym[sig.symbol]
            order_type = gd.entry_order_type or "entry_market"
            if order_type == "entry_limit" and gd.fill_price_override is not None:
                raw_entry_px = float(gd.fill_price_override)
                entry_px = raw_entry_px
                entry_fee = notional * maker_fee_rate
            else:
                raw_entry_px = float(opens_by_sym[sig.symbol][bar_idx])
                entry_px = cost_model.fill_price(
                    raw_entry_px, symbol=sig.symbol, side=sig.side, is_entry=True, order_type="entry_market"
                )
                entry_fee = notional * cost_model.params_for(sig.symbol).fee_rate_for("entry_market")

            if gd.limit_price is not None:
                if sig.side == "BUY":
                    assert entry_px <= float(gd.limit_price) + 1e-12
                else:
                    assert entry_px >= float(gd.limit_price) - 1e-12

            account.open_position(
                symbol=sig.symbol, side=sig.side, notional=notional,
                entry_price=entry_px, req_margin=req_margin, entry_fee=entry_fee,
            )
            cur_used = sum(p.used_margin for p in account.positions.values() if p.qty > 1e-9)
            if cur_used > peak_used_margin_usd:
                peak_used_margin_usd = cur_used

            exit_policy = _resolve_exit_policy(sig, "100_HARD", 0.005, 0.005)
            leg_specs = _build_leg_specs(sig_id, notional, exit_policy)
            exit_rules = _build_exit_rules(exit_policy)
            provider = str(arr.providers[bar_idx]) if len(arr.providers) else sig.provider

            for leg_spec in leg_specs:
                w = leg_spec.notional / notional if notional > 0 else 1.0
                leg_qty = leg_spec.notional / entry_px
                leg_margin = req_margin * w
                leg_entry_fee = entry_fee * w
                outcome = simulate_leg_guarded(
                    bars_m1=arr, entry_idx=bar_idx, entry_price=entry_px, side=sig.side,
                    leg_spec=leg_spec, exit_rules=exit_rules, ambiguity_policy=amb_policy,
                    allow_entry_bar_tp=bool(gd.filled_at_bar_open),
                )
                portfolio_policy.record_open_leg(sig.symbol, sig.combo_id, leg_spec.leg_id, sig_id)
                seq += 1
                events.append(_to_execution_event(Event(
                    seq=seq, event_id=f"EV_{seq:07d}_{leg_spec.leg_id}_OPEN", timestamp_ms=ts,
                    timestamp_dt=str(arr.index[bar_idx]), trade_id=sig_id, leg_id=leg_spec.leg_id,
                    symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name, timeframe=sig.timeframe,
                    event_type="ENTRY", side=sig.side, order_action="OPEN", price=entry_px, qty=leg_qty,
                    notional=leg_spec.notional, fee=leg_entry_fee, realized_pnl=0.0, exit_reason="", signal_id=sig_id,
                )))
                pending = _PendingPortfolioLeg(
                    sig=sig, signal_id=sig_id, trade_id=sig_id, leg_spec=leg_spec, leg_qty=leg_qty,
                    leg_margin=leg_margin, leg_entry_fee=leg_entry_fee, entry_price=entry_px,
                    entry_px_raw=raw_entry_px, outcome=outcome, exit_rules=exit_rules, provider=provider,
                )
                active_legs[leg_spec.leg_id] = pending
                if outcome.exit_bar_idx not in legs_closing_at and outcome.exit_bar_idx > bar_idx:
                    heapq.heappush(close_heap, outcome.exit_bar_idx)
                legs_closing_at.setdefault(outcome.exit_bar_idx, {}).setdefault((sig.symbol, sig.side), []).append((pending, order_type))

        closing_for_bar = legs_closing_at.pop(bar_idx, None)
        if closing_for_bar:
            for pos_key in account.positions:
                for pending, entry_order_type in closing_for_bar.get(pos_key, ()):
                    outcome = pending.outcome
                    if outcome.intrabar_ambiguous:
                        intrabar_tp_sl_count += 1
                    sig = pending.sig
                    arr = arrays_by_sym[sig.symbol]
                    cb = cost_model.evaluate_leg_with_entry_type(
                        symbol=sig.symbol, side=sig.side, notional=pending.leg_spec.notional,
                        entry_px_raw=pending.entry_px_raw, exit_px_trigger=outcome.exit_price,
                        exit_reason=outcome.exit_reason, entry_time_ms=int(arr.t_ms[outcome.entry_idx]),
                        exit_time_ms=ts, entry_px_fill_override=pending.entry_price,
                        entry_order_type=entry_order_type, maker_fee_rate=maker_fee_rate,
                    )
                    signed_funding_total_usd += float(cb.funding_cost)
                    exec_exit_px = cb.exit_px_fill
                    active_legs.pop(pending.leg_spec.leg_id, None)
                    eff_entry, gross_pnl, total_fee, net_pnl = account.close_leg(
                        symbol=sig.symbol, side=sig.side, leg_qty=pending.leg_qty, leg_margin=pending.leg_margin,
                        leg_entry_price=pending.entry_price, exec_exit_price=exec_exit_px,
                        entry_fee=cb.fee_entry, exit_fee=cb.fee_exit, funding_cost=0.0,
                    )
                    portfolio_policy.record_close_leg(sig.symbol, sig.combo_id, pending.leg_spec.leg_id)
                    seq += 1
                    events.append(_to_execution_event(Event(
                        seq=seq, event_id=f"EV_{seq:07d}_{pending.leg_spec.leg_id}_CLOSE", timestamp_ms=ts,
                        timestamp_dt=str(arr.index[bar_idx]), trade_id=pending.trade_id, leg_id=pending.leg_spec.leg_id,
                        symbol=sig.symbol, combo_id=sig.combo_id, combo_name=sig.combo_name, timeframe=sig.timeframe,
                        event_type="EXIT", side=sig.side, order_action="CLOSE", price=exec_exit_px, qty=pending.leg_qty,
                        notional=pending.leg_qty * exec_exit_px, fee=cb.fee_exit, realized_pnl=net_pnl,
                        exit_reason=outcome.exit_reason, signal_id=pending.signal_id,
                    )))
                    closed_trades.append(TradeRecord(
                        trade_id=pending.trade_id, leg_id=pending.leg_spec.leg_id, symbol=sig.symbol,
                        combo_id=sig.combo_id, combo_name=sig.combo_name, timeframe=sig.timeframe,
                        side=sig.side, leg_type=pending.leg_spec.leg_type,
                        entry_time_ms=int(arr.t_ms[outcome.entry_idx]), entry_time_dt=arr.index[outcome.entry_idx],
                        entry_price=eff_entry, exit_time_ms=ts, exit_time_dt=arr.index[bar_idx],
                        exit_price=exec_exit_px, exit_reason=outcome.exit_reason, qty=pending.leg_qty,
                        notional=pending.leg_spec.notional, margin=pending.leg_margin, gross_pnl=gross_pnl,
                        fee_total=total_fee, net_pnl=net_pnl,
                        return_pct=(net_pnl / pending.leg_spec.notional if pending.leg_spec.notional > 0 else 0.0),
                        intrabar_ambiguous=outcome.intrabar_ambiguous, bars_held=outcome.bars_held,
                        provider=pending.provider, signal_id=pending.signal_id,
                        intrabar_trailing_ambiguous=outcome.intrabar_trailing_ambiguous,
                        exit_policy_hash=pending.exit_rules.exit_policy_hash, tp_pct=pending.exit_rules.tp_pct,
                        sl_pct=pending.exit_rules.sl_pct, tp_price=outcome.tp_price, sl_price=outcome.sl_price,
                        trailing_act_pct=pending.exit_rules.trailing_act_pct,
                        trailing_cb_pct=pending.exit_rules.trailing_cb_pct,
                        max_bars_held=pending.exit_rules.max_bars_held, entry_px_raw=cb.entry_px_raw,
                        entry_px_fill=cb.entry_px_fill, exit_px_trigger=cb.exit_px_trigger,
                        exit_px_fill=cb.exit_px_fill, fee_entry=cb.fee_entry, fee_exit=cb.fee_exit,
                        spread_cost=cb.spread_cost, slippage_cost=cb.slippage_cost,
                        funding_cost=cb.funding_cost, gross_pnl_raw=cb.gross_pnl_raw,
                        ambiguity_type=outcome.ambiguity_type, ambiguity_policy=outcome.ambiguity_policy,
                        pnl_own_entry=cb.net_pnl, pnl_vwap=net_pnl,
                    ))

        if record_snapshots:
            account.mark_to_market(
                bar_idx=bar_idx, ts_ms=ts, ts_dt=arrays_by_sym[first_sym].index[bar_idx],
                n_bars=n_bars, sample_interval_m1=sample_snapshot_interval_m1,
            )
            bar_idx += 1
        else:
            if allow_multiple_per_combo:
                while entry_ptr < n_entry_bars and sorted_entry_bars[entry_ptr] <= bar_idx:
                    entry_ptr += 1
                next_entry = sorted_entry_bars[entry_ptr] if entry_ptr < n_entry_bars else n_bars
                next_sub = n_bars
            else:
                while entry_heap and entry_heap[0] <= bar_idx:
                    heapq.heappop(entry_heap)
                while sub_ptr < n_sub_bars and sub_bars_sorted[sub_ptr] <= bar_idx:
                    sub_ptr += 1
                next_entry = entry_heap[0] if entry_heap else n_bars
                next_sub = sub_bars_sorted[sub_ptr] if sub_ptr < n_sub_bars else n_bars
            while close_heap and close_heap[0] <= bar_idx:
                heapq.heappop(close_heap)
            next_close = close_heap[0] if close_heap else n_bars
            next_ev = min(next_entry, next_sub, next_close, n_bars)
            if not active_legs:
                eq = account.balance
                if eq > account.peak_equity:
                    account.peak_equity = eq
                dd_d = account.peak_equity - eq
                dd_p = (dd_d / account.peak_equity) * 100.0 if account.peak_equity > 0 else 0.0
                account.max_m2m_dd_dollars = max(account.max_m2m_dd_dollars, dd_d)
                account.max_m2m_dd_pct = max(account.max_m2m_dd_pct, dd_p)
                account.final_equity = eq
            else:
                unreal = np.zeros(next_ev - bar_idx, dtype=float)
                for pos in account.positions.values():
                    if pos.qty > 1e-9:
                        cl = closes_by_sym[pos.symbol][bar_idx:next_ev]
                        unreal += (cl - pos.avg_price) * pos.qty if pos.side == "BUY" else (pos.avg_price - cl) * pos.qty
                eq_vec = account.balance + unreal
                peaks = np.maximum(account.peak_equity, np.maximum.accumulate(eq_vec))
                dd_vec = peaks - eq_vec
                dd_pct_vec = np.where(peaks > 0.0, (dd_vec / peaks) * 100.0, 0.0)
                account.peak_equity = float(peaks[-1])
                account.max_m2m_dd_dollars = max(account.max_m2m_dd_dollars, float(np.max(dd_vec)))
                account.max_m2m_dd_pct = max(account.max_m2m_dd_pct, float(np.max(dd_pct_vec)))
                account.final_equity = float(eq_vec[-1])
            bar_idx = next_ev

    closed_trades.sort(key=lambda t: (t.exit_time_ms, t.trade_id, t.leg_id))
    decisions.sort(key=lambda d: (d.signal_close_ms, d.combo_id, d.side, d.signal_id))
    skipped_signals = [d.to_dict() for d in decisions if d.status == "SKIPPED"]
    rejected_signals = [d.to_dict() for d in decisions if d.status == "REJECTED"]

    vwap_sum = sum(float(t.pnl_vwap) for t in closed_trades)
    own_sum = sum(float(t.pnl_own_entry) for t in closed_trades)
    eq_diff = abs(float(account.final_equity) - (float(risk.initial_equity) + vwap_sum))
    fund_diff = abs((vwap_sum - own_sum) - signed_funding_total_usd)
    acct_ok = (eq_diff <= 1e-4) and (fund_diff <= 1e-4)

    summary = {
        "total_signals": len(sorted_signals),
        "accepted_entries": len({t.trade_id for t in closed_trades}),
        "total_legs": len(closed_trades),
        "skipped_signals": len(skipped_signals),
        "rejected_signals": len(rejected_signals),
        "cost_profile": cost_model.profile.name,
        "cost_profile_hash": cost_model.profile.profile_hash,
        "ambiguity_policy": amb_policy,
        "status": "OK",
        "initial_equity": risk.initial_equity,
        "final_equity": round(account.final_equity, 4),
        "peak_equity": round(account.peak_equity, 4),
        "m2m_max_drawdown_dollars": round(account.max_m2m_dd_dollars, 4),
        "m2m_max_drawdown_pct": round(account.max_m2m_dd_pct, 2),
        "peak_used_margin_usd": round(peak_used_margin_usd, 4),
        "signed_funding_total_usd": round(signed_funding_total_usd, 6),
        "intrabar_tp_sl_ambiguous_count": intrabar_tp_sl_count,
        "accounting_invariant": {
            "passed": acct_ok,
            "equity_diff": eq_diff,
            "funding_recon_diff": fund_diff,
        },
        "guard_mode": mode,
        "fill_model": fill_policy.fill_model,
        "invalidation_policy": fill_policy.invalidation_policy,
        "simulation_limits": dict(MODE_C_SIMULATION_LIMITS),
    }

    sim_res = SimulationResult(
        mode="ALL_SIGNALS_PORTFOLIO" if allow_multiple_per_combo else "BINGX_PORTFOLIO",
        trades=closed_trades,
        events=events,
        accepted_signals=accepted_sigs,
        skipped_signals=skipped_signals,
        rejected_signals=rejected_signals,
        snapshots=account.snapshots_df(),
        ambiguity_stats={"intrabar_tp_sl_ambiguous_count": intrabar_tp_sl_count, "intrabar_trailing_ambiguous_count": 0},
        summary_dict=summary,
        signal_decisions=decisions,
    )
    return GuardSimulationOutput(
        sim_result=sim_res,
        guard_decisions=guard_decisions,
        features_list=features_list,
        total_signals=len(sorted_signals),
        fomo_count=fomo_count,
        filled_count=filled_count,
        cancelled_count=cancelled_count,
        expired_count=expired_count,
        marketable_taker_count=marketable_taker_count,
        gap_resting_count=gap_resting_count,
        resting_maker_count=resting_maker_count,
        inv_a_count=inv_a_count,
        skipped_pending_order_count=skipped_pending_order_count,
        peak_used_margin_usd=peak_used_margin_usd,
        signed_funding_total_usd=signed_funding_total_usd,
    )
