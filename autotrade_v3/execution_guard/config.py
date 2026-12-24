"""Frozen PLUS43_GUARD17 configuration: canonical 43-combo map, FOMO parameters, and tick rounding."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any, Literal

GuardMode = Literal["M0", "M1", "M2", "M3"]

GUARD17_VERSION = "PLUS43_GUARD17_V1"
GUARD17_V2_VERSION = "PLUS43_GUARD17_V2"
GUARD17_V3_VERSION = "PLUS43_GUARD17_V3"
LIVE_REGISTRY_GUARD17 = "V3_LIVE_44_PLUS43_GUARD17_V1"
SIDE_POLICY = "BOTH"


def guard_version_for_registry(registry_version: str | None) -> str:
    """Guard contract version logged with orders for the active live registry (``NAME@x.y.z``)."""
    name = str(registry_version or "").split("@", 1)[0]
    if name.startswith(("V3_LIVE_61_PLUS61_", "V3_LIVE_63_PLUS63_")):
        return GUARD17_V3_VERSION
    return GUARD17_V2_VERSION if name.endswith("_GUARD17_V2") or "_PLUS61_" in name else GUARD17_VERSION


# Default BingX perpetual price tick sizes (overridden by live exchange contract rules when available)
DEFAULT_SYMBOL_PRICE_TICK: dict[str, float] = {
    "BTC-USDT": 0.1,
    "ETH-USDT": 0.01,
}


@dataclass(frozen=True)
class GuardParams:
    """Frozen Execution Guard 15m detection and confirmation thresholds (Phase 2/3 verified)."""

    atr_period: int = 14
    ema_period: int = 20
    vol_sma_period: int = 20
    range_atr_th: float = 2.5
    spike_share_th: float = 0.55
    ema_dist_atr_th: float = 2.2
    vol_ratio_th: float = 2.0
    wick_threshold: float = 0.45
    cooldown_hold_ratio: float = 0.50
    invalidation_policy: str = "INV_A"


FROZEN_GUARD_PARAMS = GuardParams()


@dataclass(frozen=True)
class TimeframeGuardSpec:
    k: int
    retracement: float
    ttl_min: int
    tf_minutes: int
    spec_compat: str


# Explicit per-timeframe specifications approved in Owner GUARD17 decision (H12/D1 use approved H8 parameters)
TIMEFRAME_SPECS: dict[str, TimeframeGuardSpec] = {
    "15m": TimeframeGuardSpec(k=1, retracement=0.382, ttl_min=30, tf_minutes=15, spec_compat="NATIVE_15M_M0_ONLY"),
    "M15": TimeframeGuardSpec(k=1, retracement=0.382, ttl_min=30, tf_minutes=15, spec_compat="NATIVE_15M_M0_ONLY"),
    "1h": TimeframeGuardSpec(k=1, retracement=0.382, ttl_min=30, tf_minutes=60, spec_compat="STRICT_SPEC_HTF"),
    "H1": TimeframeGuardSpec(k=1, retracement=0.382, ttl_min=30, tf_minutes=60, spec_compat="STRICT_SPEC_HTF"),
    # The lab evaluates H2 with the H1 rule and H6 with the H4 rule, bar length included.
    "H2": TimeframeGuardSpec(k=1, retracement=0.382, ttl_min=30, tf_minutes=60, spec_compat="LAB_H1_PROXY"),
    "H6": TimeframeGuardSpec(k=2, retracement=0.382, ttl_min=60, tf_minutes=240, spec_compat="LAB_H4_PROXY"),
    "H4": TimeframeGuardSpec(k=2, retracement=0.382, ttl_min=60, tf_minutes=240, spec_compat="STRICT_SPEC_HTF"),
    "H8": TimeframeGuardSpec(k=2, retracement=0.50, ttl_min=90, tf_minutes=480, spec_compat="STRICT_SPEC_HTF"),
    "H12": TimeframeGuardSpec(k=2, retracement=0.50, ttl_min=90, tf_minutes=720, spec_compat="APPROVED_H8_FALLBACK"),
    "D1": TimeframeGuardSpec(k=2, retracement=0.50, ttl_min=90, tf_minutes=1440, spec_compat="APPROVED_H8_FALLBACK"),
}

# Canonical strategy keys: f"{symbol}/{int(combo_id)}" — NEVER use combo_id alone!
GUARD17_MODES: dict[str, GuardMode] = {
    # M3 — PULLBACK_LIMIT (7)
    "BTC-USDT/101": "M3",     # BTC/C11 (1h)
    "BTC-USDT/103": "M3",     # BTC/C13 (1h)
    "BTC-USDT/11": "M3",      # BTC/TIER (1h)
    "ETH-USDT/101": "M3",     # ETH/C11 (1h)
    "BTC-USDT/31004": "M3",   # TV04 (H4)
    "BTC-USDT/31010": "M3",   # TV10 (H8)
    "ETH-USDT/31030": "M3",   # TV30 (D1 -> explicit H8 fallback)
    # M2 — COOLDOWN_15M (6)
    "ETH-USDT/102": "M2",     # ETH/C12 (1h)
    "ETH-USDT/103": "M2",     # ETH/C13 (1h)
    "ETH-USDT/31016": "M2",   # TV16 (H8)
    "ETH-USDT/31017": "M2",   # TV17 (H8)
    "BTC-USDT/31021": "M2",   # TV21 (H12 -> explicit H8 fallback)
    "ETH-USDT/31022": "M2",   # TV22 (H12 -> explicit H8 fallback)
    # M1 — HARD_VETO_WICK (4)
    "ETH-USDT/31007": "M1",   # TV07 (H4)
    "BTC-USDT/31012": "M1",   # TV12 (H8)
    "ETH-USDT/31023": "M1",   # TV23 (H12 -> explicit H8 fallback)
    "ETH-USDT/31024": "M1",   # TV24 (H12 -> explicit H8 fallback)
}

GUARD17_V2_MODES: dict[str, GuardMode] = {
    # PLUS61 PR 2a: BTC C2 M0->M3, ETH C6 M0->M3, TV17 M2->M0 (lab 330602e). TV07 is held for PR 2b.
    # M3 — PULLBACK_LIMIT (9)
    "BTC-USDT/2": "M3",       # BTC/C2 (1h) PLUS61 2a
    "ETH-USDT/6": "M3",       # ETH/C6 (1h) PLUS61 2a
    "BTC-USDT/101": "M3",     # BTC/C11 (1h)
    "BTC-USDT/103": "M3",     # BTC/C13 (1h)
    "BTC-USDT/11": "M3",      # BTC/TIER (1h)
    "ETH-USDT/101": "M3",     # ETH/C11 (1h)
    "BTC-USDT/31004": "M3",   # TV04 (H4)
    "BTC-USDT/31010": "M3",   # TV10 (H8)
    "ETH-USDT/31030": "M3",   # TV30 (D1 -> explicit H8 fallback)
    # M2 — COOLDOWN_15M (5)
    "ETH-USDT/102": "M2",     # ETH/C12 (1h)
    "ETH-USDT/103": "M2",     # ETH/C13 (1h)
    "ETH-USDT/31016": "M2",   # TV16 (H8)
    "BTC-USDT/31021": "M2",   # TV21 (H12 -> explicit H8 fallback)
    "ETH-USDT/31022": "M2",   # TV22 (H12 -> explicit H8 fallback)
    # M1 — HARD_VETO_WICK (4)
    "ETH-USDT/31007": "M1",   # TV07 (H4)
    "BTC-USDT/31012": "M1",   # TV12 (H8)
    "ETH-USDT/31023": "M1",   # TV23 (H12 -> explicit H8 fallback)
    "ETH-USDT/31024": "M1",   # TV24 (H12 -> explicit H8 fallback)
}

# PLUS61 complete: V2 with TV07 M1->M0, as in the lab.
GUARD17_V3_MODES: dict[str, GuardMode] = {k: m for k, m in GUARD17_V2_MODES.items() if k != "ETH-USDT/31007"}


def canonical_strategy_key(symbol: str, combo_id: int) -> str:
    """Build globally unique canonical strategy key from symbol + numeric combo_id."""
    return f"{str(symbol).strip().upper()}/{int(combo_id)}"


def get_timeframe_guard_spec(timeframe: str) -> TimeframeGuardSpec:
    tf = str(timeframe).strip()
    if tf not in TIMEFRAME_SPECS:
        raise ValueError(f"Unsupported timeframe for Execution Guard 15m: {timeframe!r}")
    return TIMEFRAME_SPECS[tf]


def parse_strategy_overrides(raw: str | dict[str, str] | None) -> dict[str, GuardMode]:
    """Parse optional per-strategy rollback overrides (JSON or dict keyed by symbol/combo_id)."""
    if raw is None or raw == "":
        return {}
    data: Any = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(data, dict):
        raise ValueError("strategy overrides must be a JSON object keyed by SYMBOL/COMBO_ID")
    out: dict[str, GuardMode] = {}
    for k, v in data.items():
        key = str(k).strip().upper()
        if "/" not in key:
            raise ValueError(f"Strategy override key {k!r} must include symbol/combo_id")
        mode = str(v).strip().upper()
        if mode not in ("M0", "M1", "M2", "M3"):
            raise ValueError(f"Invalid guard mode override {v!r} for {k!r}")
        out[key] = mode  # type: ignore[assignment]
    return out


def get_guard_mode(
    symbol: str,
    combo_id: int,
    *,
    overrides: dict[str, GuardMode] | None = None,
    enabled: bool = True,
) -> GuardMode:
    """Resolve effective guard mode for (symbol, combo_id) respecting global & per-strategy flags."""
    if not enabled:
        return "M0"
    key = canonical_strategy_key(symbol, combo_id)
    if overrides and key in overrides:
        return overrides[key]
    return GUARD17_MODES.get(key, "M0")


def round_limit_price_to_tick(
    price: float,
    symbol: str,
    side: str,
    *,
    tick_size: float | None = None,
) -> float:
    """Round limit price conservatively to exchange tick (floor for BUY, ceil for SELL)."""
    tick = float(tick_size) if tick_size and tick_size > 0 else DEFAULT_SYMBOL_PRICE_TICK.get(symbol.upper(), 0.01)
    side_u = side.upper()
    if side_u == "BUY":
        rounded = math.floor(price / tick + 1e-12) * tick
    elif side_u == "SELL":
        rounded = math.ceil(price / tick - 1e-12) * tick
    else:
        raise ValueError(f"Invalid side: {side!r}")
    return round(rounded, 8)
