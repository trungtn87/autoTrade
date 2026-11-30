"""Causal ICT Feature & 10-Strategy State Machine Engine for V3 ICT Strategy Lab 1.

Reuses causal primitives from ``research/v3_ict_confirmation_lab_1_all_signals/ict_features.py``
and adds explicit lifecycles for multi-FVG, Order Block, Breaker Block, Unicorn overlap,
Power of Three (24/7 candle-only), OTE frozen anchors, synchronized BTC/ETH SMT divergence,
and HTF (H1/H4/PDH-PDL) liquidity reversals.

All features and setups are strictly causal: timestamped at the close of the M15 bar that
makes them observable, using only closed HTF bars as-of M15 close.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from typing import Any, Literal

import numpy as np
import pandas as pd

from .ict_features import (
    ICTFeatureConfig,
    _age_since,
    _atr,
    _confirmed_pivots,
    compute_timeframe_features,
)
from autotrade_v3.engine.signal_engine import Signal
from autotrade_v3.strategy_core.api import ExitPolicy

STRATEGIES: list[tuple[int, str]] = [
    (1, "ICT01_2022_MODEL"),
    (2, "ICT02_TURTLE_SOUP"),
    (3, "ICT03_FVG_CONTINUATION"),
    (4, "ICT04_ORDER_BLOCK_RETEST"),
    (5, "ICT05_BREAKER_BLOCK"),
    (6, "ICT06_UNICORN_MODEL"),
    (7, "ICT07_POWER_OF_THREE"),
    (8, "ICT08_OPTIMAL_TRADE_ENTRY"),
    (9, "ICT09_SMT_DIVERGENCE"),
    (10, "ICT10_HTF_LIQUIDITY_REVERSAL"),
]

SYMBOLS: tuple[str, str] = ("BTC-USDT", "ETH-USDT")
EXIT_FAMILIES: tuple[str, str, str] = ("E1_ATR_FIXED", "E2_STRUCTURE_FIXED_RR", "E3_STRUCTURE_LIQ_TARGET")


@dataclass(frozen=True)
class StrategyLabConfig:
    atr_period: int = 14
    pivot_left: int = 2
    pivot_right: int = 2
    sweep_lookback: int = 20
    fvg_min_atr: float = 0.10
    displacement_body_atr: float = 1.00
    displacement_body_ratio: float = 0.60
    setup_expiry_bars: int = 24
    po3_accum_bars: int = 16
    po3_max_range_atr: float = 2.80
    po3_min_range_atr: float = 0.40
    smt_window_bars: int = 8
    ote_fib_lo: float = 0.62
    ote_fib_hi: float = 0.79
    # Exit parameters
    e1_sl_atr_mult: float = 1.50
    e2_sl_buffer_atr: float = 0.25
    rr_ratio: float = 2.00
    min_sl_atr: float = 0.25
    max_sl_atr: float = 6.00
    min_e3_rr: float = 1.00

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def combo_id_for(strat_num: int, symbol: str) -> int:
    sym_idx = 0 if symbol == "BTC-USDT" else 1
    return 41000 + strat_num * 2 - 1 + sym_idx


def combo_name_for(strat_code: str, symbol: str) -> str:
    short = symbol.split("-")[0]
    return f"{strat_code}_{short}"


@dataclass
class SetupRecord:
    setup_id: str
    strategy: str
    symbol: str
    side: Literal["BUY", "SELL"]
    feature_timestamp: int
    confirmation_timestamp: int
    signal_id: str
    liquidity_reference: float
    swing_reference: float
    zone_reference: str
    entry_reference: float
    invalidation_level: float
    target_reference: float
    atr_at_signal: float
    reason_code: str
    regime: str = "UNKNOWN"
    volatility_regime: str = "UNKNOWN"
    liq_ref_type: str = ""


def _build_htf_asof_arrays(
    m15: pd.DataFrame,
    h1: pd.DataFrame,
    h4: pd.DataFrame,
    d1: pd.DataFrame,
) -> dict[str, np.ndarray]:
    """Align closed H1/H4/D1 features onto M15 close_ms strictly causally."""
    m15_cms = m15["close_ms"].to_numpy(np.int64)
    n = len(m15_cms)

    def align_col(htf: pd.DataFrame, col: str, default: float = np.nan) -> np.ndarray:
        if htf.empty:
            return np.full(n, default, dtype=float)
        htf_cms = htf["close_ms"].to_numpy(np.int64)
        idx = np.searchsorted(htf_cms, m15_cms, side="right") - 1
        vals = htf[col].to_numpy(dtype=float)
        out = np.full(n, default, dtype=float)
        valid = idx >= 0
        out[valid] = vals[idx[valid]]
        return out

    return {
        "h1_dir": align_col(h1, "structure_dir", 0.0),
        "h1_swing_hi": align_col(h1, "last_swing_high", np.nan),
        "h1_swing_lo": align_col(h1, "last_swing_low", np.nan),
        "h4_dir": align_col(h4, "structure_dir", 0.0),
        "h4_swing_hi": align_col(h4, "last_swing_high", np.nan),
        "h4_swing_lo": align_col(h4, "last_swing_low", np.nan),
        "pdh": align_col(d1, "high", np.nan),
        "pdl": align_col(d1, "low", np.nan),
    }


def _validate_closed_m15(m15: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Validate and normalize the direct closed-M15 research input contract."""
    required = {"open", "high", "low", "close", "volume"}
    missing = required.difference(m15.columns)
    if missing:
        raise ValueError(f"{symbol} M15 missing columns: {sorted(missing)}")
    if not isinstance(m15.index, pd.DatetimeIndex):
        raise ValueError(f"{symbol} M15 requires a DatetimeIndex of bar-open times")
    d = m15.copy()
    if d.index.tz is None:
        d.index = d.index.tz_localize("UTC")
    else:
        d.index = d.index.tz_convert("UTC")
    if not d.index.is_monotonic_increasing or d.index.has_duplicates:
        raise ValueError(f"{symbol} M15 index must be strictly increasing and unique")
    if len(d) > 1:
        delta = np.diff(d.index.asi8)
        expected = 15 * 60 * 1_000_000_000
        if not np.all(delta == expected):
            raise ValueError(f"{symbol} M15 contains a gap or non-M15 cadence")
    if ((d["high"] < d[["open", "close", "low"]].max(axis=1)) | (d["low"] > d[["open", "close", "high"]].min(axis=1))).any():
        raise ValueError(f"{symbol} M15 contains invalid OHLC values")
    d["close_ms"] = (d.index.asi8 // 10**6 + 15 * 60_000 - 1).astype(np.int64)
    return d


def _resample_from_m15(m15: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Build a complete closed HTF exclusively from direct closed M15 bars."""
    if minutes < 15 or minutes % 15:
        raise ValueError(f"HTF must be a multiple of M15, got {minutes}")
    expected = minutes // 15
    out = m15.resample(f"{minutes}min", label="left", closed="left").agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), count=("close", "count"),
    )
    out = out[out["count"] == expected].drop(columns="count").dropna()
    out["close_ms"] = (out.index.asi8 // 10**6 + minutes * 60_000 - 1).astype(np.int64)
    return out


def compute_lab_features(
    m15_by_sym: dict[str, pd.DataFrame],
    cfg: StrategyLabConfig = StrategyLabConfig(),
) -> dict[str, dict[str, Any]]:
    """Compute features from direct closed M15; derive every HTF from M15 only."""
    ict_cfg = ICTFeatureConfig(
        atr_period=cfg.atr_period,
        pivot_left=cfg.pivot_left,
        pivot_right=cfg.pivot_right,
        sweep_lookback=cfg.sweep_lookback,
        fvg_min_atr=cfg.fvg_min_atr,
        displacement_body_atr=cfg.displacement_body_atr,
        displacement_body_ratio=cfg.displacement_body_ratio,
    )
    out: dict[str, dict[str, Any]] = {}
    for sym, raw in m15_by_sym.items():
        m15_raw = _validate_closed_m15(raw, sym)
        h1_raw = _resample_from_m15(m15_raw, 60)
        h4_raw = _resample_from_m15(m15_raw, 240)
        d1_raw = _resample_from_m15(m15_raw, 1440)

        m15 = compute_timeframe_features(m15_raw, "M15", ict_cfg)
        h1 = compute_timeframe_features(h1_raw, "H1", ict_cfg)
        h4 = compute_timeframe_features(h4_raw, "H4", ict_cfg)
        d1 = compute_timeframe_features(d1_raw, "D1", ict_cfg)

        # Regime classification (strictly causal on H1/M15)
        er_h1 = (h1["close"] - h1["close"].shift(19)).abs()
        path_h1 = h1["close"].diff().abs().rolling(19, min_periods=19).sum()
        h1["efficiency"] = np.where(path_h1 > 0, er_h1 / path_h1, np.nan)
        htf = _build_htf_asof_arrays(m15, h1, h4, d1)
        htf["h1_eff"] = np.full(len(m15), np.nan)
        if not h1.empty:
            idx = np.searchsorted(h1["close_ms"].to_numpy(np.int64), m15["close_ms"].to_numpy(np.int64), side="right") - 1
            valid = idx >= 0
            htf["h1_eff"][valid] = h1["efficiency"].to_numpy(dtype=float)[idx[valid]]

        # Precompute wick/rejection helpers on M15
        rng = (m15["high"] - m15["low"]).replace(0.0, np.nan)
        m15["lower_wick_ratio"] = (np.minimum(m15["open"], m15["close"]) - m15["low"]) / rng
        m15["upper_wick_ratio"] = (m15["high"] - np.maximum(m15["open"], m15["close"])) / rng
        m15["atr_pct"] = m15["atr"] / m15["close"]

        # Rolling 48-bar liquidity for ICT02 sensitivity
        m15["buy_liq_48"] = m15["high"].shift(1).rolling(48, min_periods=48).max()
        m15["sell_liq_48"] = m15["low"].shift(1).rolling(48, min_periods=48).min()

        # Rolling accumulation range for ICT07 (shifted by 1 so bar i doesn't define its own range)
        m15["acc_hi"] = m15["high"].shift(1).rolling(cfg.po3_accum_bars, min_periods=cfg.po3_accum_bars).max()
        m15["acc_lo"] = m15["low"].shift(1).rolling(cfg.po3_accum_bars, min_periods=cfg.po3_accum_bars).min()
        m15["acc_width_atr"] = (m15["acc_hi"] - m15["acc_lo"]) / m15["atr"]

        out[sym] = {
            "m15": m15,
            "h1": h1,
            "h4": h4,
            "d1": d1,
            "htf": htf,
        }
    return out


def _regime_tags(h1_eff: float, atr_pct: float) -> tuple[str, str]:
    reg = "TRENDING" if (np.isfinite(h1_eff) and h1_eff >= 0.30) else "RANGING"
    vol = "HIGH" if (np.isfinite(atr_pct) and atr_pct >= 0.006) else "LOW"
    return reg, vol


def generate_setups_for_symbol(
    symbol: str,
    feat_bundle: dict[str, dict[str, Any]],
    cfg: StrategyLabConfig = StrategyLabConfig(),
    turtle_lookback: int = 20,
    turtle_use_pdhl: bool = False,
) -> list[SetupRecord]:
    """Run all 10 causal ICT strategy state machines on one symbol."""
    m15 = feat_bundle[symbol]["m15"]
    htf = feat_bundle[symbol]["htf"]
    n = len(m15)
    if n < 60:
        return []

    cms = m15["close_ms"].to_numpy(np.int64)
    op = m15["open"].to_numpy(float)
    hi = m15["high"].to_numpy(float)
    lo = m15["low"].to_numpy(float)
    cl = m15["close"].to_numpy(float)
    atr = m15["atr"].to_numpy(float)
    cl_loc = m15["close_location"].to_numpy(float)
    lw_rat = m15["lower_wick_ratio"].to_numpy(float)
    uw_rat = m15["upper_wick_ratio"].to_numpy(float)
    disp_bull = m15["disp_bull"].to_numpy(bool)
    disp_bear = m15["disp_bear"].to_numpy(bool)
    bos_bull = m15["bos_bull"].to_numpy(bool)
    bos_bear = m15["bos_bear"].to_numpy(bool)
    mss_bull = m15["mss_bull"].to_numpy(bool)
    mss_bear = m15["mss_bear"].to_numpy(bool)
    s_dir = m15["structure_dir"].to_numpy(float)
    conf_hi = m15["confirmed_swing_high"].to_numpy(float)
    conf_lo = m15["confirmed_swing_low"].to_numpy(float)
    last_sh = m15["last_swing_high"].to_numpy(float)
    last_sl = m15["last_swing_low"].to_numpy(float)
    buy_liq = m15["buy_liquidity"].to_numpy(float)
    sell_liq = m15["sell_liquidity"].to_numpy(float)
    buy_liq_48 = m15["buy_liq_48"].to_numpy(float)
    sell_liq_48 = m15["sell_liq_48"].to_numpy(float)
    sweep_buy = m15["sweep_buy_side"].to_numpy(bool)
    sweep_sell = m15["sweep_sell_side"].to_numpy(bool)
    acc_hi = m15["acc_hi"].to_numpy(float)
    acc_lo = m15["acc_lo"].to_numpy(float)
    acc_w_atr = m15["acc_width_atr"].to_numpy(float)
    atr_pct = m15["atr_pct"].to_numpy(float)

    h1_dir = htf["h1_dir"]
    h1_sh = htf["h1_swing_hi"]
    h1_sl = htf["h1_swing_lo"]
    h4_sh = htf["h4_swing_hi"]
    h4_sl = htf["h4_swing_lo"]
    pdh = htf["pdh"]
    pdl = htf["pdl"]
    h1_eff = htf["h1_eff"]

    # Peer data for ICT09 SMT
    peer_sym = "ETH-USDT" if symbol == "BTC-USDT" else "BTC-USDT"
    has_peer = peer_sym in feat_bundle
    if has_peer:
        pm15 = feat_bundle[peer_sym]["m15"]
        p_cms = pm15["close_ms"].to_numpy(np.int64)
        p_sweep_buy = pm15["sweep_buy_side"].to_numpy(bool)
        p_sweep_sell = pm15["sweep_sell_side"].to_numpy(bool)
        p_map = {int(c): idx for idx, c in enumerate(p_cms)}
    else:
        p_map = {}

    setups: list[SetupRecord] = []
    seen_emit_keys: set[tuple[str, str, int]] = set()

    def add_setup(
        strat: str,
        side: Literal["BUY", "SELL"],
        feat_i: int,
        conf_i: int,
        liq_ref: float,
        swing_ref: float,
        zone_ref: str,
        inv_lvl: float,
        tgt_ref: float,
        reason: str,
        liq_type: str = "",
    ) -> None:
        if not np.isfinite(atr[conf_i]) or atr[conf_i] <= 0:
            return
        ekey = (strat, side, int(cms[conf_i]))
        if ekey in seen_emit_keys:
            return
        seen_emit_keys.add(ekey)
        reg, vol = _regime_tags(h1_eff[conf_i], atr_pct[conf_i])
        sid = f"{strat}_{symbol}_{side}_{int(cms[feat_i])}_{int(cms[conf_i])}"
        sig_id = f"SIG_{symbol.replace('-', '')}_{combo_name_for(strat, symbol)}_M15_{side}_{int(cms[conf_i])}"
        setups.append(
            SetupRecord(
                setup_id=sid,
                strategy=strat,
                symbol=symbol,
                side=side,
                feature_timestamp=int(cms[feat_i]),
                confirmation_timestamp=int(cms[conf_i]),
                signal_id=sig_id,
                liquidity_reference=float(liq_ref) if np.isfinite(liq_ref) else float("nan"),
                swing_reference=float(swing_ref) if np.isfinite(swing_ref) else float("nan"),
                zone_reference=zone_ref,
                entry_reference=float(cl[conf_i]),
                invalidation_level=float(inv_lvl),
                target_reference=float(tgt_ref) if np.isfinite(tgt_ref) else float("nan"),
                atr_at_signal=float(atr[conf_i]),
                reason_code=reason,
                regime=reg,
                volatility_regime=vol,
                liq_ref_type=liq_type,
            )
        )

    # State variables across chronological loop
    # ICT01 (2022 Model): state per side: None | {"stage": "SWEPT"|"MSS"|"FVG", ...}
    ict01_bull: dict[str, Any] | None = None
    ict01_bear: dict[str, Any] | None = None

    # Active FVGs (for ICT03, ICT06)
    active_bull_fvgs: list[dict[str, Any]] = []
    active_bear_fvgs: list[dict[str, Any]] = []

    # Active OBs (for ICT04, ICT05)
    active_bull_obs: list[dict[str, Any]] = []
    active_bear_obs: list[dict[str, Any]] = []

    # Active Breakers (for ICT05, ICT06)
    active_bull_breakers: list[dict[str, Any]] = []
    active_bear_breakers: list[dict[str, Any]] = []
    failed_bull_obs: list[dict[str, Any]] = []
    failed_bear_obs: list[dict[str, Any]] = []

    # ICT07 PO3 state
    po3_bull: dict[str, Any] | None = None
    po3_bear: dict[str, Any] | None = None

    # ICT08 OTE state
    ote_bull: dict[str, Any] | None = None
    ote_bear: dict[str, Any] | None = None

    # ICT09 SMT cooldown (last emitted bar per side to avoid multi-bar duplicate on same episode)
    smt_last_bull_i = -100
    smt_last_bear_i = -100

    # ICT10 HTF sweep state
    htf_bull: dict[str, Any] | None = None
    htf_bear: dict[str, Any] | None = None

    for i in range(25, n):
        a = atr[i]
        if not np.isfinite(a) or a <= 0:
            continue

        # ------------------------------------------------------------------
        # 1. Update FVG lifecycles (formed at bar i from i-2, i-1, i)
        # ------------------------------------------------------------------
        # First check invalidation/mitigation on EXISTING FVGs using bar i
        new_ab_fvg = []
        for f in active_bull_fvgs:
            if i - f["formed_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] < f["lo"] or lo[i] <= f["lo"]:
                continue  # invalidated
            if lo[i] <= f["hi"]:
                # Retest! Check ICT03 (FVG_CONTINUATION) if first mitigation + H1 bull + disp middle
                if (
                    not f["used_ict03"]
                    and f["disp_mid"]
                    and h1_dir[i] > 0
                    and cl[i] > op[i]
                    and cl_loc[i] >= 0.55
                ):
                    f["used_ict03"] = True
                    add_setup(
                        "ICT03_FVG_CONTINUATION", "BUY", f["formed_i"], i,
                        buy_liq[i], last_sl[i], f"FVG[{f['lo']:.2f},{f['hi']:.2f}]",
                        f["lo"], buy_liq[i], "H1_BULL_DISP_FVG_FIRST_RETEST",
                    )
                f["mitigated"] = True
            new_ab_fvg.append(f)
        active_bull_fvgs = new_ab_fvg

        new_ar_fvg = []
        for f in active_bear_fvgs:
            if i - f["formed_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] > f["hi"] or hi[i] >= f["hi"]:
                continue
            if hi[i] >= f["lo"]:
                if (
                    not f["used_ict03"]
                    and f["disp_mid"]
                    and h1_dir[i] < 0
                    and cl[i] < op[i]
                    and cl_loc[i] <= 0.45
                ):
                    f["used_ict03"] = True
                    add_setup(
                        "ICT03_FVG_CONTINUATION", "SELL", f["formed_i"], i,
                        sell_liq[i], last_sh[i], f"FVG[{f['lo']:.2f},{f['hi']:.2f}]",
                        f["hi"], sell_liq[i], "H1_BEAR_DISP_FVG_FIRST_RETEST",
                    )
                f["mitigated"] = True
            new_ar_fvg.append(f)
        active_bear_fvgs = new_ar_fvg

        # Form new FVGs at bar i close
        if lo[i] > hi[i - 2] and (lo[i] - hi[i - 2]) >= cfg.fvg_min_atr * a:
            active_bull_fvgs.append({
                "formed_i": i, "lo": float(hi[i - 2]), "hi": float(lo[i]),
                "disp_mid": bool(disp_bull[i - 1]), "mitigated": False, "used_ict03": False,
            })
        if hi[i] < lo[i - 2] and (lo[i - 2] - hi[i]) >= cfg.fvg_min_atr * a:
            active_bear_fvgs.append({
                "formed_i": i, "lo": float(hi[i]), "hi": float(lo[i - 2]),
                "disp_mid": bool(disp_bear[i - 1]), "mitigated": False, "used_ict03": False,
            })

        # ------------------------------------------------------------------
        # 2. Update OB & Breaker lifecycles
        # ------------------------------------------------------------------
        new_bull_obs = []
        for ob in active_bull_obs:
            if i - ob["bos_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] < ob["lo"]:
                # Bullish OB failed -> candidate for Bearish Breaker
                failed_bull_obs.append({**ob, "fail_i": i})
                continue
            if not ob["used_ict04"] and lo[i] <= ob["hi"] and cl[i] >= ob["lo"] and cl[i] > op[i]:
                ob["used_ict04"] = True
                add_setup(
                    "ICT04_ORDER_BLOCK_RETEST", "BUY", ob["bos_i"], i,
                    buy_liq[i], last_sl[i], f"OB[{ob['lo']:.2f},{ob['hi']:.2f}]",
                    ob["lo"], buy_liq[i], "BULL_OB_BOS_RETEST",
                )
            new_bull_obs.append(ob)
        active_bull_obs = new_bull_obs

        new_bear_obs = []
        for ob in active_bear_obs:
            if i - ob["bos_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] > ob["hi"]:
                failed_bear_obs.append({**ob, "fail_i": i})
                continue
            if not ob["used_ict04"] and hi[i] >= ob["lo"] and cl[i] <= ob["hi"] and cl[i] < op[i]:
                ob["used_ict04"] = True
                add_setup(
                    "ICT04_ORDER_BLOCK_RETEST", "SELL", ob["bos_i"], i,
                    sell_liq[i], last_sh[i], f"OB[{ob['lo']:.2f},{ob['hi']:.2f}]",
                    ob["hi"], sell_liq[i], "BEAR_OB_BOS_RETEST",
                )
            new_bear_obs.append(ob)
        active_bear_obs = new_bear_obs

        # Form new OBs ONLY when BOS + displacement confirmed at bar i
        if bos_bull[i] and disp_bull[i] and cl[i - 1] < op[i - 1]:
            active_bull_obs.append({
                "bos_i": i, "lo": float(lo[i - 1]), "hi": float(hi[i - 1]), "used_ict04": False,
            })
        if bos_bear[i] and disp_bear[i] and cl[i - 1] > op[i - 1]:
            active_bear_obs.append({
                "bos_i": i, "lo": float(lo[i - 1]), "hi": float(hi[i - 1]), "used_ict04": False,
            })

        # Promote failed OBs to Breakers if MSS or displacement confirms within 4 bars
        rem_failed_bear = []
        for fob in failed_bear_obs:
            if i - fob["fail_i"] > 4:
                continue
            if mss_bull[i] or disp_bull[i]:
                active_bull_breakers.append({
                    "formed_i": i, "lo": fob["lo"], "hi": fob["hi"],
                    "used_ict05": False, "used_ict06": False,
                })
            else:
                rem_failed_bear.append(fob)
        failed_bear_obs = rem_failed_bear

        rem_failed_bull = []
        for fob in failed_bull_obs:
            if i - fob["fail_i"] > 4:
                continue
            if mss_bear[i] or disp_bear[i]:
                active_bear_breakers.append({
                    "formed_i": i, "lo": fob["lo"], "hi": fob["hi"],
                    "used_ict05": False, "used_ict06": False,
                })
            else:
                rem_failed_bull.append(fob)
        failed_bull_obs = rem_failed_bull

        # Retest Breakers (ICT05) and Unicorn Overlap (ICT06)
        new_bull_brk = []
        for brk in active_bull_breakers:
            if i - brk["formed_i"] > cfg.setup_expiry_bars or cl[i] < brk["lo"]:
                continue
            if i > brk["formed_i"] and lo[i] <= brk["hi"] and cl[i] >= brk["lo"] and cl[i] > op[i]:
                if not brk["used_ict05"]:
                    brk["used_ict05"] = True
                    add_setup(
                        "ICT05_BREAKER_BLOCK", "BUY", brk["formed_i"], i,
                        buy_liq[i], last_sl[i], f"BRK[{brk['lo']:.2f},{brk['hi']:.2f}]",
                        brk["lo"], buy_liq[i], "BULL_BREAKER_RETEST",
                    )
                if not brk["used_ict06"]:
                    for f in active_bull_fvgs:
                        if f["formed_i"] >= i:
                            continue
                        ov_lo = max(brk["lo"], f["lo"])
                        ov_hi = min(brk["hi"], f["hi"])
                        if ov_lo < ov_hi and lo[i] <= ov_hi and cl[i] >= ov_lo:
                            brk["used_ict06"] = True
                            add_setup(
                                "ICT06_UNICORN_MODEL", "BUY", max(brk["formed_i"], f["formed_i"]), i,
                                buy_liq[i], last_sl[i], f"UNI[{ov_lo:.2f},{ov_hi:.2f}]",
                                min(brk["lo"], f["lo"]), buy_liq[i], "BULL_BREAKER_FVG_OVERLAP",
                            )
                            break
            new_bull_brk.append(brk)
        active_bull_breakers = new_bull_brk

        new_bear_brk = []
        for brk in active_bear_breakers:
            if i - brk["formed_i"] > cfg.setup_expiry_bars or cl[i] > brk["hi"]:
                continue
            if i > brk["formed_i"] and hi[i] >= brk["lo"] and cl[i] <= brk["hi"] and cl[i] < op[i]:
                if not brk["used_ict05"]:
                    brk["used_ict05"] = True
                    add_setup(
                        "ICT05_BREAKER_BLOCK", "SELL", brk["formed_i"], i,
                        sell_liq[i], last_sh[i], f"BRK[{brk['lo']:.2f},{brk['hi']:.2f}]",
                        brk["hi"], sell_liq[i], "BEAR_BREAKER_RETEST",
                    )
                if not brk["used_ict06"]:
                    for f in active_bear_fvgs:
                        if f["formed_i"] >= i:
                            continue
                        ov_lo = max(brk["lo"], f["lo"])
                        ov_hi = min(brk["hi"], f["hi"])
                        if ov_lo < ov_hi and hi[i] >= ov_lo and cl[i] <= ov_hi:
                            brk["used_ict06"] = True
                            add_setup(
                                "ICT06_UNICORN_MODEL", "SELL", max(brk["formed_i"], f["formed_i"]), i,
                                sell_liq[i], last_sh[i], f"UNI[{ov_lo:.2f},{ov_hi:.2f}]",
                                max(brk["hi"], f["hi"]), sell_liq[i], "BEAR_BREAKER_FVG_OVERLAP",
                            )
                            break
            new_bear_brk.append(brk)
        active_bear_breakers = new_bear_brk

        # ------------------------------------------------------------------
        # 3. ICT01 — ICT_2022_MODEL (Sweep -> MSS+Disp -> FVG -> Retest)
        # ------------------------------------------------------------------
        if ict01_bull is not None:
            if i - ict01_bull["sweep_i"] > cfg.setup_expiry_bars or cl[i] < ict01_bull["sweep_lo"]:
                ict01_bull = None
            elif ict01_bull["stage"] == "SWEPT":
                if mss_bull[i] and disp_bull[i]:
                    ict01_bull["stage"] = "MSS"
                    ict01_bull["mss_i"] = i
            elif ict01_bull["stage"] == "MSS":
                if lo[i] > hi[i - 2] and (lo[i] - hi[i - 2]) >= cfg.fvg_min_atr * a:
                    ict01_bull["stage"] = "FVG"
                    ict01_bull["fvg_i"] = i
                    ict01_bull["fvg_lo"] = float(hi[i - 2])
                    ict01_bull["fvg_hi"] = float(lo[i])
                elif i - ict01_bull["mss_i"] > 4:
                    ict01_bull = None
            elif ict01_bull["stage"] == "FVG":
                if cl[i] < ict01_bull["fvg_lo"]:
                    ict01_bull = None
                elif i > ict01_bull["fvg_i"] and lo[i] <= ict01_bull["fvg_hi"] and cl[i] >= ict01_bull["fvg_lo"] and cl[i] > op[i]:
                    add_setup(
                        "ICT01_2022_MODEL", "BUY", ict01_bull["sweep_i"], i,
                        ict01_bull["liq_lvl"], ict01_bull["sweep_lo"],
                        f"FVG[{ict01_bull['fvg_lo']:.2f},{ict01_bull['fvg_hi']:.2f}]",
                        ict01_bull["sweep_lo"], buy_liq[i], "SWEEP_MSS_DISP_FVG_RETEST",
                    )
                    ict01_bull = None
        if sweep_sell[i] and ict01_bull is None:
            ict01_bull = {
                "stage": "SWEPT", "sweep_i": i, "sweep_lo": float(lo[i]), "liq_lvl": float(sell_liq[i]),
            }

        if ict01_bear is not None:
            if i - ict01_bear["sweep_i"] > cfg.setup_expiry_bars or cl[i] > ict01_bear["sweep_hi"]:
                ict01_bear = None
            elif ict01_bear["stage"] == "SWEPT":
                if mss_bear[i] and disp_bear[i]:
                    ict01_bear["stage"] = "MSS"
                    ict01_bear["mss_i"] = i
            elif ict01_bear["stage"] == "MSS":
                if hi[i] < lo[i - 2] and (lo[i - 2] - hi[i]) >= cfg.fvg_min_atr * a:
                    ict01_bear["stage"] = "FVG"
                    ict01_bear["fvg_i"] = i
                    ict01_bear["fvg_lo"] = float(hi[i])
                    ict01_bear["fvg_hi"] = float(lo[i - 2])
                elif i - ict01_bear["mss_i"] > 4:
                    ict01_bear = None
            elif ict01_bear["stage"] == "FVG":
                if cl[i] > ict01_bear["fvg_hi"]:
                    ict01_bear = None
                elif i > ict01_bear["fvg_i"] and hi[i] >= ict01_bear["fvg_lo"] and cl[i] <= ict01_bear["fvg_hi"] and cl[i] < op[i]:
                    add_setup(
                        "ICT01_2022_MODEL", "SELL", ict01_bear["sweep_i"], i,
                        ict01_bear["liq_lvl"], ict01_bear["sweep_hi"],
                        f"FVG[{ict01_bear['fvg_lo']:.2f},{ict01_bear['fvg_hi']:.2f}]",
                        ict01_bear["sweep_hi"], sell_liq[i], "SWEEP_MSS_DISP_FVG_RETEST",
                    )
                    ict01_bear = None
        if sweep_buy[i] and ict01_bear is None:
            ict01_bear = {
                "stage": "SWEPT", "sweep_i": i, "sweep_hi": float(hi[i]), "liq_lvl": float(buy_liq[i]),
            }

        # ------------------------------------------------------------------
        # 4. ICT02 — TURTLE_SOUP
        # ------------------------------------------------------------------
        if turtle_use_pdhl:
            t_lo, t_hi = pdl[i], pdh[i]
            t_tag = "PDHL"
        elif turtle_lookback == 48:
            t_lo, t_hi = sell_liq_48[i], buy_liq_48[i]
            t_tag = "LB48"
        else:
            t_lo, t_hi = sell_liq[i], buy_liq[i]
            t_tag = "LB20"

        if np.isfinite(t_lo) and lo[i] < t_lo and cl[i] > t_lo and cl[i] > op[i] and lw_rat[i] >= 0.40:
            add_setup(
                "ICT02_TURTLE_SOUP", "BUY", i, i,
                t_lo, lo[i], f"RANGE_{t_tag}", lo[i], t_hi, f"TURTLE_SOUP_{t_tag}_REJECTION",
            )
        if np.isfinite(t_hi) and hi[i] > t_hi and cl[i] < t_hi and cl[i] < op[i] and uw_rat[i] >= 0.40:
            add_setup(
                "ICT02_TURTLE_SOUP", "SELL", i, i,
                t_hi, hi[i], f"RANGE_{t_tag}", hi[i], t_lo, f"TURTLE_SOUP_{t_tag}_REJECTION",
            )

        # ------------------------------------------------------------------
        # 5. ICT07 — POWER_OF_THREE (ACCUMULATION -> MANIPULATION -> DISTRIBUTION)
        # ------------------------------------------------------------------
        if po3_bull is not None:
            if i - po3_bull["manip_i"] > 8 or cl[i] < po3_bull["manip_lo"]:
                po3_bull = None
            elif disp_bull[i] and (cl[i] > po3_bull["acc_hi"] or mss_bull[i]):
                add_setup(
                    "ICT07_POWER_OF_THREE", "BUY", po3_bull["manip_i"], i,
                    po3_bull["acc_lo"], po3_bull["manip_lo"],
                    f"ACC[{po3_bull['acc_lo']:.2f},{po3_bull['acc_hi']:.2f}]",
                    po3_bull["manip_lo"], buy_liq[i], "PO3_AMD_24_7",
                )
                po3_bull = None
        if (
            po3_bull is None
            and np.isfinite(acc_w_atr[i])
            and cfg.po3_min_range_atr <= acc_w_atr[i] <= cfg.po3_max_range_atr
            and lo[i] < acc_lo[i]
            and cl[i] > acc_lo[i]
        ):
            po3_bull = {"manip_i": i, "manip_lo": float(lo[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        if po3_bear is not None:
            if i - po3_bear["manip_i"] > 8 or cl[i] > po3_bear["manip_hi"]:
                po3_bear = None
            elif disp_bear[i] and (cl[i] < po3_bear["acc_lo"] or mss_bear[i]):
                add_setup(
                    "ICT07_POWER_OF_THREE", "SELL", po3_bear["manip_i"], i,
                    po3_bear["acc_hi"], po3_bear["manip_hi"],
                    f"ACC[{po3_bear['acc_lo']:.2f},{po3_bear['acc_hi']:.2f}]",
                    po3_bear["manip_hi"], sell_liq[i], "PO3_AMD_24_7",
                )
                po3_bear = None
        if (
            po3_bear is None
            and np.isfinite(acc_w_atr[i])
            and cfg.po3_min_range_atr <= acc_w_atr[i] <= cfg.po3_max_range_atr
            and hi[i] > acc_hi[i]
            and cl[i] < acc_hi[i]
        ):
            po3_bear = {"manip_i": i, "manip_hi": float(hi[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        # ------------------------------------------------------------------
        # 6. ICT08 — OPTIMAL_TRADE_ENTRY (Frozen Swing Anchor + Fib 0.62-0.79)
        # ------------------------------------------------------------------
        if ote_bull is not None:
            if i - ote_bull["anchor_i"] > cfg.setup_expiry_bars or cl[i] < ote_bull["lo"]:
                ote_bull = None
            elif lo[i] <= ote_bull["ote_hi"] and cl[i] >= ote_bull["ote_lo"] and cl[i] > op[i]:
                add_setup(
                    "ICT08_OPTIMAL_TRADE_ENTRY", "BUY", ote_bull["anchor_i"], i,
                    ote_bull["hi"], ote_bull["lo"],
                    f"OTE[{ote_bull['ote_lo']:.2f},{ote_bull['ote_hi']:.2f}]",
                    ote_bull["lo"], ote_bull["hi"], "FROZEN_IMPULSE_FIB_62_79",
                )
                ote_bull = None
        if np.isfinite(conf_hi[i]) and s_dir[i] > 0 and np.isfinite(last_sl[i]) and conf_hi[i] > last_sl[i]:
            rng_imp = float(conf_hi[i] - last_sl[i])
            if rng_imp >= 1.5 * a:
                ote_bull = {
                    "anchor_i": i, "lo": float(last_sl[i]), "hi": float(conf_hi[i]),
                    "ote_hi": float(conf_hi[i] - cfg.ote_fib_lo * rng_imp),
                    "ote_lo": float(conf_hi[i] - cfg.ote_fib_hi * rng_imp),
                }

        if ote_bear is not None:
            if i - ote_bear["anchor_i"] > cfg.setup_expiry_bars or cl[i] > ote_bear["hi"]:
                ote_bear = None
            elif hi[i] >= ote_bear["ote_lo"] and cl[i] <= ote_bear["ote_hi"] and cl[i] < op[i]:
                add_setup(
                    "ICT08_OPTIMAL_TRADE_ENTRY", "SELL", ote_bear["anchor_i"], i,
                    ote_bear["lo"], ote_bear["hi"],
                    f"OTE[{ote_bear['ote_lo']:.2f},{ote_bear['ote_hi']:.2f}]",
                    ote_bear["hi"], ote_bear["lo"], "FROZEN_IMPULSE_FIB_62_79",
                )
                ote_bear = None
        if np.isfinite(conf_lo[i]) and s_dir[i] < 0 and np.isfinite(last_sh[i]) and conf_lo[i] < last_sh[i]:
            rng_imp = float(last_sh[i] - conf_lo[i])
            if rng_imp >= 1.5 * a:
                ote_bear = {
                    "anchor_i": i, "lo": float(conf_lo[i]), "hi": float(last_sh[i]),
                    "ote_lo": float(conf_lo[i] + cfg.ote_fib_lo * rng_imp),
                    "ote_hi": float(conf_lo[i] + cfg.ote_fib_hi * rng_imp),
                }

        # ------------------------------------------------------------------
        # 7. ICT09 — SMT_DIVERGENCE (Synchronized BTC/ETH closed M15)
        # ------------------------------------------------------------------
        if has_peer and int(cms[i]) in p_map:
            pi = p_map[int(cms[i])]
            w = cfg.smt_window_bars
            if pi >= w and (i - smt_last_bull_i) > w and (mss_bull[i] or (disp_bull[i] and cl[i] > op[i])):
                # Check if all w peer bars exist synchronously
                s_sw = bool(np.any(sweep_sell[i - w + 1 : i + 1]))
                p_sw = bool(np.any(p_sweep_sell[pi - w + 1 : pi + 1]))
                if s_sw != p_sw:
                    role = "TARGET_SWEEP_PEER_HELD" if s_sw else "PEER_SWEEP_TARGET_HELD"
                    inv = float(np.min(lo[i - w + 1 : i + 1]))
                    add_setup(
                        "ICT09_SMT_DIVERGENCE", "BUY", i, i,
                        sell_liq[i], inv, f"SMT_{role}", inv, buy_liq[i], f"SMT_BULL_{role}",
                    )
                    smt_last_bull_i = i

            if pi >= w and (i - smt_last_bear_i) > w and (mss_bear[i] or (disp_bear[i] and cl[i] < op[i])):
                s_sw = bool(np.any(sweep_buy[i - w + 1 : i + 1]))
                p_sw = bool(np.any(p_sweep_buy[pi - w + 1 : pi + 1]))
                if s_sw != p_sw:
                    role = "TARGET_SWEEP_PEER_HELD" if s_sw else "PEER_SWEEP_TARGET_HELD"
                    inv = float(np.max(hi[i - w + 1 : i + 1]))
                    add_setup(
                        "ICT09_SMT_DIVERGENCE", "SELL", i, i,
                        buy_liq[i], inv, f"SMT_{role}", inv, sell_liq[i], f"SMT_BEAR_{role}",
                    )
                    smt_last_bear_i = i

        # ------------------------------------------------------------------
        # 8. ICT10 — HTF_LIQUIDITY_REVERSAL (H1 / H4 / PDH-PDL)
        # ------------------------------------------------------------------
        if htf_bull is not None:
            if i - htf_bull["sweep_i"] > 4 or cl[i] < htf_bull["sweep_lo"]:
                htf_bull = None
            elif (mss_bull[i] or disp_bull[i]) and cl[i] > htf_bull["ref_lvl"]:
                add_setup(
                    "ICT10_HTF_LIQUIDITY_REVERSAL", "BUY", htf_bull["sweep_i"], i,
                    htf_bull["ref_lvl"], htf_bull["sweep_lo"],
                    f"HTF_{htf_bull['ref_type']}", htf_bull["sweep_lo"], buy_liq[i],
                    f"HTF_SWEEP_{htf_bull['ref_type']}_REV", liq_type=htf_bull["ref_type"],
                )
                htf_bull = None
        if htf_bull is None:
            for rtype, rval in (("PDL", pdl[i]), ("H4_SWING", h4_sl[i]), ("H1_SWING", h1_sl[i])):
                if np.isfinite(rval) and lo[i] < rval and cl[i] > rval:
                    if (mss_bull[i] or disp_bull[i]):
                        add_setup(
                            "ICT10_HTF_LIQUIDITY_REVERSAL", "BUY", i, i,
                            rval, lo[i], f"HTF_{rtype}", lo[i], buy_liq[i],
                            f"HTF_SWEEP_{rtype}_REV", liq_type=rtype,
                        )
                    else:
                        htf_bull = {"sweep_i": i, "sweep_lo": float(lo[i]), "ref_lvl": float(rval), "ref_type": rtype}
                    break

        if htf_bear is not None:
            if i - htf_bear["sweep_i"] > 4 or cl[i] > htf_bear["sweep_hi"]:
                htf_bear = None
            elif (mss_bear[i] or disp_bear[i]) and cl[i] < htf_bear["ref_lvl"]:
                add_setup(
                    "ICT10_HTF_LIQUIDITY_REVERSAL", "SELL", htf_bear["sweep_i"], i,
                    htf_bear["ref_lvl"], htf_bear["sweep_hi"],
                    f"HTF_{htf_bear['ref_type']}", htf_bear["sweep_hi"], sell_liq[i],
                    f"HTF_SWEEP_{htf_bear['ref_type']}_REV", liq_type=htf_bear["ref_type"],
                )
                htf_bear = None
        if htf_bear is None:
            for rtype, rval in (("PDH", pdh[i]), ("H4_SWING", h4_sh[i]), ("H1_SWING", h1_sh[i])):
                if np.isfinite(rval) and hi[i] > rval and cl[i] < rval:
                    if (mss_bear[i] or disp_bear[i]):
                        add_setup(
                            "ICT10_HTF_LIQUIDITY_REVERSAL", "SELL", i, i,
                            rval, hi[i], f"HTF_{rtype}", hi[i], sell_liq[i],
                            f"HTF_SWEEP_{rtype}_REV", liq_type=rtype,
                        )
                    else:
                        htf_bear = {"sweep_i": i, "sweep_hi": float(hi[i]), "ref_lvl": float(rval), "ref_type": rtype}
                    break

    return setups


def setups_to_signals(
    setups: list[SetupRecord],
    exit_family: str,
    cfg: StrategyLabConfig = StrategyLabConfig(),
    rr_override: float | None = None,
) -> tuple[list[Signal], list[dict[str, Any]]]:
    """Convert SetupRecords into V3 Signal objects for a given exit family (E1/E2/E3).

    Incomplete setups (invalid SL/TP geometry) are rejected explicitly, never substituted.
    """
    rr = rr_override if rr_override is not None else cfg.rr_ratio
    strat_num_map = {name: num for num, name in STRATEGIES}
    signals: list[Signal] = []
    ledger_rows: list[dict[str, Any]] = []

    for s in setups:
        entry = s.entry_reference
        a = s.atr_at_signal
        bull = s.side == "BUY"

        if exit_family == "E1_ATR_FIXED":
            sl_dist = cfg.e1_sl_atr_mult * a
            tp_dist = rr * sl_dist
        elif exit_family == "E2_STRUCTURE_FIXED_RR":
            buf = cfg.e2_sl_buffer_atr * a
            sl_px = (s.invalidation_level - buf) if bull else (s.invalidation_level + buf)
            sl_dist = (entry - sl_px) if bull else (sl_px - entry)
            tp_dist = rr * sl_dist
        elif exit_family == "E3_STRUCTURE_LIQ_TARGET":
            buf = cfg.e2_sl_buffer_atr * a
            sl_px = (s.invalidation_level - buf) if bull else (s.invalidation_level + buf)
            sl_dist = (entry - sl_px) if bull else (sl_px - entry)
            if not np.isfinite(s.target_reference):
                sl_dist = -1.0
                tp_dist = -1.0
            else:
                tp_dist = (s.target_reference - entry) if bull else (entry - s.target_reference)
                if sl_dist > 0 and (tp_dist / sl_dist) < cfg.min_e3_rr:
                    tp_dist = -1.0
        else:
            raise ValueError(f"Unknown exit family: {exit_family}")

        valid_geom = (
            np.isfinite(sl_dist)
            and np.isfinite(tp_dist)
            and sl_dist >= cfg.min_sl_atr * a
            and sl_dist <= cfg.max_sl_atr * a
            and tp_dist > 0
            and entry > 0
        )
        if not valid_geom:
            ledger_rows.append({
                **asdict(s),
                "exit_family": exit_family,
                "status": "INCOMPLETE_EXIT",
                "tp_pct": np.nan,
                "sl_pct": np.nan,
            })
            continue

        sl_pct = float(sl_dist / entry)
        tp_pct = float(tp_dist / entry)
        if sl_pct >= 0.50 or tp_pct <= 0.0005:
            ledger_rows.append({
                **asdict(s),
                "exit_family": exit_family,
                "status": "INCOMPLETE_EXIT",
                "tp_pct": tp_pct,
                "sl_pct": sl_pct,
            })
            continue

        tp_px = entry * (1.0 + tp_pct) if bull else entry * (1.0 - tp_pct)
        sl_px = entry * (1.0 - sl_pct) if bull else entry * (1.0 + sl_pct)
        snum = strat_num_map[s.strategy]
        cid = combo_id_for(snum, s.symbol)
        cname = combo_name_for(s.strategy, s.symbol)
        sig_dt = pd.to_datetime(s.confirmation_timestamp, unit="ms", utc=True)
        policy = ExitPolicy(
            tp_pct=tp_pct,
            sl_pct=sl_pct,
            split_legs=False,
            leg_weights=(1.0,),
        )
        sig = Signal(
            symbol=s.symbol,
            combo_id=cid,
            combo_name=cname,
            timeframe="M15",
            side=s.side,
            signal_close_ms=s.confirmation_timestamp,
            signal_close_dt=sig_dt,
            bar_position=0,
            bar_open_ms=s.confirmation_timestamp - 15 * 60_000 + 1,
            entry_price=entry,
            tp_pct=tp_pct,
            sl_pct=sl_pct,
            tp_price=tp_px,
            sl_price=sl_px,
            approved=True,
            warmup_ready=True,
            smc_dir=1 if bull else -1,
            ob_blocked=False,
            provider="ict_strategy_lab_1",
            is_new6=True,
            exit_policy=policy,
            exit_policy_hash=policy.get_policy_hash(),
            signal_id=f"{s.signal_id}__{exit_family}",
        )
        signals.append(sig)
        ledger_rows.append({
            **asdict(s),
            "exit_family": exit_family,
            "status": "EMITTED",
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
        })

    return signals, ledger_rows
