"""Full 3-year portfolio evaluation comparing Option 3 before vs after exit optimization
and TV04-baseline variant across IDEAL, BASE, and STRESS (exact 1m M2M DD).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    FULL_END_MS,
    LAB_DIR,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    simulate_signals,
)
from research.v3_plus49_opt_and_new_lab.evaluate_final_portfolio import (
    build_ict6_signals_full,
    generate_new_strategy_signals,
    simulate_opt_existing_49,
    summarize_portfolio,
)
from research.v3_plus49_opt_and_new_lab.opt_new12_exit import (
    apply_exit_params,
    load_all_new12_specs,
)
from research.v3_plus49_opt_and_new_lab.opt_prune23_tv20 import (
    build_causal_filter_frame,
)


def main() -> None:
    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()
    base_sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")

    p43_cfg = json.loads((LAB_DIR / "opt_prune23_tv20_config.json").read_text(encoding="utf-8"))
    ict_cfg = json.loads((LAB_DIR / "opt_ict6_config.json").read_text(encoding="utf-8"))
    new_exit_cfg = json.loads((LAB_DIR / "opt_new12_exit_config.json").read_text(encoding="utf-8"))

    # Copy of p43_cfg with TV04 reverted to baseline
    p43_cfg_tv04base = json.loads(json.dumps(p43_cfg))
    tv04_key = "BTC-USDT/31004"
    if tv04_key in p43_cfg_tv04base["strategies"]:
        s = p43_cfg_tv04base["strategies"][tv04_key]
        p43_cfg_tv04base["strategies"][tv04_key] = {
            **s,
            "guard_mode": s.get("base_guard_mode", "M3"),
            "tp_mult": 1.0,
            "sl_mult": 1.0,
            "be_trigger_ratio": None,
            "be_offset_pct": None,
            "max_bars_held": None,
            "filter_name": "NONE",
            "changed": False,
            "reason": "REVERTED_TO_BASELINE_DIAGNOSTIC",
        }

    filter_frames = {sym: build_causal_filter_frame(m15[sym]) for sym in ("BTC-USDT", "ETH-USDT")}
    ict_sigs_opt = build_ict6_signals_full(m15, ict_cfg)
    all_specs = load_all_new12_specs()
    sig_full_map = {
        str(spec["strategy_key"]): generate_new_strategy_signals(spec, m15[str(spec["symbol"])], src_tag)
        for src_tag, spec in all_specs
    }

    rows: list[dict[str, Any]] = []
    for prof in ("IDEAL", "BASE", "STRESS"):
        p0 = simulate_signals(
            base_sigs, m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
            profile=prof, end_ms_exclusive=FULL_END_MS,
        )
        p1 = simulate_opt_existing_49(
            base_sigs, p43_cfg, ict_sigs_opt, filter_frames,
            m1=m1, funding=funding, m15_ind=m15_ind, profile=prof,
        )
        p1_tv04 = simulate_opt_existing_49(
            base_sigs, p43_cfg_tv04base, ict_sigs_opt, filter_frames,
            m1=m1, funding=funding, m15_ind=m15_ind, profile=prof,
        )

        p2_bef_parts = []
        p2_aft_parts = []
        for _, spec in all_specs:
            skey = str(spec["strategy_key"])
            sig = sig_full_map[skey]
            gm = str(spec["guard_mode"])
            ec = new_exit_cfg["strategies"][skey]

            tb = simulate_signals(
                apply_exit_params(
                    sig, sl_max_cap=None, tp_mode="KEEP_RR",
                    be_trigger_ratio=spec.get("be_trigger_ratio"),
                    be_offset_pct=float(spec.get("be_offset_pct") or 0.0012),
                    max_bars_held=spec.get("max_bars_held"),
                ),
                m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof, guard_modes_by_key={skey: gm},  # type: ignore[dict-item]
                be_offset_pct=float(spec.get("be_offset_pct") or 0.0012),
                end_ms_exclusive=FULL_END_MS,
            )
            ta = simulate_signals(
                apply_exit_params(
                    sig, sl_max_cap=ec["sl_max_cap"], tp_mode=ec["tp_mode"],
                    be_trigger_ratio=ec["be_trigger_ratio"],
                    be_offset_pct=float(ec["be_offset_pct"]),
                    max_bars_held=ec["max_bars_held"],
                ),
                m1_by_sym=m1, funding_by_sym=funding, m15_ind_by_sym=m15_ind,
                profile=prof, guard_modes_by_key={skey: gm},  # type: ignore[dict-item]
                be_offset_pct=float(ec["be_offset_pct"]),
                end_ms_exclusive=FULL_END_MS,
            )
            if not tb.empty:
                p2_bef_parts.append(tb)
            if not ta.empty:
                p2_aft_parts.append(ta)

        p2_bef = pd.concat(p2_bef_parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p2_aft = pd.concat(p2_aft_parts, ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p3_bef = pd.concat([p1, p2_bef], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p3_aft = pd.concat([p1, p2_aft], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)
        p3_aft_tv04 = pd.concat([p1_tv04, p2_aft], ignore_index=True).sort_values(["entry_time_ms", "strategy_key"]).reset_index(drop=True)

        print(f"\n=== {prof} ===")
        for name, df in (
            ("P0_BASELINE_PLUS49", p0),
            ("P1_OPT_EXISTING_49", p1),
            ("P1_OPT_49_TV04BASE", p1_tv04),
            ("P2_NEW12_BEFORE", p2_bef),
            ("P2_NEW12_AFTER", p2_aft),
            ("P3_BEFORE", p3_bef),
            ("P3_AFTER", p3_aft),
            ("P3_AFTER_TV04BASE", p3_aft_tv04),
        ):
            r = summarize_portfolio(name, df, m1, prof)
            rows.append(r)
            print(
                f"  {name:20s} | n={r['full_trades']:4d} | FULL={r['full_net']:7.2f} (PF {r['full_pf']:.3f}) "
                f"| cDD={r['full_closed_dd']:6.2f} m2m={r['full_m2m_dd']:6.2f} R={r['full_net_over_m2m']:5.2f} "
                f"| margin={r['peak_margin']:4.0f} legs={r['peak_concurrent_legs']:2d} "
                f"| DEV={r['dev_net']:7.2f} VAL={r['val_net']:6.2f} HOLD={r['hold_net']:6.2f} (PF {r['hold_pf']:.2f})"
            )

    pd.DataFrame(rows).to_csv(LAB_DIR / "P3_EXIT_OPT_COMPARISON.csv", index=False)
    print("\nSaved P3_EXIT_OPT_COMPARISON.csv")


if __name__ == "__main__":
    main()
