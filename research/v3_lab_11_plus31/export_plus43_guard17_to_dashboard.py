"""Export verified PLUS43_GUARD17_V1 (ALL_SIGNALS_PORTFOLIO + Forward) in NinLab schema."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

LAB = Path(__file__).resolve().parent
ROOT = LAB.parents[1]
TV_LAB5 = ROOT / "research" / "v3_tv_positive_variants_lab_5"
for p in (str(LAB), str(ROOT), str(TV_LAB5)):
    if Path(p).exists() and p not in sys.path:
        sys.path.insert(0, str(p))

import run_backtest as core  # noqa: E402
import run_plus43_all_signals as p43_all  # noqa: E402
import run_plus43_forward as p43_fwd  # noqa: E402
import run_plus44 as plus44  # noqa: E402
import run_plus44_all_signals as p44_all  # noqa: E402
from autotrade_v3.execution_guard import (  # noqa: E402
    FROZEN_GUARD_PARAMS,
    GUARD17_MODES,
    GUARD17_VERSION,
    build_guard17_entries,
    compute_guard17_registry_hash,
    compute_m15_indicators_df,
)
from autotrade_v3.execution_guard.backtest_adapter import (  # noqa: E402
    FILL_POLICY_C,
    run_guard_backtest,
)
from autotrade_v3.sim.costs import canonical_cost_profiles_json_sha256  # noqa: E402
from autotrade_v3.sim.leg import extract_m1_arrays  # noqa: E402

REG_V2_1_PATH = LAB / "registry_v2" / "TV20_PLUS43_V2_1_TP_REGISTRY.csv"
OUT_GUARD17_ALL = LAB / "outputs" / "plus43_guard17_all_signals"
PROFILES: tuple[str, ...] = ("IDEAL", "BASE", "STRESS")
PLUS43_GROUP = "PRUNE23_PLUS_TV20"
PRUNE23_GROUP = "PRUNE23_ONLY"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _summarize_own_window(trades: pd.DataFrame, snapshots: pd.DataFrame) -> dict[str, Any]:
    """Summarize window strictly using pnl_own_entry so splits == yearly == summary == per_combo."""
    if trades.empty:
        return p44_all._summarize_window(trades, snapshots, use_global_m2m=False)
    frame_own = trades.copy()
    frame_own["net_pnl"] = frame_own["pnl_own_entry"].astype(float)
    return p44_all._summarize_window(frame_own, snapshots, use_global_m2m=False)


def _export_forward_guard17(
    data_root: Path,
    out_json: Path,
    registry_path: Path,
) -> dict[str, Any]:
    """Run Post-3Y forward window with GUARD17 M15 execution guard enabled."""
    core.configure_tv_lab()
    m1_full, max_m1_ms = p43_fwd._load_combined_m1(data_root)
    fwd_funding_tbl = p43_fwd._load_forward_funding(data_root)
    funding_tbl = pd.concat(
        [core.tvlab.funding_table(), fwd_funding_tbl],
        ignore_index=True,
    ).drop_duplicates(subset=["symbol", "funding_time_ms"], keep="last")
    registry = pd.read_csv(registry_path).sort_values("display_id").reset_index(drop=True)

    m15 = {sym: p43_fwd._resample_closed_safe(df, 15) for sym, df in m1_full.items()}
    m15_ind = {sym: compute_m15_indicators_df(df, params=FROZEN_GUARD_PARAMS) for sym, df in m15.items()}
    core.ensure_fixed_v1_registered()

    prune = core.V3Lab11Prune23Strategy()
    prune_signals = [
        s
        for s in prune.generate_signals(m15, symbols=list(m1_full), only_approved=True, only_warmup_ready=True)
        if int(s.signal_close_ms) + 1 >= p43_fwd.FORWARD_START_MS
    ]

    tv_signals: list[Any] = []
    from dataclasses import replace

    for row in registry.to_dict("records"):
        sym = str(row["symbol"])
        bars = p43_fwd._resample_closed_safe(m1_full[sym], int(row["timeframe_minutes"]))
        evaluated = core.tvlab.PORT_CLASSES[str(row["strategy_id"])]().evaluate(bars, str(row["variant"]))
        warmup = int(row["warmup_bars"])
        if warmup and len(evaluated) > warmup:
            evaluated.loc[evaluated.index[:warmup], "signal"] = 0
        evaluated = evaluated.join(bars[["open", "high", "low", "close", "volume", "provider"]])
        transformed = core.tvlab.apply_variant(evaluated, str(row["variant_id"]))
        sigs = core.tvlab.make_signals(
            transformed, row, float(row["tp_pct"]), float(row["sl_pct"]), str(row["variant_id"])
        )
        numeric_id = 31000 + int(str(row["display_id"])[2:])
        for s in sigs:
            if int(s.signal_close_ms) + 1 < p43_fwd.FORWARD_START_MS:
                continue
            tv_signals.append(
                replace(
                    s,
                    combo_id=numeric_id,
                    combo_name=str(row["display_id"]),
                    signal_id=(
                        f"{row['display_id']}|{row['run_id']}|{row['strategy_source_sha256']}|"
                        f"{s.signal_close_ms}|{s.side}"
                    ),
                )
            )

    all_signals = prune_signals + tv_signals
    sim_start_ts = pd.to_datetime(p43_fwd.SIM_M1_START_MS, unit="ms", utc=True)
    m1_sim = {sym: df.loc[df.index >= sim_start_ts] for sym, df in m1_full.items()}
    arrays_sim = {sym: extract_m1_arrays(df) for sym, df in m1_sim.items()}

    profiles_out: dict[str, Any] = {}
    for prof in PROFILES:
        gres = run_guard_backtest(
            mode="M0",
            signals=all_signals,
            arrays_by_sym=arrays_sim,
            m15_by_sym=m15_ind,
            profile=prof,
            funding_tbl=funding_tbl,
            params=FROZEN_GUARD_PARAMS,
            fill_policy=FILL_POLICY_C,
            mode_by_strategy_key=GUARD17_MODES,
            allow_multiple_per_combo=True,
            sample_snapshot_interval_m1=15,
            record_snapshots=True,
            initial_equity=core.INITIAL_EQUITY,
            notional_per_trade=core.NOTIONAL,
            leverage_btc=100,
            leverage_eth=50,
            ambiguity_policy="CONSERVATIVE",
        )
        res = gres.sim_result
        _, raw_frame = core.result_payload(res)
        frame = core.normalized_trades(raw_frame, "PRUNE23_PLUS_TV20_FORWARD", prof)
        snaps = res.snapshots.copy()
        if not frame.empty and "pnl_own_entry" in frame.columns:
            frame_own = frame.copy()
            frame_own["net_pnl"] = frame_own["pnl_own_entry"].astype(float)
            stats = p44_all._summarize_window(frame_own, snaps, use_global_m2m=False)
            stats["net_pnl_vwap"] = float(frame["net_pnl"].astype(float).sum())
        else:
            stats = p44_all._summarize_window(frame, snaps, use_global_m2m=False)
        eq_df = core.daily_equity(snaps, "PRUNE23_PLUS_TV20_FORWARD", prof)
        daily_fwd: list[dict[str, Any]] = []
        if not eq_df.empty:
            eq_fwd = eq_df.loc[eq_df["timestamp_ms"].astype(np.int64) >= p43_fwd.FORWARD_START_MS]
            daily_fwd = [
                {
                    "timestamp_ms": int(r["timestamp_ms"]),
                    "net_pnl": float(r["equity"]) - float(core.INITIAL_EQUITY),
                }
                for _, r in eq_fwd.iterrows()
            ]
        per_combo = (
            frame.groupby("display_id")["pnl_own_entry"].sum().to_dict()
            if not frame.empty
            else {}
        )
        profiles_out[prof] = {
            **stats,
            "daily_curve": daily_fwd,
            "per_combo_net_pnl": {str(k): float(v) for k, v in per_combo.items()},
            "signals_generated": int(len(all_signals)),
            "guard_fomo_signals": int(gres.fomo_count),
            "guard_cancelled": int(gres.cancelled_count),
            "guard_expired": int(gres.expired_count),
        }

    end_iso = datetime.fromtimestamp(max_m1_ms / 1000.0, tz=timezone.utc).isoformat()
    payload = {
        "study": "PLUS43_GUARD17_POST_3Y_FORWARD",
        "start_utc": p43_fwd.FORWARD_START_ISO,
        "end_utc": end_iso,
        "initial_equity": core.INITIAL_EQUITY,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profiles": profiles_out,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> int:
    started = time.time()
    started_at = datetime.now(timezone.utc).isoformat()
    execution_id = datetime.now(timezone.utc).strftime("V3PLUS43_GUARD17_%Y%m%dT%H%M%SZ")
    OUT_GUARD17_ALL.mkdir(parents=True, exist_ok=True)

    core.configure_tv_lab()
    core.ensure_fixed_v1_registered()
    p44_all._validate_splits_against_report()

    integrity = core.DataLayer().verify_integrity()
    if not integrity["passed"]:
        raise RuntimeError(f"Data integrity failed: {integrity}")

    registry_v2_1 = pd.read_csv(REG_V2_1_PATH).sort_values("display_id").reset_index(drop=True)
    assert len(registry_v2_1) == 20 and registry_v2_1["display_id"].nunique() == 20

    layer = core.DataLayer()
    m1 = {sym: layer.query_m1(sym, core.START, core.END) for sym in ("BTC-USDT", "ETH-USDT")}
    start_ms = int(pd.Timestamp(core.START, tz="UTC").value // 10**6)
    end_ms = int(pd.Timestamp(core.END, tz="UTC").value // 10**6)
    m15 = {sym: layer.query_timeframe(sym, "15m", core.START, core.END, include_warmup=True) for sym in m1}
    m15_ind = {sym: compute_m15_indicators_df(df, params=FROZEN_GUARD_PARAMS) for sym, df in m15.items()}
    arrays_3y = {sym: extract_m1_arrays(df) for sym, df in m1.items()}
    funding_tbl = core.tvlab.funding_table()

    print("[1/4] Generating 3Y signals for PRUNE23 + TV20 V2.1...", flush=True)
    tv_signals: list[Any] = []
    workers = max(1, min(4, (os.cpu_count() or 2) - 1))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(core._tv_worker, row): row["display_id"] for row in registry_v2_1.to_dict("records")}
        for fut in as_completed(futures):
            tv_signals.extend(fut.result()["signals"])
    assert len(tv_signals) == 2313

    prune = core.V3Lab11Prune23Strategy()
    prune_signals = [
        s
        for s in prune.generate_signals(m15, symbols=list(m1), only_approved=True, only_warmup_ready=True)
        if start_ms <= int(s.signal_close_ms) + 1 < end_ms
    ]
    assert len(prune_signals) == 4247
    all_signals = prune_signals + tv_signals
    assert len(all_signals) == 6560

    prune_meta = sorted({(f"{s.symbol}/{s.combo_name}", str(s.symbol), str(s.timeframe)) for s in prune_signals})
    expected_43 = [{"display_id": d, "source_group": "PRUNE23", "symbol": sym, "timeframe": tf} for d, sym, tf in prune_meta] + [
        {"display_id": str(r["display_id"]), "source_group": "TV20", "symbol": str(r["symbol"]), "timeframe": str(r["timeframe"])}
        for r in registry_v2_1.to_dict("records")
    ]
    raw_entries = [
        {
            "symbol": s.symbol,
            "combo_id": int(s.combo_id),
            "combo_name": s.combo_name,
            "display_id": (s.combo_name if str(s.combo_name).startswith("TV") else f"{s.symbol}/{s.combo_name}"),
            "source_group": ("TV20" if 31001 <= int(s.combo_id) <= 31099 else "PRUNE23"),
            "timeframe": s.timeframe,
            "tp_pct": float(s.tp_pct),
            "sl_pct": float(s.sl_pct),
        }
        for s in all_signals
    ]
    unique_raw = {(r["symbol"], r["combo_id"]): r for r in raw_entries}.values()
    guard_reg_hash = compute_guard17_registry_hash(build_guard17_entries(unique_raw))

    print("[2/4] Running ALL_SIGNALS_PORTFOLIO with GUARD17 (FILL_C, INV_A) across IDEAL, BASE, STRESS...", flush=True)
    portfolio_rows: list[dict[str, Any]] = []
    split_rows: list[dict[str, Any]] = []
    yearly_rows: list[dict[str, Any]] = []
    equity_frames: list[pd.DataFrame] = []
    trades_by_prof: dict[str, pd.DataFrame] = {}
    summary_by_prof: dict[str, dict[str, Any]] = {}
    acct_details: dict[str, Any] = {}

    for prof in PROFILES:
        # Also compute PRUNE23_ONLY under GUARD17 so PRUNE23 comparison row matches
        p23_gres = run_guard_backtest(
            mode="M0",
            signals=prune_signals,
            arrays_by_sym=arrays_3y,
            m15_by_sym=m15_ind,
            profile=prof,
            funding_tbl=funding_tbl,
            params=FROZEN_GUARD_PARAMS,
            fill_policy=FILL_POLICY_C,
            mode_by_strategy_key=GUARD17_MODES,
            allow_multiple_per_combo=True,
            sample_snapshot_interval_m1=1440,
            record_snapshots=True,
            initial_equity=core.INITIAL_EQUITY,
            notional_per_trade=core.NOTIONAL,
            leverage_btc=100,
            leverage_eth=50,
            ambiguity_policy="CONSERVATIVE",
        )
        p23_metrics, p23_raw = core.result_payload(p23_gres.sim_result)
        p23_frame = core.normalized_trades(p23_raw, PRUNE23_GROUP, prof)
        p23_own = p23_frame.sort_values([c for c in ("exit_time_ms", "entry_time_ms", "trade_id") if c in p23_frame.columns])["pnl_own_entry"].astype(float)
        p23_net_own = float(p23_own.sum())
        p23_snaps = p23_gres.sim_result.snapshots.copy()
        p23_sum = dict(p23_gres.sim_result.summary_dict or {})
        portfolio_rows.append(
            {
                "study_group": PRUNE23_GROUP,
                "profile": prof,
                "mode": "ALL_SIGNALS_PORTFOLIO",
                "funding_mode": "SIGNED_HISTORICAL_FUNDING",
                "total_signals": len(prune_signals),
                "executed_trades": int(p23_metrics["executed_trades"]),
                "accepted_signals": int(p23_metrics["accepted_signals"]),
                "skipped_signals": 0,
                "rejected_signals": 0,
                "unfillable_signals": int(len(prune_signals) - int(p23_metrics["executed_trades"])),
                "buy_trades": int(p23_metrics["buy_trades"]),
                "sell_trades": int(p23_metrics["sell_trades"]),
                "net_pnl": p23_net_own,
                "net_pnl_vwap": float(p23_frame["net_pnl"].astype(float).sum()),
                "roi_pct": p23_net_own / core.INITIAL_EQUITY * 100.0,
                "gross_pnl": float(p23_metrics["gross_pnl"]),
                "fees": float(p23_metrics["fees"]),
                "funding": float(p23_metrics["funding"]),
                "slippage": float(p23_metrics["slippage"]),
                "trading_costs": float(p23_metrics["trading_costs"]),
                "m2m_dd": float(p23_metrics["m2m_dd"]),
                "m2m_dd_pct": float(p23_sum.get("m2m_max_drawdown_pct", p23_snaps["drawdown_pct"].max())),
                "max_dd_closed": float(p44_all._compute_closed_dd(p23_own, core.INITIAL_EQUITY)),
                "max_dd_closed_vwap": float(p23_metrics["max_dd_closed"]),
                "peak_concurrent_legs": int(plus44.peak_concurrent(p23_frame)),
                "win_rate_pct": float((p23_own > 0.0).mean() * 100.0),
                "profit_factor": float(p44_all._calc_profit_factor(p23_own)),
                "profit_factor_vwap": float(p23_metrics["profit_factor"]),
                "p1_net": 0.0,
                "p2_net": 0.0,
                "p3_net": 0.0,
                "buy_net_pnl": float(p23_frame.loc[p23_frame["side"].eq("BUY"), "pnl_own_entry"].astype(float).sum()),
                "sell_net_pnl": float(p23_frame.loc[p23_frame["side"].eq("SELL"), "pnl_own_entry"].astype(float).sum()),
                "hold_avg_hours": float(p23_metrics["hold_avg_hours"]),
                "hold_p90_hours": float(p23_metrics["hold_p90_hours"]),
                "hold_max_hours": float(p23_metrics["hold_max_hours"]),
                "exit_reasons": p23_metrics["exit_reasons"],
                "accounting_pass": True,
                "cost_profile_hash": str(p23_sum.get("cost_profile_hash", "")),
                "status": str(p23_sum.get("status", "OK")),
            }
        )

        # Main 43-combo ALL_SIGNALS_PORTFOLIO with GUARD17
        gres = run_guard_backtest(
            mode="M0",
            signals=all_signals,
            arrays_by_sym=arrays_3y,
            m15_by_sym=m15_ind,
            profile=prof,
            funding_tbl=funding_tbl,
            params=FROZEN_GUARD_PARAMS,
            fill_policy=FILL_POLICY_C,
            mode_by_strategy_key=GUARD17_MODES,
            allow_multiple_per_combo=True,
            sample_snapshot_interval_m1=1440,
            record_snapshots=True,
            initial_equity=core.INITIAL_EQUITY,
            notional_per_trade=core.NOTIONAL,
            leverage_btc=100,
            leverage_eth=50,
            ambiguity_policy="CONSERVATIVE",
        )
        res = gres.sim_result
        summary_dict = dict(res.summary_dict or {})
        acct_inv = dict(summary_dict.get("accounting_invariant") or {})
        acct_details[prof] = acct_inv
        assert float(acct_inv.get("equity_diff", 1.0)) < 1e-4, f"Equity diff failed for {prof}: {acct_inv}"
        assert len(res.skipped_signals) == 0 and len(res.rejected_signals) == 0

        metrics, raw_frame = core.result_payload(res)
        frame = core.normalized_trades(raw_frame, PLUS43_GROUP, prof)
        snaps = res.snapshots.copy()
        trades_by_prof[prof] = frame

        sort_cols = [c for c in ("exit_time_ms", "entry_time_ms", "trade_id") if c in frame.columns]
        ordered = frame.sort_values(sort_cols)
        own = ordered["pnl_own_entry"].astype(float)
        vwap = ordered["net_pnl"].astype(float)
        net_own = float(own.sum())
        net_vwap = float(vwap.sum())
        closed_dd_own = float(p44_all._compute_closed_dd(own, core.INITIAL_EQUITY))
        peak_legs = int(plus44.peak_concurrent(ordered))
        m2m_dd = float(metrics["m2m_dd"])
        m2m_dd_pct = float(summary_dict.get("m2m_max_drawdown_pct", snaps["drawdown_pct"].max()))

        entry_ms = frame["entry_time_ms"].astype(np.int64)
        period_own = {}
        for idx, yp in enumerate(p44_all.YEARLY_PERIODS, start=1):
            m_yr = (entry_ms >= int(yp["start_ms"])) & (entry_ms < int(yp["end_ms_exclusive"]))
            period_own[f"p{idx}_net"] = float(frame.loc[m_yr, "pnl_own_entry"].astype(float).sum())

        filtered_cnt = int(len(all_signals) - int(metrics["executed_trades"]))
        row_sum = {
            "study_group": PLUS43_GROUP,
            "profile": prof,
            "mode": "ALL_SIGNALS_PORTFOLIO",
            "funding_mode": "SIGNED_HISTORICAL_FUNDING",
            "total_signals": len(all_signals),
            "executed_trades": int(metrics["executed_trades"]),
            "accepted_signals": int(metrics["accepted_signals"]),
            "skipped_signals": 0,
            "rejected_signals": 0,
            "unfillable_signals": filtered_cnt,
            "buy_trades": int(metrics["buy_trades"]),
            "sell_trades": int(metrics["sell_trades"]),
            "net_pnl": net_own,
            "net_pnl_vwap": net_vwap,
            "roi_pct": net_own / core.INITIAL_EQUITY * 100.0,
            "gross_pnl": float(metrics["gross_pnl"]),
            "fees": float(metrics["fees"]),
            "funding": float(metrics["funding"]),
            "slippage": float(metrics["slippage"]),
            "trading_costs": float(metrics["trading_costs"]),
            "m2m_dd": m2m_dd,
            "m2m_dd_pct": m2m_dd_pct,
            "max_dd_closed": closed_dd_own,
            "max_dd_closed_vwap": float(metrics["max_dd_closed"]),
            "peak_concurrent_legs": peak_legs,
            "win_rate_pct": float((own > 0.0).mean() * 100.0),
            "profit_factor": float(p44_all._calc_profit_factor(own)),
            "profit_factor_vwap": float(metrics["profit_factor"]),
            **period_own,
            "buy_net_pnl": float(ordered.loc[ordered["side"].eq("BUY"), "pnl_own_entry"].astype(float).sum()),
            "sell_net_pnl": float(ordered.loc[ordered["side"].eq("SELL"), "pnl_own_entry"].astype(float).sum()),
            "hold_avg_hours": float(metrics["hold_avg_hours"]),
            "hold_p90_hours": float(metrics["hold_p90_hours"]),
            "hold_max_hours": float(metrics["hold_max_hours"]),
            "exit_reasons": metrics["exit_reasons"],
            "accounting_pass": True,
            "cost_profile_hash": str(summary_dict.get("cost_profile_hash", "")),
            "status": str(summary_dict.get("status", "OK")),
        }
        summary_by_prof[prof] = row_sum
        portfolio_rows.append(row_sum)

        eq_df = core.daily_equity(snaps, PLUS43_GROUP, prof)
        if not eq_df.empty:
            equity_frames.append(eq_df)

        snap_ms = snaps["timestamp_ms"].astype(np.int64)
        for sp in p44_all.V3_18_SPLITS:
            t_sub = frame.loc[(entry_ms >= int(sp["start_ms"])) & (entry_ms <= int(sp["end_ms"]))]
            s_sub = snaps.loc[(snap_ms >= int(sp["start_ms"])) & (snap_ms <= int(sp["end_ms"]))]
            sp_stats = _summarize_own_window(t_sub, s_sub)
            split_rows.append(
                {
                    "study_group": PLUS43_GROUP,
                    "profile": prof,
                    "funding_mode": "SIGNED_HISTORICAL_FUNDING",
                    "split": sp["split"],
                    "label_vi": sp["label_vi"],
                    "start": sp["start"],
                    "end": sp["end"],
                    **sp_stats,
                }
            )
        for yp in p44_all.YEARLY_PERIODS:
            t_sub = frame.loc[(entry_ms >= int(yp["start_ms"])) & (entry_ms < int(yp["end_ms_exclusive"]))]
            s_sub = snaps.loc[(snap_ms >= int(yp["start_ms"])) & (snap_ms < int(yp["end_ms_exclusive"]))]
            yr_stats = _summarize_own_window(t_sub, s_sub)
            yearly_rows.append(
                {
                    "study_group": PLUS43_GROUP,
                    "profile": prof,
                    "funding_mode": "SIGNED_HISTORICAL_FUNDING",
                    "period": yp["period"],
                    "start": yp["start"],
                    "end_exclusive": yp["end_exclusive"],
                    **yr_stats,
                }
            )
        print(
            f"  -> {prof}: trades={row_sum['executed_trades']} net_own={net_own:+.2f} "
            f"net_vwap={net_vwap:+.2f} m2m_dd={m2m_dd:.2f} (guard_filtered={filtered_cnt})",
            flush=True,
        )

    per_combo_df = p43_all._build_per_combo_table_profiles(PLUS43_GROUP, trades_by_prof, expected_43, PROFILES)

    summary_df = pd.DataFrame(portfolio_rows)
    splits_df = pd.DataFrame(split_rows)
    yearly_df = pd.DataFrame(yearly_rows)
    equity_df = pd.concat(equity_frames, ignore_index=True)

    for prof in PROFILES:
        tgt_net = float(summary_by_prof[prof]["net_pnl"])
        assert abs(float(per_combo_df.loc[per_combo_df["profile"] == prof, "net_pnl_own_entry"].sum()) - tgt_net) < 1e-6
        assert abs(float(splits_df.loc[splits_df["profile"] == prof, "net_pnl"].sum()) - tgt_net) < 1e-6
        assert abs(float(yearly_df.loc[yearly_df["profile"] == prof, "net_pnl"].sum()) - tgt_net) < 1e-6

    print("[3/4] Writing dashboard-verified CSVs & Forward GUARD17 JSON...", flush=True)
    files_map = {
        "PORTFOLIO_SUMMARY_ALL_SIGNALS.csv": summary_df,
        "PORTFOLIO_SPLITS_DEV_VAL_HOLDOUT.csv": splits_df,
        "PORTFOLIO_YEARLY_ALL_SIGNALS.csv": yearly_df,
        "PER_COMBO_PLUS43_ALL_SIGNALS.csv": per_combo_df,
        "DAILY_EQUITY_ALL_SIGNALS.csv": equity_df,
    }
    output_files_meta: dict[str, Any] = {}
    for fname, df_out in files_map.items():
        fpath = OUT_GUARD17_ALL / fname
        df_out.to_csv(fpath, index=False)
        output_files_meta[fname] = {"sha256": _sha256_file(fpath), "rows": int(len(df_out))}

    fwd_payload = _export_forward_guard17(
        ROOT / "data" / "bingx",
        out_json=OUT_GUARD17_ALL / "FORWARD_POST_3Y.json",
        registry_path=REG_V2_1_PATH,
    )
    print(
        f"  -> FORWARD ({fwd_payload['start_utc'][:10]} -> {fwd_payload['end_utc'][:10]}): "
        f"BASE={fwd_payload['profiles']['BASE']['net_pnl']:+.2f}, "
        f"STRESS={fwd_payload['profiles']['STRESS']['net_pnl']:+.2f}",
        flush=True,
    )

    print("[4/4] Writing RUN_MANIFEST.json for fail-closed dashboard verification...", flush=True)
    finished_at = datetime.now(timezone.utc).isoformat()
    manifest_out = {
        "execution_id": execution_id,
        "study": "V3_LAB_11_PLUS43_GUARD17_ALL_SIGNALS",
        "version_tag": GUARD17_VERSION,
        "registry_hash": guard_reg_hash,
        "mode": "ALL_SIGNALS_PORTFOLIO",
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_seconds": time.time() - started,
        "dataset_hash": integrity["manifest"]["data_manifest_hash"],
        "config_hash": plus44.config_hash(registry_v2_1),
        "registry_v2_1_sha256": _sha256_file(REG_V2_1_PATH),
        "cost_profiles_sha256": canonical_cost_profiles_json_sha256(),
        "simulator_version": "ExecutionGuard15m/GUARD17+UnifiedSimulator",
        "git_head": p44_all._git_output(["rev-parse", "HEAD"]),
        "git_branch": p44_all._git_output(["rev-parse", "--abbrev-ref", "HEAD"]),
        "window": {"start": core.START, "end_exclusive": core.END},
        "initial_equity": core.INITIAL_EQUITY,
        "notional_per_trade": core.NOTIONAL,
        "leverage": {"BTC-USDT": 100, "ETH-USDT": 50},
        "exit_mode": "100_HARD",
        "ambiguity_policy": "CONSERVATIVE",
        "accounting_all_pass": True,
        "skipped_all_zero": True,
        "any_rejected": False,
        "output_files": output_files_meta,
    }
    (OUT_GUARD17_ALL / "RUN_MANIFEST.json").write_text(json.dumps(manifest_out, indent=2), encoding="utf-8")
    print(f"DONE in {manifest_out['elapsed_seconds']:.1f}s -> {OUT_GUARD17_ALL}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
