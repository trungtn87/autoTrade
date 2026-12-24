"""Exit-management optimization on DEV+VAL STRESS ONLY for the 2 top orthogonal strategies:
- ETH-USDT/O2_ETH_H4_44 (O2_CROSS_LEADLAG, H4, M0)
- BTC-USDT/O8_BTC_H6_176 (O8_DONCHIAN_CLV_DIV, H6, M0)

Hard rules:
- Zero changes to entry signal logic, entry parameters, or guard modes (both stay M0).
- Runs STRICTLY on m15_dv (index < 2026-05-01T00:00:00Z). HOLD is NOT accessed here.
- Exact same grids and gates as opt_new12_exit.py (100% trade retention).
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
    HOLD_START_MS,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
)
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import (
    BE_GRID,
    BE_OFFSET_PCT,
    MH_SWING,
    SENS_DELTAS,
    SL_CAP_GRID,
    TP_MODE_GRID,
    count_active_knobs,
    eval_dv_fast,
    pre_resolve_entries_for_strategy,
)
from research.v3_plus61_orthogonal_lab.orthogonal_strategies import ORTHOGONAL_FAMILIES

LAB_DIR = REPO_ROOT / "research" / "v3_plus61_orthogonal_lab"
HOLD_START_TS = pd.Timestamp("2026-05-01T00:00:00Z")
TARGET_IDS = ("O2_ETH_H4_44", "O8_BTC_H6_176")


def _tag_ortho_sig(sig: pd.DataFrame, skey: str, disp: str, fam: str, gm: str = "M0") -> pd.DataFrame:
    out = sig.copy()
    out["strategy_key"] = skey
    out["combo_id"] = 0
    out["combo_name"] = disp
    out["display_id"] = disp
    out["source_group"] = "NEW_ORTHO"
    out["guard_mode"] = gm
    return out


def main() -> None:
    print("=== Loading canonical M1/M15/Funding & frozen 2 orthogonal specs ===")
    m1 = load_m1_arrays()
    m15_full = load_m15_frames()
    m15_dv = {sym: df.loc[df.index < HOLD_START_TS].copy() for sym, df in m15_full.items()}
    m15_ind = load_m15_indicators(m15_full)
    funding = load_funding_arrays()

    all_sel = json.loads((LAB_DIR / "selected_orthogonal_config.json").read_text(encoding="utf-8"))
    target_recs = [r for r in all_sel if r["display_id"] in TARGET_IDS]
    assert len(target_recs) == 2, f"Expected 2 target strategies, got {len(target_recs)}"

    frozen_cfg: dict[str, Any] = {
        "meta": {
            "scope": "Exit-management optimization only for O2_ETH_H4_44 & O8_BTC_H6_176 (100% trade retention)",
            "entry_and_guard_frozen": True,
            "selection_split": "DEV [2023-11-01, 2025-11-01) & VAL [2025-11-01, 2026-05-01) STRESS ONLY",
            "hold_transparency_note": "Owner selected top 2 of 4 orthogonal strategies after viewing Round 2 HOLD. Exit optimization runs strictly on m15_dv (< 2026-05-01 UTC) with zero HOLD access.",
            "be_offset_pct": BE_OFFSET_PCT,
        },
        "strategies": {},
    }
    rows_out: list[dict[str, Any]] = []

    for rec in target_recs:
        disp = str(rec["display_id"])
        fam = str(rec["family"])
        sym = str(rec["symbol"])
        tf = str(rec["timeframe"])
        gm = str(rec["guard_mode"])
        params = json.loads(rec["params_json"])
        skey = f"{sym}/{disp}"
        spec = {
            "strategy_key": skey,
            "display_id": disp,
            "family": fam,
            "symbol": sym,
            "timeframe": tf,
            "guard_mode": gm,
            "be_trigger_ratio": None,
            "max_bars_held": None,
            "params": params,
        }

        sig_dv = _tag_ortho_sig(ORTHOGONAL_FAMILIES[fam](sym, m15_dv, params), skey, disp, fam, gm)
        pre_res = pre_resolve_entries_for_strategy(sig_dv, gm, m1, m15_ind)
        bm = eval_dv_fast(
            sig_dv, spec,
            sl_max_cap=None, tp_mode="KEEP_RR", be_trigger_ratio=None, max_bars_held=None,
            pre_res=pre_res, m1=m1, funding=funding, m15_ind=m15_ind,
            profile="STRESS", m2m_step=1,
        )
        print(
            f"\nBASE {disp} ({sym}, {tf}, {gm}) | n={bm['trades']} | "
            f"DEV={bm['dev_net']:+.2f} VAL={bm['val_net']:+.2f} DV={bm['dv_net']:+.2f} | "
            f"M2M={bm['dv_m2m_dd']:.2f} R={bm['dv_ratio']:.2f} | max_sl={float(sig_dv['sl_pct'].max()):.4f}"
        )

        # Stage 1: fast grid (exact opt_new12_exit.py grid for H4/H6 swing)
        cap_tp_pairs: list[tuple[float | None, str]] = [(None, "KEEP_RR")]
        for cap in SL_CAP_GRID:
            if cap is not None:
                for tm in TP_MODE_GRID:
                    cap_tp_pairs.append((cap, tm))

        candidates_fast: list[dict[str, Any]] = []
        n_tested = 0
        for (cap, tm), be_r, mh in itertools.product(cap_tp_pairs, BE_GRID, MH_SWING):
            if cap is None and be_r is None and mh is None:
                continue
            if cap is not None and float(sig_dv["sl_pct"].max()) <= cap + 1e-12:
                continue
            n_tested += 1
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
            sens_nets: dict[str, float] = {}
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

        print(f"  tested={n_tested}, fast_pass={len(candidates_fast)}, verified_pass={len(verified_pool)}")
        if verified_pool:
            verified_pool.sort(key=lambda c: (-c["score"], c["knobs"]))
            chosen = verified_pool[0]
            changed = True
            reason = f"{chosen['gate']} | cap={chosen['cap']}({chosen['tm']}) | BE={chosen['be_r']} | MH={chosen['mh']}"
            print(
                f"  -> CHOSEN: {reason} | DEV={chosen['dev_net']:+.2f} VAL={chosen['val_net']:+.2f} "
                f"DV={chosen['dv_net']:+.2f} (d={chosen['dv_net']-bm['dv_net']:+.2f}) | "
                f"M2M={chosen['dv_m2m_dd']:.2f} (d={chosen['dv_m2m_dd']-bm['dv_m2m_dd']:+.2f}) | "
                f"sens_avg={chosen['sens']['avg_net']:.2f} n_ge={chosen['sens']['n_ge_base']}"
            )
        else:
            chosen = None
            changed = False
            reason = "NO_CANDIDATE_PASSED_DEV_VAL_GATE"
            print(f"  -> UNCHANGED ({reason})")

        entry_cfg = {
            "display_id": disp,
            "source_group": "NEW_ORTHO",
            "family": fam,
            "symbol": sym,
            "timeframe": tf,
            "guard_mode": gm,
            "base_be_trigger_ratio": None,
            "base_max_bars_held": None,
            "sl_max_cap": chosen["cap"] if chosen else None,
            "tp_mode": chosen["tm"] if chosen else "KEEP_RR",
            "be_trigger_ratio": chosen["be_r"] if chosen else None,
            "be_offset_pct": BE_OFFSET_PCT,
            "max_bars_held": chosen["mh"] if chosen else None,
            "changed": changed,
            "gate": chosen["gate"] if chosen else "UNCHANGED",
            "sensitivity": chosen["sens"] if chosen else {},
            "dv_stress_before": round(bm["dv_net"], 4),
            "dv_stress_after": round(chosen["dv_net"] if chosen else bm["dv_net"], 4),
            "dv_m2m_before": round(bm["dv_m2m_dd"], 4),
            "dv_m2m_after": round(chosen["dv_m2m_dd"] if chosen else bm["dv_m2m_dd"], 4),
            "params": params,
            "reason": reason,
        }
        frozen_cfg["strategies"][skey] = entry_cfg
        rows_out.append({
            "strategy_key": skey,
            "display_id": disp,
            "family": fam,
            "symbol": sym,
            "timeframe": tf,
            "changed": changed,
            "gate": entry_cfg["gate"],
            "sl_max_cap": entry_cfg["sl_max_cap"],
            "tp_mode": entry_cfg["tp_mode"],
            "be_trigger_ratio": entry_cfg["be_trigger_ratio"],
            "max_bars_held": entry_cfg["max_bars_held"],
            "dev_before": round(bm["dev_net"], 4),
            "dev_after": round(chosen["dev_net"] if chosen else bm["dev_net"], 4),
            "val_before": round(bm["val_net"], 4),
            "val_after": round(chosen["val_net"] if chosen else bm["val_net"], 4),
            "dv_before": round(bm["dv_net"], 4),
            "dv_after": round(chosen["dv_net"] if chosen else bm["dv_net"], 4),
            "m2m_before": round(bm["dv_m2m_dd"], 4),
            "m2m_after": round(chosen["dv_m2m_dd"] if chosen else bm["dv_m2m_dd"], 4),
            "reason": reason,
        })

    (LAB_DIR / "opt_new2_exit_config.json").write_text(
        json.dumps(frozen_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    pd.DataFrame(rows_out).to_csv(LAB_DIR / "opt_new2_exit_results.csv", index=False)
    print(f"\nSaved opt_new2_exit_config.json & opt_new2_exit_results.csv in {LAB_DIR}")


if __name__ == "__main__":
    main()
