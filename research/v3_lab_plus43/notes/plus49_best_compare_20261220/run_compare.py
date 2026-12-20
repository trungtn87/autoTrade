"""Local offline lab verification: compare distilled best filters on PLUS49 (50x).

Strictly offline research:
- Reads local M1/funding/signal files only.
- Writes outputs ONLY inside this local note folder.
- Does NOT touch live code, AutoTrade_dashboard_monthly, DB, or network.

Candidates compared (same frozen 7,476 signals, Guard17, FILL_C, CONSERVATIVE, 50x):
- BASE:        P3_PLUS49_GUARD17 unchanged
- D6:          Cross-asset BTC-ETH veto (frozen from DEV in Report 1; 7 combos)
- C1_NOSUN:    Skip Sunday UTC signals for ETH/C1 (from Report 2)
- D6_C1_NOSUN: Combined D6 + ETH/C1 NO_SUN
- D6_TV12:     Combined D6 + BTC/TV12 VOL180
Tested under BOTH cost profiles: BASE (2 bps slip) and STRESS (5 bps slip).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
NOTES = HERE.parent
SEVEN = NOTES / "seven_filters"
R1 = NOTES / "plus49_base_b69b9543"
R2 = NOTES / "plus49_p3_b69b9543_20261220"

sys.path.insert(0, str(SEVEN))
sys.path.insert(0, str(R1))

from replay import (  # noqa: E402
    COINS,
    DATES,
    END,
    GUARD17_MODES,
    M15_MS,
    MIN,
    PERIODS,
    ROOT,
    START,
    load_data,
    save_json,
    sha,
    signal_list,
)
from baseline49 import OFF, sources, verify  # noqa: E402
from accounting import bootstrap, maxdd, m2m  # noqa: E402
from autotrade_v3.data_layer import DataLayer  # noqa: E402
from autotrade_v3.engine.candle_loader import resample_m1_to_timeframe  # noqa: E402
from autotrade_v3.execution_guard.backtest_adapter import FILL_POLICY_C, run_guard_backtest  # noqa: E402


OVER_BUDGET_TV = {"BTC/TV03", "BTC/TV21", "BTC/TV27", "BTC/TV28", "ETH/TV31"}


def compute_c1_nosun_drops(src: pd.DataFrame) -> set[str]:
    """Skip ETH/C1 signals whose closed-bar decision timestamp (signal_close_ms + 1) falls on Sunday UTC."""
    c1 = src.loc[src["key"] == "ETH/C1"]
    assert len(c1) > 0
    dow = pd.to_datetime(c1["signal_close_ms"] + 1, unit="ms", utc=True).dt.dayofweek
    return set(c1.loc[dow == 6, "signal_id"].tolist())


def compute_tv12_vol180_drops(src: pd.DataFrame) -> set[str]:
    """Recompute VOL180 causally from closed BTC M15 bars (volume / SMA20(volume) <= 1.80)."""
    layer = DataLayer()
    raw = layer.query_m1("BTC-USDT", DATES[0], DATES[-1])
    m15 = resample_m1_to_timeframe(raw.drop(columns="provider"), 15)
    open_ms = (m15.index.tz_convert("UTC") if m15.index.tz is not None else m15.index.tz_localize("UTC"))
    close_ms = open_ms.astype("datetime64[ms, UTC]").view("int64") + M15_MS - 1
    vol = m15["volume"].astype(float).to_numpy()
    sma20 = pd.Series(vol).rolling(20, min_periods=20).mean().to_numpy()
    ratio = np.where((sma20 > 0) & np.isfinite(sma20), vol / sma20, np.nan)
    idx_map = {int(c): i for i, c in enumerate(close_ms)}

    tv12 = src.loc[src["key"] == "BTC/TV12"]
    assert len(tv12) > 0
    drops: set[str] = set()
    for r in tv12.itertuples():
        i = idx_map[int(r.signal_close_ms)]
        rv = float(ratio[i])
        assert np.isfinite(rv), f"Non-finite vol ratio for {r.signal_id}"
        if rv > 1.80:
            drops.add(r.signal_id)
    return drops


def run_engine(src: pd.DataFrame, arrays, bars, funding, profile: str) -> tuple[pd.DataFrame, dict]:
    result = run_guard_backtest(
        mode="M0",
        signals=signal_list(src),
        arrays_by_sym=arrays,
        m15_by_sym=bars,
        profile=profile,
        funding_tbl=funding,
        mode_by_strategy_key=GUARD17_MODES,
        fill_policy=FILL_POLICY_C,
        allow_multiple_per_combo=True,
        initial_equity=1000.0,
        notional_per_trade=100.0,
        leverage_btc=50,
        leverage_eth=50,
        ambiguity_policy="CONSERVATIVE",
        record_snapshots=False,
    )
    sim = result.sim_result
    assert not sim.skipped_signals and not sim.rejected_signals
    summary = sim.summary_dict
    assert summary["accounting_invariant"]["passed"]
    trades = pd.DataFrame([t.to_dict() for t in sim.trades]).set_index("signal_id").sort_index()
    trades["known"] = trades["exit_time_ms"] + MIN
    key_map = src.set_index("signal_id")["key"]
    trades["key"] = key_map.loc[trades.index]
    return trades, summary


def streak_metrics(df: pd.DataFrame) -> tuple[int, int, int, float]:
    """Return (sl15_count, sl15_pct, max_loss_streak, loss_pairs) matching Report 2 conventions."""
    if df.empty:
        return 0, 0.0, 0, 0
    s = df.sort_values(["exit_time_ms", "entry_time_ms", "trade_id"])
    dur_min = (s["exit_time_ms"].to_numpy() - s["entry_time_ms"].to_numpy()) // MIN
    # Report 2: SL within first 15 M1 bars inclusive of entry bar => duration <= 14 min
    sl15 = int(((s["exit_reason"].to_numpy() == "SL") & (dur_min <= 14)).sum())
    sl15_pct = 100.0 * sl15 / len(s)
    losses = (s["pnl_own_entry"].to_numpy() <= 0).astype(int)
    max_streak = 0
    cur = 0
    loss_pairs = 0
    prev = 0
    for x in losses:
        if x == 1:
            cur += 1
            if cur > max_streak:
                max_streak = cur
            if prev == 1:
                loss_pairs += 1
        else:
            cur = 0
        prev = x
    return sl15, sl15_pct, max_streak, loss_pairs


def closed_dd_p3(df: pd.DataFrame) -> float:
    if df.empty:
        return 0.0
    pnl = df.sort_values(["exit_time_ms", "trade_id"])["pnl_own_entry"].to_numpy()
    cum = pnl.cumsum()
    return float(np.max(np.maximum.accumulate(cum) - cum))


def closed_dd_incl_start(df: pd.DataFrame) -> float:
    if df.empty:
        return 0.0
    pnl = df.sort_values(["exit_time_ms", "trade_id"])["pnl_own_entry"].to_numpy()
    return maxdd(np.r_[0.0, pnl.cumsum()])


def lowo_sensitivity(base_sub: pd.DataFrame, cand_sub: pd.DataFrame) -> dict:
    """Leave-one-UTC-week-out sensitivity on delta WR and delta PnL."""
    # Group by ISO UTC week start of entry_time_ms
    b_wk = (base_sub["entry_time_ms"] // (7 * 86400 * 1000)).to_numpy()
    c_wk = (cand_sub["entry_time_ms"] // (7 * 86400 * 1000)).to_numpy()
    weeks = sorted(set(b_wk.tolist()))
    pos_both = 0
    min_dwr = np.inf
    min_dpnl = np.inf
    for w in weeks:
        b = base_sub.loc[b_wk != w]
        c = cand_sub.loc[c_wk != w]
        dwr = 100.0 * ((c["pnl_own_entry"] > 0).mean() - (b["pnl_own_entry"] > 0).mean())
        dpnl = float(c["pnl_own_entry"].sum() - b["pnl_own_entry"].sum())
        if dwr > 0 and dpnl > 0:
            pos_both += 1
        min_dwr = min(min_dwr, dwr)
        min_dpnl = min(min_dpnl, dpnl)
    return {
        "weeks_tested": len(weeks),
        "weeks_pos_both": pos_both,
        "min_dwr": float(min_dwr),
        "min_dpnl": float(min_dpnl),
    }


def main() -> None:
    print("Verifying official PLUS49 manifest and inputs...", flush=True)
    verify()
    src = sources()

    # Load frozen D6 decisions from Report 1
    d6_dec = pd.read_parquet(R1 / "decisions_PLUS49.parquet")
    d6_drop = set(d6_dec.index[d6_dec["omit_D6"]].tolist())
    d6_keys = sorted(d6_dec.loc[d6_dec["omit_D6"], "key"].unique().tolist())

    # Independently recompute ETH/C1 NO_SUN and BTC/TV12 VOL180 drops causally
    c1_nosun_drop = compute_c1_nosun_drops(src)
    tv12_drop = compute_tv12_vol180_drops(src)

    # Parity check against Report 2 VOL180.parquet on filled BASE trades
    r2_base = pd.read_parquet(R2 / "BASE.parquet")
    r2_vol = pd.read_parquet(R2 / "VOL180.parquet")
    r2_tv12_base = set(r2_base.loc[r2_base["display_id"] == "TV12", "signal_id"])
    r2_tv12_vol = set(r2_vol.loc[r2_vol["display_id"] == "TV12", "signal_id"])
    r2_tv12_drop_filled = r2_tv12_base - r2_tv12_vol
    assert (tv12_drop & r2_tv12_base) == r2_tv12_drop_filled, "TV12 VOL180 mismatch vs Report 2!"
    assert len(d6_drop & tv12_drop) == 0, "Unexpected overlap between D6 and TV12 VOL180!"
    assert len(d6_drop & c1_nosun_drop) == 0, "Unexpected overlap between D6 and ETH/C1 NO_SUN!"
    assert len(tv12_drop & c1_nosun_drop) == 0, "Unexpected overlap between TV12 and ETH/C1 NO_SUN!"
    assert len(set(d6_keys) & OVER_BUDGET_TV) == 0, "D6 touches over-budget TV combo!"
    assert "BTC/TV12" not in OVER_BUDGET_TV
    assert "ETH/C1" not in OVER_BUDGET_TV

    # Check forward BingX candles availability
    forward_info = json.loads((R2 / "INPUTS.json").read_text(encoding="utf8"))["bingx_forward"]

    print(
        f"D6 drop signals: {len(d6_drop)} (combos={d6_keys}) | "
        f"C1 NO_SUN drop signals: {len(c1_nosun_drop)} | "
        f"TV12 VOL180 drop signals: {len(tv12_drop)} (filled drop={len(r2_tv12_drop_filled)}) | "
        f"overlaps=0",
        flush=True,
    )

    arrays, bars, funding, hashes = load_data()

    candidates = {
        "BASE": set(),
        "D6": d6_drop,
        "C1_NOSUN": c1_nosun_drop,
        "D6_C1_NOSUN": d6_drop | c1_nosun_drop,
        "D6_TV12": d6_drop | tv12_drop,
    }

    rows = []
    boot_rows = []
    lowo_rows = []
    replay_meta = {}
    cap44_rows = []

    for profile in ("BASE", "STRESS"):
        base_trades = None
        base_metrics = {}
        for name, drop_set in candidates.items():
            sub_src = src.loc[~src["signal_id"].isin(drop_set)].copy()
            print(f"Running engine: profile={profile} candidate={name} signals={len(sub_src)}...", flush=True)
            trades, summary = run_engine(sub_src, arrays, bars, funding, profile)
            eq, net_eq = m2m(trades, arrays, funding)
            replay_meta[f"{profile}__{name}"] = {
                "signals": int(len(sub_src)),
                "trades": int(len(trades)),
                "peak_margin_usd": float(summary["peak_used_margin_usd"]),
                "m2m_dd_engine": float(summary["m2m_max_drawdown_dollars"]),
                "final_equity_engine": float(summary["final_equity"]),
                "signed_funding_total_usd": float(summary["signed_funding_total_usd"]),
                "accounting_passed": bool(summary["accounting_invariant"]["passed"]),
                "cost_profile_hash": summary["cost_profile_hash"],
            }
            if name == "BASE":
                base_trades = trades
                # Verify parity with Report 1 BASE on BASE profile
                if profile == "BASE":
                    r1_t = pd.read_parquet(R1 / "trades50.parquet")
                    assert len(trades) == len(r1_t) == 7405
                    assert abs(trades["pnl_own_entry"].sum() - r1_t["pnl_own_entry"].sum()) < 1e-8

            all_splits = {**PERIODS, "3Y": (START, END)}
            for split, (s_ms, e_ms) in all_splits.items():
                i, j = (s_ms - START) // MIN, (e_ms - START) // MIN
                df_s = trades.loc[(trades["entry_time_ms"] >= s_ms) & (trades["entry_time_ms"] < e_ms)]
                sl15, sl15_pct, streak, loss_pairs = streak_metrics(df_s)
                rec = {
                    "profile": profile,
                    "candidate": name,
                    "split": split,
                    "n": int(len(df_s)),
                    "wins": int((df_s["pnl_own_entry"] > 0).sum()),
                    "wr": float(100.0 * (df_s["pnl_own_entry"] > 0).mean()),
                    "pnl": float(df_s["pnl_own_entry"].sum()),
                    "dd_closed": closed_dd_p3(df_s),
                    "dd_closed_incl_start": closed_dd_incl_start(df_s),
                    "m2m_dd": float(maxdd(eq[i:j])),
                    "m2m_dd_with_funding": float(maxdd(net_eq[i:j])),
                    "sl15": sl15,
                    "sl15_pct": sl15_pct,
                    "streak": streak,
                    "loss_pairs": loss_pairs,
                    "fees": float(df_s["fee_total"].sum()),
                    "slippage": float(df_s["slippage_cost"].sum()),
                    "funding": float(df_s["funding_cost"].sum()),
                    "peak_margin": float(summary["peak_used_margin_usd"]) if split == "3Y" else np.nan,
                }
                if name == "BASE":
                    base_metrics[split] = rec
                    rec.update(
                        retention=100.0,
                        dwr=0.0,
                        dpnl=0.0,
                        ddd_closed=0.0,
                        dm2m_dd=0.0,
                        sl_avoided=0,
                        tp_lost=0,
                        pass_split=False,
                    )
                else:
                    b = base_metrics[split]
                    b_df = base_trades.loc[
                        (base_trades["entry_time_ms"] >= s_ms) & (base_trades["entry_time_ms"] < e_ms)
                    ]
                    rec.update(
                        retention=100.0 * rec["n"] / b["n"],
                        dwr=rec["wr"] - b["wr"],
                        dpnl=rec["pnl"] - b["pnl"],
                        ddd_closed=rec["dd_closed"] - b["dd_closed"],
                        dm2m_dd=rec["m2m_dd"] - b["m2m_dd"],
                        sl_avoided=int((b_df["exit_reason"] == "SL").sum() - (df_s["exit_reason"] == "SL").sum()),
                        tp_lost=int((b_df["exit_reason"] == "TP").sum() - (df_s["exit_reason"] == "TP").sum()),
                    )
                    rec["pass_split"] = bool(
                        rec["retention"] >= 70.0
                        and rec["dwr"] > 0.0
                        and rec["dpnl"] > 1e-9
                        and rec["ddd_closed"] <= 1e-7
                        and rec["dm2m_dd"] <= 1e-7
                    )
                    if split in ("VAL", "HOLDOUT"):
                        ci = bootstrap(base_trades, trades, s_ms, e_ms)
                        boot_rows.append({"profile": profile, "candidate": name, "split": split, **ci})
                        lw = lowo_sensitivity(b_df, df_s)
                        lowo_rows.append({"profile": profile, "candidate": name, "split": split, **lw})
                rows.append(rec)

            # CAP44 sanity check (excluding 5 over-budget TV combos) from trade ledger (linear w/ 0 rejects)
            if profile == "BASE":
                c44 = trades.loc[~trades["key"].isin(OVER_BUDGET_TV)]
                eq44, _ = m2m(c44, arrays, funding)
                for split, (s_ms, e_ms) in all_splits.items():
                    i, j = (s_ms - START) // MIN, (e_ms - START) // MIN
                    df_s = c44.loc[(c44["entry_time_ms"] >= s_ms) & (c44["entry_time_ms"] < e_ms)]
                    cap44_rows.append({
                        "candidate": name,
                        "split": split,
                        "n": int(len(df_s)),
                        "wr": float(100.0 * (df_s["pnl_own_entry"] > 0).mean()),
                        "pnl": float(df_s["pnl_own_entry"].sum()),
                        "dd_closed": closed_dd_p3(df_s),
                        "m2m_dd": float(maxdd(eq44[i:j])),
                    })

    df = pd.DataFrame(rows)
    df_boot = pd.DataFrame(boot_rows)
    df_lowo = pd.DataFrame(lowo_rows)
    df_cap44 = pd.DataFrame(cap44_rows)

    # Save CSVs & metadata
    df.to_csv(HERE / "comparison.csv", index=False)
    df_boot.to_csv(HERE / "bootstrap.csv", index=False)
    df_lowo.to_csv(HERE / "lowo.csv", index=False)
    df_cap44.to_csv(HERE / "cap44_check.csv", index=False)

    # Per-combo delta summary for D6 and TV12 (BASE profile, VAL/HOLDOUT)
    save_json(
        HERE / "meta.json",
        {
            "run_baseline": "V3PLUS49_OFFICIAL__P3_PLUS49_GUARD17__BASE",
            "research_commit": "b69b95438e9cc8badf7766d1ae258316a1fbae7e",
            "m1_hashes": hashes,
            "d6_enabled_keys": d6_keys,
            "d6_drop_signals": len(d6_drop),
            "c1_nosun_drop_signals": len(c1_nosun_drop),
            "tv12_vol180_drop_signals": len(tv12_drop),
            "tv12_vol180_filled_drop": len(r2_tv12_drop_filled),
            "overlap_d6_tv12": len(d6_drop & tv12_drop),
            "overlap_d6_c1_nosun": len(d6_drop & c1_nosun_drop),
            "overlap_tv12_c1_nosun": len(tv12_drop & c1_nosun_drop),
            "over_budget_tv": sorted(OVER_BUDGET_TV),
            "signal_ledger_max_utc": str(pd.to_datetime(src["signal_close_ms"].max(), unit="ms", utc=True)),
            "bingx_forward_candles": forward_info,
            "note_forward": "SIGNAL_LEDGER ends 2026-10-31; forward BingX M1 candles (2026-11-01..2026-12-02) have no precomputed signals in SIGNAL_LEDGER.",
            "replay_meta": replay_meta,
            "script_sha256": sha(HERE / "run_compare.py"),
        },
    )

    print("\n=== SUMMARY (VAL / HOLDOUT / 3Y) ===", flush=True)
    cols = ["profile", "candidate", "split", "n", "wr", "dwr", "pnl", "dpnl", "dd_closed", "ddd_closed", "m2m_dd", "dm2m_dd", "sl15", "streak", "loss_pairs", "pass_split"]
    print(df[df["split"].isin(["DEV", "VAL", "HOLDOUT", "3Y"])][cols].to_string(index=False), flush=True)
    print("\n=== BOOTSTRAP 95% CI ===", flush=True)
    print(df_boot.to_string(index=False), flush=True)
    print("\n=== LEAVE-ONE-WEEK-OUT ===", flush=True)
    print(df_lowo.to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
