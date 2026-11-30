"""Causal Hybrid Strategy Engine for V3 ICT Hybrid Lab 1 (Branch A & Branch B)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from autotrade_v3.engine.signal_engine import Signal
from autotrade_v3.strategy_core.api import ExitPolicy
from .ict_core import StrategyLabConfig

HYBRID_STRATEGIES: list[tuple[int, str]] = [
    (1, "HY01_LIQUIDITY_RSI_DIVERGENCE"),
    (2, "HY02_LIQUIDITY_CCI_VWAP"),
    (3, "HY03_MSS_MACD_MOMENTUM"),
    (4, "HY04_FVG_EMA_VOLUME"),
    (5, "HY05_ORDER_BLOCK_MFI"),
    (6, "HY06_BREAKER_MACD"),
    (7, "HY07_PO3_BOLLINGER_SQUEEZE"),
    (8, "HY08_PO3_ADX_REGIME"),
    (9, "HY09_PO3_RELATIVE_VOLUME"),
    (10, "HY10_OTE_EMA_RSI"),
    (11, "HY11_SMT_RSI_DIVERGENCE"),
    (12, "HY12_HTF_SWEEP_CCI_ATR"),
]


@dataclass
class HybridSetup:
    setup_id: str
    strategy: str
    symbol: str
    side: Literal["BUY", "SELL"]
    feature_timestamp: int
    confirmation_timestamp: int
    signal_id: str
    entry_reference: float
    invalidation_level: float
    target_reference: float
    atr_at_signal: float
    reason_code: str
    regime: str = "UNKNOWN"
    volatility_regime: str = "UNKNOWN"
    # Optional metadata for Branch B / PO3
    accum_metrics: dict[str, float] | None = None
    dist_metrics: dict[str, float] | None = None


def hy_combo_id(strat_num: int, symbol: str) -> int:
    return 42000 + strat_num * 2 - 1 + (0 if symbol == "BTC-USDT" else 1)


def hy_combo_name(strat_code: str, symbol: str) -> str:
    return f"{strat_code}_{symbol.split('-')[0]}"


def generate_hybrid_setups(
    symbol: str,
    feat_bundle: dict[str, dict[str, Any]],
    cfg: StrategyLabConfig = StrategyLabConfig(),
    ablation_mode: Literal["HYBRID", "IND_ONLY"] = "HYBRID",
) -> list[HybridSetup]:
    """Generate Branch A (HY01..HY12) setups on closed M15 bars."""
    m15 = feat_bundle[symbol]["m15"]
    htf = feat_bundle[symbol]["htf"]
    n = len(m15)
    if n < 210:
        return []

    cms = m15["close_ms"].to_numpy(np.int64)
    op = m15["open"].to_numpy(float)
    hi = m15["high"].to_numpy(float)
    lo = m15["low"].to_numpy(float)
    cl = m15["close"].to_numpy(float)
    atr = m15["atr"].to_numpy(float)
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
    sweep_buy = m15["sweep_buy_side"].to_numpy(bool)
    sweep_sell = m15["sweep_sell_side"].to_numpy(bool)
    acc_hi = m15["acc_hi"].to_numpy(float)
    acc_lo = m15["acc_lo"].to_numpy(float)
    atr_pct = m15["atr_pct"].to_numpy(float)

    # Indicators
    rsi = m15["rsi14"].to_numpy(float)
    cci = m15["cci20"].to_numpy(float)
    macd_h = m15["macd_hist"].to_numpy(float)
    mfi = m15["mfi14"].to_numpy(float)
    rvol = m15["rvol20"].to_numpy(float)
    vwap = m15["vwap96"].to_numpy(float)
    bb_w = m15["bb_width"].to_numpy(float)
    bbw_pct = m15["bbw_pct"].to_numpy(float)
    adx = m15["adx14"].to_numpy(float)
    pdi = m15["plus_di14"].to_numpy(float)
    mdi = m15["minus_di14"].to_numpy(float)
    h1_ema_tr = m15["h1_ema_trend"].to_numpy(float)

    h1_sh, h1_sl = htf["h1_swing_hi"], htf["h1_swing_lo"]
    h4_sh, h4_sl = htf["h4_swing_hi"], htf["h4_swing_lo"]
    pdh, pdl = htf["pdh"], htf["pdl"]
    h1_eff = htf["h1_eff"]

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

    setups: list[HybridSetup] = []
    seen_keys: set[tuple[str, str, int]] = set()

    def add_setup(
        strat: str,
        side: Literal["BUY", "SELL"],
        feat_i: int,
        conf_i: int,
        inv_lvl: float,
        tgt_ref: float,
        reason: str,
    ) -> None:
        if not np.isfinite(atr[conf_i]) or atr[conf_i] <= 0:
            return
        k = (strat, side, int(cms[conf_i]))
        if k in seen_keys:
            return
        seen_keys.add(k)
        reg = "TRENDING" if (np.isfinite(h1_eff[conf_i]) and h1_eff[conf_i] >= 0.30) else "RANGING"
        vol = "HIGH" if (np.isfinite(atr_pct[conf_i]) and atr_pct[conf_i] >= 0.006) else "LOW"
        cname = hy_combo_name(strat, symbol)
        sid = f"{strat}_{symbol}_{side}_{int(cms[feat_i])}_{int(cms[conf_i])}"
        sig_id = f"SIG_{symbol.replace('-', '')}_{cname}_M15_{side}_{int(cms[conf_i])}"
        setups.append(
            HybridSetup(
                setup_id=sid, strategy=strat, symbol=symbol, side=side,
                feature_timestamp=int(cms[feat_i]), confirmation_timestamp=int(cms[conf_i]),
                signal_id=sig_id, entry_reference=float(cl[conf_i]),
                invalidation_level=float(inv_lvl),
                target_reference=float(tgt_ref) if np.isfinite(tgt_ref) else float("nan"),
                atr_at_signal=float(atr[conf_i]), reason_code=reason,
                regime=reg, volatility_regime=vol,
            )
        )

    # Track last 2 confirmed swings + RSI at pivot confirmation for divergence
    prev_sl_val, cur_sl_val = np.nan, np.nan
    prev_sl_rsi, cur_sl_rsi = np.nan, np.nan
    prev_sh_val, cur_sh_val = np.nan, np.nan
    prev_sh_rsi, cur_sh_rsi = np.nan, np.nan

    active_bull_fvgs: list[dict[str, Any]] = []
    active_bear_fvgs: list[dict[str, Any]] = []
    active_bull_obs: list[dict[str, Any]] = []
    active_bear_obs: list[dict[str, Any]] = []
    failed_bull_obs: list[dict[str, Any]] = []
    failed_bear_obs: list[dict[str, Any]] = []
    active_bull_brk: list[dict[str, Any]] = []
    active_bear_brk: list[dict[str, Any]] = []

    po3_bb_bull: dict[str, Any] | None = None
    po3_bb_bear: dict[str, Any] | None = None
    po3_adx_bull: dict[str, Any] | None = None
    po3_adx_bear: dict[str, Any] | None = None
    po3_rv_bull: dict[str, Any] | None = None
    po3_rv_bear: dict[str, Any] | None = None

    ote_bull: dict[str, Any] | None = None
    ote_bear: dict[str, Any] | None = None
    smt_last_bull = -100
    smt_last_bear = -100

    for i in range(50, n):
        a = atr[i]
        if not np.isfinite(a) or a <= 0:
            continue

        # Update confirmed swing RSI trackers
        if np.isfinite(conf_lo[i]) and np.isfinite(rsi[i - cfg.pivot_right]):
            prev_sl_val, cur_sl_val = cur_sl_val, float(conf_lo[i])
            prev_sl_rsi, cur_sl_rsi = cur_sl_rsi, float(rsi[i - cfg.pivot_right])
        if np.isfinite(conf_hi[i]) and np.isfinite(rsi[i - cfg.pivot_right]):
            prev_sh_val, cur_sh_val = cur_sh_val, float(conf_hi[i])
            prev_sh_rsi, cur_sh_rsi = cur_sh_rsi, float(rsi[i - cfg.pivot_right])

        bull_rsi_div = np.isfinite(prev_sl_val) and np.isfinite(cur_sl_val) and cur_sl_val < prev_sl_val and cur_sl_rsi > prev_sl_rsi
        bear_rsi_div = np.isfinite(prev_sh_val) and np.isfinite(cur_sh_val) and cur_sh_val > prev_sh_val and cur_sh_rsi < prev_sh_rsi

        if ablation_mode == "IND_ONLY":
            # Indicator-only baselines (pure indicator rules with ATR SL)
            if np.isfinite(rsi[i]) and bull_rsi_div and cl[i] > op[i]:
                add_setup("HY01_LIQUIDITY_RSI_DIVERGENCE", "BUY", i, i, lo[i], buy_liq[i], "IND_ONLY_RSI_DIV")
            if np.isfinite(rsi[i]) and bear_rsi_div and cl[i] < op[i]:
                add_setup("HY01_LIQUIDITY_RSI_DIVERGENCE", "SELL", i, i, hi[i], sell_liq[i], "IND_ONLY_RSI_DIV")

            if np.isfinite(cci[i]) and np.isfinite(vwap[i]):
                if cci[i] > -100 and np.nanmin(cci[i - 3 : i]) <= -100 and cl[i] < vwap[i] and cl[i] > op[i]:
                    add_setup("HY02_LIQUIDITY_CCI_VWAP", "BUY", i, i, lo[i], buy_liq[i], "IND_ONLY_CCI_VWAP")
                if cci[i] < 100 and np.nanmax(cci[i - 3 : i]) >= 100 and cl[i] > vwap[i] and cl[i] < op[i]:
                    add_setup("HY02_LIQUIDITY_CCI_VWAP", "SELL", i, i, hi[i], sell_liq[i], "IND_ONLY_CCI_VWAP")

            if np.isfinite(macd_h[i]) and np.isfinite(macd_h[i - 1]):
                if macd_h[i] > 0 and macd_h[i - 1] <= 0:
                    add_setup("HY03_MSS_MACD_MOMENTUM", "BUY", i, i, lo[i], buy_liq[i], "IND_ONLY_MACD_CROSS")
                if macd_h[i] < 0 and macd_h[i - 1] >= 0:
                    add_setup("HY03_MSS_MACD_MOMENTUM", "SELL", i, i, hi[i], sell_liq[i], "IND_ONLY_MACD_CROSS")
            continue

        # ------------------------------------------------------------------
        # HY01 — LIQUIDITY_RSI_DIVERGENCE
        # ------------------------------------------------------------------
        if sweep_sell[i] and bull_rsi_div and cl[i] > op[i]:
            add_setup("HY01_LIQUIDITY_RSI_DIVERGENCE", "BUY", i, i, lo[i], buy_liq[i], "SWEEP_RSI_DIV_BULL")
        if sweep_buy[i] and bear_rsi_div and cl[i] < op[i]:
            add_setup("HY01_LIQUIDITY_RSI_DIVERGENCE", "SELL", i, i, hi[i], sell_liq[i], "SWEEP_RSI_DIV_BEAR")

        # ------------------------------------------------------------------
        # HY02 — LIQUIDITY_CCI_VWAP
        # ------------------------------------------------------------------
        if np.isfinite(cci[i]) and np.isfinite(vwap[i]):
            if sweep_sell[i] and cci[i] > -100 and np.nanmin(cci[i - 3 : i]) <= -100 and cl[i] < vwap[i] and cl[i] > op[i]:
                add_setup("HY02_LIQUIDITY_CCI_VWAP", "BUY", i, i, lo[i], vwap[i], "SWEEP_CCI_VWAP_BULL")
            if sweep_buy[i] and cci[i] < 100 and np.nanmax(cci[i - 3 : i]) >= 100 and cl[i] > vwap[i] and cl[i] < op[i]:
                add_setup("HY02_LIQUIDITY_CCI_VWAP", "SELL", i, i, hi[i], vwap[i], "SWEEP_CCI_VWAP_BEAR")

        # ------------------------------------------------------------------
        # HY03 — MSS_MACD_MOMENTUM
        # ------------------------------------------------------------------
        if np.isfinite(macd_h[i]) and np.isfinite(macd_h[i - 1]):
            if mss_bull[i] and macd_h[i] > 0 and macd_h[i] > macd_h[i - 1] and np.isfinite(last_sl[i]):
                add_setup("HY03_MSS_MACD_MOMENTUM", "BUY", i, i, last_sl[i], buy_liq[i], "MSS_MACD_ACCEL_BULL")
            if mss_bear[i] and macd_h[i] < 0 and macd_h[i] < macd_h[i - 1] and np.isfinite(last_sh[i]):
                add_setup("HY03_MSS_MACD_MOMENTUM", "SELL", i, i, last_sh[i], sell_liq[i], "MSS_MACD_ACCEL_BEAR")

        # ------------------------------------------------------------------
        # HY04 — FVG_EMA_VOLUME
        # ------------------------------------------------------------------
        new_ab = []
        for f in active_bull_fvgs:
            if i - f["formed_i"] > cfg.setup_expiry_bars or cl[i] < f["lo"] or lo[i] <= f["lo"]:
                continue
            if lo[i] <= f["hi"]:
                if not f["used"] and h1_ema_tr[i] > 0 and cl[i] > op[i]:
                    f["used"] = True
                    add_setup("HY04_FVG_EMA_VOLUME", "BUY", f["formed_i"], i, f["lo"], buy_liq[i], "FVG_H1_EMA_RVOL_BULL")
                f["used"] = True
            new_ab.append(f)
        active_bull_fvgs = new_ab

        new_ar = []
        for f in active_bear_fvgs:
            if i - f["formed_i"] > cfg.setup_expiry_bars or cl[i] > f["hi"] or hi[i] >= f["hi"]:
                continue
            if hi[i] >= f["lo"]:
                if not f["used"] and h1_ema_tr[i] < 0 and cl[i] < op[i]:
                    f["used"] = True
                    add_setup("HY04_FVG_EMA_VOLUME", "SELL", f["formed_i"], i, f["hi"], sell_liq[i], "FVG_H1_EMA_RVOL_BEAR")
                f["used"] = True
            new_ar.append(f)
        active_bear_fvgs = new_ar

        if lo[i] > hi[i - 2] and (lo[i] - hi[i - 2]) >= cfg.fvg_min_atr * a and disp_bull[i - 1] and np.isfinite(rvol[i - 1]) and rvol[i - 1] >= 1.20:
            active_bull_fvgs.append({"formed_i": i, "lo": float(hi[i - 2]), "hi": float(lo[i]), "used": False})
        if hi[i] < lo[i - 2] and (lo[i - 2] - hi[i]) >= cfg.fvg_min_atr * a and disp_bear[i - 1] and np.isfinite(rvol[i - 1]) and rvol[i - 1] >= 1.20:
            active_bear_fvgs.append({"formed_i": i, "lo": float(hi[i]), "hi": float(lo[i - 2]), "used": False})

        # ------------------------------------------------------------------
        # HY05 — ORDER_BLOCK_MFI & HY06 — BREAKER_MACD
        # ------------------------------------------------------------------
        new_bobs = []
        for ob in active_bull_obs:
            if i - ob["bos_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] < ob["lo"]:
                failed_bull_obs.append({**ob, "fail_i": i})
                continue
            if not ob["used"] and lo[i] <= ob["hi"] and cl[i] >= ob["lo"] and cl[i] > op[i] and np.isfinite(mfi[i]) and mfi[i] >= 50.0:
                ob["used"] = True
                add_setup("HY05_ORDER_BLOCK_MFI", "BUY", ob["bos_i"], i, ob["lo"], buy_liq[i], "OB_MFI50_BULL")
            new_bobs.append(ob)
        active_bull_obs = new_bobs

        new_robs = []
        for ob in active_bear_obs:
            if i - ob["bos_i"] > cfg.setup_expiry_bars:
                continue
            if cl[i] > ob["hi"]:
                failed_bear_obs.append({**ob, "fail_i": i})
                continue
            if not ob["used"] and hi[i] >= ob["lo"] and cl[i] <= ob["hi"] and cl[i] < op[i] and np.isfinite(mfi[i]) and mfi[i] <= 50.0:
                ob["used"] = True
                add_setup("HY05_ORDER_BLOCK_MFI", "SELL", ob["bos_i"], i, ob["hi"], sell_liq[i], "OB_MFI50_BEAR")
            new_robs.append(ob)
        active_bear_obs = new_robs

        if bos_bull[i] and disp_bull[i] and cl[i - 1] < op[i - 1]:
            active_bull_obs.append({"bos_i": i, "lo": float(lo[i - 1]), "hi": float(hi[i - 1]), "used": False})
        if bos_bear[i] and disp_bear[i] and cl[i - 1] > op[i - 1]:
            active_bear_obs.append({"bos_i": i, "lo": float(lo[i - 1]), "hi": float(hi[i - 1]), "used": False})

        rem_fb = []
        for fob in failed_bear_obs:
            if i - fob["fail_i"] > 4:
                continue
            if mss_bull[i] or disp_bull[i]:
                active_bull_brk.append({"formed_i": i, "lo": fob["lo"], "hi": fob["hi"], "used": False})
            else:
                rem_fb.append(fob)
        failed_bear_obs = rem_fb

        rem_fr = []
        for fob in failed_bull_obs:
            if i - fob["fail_i"] > 4:
                continue
            if mss_bear[i] or disp_bear[i]:
                active_bear_brk.append({"formed_i": i, "lo": fob["lo"], "hi": fob["hi"], "used": False})
            else:
                rem_fr.append(fob)
        failed_bull_obs = rem_fr

        new_bbrk = []
        for brk in active_bull_brk:
            if i - brk["formed_i"] > cfg.setup_expiry_bars or cl[i] < brk["lo"]:
                continue
            if not brk["used"] and i > brk["formed_i"] and lo[i] <= brk["hi"] and cl[i] >= brk["lo"] and cl[i] > op[i]:
                if np.isfinite(macd_h[i]) and np.isfinite(macd_h[i - 1]) and macd_h[i] > 0 and macd_h[i] > macd_h[i - 1]:
                    brk["used"] = True
                    add_setup("HY06_BREAKER_MACD", "BUY", brk["formed_i"], i, brk["lo"], buy_liq[i], "BREAKER_MACD_BULL")
            new_bbrk.append(brk)
        active_bull_brk = new_bbrk

        new_rbrk = []
        for brk in active_bear_brk:
            if i - brk["formed_i"] > cfg.setup_expiry_bars or cl[i] > brk["hi"]:
                continue
            if not brk["used"] and i > brk["formed_i"] and hi[i] >= brk["lo"] and cl[i] <= brk["hi"] and cl[i] < op[i]:
                if np.isfinite(macd_h[i]) and np.isfinite(macd_h[i - 1]) and macd_h[i] < 0 and macd_h[i] < macd_h[i - 1]:
                    brk["used"] = True
                    add_setup("HY06_BREAKER_MACD", "SELL", brk["formed_i"], i, brk["hi"], sell_liq[i], "BREAKER_MACD_BEAR")
            new_rbrk.append(brk)
        active_bear_brk = new_rbrk

        # ------------------------------------------------------------------
        # HY07 — PO3_BOLLINGER_SQUEEZE
        # ------------------------------------------------------------------
        if po3_bb_bull is not None:
            if i - po3_bb_bull["manip_i"] > 8 or cl[i] < po3_bb_bull["manip_lo"]:
                po3_bb_bull = None
            elif disp_bull[i] and (cl[i] > po3_bb_bull["acc_hi"] or mss_bull[i]) and bb_w[i] > bb_w[i - 1]:
                add_setup("HY07_PO3_BOLLINGER_SQUEEZE", "BUY", po3_bb_bull["manip_i"], i, po3_bb_bull["manip_lo"], buy_liq[i], "PO3_BB_SQUEEZE_BULL")
                po3_bb_bull = None
        if po3_bb_bull is None and np.isfinite(bbw_pct[i]) and bbw_pct[i] <= 0.35 and lo[i] < acc_lo[i] and cl[i] > acc_lo[i]:
            po3_bb_bull = {"manip_i": i, "manip_lo": float(lo[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        if po3_bb_bear is not None:
            if i - po3_bb_bear["manip_i"] > 8 or cl[i] > po3_bb_bear["manip_hi"]:
                po3_bb_bear = None
            elif disp_bear[i] and (cl[i] < po3_bb_bear["acc_lo"] or mss_bear[i]) and bb_w[i] > bb_w[i - 1]:
                add_setup("HY07_PO3_BOLLINGER_SQUEEZE", "SELL", po3_bb_bear["manip_i"], i, po3_bb_bear["manip_hi"], sell_liq[i], "PO3_BB_SQUEEZE_BEAR")
                po3_bb_bear = None
        if po3_bb_bear is None and np.isfinite(bbw_pct[i]) and bbw_pct[i] <= 0.35 and hi[i] > acc_hi[i] and cl[i] < acc_hi[i]:
            po3_bb_bear = {"manip_i": i, "manip_hi": float(hi[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        # ------------------------------------------------------------------
        # HY08 — PO3_ADX_REGIME
        # ------------------------------------------------------------------
        if po3_adx_bull is not None:
            if i - po3_adx_bull["manip_i"] > 8 or cl[i] < po3_adx_bull["manip_lo"]:
                po3_adx_bull = None
            elif disp_bull[i] and (cl[i] > po3_adx_bull["acc_hi"] or mss_bull[i]) and pdi[i] > mdi[i] and adx[i] > adx[i - 1]:
                add_setup("HY08_PO3_ADX_REGIME", "BUY", po3_adx_bull["manip_i"], i, po3_adx_bull["manip_lo"], buy_liq[i], "PO3_ADX_DMI_BULL")
                po3_adx_bull = None
        if po3_adx_bull is None and np.isfinite(adx[i]) and adx[i] <= 25.0 and lo[i] < acc_lo[i] and cl[i] > acc_lo[i]:
            po3_adx_bull = {"manip_i": i, "manip_lo": float(lo[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        if po3_adx_bear is not None:
            if i - po3_adx_bear["manip_i"] > 8 or cl[i] > po3_adx_bear["manip_hi"]:
                po3_adx_bear = None
            elif disp_bear[i] and (cl[i] < po3_adx_bear["acc_lo"] or mss_bear[i]) and mdi[i] > pdi[i] and adx[i] > adx[i - 1]:
                add_setup("HY08_PO3_ADX_REGIME", "SELL", po3_adx_bear["manip_i"], i, po3_adx_bear["manip_hi"], sell_liq[i], "PO3_ADX_DMI_BEAR")
                po3_adx_bear = None
        if po3_adx_bear is None and np.isfinite(adx[i]) and adx[i] <= 25.0 and hi[i] > acc_hi[i] and cl[i] < acc_hi[i]:
            po3_adx_bear = {"manip_i": i, "manip_hi": float(hi[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        # ------------------------------------------------------------------
        # HY09 — PO3_RELATIVE_VOLUME
        # ------------------------------------------------------------------
        if po3_rv_bull is not None:
            if i - po3_rv_bull["manip_i"] > 8 or cl[i] < po3_rv_bull["manip_lo"]:
                po3_rv_bull = None
            elif disp_bull[i] and (cl[i] > po3_rv_bull["acc_hi"] or mss_bull[i]) and np.isfinite(rvol[i]) and rvol[i] >= 1.20:
                add_setup("HY09_PO3_RELATIVE_VOLUME", "BUY", po3_rv_bull["manip_i"], i, po3_rv_bull["manip_lo"], buy_liq[i], "PO3_RVOL_BULL")
                po3_rv_bull = None
        if po3_rv_bull is None and np.nanmean(rvol[i - 16 : i]) <= 1.05 and lo[i] < acc_lo[i] and cl[i] > acc_lo[i]:
            po3_rv_bull = {"manip_i": i, "manip_lo": float(lo[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        if po3_rv_bear is not None:
            if i - po3_rv_bear["manip_i"] > 8 or cl[i] > po3_rv_bear["manip_hi"]:
                po3_rv_bear = None
            elif disp_bear[i] and (cl[i] < po3_rv_bear["acc_lo"] or mss_bear[i]) and np.isfinite(rvol[i]) and rvol[i] >= 1.20:
                add_setup("HY09_PO3_RELATIVE_VOLUME", "SELL", po3_rv_bear["manip_i"], i, po3_rv_bear["manip_hi"], sell_liq[i], "PO3_RVOL_BEAR")
                po3_rv_bear = None
        if po3_rv_bear is None and np.nanmean(rvol[i - 16 : i]) <= 1.05 and hi[i] > acc_hi[i] and cl[i] < acc_hi[i]:
            po3_rv_bear = {"manip_i": i, "manip_hi": float(hi[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        # ------------------------------------------------------------------
        # HY10 — OTE_EMA_RSI
        # ------------------------------------------------------------------
        if ote_bull is not None:
            if i - ote_bull["anchor_i"] > cfg.setup_expiry_bars or cl[i] < ote_bull["lo"]:
                ote_bull = None
            elif lo[i] <= ote_bull["ote_hi"] and cl[i] >= ote_bull["ote_lo"] and cl[i] > op[i] and h1_ema_tr[i] > 0 and rsi[i] >= 40.0 and rsi[i] > rsi[i - 1]:
                add_setup("HY10_OTE_EMA_RSI", "BUY", ote_bull["anchor_i"], i, ote_bull["lo"], ote_bull["hi"], "OTE_EMA_RSI_BULL")
                ote_bull = None
        if np.isfinite(conf_hi[i]) and s_dir[i] > 0 and np.isfinite(last_sl[i]) and conf_hi[i] > last_sl[i]:
            rng_imp = float(conf_hi[i] - last_sl[i])
            if rng_imp >= 1.5 * a:
                ote_bull = {"anchor_i": i, "lo": float(last_sl[i]), "hi": float(conf_hi[i]), "ote_hi": float(conf_hi[i] - 0.62 * rng_imp), "ote_lo": float(conf_hi[i] - 0.79 * rng_imp)}

        if ote_bear is not None:
            if i - ote_bear["anchor_i"] > cfg.setup_expiry_bars or cl[i] > ote_bear["hi"]:
                ote_bear = None
            elif hi[i] >= ote_bear["ote_lo"] and cl[i] <= ote_bear["ote_hi"] and cl[i] < op[i] and h1_ema_tr[i] < 0 and rsi[i] <= 60.0 and rsi[i] < rsi[i - 1]:
                add_setup("HY10_OTE_EMA_RSI", "SELL", ote_bear["anchor_i"], i, ote_bear["hi"], ote_bear["lo"], "OTE_EMA_RSI_BEAR")
                ote_bear = None
        if np.isfinite(conf_lo[i]) and s_dir[i] < 0 and np.isfinite(last_sh[i]) and conf_lo[i] < last_sh[i]:
            rng_imp = float(last_sh[i] - conf_lo[i])
            if rng_imp >= 1.5 * a:
                ote_bear = {"anchor_i": i, "lo": float(conf_lo[i]), "hi": float(last_sh[i]), "ote_lo": float(conf_lo[i] + 0.62 * rng_imp), "ote_hi": float(conf_lo[i] + 0.79 * rng_imp)}

        # ------------------------------------------------------------------
        # HY11 — SMT_RSI_DIVERGENCE
        # ------------------------------------------------------------------
        if has_peer and int(cms[i]) in p_map:
            pi = p_map[int(cms[i])]
            w = cfg.smt_window_bars
            if pi >= w and (i - smt_last_bull) > w and (mss_bull[i] or (disp_bull[i] and cl[i] > op[i])) and bull_rsi_div:
                if bool(np.any(sweep_sell[i - w + 1 : i + 1])) != bool(np.any(p_sweep_sell[pi - w + 1 : pi + 1])):
                    inv = float(np.min(lo[i - w + 1 : i + 1]))
                    add_setup("HY11_SMT_RSI_DIVERGENCE", "BUY", i, i, inv, buy_liq[i], "SMT_RSI_DIV_BULL")
                    smt_last_bull = i
            if pi >= w and (i - smt_last_bear) > w and (mss_bear[i] or (disp_bear[i] and cl[i] < op[i])) and bear_rsi_div:
                if bool(np.any(sweep_buy[i - w + 1 : i + 1])) != bool(np.any(p_sweep_buy[pi - w + 1 : pi + 1])):
                    inv = float(np.max(hi[i - w + 1 : i + 1]))
                    add_setup("HY11_SMT_RSI_DIVERGENCE", "SELL", i, i, inv, sell_liq[i], "SMT_RSI_DIV_BEAR")
                    smt_last_bear = i

        # ------------------------------------------------------------------
        # HY12 — HTF_SWEEP_CCI_ATR
        # ------------------------------------------------------------------
        if np.isfinite(cci[i]):
            for rtype, rval in (("PDL", pdl[i]), ("H4_SWING", h4_sl[i]), ("H1_SWING", h1_sl[i])):
                if np.isfinite(rval) and lo[i] < rval and cl[i] > rval and (rval - lo[i]) >= 0.20 * a:
                    if cci[i] > -100 and np.nanmin(cci[i - 3 : i + 1]) <= -100 and (mss_bull[i] or disp_bull[i]):
                        add_setup("HY12_HTF_SWEEP_CCI_ATR", "BUY", i, i, lo[i], buy_liq[i], f"HTF_{rtype}_CCI_BULL")
                    break
            for rtype, rval in (("PDH", pdh[i]), ("H4_SWING", h4_sh[i]), ("H1_SWING", h1_sh[i])):
                if np.isfinite(rval) and hi[i] > rval and cl[i] < rval and (hi[i] - rval) >= 0.20 * a:
                    if cci[i] < 100 and np.nanmax(cci[i - 3 : i + 1]) >= 100 and (mss_bear[i] or disp_bear[i]):
                        add_setup("HY12_HTF_SWEEP_CCI_ATR", "SELL", i, i, hi[i], sell_liq[i], f"HTF_{rtype}_CCI_BEAR")
                    break

    return setups


def generate_ict07_accum_model(
    symbol: str,
    feat_bundle: dict[str, dict[str, Any]],
    accum_model: str,
    cfg: StrategyLabConfig = StrategyLabConfig(),
) -> list[HybridSetup]:
    """Branch B: ICT07 PO3 with Accumulation Replacement Models A0..A5."""
    m15 = feat_bundle[symbol]["m15"]
    htf = feat_bundle[symbol]["htf"]
    n = len(m15)
    if n < 210:
        return []

    cms = m15["close_ms"].to_numpy(np.int64)
    hi = m15["high"].to_numpy(float)
    lo = m15["low"].to_numpy(float)
    cl = m15["close"].to_numpy(float)
    atr = m15["atr"].to_numpy(float)
    disp_bull = m15["disp_bull"].to_numpy(bool)
    disp_bear = m15["disp_bear"].to_numpy(bool)
    mss_bull = m15["mss_bull"].to_numpy(bool)
    mss_bear = m15["mss_bear"].to_numpy(bool)
    acc_hi = m15["acc_hi"].to_numpy(float)
    acc_lo = m15["acc_lo"].to_numpy(float)
    acc_w_atr = m15["acc_width_atr"].to_numpy(float)
    buy_liq = m15["buy_liquidity"].to_numpy(float)
    sell_liq = m15["sell_liquidity"].to_numpy(float)
    atr_pct = m15["atr_pct"].to_numpy(float)
    h1_eff = htf["h1_eff"]

    bbw_pct = m15["bbw_pct"].to_numpy(float)
    bb_kc = m15["bb_kc_squeeze"].to_numpy(bool)
    adx = m15["adx14"].to_numpy(float)
    chop = m15["chop14"].to_numpy(float)
    er20 = m15["er20"].to_numpy(float)
    dc_pct = m15["dc_width_pct"].to_numpy(float)

    setups: list[HybridSetup] = []
    po3_bull: dict[str, Any] | None = None
    po3_bear: dict[str, Any] | None = None

    def accum_ok(idx: int) -> bool:
        if accum_model == "A0_ATR_RANGE":
            return bool(np.isfinite(acc_w_atr[idx]) and cfg.po3_min_range_atr <= acc_w_atr[idx] <= cfg.po3_max_range_atr)
        if accum_model == "A1_BB_SQUEEZE":
            return bool(np.isfinite(bbw_pct[idx]) and bbw_pct[idx] <= 0.35)
        if accum_model == "A2_BB_KC_SQUEEZE":
            return bool(np.sum(bb_kc[max(0, idx - 8) : idx]) >= 4)
        if accum_model == "A3_ADX_CHOP":
            return bool(np.isfinite(adx[idx]) and np.isfinite(chop[idx]) and adx[idx] <= 25.0 and chop[idx] >= 55.0)
        if accum_model == "A4_KAUFMAN_ER":
            return bool(np.isfinite(er20[idx]) and er20[idx] <= 0.30)
        if accum_model == "A5_DONCHIAN_PCT":
            return bool(np.isfinite(dc_pct[idx]) and dc_pct[idx] <= 0.40)
        raise ValueError(f"Unknown accum_model: {accum_model}")

    for i in range(50, n):
        a = atr[i]
        if not np.isfinite(a) or a <= 0:
            continue
        reg = "TRENDING" if (np.isfinite(h1_eff[i]) and h1_eff[i] >= 0.30) else "RANGING"
        vol = "HIGH" if (np.isfinite(atr_pct[i]) and atr_pct[i] >= 0.006) else "LOW"

        if po3_bull is not None:
            if i - po3_bull["manip_i"] > 8 or cl[i] < po3_bull["manip_lo"]:
                po3_bull = None
            elif disp_bull[i] and (cl[i] > po3_bull["acc_hi"] or mss_bull[i]):
                sig_id = f"SIG_{symbol.replace('-', '')}_ICT07_{accum_model}_M15_BUY_{int(cms[i])}"
                setups.append(HybridSetup(
                    setup_id=f"ICT07_{accum_model}_{symbol}_BUY_{int(cms[i])}",
                    strategy=f"ICT07_{accum_model}", symbol=symbol, side="BUY",
                    feature_timestamp=int(cms[po3_bull["manip_i"]]), confirmation_timestamp=int(cms[i]),
                    signal_id=sig_id, entry_reference=float(cl[i]),
                    invalidation_level=po3_bull["manip_lo"], target_reference=float(buy_liq[i]),
                    atr_at_signal=float(a), reason_code=f"PO3_{accum_model}",
                    regime=reg, volatility_regime=vol,
                ))
                po3_bull = None
        if po3_bull is None and accum_ok(i) and lo[i] < acc_lo[i] and cl[i] > acc_lo[i]:
            po3_bull = {"manip_i": i, "manip_lo": float(lo[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

        if po3_bear is not None:
            if i - po3_bear["manip_i"] > 8 or cl[i] > po3_bear["manip_hi"]:
                po3_bear = None
            elif disp_bear[i] and (cl[i] < po3_bear["acc_lo"] or mss_bear[i]):
                sig_id = f"SIG_{symbol.replace('-', '')}_ICT07_{accum_model}_M15_SELL_{int(cms[i])}"
                setups.append(HybridSetup(
                    setup_id=f"ICT07_{accum_model}_{symbol}_SELL_{int(cms[i])}",
                    strategy=f"ICT07_{accum_model}", symbol=symbol, side="SELL",
                    feature_timestamp=int(cms[po3_bear["manip_i"]]), confirmation_timestamp=int(cms[i]),
                    signal_id=sig_id, entry_reference=float(cl[i]),
                    invalidation_level=po3_bear["manip_hi"], target_reference=float(sell_liq[i]),
                    atr_at_signal=float(a), reason_code=f"PO3_{accum_model}",
                    regime=reg, volatility_regime=vol,
                ))
                po3_bear = None
        if po3_bear is None and accum_ok(i) and hi[i] > acc_hi[i] and cl[i] < acc_hi[i]:
            po3_bear = {"manip_i": i, "manip_hi": float(hi[i]), "acc_lo": float(acc_lo[i]), "acc_hi": float(acc_hi[i])}

    return setups


def hybrid_setups_to_signals(
    setups: list[HybridSetup],
    exit_family: str,
    cfg: StrategyLabConfig = StrategyLabConfig(),
    rr_override: float | None = None,
    combo_id_override: int | None = None,
) -> tuple[list[Signal], list[dict[str, Any]]]:
    """Convert HybridSetup list into V3 Signal objects (E1, E2, E3)."""
    rr = rr_override if rr_override is not None else cfg.rr_ratio
    hy_num = {name: num for num, name in HYBRID_STRATEGIES}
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
                sl_dist = tp_dist = -1.0
            else:
                tp_dist = (s.target_reference - entry) if bull else (entry - s.target_reference)
                if sl_dist > 0 and (tp_dist / sl_dist) < cfg.min_e3_rr:
                    tp_dist = -1.0
        else:
            raise ValueError(f"Unknown exit family: {exit_family}")

        valid_geom = np.isfinite(sl_dist) and np.isfinite(tp_dist) and (cfg.min_sl_atr * a <= sl_dist <= cfg.max_sl_atr * a) and tp_dist > 0 and entry > 0
        if not valid_geom:
            ledger_rows.append({
                "setup_id": s.setup_id, "strategy": s.strategy, "symbol": s.symbol, "side": s.side,
                "feature_timestamp": s.feature_timestamp, "confirmation_timestamp": s.confirmation_timestamp,
                "signal_id": s.signal_id, "exit_family": exit_family, "status": "INCOMPLETE_EXIT",
                "tp_pct": np.nan, "sl_pct": np.nan, "regime": s.regime, "volatility_regime": s.volatility_regime,
            })
            continue

        sl_pct = float(sl_dist / entry)
        tp_pct = float(tp_dist / entry)
        if sl_pct >= 0.50 or tp_pct <= 0.0005:
            ledger_rows.append({
                "setup_id": s.setup_id, "strategy": s.strategy, "symbol": s.symbol, "side": s.side,
                "feature_timestamp": s.feature_timestamp, "confirmation_timestamp": s.confirmation_timestamp,
                "signal_id": s.signal_id, "exit_family": exit_family, "status": "INCOMPLETE_EXIT",
                "tp_pct": tp_pct, "sl_pct": sl_pct, "regime": s.regime, "volatility_regime": s.volatility_regime,
            })
            continue

        tp_px = entry * (1.0 + tp_pct) if bull else entry * (1.0 - tp_pct)
        sl_px = entry * (1.0 - sl_pct) if bull else entry * (1.0 + sl_pct)
        cid = combo_id_override if combo_id_override is not None else (hy_combo_id(hy_num[s.strategy], s.symbol) if s.strategy in hy_num else 42999)
        cname = hy_combo_name(s.strategy, s.symbol)
        sig_dt = pd.to_datetime(s.confirmation_timestamp, unit="ms", utc=True)
        policy = ExitPolicy(tp_pct=tp_pct, sl_pct=sl_pct, split_legs=False, leg_weights=(1.0,))
        sig = Signal(
            symbol=s.symbol, combo_id=cid, combo_name=cname, timeframe="M15", side=s.side,
            signal_close_ms=s.confirmation_timestamp, signal_close_dt=sig_dt, bar_position=0,
            bar_open_ms=s.confirmation_timestamp - 15 * 60_000 + 1, entry_price=entry,
            tp_pct=tp_pct, sl_pct=sl_pct, tp_price=tp_px, sl_price=sl_px,
            approved=True, warmup_ready=True, smc_dir=1 if bull else -1, ob_blocked=False,
            provider="ict_hybrid_lab_1", is_new6=True, exit_policy=policy,
            exit_policy_hash=policy.get_policy_hash(), signal_id=f"{s.signal_id}__{exit_family}",
        )
        signals.append(sig)
        ledger_rows.append({
            "setup_id": s.setup_id, "strategy": s.strategy, "symbol": s.symbol, "side": s.side,
            "feature_timestamp": s.feature_timestamp, "confirmation_timestamp": s.confirmation_timestamp,
            "signal_id": sig.signal_id, "exit_family": exit_family, "status": "EMITTED",
            "tp_pct": tp_pct, "sl_pct": sl_pct, "regime": s.regime, "volatility_regime": s.volatility_regime,
        })

    return signals, ledger_rows
