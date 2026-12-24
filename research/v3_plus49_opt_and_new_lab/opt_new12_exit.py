"""Exit-management optimization for the 12 new strategies (Option 3, 100% trade retention).

Hard rules:
- Zero changes to entry signal logic, entry parameters, or guard modes (M0-M3).
- Exit selection runs STRICTLY on DEV [2023-11-01, 2025-11-01) and VAL [2025-11-01, 2026-05-01).
- HOLD [2026-05-01, 2026-11-01) is NOT used to select/filter candidates; evaluated ONCE after freeze.
- Transparently note HOLD was previously inspected in FINAL_REPORT.md.
"""
from __future__ import annotations

import itertools
import json
import sys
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
    LAB_DIR,
    VAL_START_MS,
    compute_exact_m2m_dd,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    resolve_guard_entry,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.evaluate_final_portfolio import (
    generate_new_strategy_signals,
)

BE_OFFSET_PCT = 0.0012
SL_CAP_GRID: tuple[float | None, ...] = (None, 0.025, 0.022, 0.020)
TP_MODE_GRID: tuple[str, ...] = ("KEEP_RR", "KEEP_TP")
BE_GRID: tuple[float | None, ...] = (None, 0.50, 0.60, 0.70)
MH_INTRADAY: tuple[int | None, ...] = (None, 4320, 7200, 10080)          # 3d, 5d, 7d
MH_SWING: tuple[int | None, ...] = (None, 7200, 10080, 14400, 20160)     # 5d, 7d, 10d, 14d
SENS_DELTAS: tuple[tuple[float, float], ...] = ((0.85, 1.0), (1.15, 1.0), (1.0, 0.85), (1.0, 1.15))


def load_all_new12_specs() -> list[tuple[str, dict[str, Any]]]:
    intra = json.loads((LAB_DIR / "new_intraday_selected.json").read_text(encoding="utf-8"))
    swing = json.loads((LAB_DIR / "new_swing_selected.json").read_text(encoding="utf-8"))
    return [("NEW_INTRADAY", s) for s in intra] + [("NEW_SWING", s) for s in swing]


def apply_exit_params(
    sig_df: pd.DataFrame,
    *,
    sl_max_cap: float | None,
    tp_mode: str,
    be_trigger_ratio: float | None,
    be_offset_pct: float = BE_OFFSET_PCT,
    max_bars_held: int | None = None,
) -> pd.DataFrame:
    df = sig_df.copy()
    if sl_max_cap is not None:
        sl_old = df["sl_pct"].to_numpy(dtype=np.float64)
        tp_old = df["tp_pct"].to_numpy(dtype=np.float64)
        rr = tp_old / np.where(sl_old > 0, sl_old, 1.0)
        sl_new = np.minimum(sl_old, float(sl_max_cap))
        tp_new = sl_new * rr if tp_mode == "KEEP_RR" else tp_old
        df["sl_pct"] = sl_new
        df["tp_pct"] = tp_new
    if be_trigger_ratio is not None:
        df["be_trigger_pct"] = df["tp_pct"].to_numpy(dtype=np.float64) * float(be_trigger_ratio)
    else:
        df["be_trigger_pct"] = np.nan
    df["be_offset_pct"] = float(be_offset_pct)
    if max_bars_held is not None:
        df["max_bars_held"] = int(max_bars_held)
    else:
        df["max_bars_held"] = np.nan
    return df


def pre_resolve_entries_for_strategy(
    sig_df: pd.DataFrame,
    guard_mode: str,
    m1_by_sym: dict,
    m15_ind_by_sym: dict,
) -> dict[tuple[str, int, str, int], tuple[bool, int, float, bool]]:
    cache: dict[tuple[str, int, str, int], tuple[bool, int, float, bool]] = {}
    for rec in sig_df.itertuples(index=False):
        sym = str(rec.symbol)
        skey = str(rec.strategy_key)
        tf = str(rec.timeframe)
        side = str(rec.side).upper()
        t0 = int(rec.signal_close_ms)
        ref_px = float(rec.ref_entry_price) if hasattr(rec, "ref_entry_price") and pd.notna(rec.ref_entry_price) else 0.0
        filled, eidx, epx, is_maker, _ = resolve_guard_entry(
            symbol=sym,
            side=side,  # type: ignore[arg-type]
            timeframe=tf,
            signal_close_ms=t0,
            ref_entry_price=ref_px,
            mode=guard_mode,  # type: ignore[arg-type]
            m15_ind=m15_ind_by_sym[sym],
            m1=m1_by_sym[sym],
        )
        cache[(skey, t0, side, 0)] = (filled, eidx, epx, is_maker)
    return cache


def count_active_knobs(
    spec_base: dict[str, Any],
    sl_max_cap: float | None,
    be_trigger_ratio: float | None,
    max_bars_held: int | None,
) -> int:
    k = 0
    if sl_max_cap is not None:
        k += 1
    if be_trigger_ratio != spec_base.get("be_trigger_ratio"):
        k += 1
    if max_bars_held != spec_base.get("max_bars_held"):
        k += 1
    return k


def fast_m2m_dd_1h(trades: pd.DataFrame, m1: dict) -> float:
    """Fast 60m-strided single-symbol M2M DD for Stage-1 grid screening (exact m2m_step=1 used in Stage 2)."""
    if trades is None or trades.empty:
        return 0.0
    sym = str(trades["symbol"].iloc[0])
    arr = m1[sym]
    n_h = (arr.n_bars + 59) // 60
    closes_h = arr.closes[::60]
    ei = (trades["entry_idx"].to_numpy(dtype=np.int64) // 60).clip(0, n_h - 1)
    xi = (trades["exit_idx"].to_numpy(dtype=np.int64) // 60).clip(0, n_h - 1)
    sgn = np.where(trades["side"].eq("BUY").to_numpy(), 1.0, -1.0)
    q = sgn * trades["qty"].to_numpy(dtype=np.float64)
    c = q * trades["entry_px_fill"].to_numpy(dtype=np.float64)
    pnl = trades["pnl_own_entry"].to_numpy(dtype=np.float64)
    maker = trades["is_maker"].to_numpy(dtype=bool) if "is_maker" in trades.columns else np.zeros(len(trades), dtype=bool)
    efee = trades["notional"].to_numpy(dtype=np.float64) * np.where(maker, 0.0002, 0.0005)
    dq = np.zeros(n_h + 1, dtype=np.float64)
    dc = np.zeros(n_h + 1, dtype=np.float64)
    dr = np.zeros(n_h + 1, dtype=np.float64)
    df = np.zeros(n_h + 1, dtype=np.float64)
    np.add.at(dq, ei, q); np.add.at(dq, xi, -q)
    np.add.at(dc, ei, c); np.add.at(dc, xi, -c)
    np.add.at(df, ei, efee); np.add.at(df, xi, -efee)
    np.add.at(dr, xi, pnl)
    lo = max(0, int(ei.min()))
    hi = min(n_h - 1, int(xi.max()))
    eq = 1000.0 + np.cumsum(dr)[lo:hi+1] + np.cumsum(dq)[lo:hi+1] * closes_h[lo:hi+1] - np.cumsum(dc)[lo:hi+1] - np.cumsum(df)[lo:hi+1]
    peak = np.maximum.accumulate(np.maximum(eq, 1000.0))
    return float(np.max(peak - eq)) if len(eq) else 0.0


def eval_dv_fast(
    sig_df: pd.DataFrame,
    spec: dict[str, Any],
    *,
    sl_max_cap: float | None,
    tp_mode: str,
    be_trigger_ratio: float | None,
    max_bars_held: int | None,
    pre_res: dict,
    m1: dict,
    funding: dict,
    m15_ind: dict,
    profile: str = "STRESS",
    m2m_step: int = 15,
    tp_mult: float = 1.0,
    sl_mult: float = 1.0,
) -> dict[str, Any]:
    mod_sig = apply_exit_params(
        sig_df,
        sl_max_cap=sl_max_cap,
        tp_mode=tp_mode,
        be_trigger_ratio=be_trigger_ratio,
        be_offset_pct=BE_OFFSET_PCT,
        max_bars_held=max_bars_held,
    )
    if tp_mult != 1.0 or sl_mult != 1.0:
        mod_sig["tp_pct"] = mod_sig["tp_pct"] * tp_mult
        mod_sig["sl_pct"] = mod_sig["sl_pct"] * sl_mult
        if be_trigger_ratio is not None:
            mod_sig["be_trigger_pct"] = mod_sig["tp_pct"] * float(be_trigger_ratio)
    tr = simulate_signals(
        mod_sig,
        m1_by_sym=m1,
        funding_by_sym=funding,
        m15_ind_by_sym=m15_ind,
        profile=profile,
        guard_modes_by_key={str(spec["strategy_key"]): str(spec["guard_mode"])},  # type: ignore[dict-item]
        be_offset_pct=BE_OFFSET_PCT,
        pre_resolved_entries=pre_res,
        end_ms_exclusive=HOLD_START_MS,
    )
    use_exact = (m2m_step == 1)
    sp = evaluate_trades_split(tr, m1, include_hold=False, compute_m2m=use_exact, m2m_step=m2m_step)
    dv_net = float(sp["dev_val"]["net_own"])
    dv_m2m = float(sp["dev_val"]["m2m_dd"]) if use_exact else fast_m2m_dd_1h(tr, m1)
    return {
        "trades": int(sp["dev_val"]["trades"]),
        "dev_net": float(sp["dev"]["net_own"]),
        "val_net": float(sp["val"]["net_own"]),
        "dv_net": dv_net,
        "dv_pf": float(sp["dev_val"]["profit_factor"]),
        "dev_pf": float(sp["dev"]["profit_factor"]),
        "val_pf": float(sp["val"]["profit_factor"]),
        "dv_closed_dd": float(sp["dev_val"]["closed_dd"]),
        "dv_m2m_dd": dv_m2m,
        "dv_ratio": (dv_net / dv_m2m) if dv_m2m > 0 else 0.0,
    }


def main() -> None:
    print("Loading data & frozen 12 new strategy specs...")
    m1 = load_m1_arrays()
    m15_full = load_m15_frames()
    m15_dv = {sym: df.loc[df.index < pd.Timestamp("2026-05-01T00:00:00Z")].copy() for sym, df in m15_full.items()}
    m15_ind = load_m15_indicators(m15_full)
    funding = load_funding_arrays()

    all_specs = load_all_new12_specs()
    sig_dv_map: dict[str, pd.DataFrame] = {}
    sig_full_map: dict[str, pd.DataFrame] = {}
    pre_res_dv_map: dict[str, dict] = {}
    base_dv_metrics: dict[str, dict[str, Any]] = {}

    for src_tag, spec in all_specs:
        skey = str(spec["strategy_key"])
        sym = str(spec["symbol"])
        gm = str(spec["guard_mode"])
        sig_dv = generate_new_strategy_signals(spec, m15_dv[sym], src_tag)
        sig_full = generate_new_strategy_signals(spec, m15_full[sym], src_tag)
        sig_dv_map[skey] = sig_dv
        sig_full_map[skey] = sig_full
        pre_res = pre_resolve_entries_for_strategy(sig_dv, gm, m1, m15_ind)
        pre_res_dv_map[skey] = pre_res
        bm = eval_dv_fast(
            sig_dv, spec,
            sl_max_cap=None, tp_mode="KEEP_RR",
            be_trigger_ratio=spec.get("be_trigger_ratio"),
            max_bars_held=spec.get("max_bars_held"),
            pre_res=pre_res, m1=m1, funding=funding, m15_ind=m15_ind,
            profile="STRESS", m2m_step=1,
        )
        base_dv_metrics[skey] = bm
        print(
            f"  BASE {spec['display_id']:18s} ({spec['timeframe']}, {gm}) | n={bm['trades']:3d} "
            f"| DEV={bm['dev_net']:6.2f} VAL={bm['val_net']:5.2f} DV={bm['dv_net']:6.2f} "
            f"| M2M={bm['dv_m2m_dd']:5.2f} R={bm['dv_ratio']:.2f}"
        )

    # ------------------------------------------------------------------
    # Benchmark: Unified Portfolio-Wide Safe Rule (single shared exit rule)
    # ------------------------------------------------------------------
    print("\n=== UNIFIED PORTFOLIO-WIDE EXIT RULE BENCHMARK (DEV+VAL STRESS) ===")
    base_sum_net = sum(m["dv_net"] for m in base_dv_metrics.values())
    unified_rows = []
    for cap, be_r, mh in itertools.product((None, 0.025, 0.022), (None, 0.60, 0.70), (None, 10080, 14400)):
        tot_net = tot_dev = tot_val = 0.0
        for _, spec in all_specs:
            skey = str(spec["strategy_key"])
            eff_be = be_r if be_r is not None else spec.get("be_trigger_ratio")
            m = eval_dv_fast(
                sig_dv_map[skey], spec,
                sl_max_cap=cap, tp_mode="KEEP_RR",
                be_trigger_ratio=eff_be, max_bars_held=mh,
                pre_res=pre_res_dv_map[skey], m1=m1, funding=funding, m15_ind=m15_ind,
                profile="STRESS", m2m_step=60,
            )
            tot_net += m["dv_net"]
            tot_dev += m["dev_net"]
            tot_val += m["val_net"]
        unified_rows.append({"sl_cap": cap, "be_ratio": be_r, "mh": mh, "dev": tot_dev, "val": tot_val, "dv_net": tot_net, "delta": tot_net - base_sum_net})
    udf = pd.DataFrame(unified_rows).sort_values("dv_net", ascending=False)
    print(f"  Baseline sum DV STRESS = {base_sum_net:.2f}")
    print(udf.head(6).to_string(index=False))
    udf.to_csv(LAB_DIR / "opt_new12_unified_exit_bench.csv", index=False)

    # ------------------------------------------------------------------
    # Per-strategy exit optimization strictly on DEV + VAL STRESS
    # ------------------------------------------------------------------
    print("\n=== PER-STRATEGY EXIT OPTIMIZATION (DEV+VAL STRESS, 100% RETENTION) ===")
    frozen_cfg: dict[str, Any] = {
        "meta": {
            "scope": "Exit-management optimization only for the 12 new strategies (100% trade retention)",
            "entry_and_guard_frozen": True,
            "selection_split": "DEV [2023-11-01, 2025-11-01) & VAL [2025-11-01, 2026-05-01) STRESS ONLY",
            "hold_transparency_note": "HOLD [2026-05-01, 2026-11-01) was previously inspected in FINAL_REPORT.md, but NOT used to select/filter exit configs here.",
            "be_offset_pct": BE_OFFSET_PCT,
        },
        "strategies": {},
    }
    results_rows: list[dict[str, Any]] = []
    n_changed = 0

    for src_tag, spec in all_specs:
        skey = str(spec["strategy_key"])
        disp = str(spec["display_id"])
        tf = str(spec["timeframe"])
        sig_dv = sig_dv_map[skey]
        pre_res = pre_res_dv_map[skey]
        bm = base_dv_metrics[skey]
        mh_grid = MH_INTRADAY if tf in ("M15", "30m", "H1", "H2") else MH_SWING
        base_be = spec.get("be_trigger_ratio")
        base_mh = spec.get("max_bars_held")

        # Stage 1: fast grid with m2m_step=15
        cap_tp_pairs: list[tuple[float | None, str]] = [(None, "KEEP_RR")]
        for cap in SL_CAP_GRID:
            if cap is not None:
                for tm in TP_MODE_GRID:
                    cap_tp_pairs.append((cap, tm))

        be_choices = sorted(set(list(BE_GRID) + [base_be]), key=lambda x: (-1 if x is None else x))
        mh_choices = sorted(set(list(mh_grid) + [base_mh]), key=lambda x: (-1 if x is None else x))

        candidates_fast: list[dict[str, Any]] = []
        for (cap, tm), be_r, mh in itertools.product(cap_tp_pairs, be_choices, mh_choices):
            if cap is None and be_r == base_be and mh == base_mh:
                continue
            # Check if cap actually touches any SL in DEV+VAL; skip duplicate no-op
            if cap is not None and float(sig_dv["sl_pct"].max()) <= cap + 1e-12:
                continue
            m = eval_dv_fast(
                sig_dv, spec,
                sl_max_cap=cap, tp_mode=tm, be_trigger_ratio=be_r, max_bars_held=mh,
                pre_res=pre_res, m1=m1, funding=funding, m15_ind=m15_ind,
                profile="STRESS", m2m_step=15,
            )
            if m["trades"] != bm["trades"]:
                continue
            net_win = (
                m["dev_net"] >= bm["dev_net"]
                and m["val_net"] >= bm["val_net"]
                and (m["dv_net"] > bm["dv_net"] + 1.0)
                and m["dv_m2m_dd"] <= bm["dv_m2m_dd"] * 1.05
            )
            safety_win = (
                m["dev_net"] >= bm["dev_net"] * 0.97
                and m["val_net"] >= bm["val_net"] * 0.97
                and m["dv_m2m_dd"] <= bm["dv_m2m_dd"] * 0.88
                and m["dv_ratio"] > bm["dv_ratio"] * 1.10
            )
            if not (net_win or safety_win):
                continue
            score = (
                0.5 * (m["dv_net"] - bm["dv_net"]) / max(1.0, abs(bm["dv_net"]))
                + 0.5 * (m["dv_ratio"] - bm["dv_ratio"]) / max(0.5, bm["dv_ratio"])
            )
            knobs = count_active_knobs(spec, cap, be_r, mh)
            candidates_fast.append({
                "cap": cap, "tm": tm, "be_r": be_r, "mh": mh,
                "gate": "NET_WIN" if net_win else "SAFETY_WIN",
                "score": score, "knobs": knobs, **m,
            })

        # Stage 2: exact 1m M2M + ±15% TP/SL sensitivity on top-12 fast candidates
        candidates_fast.sort(key=lambda c: (-c["score"], c["knobs"]))
        chosen: dict[str, Any] | None = None
        verified_pool: list[dict[str, Any]] = []
        for cand in candidates_fast[:12]:
            me = eval_dv_fast(
                sig_dv, spec,
                sl_max_cap=cand["cap"], tp_mode=cand["tm"], be_trigger_ratio=cand["be_r"], max_bars_held=cand["mh"],
                pre_res=pre_res, m1=m1, funding=funding, m15_ind=m15_ind,
                profile="STRESS", m2m_step=1,
            )
            net_win = (
                me["dev_net"] >= bm["dev_net"]
                and me["val_net"] >= bm["val_net"]
                and (me["dv_net"] > bm["dv_net"] + 1.0)
                and me["dv_m2m_dd"] <= bm["dv_m2m_dd"] * 1.05
            )
            safety_win = (
                me["dev_net"] >= bm["dev_net"] * 0.97
                and me["val_net"] >= bm["val_net"] * 0.97
                and me["dv_m2m_dd"] <= bm["dv_m2m_dd"] * 0.88
                and me["dv_ratio"] > bm["dv_ratio"] * 1.10
            )
            if not (net_win or safety_win):
                continue
            # ±15% sensitivity
            sens_nets = {}
            all_pos = True
            n_ge_base = 0
            for tpm, slm in SENS_DELTAS:
                ms = eval_dv_fast(
                    sig_dv, spec,
                    sl_max_cap=cand["cap"], tp_mode=cand["tm"], be_trigger_ratio=cand["be_r"], max_bars_held=cand["mh"],
                    pre_res=pre_res, m1=m1, funding=funding, m15_ind=m15_ind,
                    profile="STRESS", m2m_step=60, tp_mult=tpm, sl_mult=slm,
                )
                key_s = f"{tpm:.2f}x_{slm:.2f}x"
                sens_nets[key_s] = round(ms["dv_net"], 4)
                if ms["dv_net"] <= 0:
                    all_pos = False
                if ms["dv_net"] >= bm["dv_net"]:
                    n_ge_base += 1
            avg_sens = float(np.mean(list(sens_nets.values())))
            if not (all_pos and (n_ge_base >= 3 or avg_sens > bm["dv_net"])):
                continue
            score_e = (
                0.5 * (me["dv_net"] - bm["dv_net"]) / max(1.0, abs(bm["dv_net"]))
                + 0.5 * (me["dv_ratio"] - bm["dv_ratio"]) / max(0.5, bm["dv_ratio"])
            )
            verified_pool.append({
                "cap": cand["cap"], "tm": cand["tm"], "be_r": cand["be_r"], "mh": cand["mh"],
                "gate": "NET_WIN" if net_win else "SAFETY_WIN",
                "score": score_e, "knobs": cand["knobs"],
                "sens": {"neighbors": sens_nets, "n_ge_base": n_ge_base, "avg_net": round(avg_sens, 4), "all_pos": all_pos},
                **me,
            })

        if verified_pool:
            verified_pool.sort(key=lambda c: (-c["score"], c["knobs"]))
            best_score = verified_pool[0]["score"]
            # Prefer simpler config if within 2% relative score margin
            near_best = [c for c in verified_pool if c["score"] >= best_score - 0.02]
            near_best.sort(key=lambda c: (c["knobs"], -c["score"]))
            chosen = near_best[0]

        if chosen is not None:
            n_changed += 1
            entry_cfg = {
                "display_id": disp,
                "source_group": src_tag,
                "symbol": spec["symbol"],
                "timeframe": tf,
                "guard_mode": spec["guard_mode"],
                "base_be_trigger_ratio": base_be,
                "base_max_bars_held": base_mh,
                "sl_max_cap": chosen["cap"],
                "tp_mode": chosen["tm"],
                "be_trigger_ratio": chosen["be_r"],
                "be_offset_pct": BE_OFFSET_PCT,
                "max_bars_held": chosen["mh"],
                "changed": True,
                "gate": chosen["gate"],
                "sensitivity": chosen["sens"],
                "dv_stress_before": round(bm["dv_net"], 4),
                "dv_stress_after": round(chosen["dv_net"], 4),
                "dv_m2m_before": round(bm["dv_m2m_dd"], 4),
                "dv_m2m_after": round(chosen["dv_m2m_dd"], 4),
                "reason": (
                    f"{chosen['gate']} | cap={chosen['cap']}({chosen['tm']}) "
                    f"| BE={chosen['be_r']} | MH={chosen['mh']}"
                ),
            }
            print(
                f"  OPT  {disp:18s} [{chosen['gate']:10s}] | cap={str(chosen['cap']):5s}({chosen['tm'][:7]}) "
                f"BE={str(chosen['be_r']):4s} MH={str(chosen['mh']):5s} "
                f"| DV {bm['dv_net']:6.2f}->{chosen['dv_net']:6.2f} ({chosen['dv_net']-bm['dv_net']:+5.2f}) "
                f"| M2M {bm['dv_m2m_dd']:5.2f}->{chosen['dv_m2m_dd']:5.2f} "
                f"| R {bm['dv_ratio']:.2f}->{chosen['dv_ratio']:.2f}"
            )
        else:
            entry_cfg = {
                "display_id": disp,
                "source_group": src_tag,
                "symbol": spec["symbol"],
                "timeframe": tf,
                "guard_mode": spec["guard_mode"],
                "base_be_trigger_ratio": base_be,
                "base_max_bars_held": base_mh,
                "sl_max_cap": None,
                "tp_mode": "KEEP_RR",
                "be_trigger_ratio": base_be,
                "be_offset_pct": float(spec.get("be_offset_pct") or BE_OFFSET_PCT),
                "max_bars_held": base_mh,
                "changed": False,
                "gate": "UNCHANGED",
                "sensitivity": {},
                "dv_stress_before": round(bm["dv_net"], 4),
                "dv_stress_after": round(bm["dv_net"], 4),
                "dv_m2m_before": round(bm["dv_m2m_dd"], 4),
                "dv_m2m_after": round(bm["dv_m2m_dd"], 4),
                "reason": "NO_CANDIDATE_PASSED_DEV_VAL_GATE",
            }
            print(f"  KEEP {disp:18s} [UNCHANGED ] | no exit candidate passed strict DEV+VAL gate")

        frozen_cfg["strategies"][skey] = entry_cfg

        # Full 3Y evaluation (reporting only, after selection is frozen!)
        sig_full = sig_full_map[skey]
        for prof in ("BASE", "STRESS"):
            tr_b = simulate_signals(
                apply_exit_params(sig_full, sl_max_cap=None, tp_mode="KEEP_RR", be_trigger_ratio=base_be, be_offset_pct=float(spec.get("be_offset_pct") or BE_OFFSET_PCT), max_bars_held=base_mh),
                m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof, guard_modes_by_key={skey: str(spec["guard_mode"])},  # type: ignore[dict-item]
                be_offset_pct=float(spec.get("be_offset_pct") or BE_OFFSET_PCT),
                end_ms_exclusive=FULL_END_MS,
            )
            tr_a = simulate_signals(
                apply_exit_params(sig_full, sl_max_cap=entry_cfg["sl_max_cap"], tp_mode=entry_cfg["tp_mode"], be_trigger_ratio=entry_cfg["be_trigger_ratio"], be_offset_pct=entry_cfg["be_offset_pct"], max_bars_held=entry_cfg["max_bars_held"]),
                m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof, guard_modes_by_key={skey: str(spec["guard_mode"])},  # type: ignore[dict-item]
                be_offset_pct=entry_cfg["be_offset_pct"],
                end_ms_exclusive=FULL_END_MS,
            )
            sb = evaluate_trades_split(tr_b, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            sa = evaluate_trades_split(tr_a, m1, include_hold=True, compute_m2m=True, m2m_step=1)
            results_rows.append({
                "profile": prof, "strategy_key": skey, "display_id": disp, "source_group": src_tag,
                "timeframe": tf, "guard_mode": spec["guard_mode"], "changed": entry_cfg["changed"],
                "gate": entry_cfg["gate"],
                "sl_max_cap": entry_cfg["sl_max_cap"], "tp_mode": entry_cfg["tp_mode"],
                "be_trigger_ratio": entry_cfg["be_trigger_ratio"], "max_bars_held": entry_cfg["max_bars_held"],
                "base_trades": sb["full"]["trades"], "opt_trades": sa["full"]["trades"],
                "base_dev_net": sb["dev"]["net_own"], "opt_dev_net": sa["dev"]["net_own"],
                "base_val_net": sb["val"]["net_own"], "opt_val_net": sa["val"]["net_own"],
                "base_dv_net": sb["dev_val"]["net_own"], "opt_dv_net": sa["dev_val"]["net_own"],
                "base_dv_m2m": sb["dev_val"]["m2m_dd"], "opt_dv_m2m": sa["dev_val"]["m2m_dd"],
                "base_hold_net": sb["hold"]["net_own"], "opt_hold_net": sa["hold"]["net_own"],
                "base_hold_pf": sb["hold"]["profit_factor"], "opt_hold_pf": sa["hold"]["profit_factor"],
                "base_full_net": sb["full"]["net_own"], "opt_full_net": sa["full"]["net_own"],
                "delta_full_net": sa["full"]["net_own"] - sb["full"]["net_own"],
                "base_full_pf": sb["full"]["profit_factor"], "opt_full_pf": sa["full"]["profit_factor"],
                "base_full_m2m": sb["full"]["m2m_dd"], "opt_full_m2m": sa["full"]["m2m_dd"],
                "base_full_cdd": sb["full"]["closed_dd"], "opt_full_cdd": sa["full"]["closed_dd"],
            })

    frozen_cfg["meta"]["n_changed"] = n_changed
    frozen_cfg["meta"]["n_total"] = len(all_specs)
    (LAB_DIR / "opt_new12_exit_config.json").write_text(json.dumps(frozen_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pd.DataFrame(results_rows).to_csv(LAB_DIR / "opt_new12_exit_results.csv", index=False)
    print(f"\nDone: {n_changed} / {len(all_specs)} new strategies updated (100% trade retention).")


if __name__ == "__main__":
    main()
