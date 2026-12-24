"""Verify harness parity against official P3_PLUS49_GUARD17 baseline."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(r"D:\AutoTrade_dashboard_monthly")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.v3_plus49_opt_and_new_lab.backtest_harness import (
    CACHE_DIR,
    LAB_DIR,
    OFFICIAL_DIR,
    compute_exact_m2m_dd,
    evaluate_trades_split,
    load_funding_arrays,
    load_m1_arrays,
    load_m15_frames,
    load_m15_indicators,
    simulate_signals,
)


def main() -> None:
    sigs = pd.read_parquet(CACHE_DIR / "baseline_signals_49.parquet")
    m1 = load_m1_arrays()
    m15 = load_m15_frames()
    m15_ind = load_m15_indicators(m15)
    funding = load_funding_arrays()

    off_port = pd.read_csv(OFFICIAL_DIR / "PORTFOLIO_SUMMARY.csv").set_index("profile")
    off_ps = pd.read_csv(OFFICIAL_DIR / "PER_STRATEGY.csv")

    for prof in ("IDEAL", "BASE", "STRESS"):
        trades = simulate_signals(
            sigs,
            m1_by_sym=m1,
            funding_by_sym=funding,
            m15_ind_by_sym=m15_ind,
            profile=prof,
        )
        sp = evaluate_trades_split(trades, m1, include_hold=True, compute_m2m=True, m2m_step=1)
        off = off_port.loc[prof]
        print(f"\n=== {prof} PORTFOLIO PARITY ===")
        print(
            f"  Official: trades={int(off['trades'])} net={off['net_own']:.2f} pf={off['profit_factor']:.3f} "
            f"cDD={off['closed_dd']:.2f} m2mDD={off['m2m_dd']:.2f} streak={int(off['max_sl_streak'])} "
            f"DEV={off['dev_net']:.2f} VAL={off['val_net']:.2f} HOLD={off['hold_net']:.2f}"
        )
        f = sp["full"]
        print(
            f"  Harness : trades={f['trades']} net={f['net_own']:.2f} pf={f['profit_factor']:.3f} "
            f"cDD={f['closed_dd']:.2f} m2mDD={f['m2m_dd']:.2f} streak={f['max_sl_streak']} "
            f"DEV={sp['dev']['net_own']:.2f} VAL={sp['val']['net_own']:.2f} HOLD={sp['hold']['net_own']:.2f}"
        )
        diff_pct = (f["net_own"] - off["net_own"]) / off["net_own"] * 100.0
        tr_diff_pct = (f["trades"] - off["trades"]) / off["trades"] * 100.0
        print(f"  Delta   : trades={tr_diff_pct:+.3f}% net={diff_pct:+.3f}%")

        if prof == "STRESS":
            # Per-strategy diff check
            off_s = off_ps.loc[off_ps["profile"].eq("STRESS")].set_index("strategy_key")
            rows = []
            for skey, grp in trades.groupby("strategy_key"):
                o = off_s.loc[skey]
                rows.append({
                    "strategy_key": skey,
                    "display_id": o["display_id"],
                    "source_group": o["source_group"],
                    "off_trades": int(o["trades"]),
                    "har_trades": int(len(grp)),
                    "off_net": float(o["net_own"]),
                    "har_net": float(grp["pnl_own_entry"].sum()),
                    "diff_net": float(grp["pnl_own_entry"].sum() - o["net_own"]),
                    "diff_tr": int(len(grp) - o["trades"]),
                })
            ddf = pd.DataFrame(rows).sort_values("diff_net")
            ddf.to_csv(LAB_DIR / "baseline_parity_stress.csv", index=False)
            print("  Worst 8 per-strategy diffs (STRESS):")
            print(ddf.reindex(ddf["diff_net"].abs().sort_values(ascending=False).index).head(8).to_string(index=False))


if __name__ == "__main__":
    main()
