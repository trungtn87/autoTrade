"""4-stage orthogonal strategy discovery lab vs PLUS61_OPT_V1.

Structural Anti-Leakage Discipline:
- Stages 1, 2, and 3 ONLY access m15_dv (index < 2026-05-01T00:00:00Z) and
  plus61_dv_stress (entry_time_ms < HOLD_START_MS).
- Untouched HOLD [2026-05-01, 2026-11-01) is opened ONCE in Stage 4 on the
  frozen selected configuration (no post-HOLD cherry-picking).
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    DEV_START_MS,
    FULL_END_MS,
    HOLD_START_MS,
    INITIAL_EQUITY_USD,
    VAL_START_MS,
    compute_exact_m2m_dd,
    compute_independence_vs_baseline,
    daily_pnl_series,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    signed_position_overlap,
    simulate_signals,
)
from research.v3_plus61_orthogonal_lab.orthogonal_strategies import (
    ORTHOGONAL_FAMILIES,
    verify_causality_multi,
)

OUT_DIR = REPO_ROOT / "research" / "v3_plus61_orthogonal_lab"
PLUS61_LEDGER_PATH = REPO_ROOT / "research" / "v3_plus61_official" / "TRADE_LEDGER_PLUS61.parquet"
HOLD_START_TS = pd.Timestamp("2026-05-01T00:00:00Z")
SYMBOLS = ("BTC-USDT", "ETH-USDT")


def _grid(family: str, **axes: list[Any]) -> list[tuple[str, dict[str, Any]]]:
    keys = list(axes.keys())
    out: list[tuple[str, dict[str, Any]]] = []
    for vals in itertools.product(*[axes[k] for k in keys]):
        out.append((family, dict(zip(keys, vals))))
    return out


def build_candidate_grids() -> list[tuple[str, dict[str, Any]]]:
    """Compact, economically grounded low-DOF grids across O1-O8."""
    cands: list[tuple[str, dict[str, Any]]] = []
    # O1: Cross-asset log(ETH/BTC) ratio z-score mean-reversion (24 configs/symbol)
    cands += _grid(
        "O1_CROSS_RATIO_MR",
        timeframe=["H2", "H4", "H6"],
        win=[36, 72],
        z_th=[1.8, 2.3],
        er_max=[None, 0.35],
        rr=[2.0],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    # O2: Cross-asset BTC<->ETH lead-lag catchup & fakeout fade (24 configs/symbol)
    cands += _grid(
        "O2_CROSS_LEADLAG",
        timeframe=["H1", "H2", "H4"],
        mode=["catchup"],
        imp_th=[1.4, 1.8],
        lag_frac=[0.4],
        rr=[1.8, 2.4],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    cands += _grid(
        "O2_CROSS_LEADLAG",
        timeframe=["H1", "H2", "H4"],
        mode=["fakeout_fade"],
        imp_th=[1.2, 1.6],
        wick_min=[0.30],
        rr=[1.8, 2.4],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    # O3: Previous UTC Day High/Low Liquidity Sweep (24 configs/symbol)
    cands += _grid(
        "O3_PDHL_SWEEP",
        timeframe=["H1", "H2"],
        pierce=[0.0005, 0.0015],
        wick_min=[0.35, 0.45],
        rvol_min=[1.0],
        sl_mode=["sweep_wick", "atr"],
        sl_atr_mult=[1.4],
        rr=[1.8, 2.4],
    )
    # O4: UTC Asian Session (00:00-08:00) Range Sweep & Reclaim (16 configs/symbol)
    cands += _grid(
        "O4_ASIAN_RANGE_SWEEP",
        timeframe=["M30", "H1"],
        window_end_utc=[16, 20],
        min_range_atr=[1.0],
        wick_min=[0.35, 0.45],
        sl_mode=["sweep_wick"],
        rr=[1.8, 2.4],
    )
    # O5: Mother-Bar + Inside-Bar Fakeout Reversal (Fakey / Hikkake) (24 configs/symbol)
    cands += _grid(
        "O5_FAKEY_HIKKAKE",
        timeframe=["H2", "H4", "H6"],
        max_ib_ratio=[0.85],
        rvol_min=[0.8, 1.2],
        sl_mode=["fakeout", "atr"],
        sl_atr_mult=[1.4],
        rr=[2.0, 2.6],
        cooldown_bars=[3],
    )
    # O6: Consecutive-Bar Run + Volume Climax Reversal (24 configs/symbol)
    cands += _grid(
        "O6_CLIMAX_EXHAUSTION",
        timeframe=["H2", "H4", "H6"],
        run_len=[3, 4],
        rvol_min=[1.3, 1.7],
        close_loc_min=[0.55],
        rr=[1.8, 2.4],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    # O7: Value Area 2-Bar Failed Breakout Rejection (24 configs/symbol)
    cands += _grid(
        "O7_VALUE_AREA_REJECTION",
        timeframe=["H1", "H2", "H4"],
        vwap_win=[48, 96],
        band_k=[1.5, 2.0],
        er_max=[None, 0.35],
        rr=[2.0],
        sl_atr_mult=[1.4],
        cooldown_bars=[4],
    )
    # O8: Donchian New Extreme + Causal RSI14/CMF20 Divergence (24 configs/symbol)
    cands += _grid(
        "O8_DONCHIAN_CLV_DIV",
        timeframe=["H2", "H4", "H6"],
        lookback=[20, 32],
        osc=["rsi14"],
        margin=[3.0],
        rr=[2.0, 2.6],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    cands += _grid(
        "O8_DONCHIAN_CLV_DIV",
        timeframe=["H2", "H4", "H6"],
        lookback=[20, 32],
        osc=["cmf20"],
        margin=[0.04],
        rr=[2.0, 2.6],
        sl_atr_mult=[1.5],
        cooldown_bars=[4],
    )
    return cands


def _tag_signals(sig: pd.DataFrame, skey: str, disp: str, fam: str, gm: str = "M0") -> pd.DataFrame:
    if sig is None or sig.empty:
        return pd.DataFrame()
    out = sig.copy()
    out["strategy_key"] = skey
    out["combo_id"] = 0
    out["combo_name"] = disp
    out["display_id"] = disp
    out["source_group"] = fam
    out["guard_mode"] = gm
    return out


def _param_short(params: dict[str, Any]) -> str:
    parts = []
    for k in sorted(params.keys()):
        if k in ("timeframe", "cooldown_bars", "sl_min", "sl_max"):
            continue
        v = params[k]
        if v is None:
            continue
        parts.append(f"{k}={v}")
    return ",".join(parts)


def _portfolio_row(name: str, trades: pd.DataFrame, m1: dict, profile: str) -> dict[str, Any]:
    sp = evaluate_trades_split(trades, m1, include_hold=True, compute_m2m=True, m2m_step=1)
    f, d, v, h = sp["full"], sp["dev"], sp["val"], sp["hold"]
    return {
        "portfolio": name,
        "profile": profile,
        "strategies": int(trades["strategy_key"].nunique()) if not trades.empty else 0,
        "trades": f["trades"],
        "net_own": round(f["net_own"], 4),
        "profit_factor": round(f["profit_factor"], 4),
        "expectancy": round(f["expectancy"], 4),
        "win_rate_pct": round(f["win_rate_pct"], 2),
        "closed_dd": round(f["closed_dd"], 4),
        "m2m_dd": round(f["m2m_dd"], 4),
        "net_over_m2m": round(f["net_own"] / f["m2m_dd"], 4) if f["m2m_dd"] > 0 else 0.0,
        "max_sl_streak": f["max_sl_streak"],
        "peak_concurrent_legs": f["peak_concurrent_legs"],
        "peak_margin": round(f["peak_margin"], 2),
        "fees": round(f["fees"], 4),
        "funding": round(f["funding"], 4),
        "slippage": round(f["slippage"], 4),
        "buy_net": round(f["buy_net"], 4),
        "sell_net": round(f["sell_net"], 4),
        "dev_trades": d["trades"],
        "dev_net": round(d["net_own"], 4),
        "dev_pf": round(d["profit_factor"], 4),
        "val_trades": v["trades"],
        "val_net": round(v["net_own"], 4),
        "val_pf": round(v["profit_factor"], 4),
        "hold_trades": h["trades"],
        "hold_net": round(h["net_own"], 4),
        "hold_pf": round(h["profit_factor"], 4),
        "hold_m2m_dd": round(h["m2m_dd"], 4),
        "roi_pct": round(f["net_own"] / INITIAL_EQUITY_USD * 100.0, 2),
    }


def main() -> None:
    t_start = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("=== Loading canonical M1/M15/Funding & PLUS61_OPT_V1 baseline ===")
    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()

    # STRUCTURAL ANTI-LEAKAGE: strictly truncate M15 and PLUS61 ledger to < HOLD_START_TS
    m15_dv = {sym: df.loc[df.index < HOLD_START_TS].copy() for sym, df in m15.items()}
    plus61_all = pd.read_parquet(PLUS61_LEDGER_PATH)
    plus61_by_prof = {p: plus61_all.loc[plus61_all["profile"].eq(p)].copy() for p in ("IDEAL", "BASE", "STRESS")}
    plus61_dv_stress = plus61_by_prof["STRESS"].loc[plus61_by_prof["STRESS"]["entry_time_ms"] < HOLD_START_MS].copy()
    print(f"m15_dv BTC={len(m15_dv['BTC-USDT']):,}, ETH={len(m15_dv['ETH-USDT']):,}; plus61_dv_stress={len(plus61_dv_stress):,} trades")

    # ------------------------------------------------------------------
    # STAGE 1: Low-DOF screening on DEV+VAL (STRESS, M0)
    # ------------------------------------------------------------------
    grids = build_candidate_grids()
    print(f"\n=== STAGE 1: Screening {len(grids)} configs x 2 symbols = {len(grids)*2} candidates on DEV+VAL (STRESS, M0) ===")
    s1_rows: list[dict[str, Any]] = []
    pass_by_fs: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for idx_cfg, (fam, params) in enumerate(grids):
        fn = ORTHOGONAL_FAMILIES[fam]
        for sym in SYMBOLS:
            sig = fn(sym, m15_dv, params)
            if sig is None or sig.empty:
                continue
            skey = f"{sym}/{fam}_{idx_cfg}"
            disp = f"{fam[:2]}_{sym.split('-')[0]}_{params['timeframe']}_{idx_cfg}"
            sig_t = _tag_signals(sig, skey, disp, fam, "M0")
            tr = simulate_signals(
                sig_t, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile="STRESS", guard_mode="M0", end_ms_exclusive=HOLD_START_MS,
            )
            if tr.empty:
                continue
            sp = evaluate_trades_split(tr, m1_by_sym=None, include_hold=False, compute_m2m=False)
            d, v, dv = sp["dev"], sp["val"], sp["dev_val"]
            buy_tr = int(tr["side"].eq("BUY").sum())
            sell_tr = int(tr["side"].eq("SELL").sum())
            passed = (
                d["trades"] >= 30
                and v["trades"] >= 8
                and d["net_own"] > 0.0
                and d["profit_factor"] >= 1.15
                and v["net_own"] > 0.0
                and v["profit_factor"] >= 1.10
                and dv["net_own"] >= 15.0
                and buy_tr >= 5
                and sell_tr >= 5
            )
            row = {
                "cand_id": skey,
                "display_id": disp,
                "family": fam,
                "symbol": sym,
                "timeframe": params["timeframe"],
                "params_json": json.dumps(params, sort_keys=True),
                "param_short": _param_short(params),
                "dev_trades": d["trades"],
                "dev_net": round(d["net_own"], 4),
                "dev_pf": round(d["profit_factor"], 4),
                "val_trades": v["trades"],
                "val_net": round(v["net_own"], 4),
                "val_pf": round(v["profit_factor"], 4),
                "dv_trades": dv["trades"],
                "dv_net": round(dv["net_own"], 4),
                "dv_pf": round(dv["profit_factor"], 4),
                "dv_closed_dd": round(dv["closed_dd"], 4),
                "dv_score": round(dv["net_own"] / max(1.0, dv["closed_dd"]), 4),
                "buy_trades": buy_tr,
                "sell_trades": sell_tr,
                "stage1_pass": passed,
            }
            s1_rows.append(row)
            if passed:
                pass_by_fs.setdefault((fam, sym), []).append(row)

    s1_df = pd.DataFrame(s1_rows)
    s1_df.to_csv(OUT_DIR / "stage1_screen_dv.csv", index=False)
    n_s1_pass = int(s1_df["stage1_pass"].sum()) if not s1_df.empty else 0
    print(f"Stage 1 done in {time.time()-t_start:.1f}s: evaluated={len(s1_df)}, passed={n_s1_pass}")
    for (fam, sym), lst in sorted(pass_by_fs.items()):
        print(f"  S1 PASS {fam:24s} {sym}: {len(lst)} (best dv_net=${max(x['dv_net'] for x in lst):.2f})")

    # ------------------------------------------------------------------
    # STAGE 2: Guard check, ±15% plateau & independence vs ALL 61 PLUS61 (DEV+VAL STRESS)
    # ------------------------------------------------------------------
    survivors: list[dict[str, Any]] = []
    for key, lst in sorted(pass_by_fs.items()):
        top = sorted(lst, key=lambda x: x["dv_score"], reverse=True)[:8]
        survivors.extend(top)
    print(f"\n=== STAGE 2: Robustness + Guard + Independence on {len(survivors)} survivors (DEV+VAL STRESS) ===")

    s2_rows: list[dict[str, Any]] = []
    s2_trades_map: dict[str, pd.DataFrame] = {}

    for rec in survivors:
        fam = rec["family"]
        sym = rec["symbol"]
        params = json.loads(rec["params_json"])
        cid = rec["cand_id"]
        disp = rec["display_id"]
        sig_raw = ORTHOGONAL_FAMILIES[fam](sym, m15_dv, params)
        sig_t = _tag_signals(sig_raw, cid, disp, fam, "M0")

        # 2a. Guard test: M0 baseline vs M1/M2/M3 (adopt non-M0 only if dual DEV & VAL STRESS gain + >=80% retention)
        tr_m0 = simulate_signals(
            sig_t, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
            profile="STRESS", guard_mode="M0", end_ms_exclusive=HOLD_START_MS,
        )
        sp_m0 = evaluate_trades_split(tr_m0, m1_by_sym=None, compute_m2m=False)
        best_gm = "M0"
        best_tr = tr_m0
        best_sp = sp_m0
        best_dv_net = sp_m0["dev_val"]["net_own"]

        for gm in ("M1", "M2", "M3"):
            tg = simulate_signals(
                sig_t, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile="STRESS", guard_mode=gm, end_ms_exclusive=HOLD_START_MS,
            )
            if tg.empty:
                continue
            spg = evaluate_trades_split(tg, m1_by_sym=None, compute_m2m=False)
            ret = len(tg) / max(1, len(tr_m0))
            if (
                ret >= 0.80
                and spg["dev"]["net_own"] > sp_m0["dev"]["net_own"]
                and spg["val"]["net_own"] > sp_m0["val"]["net_own"]
                and spg["dev_val"]["net_own"] > best_dv_net
            ):
                best_gm = gm
                best_tr = tg
                best_sp = spg
                best_dv_net = spg["dev_val"]["net_own"]

        # 2b. ±15% TP/SL sensitivity plateau on DEV+VAL STRESS
        nb_nets: dict[str, float] = {}
        for tag_nb, tm, sm in (("0.85_1.00", 0.85, 1.00), ("1.15_1.00", 1.15, 1.00), ("1.00_0.85", 1.00, 0.85), ("1.00_1.15", 1.00, 1.15)):
            tn = simulate_signals(
                sig_t, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile="STRESS", guard_mode=best_gm, tp_mult=tm, sl_mult=sm, end_ms_exclusive=HOLD_START_MS,
            )
            spn = evaluate_trades_split(tn, m1_by_sym=None, compute_m2m=False)
            nb_nets[tag_nb] = float(spn["dev_val"]["net_own"])
        min_nb = min(nb_nets.values())
        avg_nb = float(np.mean(list(nb_nets.values())))
        plateau_pass = (min_nb > 0.0) and (avg_nb >= 0.70 * best_dv_net)

        # 2c. Exact M1 M2M DD & independence vs ALL 61 PLUS61 strategies
        dv_t = best_tr.loc[(best_tr["entry_time_ms"] >= DEV_START_MS) & (best_tr["entry_time_ms"] < HOLD_START_MS)]
        m2m_dd, _, _ = compute_exact_m2m_dd(dv_t, m1, sample_step_m1=1)
        indep = compute_independence_vs_baseline(dv_t, plus61_dv_stress, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)
        indep_pass = (
            indep["corr_vs_portfolio"] <= 0.25
            and indep["max_corr_vs_existing"] < 0.35
            and indep["max_overlap_vs_existing"] < 0.25
            and indep["max_loss_jaccard_vs_existing"] < 0.35
        )
        s2_pass = bool(plateau_pass and indep_pass and best_sp["dev"]["net_own"] > 0 and best_sp["val"]["net_own"] > 0)
        comp_score = (min_nb / max(5.0, m2m_dd)) * (1.0 - max(0.0, indep["corr_vs_portfolio"]))

        s2_row = {
            **rec,
            "guard_mode": best_gm,
            "retention_vs_m0": round(len(best_tr) / max(1, len(tr_m0)), 4),
            "dv_trades_final": best_sp["dev_val"]["trades"],
            "dev_net_final": round(best_sp["dev"]["net_own"], 4),
            "val_net_final": round(best_sp["val"]["net_own"], 4),
            "dv_net_final": round(best_dv_net, 4),
            "dv_pf_final": round(best_sp["dev_val"]["profit_factor"], 4),
            "dv_m2m_dd": round(m2m_dd, 4),
            "nb_085_100": round(nb_nets["0.85_1.00"], 4),
            "nb_115_100": round(nb_nets["1.15_1.00"], 4),
            "nb_100_085": round(nb_nets["1.00_0.85"], 4),
            "nb_100_115": round(nb_nets["1.00_1.15"], 4),
            "min_nb_dv_net": round(min_nb, 4),
            "avg_nb_dv_net": round(avg_nb, 4),
            "plateau_pass": plateau_pass,
            "corr_vs_plus61": round(indep["corr_vs_portfolio"], 4),
            "max_corr_vs_61": round(indep["max_corr_vs_existing"], 4),
            "max_corr_key": indep["max_corr_key"],
            "max_overlap_vs_61": round(indep["max_overlap_vs_existing"], 4),
            "max_overlap_key": indep["max_overlap_key"],
            "max_loss_jaccard_vs_61": round(indep["max_loss_jaccard_vs_existing"], 4),
            "indep_pass": indep_pass,
            "stage2_pass": s2_pass,
            "composite_score": round(comp_score, 4),
        }
        s2_rows.append(s2_row)
        if s2_pass:
            s2_trades_map[cid] = dv_t.copy()

    s2_df = pd.DataFrame(s2_rows)
    if not s2_df.empty:
        s2_df = s2_df.sort_values("composite_score", ascending=False).reset_index(drop=True)
    s2_df.to_csv(OUT_DIR / "stage2_robustness_indep.csv", index=False)
    s2_pass_df = s2_df.loc[s2_df["stage2_pass"]].copy() if not s2_df.empty else pd.DataFrame()
    print(f"Stage 2 done in {time.time()-t_start:.1f}s: passed={len(s2_pass_df)} / {len(s2_df)}")
    if not s2_pass_df.empty:
        print(s2_pass_df[["display_id", "family", "symbol", "timeframe", "guard_mode", "dv_trades_final", "dv_net_final", "min_nb_dv_net", "dv_m2m_dd", "corr_vs_plus61", "max_corr_vs_61", "max_overlap_vs_61", "composite_score"]].to_string(index=False))

    # ------------------------------------------------------------------
    # STAGE 3: Greedy orthogonal deduplication (cap 10) + 3-cutoff causality
    # ------------------------------------------------------------------
    print("\n=== STAGE 3: Greedy Orthogonal Selection (max 10) & Causality Audit ===")
    selected: list[dict[str, Any]] = []
    sel_trades: list[pd.DataFrame] = []
    fam_sym_used: set[tuple[str, str]] = set()
    fam_count: dict[str, int] = {}

    for rec in s2_pass_df.to_dict(orient="records"):
        if len(selected) >= 10:
            break
        fam, sym = rec["family"], rec["symbol"]
        if (fam, sym) in fam_sym_used:
            continue
        if fam_count.get(fam, 0) >= 2:
            continue
        cand_t = s2_trades_map[rec["cand_id"]]
        sc = daily_pnl_series(cand_t, DEV_START_MS, HOLD_START_MS)
        dup = False
        for prev_rec, prev_t in zip(selected, sel_trades):
            sp_prev = daily_pnl_series(prev_t, DEV_START_MS, HOLD_START_MS)
            c = float(sc.corr(sp_prev)) if (sc.nunique() > 1 and sp_prev.nunique() > 1) else 0.0
            if not np.isfinite(c):
                c = 0.0
            ov = signed_position_overlap(cand_t, prev_t)
            if c >= 0.40 or ov >= 0.30:
                print(f"  DEDUP DROP {rec['display_id']} vs {prev_rec['display_id']} (corr={c:.3f}, ov={ov:.3f})")
                dup = True
                break
        if dup:
            continue
        params = json.loads(rec["params_json"])
        c_ok, c_msg = verify_causality_multi(fam, sym, m15_dv, params)
        assert c_ok, f"Causality FAILED on {rec['display_id']}: {c_msg}"
        rec["causality"] = c_msg
        selected.append(rec)
        sel_trades.append(cand_t)
        fam_sym_used.add((fam, sym))
        fam_count[fam] = fam_count.get(fam, 0) + 1
        print(f"  SELECTED #{len(selected)}: {rec['display_id']} ({fam}, {sym}, {rec['timeframe']}, {rec['guard_mode']}) score={rec['composite_score']:.3f} corr61={rec['corr_vs_plus61']:+.3f} causality={c_msg}")

    (OUT_DIR / "selected_orthogonal_config.json").write_text(
        json.dumps(selected, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    if not selected:
        print("\nNO candidates passed strict Stage 2/3 gates. Stopping before HOLD.")
        return

    # ------------------------------------------------------------------
    # STAGE 4: ONE-SHOT Untouched HOLD & Full 3-Year Portfolio Evaluation
    # ------------------------------------------------------------------
    print(f"\n=== STAGE 4: ONE-SHOT Untouched HOLD & Full 3Y Evaluation ({len(selected)} frozen strategies) ===")
    new_ledger_parts: list[pd.DataFrame] = []
    ps_rows: list[dict[str, Any]] = []
    port_rows: list[dict[str, Any]] = []

    # Generate full 3Y signals once per selected strategy
    full_sigs: dict[str, pd.DataFrame] = {}
    for rec in selected:
        fam, sym = rec["family"], rec["symbol"]
        params = json.loads(rec["params_json"])
        skey = f"{sym}/{rec['display_id']}"
        rec["final_strategy_key"] = skey
        sig_full = ORTHOGONAL_FAMILIES[fam](sym, m15, params)
        full_sigs[skey] = _tag_signals(sig_full, skey, rec["display_id"], fam, rec["guard_mode"])

    for prof in ("IDEAL", "BASE", "STRESS"):
        p_parts: list[pd.DataFrame] = []
        for rec in selected:
            skey = rec["final_strategy_key"]
            tr_f = simulate_signals(
                full_sigs[skey], m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof, guard_mode=rec["guard_mode"], end_ms_exclusive=FULL_END_MS,
            )
            if not tr_f.empty:
                p_parts.append(tr_f)
                new_ledger_parts.append(tr_f)
            sp = evaluate_trades_split(tr_f, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            indep_f = compute_independence_vs_baseline(tr_f, plus61_by_prof[prof], start_ms=DEV_START_MS, end_ms=FULL_END_MS)
            f, d, v, h = sp["full"], sp["dev"], sp["val"], sp["hold"]
            ps_rows.append({
                "profile": prof,
                "strategy_key": skey,
                "display_id": rec["display_id"],
                "family": rec["family"],
                "symbol": rec["symbol"],
                "timeframe": rec["timeframe"],
                "guard_mode": rec["guard_mode"],
                "params_json": rec["params_json"],
                "full_trades": f["trades"],
                "full_net": round(f["net_own"], 4),
                "full_pf": round(f["profit_factor"], 4),
                "full_wr_pct": round(f["win_rate_pct"], 2),
                "full_closed_dd": round(f["closed_dd"], 4),
                "standalone_m2m_dd": round(f["m2m_dd"], 4),
                "buy_net": round(f["buy_net"], 4),
                "sell_net": round(f["sell_net"], 4),
                "dev_trades": d["trades"],
                "dev_net": round(d["net_own"], 4),
                "dev_pf": round(d["profit_factor"], 4),
                "val_trades": v["trades"],
                "val_net": round(v["net_own"], 4),
                "val_pf": round(v["profit_factor"], 4),
                "hold_trades": h["trades"],
                "hold_net": round(h["net_own"], 4),
                "hold_pf": round(h["profit_factor"], 4),
                "corr_vs_plus61": round(indep_f["corr_vs_portfolio"], 4),
                "max_corr_vs_61": round(indep_f["max_corr_vs_existing"], 4),
                "max_corr_key": indep_f["max_corr_key"],
                "max_overlap_vs_61": round(indep_f["max_overlap_vs_existing"], 4),
                "max_loss_jaccard_vs_61": round(indep_f["max_loss_jaccard_vs_existing"], 4),
                "causality": rec["causality"],
            })

        new_only = pd.concat(p_parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True) if p_parts else pd.DataFrame()
        p61 = plus61_by_prof[prof]
        comb = pd.concat([p61, new_only], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True) if not new_only.empty else p61.copy()

        for pname, pdf in (
            ("PLUS61_OPT_V1", p61),
            ("NEW_ORTHO_ONLY", new_only),
            ("PLUS61_PLUS_NEW_ORTHO", comb),
        ):
            port_rows.append(_portfolio_row(pname, pdf, m1, prof))

    ps_df = pd.DataFrame(ps_rows)
    ps_df.to_csv(OUT_DIR / "FINAL_ORTHOGONAL_PER_STRATEGY.csv", index=False)
    port_df = pd.DataFrame(port_rows)
    port_df.to_csv(OUT_DIR / "FINAL_PORTFOLIO_COMPARISON.csv", index=False)
    if new_ledger_parts:
        pd.concat(new_ledger_parts, ignore_index=True).to_parquet(OUT_DIR / "ORTHOGONAL_TRADE_LEDGER.parquet", index=False)

    print("\n=== FINAL PER-STRATEGY (STRESS) ===")
    print(ps_df.loc[ps_df["profile"].eq("STRESS"), ["display_id", "family", "symbol", "timeframe", "guard_mode", "dev_net", "val_net", "hold_trades", "hold_net", "hold_pf", "full_net", "full_pf", "standalone_m2m_dd", "corr_vs_plus61", "max_corr_vs_61", "max_overlap_vs_61"]].to_string(index=False))

    print("\n=== FINAL PORTFOLIO COMPARISON ===")
    print(port_df[["portfolio", "profile", "strategies", "trades", "net_own", "profit_factor", "m2m_dd", "net_over_m2m", "dev_net", "val_net", "hold_trades", "hold_net", "hold_pf"]].to_string(index=False))
    print(f"\nCompleted in {time.time()-t_start:.1f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main()
