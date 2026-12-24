"""Full strict DEV+VAL validation, guard testing, independence, causality, sensitivity & dedup.

Produces:
- research/v3_plus49_opt_and_new_lab/new_swing_results.csv
- research/v3_plus49_opt_and_new_lab/new_swing_selected.json

HOLD (>= 2026-05-01 UTC) is strictly truncated out before signal generation and excluded
via end_ms_exclusive=HOLD_START_MS in every single simulation.
"""
from __future__ import annotations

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
    HOLD_START_MS,
    LAB_DIR,
    compute_independence_vs_baseline,
    daily_pnl_series,
    evaluate_trades_split,
    load_baseline_ledger,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    signed_position_overlap,
    simulate_signals,
    verify_causality,
)
from research.v3_plus49_opt_and_new_lab.new_strategies_swing import SWING_FAMILY_MAP

HOLD_CUT_TS = pd.Timestamp("2026-05-01T00:00:00Z")
BE_OFFSET_PCT = 0.0012
SENS_PAIRS = ((0.85, 1.0), (1.15, 1.0), (1.0, 0.85), (1.0, 1.15))

DESCRIPTIONS = {
    "N5": "Pure Price-Action NR7/Inside-Bar Range Contraction Breakout",
    "N6": "Choppiness/Efficiency-Ratio Adaptive Band Mean-Reversion",
    "N7": "Impulse Bar + Shallow Lower-Volume Flag Continuation",
    "N8": "H6 Volatility-Normalized Range Breakout with BE Protection",
}


def pick_shortlist() -> list[dict[str, Any]]:
    """Pick top distinct candidates per (family, symbol, timeframe) from Stage 1/1b."""
    frames = []
    for fname in ("stage1_swing_screen.csv", "stage1b_n8_screen.csv"):
        p = LAB_DIR / fname
        if p.exists():
            frames.append(pd.read_csv(p))
    df = pd.concat(frames, ignore_index=True)
    ps = df.loc[df["stage1_pass"]].copy()

    # Keep up to 3 top candidates per (family, symbol, timeframe) so we have robust backups
    # if a #1 candidate fails overlap, exact M2M DD, sensitivity, or dedup!
    shortlist: list[dict[str, Any]] = []
    seen_cfg: set[str] = set()
    for (fam, sym, tf), grp in ps.groupby(["family", "symbol", "timeframe"], sort=True):
        grp = grp.sort_values("dv_net", ascending=False)
        kept = 0
        for _, row in grp.iterrows():
            be_r = None if pd.isna(row["be_trigger_ratio"]) else float(row["be_trigger_ratio"])
            params = json.loads(row["params_json"])
            sig = f"{fam}|{sym}|{tf}|{be_r}|{json.dumps(params, sort_keys=True)}"
            if sig in seen_cfg:
                continue
            seen_cfg.add(sig)
            shortlist.append({
                "family": str(fam),
                "symbol": str(sym),
                "timeframe": str(tf),
                "be_trigger_ratio": be_r,
                "params": params,
            })
            kept += 1
            if kept >= 4:
                break
    return shortlist


def evaluate_candidate(
    cand: dict[str, Any],
    *,
    guard_mode: str,
    m1: dict[str, Any],
    m15: dict[str, pd.DataFrame],
    m15_ind: dict[str, Any],
    funding: dict[str, Any],
    base_trades: pd.DataFrame,
    run_causality: bool = False,
    run_sensitivity: bool = True,
) -> tuple[dict[str, Any], pd.DataFrame]:
    fam = cand["family"]
    sym = cand["symbol"]
    tf = cand["timeframe"]
    params = dict(cand["params"])
    be_r = cand["be_trigger_ratio"]
    fn = SWING_FAMILY_MAP[fam]
    min_tr = 60 if tf == "H2" else 40

    sigs = fn(sym, m15[sym], params)
    # STRESS simulation
    tr_stress = simulate_signals(
        sigs,
        m1_by_sym=m1,
        funding_by_sym=funding,
        m15_ind_by_sym=m15_ind,
        profile="STRESS",
        guard_mode=guard_mode,  # type: ignore[arg-type]
        be_trigger_ratio=be_r,
        be_offset_pct=BE_OFFSET_PCT,
        end_ms_exclusive=HOLD_START_MS,
    )
    sp_s = evaluate_trades_split(tr_stress, m1, include_hold=False, compute_m2m=True, m2m_step=1)
    d_s, v_s, dv_s = sp_s["dev"], sp_s["val"], sp_s["dev_val"]

    # BASE simulation
    tr_base = simulate_signals(
        sigs,
        m1_by_sym=m1,
        funding_by_sym=funding,
        m15_ind_by_sym=m15_ind,
        profile="BASE",
        guard_mode=guard_mode,  # type: ignore[arg-type]
        be_trigger_ratio=be_r,
        be_offset_pct=BE_OFFSET_PCT,
        end_ms_exclusive=HOLD_START_MS,
    )
    sp_b = evaluate_trades_split(tr_base, m1, include_hold=False, compute_m2m=False)
    d_b, v_b, dv_b = sp_b["dev"], sp_b["val"], sp_b["dev_val"]

    m2m_dd = float(dv_s.get("m2m_dd", 0.0))
    ret_m2m = float(dv_s["net_own"] / m2m_dd) if m2m_dd > 0 else 0.0

    indep = compute_independence_vs_baseline(tr_stress, base_trades, start_ms=DEV_START_MS, end_ms=HOLD_START_MS)

    # Sensitivity test (+/-15% TP/SL on DEV+VAL STRESS)
    sens_results: dict[str, float] = {}
    sens_pass = False
    if run_sensitivity and not tr_stress.empty:
        sens_ok = True
        for tm, sm in SENS_PAIRS:
            tr_p = simulate_signals(
                sigs,
                m1_by_sym=m1,
                funding_by_sym=funding,
                m15_ind_by_sym=m15_ind,
                profile="STRESS",
                guard_mode=guard_mode,  # type: ignore[arg-type]
                tp_mult=tm,
                sl_mult=sm,
                be_trigger_ratio=be_r,
                be_offset_pct=BE_OFFSET_PCT,
                end_ms_exclusive=HOLD_START_MS,
            )
            net_p = float(tr_p["pnl_own_entry"].sum()) if not tr_p.empty else 0.0
            sens_results[f"tp{tm}_sl{sm}"] = round(net_p, 4)
            if net_p <= 0.0:
                sens_ok = False
        sens_pass = sens_ok

    caus_pass = True
    caus_msg = "SKIPPED"
    if run_causality:
        caus_pass, caus_msg = verify_causality(lambda df_: fn(sym, df_, params), m15[sym])

    gate_net = (d_b["net_own"] > 0 and v_b["net_own"] > 0 and d_s["net_own"] > 0 and v_s["net_own"] > 0)
    gate_pf = (d_s["profit_factor"] >= 1.20 and v_s["profit_factor"] >= 1.08)
    gate_tr = (dv_s["trades"] >= min_tr)
    gate_safety = (m2m_dd <= 25.0 and ret_m2m >= 1.5)
    gate_indep = (
        indep["max_corr_vs_existing"] < 0.45
        and indep["max_overlap_vs_existing"] < 0.30
        and indep["corr_vs_portfolio"] < 0.35
    )
    all_pass = bool(gate_net and gate_pf and gate_tr and gate_safety and gate_indep and caus_pass and sens_pass)

    rec = {
        "family": fam,
        "symbol": sym,
        "timeframe": tf,
        "guard_mode": guard_mode,
        "be_trigger_ratio": be_r,
        "be_offset_pct": BE_OFFSET_PCT if be_r is not None else 0.0,
        "max_bars_held": None,
        "params": params,
        "params_json": json.dumps(params, sort_keys=True),
        "trades": int(dv_s["trades"]),
        "dev_trades": int(d_s["trades"]),
        "val_trades": int(v_s["trades"]),
        "dev_base_net": round(float(d_b["net_own"]), 4),
        "val_base_net": round(float(v_b["net_own"]), 4),
        "dv_base_net": round(float(dv_b["net_own"]), 4),
        "dev_stress_net": round(float(d_s["net_own"]), 4),
        "val_stress_net": round(float(v_s["net_own"]), 4),
        "dv_stress_net": round(float(dv_s["net_own"]), 4),
        "dev_stress_pf": round(float(d_s["profit_factor"]), 4),
        "val_stress_pf": round(float(v_s["profit_factor"]), 4),
        "dv_stress_pf": round(float(dv_s["profit_factor"]), 4),
        "dv_win_rate_pct": round(float(dv_s["win_rate_pct"]), 2),
        "dv_closed_dd": round(float(dv_s["closed_dd"]), 4),
        "dv_m2m_dd": round(m2m_dd, 4),
        "ret_m2m": round(ret_m2m, 4),
        "dv_max_sl_streak": int(dv_s["max_sl_streak"]),
        "buy_net": round(float(dv_s["buy_net"]), 4),
        "sell_net": round(float(dv_s["sell_net"]), 4),
        "dv_fees": round(float(dv_s["fees"]), 4),
        "dv_funding": round(float(dv_s["funding"]), 4),
        "dv_slippage": round(float(dv_s["slippage"]), 4),
        "corr_vs_portfolio": round(float(indep["corr_vs_portfolio"]), 4),
        "max_corr_vs_existing": round(float(indep["max_corr_vs_existing"]), 4),
        "max_corr_key": indep["max_corr_key"],
        "max_overlap_vs_existing": round(float(indep["max_overlap_vs_existing"]), 4),
        "max_overlap_key": indep["max_overlap_key"],
        "max_loss_jaccard_vs_existing": round(float(indep["max_loss_jaccard_vs_existing"]), 4),
        "causality_pass": bool(caus_pass),
        "causality_msg": caus_msg,
        "sensitivity_pass": bool(sens_pass),
        "sens_tp085_sl100": sens_results.get("tp0.85_sl1.0", np.nan),
        "sens_tp115_sl100": sens_results.get("tp1.15_sl1.0", np.nan),
        "sens_tp100_sl085": sens_results.get("tp1.0_sl0.85", np.nan),
        "sens_tp100_sl115": sens_results.get("tp1.0_sl1.15", np.nan),
        "gate_net": bool(gate_net),
        "gate_pf": bool(gate_pf),
        "gate_tr": bool(gate_tr),
        "gate_safety": bool(gate_safety),
        "gate_indep": bool(gate_indep),
        "all_pass": all_pass,
    }
    return rec, tr_stress


def deduplicate_candidates(items: list[tuple[dict[str, Any], pd.DataFrame]]) -> list[tuple[dict[str, Any], pd.DataFrame]]:
    """Deduplicate: if daily PnL Pearson >= 0.55 or signed overlap >= 0.40, keep stronger DEV+VAL STRESS net."""
    ranked = sorted(items, key=lambda x: x[0]["dv_stress_net"], reverse=True)
    kept: list[tuple[dict[str, Any], pd.DataFrame]] = []
    kept_daily: list[pd.Series] = []
    for rec, tr in ranked:
        sc = daily_pnl_series(tr, DEV_START_MS, HOLD_START_MS)
        dup = False
        for (krec, ktr), ksc in zip(kept, kept_daily):
            c = float(sc.corr(ksc)) if (sc.nunique() > 1 and ksc.nunique() > 1) else 0.0
            if not np.isfinite(c):
                c = 0.0
            ov = signed_position_overlap(tr, ktr)
            if c >= 0.55 or ov >= 0.40:
                print(
                    f"  [DEDUP] Dropped {rec['family']} {rec['symbol']} {rec['timeframe']} (net={rec['dv_stress_net']:.2f}) "
                    f"vs kept {krec['family']} {krec['symbol']} {krec['timeframe']} (net={krec['dv_stress_net']:.2f}): "
                    f"corr={c:.3f} overlap={ov:.3f}"
                )
                dup = True
                break
        if not dup:
            kept.append((rec, tr))
            kept_daily.append(sc)
    return kept


def main() -> None:
    t0 = time.time()
    m1 = load_m1_arrays()
    m15_raw = load_m15_frames()
    m15 = {s: d.loc[d.index < HOLD_CUT_TS].copy() for s, d in m15_raw.items()}
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()

    base = load_baseline_ledger("STRESS")
    base = base.loc[(base["entry_time_ms"] >= DEV_START_MS) & (base["entry_time_ms"] < HOLD_START_MS)].copy()

    shortlist = pick_shortlist()
    print(f"Shortlist candidates: {len(shortlist)}", flush=True)

    all_rows: list[dict[str, Any]] = []
    best_per_bucket: dict[tuple[str, str, str], tuple[dict[str, Any], pd.DataFrame]] = {}

    for idx, cand in enumerate(shortlist, 1):
        fam, sym, tf = cand["family"], cand["symbol"], cand["timeframe"]
        bucket = (fam, sym, tf)
        # First evaluate M0 with causality + sensitivity
        rec_m0, tr_m0 = evaluate_candidate(
            cand, guard_mode="M0",
            m1=m1, m15=m15, m15_ind=m15_ind, funding=funding, base_trades=base,
            run_causality=True, run_sensitivity=True,
        )
        all_rows.append(rec_m0)
        print(
            f"[{idx}/{len(shortlist)}] {fam} {sym} {tf} M0 be={cand['be_trigger_ratio']}: "
            f"tr={rec_m0['trades']} DEV={rec_m0['dev_stress_net']:.2f}({rec_m0['dev_stress_pf']:.2f}) "
            f"VAL={rec_m0['val_stress_net']:.2f}({rec_m0['val_stress_pf']:.2f}) "
            f"m2m={rec_m0['dv_m2m_dd']:.2f} corr={rec_m0['corr_vs_portfolio']:.3f} "
            f"mc={rec_m0['max_corr_vs_existing']:.3f} ov={rec_m0['max_overlap_vs_existing']:.3f} "
            f"caus={rec_m0['causality_pass']} sens={rec_m0['sensitivity_pass']} PASS={rec_m0['all_pass']}",
            flush=True,
        )

        # Only test M1/M2/M3 guard on M0 winners (or best per bucket so we don't waste time)
        chosen_rec, chosen_tr = rec_m0, tr_m0
        if rec_m0["all_pass"]:
            m0_net = rec_m0["dv_stress_net"]
            m0_tr = rec_m0["trades"]
            for gm in ("M1", "M2", "M3"):
                rg, tg = evaluate_candidate(
                    cand, guard_mode=gm,
                    m1=m1, m15=m15, m15_ind=m15_ind, funding=funding, base_trades=base,
                    run_causality=False, run_sensitivity=True,
                )
                rg["causality_pass"] = rec_m0["causality_pass"]
                rg["causality_msg"] = rec_m0["causality_msg"]
                # Recompute all_pass with inherited causality pass
                rg["all_pass"] = bool(
                    rg["gate_net"] and rg["gate_pf"] and rg["gate_tr"]
                    and rg["gate_safety"] and rg["gate_indep"]
                    and rg["causality_pass"] and rg["sensitivity_pass"]
                )
                all_rows.append(rg)
                tr_drop = (m0_tr - rg["trades"]) / m0_tr if m0_tr > 0 else 1.0
                print(
                    f"    -> guard {gm}: tr={rg['trades']} (drop={tr_drop*100:.1f}%) "
                    f"net={rg['dv_stress_net']:.2f} (vs M0 {m0_net:.2f}) m2m={rg['dv_m2m_dd']:.2f} "
                    f"sens={rg['sensitivity_pass']} PASS={rg['all_pass']}",
                    flush=True,
                )
                if rg["all_pass"] and tr_drop <= 0.10 and rg["dv_stress_net"] > chosen_rec["dv_stress_net"]:
                    chosen_rec, chosen_tr = rg, tg

        if chosen_rec["all_pass"]:
            prev = best_per_bucket.get(bucket)
            if prev is None or chosen_rec["dv_stress_net"] > prev[0]["dv_stress_net"]:
                best_per_bucket[bucket] = (chosen_rec, chosen_tr)

    # Save full audit CSV
    # Strip dict column `params` before saving CSV
    csv_rows = [{k: v for k, v in r.items() if k != "params"} for r in all_rows]
    res_df = pd.DataFrame(csv_rows)
    res_path = LAB_DIR / "new_swing_results.csv"
    res_df.to_csv(res_path, index=False)

    print(f"\n=== PASSING BUCKETS BEFORE DEDUP ({len(best_per_bucket)}) ===")
    for b, (r, _) in sorted(best_per_bucket.items()):
        print(
            f"  {r['family']} {r['symbol']} {r['timeframe']} [{r['guard_mode']}] be={r['be_trigger_ratio']} "
            f"tr={r['trades']} DEV={r['dev_stress_net']:.2f}({r['dev_stress_pf']:.2f}) "
            f"VAL={r['val_stress_net']:.2f}({r['val_stress_pf']:.2f}) DV={r['dv_stress_net']:.2f} "
            f"M2M={r['dv_m2m_dd']:.2f} ret/m2m={r['ret_m2m']:.2f} "
            f"corr={r['corr_vs_portfolio']:.3f} mc={r['max_corr_vs_existing']:.3f} ov={r['max_overlap_vs_existing']:.3f}"
        )

    deduped = deduplicate_candidates(list(best_per_bucket.values()))

    # Assign clean stable IDs sorted by (family, symbol, timeframe)
    deduped.sort(key=lambda x: (x[0]["family"], x[0]["symbol"], x[0]["timeframe"]))
    selected_json: list[dict[str, Any]] = []
    for idx, (rec, _tr) in enumerate(deduped, 1):
        sym_tag = rec["symbol"].split("-")[0]
        fam = rec["family"]
        tf = rec["timeframe"]
        disp_id = f"{sym_tag}_{fam}_{tf}"
        skey = f"{rec['symbol']}/{fam}_{tf}_{rec['guard_mode']}"
        p_out = dict(rec["params"])
        p_out["strategy_key"] = skey
        p_out["display_id"] = disp_id
        p_out["source_group"] = "NEW_SWING"
        selected_json.append({
            "strategy_key": skey,
            "display_id": disp_id,
            "family": fam,
            "symbol": rec["symbol"],
            "timeframe": tf,
            "params": p_out,
            "guard_mode": rec["guard_mode"],
            "be_trigger_ratio": rec["be_trigger_ratio"],
            "be_offset_pct": rec["be_offset_pct"],
            "max_bars_held": rec["max_bars_held"],
            "description": f"{DESCRIPTIONS[fam]} ({rec['symbol']} {tf}, {rec['guard_mode']})",
            "dev_val_metrics": {
                "trades": rec["trades"],
                "dev_trades": rec["dev_trades"],
                "val_trades": rec["val_trades"],
                "dev_base_net": rec["dev_base_net"],
                "val_base_net": rec["val_base_net"],
                "dv_base_net": rec["dv_base_net"],
                "dev_stress_net": rec["dev_stress_net"],
                "val_stress_net": rec["val_stress_net"],
                "dv_stress_net": rec["dv_stress_net"],
                "dev_stress_pf": rec["dev_stress_pf"],
                "val_stress_pf": rec["val_stress_pf"],
                "dv_stress_pf": rec["dv_stress_pf"],
                "win_rate_pct": rec["dv_win_rate_pct"],
                "closed_dd": rec["dv_closed_dd"],
                "m2m_dd_stress": rec["dv_m2m_dd"],
                "ret_over_m2m": rec["ret_m2m"],
                "max_sl_streak": rec["dv_max_sl_streak"],
                "buy_net": rec["buy_net"],
                "sell_net": rec["sell_net"],
                "fees": rec["dv_fees"],
                "funding": rec["dv_funding"],
                "slippage": rec["dv_slippage"],
            },
            "independence": {
                "corr_vs_portfolio": rec["corr_vs_portfolio"],
                "max_corr_vs_existing": rec["max_corr_vs_existing"],
                "max_corr_key": rec["max_corr_key"],
                "max_overlap_vs_existing": rec["max_overlap_vs_existing"],
                "max_overlap_key": rec["max_overlap_key"],
                "max_loss_jaccard_vs_existing": rec["max_loss_jaccard_vs_existing"],
            },
            "causality_pass": rec["causality_pass"],
            "sensitivity_pass": rec["sensitivity_pass"],
            "sensitivity_details": {
                "tp0.85_sl1.0": rec["sens_tp085_sl100"],
                "tp1.15_sl1.0": rec["sens_tp115_sl100"],
                "tp1.0_sl0.85": rec["sens_tp100_sl085"],
                "tp1.0_sl1.15": rec["sens_tp100_sl115"],
            },
        })

    sel_path = LAB_DIR / "new_swing_selected.json"
    with open(sel_path, "w", encoding="utf-8") as f:
        json.dump(selected_json, f, indent=2)

    print(f"\n=== FINAL SELECTED ({len(selected_json)}) in {time.time()-t0:.1f}s ===")
    for s in selected_json:
        m = s["dev_val_metrics"]
        ind = s["independence"]
        print(
            f"  {s['display_id']:14s} | {s['strategy_key']:24s} | be={s['be_trigger_ratio']} | "
            f"tr={m['trades']:3d} | DEV={m['dev_stress_net']:6.2f}({m['dev_stress_pf']:.2f}) | "
            f"VAL={m['val_stress_net']:5.2f}({m['val_stress_pf']:.2f}) | DV={m['dv_stress_net']:6.2f} | "
            f"M2M={m['m2m_dd_stress']:5.2f} (r={m['ret_over_m2m']:.2f}) | "
            f"corr={ind['corr_vs_portfolio']:+.3f} mc={ind['max_corr_vs_existing']:.3f} ov={ind['max_overlap_vs_existing']:.3f} | "
            f"sens={s['sensitivity_pass']} caus={s['causality_pass']}"
        )

    # Pairwise correlation/overlap matrix among selected
    if len(deduped) > 1:
        print("\n=== PAIRWISE CORR / OVERLAP AMONG SELECTED ===")
        for i in range(len(deduped)):
            si = daily_pnl_series(deduped[i][1], DEV_START_MS, HOLD_START_MS)
            for j in range(i + 1, len(deduped)):
                sj = daily_pnl_series(deduped[j][1], DEV_START_MS, HOLD_START_MS)
                c = float(si.corr(sj))
                ov = signed_position_overlap(deduped[i][1], deduped[j][1])
                print(
                    f"  {selected_json[i]['display_id']:14s} vs {selected_json[j]['display_id']:14s}: "
                    f"corr={c:+.3f} overlap={ov:.3f}"
                )

    print(f"\nSaved {res_path} ({len(res_df)} rows) and {sel_path} ({len(selected_json)} strategies).")


if __name__ == "__main__":
    main()
