"""Canonical shared local backtest harness for PLUS49 optimization & new strategy lab.

Hard rules enforced:
- Strategy signals ONLY consume closed M15 candles (and HTFs resampled causally from closed M15).
- M1 candles are ONLY used for local execution, guard fill/invalidation, TP/SL/BE/time-stop, and M2M DD.
- Exact IDEAL / BASE / STRESS cost profiles + signed 8h historical funding.
- Chronological 3-way split:
    DEV  : [2023-11-01, 2025-11-01) UTC
    VAL  : [2025-11-01, 2026-05-01) UTC
    HOLD : [2026-05-01, 2026-11-01) UTC  (untouched during design/selection)
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal

import duckdb
import numpy as np
import pandas as pd

from autotrade_v3.execution_guard.config import (
    DEFAULT_SYMBOL_PRICE_TICK,
    FROZEN_GUARD_PARAMS,
    GuardMode,
    GuardParams,
    round_limit_price_to_tick,
)
from autotrade_v3.execution_guard.decision import (
    evaluate_initial_guard,
    evaluate_m2_confirmation,
)
from autotrade_v3.execution_guard.features import (
    M15_MS,
    M15IndicatorArrays,
    compute_m15_indicators_df,
    evaluate_fomo_features,
)

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
LAB_DIR = REPO_ROOT / "research" / "v3_plus49_opt_and_new_lab"
CACHE_DIR = LAB_DIR / "cache"
OFFICIAL_DIR = REPO_ROOT / "research" / "v3_plus49_official"
DUCKDB_PATH = REPO_ROOT / "catalog" / "research.duckdb"
FUNDING_DIR = REPO_ROOT / "data" / "funding_3y"

SYMBOLS: tuple[str, str] = ("BTC-USDT", "ETH-USDT")
DUCK_SYMBOL_MAP = {"BTC-USDT": "BTCUSDT", "ETH-USDT": "ETHUSDT"}

M1_MS = 60_000
INITIAL_EQUITY_USD = 1000.0
NOTIONAL_USD = 100.0
LEVERAGE: dict[str, float] = {"BTC-USDT": 100.0, "ETH-USDT": 50.0}

DEV_START_MS = int(pd.Timestamp("2023-11-01T00:00:00Z").timestamp() * 1000)
VAL_START_MS = int(pd.Timestamp("2025-11-01T00:00:00Z").timestamp() * 1000)
HOLD_START_MS = int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000)
FULL_END_MS = int(pd.Timestamp("2026-11-01T00:00:00Z").timestamp() * 1000)

COST_PROFILES: dict[str, dict[str, float]] = {
    "IDEAL": {"fee_taker": 0.0005, "fee_maker": 0.0002, "slip_bps": 0.0},
    "BASE": {"fee_taker": 0.0005, "fee_maker": 0.0002, "slip_bps": 2.0},
    "STRESS": {"fee_taker": 0.0005, "fee_maker": 0.0002, "slip_bps": 5.0},
}

TF_MINUTES: dict[str, int] = {
    "M15": 15,
    "15m": 15,
    "30m": 30,
    "M30": 30,
    "1h": 60,
    "H1": 60,
    "2h": 120,
    "H2": 120,
    "4h": 240,
    "H4": 240,
    "6h": 360,
    "H6": 360,
    "8h": 480,
    "H8": 480,
    "12h": 720,
    "H12": 720,
    "1d": 1440,
    "D1": 1440,
}

# Canonical guard TF label for Execution Guard 15m (uses approved H8 fallback for H12/D1, H4 for H6, H1 for 30m/H2)
GUARD_TF_MAP: dict[str, str] = {
    "M15": "M15", "15m": "M15",
    "30m": "H1", "M30": "H1",
    "1h": "H1", "H1": "H1",
    "2h": "H1", "H2": "H1",
    "4h": "H4", "H4": "H4",
    "6h": "H4", "H6": "H4",
    "8h": "H8", "H8": "H8",
    "12h": "H12", "H12": "H12",
    "1d": "D1", "D1": "D1",
}


def normalize_tf_minutes(tf: str) -> int:
    key = str(tf).strip()
    if key in TF_MINUTES:
        return TF_MINUTES[key]
    if key.upper() in TF_MINUTES:
        return TF_MINUTES[key.upper()]
    if key.lower() in TF_MINUTES:
        return TF_MINUTES[key.lower()]
    raise ValueError(f"Unsupported timeframe: {tf!r}")


def resample_m15_to_tf(m15_df: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Strictly causal complete-bucket UTC resampler from closed M15 candles.

    Drops any incomplete leading/trailing/interior bucket so no synthetic or
    lookahead candles are ever produced.
    """
    tf_min = normalize_tf_minutes(tf)
    if tf_min % 15 != 0:
        raise ValueError(f"Target timeframe {tf!r} ({tf_min}m) must be a multiple of 15m")
    if m15_df is None or m15_df.empty:
        idx = pd.DatetimeIndex([], tz="UTC").as_unit("ns")
        return pd.DataFrame({c: pd.Series(dtype="float64") for c in ("open", "high", "low", "close", "volume")}, index=idx)

    idx = pd.DatetimeIndex(m15_df.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    open_ms = (idx.as_unit("ns").asi8 // 1_000_000).astype(np.int64)
    if tf_min == 15:
        out = m15_df[["open", "high", "low", "close", "volume"]].astype("float64").copy()
        out.index = idx.as_unit("ns")
        return out[~out.index.duplicated(keep="last")].sort_index()

    tf_ms = tf_min * M1_MS
    bars_needed = tf_min // 15
    work = m15_df[["open", "high", "low", "close", "volume"]].astype("float64").copy()
    work["_open_ms"] = open_ms
    work = work.sort_values("_open_ms", kind="mergesort").drop_duplicates(subset=["_open_ms"], keep="last")
    work["_bucket_ms"] = (work["_open_ms"].to_numpy(dtype=np.int64) // tf_ms) * tf_ms
    grp = work.groupby("_bucket_ms", sort=True)
    counts = grp.size()
    complete = counts[counts == bars_needed].index
    if len(complete) == 0:
        empty_idx = pd.DatetimeIndex([], tz="UTC").as_unit("ns")
        return pd.DataFrame({c: pd.Series(dtype="float64") for c in ("open", "high", "low", "close", "volume")}, index=empty_idx)
    res = grp.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).loc[
        complete, ["open", "high", "low", "close", "volume"]
    ].astype("float64")
    res.index = pd.DatetimeIndex(pd.to_datetime(res.index.astype("int64"), unit="ms", utc=True)).as_unit("ns")
    res.index.name = None
    return res


@dataclass
class M1Arrays:
    symbol: str
    t_ms: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray

    @property
    def n_bars(self) -> int:
        return int(len(self.t_ms))


@dataclass
class FundingArrays:
    symbol: str
    t_ms: np.ndarray
    rates: np.ndarray
    cum_rates: np.ndarray  # prefix sum length n+1 for O(log n) range sums

    def sum_range(self, entry_ms: int, exit_ms: int) -> float:
        """Sum funding_rate for funding_time_ms in (entry_ms, exit_ms]."""
        lo = int(np.searchsorted(self.t_ms, entry_ms, side="right"))
        hi = int(np.searchsorted(self.t_ms, exit_ms, side="right"))
        if hi <= lo:
            return 0.0
        return float(self.cum_rates[hi] - self.cum_rates[lo])


def build_cache(force: bool = False) -> None:
    """Build local M1 numpy cache + closed M15 parquet cache from DuckDB."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for sym in SYMBOLS:
        duck_sym = DUCK_SYMBOL_MAP[sym]
        tag = sym.split("-")[0].lower()
        m1_npz = CACHE_DIR / f"{tag}_m1.npz"
        m15_pq = CACHE_DIR / f"{tag}_m15.parquet"
        if not force and m1_npz.exists() and m15_pq.exists():
            continue
        con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
        try:
            df = con.execute(
                """
                SELECT open_ms, open, high, low, close, volume
                FROM v3_m1
                WHERE symbol = ?
                ORDER BY open_ms
                """,
                [duck_sym],
            ).df()
        finally:
            con.close()
        t_ms = df["open_ms"].to_numpy(dtype=np.int64)
        opens = df["open"].to_numpy(dtype=np.float64)
        highs = df["high"].to_numpy(dtype=np.float64)
        lows = df["low"].to_numpy(dtype=np.float64)
        closes = df["close"].to_numpy(dtype=np.float64)
        vols = df["volume"].to_numpy(dtype=np.float64)
        np.savez(m1_npz, t_ms=t_ms, opens=opens, highs=highs, lows=lows, closes=closes)

        # Build strictly complete 15m buckets from M1
        bucket_ms = (t_ms // M15_MS) * M15_MS
        m1_df = pd.DataFrame(
            {"bucket_ms": bucket_ms, "open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}
        )
        grp = m1_df.groupby("bucket_ms", sort=True)
        complete = grp.size()
        complete = complete[complete == 15].index
        m15 = grp.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).loc[complete]
        m15.index = pd.DatetimeIndex(pd.to_datetime(m15.index.astype("int64"), unit="ms", utc=True)).as_unit("ns")
        m15.index.name = None
        m15.to_parquet(m15_pq)
        print(f"[cache] {sym}: M1={len(t_ms):,}, M15={len(m15):,} -> saved")


def load_m1_arrays(symbols: Iterable[str] = SYMBOLS) -> dict[str, M1Arrays]:
    build_cache()
    out: dict[str, M1Arrays] = {}
    for sym in symbols:
        tag = sym.split("-")[0].lower()
        d = np.load(CACHE_DIR / f"{tag}_m1.npz")
        out[sym] = M1Arrays(
            symbol=sym,
            t_ms=d["t_ms"],
            opens=d["opens"],
            highs=d["highs"],
            lows=d["lows"],
            closes=d["closes"],
        )
    return out


def load_m15_frames(symbols: Iterable[str] = SYMBOLS) -> dict[str, pd.DataFrame]:
    build_cache()
    out: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        tag = sym.split("-")[0].lower()
        df = pd.read_parquet(CACHE_DIR / f"{tag}_m15.parquet")
        idx = pd.DatetimeIndex(df.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        df.index = idx.as_unit("ns")
        out[sym] = df
    return out


def load_funding_arrays(symbols: Iterable[str] = SYMBOLS) -> dict[str, FundingArrays]:
    out: dict[str, FundingArrays] = {}
    for sym in symbols:
        tag = sym.split("-")[0].upper()
        df = pd.read_parquet(FUNDING_DIR / f"{tag}_FUNDING_HISTORY.parquet").sort_values("funding_time_ms")
        t_ms = df["funding_time_ms"].to_numpy(dtype=np.int64)
        rates = df["funding_rate"].to_numpy(dtype=np.float64)
        cum = np.zeros(len(rates) + 1, dtype=np.float64)
        cum[1:] = np.cumsum(rates)
        out[sym] = FundingArrays(symbol=sym, t_ms=t_ms, rates=rates, cum_rates=cum)
    return out


def load_m15_indicators(m15_by_sym: dict[str, pd.DataFrame]) -> dict[str, M15IndicatorArrays]:
    return {sym: compute_m15_indicators_df(df) for sym, df in m15_by_sym.items()}


def load_baseline_ledger(profile: str | None = None) -> pd.DataFrame:
    df = pd.read_parquet(OFFICIAL_DIR / "TRADE_LEDGER_PLUS49.parquet")
    if profile is not None:
        df = df.loc[df["profile"].eq(profile.upper())].copy()
    return df


# ---------------------------------------------------------------------------
# Fast exact M1 execution + guard simulation
# ---------------------------------------------------------------------------
def resolve_guard_entry(
    *,
    symbol: str,
    side: Literal["BUY", "SELL"],
    timeframe: str,
    signal_close_ms: int,
    ref_entry_price: float,
    mode: GuardMode,
    m15_ind: M15IndicatorArrays,
    m1: M1Arrays,
    params: GuardParams = FROZEN_GUARD_PARAMS,
) -> tuple[bool, int, float, bool, str]:
    """Resolve entry decision using exact Execution Guard 15m logic.

    Returns: (filled, entry_m1_idx, entry_px_raw, is_maker, reason)
    """
    t0 = int(signal_close_ms)
    n = m1.n_bars

    def _market_at(exec_after_ms: int, reason_tag: str) -> tuple[bool, int, float, bool, str]:
        idx = int(np.searchsorted(m1.t_ms, exec_after_ms + 1, side="left"))
        if idx >= n:
            return False, -1, 0.0, False, "NO_M1_BAR"
        return True, idx, float(m1.opens[idx]), False, reason_tag

    if mode == "M0":
        return _market_at(t0, "M0_PASSTHROUGH")

    guard_tf = GUARD_TF_MAP.get(timeframe, "H1")
    try:
        features = evaluate_fomo_features(
            symbol=symbol,
            timeframe=guard_tf,
            side=side,
            signal_close_ms=t0,
            m15=m15_ind,
            params=params,
        )
    except ValueError:
        return _market_at(t0, "NO_M15_FEATURES_MARKET")

    init = evaluate_initial_guard(
        signal_id="SIG",
        strategy_key=symbol,
        mode=mode,
        side=side,
        timeframe=guard_tf,
        entry_price=ref_entry_price,
        features=features,
        tick_size=DEFAULT_SYMBOL_PRICE_TICK.get(symbol, 0.01),
        params=params,
    )

    if init.action == "MARKET_NOW":
        return _market_at(t0, init.reason)
    if init.action == "CANCELLED":
        return False, -1, 0.0, False, init.reason
    if init.action == "WAIT_CONFIRM":
        m2 = evaluate_m2_confirmation(side=side, features=features, m15=m15_ind, params=params)
        if not m2.resolved or not m2.confirmed or m2.confirm_bar_close_ms is None:
            return False, -1, 0.0, False, m2.reason
        return _market_at(int(m2.confirm_bar_close_ms), "M2_CONFIRMED")
    if init.action == "PENDING_LIMIT":
        assert init.limit_price is not None and init.invalidation_price is not None and init.expire_time_ms is not None
        lim = float(init.limit_price)
        inv = float(init.invalidation_price)
        exp_ms = int(init.expire_time_ms)
        start_idx = int(np.searchsorted(m1.t_ms, t0 + 1, side="left"))
        if start_idx >= n:
            return False, -1, 0.0, False, "NO_M1_BAR"
        end_idx = int(np.searchsorted(m1.t_ms, exp_ms, side="left"))
        end_idx = min(end_idx, n)
        is_buy = (side == "BUY")
        opens = m1.opens
        highs = m1.highs
        lows = m1.lows
        # If very first M1 open is already at/better than limit price -> marketable limit (taker fill at open)
        op0 = float(opens[start_idx])
        if (is_buy and op0 <= lim) or ((not is_buy) and op0 >= lim):
            return True, start_idx, op0, False, "M3_MARKETABLE_OPEN"
        for i in range(start_idx, end_idx):
            h = float(highs[i])
            l = float(lows[i])
            if is_buy:
                hit_inv = l <= inv
                hit_lim = l <= lim
            else:
                hit_inv = h >= inv
                hit_lim = h >= lim
            if hit_inv:
                return False, -1, 0.0, False, "M3_INVALIDATED"
            if hit_lim:
                return True, i, lim, True, "M3_LIMIT_FILLED"
        return False, -1, 0.0, False, "M3_EXPIRED"

    return _market_at(t0, "FALLBACK")


def simulate_leg_fast(
    *,
    m1: M1Arrays,
    entry_idx: int,
    entry_px_fill: float,
    is_buy: bool,
    tp_pct: float,
    sl_pct: float,
    be_trigger_pct: float | None = None,
    be_offset_pct: float = 0.0012,
    max_bars_held: int | None = None,
) -> tuple[int, float, str, float, float]:
    """Exact CONSERVATIVE M1 fixed TP/SL simulator with optional BE and time-stop.

    Matches autotrade_v3.sim.leg._simulate_fixed_leg (ambiguity_policy=CONSERVATIVE: SL wins on tie).
    Breakeven is strictly conservative: when M1 bar i reaches be_trigger_pct favorably,
    SL moves to entry +/- be_offset_pct starting from bar i+1 (never retroactively protects bar i).
    Returns: (exit_idx, exit_px_trigger, exit_reason, tp_price, sl_price_initial)
    """
    n = m1.n_bars
    opens = m1.opens
    highs = m1.highs
    lows = m1.lows
    closes = m1.closes

    if is_buy:
        tp_price = entry_px_fill * (1.0 + tp_pct)
        sl_init = entry_px_fill * (1.0 - sl_pct)
        be_trig_px = entry_px_fill * (1.0 + be_trigger_pct) if be_trigger_pct is not None else math.inf
        be_sl_px = entry_px_fill * (1.0 + be_offset_pct)
    else:
        tp_price = entry_px_fill * (1.0 - tp_pct)
        sl_init = entry_px_fill * (1.0 + sl_pct)
        be_trig_px = entry_px_fill * (1.0 - be_trigger_pct) if be_trigger_pct is not None else -math.inf
        be_sl_px = entry_px_fill * (1.0 - be_offset_pct)

    cur_sl = sl_init
    be_active = False

    # Fast vectorized jump when no BE is configured
    if be_trigger_pct is None:
        end_i = min(n, entry_idx + int(max_bars_held)) if max_bars_held is not None else n
        if end_i <= entry_idx:
            return entry_idx, float(opens[entry_idx]), "MAX_BARS_HELD", tp_price, sl_init
        # Check bar entry_idx first (no gap open check on entry bar)
        h0 = float(highs[entry_idx])
        l0 = float(lows[entry_idx])
        if is_buy:
            if l0 <= cur_sl:
                return entry_idx, cur_sl, "SL", tp_price, sl_init
            if h0 >= tp_price:
                return entry_idx, tp_price, "TP", tp_price, sl_init
        else:
            if h0 >= cur_sl:
                return entry_idx, cur_sl, "SL", tp_price, sl_init
            if l0 <= tp_price:
                return entry_idx, tp_price, "TP", tp_price, sl_init
        if entry_idx + 1 < end_i:
            sl_h = highs[entry_idx + 1 : end_i]
            sl_l = lows[entry_idx + 1 : end_i]
            if is_buy:
                hits = (sl_l <= cur_sl) | (sl_h >= tp_price)
            else:
                hits = (sl_h >= cur_sl) | (sl_l <= tp_price)
            if hits.any():
                rel = int(np.argmax(hits))
                i = entry_idx + 1 + rel
                op = float(opens[i])
                if is_buy:
                    if op <= cur_sl:
                        return i, op, "SL", tp_price, sl_init
                    if op >= tp_price:
                        return i, op, "TP", tp_price, sl_init
                    hit_sl = float(lows[i]) <= cur_sl
                    hit_tp = float(highs[i]) >= tp_price
                else:
                    if op >= cur_sl:
                        return i, op, "SL", tp_price, sl_init
                    if op <= tp_price:
                        return i, op, "TP", tp_price, sl_init
                    hit_sl = float(highs[i]) >= cur_sl
                    hit_tp = float(lows[i]) <= tp_price
                if hit_sl:
                    return i, cur_sl, "SL", tp_price, sl_init
                if hit_tp:
                    return i, tp_price, "TP", tp_price, sl_init
        if max_bars_held is not None and (entry_idx + int(max_bars_held)) < n:
            i = entry_idx + int(max_bars_held)
            return i, float(opens[i]), "MAX_BARS_HELD", tp_price, sl_init
        return n - 1, float(closes[n - 1]), "FORCE_CLOSE", tp_price, sl_init

    # With Breakeven: two-phase vectorized jump (Phase 1: until SL/TP/BE trigger; Phase 2: until BE_SL/TP)
    end_i = min(n, entry_idx + int(max_bars_held)) if max_bars_held is not None else n
    if end_i <= entry_idx:
        return entry_idx, float(opens[entry_idx]), "MAX_BARS_HELD", tp_price, sl_init

    # Phase 1: check entry bar
    h0 = float(highs[entry_idx])
    l0 = float(lows[entry_idx])
    if is_buy:
        if l0 <= cur_sl:
            return entry_idx, cur_sl, "SL", tp_price, sl_init
        if h0 >= tp_price:
            return entry_idx, tp_price, "TP", tp_price, sl_init
        if h0 >= be_trig_px:
            be_active = True
            cur_sl = max(cur_sl, be_sl_px)
    else:
        if h0 >= cur_sl:
            return entry_idx, cur_sl, "SL", tp_price, sl_init
        if l0 <= tp_price:
            return entry_idx, tp_price, "TP", tp_price, sl_init
        if l0 <= be_trig_px:
            be_active = True
            cur_sl = min(cur_sl, be_sl_px)

    phase2_start = entry_idx + 1
    if not be_active and entry_idx + 1 < end_i:
        sl_h = highs[entry_idx + 1 : end_i]
        sl_l = lows[entry_idx + 1 : end_i]
        if is_buy:
            hits = (sl_l <= cur_sl) | (sl_h >= tp_price) | (sl_h >= be_trig_px)
        else:
            hits = (sl_h >= cur_sl) | (sl_l <= tp_price) | (sl_l <= be_trig_px)
        if hits.any():
            i = entry_idx + 1 + int(np.argmax(hits))
            op = float(opens[i])
            if is_buy:
                if op <= cur_sl:
                    return i, op, "SL", tp_price, sl_init
                if op >= tp_price:
                    return i, op, "TP", tp_price, sl_init
                if float(lows[i]) <= cur_sl:
                    return i, cur_sl, "SL", tp_price, sl_init
                if float(highs[i]) >= tp_price:
                    return i, tp_price, "TP", tp_price, sl_init
                # Must have hit BE trigger; activate BE for next bar
                be_active = True
                cur_sl = max(cur_sl, be_sl_px)
            else:
                if op >= cur_sl:
                    return i, op, "SL", tp_price, sl_init
                if op <= tp_price:
                    return i, op, "TP", tp_price, sl_init
                if float(highs[i]) >= cur_sl:
                    return i, cur_sl, "SL", tp_price, sl_init
                if float(lows[i]) <= tp_price:
                    return i, tp_price, "TP", tp_price, sl_init
                be_active = True
                cur_sl = min(cur_sl, be_sl_px)
            phase2_start = i + 1
        else:
            phase2_start = end_i

    if be_active and phase2_start < end_i:
        sl_h = highs[phase2_start:end_i]
        sl_l = lows[phase2_start:end_i]
        if is_buy:
            hits = (sl_l <= cur_sl) | (sl_h >= tp_price)
        else:
            hits = (sl_h >= cur_sl) | (sl_l <= tp_price)
        if hits.any():
            i = phase2_start + int(np.argmax(hits))
            op = float(opens[i])
            if is_buy:
                if op <= cur_sl:
                    return i, op, "BE", tp_price, sl_init
                if op >= tp_price:
                    return i, op, "TP", tp_price, sl_init
                if float(lows[i]) <= cur_sl:
                    return i, cur_sl, "BE", tp_price, sl_init
                if float(highs[i]) >= tp_price:
                    return i, tp_price, "TP", tp_price, sl_init
            else:
                if op >= cur_sl:
                    return i, op, "BE", tp_price, sl_init
                if op <= tp_price:
                    return i, op, "TP", tp_price, sl_init
                if float(highs[i]) >= cur_sl:
                    return i, cur_sl, "BE", tp_price, sl_init
                if float(lows[i]) <= tp_price:
                    return i, tp_price, "TP", tp_price, sl_init

    if max_bars_held is not None and (entry_idx + int(max_bars_held)) < n:
        i = entry_idx + int(max_bars_held)
        return i, float(opens[i]), "MAX_BARS_HELD", tp_price, sl_init
    return n - 1, float(closes[n - 1]), "FORCE_CLOSE", tp_price, sl_init


def simulate_signals(
    signals_df: pd.DataFrame,
    *,
    m1_by_sym: dict[str, M1Arrays],
    funding_by_sym: dict[str, FundingArrays],
    m15_ind_by_sym: dict[str, M15IndicatorArrays] | None = None,
    profile: str = "STRESS",
    guard_mode: GuardMode = "M0",
    guard_modes_by_key: dict[str, GuardMode] | None = None,
    tp_mult: float = 1.0,
    sl_mult: float = 1.0,
    be_trigger_ratio: float | None = None,
    be_offset_pct: float = 0.0012,
    max_bars_held: int | None = None,
    pre_resolved_entries: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]] | None = None,
    notional: float = NOTIONAL_USD,
    end_ms_exclusive: int | None = None,
) -> pd.DataFrame:
    """Simulate a DataFrame of signals on M1 candles and return a trade ledger DataFrame.

    Required columns in signals_df:
        symbol, strategy_key, timeframe, side, signal_close_ms, tp_pct, sl_pct
    Optional columns:
        ref_entry_price (defaults to 0.0), be_trigger_pct, max_bars_held, guard_mode
    """
    if signals_df is None or signals_df.empty:
        return pd.DataFrame()
    cp = COST_PROFILES[profile.upper()]
    fee_taker = cp["fee_taker"]
    fee_maker = cp["fee_maker"]
    slip_frac = cp["slip_bps"] / 10_000.0

    rows: list[dict[str, Any]] = []
    has_ref = "ref_entry_price" in signals_df.columns
    has_gm = "guard_mode" in signals_df.columns
    has_be = "be_trigger_pct" in signals_df.columns
    has_mh = "max_bars_held" in signals_df.columns
    has_cid = "combo_id" in signals_df.columns
    has_cname = "combo_name" in signals_df.columns
    has_disp = "display_id" in signals_df.columns
    has_sg = "source_group" in signals_df.columns

    for rec in signals_df.itertuples(index=False):
        sym = str(rec.symbol)
        skey = str(rec.strategy_key)
        tf = str(rec.timeframe)
        side = str(rec.side).upper()
        t0 = int(rec.signal_close_ms)
        if end_ms_exclusive is not None and (t0 + 1) >= end_ms_exclusive:
            continue
        is_buy = (side == "BUY")
        m1 = m1_by_sym[sym]
        fa = funding_by_sym[sym]

        tp_pct = float(rec.tp_pct) * tp_mult
        sl_pct = float(rec.sl_pct) * sl_mult
        if tp_pct <= 0 or sl_pct <= 0:
            continue

        gm: GuardMode = guard_mode
        if guard_modes_by_key is not None and skey in guard_modes_by_key:
            gm = guard_modes_by_key[skey]
        elif has_gm and isinstance(rec.guard_mode, str) and rec.guard_mode in ("M0", "M1", "M2", "M3"):
            gm = rec.guard_mode  # type: ignore[assignment]

        ref_px = float(rec.ref_entry_price) if has_ref and pd.notna(rec.ref_entry_price) else 0.0

        cache_key = (skey, t0, side, 0)
        if pre_resolved_entries is not None and cache_key in pre_resolved_entries:
            filled, entry_idx, entry_px_raw, is_maker = pre_resolved_entries[cache_key]
        elif gm == "M0":
            entry_idx = int(np.searchsorted(m1.t_ms, t0 + 1, side="left"))
            if entry_idx >= m1.n_bars:
                continue
            filled, entry_px_raw, is_maker = True, float(m1.opens[entry_idx]), False
        else:
            assert m15_ind_by_sym is not None, "m15_ind_by_sym required for non-M0 guard"
            filled, entry_idx, entry_px_raw, is_maker, _ = resolve_guard_entry(
                symbol=sym,
                side=side,  # type: ignore[arg-type]
                timeframe=tf,
                signal_close_ms=t0,
                ref_entry_price=ref_px,
                mode=gm,
                m15_ind=m15_ind_by_sym[sym],
                m1=m1,
            )
        if not filled:
            continue

        if is_maker:
            entry_px_fill = entry_px_raw
            e_slip_frac = 0.0
            e_fee_rate = fee_maker
        else:
            entry_px_fill = entry_px_raw * (1.0 + slip_frac) if is_buy else entry_px_raw * (1.0 - slip_frac)
            e_slip_frac = slip_frac
            e_fee_rate = fee_taker

        be_trig = None
        if has_be and pd.notna(rec.be_trigger_pct):
            be_trig = float(rec.be_trigger_pct)
        elif be_trigger_ratio is not None:
            be_trig = tp_pct * be_trigger_ratio

        mh = max_bars_held
        if has_mh and pd.notna(rec.max_bars_held):
            mh = int(rec.max_bars_held)

        exit_idx, exit_px_trig, exit_reason, tp_px, sl_px = simulate_leg_fast(
            m1=m1,
            entry_idx=entry_idx,
            entry_px_fill=entry_px_fill,
            is_buy=is_buy,
            tp_pct=tp_pct,
            sl_pct=sl_pct,
            be_trigger_pct=be_trig,
            be_offset_pct=be_offset_pct,
            max_bars_held=mh,
        )
        exit_px_fill = exit_px_trig * (1.0 - slip_frac) if is_buy else exit_px_trig * (1.0 + slip_frac)
        qty = notional / entry_px_fill
        fee_entry = qty * entry_px_fill * e_fee_rate
        fee_exit = qty * exit_px_fill * fee_taker
        fee_total = fee_entry + fee_exit
        slippage_cost = (entry_px_raw * e_slip_frac + exit_px_trig * slip_frac) * qty
        entry_ms = int(m1.t_ms[entry_idx])
        exit_ms = int(m1.t_ms[exit_idx])
        raw_fr_sum = fa.sum_range(entry_ms, exit_ms)
        funding_cost = (raw_fr_sum if is_buy else -raw_fr_sum) * notional
        gross_pnl_fill = (exit_px_fill - entry_px_fill) * qty if is_buy else (entry_px_fill - exit_px_fill) * qty
        pnl_own = gross_pnl_fill - fee_total - funding_cost

        rows.append({
            "strategy_key": skey,
            "symbol": sym,
            "combo_id": int(rec.combo_id) if has_cid else 0,
            "combo_name": str(rec.combo_name) if has_cname else skey,
            "display_id": str(rec.display_id) if has_disp else skey,
            "source_group": str(rec.source_group) if has_sg else "NEW",
            "timeframe": tf,
            "guard_mode": gm,
            "side": side,
            "signal_close_ms": t0,
            "entry_time_ms": entry_ms,
            "exit_time_ms": exit_ms,
            "entry_idx": entry_idx,
            "exit_idx": exit_idx,
            "entry_px_raw": entry_px_raw,
            "entry_px_fill": entry_px_fill,
            "exit_px_trigger": exit_px_trig,
            "exit_px_fill": exit_px_fill,
            "exit_reason": exit_reason,
            "is_maker": is_maker,
            "qty": qty,
            "notional": notional,
            "margin": notional / LEVERAGE.get(sym, 50.0),
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
            "bars_held": exit_idx - entry_idx,
            "fee_total": fee_total,
            "slippage_cost": slippage_cost,
            "funding_cost": funding_cost,
            "gross_pnl_fill": gross_pnl_fill,
            "pnl_own_entry": pnl_own,
            "profile": profile.upper(),
        })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


def _closed_metrics(trades: pd.DataFrame) -> dict[str, Any]:
    if trades is None or trades.empty:
        return {
            "trades": 0, "net_own": 0.0, "profit_factor": 0.0, "expectancy": 0.0,
            "win_rate_pct": 0.0, "closed_dd": 0.0, "max_sl_streak": 0,
            "fees": 0.0, "funding": 0.0, "slippage": 0.0, "buy_net": 0.0, "sell_net": 0.0,
        }
    t = trades.sort_values(["exit_time_ms", "strategy_key", "signal_close_ms"], kind="mergesort")
    pnl = t["pnl_own_entry"].to_numpy(dtype=np.float64)
    gains = float(pnl[pnl > 0].sum())
    losses = float(np.abs(pnl[pnl < 0].sum()))
    pf = gains / losses if losses > 0 else (999.0 if gains > 0 else 0.0)
    cum = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
    closed_dd = float(np.max(peak - cum)) if len(cum) else 0.0

    # Max losing streak (consecutive negative pnl)
    max_streak = cur = 0
    for v in pnl:
        if v <= 0:
            cur += 1
            if cur > max_streak:
                max_streak = cur
        else:
            cur = 0

    is_buy = t["side"].eq("BUY").to_numpy()
    return {
        "trades": int(len(t)),
        "net_own": float(pnl.sum()),
        "profit_factor": float(pf),
        "expectancy": float(pnl.mean()),
        "win_rate_pct": float((pnl > 0).mean() * 100.0),
        "closed_dd": closed_dd,
        "max_sl_streak": int(max_streak),
        "fees": float(t["fee_total"].sum()),
        "funding": float(t["funding_cost"].sum()),
        "slippage": float(t["slippage_cost"].sum()),
        "buy_net": float(pnl[is_buy].sum()),
        "sell_net": float(pnl[~is_buy].sum()),
    }


def compute_exact_m2m_dd(
    trades: pd.DataFrame,
    m1_by_sym: dict[str, M1Arrays],
    *,
    initial_equity: float = INITIAL_EQUITY_USD,
    sample_step_m1: int = 1,
) -> tuple[float, int, float]:
    """Compute exact portfolio M1 M2M max drawdown (USD), peak concurrent legs, and peak margin.

    Uses exact mark-to-market at every M1 bar close (or sample_step_m1) plus adverse intrabar
    tracking for accurate drawdown comparison against official P3_PLUS49_GUARD17.
    """
    if trades is None or trades.empty:
        return 0.0, 0, 0.0

    t = trades.sort_values(["entry_time_ms", "exit_time_ms"], kind="mergesort")
    # Build vectorized difference arrays on the canonical BTC M1 timeline
    ref_sym = "BTC-USDT" if "BTC-USDT" in m1_by_sym else next(iter(m1_by_sym))
    n = m1_by_sym[ref_sym].n_bars

    # Track per-symbol open position aggregates: net signed qty and sum(signed_qty * entry_px_fill)
    # Wait: even simpler & exact for closed trades:
    # M2M equity(i) = initial + realized_cum(i) + sum_sym( qty_buy(i)*close - cost_buy(i) + cost_sell(i) - qty_sell(i)*close )
    #                 - entry_fees_paid_open(i) - (notional_slip/etc already inside entry_px_fill!)
    # Notice: qty * (close - entry_px_fill) for BUY and qty * (entry_px_fill - close) for SELL!
    d_realized = np.zeros(n + 1, dtype=np.float64)
    d_legs = np.zeros(n + 1, dtype=np.int32)
    d_margin = np.zeros(n + 1, dtype=np.float64)
    d_fee_open = np.zeros(n + 1, dtype=np.float64)

    sym_qty: dict[str, np.ndarray] = {}
    sym_cost: dict[str, np.ndarray] = {}
    for sym in t["symbol"].unique():
        sym_qty[sym] = np.zeros(n + 1, dtype=np.float64)
        sym_cost[sym] = np.zeros(n + 1, dtype=np.float64)

    entry_idx = t["entry_idx"].to_numpy(dtype=np.int64)
    exit_idx = t["exit_idx"].to_numpy(dtype=np.int64)
    qty_arr = t["qty"].to_numpy(dtype=np.float64)
    epx_arr = t["entry_px_fill"].to_numpy(dtype=np.float64)
    pnl_arr = t["pnl_own_entry"].to_numpy(dtype=np.float64)
    margin_arr = t["margin"].to_numpy(dtype=np.float64)
    is_buy_arr = t["side"].eq("BUY").to_numpy()
    sym_arr = t["symbol"].to_numpy()
    notional_arr = t["notional"].to_numpy(dtype=np.float64)
    maker_arr = t["is_maker"].to_numpy(dtype=bool) if "is_maker" in t.columns else np.zeros(len(t), dtype=bool)
    e_fee_arr = notional_arr * np.where(maker_arr, 0.0002, 0.0005)

    for k in range(len(t)):
        ei = int(entry_idx[k])
        xi = int(exit_idx[k])
        if ei < 0 or xi < 0 or ei >= n or xi >= n:
            continue
        sgn = 1.0 if is_buy_arr[k] else -1.0
        sq = sgn * qty_arr[k]
        sc = sq * epx_arr[k]
        sym = str(sym_arr[k])
        # Open during [ei, xi)
        if xi > ei:
            sym_qty[sym][ei] += sq
            sym_qty[sym][xi] -= sq
            sym_cost[sym][ei] += sc
            sym_cost[sym][xi] -= sc
            d_legs[ei] += 1
            d_legs[xi] -= 1
            d_margin[ei] += margin_arr[k]
            d_margin[xi] -= margin_arr[k]
            d_fee_open[ei] += e_fee_arr[k]
            d_fee_open[xi] -= e_fee_arr[k]
        d_realized[xi] += pnl_arr[k]

    # Restrict scan to [min_ei, max_xi] for speed
    lo_i = max(0, int(entry_idx.min()))
    hi_i = min(n - 1, int(exit_idx.max()))
    realized = np.cumsum(d_realized)[lo_i : hi_i + 1]
    legs = np.cumsum(d_legs)[lo_i : hi_i + 1]
    margin = np.cumsum(d_margin)[lo_i : hi_i + 1]
    fee_open = np.cumsum(d_fee_open)[lo_i : hi_i + 1]
    unreal = np.zeros(hi_i - lo_i + 1, dtype=np.float64)
    for sym, dq in sym_qty.items():
        q_cum = np.cumsum(dq)[lo_i : hi_i + 1]
        c_cum = np.cumsum(sym_cost[sym])[lo_i : hi_i + 1]
        cl = m1_by_sym[sym].closes[lo_i : hi_i + 1]
        unreal += q_cum * cl - c_cum

    eq = initial_equity + realized + unreal - fee_open
    if sample_step_m1 > 1:
        eq = eq[::sample_step_m1]
    peak = np.maximum.accumulate(np.maximum(eq, initial_equity))
    m2m_dd = float(np.max(peak - eq)) if len(eq) else 0.0
    return m2m_dd, int(np.max(legs)) if len(legs) else 0, float(np.max(margin)) if len(margin) else 0.0


def evaluate_trades_split(
    trades: pd.DataFrame,
    m1_by_sym: dict[str, M1Arrays] | None = None,
    *,
    include_hold: bool = False,
    compute_m2m: bool = True,
    m2m_step: int = 1,
) -> dict[str, Any]:
    """Compute DEV / VAL / (optional HOLD) / FULL metrics for a trade ledger."""
    if trades is None or trades.empty:
        empty = _closed_metrics(pd.DataFrame())
        res = {"dev": empty, "val": empty, "dev_val": empty, "full": empty}
        if include_hold:
            res["hold"] = empty
        return res

    ems = trades["entry_time_ms"].to_numpy(dtype=np.int64)
    dev_t = trades.loc[(ems >= DEV_START_MS) & (ems < VAL_START_MS)]
    val_t = trades.loc[(ems >= VAL_START_MS) & (ems < HOLD_START_MS)]
    dv_t = trades.loc[(ems >= DEV_START_MS) & (ems < HOLD_START_MS)]
    out: dict[str, Any] = {
        "dev": _closed_metrics(dev_t),
        "val": _closed_metrics(val_t),
        "dev_val": _closed_metrics(dv_t),
    }
    if compute_m2m and m1_by_sym is not None:
        m2m_dv, peak_l, peak_m = compute_exact_m2m_dd(dv_t, m1_by_sym, sample_step_m1=m2m_step)
        out["dev_val"]["m2m_dd"] = m2m_dv
        out["dev_val"]["peak_concurrent_legs"] = peak_l
        out["dev_val"]["peak_margin"] = peak_m
    if include_hold:
        hold_t = trades.loc[(ems >= HOLD_START_MS) & (ems < FULL_END_MS)]
        out["hold"] = _closed_metrics(hold_t)
        out["full"] = _closed_metrics(trades)
        if compute_m2m and m1_by_sym is not None:
            m2m_full, peak_l, peak_m = compute_exact_m2m_dd(trades, m1_by_sym, sample_step_m1=m2m_step)
            out["full"]["m2m_dd"] = m2m_full
            out["full"]["peak_concurrent_legs"] = peak_l
            out["full"]["peak_margin"] = peak_m
            m2m_h, _, _ = compute_exact_m2m_dd(hold_t, m1_by_sym, sample_step_m1=m2m_step)
            out["hold"]["m2m_dd"] = m2m_h
    return out


# ---------------------------------------------------------------------------
# Independence metrics & causality truncation verifier
# ---------------------------------------------------------------------------
def daily_pnl_series(trades: pd.DataFrame, start_ms: int, end_ms: int) -> pd.Series:
    start_day = pd.to_datetime(start_ms, unit="ms", utc=True).normalize()
    end_day = pd.to_datetime(end_ms, unit="ms", utc=True).normalize()
    idx = pd.date_range(start_day, end_day - pd.Timedelta(days=1), freq="D", tz="UTC")
    if trades is None or trades.empty:
        return pd.Series(0.0, index=idx)
    exit_day = pd.to_datetime(trades["exit_time_ms"], unit="ms", utc=True).dt.normalize()
    s = trades.groupby(exit_day)["pnl_own_entry"].sum()
    return s.reindex(idx, fill_value=0.0)


def signed_position_overlap(a: pd.DataFrame, b: pd.DataFrame) -> float:
    if a is None or a.empty or b is None or b.empty:
        return 0.0
    events: list[tuple[int, int, int, int]] = []
    for label, df in ((0, a), (1, b)):
        e = df["entry_time_ms"].to_numpy(dtype=np.int64)
        x = df["exit_time_ms"].to_numpy(dtype=np.int64)
        s = np.where(df["side"].eq("BUY").to_numpy(), 1, -1)
        for k in range(len(df)):
            if x[k] > e[k]:
                events.append((int(e[k]), 1, label, int(s[k])))
                events.append((int(x[k]), 0, label, int(s[k])))
    if not events:
        return 0.0
    events.sort(key=lambda t: (t[0], t[1]))
    cnt_pos = [0, 0]
    cnt_neg = [0, 0]
    union_ms = 0
    same_ms = 0
    prev = events[0][0]
    for ts, kind, label, sign in events:
        dt = ts - prev
        if dt > 0:
            a_on = (cnt_pos[0] + cnt_neg[0]) > 0
            b_on = (cnt_pos[1] + cnt_neg[1]) > 0
            if a_on or b_on:
                union_ms += dt
                a_dir = 1 if cnt_pos[0] > cnt_neg[0] else (-1 if cnt_neg[0] > cnt_pos[0] else 0)
                b_dir = 1 if cnt_pos[1] > cnt_neg[1] else (-1 if cnt_neg[1] > cnt_pos[1] else 0)
                if a_on and b_on and a_dir != 0 and a_dir == b_dir:
                    same_ms += dt
        delta = 1 if kind == 1 else -1
        if sign > 0:
            cnt_pos[label] += delta
        else:
            cnt_neg[label] += delta
        prev = ts
    return float(same_ms / union_ms) if union_ms > 0 else 0.0


def loss_day_jaccard(sa: pd.Series, sb: pd.Series) -> float:
    la = set(sa.index[sa < 0])
    lb = set(sb.index[sb < 0])
    union = len(la | lb)
    return float(len(la & lb) / union) if union > 0 else 0.0


def compute_independence_vs_baseline(
    cand_trades: pd.DataFrame,
    base_trades: pd.DataFrame,
    *,
    start_ms: int = DEV_START_MS,
    end_ms: int = HOLD_START_MS,
) -> dict[str, Any]:
    """Compare candidate trade stream against every baseline strategy and aggregate portfolio."""
    sub_cand = cand_trades.loc[
        (cand_trades["entry_time_ms"] >= start_ms) & (cand_trades["entry_time_ms"] < end_ms)
    ] if cand_trades is not None and not cand_trades.empty else pd.DataFrame()
    sub_base = base_trades.loc[
        (base_trades["entry_time_ms"] >= start_ms) & (base_trades["entry_time_ms"] < end_ms)
    ]
    sc = daily_pnl_series(sub_cand, start_ms, end_ms)
    sb_all = daily_pnl_series(sub_base, start_ms, end_ms)
    corr_all = float(sc.corr(sb_all)) if (sc.nunique() > 1 and sb_all.nunique() > 1) else 0.0
    if not np.isfinite(corr_all):
        corr_all = 0.0

    max_corr = 0.0
    max_corr_key = ""
    max_ov = 0.0
    max_ov_key = ""
    max_lj = 0.0
    max_lj_key = ""
    for skey, grp in sub_base.groupby("strategy_key", sort=False):
        sg = daily_pnl_series(grp, start_ms, end_ms)
        c = float(sc.corr(sg)) if (sc.nunique() > 1 and sg.nunique() > 1) else 0.0
        if not np.isfinite(c):
            c = 0.0
        if c > max_corr:
            max_corr = c
            max_corr_key = str(skey)
        ov = signed_position_overlap(sub_cand, grp)
        if ov > max_ov:
            max_ov = ov
            max_ov_key = str(skey)
        lj = loss_day_jaccard(sc, sg)
        if lj > max_lj:
            max_lj = lj
            max_lj_key = str(skey)

    return {
        "corr_vs_portfolio": corr_all,
        "max_corr_vs_existing": max_corr,
        "max_corr_key": max_corr_key,
        "max_overlap_vs_existing": max_ov,
        "max_overlap_key": max_ov_key,
        "max_loss_jaccard_vs_existing": max_lj,
        "max_loss_jaccard_key": max_lj_key,
    }


def verify_causality(
    signal_fn: Callable[[pd.DataFrame], pd.DataFrame],
    m15_df: pd.DataFrame,
    cutoff_timestamps: list[str] | None = None,
) -> tuple[bool, str]:
    """Assert that signals <= cutoff generated on truncated m15_df match full-history signals 100%."""
    if cutoff_timestamps is None:
        cutoff_timestamps = ["2024-06-15T00:00:00Z", "2025-03-01T00:00:00Z", "2026-01-15T00:00:00Z"]
    full = signal_fn(m15_df)
    if full is None:
        full = pd.DataFrame()
    cols = [c for c in ("symbol", "side", "signal_close_ms") if c in full.columns]
    for ts_str in cutoff_timestamps:
        cut_ts = pd.Timestamp(ts_str)
        cut_ms = int(cut_ts.timestamp() * 1000)
        # Keep only M15 bars whose close_ms < cut_ms (open_time + 15m <= cut_ts)
        trunc_df = m15_df.loc[m15_df.index < cut_ts].copy()
        if trunc_df.empty:
            continue
        trunc = signal_fn(trunc_df)
        if trunc is None:
            trunc = pd.DataFrame()
        f_sub = full.loc[full["signal_close_ms"] < cut_ms, cols].sort_values(cols).reset_index(drop=True) if not full.empty else pd.DataFrame(columns=cols)
        t_sub = trunc.loc[trunc["signal_close_ms"] < cut_ms, cols].sort_values(cols).reset_index(drop=True) if not trunc.empty else pd.DataFrame(columns=cols)
        if len(f_sub) != len(t_sub) or not f_sub.equals(t_sub):
            return False, f"CAUSALITY_FAIL at {ts_str}: full={len(f_sub)} vs trunc={len(t_sub)}"
    return True, "PASS"


if __name__ == "__main__":
    build_cache()
    print("Cache ready.")
