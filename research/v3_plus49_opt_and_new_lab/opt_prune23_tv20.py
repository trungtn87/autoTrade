"""Systematic anti-overfit optimizer for the 43 existing PRUNE23 & TV20 strategies.

Hard rules enforced:
- Uses ONLY DEV [2023-11-01, 2025-11-01) and VAL [2025-11-01, 2026-05-01).
  HOLD (>= 2026-05-01) is NEVER touched (end_ms_exclusive=HOLD_START_MS everywhere).
- All signals and causal filters strictly consume closed M15 candles (and HTFs
  resampled causally from closed M15 via resample_m15_to_tf).
- Exact local M1 execution simulation with BASE & STRESS cost profiles + funding.
- Strict dual-period (DEV & VAL) acceptance gate, >=80% individual retention,
  >=93% total retention, and +/-15% TP/SL neighbor sensitivity check.
- Outputs:
    opt_prune23_tv20_config.json
    opt_prune23_tv20_results.csv
    opt_prune23_tv20_summary.md
"""
from __future__ import annotations

import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from autotrade_v3.execution_guard.config import GuardMode
from autotrade_v3.execution_guard.features import M15_MS, M15IndicatorArrays
from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    COST_PROFILES,
    DEV_START_MS,
    HOLD_START_MS,
    INITIAL_EQUITY_USD,
    LAB_DIR,
    LEVERAGE,
    NOTIONAL_USD,
    VAL_START_MS,
    FundingArrays,
    M1Arrays,
    _closed_metrics,
    compute_exact_m2m_dd,
    load_funding_arrays,
    load_m15_frames,
    load_m15_indicators,
    load_m1_arrays,
    resample_m15_to_tf,
    resolve_guard_entry,
    simulate_signals,
)

# ---------------------------------------------------------------------------
# Optimization search spaces & constants
# ---------------------------------------------------------------------------
TP_GRID = (0.85, 1.0, 1.15, 1.25, 1.35)
SL_GRID = (0.85, 1.0, 1.15, 1.25)
BE_GRID: tuple[float | None, ...] = (None, 0.55, 0.70)
BE_OFFSET_PCT = 0.0012
MH_INTRADAY: tuple[int | None, ...] = (None, 2880, 4320, 7200)  # 48h, 72h, 120h in minutes
MH_SWING: tuple[int | None, ...] = (None, 10080, 20160)  # 7d, 14d in minutes

SENSITIVITY_DELTAS = ((0.85, 1.0), (1.15, 1.0), (1.0, 0.85), (1.0, 1.15))

MIN_INDIV_RETENTION = 0.80
MIN_TOTAL_RETENTION = 0.93

AXIS3_TARGET_KEYS = frozenset({
    "ETH-USDT/1",
    "ETH-USDT/105",
    "BTC-USDT/31004",
    "ETH-USDT/31015",
    "BTC-USDT/9",
    "BTC-USDT/10",
    "ETH-USDT/104",
    "ETH-USDT/7",
})

FILTER_SPECS: dict[str, str] = {
    "NONE": "No causal filter (100% signals passed).",
    "NO_M15_ATR_Q90": "Skip signal if closed M15 ATR14/close > causal rolling 200-bar 90th percentile.",
    "NO_M15_ATR_Q92": "Skip signal if closed M15 ATR14/close > causal rolling 200-bar 92nd percentile.",
    "NO_M15_RANGE_Q90": "Skip signal if closed M15 (high-low)/close > causal rolling 200-bar 90th percentile.",
    "NO_H4_ATR_Q90": "Skip signal if latest closed H4 ATR14/close > causal rolling 100-bar 90th percentile.",
    "NO_H4_CHOP_Q15": "Skip signal if latest closed H4 ATR14/close < causal rolling 100-bar 15th percentile.",
    "NO_H4_EXT_COUNTER_EMA200": "Skip BUY if closed H4 close < 0.97*EMA200; skip SELL if closed H4 close > 1.03*EMA200.",
    "NO_EXTREME_M15_RSI": "Skip BUY if closed M15 RSI14 > 78; skip SELL if closed M15 RSI14 < 22.",
}

OUT_CONFIG_JSON = LAB_DIR / "opt_prune23_tv20_config.json"
OUT_RESULTS_CSV = LAB_DIR / "opt_prune23_tv20_results.csv"
OUT_SUMMARY_MD = LAB_DIR / "opt_prune23_tv20_summary.md"


# ---------------------------------------------------------------------------
# Causal feature computation strictly from closed M15 (and resampled H4)
# ---------------------------------------------------------------------------
def _wilder_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    h = df["high"].astype("float64")
    l = df["low"].astype("float64")
    c_prev = df["close"].astype("float64").shift(1)
    tr = pd.concat([(h - l).abs(), (h - c_prev).abs(), (l - c_prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def _wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.astype("float64").diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_g = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_l = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_g / avg_l.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_l > 0, 100.0)
    return rsi.where(avg_g.notna() & avg_l.notna(), np.nan)


def build_causal_filter_frame(m15_df: pd.DataFrame) -> pd.DataFrame:
    """Build strictly causal per-closed-M15-bar filter booleans (True = ALLOW).

    Row index is close_ms = open_ms + 900_000 - 1, matching signal_close_ms exactly.
    """
    m15 = m15_df[["open", "high", "low", "close", "volume"]].astype("float64").sort_index()
    open_ms = (m15.index.as_unit("ns").asi8 // 1_000_000).astype(np.int64)
    close_ms = open_ms + M15_MS - 1

    atr14_pct = _wilder_atr(m15, 14) / m15["close"].replace(0.0, np.nan)
    atr_q90 = atr14_pct.rolling(200, min_periods=100).quantile(0.90)
    atr_q92 = atr14_pct.rolling(200, min_periods=100).quantile(0.92)
    rng_pct = (m15["high"] - m15["low"]) / m15["close"].replace(0.0, np.nan)
    rng_q90 = rng_pct.rolling(200, min_periods=100).quantile(0.90)
    rsi14 = _wilder_rsi(m15["close"], 14)

    # Strictly causal H4 indicators mapped via backward merge_asof on close_ms
    h4 = resample_m15_to_tf(m15, "H4")
    h4_open_ms = (h4.index.as_unit("ns").asi8 // 1_000_000).astype(np.int64)
    h4_close_ms = h4_open_ms + 4 * 60 * 60_000 - 1
    h4_atr_pct = _wilder_atr(h4, 14) / h4["close"].replace(0.0, np.nan)
    h4_atr_q90 = h4_atr_pct.rolling(100, min_periods=50).quantile(0.90)
    h4_atr_q15 = h4_atr_pct.rolling(100, min_periods=50).quantile(0.15)
    h4_ema200 = h4["close"].ewm(span=200, adjust=False, min_periods=100).mean()
    h4_feat = pd.DataFrame({
        "close_ms": h4_close_ms,
        "h4_close": h4["close"].to_numpy(dtype=np.float64),
        "h4_atr_pct": h4_atr_pct.to_numpy(dtype=np.float64),
        "h4_atr_q90": h4_atr_q90.to_numpy(dtype=np.float64),
        "h4_atr_q15": h4_atr_q15.to_numpy(dtype=np.float64),
        "h4_ema200": h4_ema200.to_numpy(dtype=np.float64),
    }).sort_values("close_ms")

    m15_feat = pd.DataFrame({
        "close_ms": close_ms,
        "atr_pct": atr14_pct.to_numpy(dtype=np.float64),
        "atr_q90": atr_q90.to_numpy(dtype=np.float64),
        "atr_q92": atr_q92.to_numpy(dtype=np.float64),
        "rng_pct": rng_pct.to_numpy(dtype=np.float64),
        "rng_q90": rng_q90.to_numpy(dtype=np.float64),
        "rsi14": rsi14.to_numpy(dtype=np.float64),
    }).sort_values("close_ms")

    merged = pd.merge_asof(m15_feat, h4_feat, on="close_ms", direction="backward")
    out = pd.DataFrame(index=pd.Index(merged["close_ms"].to_numpy(dtype=np.int64), name="close_ms"))
    out["allow_NO_M15_ATR_Q90"] = ~(merged["atr_pct"].to_numpy() > merged["atr_q90"].to_numpy())
    out["allow_NO_M15_ATR_Q92"] = ~(merged["atr_pct"].to_numpy() > merged["atr_q92"].to_numpy())
    out["allow_NO_M15_RANGE_Q90"] = ~(merged["rng_pct"].to_numpy() > merged["rng_q90"].to_numpy())
    out["allow_NO_H4_ATR_Q90"] = ~(merged["h4_atr_pct"].to_numpy() > merged["h4_atr_q90"].to_numpy())
    out["allow_NO_H4_CHOP_Q15"] = ~(merged["h4_atr_pct"].to_numpy() < merged["h4_atr_q15"].to_numpy())
    out["allow_buy_NO_H4_EXT_COUNTER_EMA200"] = ~(
        merged["h4_close"].to_numpy() < merged["h4_ema200"].to_numpy() * 0.97
    )
    out["allow_sell_NO_H4_EXT_COUNTER_EMA200"] = ~(
        merged["h4_close"].to_numpy() > merged["h4_ema200"].to_numpy() * 1.03
    )
    out["allow_buy_NO_EXTREME_M15_RSI"] = ~(merged["rsi14"].to_numpy() > 78.0)
    out["allow_sell_NO_EXTREME_M15_RSI"] = ~(merged["rsi14"].to_numpy() < 22.0)
    return out


def apply_causal_filter(
    sigs: pd.DataFrame,
    filter_name: str,
    filter_frames: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    if filter_name == "NONE" or sigs.empty:
        return sigs
    keep = np.ones(len(sigs), dtype=bool)
    syms = sigs["symbol"].to_numpy()
    ts = sigs["signal_close_ms"].to_numpy(dtype=np.int64)
    sides = sigs["side"].to_numpy()
    for sym in np.unique(syms):
        ff = filter_frames[str(sym)]
        mask_sym = syms == sym
        idx_pos = ff.index.get_indexer(ts[mask_sym])
        # Defensive: if exact close_ms not found, allow (never silently drop)
        found = idx_pos >= 0
        if filter_name in ("NO_M15_ATR_Q90", "NO_M15_ATR_Q92", "NO_M15_RANGE_Q90", "NO_H4_ATR_Q90", "NO_H4_CHOP_Q15"):
            col = f"allow_{filter_name}"
            vals = ff[col].to_numpy()
            allow = np.ones(idx_pos.shape[0], dtype=bool)
            allow[found] = vals[idx_pos[found]]
            keep[mask_sym] = allow
        elif filter_name in ("NO_H4_EXT_COUNTER_EMA200", "NO_EXTREME_M15_RSI"):
            vb = ff[f"allow_buy_{filter_name}"].to_numpy()
            vs = ff[f"allow_sell_{filter_name}"].to_numpy()
            is_buy = np.char.upper(sides[mask_sym].astype(str)) == "BUY"
            allow = np.ones(idx_pos.shape[0], dtype=bool)
            pos_f = idx_pos[found]
            b_f = is_buy[found]
            allow_f = np.where(b_f, vb[pos_f], vs[pos_f])
            allow[found] = allow_f
            keep[mask_sym] = allow
        else:
            raise ValueError(f"Unknown filter: {filter_name}")
    return sigs.loc[keep].reset_index(drop=True)


def verify_filter_causality(m15_by_sym: dict[str, pd.DataFrame], filter_names: set[str]) -> tuple[bool, list[str]]:
    """Verify causal filter boolean outputs match identically on truncated M15 frames."""
    used = sorted(f for f in filter_names if f != "NONE")
    if not used:
        return True, ["No causal filters selected."]
    cutoffs = ["2024-06-15T00:00:00Z", "2025-03-01T00:00:00Z", "2026-01-15T00:00:00Z"]
    msgs: list[str] = []
    cols: list[str] = []
    for fn in used:
        if fn in ("NO_H4_EXT_COUNTER_EMA200", "NO_EXTREME_M15_RSI"):
            cols.extend([f"allow_buy_{fn}", f"allow_sell_{fn}"])
        else:
            cols.append(f"allow_{fn}")
    for sym, df in m15_by_sym.items():
        full_ff = build_causal_filter_frame(df)
        for cut_str in cutoffs:
            cut_ts = pd.Timestamp(cut_str)
            cut_ms = int(cut_ts.timestamp() * 1000)
            trunc_df = df.loc[df.index < cut_ts].copy()
            trunc_ff = build_causal_filter_frame(trunc_df)
            f_sub = full_ff.loc[full_ff.index < cut_ms, cols]
            t_sub = trunc_ff.loc[trunc_ff.index < cut_ms, cols]
            if not f_sub.equals(t_sub):
                return False, [f"FAIL {sym} at {cut_str}: {cols}"]
            msgs.append(f"PASS {sym} @ {cut_str} ({len(f_sub):,} closed M15 bars)")
    return True, msgs


# ---------------------------------------------------------------------------
# Fast per-strategy metrics (15m strided M2M for grid; exact M1 for final)
# ---------------------------------------------------------------------------
def fast_m2m_dd_single_sym(
    trades: pd.DataFrame,
    closes_15: np.ndarray,
    *,
    step: int = 15,
    initial_equity: float = INITIAL_EQUITY_USD,
) -> float:
    """Ultra-fast approximate M2M DD on 15m-strided close array for grid search only."""
    if trades is None or trades.empty:
        return 0.0
    ei = trades["entry_idx"].to_numpy(dtype=np.int64) // step
    xi = trades["exit_idx"].to_numpy(dtype=np.int64) // step
    n = len(closes_15)
    lo = max(0, int(ei.min()))
    hi = min(n - 1, int(xi.max()))
    m = hi - lo + 2
    if m <= 2:
        pnl = trades["pnl_own_entry"].to_numpy(dtype=np.float64)
        cum = np.cumsum(pnl)
        peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
        return float(np.max(peak - cum)) if len(cum) else 0.0

    d_real = np.zeros(m, dtype=np.float64)
    d_q = np.zeros(m, dtype=np.float64)
    d_c = np.zeros(m, dtype=np.float64)
    d_f = np.zeros(m, dtype=np.float64)
    qty = trades["qty"].to_numpy(dtype=np.float64)
    epx = trades["entry_px_fill"].to_numpy(dtype=np.float64)
    pnl = trades["pnl_own_entry"].to_numpy(dtype=np.float64)
    is_buy = trades["side"].eq("BUY").to_numpy()
    notional = trades["notional"].to_numpy(dtype=np.float64)
    maker = trades["is_maker"].to_numpy(dtype=bool)
    e_fee = notional * np.where(maker, 0.0002, 0.0005)

    for k in range(len(trades)):
        a = max(0, min(m - 2, int(ei[k]) - lo))
        b = max(0, min(m - 2, int(xi[k]) - lo))
        if b > a:
            sgn = 1.0 if is_buy[k] else -1.0
            sq = sgn * qty[k]
            d_q[a] += sq
            d_q[b] -= sq
            d_c[a] += sq * epx[k]
            d_c[b] -= sq * epx[k]
            d_f[a] += e_fee[k]
            d_f[b] -= e_fee[k]
        d_real[b] += pnl[k]

    sl_len = hi - lo + 1
    real = np.cumsum(d_real)[:sl_len]
    q = np.cumsum(d_q)[:sl_len]
    c = np.cumsum(d_c)[:sl_len]
    f = np.cumsum(d_f)[:sl_len]
    cl = closes_15[lo : hi + 1]
    eq = initial_equity + real + (q * cl - c) - f
    peak = np.maximum.accumulate(np.maximum(eq, initial_equity))
    return float(np.max(peak - eq)) if len(eq) else 0.0


def eval_split_fast(trades: pd.DataFrame, closes15_by_sym: dict[str, np.ndarray], sym: str) -> dict[str, Any]:
    if trades is None or trades.empty:
        empty = {"trades": 0, "net": 0.0, "closed_dd": 0.0, "m2m_dd": 0.0, "pf": 0.0, "ndd": 0.0}
        return {"dev": empty, "val": empty, "dv": empty}
    ems = trades["entry_time_ms"].to_numpy(dtype=np.int64)
    c15 = closes15_by_sym[sym]

    def _one(sub: pd.DataFrame) -> dict[str, Any]:
        if sub.empty:
            return {"trades": 0, "net": 0.0, "closed_dd": 0.0, "m2m_dd": 0.0, "pf": 0.0, "ndd": 0.0}
        t = sub.sort_values(["exit_time_ms", "signal_close_ms"], kind="mergesort")
        pnl = t["pnl_own_entry"].to_numpy(dtype=np.float64)
        net = float(pnl.sum())
        gains = float(pnl[pnl > 0].sum())
        losses = float(np.abs(pnl[pnl < 0].sum()))
        pf = gains / losses if losses > 0 else (999.0 if gains > 0 else 0.0)
        cum = np.cumsum(pnl)
        peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
        closed_dd = float(np.max(peak - cum)) if len(cum) else 0.0
        m2m = fast_m2m_dd_single_sym(sub, c15, step=15)
        ndd = net / m2m if m2m > 1e-6 else (99.0 if net > 0 else -99.0)
        return {
            "trades": int(len(t)),
            "net": net,
            "closed_dd": closed_dd,
            "m2m_dd": m2m,
            "pf": float(pf),
            "ndd": ndd,
        }

    return {
        "dev": _one(trades.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)]),
        "val": _one(trades.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)]),
        "dv": _one(trades.loc[(ems >= DEV_START_MS) & (ems < HOLD_START_MS)]),
    }


def eval_split_exact(
    trades: pd.DataFrame,
    m1_by_sym: dict[str, M1Arrays],
    *,
    m2m_step: int = 1,
) -> dict[str, Any]:
    if trades is None or trades.empty:
        empty = _closed_metrics(pd.DataFrame())
        empty["m2m_dd"] = 0.0
        empty["ndd"] = 0.0
        return {"dev": dict(empty), "val": dict(empty), "dv": dict(empty)}
    ems = trades["entry_time_ms"].to_numpy(dtype=np.int64)

    def _one(sub: pd.DataFrame) -> dict[str, Any]:
        cm = _closed_metrics(sub)
        m2m, peak_l, peak_m = compute_exact_m2m_dd(sub, m1_by_sym, sample_step_m1=m2m_step)
        cm["m2m_dd"] = m2m
        cm["peak_concurrent_legs"] = peak_l
        cm["peak_margin"] = peak_m
        cm["ndd"] = cm["net_own"] / m2m if m2m > 1e-6 else (99.0 if cm["net_own"] > 0 else -99.0)
        return cm

    return {
        "dev": _one(trades.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)]),
        "val": _one(trades.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)]),
        "dv": _one(trades.loc[(ems >= DEV_START_MS) & (ems < HOLD_START_MS)]),
    }


# ---------------------------------------------------------------------------
# Candidate representation & acceptance logic
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CandidateConfig:
    guard_mode: GuardMode
    tp_mult: float
    sl_mult: float
    be_trigger_ratio: float | None
    be_offset_pct: float
    max_bars_held: int | None
    filter_name: str


def passes_dual_period_gate(
    cand: dict[str, Any],
    base: dict[str, Any],
    cand_base_dv_net: float,
    base_base_dv_net: float,
    retention: float,
) -> tuple[bool, str]:
    """Check strict dual-period DEV & VAL STRESS acceptance gate."""
    if retention < MIN_INDIV_RETENTION:
        return False, "FAIL_RETENTION"

    c_d, b_d = cand["dev"], base["dev"]
    c_v, b_v = cand["val"], base["val"]
    c_dv, b_dv = cand["dv"], base["dv"]

    c_d_net = c_d["net"] if "net" in c_d else c_d["net_own"]
    b_d_net = b_d["net"] if "net" in b_d else b_d["net_own"]
    c_v_net = c_v["net"] if "net" in c_v else c_v["net_own"]
    b_v_net = b_v["net"] if "net" in b_v else b_v["net_own"]
    c_dv_net = c_dv["net"] if "net" in c_dv else c_dv["net_own"]
    b_dv_net = b_dv["net"] if "net" in b_dv else b_dv["net_own"]

    # Case A: Genuine dual-period STRESS Net improvement (both DEV & VAL strictly up)
    # Require meaningful delta and no severe DD blowup + BASE not degraded
    min_gain = max(0.40, 0.015 * abs(b_dv_net))
    if c_d_net > b_d_net and c_v_net > b_v_net and (c_dv_net - b_dv_net) >= min_gain:
        dd_ok = (c_dv["m2m_dd"] <= b_dv["m2m_dd"] * 1.15) or (c_dv["ndd"] >= b_dv["ndd"])
        base_ok = cand_base_dv_net >= base_base_dv_net * (0.99 if base_base_dv_net > 0 else 1.0)
        if dd_ok and base_ok:
            return True, "DUAL_NET_WIN"

    # Case B: Safety-first dual-period win (>=98% Net on positive periods, >= base on neg periods,
    # and >=15% lower M2M DD OR >=15% higher Net/M2M_DD on BOTH DEV & VAL)
    d_floor = b_d_net * 0.98 if b_d_net > 0 else b_d_net
    v_floor = b_v_net * 0.98 if b_v_net > 0 else b_v_net
    if c_d_net >= d_floor and c_v_net >= v_floor:
        d_safe = (c_d["m2m_dd"] <= b_d["m2m_dd"] * 0.85) or (
            b_d["ndd"] > 0 and c_d["ndd"] >= b_d["ndd"] * 1.15
        )
        v_safe = (c_v["m2m_dd"] <= b_v["m2m_dd"] * 0.85) or (
            b_v["ndd"] > 0 and c_v["ndd"] >= b_v["ndd"] * 1.15
        )
        base_ok = cand_base_dv_net >= base_base_dv_net * (0.97 if base_base_dv_net > 0 else 1.0)
        if d_safe and v_safe and base_ok:
            return True, "DUAL_SAFETY_WIN"

    return False, "NO_DUAL_WIN"


def score_candidate(
    cand: dict[str, Any],
    base: dict[str, Any],
    cfg: CandidateConfig,
    base_gm: str,
    retention: float,
    gate_type: str,
) -> float:
    """Balanced anti-overfit score rewarding dual-period improvement, safety, and parsimony."""
    c_d, b_d = cand["dev"], base["dev"]
    c_v, b_v = cand["val"], base["val"]
    c_dv, b_dv = cand["dv"], base["dv"]
    d_gain = c_d["net"] - b_d["net"]
    v_gain = c_v["net"] - b_v["net"]
    dv_gain = c_dv["net"] - b_dv["net"]
    # Reward balanced DEV & VAL improvement (don't let one period mask a flat other)
    min_gain = min(d_gain, v_gain)
    dd_red = b_dv["m2m_dd"] - c_dv["m2m_dd"]
    d_dd_red = b_d["m2m_dd"] - c_d["m2m_dd"]
    v_dd_red = b_v["m2m_dd"] - c_v["m2m_dd"]
    ndd_gain = max(-2.0, min(5.0, c_dv["ndd"] - b_dv["ndd"]))

    # Parsimony penalty (small, favors simpler/less-altered configs when close)
    pen = 0.0
    if cfg.guard_mode != base_gm:
        pen += 0.35
    pen += 1.2 * (abs(cfg.tp_mult - 1.0) + abs(cfg.sl_mult - 1.0))
    if cfg.be_trigger_ratio is not None:
        pen += 0.45
    if cfg.max_bars_held is not None:
        pen += 0.35
    if cfg.filter_name != "NONE":
        pen += 1.2
    # Retention preference: penalize dropped trades lightly
    pen += 12.0 * max(0.0, 1.0 - retention)
    bonus = 0.5 if gate_type == "DUAL_NET_WIN" else 0.0
    return (
        0.55 * dv_gain
        + 0.45 * min_gain
        + 0.35 * dd_red
        + 0.15 * min(d_dd_red, v_dd_red)
        + 1.5 * ndd_gain
        + bonus
        - pen
    )


def pre_resolve_all_entries(
    sigs_df: pd.DataFrame,
    m1_by_sym: dict[str, M1Arrays],
    ind_by_sym: dict[str, M15IndicatorArrays],
) -> dict[tuple[str, str], dict[tuple[str, int, str, int], tuple[bool, int, float, bool]]]:
    """Pre-resolve Execution Guard entries once per (strategy_key, guard_mode)."""
    cache: dict[tuple[str, str], dict[tuple[str, int, str, int], tuple[bool, int, float, bool]]] = {}
    for skey, g in sigs_df.groupby("strategy_key", sort=True):
        tf = str(g["timeframe"].iloc[0])
        sym = str(g["symbol"].iloc[0])
        m1 = m1_by_sym[sym]
        ind = ind_by_sym[sym]
        modes: tuple[GuardMode, ...] = ("M0",) if tf in ("15m", "M15") else ("M0", "M1", "M2", "M3")
        for gm in modes:
            d: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]] = {}
            for rec in g.itertuples(index=False):
                t0 = int(rec.signal_close_ms)
                side = str(rec.side).upper()
                ref_px = float(rec.ref_entry_price) if pd.notna(rec.ref_entry_price) else 0.0
                filled, e_idx, e_px, is_maker, _ = resolve_guard_entry(
                    symbol=sym,
                    side=side,  # type: ignore[arg-type]
                    timeframe=tf,
                    signal_close_ms=t0,
                    ref_entry_price=ref_px,
                    mode=gm,
                    m15_ind=ind,
                    m1=m1,
                )
                d[(str(skey), t0, side, 0)] = (bool(filled), int(e_idx), float(e_px), bool(is_maker))
            cache[(str(skey), gm)] = d
    return cache


def _first_hit_2(highs: np.ndarray, lows: np.ndarray, start: int, end: int, is_buy: bool, sl_px: float, tp_px: float) -> int:
    """Return absolute index of first M1 bar in [start, end) touching sl_px or tp_px, or -1."""
    pos = start
    chunk = 1024
    while pos < end:
        hi = min(end, pos + chunk)
        if is_buy:
            hits = (lows[pos:hi] <= sl_px) | (highs[pos:hi] >= tp_px)
        else:
            hits = (highs[pos:hi] >= sl_px) | (lows[pos:hi] <= tp_px)
        if hits.any():
            return pos + int(np.argmax(hits))
        pos = hi
        chunk = min(32768, chunk * 4)
    return -1


def _first_hit_3(
    highs: np.ndarray,
    lows: np.ndarray,
    start: int,
    end: int,
    is_buy: bool,
    sl_px: float,
    tp_px: float,
    be_px: float,
) -> int:
    """Return absolute index of first M1 bar in [start, end) touching sl_px, tp_px, or be_px, or -1."""
    pos = start
    chunk = 1024
    while pos < end:
        hi = min(end, pos + chunk)
        if is_buy:
            hits = (lows[pos:hi] <= sl_px) | (highs[pos:hi] >= tp_px) | (highs[pos:hi] >= be_px)
        else:
            hits = (highs[pos:hi] >= sl_px) | (lows[pos:hi] <= tp_px) | (lows[pos:hi] <= be_px)
        if hits.any():
            return pos + int(np.argmax(hits))
        pos = hi
        chunk = min(32768, chunk * 4)
    return -1


def _simulate_leg_chunked(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    n: int,
    entry_idx: int,
    entry_px_fill: float,
    is_buy: bool,
    tp_pct: float,
    sl_pct: float,
    be_trigger_pct: float | None,
    be_offset_pct: float,
    max_bars_held: int | None,
) -> tuple[int, float, str]:
    """Bit-for-bit equivalent to backtest_harness.simulate_leg_fast, using chunked scans (~500x faster)."""
    if is_buy:
        tp_price = entry_px_fill * (1.0 + tp_pct)
        cur_sl = entry_px_fill * (1.0 - sl_pct)
        be_trig_px = entry_px_fill * (1.0 + be_trigger_pct) if be_trigger_pct is not None else math.inf
        be_sl_px = entry_px_fill * (1.0 + be_offset_pct)
    else:
        tp_price = entry_px_fill * (1.0 - tp_pct)
        cur_sl = entry_px_fill * (1.0 + sl_pct)
        be_trig_px = entry_px_fill * (1.0 - be_trigger_pct) if be_trigger_pct is not None else -math.inf
        be_sl_px = entry_px_fill * (1.0 - be_offset_pct)

    end_i = min(n, entry_idx + int(max_bars_held)) if max_bars_held is not None else n
    if end_i <= entry_idx:
        return entry_idx, float(opens[entry_idx]), "MAX_BARS_HELD"

    h0 = float(highs[entry_idx])
    l0 = float(lows[entry_idx])
    be_active = False
    if is_buy:
        if l0 <= cur_sl:
            return entry_idx, cur_sl, "SL"
        if h0 >= tp_price:
            return entry_idx, tp_price, "TP"
        if be_trigger_pct is not None and h0 >= be_trig_px:
            be_active = True
            cur_sl = max(cur_sl, be_sl_px)
    else:
        if h0 >= cur_sl:
            return entry_idx, cur_sl, "SL"
        if l0 <= tp_price:
            return entry_idx, tp_price, "TP"
        if be_trigger_pct is not None and l0 <= be_trig_px:
            be_active = True
            cur_sl = min(cur_sl, be_sl_px)

    if be_trigger_pct is None:
        if entry_idx + 1 < end_i:
            i = _first_hit_2(highs, lows, entry_idx + 1, end_i, is_buy, cur_sl, tp_price)
            if i >= 0:
                op = float(opens[i])
                if is_buy:
                    if op <= cur_sl:
                        return i, op, "SL"
                    if op >= tp_price:
                        return i, op, "TP"
                    if float(lows[i]) <= cur_sl:
                        return i, cur_sl, "SL"
                    if float(highs[i]) >= tp_price:
                        return i, tp_price, "TP"
                else:
                    if op >= cur_sl:
                        return i, op, "SL"
                    if op <= tp_price:
                        return i, op, "TP"
                    if float(highs[i]) >= cur_sl:
                        return i, cur_sl, "SL"
                    if float(lows[i]) <= tp_price:
                        return i, tp_price, "TP"
        if max_bars_held is not None and (entry_idx + int(max_bars_held)) < n:
            i = entry_idx + int(max_bars_held)
            return i, float(opens[i]), "MAX_BARS_HELD"
        return n - 1, float(closes[n - 1]), "FORCE_CLOSE"

    phase2_start = entry_idx + 1
    if not be_active and entry_idx + 1 < end_i:
        i = _first_hit_3(highs, lows, entry_idx + 1, end_i, is_buy, cur_sl, tp_price, be_trig_px)
        if i >= 0:
            op = float(opens[i])
            if is_buy:
                if op <= cur_sl:
                    return i, op, "SL"
                if op >= tp_price:
                    return i, op, "TP"
                if float(lows[i]) <= cur_sl:
                    return i, cur_sl, "SL"
                if float(highs[i]) >= tp_price:
                    return i, tp_price, "TP"
                be_active = True
                cur_sl = max(cur_sl, be_sl_px)
            else:
                if op >= cur_sl:
                    return i, op, "SL"
                if op <= tp_price:
                    return i, op, "TP"
                if float(highs[i]) >= cur_sl:
                    return i, cur_sl, "SL"
                if float(lows[i]) <= tp_price:
                    return i, tp_price, "TP"
                be_active = True
                cur_sl = min(cur_sl, be_sl_px)
            phase2_start = i + 1
        else:
            phase2_start = end_i

    if be_active and phase2_start < end_i:
        i = _first_hit_2(highs, lows, phase2_start, end_i, is_buy, cur_sl, tp_price)
        if i >= 0:
            op = float(opens[i])
            if is_buy:
                if op <= cur_sl:
                    return i, op, "BE"
                if op >= tp_price:
                    return i, op, "TP"
                if float(lows[i]) <= cur_sl:
                    return i, cur_sl, "BE"
                if float(highs[i]) >= tp_price:
                    return i, tp_price, "TP"
            else:
                if op >= cur_sl:
                    return i, op, "BE"
                if op <= tp_price:
                    return i, op, "TP"
                if float(highs[i]) >= cur_sl:
                    return i, cur_sl, "BE"
                if float(lows[i]) <= tp_price:
                    return i, tp_price, "TP"

    if max_bars_held is not None and (entry_idx + int(max_bars_held)) < n:
        i = entry_idx + int(max_bars_held)
        return i, float(opens[i]), "MAX_BARS_HELD"
    return n - 1, float(closes[n - 1]), "FORCE_CLOSE"


def simulate_cfg(
    sigs: pd.DataFrame,
    cfg: CandidateConfig,
    pre_entries: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]],
    m1_by_sym: dict[str, M1Arrays],
    fa_by_sym: dict[str, FundingArrays],
    profile: str,
) -> pd.DataFrame:
    """Fast chunked simulation matching backtest_harness.simulate_signals bit-for-bit."""
    if sigs is None or sigs.empty:
        return pd.DataFrame()
    cp = COST_PROFILES[profile.upper()]
    fee_taker = cp["fee_taker"]
    fee_maker = cp["fee_maker"]
    slip_frac = cp["slip_bps"] / 10_000.0
    notional = NOTIONAL_USD

    sym = str(sigs["symbol"].iloc[0])
    skey = str(sigs["strategy_key"].iloc[0])
    m1 = m1_by_sym[sym]
    fa = fa_by_sym[sym]
    opens, highs, lows, closes, t_ms = m1.opens, m1.highs, m1.lows, m1.closes, m1.t_ms
    n = m1.n_bars

    ts_arr = sigs["signal_close_ms"].to_numpy(dtype=np.int64)
    side_arr = sigs["side"].to_numpy()
    tp_arr = sigs["tp_pct"].to_numpy(dtype=np.float64) * cfg.tp_mult
    sl_arr = sigs["sl_pct"].to_numpy(dtype=np.float64) * cfg.sl_mult
    be_ratio = cfg.be_trigger_ratio
    be_off = cfg.be_offset_pct
    mh = cfg.max_bars_held

    entry_ms_l: list[int] = []
    exit_ms_l: list[int] = []
    entry_idx_l: list[int] = []
    exit_idx_l: list[int] = []
    side_l: list[str] = []
    qty_l: list[float] = []
    epx_l: list[float] = []
    pnl_l: list[float] = []
    maker_l: list[bool] = []
    sig_ms_l: list[int] = []

    fee_l: list[float] = []
    slip_l: list[float] = []
    fund_l: list[float] = []

    for k in range(len(ts_arr)):
        t0 = int(ts_arr[k])
        if (t0 + 1) >= HOLD_START_MS:
            continue
        side = str(side_arr[k]).upper()
        tp_pct = float(tp_arr[k])
        sl_pct = float(sl_arr[k])
        if tp_pct <= 0.0 or sl_pct <= 0.0:
            continue
        filled, entry_idx, entry_px_raw, is_maker = pre_entries[(skey, t0, side, 0)]
        if not filled:
            continue
        is_buy = (side == "BUY")
        if is_maker:
            entry_px_fill = entry_px_raw
            e_slip_frac = 0.0
            e_fee_rate = fee_maker
        else:
            entry_px_fill = entry_px_raw * (1.0 + slip_frac) if is_buy else entry_px_raw * (1.0 - slip_frac)
            e_slip_frac = slip_frac
            e_fee_rate = fee_taker
        be_trig = tp_pct * be_ratio if be_ratio is not None else None
        exit_idx, exit_px_trig, _ = _simulate_leg_chunked(
            opens, highs, lows, closes, n, entry_idx, entry_px_fill, is_buy, tp_pct, sl_pct, be_trig, be_off, mh
        )
        exit_px_fill = exit_px_trig * (1.0 - slip_frac) if is_buy else exit_px_trig * (1.0 + slip_frac)
        qty = notional / entry_px_fill
        fee_total = qty * entry_px_fill * e_fee_rate + qty * exit_px_fill * fee_taker
        slip_cost = (entry_px_raw * e_slip_frac + exit_px_trig * slip_frac) * qty
        ems = int(t_ms[entry_idx])
        xms = int(t_ms[exit_idx])
        raw_fr = fa.sum_range(ems, xms)
        funding_cost = (raw_fr if is_buy else -raw_fr) * notional
        gross_pnl = (exit_px_fill - entry_px_fill) * qty if is_buy else (entry_px_fill - exit_px_fill) * qty
        pnl_own = gross_pnl - fee_total - funding_cost

        entry_ms_l.append(ems)
        exit_ms_l.append(xms)
        entry_idx_l.append(entry_idx)
        exit_idx_l.append(exit_idx)
        side_l.append(side)
        qty_l.append(qty)
        epx_l.append(entry_px_fill)
        pnl_l.append(pnl_own)
        maker_l.append(is_maker)
        sig_ms_l.append(t0)
        fee_l.append(fee_total)
        slip_l.append(slip_cost)
        fund_l.append(funding_cost)

    if not entry_ms_l:
        return pd.DataFrame()
    return pd.DataFrame({
        "strategy_key": skey,
        "symbol": sym,
        "side": side_l,
        "signal_close_ms": sig_ms_l,
        "entry_time_ms": entry_ms_l,
        "exit_time_ms": exit_ms_l,
        "entry_idx": entry_idx_l,
        "exit_idx": exit_idx_l,
        "entry_px_fill": epx_l,
        "qty": qty_l,
        "notional": notional,
        "margin": notional / LEVERAGE.get(sym, 50.0),
        "is_maker": maker_l,
        "fee_total": fee_l,
        "slippage_cost": slip_l,
        "funding_cost": fund_l,
        "pnl_own_entry": pnl_l,
    })


def simulate_cfg_canonical(
    sigs: pd.DataFrame,
    cfg: CandidateConfig,
    pre_entries: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]],
    m1_by_sym: dict[str, M1Arrays],
    fa_by_sym: dict[str, FundingArrays],
    profile: str,
) -> pd.DataFrame:
    return simulate_signals(
        sigs,
        m1_by_sym=m1_by_sym,
        funding_by_sym=fa_by_sym,
        m15_ind_by_sym=None,
        profile=profile,
        guard_mode=cfg.guard_mode,
        tp_mult=cfg.tp_mult,
        sl_mult=cfg.sl_mult,
        be_trigger_ratio=cfg.be_trigger_ratio,
        be_offset_pct=cfg.be_offset_pct,
        max_bars_held=cfg.max_bars_held,
        pre_resolved_entries=pre_entries,
        end_ms_exclusive=HOLD_START_MS,
    )


def sensitivity_check(
    sigs: pd.DataFrame,
    cfg: CandidateConfig,
    pre_entries: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]],
    m1_by_sym: dict[str, M1Arrays],
    fa_by_sym: dict[str, FundingArrays],
    base_dv_stress_net: float,
) -> tuple[bool, dict[str, Any]]:
    """Test +/-15% perturbations around chosen (tp_mult, sl_mult)."""
    nets: list[float] = []
    details: dict[str, float] = {}
    for dtp, dsl in SENSITIVITY_DELTAS:
        nb_cfg = CandidateConfig(
            guard_mode=cfg.guard_mode,
            tp_mult=round(cfg.tp_mult * dtp, 6),
            sl_mult=round(cfg.sl_mult * dsl, 6),
            be_trigger_ratio=cfg.be_trigger_ratio,
            be_offset_pct=cfg.be_offset_pct,
            max_bars_held=cfg.max_bars_held,
            filter_name=cfg.filter_name,
        )
        tr = simulate_cfg(sigs, nb_cfg, pre_entries, m1_by_sym, fa_by_sym, "STRESS")
        net = float(tr["pnl_own_entry"].sum()) if not tr.empty else 0.0
        nets.append(net)
        details[f"{dtp:.2f}x_{dsl:.2f}x"] = round(net, 4)

    n_ge_base = sum(1 for v in nets if v >= base_dv_stress_net)
    all_pos = all(v > 0.0 for v in nets) if base_dv_stress_net > 0 else all(v > base_dv_stress_net for v in nets)
    avg_net = float(np.mean(nets))
    ok = all_pos and (n_ge_base >= 3) and (avg_net >= base_dv_stress_net)
    return ok, {
        "neighbors": details,
        "n_ge_base": n_ge_base,
        "avg_net": round(avg_net, 4),
        "all_pos_ok": all_pos,
    }


# ---------------------------------------------------------------------------
# Per-strategy optimization
# ---------------------------------------------------------------------------
def optimize_single_strategy(
    skey: str,
    sigs_full: pd.DataFrame,
    base_gm: GuardMode,
    pre_cache: dict[tuple[str, str], dict[tuple[str, int, str, int], tuple[bool, int, float, bool]]],
    filter_frames: dict[str, pd.DataFrame],
    m1_by_sym: dict[str, M1Arrays],
    fa_by_sym: dict[str, FundingArrays],
    closes15_by_sym: dict[str, np.ndarray],
) -> tuple[CandidateConfig, bool, str, dict[str, Any], list[tuple[float, CandidateConfig, str, float, float]]]:
    sym = str(sigs_full["symbol"].iloc[0])
    tf = str(sigs_full["timeframe"].iloc[0])
    is_15m = tf in ("15m", "M15")
    eligible_modes: tuple[GuardMode, ...] = ("M0",) if is_15m else ("M0", "M1", "M2", "M3")
    mh_grid = MH_INTRADAY if tf in ("15m", "M15", "1h", "H1") else MH_SWING

    base_cfg = CandidateConfig(
        guard_mode=base_gm,
        tp_mult=1.0,
        sl_mult=1.0,
        be_trigger_ratio=None,
        be_offset_pct=BE_OFFSET_PCT,
        max_bars_held=None,
        filter_name="NONE",
    )
    base_tr_s = simulate_cfg(sigs_full, base_cfg, pre_cache[(skey, base_gm)], m1_by_sym, fa_by_sym, "STRESS")
    base_tr_b = simulate_cfg(sigs_full, base_cfg, pre_cache[(skey, base_gm)], m1_by_sym, fa_by_sym, "BASE")
    base_ev_fast = eval_split_fast(base_tr_s, closes15_by_sym, sym)
    base_tr_cnt = max(1, base_ev_fast["dv"]["trades"])
    base_base_dv_net = float(base_tr_b["pnl_own_entry"].sum()) if not base_tr_b.empty else 0.0

    # Pool of evaluated passing candidates: (score, cfg, gate_type, retention, dv_net_gain)
    # Also track best 100%-retention fallback for global retention safeguard.
    passing_candidates: list[tuple[float, CandidateConfig, str, float, float]] = []
    seen_cfgs: set[CandidateConfig] = {base_cfg}

    def _eval_and_record(cfg: CandidateConfig, sigs_f: pd.DataFrame, pre_e: dict) -> dict[str, Any] | None:
        if cfg in seen_cfgs:
            return None
        seen_cfgs.add(cfg)
        tr_s = simulate_cfg(sigs_f, cfg, pre_e, m1_by_sym, fa_by_sym, "STRESS")
        ev = eval_split_fast(tr_s, closes15_by_sym, sym)
        ret = ev["dv"]["trades"] / base_tr_cnt
        if ret < MIN_INDIV_RETENTION:
            return ev
        # Fast pre-check before running BASE simulation
        c_d, b_d = ev["dev"], base_ev_fast["dev"]
        c_v, b_v = ev["val"], base_ev_fast["val"]
        d_floor = b_d["net"] * 0.98 if b_d["net"] > 0 else b_d["net"]
        v_floor = b_v["net"] * 0.98 if b_v["net"] > 0 else b_v["net"]
        if not ((c_d["net"] > b_d["net"] and c_v["net"] > b_v["net"]) or (c_d["net"] >= d_floor and c_v["net"] >= v_floor)):
            return ev
        tr_b = simulate_cfg(sigs_f, cfg, pre_e, m1_by_sym, fa_by_sym, "BASE")
        cand_base_dv_net = float(tr_b["pnl_own_entry"].sum()) if not tr_b.empty else 0.0
        ok, gtype = passes_dual_period_gate(ev, base_ev_fast, cand_base_dv_net, base_base_dv_net, ret)
        if ok:
            sc = score_candidate(ev, base_ev_fast, cfg, base_gm, ret, gtype)
            gain = ev["dv"]["net"] - base_ev_fast["dv"]["net"]
            passing_candidates.append((sc, cfg, gtype, ret, gain))
        return ev

    # Stage 1 & 2: Axis 1 (Guard mode) x Axis 2 (TP/SL grid -> top-3 + baseline -> BE & max_bars_held)
    for gm in eligible_modes:
        pre_e = pre_cache[(skey, gm)]
        # Quick retention check on raw guard fills
        n_filled = sum(1 for v in pre_e.values() if v[0])
        if n_filled / base_tr_cnt < MIN_INDIV_RETENTION:
            continue

        # Sweep (tp_mult, sl_mult)
        tp_sl_scores: list[tuple[float, float, float]] = []
        for tpm in TP_GRID:
            for slm in SL_GRID:
                cfg = CandidateConfig(gm, tpm, slm, None, BE_OFFSET_PCT, None, "NONE")
                if cfg == base_cfg:
                    ev = base_ev_fast
                else:
                    ev = _eval_and_record(cfg, sigs_full, pre_e)
                if ev is not None:
                    ret = ev["dv"]["trades"] / base_tr_cnt
                    sc = score_candidate(ev, base_ev_fast, cfg, base_gm, ret, "RAW")
                    tp_sl_scores.append((sc, tpm, slm))

        tp_sl_scores.sort(key=lambda x: x[0], reverse=True)
        anchors: list[tuple[float, float]] = [(1.0, 1.0)]
        for _, tpm, slm in tp_sl_scores[:3]:
            if (tpm, slm) not in anchors:
                anchors.append((tpm, slm))

        # Test BE and max_bars_held on baseline + top-3 (tp_mult, sl_mult) anchors
        for tpm, slm in anchors:
            for be in BE_GRID:
                for mh in mh_grid:
                    if be is None and mh is None:
                        continue
                    cfg = CandidateConfig(gm, tpm, slm, be, BE_OFFSET_PCT, mh, "NONE")
                    _eval_and_record(cfg, sigs_full, pre_e)

    # Stage 3: Axis 3 targeted causal filters (ONLY for designated weak/high-DD strategies)
    if skey in AXIS3_TARGET_KEYS:
        # Test each causal filter on baseline (gm, 1, 1) and top-2 guard modes with simple TP/SL grid
        best_gms: list[GuardMode] = [base_gm]
        for gm in eligible_modes:
            if gm not in best_gms:
                n_f = sum(1 for v in pre_cache[(skey, gm)].values() if v[0])
                if n_f / base_tr_cnt >= 0.88:
                    best_gms.append(gm)
        for fn in FILTER_SPECS:
            if fn == "NONE":
                continue
            sigs_f = apply_causal_filter(sigs_full, fn, filter_frames)
            if len(sigs_f) / max(1, len(sigs_full)) < MIN_INDIV_RETENTION:
                continue
            for gm in best_gms[:2]:
                pre_e = pre_cache[(skey, gm)]
                # Test on (1.0, 1.0) and moderate geometry neighbors
                for tpm, slm in ((1.0, 1.0), (1.15, 1.0), (1.0, 0.85), (1.15, 1.15), (0.85, 1.0)):
                    cfg = CandidateConfig(gm, tpm, slm, None, BE_OFFSET_PCT, None, fn)
                    _eval_and_record(cfg, sigs_f, pre_e)
                # Also test BE=0.55 / 0.70 on (1.0, 1.0)
                for be in (0.55, 0.70):
                    cfg = CandidateConfig(gm, 1.0, 1.0, be, BE_OFFSET_PCT, None, fn)
                    _eval_and_record(cfg, sigs_f, pre_e)

    # Validate top passing candidates with EXACT M1 M2M DD (step=1) + +/-15% sensitivity check!
    passing_candidates.sort(key=lambda x: x[0], reverse=True)
    base_ev_exact = eval_split_exact(base_tr_s, m1_by_sym, m2m_step=1)
    base_dv_exact_net = base_ev_exact["dv"]["net_own"]

    verified_winners: list[tuple[float, CandidateConfig, str, float, float, dict[str, Any]]] = []
    # Check up to top 20 candidates from fast screen so exact M1 DD + sensitivity find the best valid one
    for sc, cfg, _, _, _ in passing_candidates[:20]:
        sigs_f = apply_causal_filter(sigs_full, cfg.filter_name, filter_frames)
        pre_e = pre_cache[(skey, cfg.guard_mode)]
        tr_s = simulate_cfg(sigs_f, cfg, pre_e, m1_by_sym, fa_by_sym, "STRESS")
        tr_b = simulate_cfg(sigs_f, cfg, pre_e, m1_by_sym, fa_by_sym, "BASE")
        ev_ex = eval_split_exact(tr_s, m1_by_sym, m2m_step=1)
        ret_ex = ev_ex["dv"]["trades"] / max(1, base_ev_exact["dv"]["trades"])
        cand_base_dv_net = float(tr_b["pnl_own_entry"].sum()) if not tr_b.empty else 0.0
        ok_gate, gtype_ex = passes_dual_period_gate(ev_ex, base_ev_exact, cand_base_dv_net, base_base_dv_net, ret_ex)
        if not ok_gate:
            continue
        ok_sens, sens_info = sensitivity_check(sigs_f, cfg, pre_e, m1_by_sym, fa_by_sym, base_dv_exact_net)
        if not ok_sens:
            continue
        gain_ex = ev_ex["dv"]["net_own"] - base_dv_exact_net
        # Re-rank using exact metrics
        ev_like = {
            "dev": {"net": ev_ex["dev"]["net_own"], "m2m_dd": ev_ex["dev"]["m2m_dd"], "ndd": ev_ex["dev"]["ndd"]},
            "val": {"net": ev_ex["val"]["net_own"], "m2m_dd": ev_ex["val"]["m2m_dd"], "ndd": ev_ex["val"]["ndd"]},
            "dv": {"net": ev_ex["dv"]["net_own"], "m2m_dd": ev_ex["dv"]["m2m_dd"], "ndd": ev_ex["dv"]["ndd"]},
        }
        base_like = {
            "dev": {"net": base_ev_exact["dev"]["net_own"], "m2m_dd": base_ev_exact["dev"]["m2m_dd"], "ndd": base_ev_exact["dev"]["ndd"]},
            "val": {"net": base_ev_exact["val"]["net_own"], "m2m_dd": base_ev_exact["val"]["m2m_dd"], "ndd": base_ev_exact["val"]["ndd"]},
            "dv": {"net": base_ev_exact["dv"]["net_own"], "m2m_dd": base_ev_exact["dv"]["m2m_dd"], "ndd": base_ev_exact["dv"]["ndd"]},
        }
        sc_ex = score_candidate(ev_like, base_like, cfg, base_gm, ret_ex, gtype_ex)
        verified_winners.append((sc_ex, cfg, gtype_ex, ret_ex, gain_ex, sens_info))
        if len(verified_winners) >= 5:
            break

    if not verified_winners:
        return base_cfg, False, "KEEP_BASELINE_NO_SENSITIVITY_VERIFIED_DUAL_WIN", {"n_fast_pass": len(passing_candidates)}, []

    verified_winners.sort(key=lambda x: x[0], reverse=True)
    _, best_cfg, best_gtype, best_ret, best_gain, best_sens = verified_winners[0]
    fallback_pool = [(sc, cfg, gt, ret, gn) for (sc, cfg, gt, ret, gn, _) in verified_winners]
    parts = [best_gtype]
    if best_cfg.guard_mode != base_gm:
        parts.append(f"GM:{base_gm}->{best_cfg.guard_mode}")
    if best_cfg.tp_mult != 1.0 or best_cfg.sl_mult != 1.0:
        parts.append(f"TPx{best_cfg.tp_mult:.2f}_SLx{best_cfg.sl_mult:.2f}")
    if best_cfg.be_trigger_ratio is not None:
        parts.append(f"BE:{best_cfg.be_trigger_ratio:.2f}")
    if best_cfg.max_bars_held is not None:
        parts.append(f"MH:{best_cfg.max_bars_held}m")
    if best_cfg.filter_name != "NONE":
        parts.append(f"FLT:{best_cfg.filter_name}")
    reason = " | ".join(parts)
    meta = {
        "gate_type": best_gtype,
        "retention": round(best_ret, 4),
        "dv_stress_gain": round(best_gain, 4),
        "sensitivity": best_sens,
        "n_fast_pass": len(passing_candidates),
    }
    return best_cfg, True, reason, meta, fallback_pool


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def main() -> None:
    t_start = time.time()
    print("=== PRUNE23 & TV20 Anti-Overfit Optimizer (DEV+VAL ONLY; HOLD UNTOUCHED) ===")
    m1_by_sym = load_m1_arrays()
    m15_by_sym = load_m15_frames()
    ind_by_sym = load_m15_indicators(m15_by_sym)
    fa_by_sym = load_funding_arrays()
    closes15_by_sym = {sym: m1.closes[::15].copy() for sym, m1 in m1_by_sym.items()}

    sig_all = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    # Double-enforce HOLD exclusion at signal load
    sig_43 = sig_all.loc[
        sig_all["source_group"].isin(["PRUNE23", "TV20"])
        & ((sig_all["signal_close_ms"] + 1) < HOLD_START_MS)
    ].copy().reset_index(drop=True)
    assert (sig_43["signal_close_ms"] < HOLD_START_MS).all()
    print(f"Loaded {len(sig_43)} DEV+VAL raw signals across {sig_43['strategy_key'].nunique()} strategies")

    print("Building causal M15/H4 filter frames...")
    filter_frames = {sym: build_causal_filter_frame(df) for sym, df in m15_by_sym.items()}

    print("Pre-resolving Execution Guard entries per (strategy_key, guard_mode)...")
    t0 = time.time()
    pre_cache = pre_resolve_all_entries(sig_43, m1_by_sym, ind_by_sym)
    print(f"Pre-resolved {len(pre_cache)} (strategy, guard_mode) maps in {time.time() - t0:.1f}s")

    # Quick bit-for-bit parity check of chunked simulator vs canonical backtest_harness.simulate_signals
    _ptest_sig = sig_43.loc[sig_43["strategy_key"] == "BTC-USDT/101"].reset_index(drop=True)
    _ptest_pre = pre_cache[("BTC-USDT/101", "M3")]
    for _be, _mh in ((None, None), (0.55, None), (0.70, 4320)):
        _pcfg = CandidateConfig("M3", 1.15, 0.85, _be, BE_OFFSET_PCT, _mh, "NONE")
        _df_fast = simulate_cfg(_ptest_sig, _pcfg, _ptest_pre, m1_by_sym, fa_by_sym, "STRESS")
        _df_can = simulate_cfg_canonical(_ptest_sig, _pcfg, _ptest_pre, m1_by_sym, fa_by_sym, "STRESS")
        assert len(_df_fast) == len(_df_can), f"Parity len mismatch: {len(_df_fast)} vs {len(_df_can)}"
        _diff = abs(float(_df_fast["pnl_own_entry"].sum()) - float(_df_can["pnl_own_entry"].sum()))
        assert _diff < 1e-9, f"Parity PnL mismatch: {_diff}"
    print("Chunked simulator parity check vs backtest_harness.simulate_signals: PASS (diff < 1e-9)")

    chosen: dict[str, dict[str, Any]] = {}
    fallbacks: dict[str, list[tuple[float, CandidateConfig, str, float, float]]] = {}
    sig_by_key = {str(k): g.reset_index(drop=True) for k, g in sig_43.groupby("strategy_key", sort=True)}
    keys_sorted = sorted(sig_by_key.keys())

    for idx, skey in enumerate(keys_sorted, 1):
        g = sig_by_key[skey]
        base_gm: GuardMode = str(g["guard_mode"].iloc[0])  # type: ignore[assignment]
        disp = str(g["display_id"].iloc[0])
        sg = str(g["source_group"].iloc[0])
        tf = str(g["timeframe"].iloc[0])
        cfg, changed, reason, meta, fb = optimize_single_strategy(
            skey, g, base_gm, pre_cache, filter_frames, m1_by_sym, fa_by_sym, closes15_by_sym
        )
        chosen[skey] = {
            "strategy_key": skey,
            "display_id": disp,
            "source_group": sg,
            "timeframe": tf,
            "base_guard_mode": base_gm,
            "cfg": cfg,
            "changed": changed,
            "reason": reason,
            "meta": meta,
        }
        fallbacks[skey] = fb
        tag = f"CHANGED ({reason})" if changed else "KEEP"
        print(f"[{idx:02d}/{len(keys_sorted)}] {skey:15s} ({disp:13s}, {tf:3s}, {base_gm}) -> {tag}")

    # Enforce global total retention >= 93% (if ever below, prefer 100%-retention fallbacks or baseline)
    base_trades_list: list[pd.DataFrame] = []
    opt_trades_s_list: list[pd.DataFrame] = []
    opt_trades_b_list: list[pd.DataFrame] = []
    base_trades_b_list: list[pd.DataFrame] = []

    def _collect_all() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        bs, bb, os_, ob = [], [], [], []
        for skey in keys_sorted:
            info = chosen[skey]
            g = sig_by_key[skey]
            base_cfg = CandidateConfig(info["base_guard_mode"], 1.0, 1.0, None, BE_OFFSET_PCT, None, "NONE")
            bs.append(simulate_cfg(g, base_cfg, pre_cache[(skey, base_cfg.guard_mode)], m1_by_sym, fa_by_sym, "STRESS"))
            bb.append(simulate_cfg(g, base_cfg, pre_cache[(skey, base_cfg.guard_mode)], m1_by_sym, fa_by_sym, "BASE"))
            ocfg: CandidateConfig = info["cfg"]
            gf = apply_causal_filter(g, ocfg.filter_name, filter_frames)
            os_.append(simulate_cfg(gf, ocfg, pre_cache[(skey, ocfg.guard_mode)], m1_by_sym, fa_by_sym, "STRESS"))
            ob.append(simulate_cfg(gf, ocfg, pre_cache[(skey, ocfg.guard_mode)], m1_by_sym, fa_by_sym, "BASE"))
        return (
            pd.concat([d for d in bs if not d.empty], ignore_index=True),
            pd.concat([d for d in bb if not d.empty], ignore_index=True),
            pd.concat([d for d in os_ if not d.empty], ignore_index=True),
            pd.concat([d for d in ob if not d.empty], ignore_index=True),
        )

    base_s, base_b, opt_s, opt_b = _collect_all()
    total_ret = len(opt_s) / max(1, len(base_s))
    if total_ret < MIN_TOTAL_RETENTION:
        print(f"WARNING: total retention {total_ret*100:.2f}% < {MIN_TOTAL_RETENTION*100:.0f}% — reverting lowest gain/retention drops...")
        # Sort changed strategies that dropped trades by lowest (dv_stress_gain / dropped_trades)
        droppers = []
        for skey in keys_sorted:
            info = chosen[skey]
            if not info["changed"]:
                continue
            b_n = int((base_s["strategy_key"] == skey).sum())
            o_n = int((opt_s["strategy_key"] == skey).sum())
            drop = b_n - o_n
            if drop > 0:
                gain = float(opt_s.loc[opt_s["strategy_key"] == skey, "pnl_own_entry"].sum()) - float(
                    base_s.loc[base_s["strategy_key"] == skey, "pnl_own_entry"].sum()
                )
                droppers.append((gain / drop, skey))
        droppers.sort(key=lambda x: x[0])
        for _, skey in droppers:
            if len(opt_s) / max(1, len(base_s)) >= MIN_TOTAL_RETENTION:
                break
            info = chosen[skey]
            # Try 100%-retention verified fallback first, else revert to baseline
            replaced = False
            b_n = int((base_s["strategy_key"] == skey).sum())
            for _, fcfg, fgt, fret, fgain in fallbacks[skey]:
                if fret >= 0.9999:
                    info["cfg"] = fcfg
                    info["reason"] = f"RETENTION_GUARD_FALLBACK | {fgt}"
                    replaced = True
                    break
            if not replaced:
                info["cfg"] = CandidateConfig(info["base_guard_mode"], 1.0, 1.0, None, BE_OFFSET_PCT, None, "NONE")
                info["changed"] = False
                info["reason"] = "REVERTED_FOR_GLOBAL_RETENTION_93"
            base_s, base_b, opt_s, opt_b = _collect_all()
        total_ret = len(opt_s) / max(1, len(base_s))

    # Verify causality for any selected causal filters
    used_filters = {chosen[k]["cfg"].filter_name for k in keys_sorted}
    causality_ok, causality_msgs = verify_filter_causality(m15_by_sym, used_filters)
    print(f"Causal filter check: ok={causality_ok}, used={sorted(used_filters)}")
    for m in causality_msgs:
        print("  ", m)
    if not causality_ok:
        raise RuntimeError(f"Causal filter verification failed: {causality_msgs}")

    # Build exact per-strategy results table (m2m_step=1!)
    rows: list[dict[str, Any]] = []
    for skey in keys_sorted:
        info = chosen[skey]
        cfg: CandidateConfig = info["cfg"]
        bs_g = base_s.loc[base_s["strategy_key"] == skey]
        bb_g = base_b.loc[base_b["strategy_key"] == skey]
        os_g = opt_s.loc[opt_s["strategy_key"] == skey]
        ob_g = opt_b.loc[opt_b["strategy_key"] == skey]

        bs_ev = eval_split_exact(bs_g, m1_by_sym, m2m_step=1)
        bb_ev = eval_split_exact(bb_g, m1_by_sym, m2m_step=1)
        os_ev = eval_split_exact(os_g, m1_by_sym, m2m_step=1)
        ob_ev = eval_split_exact(ob_g, m1_by_sym, m2m_step=1)
        ret = os_ev["dv"]["trades"] / max(1, bs_ev["dv"]["trades"])

        rows.append({
            "strategy_key": skey,
            "display_id": info["display_id"],
            "source_group": info["source_group"],
            "timeframe": info["timeframe"],
            "changed": bool(info["changed"]),
            "base_guard_mode": info["base_guard_mode"],
            "opt_guard_mode": cfg.guard_mode,
            "tp_mult": cfg.tp_mult,
            "sl_mult": cfg.sl_mult,
            "be_trigger_ratio": cfg.be_trigger_ratio,
            "be_offset_pct": cfg.be_offset_pct if cfg.be_trigger_ratio is not None else None,
            "max_bars_held": cfg.max_bars_held,
            "filter_name": cfg.filter_name,
            "reason": info["reason"],
            "base_dv_trades": bs_ev["dv"]["trades"],
            "opt_dv_trades": os_ev["dv"]["trades"],
            "retention_pct": round(ret * 100.0, 2),
            "base_dev_stress_net": round(bs_ev["dev"]["net_own"], 4),
            "opt_dev_stress_net": round(os_ev["dev"]["net_own"], 4),
            "base_val_stress_net": round(bs_ev["val"]["net_own"], 4),
            "opt_val_stress_net": round(os_ev["val"]["net_own"], 4),
            "base_dv_stress_net": round(bs_ev["dv"]["net_own"], 4),
            "opt_dv_stress_net": round(os_ev["dv"]["net_own"], 4),
            "d_dv_stress_net": round(os_ev["dv"]["net_own"] - bs_ev["dv"]["net_own"], 4),
            "base_dev_base_net": round(bb_ev["dev"]["net_own"], 4),
            "opt_dev_base_net": round(ob_ev["dev"]["net_own"], 4),
            "base_val_base_net": round(bb_ev["val"]["net_own"], 4),
            "opt_val_base_net": round(ob_ev["val"]["net_own"], 4),
            "base_dv_base_net": round(bb_ev["dv"]["net_own"], 4),
            "opt_dv_base_net": round(ob_ev["dv"]["net_own"], 4),
            "d_dv_base_net": round(ob_ev["dv"]["net_own"] - bb_ev["dv"]["net_own"], 4),
            "base_dev_m2m_dd": round(bs_ev["dev"]["m2m_dd"], 4),
            "opt_dev_m2m_dd": round(os_ev["dev"]["m2m_dd"], 4),
            "base_val_m2m_dd": round(bs_ev["val"]["m2m_dd"], 4),
            "opt_val_m2m_dd": round(os_ev["val"]["m2m_dd"], 4),
            "base_dv_m2m_dd": round(bs_ev["dv"]["m2m_dd"], 4),
            "opt_dv_m2m_dd": round(os_ev["dv"]["m2m_dd"], 4),
            "base_dv_closed_dd": round(bs_ev["dv"]["closed_dd"], 4),
            "opt_dv_closed_dd": round(os_ev["dv"]["closed_dd"], 4),
            "base_dv_stress_pf": round(bs_ev["dv"]["profit_factor"], 4),
            "opt_dv_stress_pf": round(os_ev["dv"]["profit_factor"], 4),
            "base_dv_base_pf": round(bb_ev["dv"]["profit_factor"], 4),
            "opt_dv_base_pf": round(ob_ev["dv"]["profit_factor"], 4),
            "base_dv_net_m2m_dd": round(bs_ev["dv"]["ndd"], 4),
            "opt_dv_net_m2m_dd": round(os_ev["dv"]["ndd"], 4),
        })

    res_df = pd.DataFrame(rows)
    res_df.to_csv(OUT_RESULTS_CSV, index=False)

    # Exact portfolio-level metrics (m2m_step=1!)
    port_bs = eval_split_exact(base_s, m1_by_sym, m2m_step=1)
    port_bb = eval_split_exact(base_b, m1_by_sym, m2m_step=1)
    port_os = eval_split_exact(opt_s, m1_by_sym, m2m_step=1)
    port_ob = eval_split_exact(opt_b, m1_by_sym, m2m_step=1)

    n_changed = int(res_df["changed"].sum())
    config_payload = {
        "meta": {
            "generated_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
            "scope": "PRUNE23 (23) + TV20 (20) = 43 strategies",
            "splits_used": "DEV [2023-11-01, 2025-11-01) & VAL [2025-11-01, 2026-05-01); HOLD UNTOUCHED",
            "n_strategies": len(keys_sorted),
            "n_changed": n_changed,
            "total_retention_pct": round(total_ret * 100.0, 2),
            "causality_verified": causality_ok,
            "causality_checks": causality_msgs,
            "filter_specs": {k: FILTER_SPECS[k] for k in sorted(used_filters)},
        },
        "strategies": {
            skey: {
                "display_id": chosen[skey]["display_id"],
                "source_group": chosen[skey]["source_group"],
                "timeframe": chosen[skey]["timeframe"],
                "base_guard_mode": chosen[skey]["base_guard_mode"],
                "guard_mode": chosen[skey]["cfg"].guard_mode,
                "tp_mult": chosen[skey]["cfg"].tp_mult,
                "sl_mult": chosen[skey]["cfg"].sl_mult,
                "be_trigger_ratio": chosen[skey]["cfg"].be_trigger_ratio,
                "be_offset_pct": chosen[skey]["cfg"].be_offset_pct if chosen[skey]["cfg"].be_trigger_ratio is not None else None,
                "max_bars_held": chosen[skey]["cfg"].max_bars_held,
                "filter_name": chosen[skey]["cfg"].filter_name,
                "changed": bool(chosen[skey]["changed"]),
                "reason": chosen[skey]["reason"],
                "verification": chosen[skey]["meta"],
            }
            for skey in keys_sorted
        },
    }
    OUT_CONFIG_JSON.write_text(json.dumps(config_payload, indent=2), encoding="utf-8")

    # Build concise Vietnamese summary markdown
    def _fmt(v: float) -> str:
        return f"{v:,.2f}"

    lines = [
        "# Tóm tắt tối ưu hóa PRUNE23 & TV20 (43 chiến lược) — Chỉ DEV + VAL",
        "",
        "> **Chống overfit**: Tuyệt đối **KHÔNG chạm HOLD** (`>= 2026-05-01`). Mọi tín hiệu và filter nhân quả chỉ dùng nến M15 đã đóng (và H4 resample từ M15). Mỗi thay đổi phải vượt qua cổng **dual-period DEV & VAL trên STRESS**, **retention ≥ 80%/chiến lược** (tổng ≥ 93%), và **kiểm tra độ nhạy ±15% TP/SL** (≥ 3/4 láng giềng ≥ baseline và đều dương).",
        "",
        f"- **Thời gian chạy**: {time.time() - t_start:.1f}s",
        f"- **Số chiến lược thay đổi**: **{n_changed} / 43** (giữ nguyên baseline: {43 - n_changed})",
        f"- **Tổng trade retention (DEV+VAL)**: **{total_ret * 100:.2f}%** ({port_os['dv']['trades']} / {port_bs['dv']['trades']} lệnh)",
        f"- **Xác minh nhân quả filter**: `{'PASS' if causality_ok else 'FAIL'}` (filter sử dụng: `{', '.join(sorted(used_filters))}`)",
        "",
        "## 1. Bảng tổng hợp danh mục 43 chiến lược (Trước vs Sau, M1 M2M chính xác `step=1`)",
        "",
        "| Giai đoạn | Profile | Trades (Trước → Sau) | Retention | Net USD (Trước → Sau) | Δ Net | Closed DD (Trước → Sau) | M2M DD (Trước → Sau) | Net / M2M_DD |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, key in (("DEV", "dev"), ("VAL", "val"), ("DEV+VAL", "dv")):
        for pname, pb, po in (("BASE", port_bb[key], port_ob[key]), ("STRESS", port_bs[key], port_os[key])):
            ret_p = po["trades"] / max(1, pb["trades"]) * 100.0
            lines.append(
                f"| {label} | {pname} | {pb['trades']} → {po['trades']} | {ret_p:.2f}% "
                f"| {_fmt(pb['net_own'])} → {_fmt(po['net_own'])} | {_fmt(po['net_own'] - pb['net_own'])} "
                f"| {_fmt(pb['closed_dd'])} → {_fmt(po['closed_dd'])} "
                f"| {_fmt(pb['m2m_dd'])} → {_fmt(po['m2m_dd'])} "
                f"| {pb['ndd']:.2f} → {po['ndd']:.2f} |"
            )

    lines.extend([
        "",
        "## 2. Danh sách chiến lược đã thay đổi",
        "",
    ])
    changed_df = res_df.loc[res_df["changed"]].sort_values("d_dv_stress_net", ascending=False)
    if changed_df.empty:
        lines.append("_Không có chiến lược nào vượt qua toàn bộ cổng kiểm định kép & sensitivity._")
    else:
        lines.extend([
            "| Strategy | Display | TF | Guard | TP×/SL× | BE | MH (m) | Filter | Ret% | DEV STRESS (B→A) | VAL STRESS (B→A) | DV STRESS Δ | DV BASE Δ | M2M DD (B→A) | Lý do |",
            "|---|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|",
        ])
        for r in changed_df.itertuples(index=False):
            be_s = f"{r.be_trigger_ratio:.2f}" if pd.notna(r.be_trigger_ratio) else "-"
            mh_s = f"{int(r.max_bars_held)}" if pd.notna(r.max_bars_held) else "-"
            lines.append(
                f"| `{r.strategy_key}` | {r.display_id} | {r.timeframe} | {r.base_guard_mode}→{r.opt_guard_mode} "
                f"| {r.tp_mult:.2f}/{r.sl_mult:.2f} | {be_s} | {mh_s} | {r.filter_name} "
                f"| {r.retention_pct:.1f}% "
                f"| {r.base_dev_stress_net:.2f}→{r.opt_dev_stress_net:.2f} "
                f"| {r.base_val_stress_net:.2f}→{r.opt_val_stress_net:.2f} "
                f"| {r.d_dv_stress_net:+.2f} | {r.d_dv_base_net:+.2f} "
                f"| {r.base_dv_m2m_dd:.2f}→{r.opt_dv_m2m_dd:.2f} | {r.reason} |"
            )

    if used_filters != {"NONE"}:
        lines.extend(["", "## 3. Đặc tả filter nhân quả đã dùng", ""])
        for fn in sorted(used_filters):
            if fn != "NONE":
                lines.append(f"- `{fn}`: {FILTER_SPECS[fn]}")

    OUT_SUMMARY_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print("\n=== AGGREGATE DEV+VAL RESULTS (EXACT M1 M2M step=1) ===")
    print(f"Changed strategies : {n_changed} / 43")
    print(f"Trade retention    : {total_ret*100:.2f}% ({port_os['dv']['trades']} / {port_bs['dv']['trades']})")
    for label, key in (("DEV", "dev"), ("VAL", "val"), ("DEV+VAL", "dv")):
        for pname, pb, po in (("BASE", port_bb[key], port_ob[key]), ("STRESS", port_bs[key], port_os[key])):
            print(
                f"{label:7s} {pname:6s} | Tr {pb['trades']:4d}->{po['trades']:4d} "
                f"| Net {pb['net_own']:8.2f}->{po['net_own']:8.2f} ({po['net_own']-pb['net_own']:+7.2f}) "
                f"| ClDD {pb['closed_dd']:6.2f}->{po['closed_dd']:6.2f} "
                f"| M2M {pb['m2m_dd']:6.2f}->{po['m2m_dd']:6.2f} "
                f"| N/DD {pb['ndd']:.2f}->{po['ndd']:.2f}"
            )
    print(f"\nSaved:\n  {OUT_CONFIG_JSON}\n  {OUT_RESULTS_CSV}\n  {OUT_SUMMARY_MD}")
    print(f"Total runtime: {time.time() - t_start:.1f}s")


if __name__ == "__main__":
    main()
