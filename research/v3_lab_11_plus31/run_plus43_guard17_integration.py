"""V3 LAB Integration Regression & Official Data Publisher for PLUS43_GUARD17_V1."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

LAB = Path(__file__).resolve().parent
ROOT = LAB.parents[1]
MAIN_TV_LAB5 = Path(r"D:\AutoTrade\research\v3_tv_positive_variants_lab_5")
for p in (str(ROOT), str(LAB), str(MAIN_TV_LAB5)):
    if Path(p).exists() and p not in sys.path:
        sys.path.insert(0, p)

from autotrade_v3.data_layer import DataLayer  # noqa: E402
from autotrade_v3.engine.candle_loader import resample_m1_to_timeframe  # noqa: E402
from autotrade_v3.engine.signal_engine import Signal  # noqa: E402
from autotrade_v3.execution_guard import (  # noqa: E402
    FROZEN_GUARD_PARAMS,
    GUARD17_MODES,
    GUARD17_VERSION,
    LIVE_REGISTRY_GUARD17,
    GuardMode,
    build_guard17_entries,
    canonical_strategy_key,
    compute_guard17_registry_hash,
    compute_m15_indicators_df,
    evaluate_fomo_features,
)
from autotrade_v3.execution_guard.backtest_adapter import (  # noqa: E402
    FILL_POLICY_B,
    FILL_POLICY_C,
    GuardSimulationOutput,
    run_guard_backtest,
)
from autotrade_v3.sim.costs import canonical_cost_profiles_json_sha256  # noqa: E402
from autotrade_v3.sim.leg import extract_m1_arrays  # noqa: E402
import run_backtest as core  # noqa: E402

OUT_DIR = LAB / "outputs" / "plus43_guard17"
PROFILES: tuple[str, ...] = ("BASE", "STRESS")
INITIAL_EQUITY = 1000.0
TV20_REG_PATH = LAB / "registry_v2" / "TV20_PLUS43_V2_1_TP_REGISTRY.csv"

YEARLY_PERIODS: list[dict[str, Any]] = [
    {
        "period": "Y1",
        "start_ms": int(pd.Timestamp("2023-11-01", tz="UTC").value // 10**6),
        "end_ms_exclusive": int(pd.Timestamp("2024-11-01", tz="UTC").value // 10**6),
    },
    {
        "period": "Y2",
        "start_ms": int(pd.Timestamp("2024-11-01", tz="UTC").value // 10**6),
        "end_ms_exclusive": int(pd.Timestamp("2025-11-01", tz="UTC").value // 10**6),
    },
    {
        "period": "Y3",
        "start_ms": int(pd.Timestamp("2025-11-01", tz="UTC").value // 10**6),
        "end_ms_exclusive": int(pd.Timestamp("2026-11-01", tz="UTC").value // 10**6),
    },
]

GUARD12_MODES: dict[str, GuardMode] = {
    "BTC-USDT/101": "M3",
    "BTC-USDT/103": "M3",
    "BTC-USDT/11": "M3",
    "ETH-USDT/101": "M3",
    "ETH-USDT/102": "M2",
    "ETH-USDT/103": "M2",
    "BTC-USDT/31004": "M3",
    "ETH-USDT/31007": "M1",
    "BTC-USDT/31010": "M3",
    "BTC-USDT/31012": "M1",
    "ETH-USDT/31016": "M2",
    "ETH-USDT/31017": "M2",
}

PHASE3_REF_TARGETS: dict[tuple[str, str, str], dict[str, float]] = {
    ("CONTROL43", "NONE", "BASE"): {"trades": 5191, "net_own": 1320.694017, "net_vwap": 1325.869553, "dd": 124.4292},
    ("CONTROL43", "NONE", "STRESS"): {"trades": 5203, "net_own": 975.796908, "net_vwap": 980.365407, "dd": 131.2470},
    ("GUARD17", "FILL_C", "BASE"): {"trades": 5123, "net_own": 1381.127697, "net_vwap": 1386.010343, "dd": 120.6008},
    ("GUARD17", "FILL_C", "STRESS"): {"trades": 5133, "net_own": 1043.304263, "net_vwap": 1047.559872, "dd": 124.2739},
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "UNKNOWN"


def _calc_pf(vals: np.ndarray) -> float:
    if vals.size == 0:
        return 0.0
    w = float(vals[vals > 0.0].sum())
    l = float(-vals[vals < 0.0].sum())
    return (w / l) if l > 0.0 else (999.0 if w > 0.0 else 0.0)


def _trades_df(sim_res: Any) -> pd.DataFrame:
    if not sim_res.trades:
        return pd.DataFrame()
    df = pd.DataFrame([t.to_dict() for t in sim_res.trades])
    cn = df["combo_name"].astype(str)
    df["display_id"] = np.where(cn.str.match(r"^TV\d{2}$"), cn, df["symbol"].astype(str) + "/" + cn)
    df["strategy_key"] = df["symbol"].astype(str).str.upper() + "/" + df["combo_id"].astype(int).astype(str)
    return df


def _guard_counts(gres: GuardSimulationOutput) -> dict[str, int]:
    delayed = 0
    limit_filled = 0
    for gd in gres.guard_decisions:
        if gd.filled and gd.is_fomo_shock:
            if gd.reason == "COOLDOWN_CONFIRMED":
                delayed += 1
            if gd.reason in ("LIMIT_MARKETABLE_TAKER", "LIMIT_GAP_THROUGH_RESTING", "LIMIT_RESTING_FILL_MAKER"):
                limit_filled += 1
                if gd.entry_bar_idx is not None and gd.submission_bar_idx is not None and gd.entry_bar_idx > gd.submission_bar_idx:
                    delayed += 1
    return {
        "fomo_signals": int(gres.fomo_count),
        "cancelled_count": int(gres.cancelled_count),
        "delayed_count": int(delayed),
        "limit_filled_count": int(limit_filled),
        "ttl_expired_count": int(gres.expired_count),
    }


def _daily_curve(snapshots: pd.DataFrame, version_name: str, fill_tag: str, profile: str) -> pd.DataFrame:
    if snapshots.empty:
        return pd.DataFrame()
    df = snapshots.copy()
    df["date_utc"] = df["timestamp_dt"].astype(str).str.slice(0, 10)
    daily = df.groupby("date_utc", as_index=False).agg(
        equity_vwap=("equity", "last"),
        balance_vwap=("balance", "last"),
        m2m_dd_usd=("drawdown_dollars", "max"),
        m2m_dd_pct=("drawdown_pct", "max"),
    )
    daily["version"] = version_name
    daily["fill_policy"] = fill_tag
    daily["profile"] = profile
    return daily


def _generate_signals(m1_3y: dict[str, pd.DataFrame], m15_w: dict[str, pd.DataFrame]) -> tuple[list[Signal], list[dict[str, Any]]]:
    reg_v2_1 = pd.read_csv(TV20_REG_PATH).sort_values("display_id").reset_index(drop=True)
    assert len(reg_v2_1) == 20
    bars_cache: dict[tuple[str, int], pd.DataFrame] = {}
    tv_signals: list[Signal] = []
    meta_rows: list[dict[str, Any]] = []

    for row in reg_v2_1.sort_values("display_id").to_dict("records"):
        sym = str(row["symbol"])
        tf_min = int(row["timeframe_minutes"])
        if (sym, tf_min) not in bars_cache:
            bars_cache[(sym, tf_min)] = core.tvlab.resample_m1_closed(m1_3y[sym], tf_min)
        bars = bars_cache[(sym, tf_min)]
        evaluated = core.tvlab.PORT_CLASSES[str(row["strategy_id"])]().evaluate(bars, str(row["variant"]))
        warmup = int(row["warmup_bars"])
        if warmup:
            evaluated.loc[evaluated.index[:warmup], "signal"] = 0
        evaluated = evaluated.join(bars[["open", "high", "low", "close", "volume", "provider"]])
        transformed = core.tvlab.apply_variant(evaluated, str(row["variant_id"]))
        raw_sigs = core.tvlab.make_signals(
            transformed, row, float(row["tp_pct"]), float(row["sl_pct"]), str(row["variant_id"])
        )
        did = str(row["display_id"])
        cid = 31000 + int(did[2:])
        for s in raw_sigs:
            tv_signals.append(
                Signal(
                    symbol=s.symbol,
                    combo_id=cid,
                    combo_name=did,
                    timeframe=s.timeframe,
                    side=s.side,
                    signal_close_ms=s.signal_close_ms,
                    signal_close_dt=s.signal_close_dt,
                    bar_position=s.bar_position,
                    bar_open_ms=s.bar_open_ms,
                    entry_price=s.entry_price,
                    tp_pct=s.tp_pct,
                    sl_pct=s.sl_pct,
                    tp_price=s.tp_price,
                    sl_price=s.sl_price,
                    approved=s.approved,
                    warmup_ready=s.warmup_ready,
                    smc_dir=s.smc_dir,
                    ob_blocked=s.ob_blocked,
                    provider=s.provider,
                    is_new6=s.is_new6,
                    signal_id=f"{did}|{row['run_id']}|{row['strategy_source_sha256']}|{s.signal_close_ms}|{s.side}",
                )
            )
        meta_rows.append(
            {
                "symbol": sym,
                "combo_id": cid,
                "combo_name": did,
                "display_id": did,
                "source_group": "TV20",
                "timeframe": str(row["timeframe"]),
                "tp_pct": float(row["tp_pct"]),
                "sl_pct": float(row["sl_pct"]),
            }
        )
    assert len(tv_signals) == 2313

    start_ms = int(pd.Timestamp(core.START, tz="UTC").value // 10**6)
    end_ms = int(pd.Timestamp(core.END, tz="UTC").value // 10**6)
    prune = core.V3Lab11Prune23Strategy()
    prune_signals = [
        s
        for s in prune.generate_signals(m15_w, symbols=list(m1_3y), only_approved=True, only_warmup_ready=True)
        if start_ms <= int(s.signal_close_ms) + 1 < end_ms
    ]
    assert len(prune_signals) == 4247

    core_combos = {(c.symbol, int(c.combo_id)): c for c in prune._core.spec().combos}
    for cfg in sorted(prune.config["combos"], key=lambda x: (str(x["symbol"]), str(x["combo_name"]))):
        sym = str(cfg["symbol"])
        cid = int(cfg["combo_id"])
        cname = str(cfg["combo_name"])
        spec_c = core_combos[(sym, cid)]
        meta_rows.append(
            {
                "symbol": sym,
                "combo_id": cid,
                "combo_name": cname,
                "display_id": f"{sym}/{cname}",
                "source_group": "PRUNE23",
                "timeframe": str(cfg.get("native_timeframe") or cfg.get("timeframe")),
                "tp_pct": float(spec_c.exit_policy.tp_pct),
                "sl_pct": float(spec_c.exit_policy.sl_pct),
            }
        )

    all_signals = prune_signals + tv_signals
    assert len(all_signals) == 6560
    return all_signals, meta_rows


def main() -> int:
    t0 = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    core.configure_tv_lab()
    core.ensure_fixed_v1_registered()

    print("[1/5] Loading 3Y data, canonical signals, and GUARD17 registry...", flush=True)
    layer = DataLayer()
    integ = layer.verify_integrity()
    assert integ["passed"], f"Integrity check failed: {integ}"
    m1_3y = {sym: layer.query_m1(sym, core.START, core.END) for sym in ("BTC-USDT", "ETH-USDT")}
    m15_w = {sym: layer.query_timeframe(sym, "15m", core.START, core.END, include_warmup=True) for sym in m1_3y}
    arrays_by_sym = {sym: extract_m1_arrays(df) for sym, df in m1_3y.items()}
    m15_closed = {sym: resample_m1_to_timeframe(df, 15) for sym, df in m1_3y.items()}
    m15_ind = {sym: compute_m15_indicators_df(df, params=FROZEN_GUARD_PARAMS) for sym, df in m15_closed.items()}
    funding_3y = core.tvlab.funding_table()

    all_signals, meta_rows = _generate_signals(m1_3y, m15_w)
    entries = build_guard17_entries(meta_rows)
    reg_hash = compute_guard17_registry_hash(entries)
    reg_df = pd.DataFrame([e.to_canonical_dict() for e in entries])
    reg_df.to_csv(OUT_DIR / "GUARD17_REGISTRY.csv", index=False)

    feat_by_sid = {
        s.signal_id: evaluate_fomo_features(
            symbol=s.symbol,
            timeframe=s.timeframe,
            side=s.side,  # type: ignore[arg-type]
            signal_close_ms=s.signal_close_ms,
            m15=m15_ind[s.symbol],
            params=FROZEN_GUARD_PARAMS,
        )
        for s in sorted(all_signals, key=lambda x: (x.signal_close_ms, x.combo_id, x.side))
    }
    sigs_by_key: dict[str, list[Signal]] = {}
    for s in all_signals:
        sigs_by_key.setdefault(canonical_strategy_key(s.symbol, s.combo_id), []).append(s)

    print("[2/5] Running BINGX_PORTFOLIO regression for CONTROL43, GUARD12, GUARD17, PRUNE23, TV20...", flush=True)
    prune_sigs = [s for s in all_signals if s.combo_id < 31000]
    tv_sigs = [s for s in all_signals if s.combo_id >= 31000]

    port_runs: list[tuple[str, str, list[Signal], dict[str, GuardMode], bool, bool]] = [
        ("CONTROL43", "PLUS43", all_signals, {}, False, True),
        ("GUARD12", "PLUS43", all_signals, GUARD12_MODES, True, True),
        ("GUARD17", "PLUS43", all_signals, GUARD17_MODES, True, True),
        ("PRUNE23_CONTROL", "PRUNE23", prune_sigs, {}, False, False),
        ("PRUNE23_GUARD17", "PRUNE23", prune_sigs, {k: v for k, v in GUARD17_MODES.items() if not k.endswith(("31004", "31007", "31010", "31012", "31016", "31017", "31021", "31022", "31023", "31024", "31030"))}, True, False),
        ("TV20_CONTROL", "TV20", tv_sigs, {}, False, False),
        ("TV20_GUARD17", "TV20", tv_sigs, {k: v for k, v in GUARD17_MODES.items() if k.endswith(("31004", "31007", "31010", "31012", "31016", "31017", "31021", "31022", "31023", "31024", "31030"))}, True, False),
    ]

    port_rows: list[dict[str, Any]] = []
    curve_frames: list[pd.DataFrame] = []
    ctrl_cache: dict[tuple[str, str], dict[str, float]] = {}

    for ver_name, cohort, sigs, mmap, has_m3, save_curve in port_runs:
        pols = [("FILL_B", FILL_POLICY_B), ("FILL_C", FILL_POLICY_C)] if has_m3 else [("NONE", FILL_POLICY_C)]
        for ftag, fpol in pols:
            for prof in PROFILES:
                gres = run_guard_backtest(
                    mode="M0",
                    signals=sigs,
                    arrays_by_sym=arrays_by_sym,
                    m15_by_sym=m15_ind,
                    profile=prof,
                    funding_tbl=funding_3y,
                    features_by_sig_id=feat_by_sid,
                    mode_by_strategy_key=mmap,
                    fill_policy=fpol,
                    allow_multiple_per_combo=False,
                    record_snapshots=save_curve,
                )
                tdf = _trades_df(gres.sim_result)
                sdict = dict(gres.sim_result.summary_dict or {})
                acct = sdict["accounting_invariant"]
                assert acct["passed"], f"Accounting invariant failed {ver_name} {ftag} {prof}: {acct}"

                own_net = float(tdf["pnl_own_entry"].sum())
                vwap_net = float(tdf["pnl_vwap"].sum())
                dd_usd = float(sdict["m2m_max_drawdown_dollars"])
                dd_pct = float(sdict["m2m_max_drawdown_pct"])

                if (ver_name, ftag, prof) in PHASE3_REF_TARGETS:
                    tgt = PHASE3_REF_TARGETS[(ver_name, ftag, prof)]
                    assert len(tdf) == int(tgt["trades"]), f"{ver_name} {ftag} {prof} trades {len(tdf)} vs {tgt['trades']}"
                    assert abs(own_net - tgt["net_own"]) < 1e-4, f"{ver_name} {ftag} {prof} own {own_net} vs {tgt['net_own']}"
                    assert abs(vwap_net - tgt["net_vwap"]) < 1e-4, f"{ver_name} {ftag} {prof} vwap {vwap_net} vs {tgt['net_vwap']}"
                    assert abs(dd_usd - tgt["dd"]) < 0.01, f"{ver_name} {ftag} {prof} dd {dd_usd} vs {tgt['dd']}"

                if ver_name in ("CONTROL43", "PRUNE23_CONTROL", "TV20_CONTROL"):
                    ctrl_cache[(cohort, prof)] = {"own": own_net, "vwap": vwap_net, "dd": dd_usd}
                cb = ctrl_cache[(cohort, prof)]
                gc = _guard_counts(gres)

                if save_curve:
                    curve_frames.append(_daily_curve(gres.sim_result.snapshots, ver_name, ftag, prof))
                    gres.sim_result.snapshots = pd.DataFrame()

                if ver_name == "GUARD17" and ftag == "FILL_C":
                    gd_map = {gd.signal_id: gd for gd in gres.guard_decisions}
                    exp_tdf = tdf.copy()
                    exp_tdf["is_fomo_shock"] = exp_tdf["signal_id"].astype(str).map(lambda s: gd_map[s].is_fomo_shock if s in gd_map else False)
                    exp_tdf["guard_reason"] = exp_tdf["signal_id"].astype(str).map(lambda s: gd_map[s].reason if s in gd_map else "")
                    exp_tdf["limit_price"] = exp_tdf["signal_id"].astype(str).map(lambda s: gd_map[s].limit_price if s in gd_map else np.nan)
                    exp_tdf.to_csv(OUT_DIR / f"TRADE_LOGS_PORTFOLIO_GUARD17_{prof}.csv", index=False)

                own_arr = tdf["pnl_own_entry"].to_numpy(dtype=float)
                vwap_arr = tdf["pnl_vwap"].to_numpy(dtype=float)
                port_rows.append(
                    {
                        "version": ver_name,
                        "cohort": cohort,
                        "fill_policy": ftag,
                        "profile": prof,
                        "total_signals": int(gres.total_signals),
                        "trades": int(len(tdf)),
                        "net_own_entry": own_net,
                        "net_vwap": vwap_net,
                        "roi_own_pct": own_net / INITIAL_EQUITY * 100.0,
                        "roi_vwap_pct": vwap_net / INITIAL_EQUITY * 100.0,
                        "delta_own_vs_ctrl": own_net - cb["own"],
                        "delta_vwap_vs_ctrl": vwap_net - cb["vwap"],
                        "profit_factor_own": _calc_pf(own_arr),
                        "profit_factor_vwap": _calc_pf(vwap_arr),
                        "win_rate_pct": float((own_arr > 0.0).mean() * 100.0),
                        "m2m_dd_usd": dd_usd,
                        "m2m_dd_pct": dd_pct,
                        "delta_dd_vs_ctrl": dd_usd - cb["dd"],
                        "funding_cost": float(tdf["funding_cost"].sum()),
                        "fee_total": float(tdf["fee_total"].sum()),
                        "slippage_cost": float(tdf["slippage_cost"].sum()),
                        "fomo_signals": gc["fomo_signals"],
                        "cancelled_count": gc["cancelled_count"],
                        "delayed_count": gc["delayed_count"],
                        "limit_fills": gc["limit_filled_count"],
                        "ttl_expired": gc["ttl_expired_count"],
                        "equity_diff": float(acct["equity_diff"]),
                        "funding_recon_diff": float(acct["funding_recon_diff"]),
                    }
                )

    pd.DataFrame(port_rows).to_csv(OUT_DIR / "PORTFOLIO_SUMMARY_GUARD17.csv", index=False)
    pd.concat(curve_frames, ignore_index=True).to_csv(OUT_DIR / "DAILY_EQUITY_GUARD17.csv", index=False)

    print("[3/5] Running Standalone 43 combos (M0 vs GUARD17 across BASE/STRESS & FILL_B/FILL_C)...", flush=True)
    combo_rows: list[dict[str, Any]] = []
    buysell_rows: list[dict[str, Any]] = []
    yearly_rows: list[dict[str, Any]] = []

    for e in entries:
        sigs = sigs_by_key[e.strategy_key]
        for prof in PROFILES:
            m0_g = run_guard_backtest(
                mode="M0", signals=sigs, arrays_by_sym={e.symbol: arrays_by_sym[e.symbol]},
                m15_by_sym={e.symbol: m15_ind[e.symbol]}, profile=prof, funding_tbl=funding_3y,
                features_by_sig_id=feat_by_sid, allow_multiple_per_combo=True, record_snapshots=False,
            )
            m0_tdf = _trades_df(m0_g.sim_result)
            m0_net = float(m0_tdf["pnl_own_entry"].sum())
            m0_dd = float(m0_g.sim_result.summary_dict["m2m_max_drawdown_dollars"])

            pols: list[tuple[str, Any]] = (
                [("FILL_B", FILL_POLICY_B), ("FILL_C", FILL_POLICY_C)]
                if e.guard_mode == "M3"
                else ([("FILL_C", FILL_POLICY_C)] if e.guard_mode in ("M1", "M2") else [("NONE", FILL_POLICY_C)])
            )
            for ftag, fpol in pols:
                if e.guard_mode == "M0":
                    ng, ntdf = m0_g, m0_tdf
                else:
                    ng = run_guard_backtest(
                        mode=e.guard_mode, signals=sigs, arrays_by_sym={e.symbol: arrays_by_sym[e.symbol]},
                        m15_by_sym={e.symbol: m15_ind[e.symbol]}, profile=prof, funding_tbl=funding_3y,
                        features_by_sig_id=feat_by_sid, fill_policy=fpol, allow_multiple_per_combo=True,
                        record_snapshots=False,
                    )
                    ntdf = _trades_df(ng.sim_result)
                # Ensure identical row for both FILL_B and FILL_C when queried in Dashboard for M0/M1/M2
                fill_tags_out = ["FILL_B", "FILL_C"] if e.guard_mode in ("M0", "M1", "M2") else [ftag]

                own = ntdf["pnl_own_entry"].to_numpy(dtype=float) if not ntdf.empty else np.array([], dtype=float)
                n_net = float(own.sum())
                n_dd = float(ng.sim_result.summary_dict["m2m_max_drawdown_dollars"])
                n_dd_pct = float(ng.sim_result.summary_dict["m2m_max_drawdown_pct"])
                gc = _guard_counts(ng)
                sig_tmap = {s.signal_id: int(s.signal_close_ms) for s in ng.sim_result.accepted_signals}
                m0_sig_tmap = {s.signal_id: int(s.signal_close_ms) for s in m0_g.sim_result.accepted_signals}

                for out_ftag in fill_tags_out:
                    combo_rows.append(
                        {
                            "strategy_key": e.strategy_key,
                            "display_id": e.display_id,
                            "symbol": e.symbol,
                            "combo_id": e.combo_id,
                            "combo_name": e.combo_name,
                            "source_group": e.source_group,
                            "timeframe": e.timeframe,
                            "guard_mode": e.guard_mode,
                            "profile": prof,
                            "fill_policy": out_ftag,
                            "signals": int(ng.total_signals),
                            "m0_trades": int(len(m0_tdf)),
                            "trades": int(len(ntdf)),
                            "m0_net_pnl": m0_net,
                            "net_pnl": n_net,
                            "delta_net_pnl": n_net - m0_net,
                            "roi_pct": n_net / INITIAL_EQUITY * 100.0,
                            "profit_factor": _calc_pf(own),
                            "win_rate_pct": float((own > 0.0).mean() * 100.0) if own.size else 0.0,
                            "m0_dd_usd": m0_dd,
                            "max_dd_usd": n_dd,
                            "max_dd_pct": n_dd_pct,
                            "delta_dd_usd": n_dd - m0_dd,
                            "funding_cost": float(ntdf["funding_cost"].sum()) if not ntdf.empty else 0.0,
                            "fee_total": float(ntdf["fee_total"].sum()) if not ntdf.empty else 0.0,
                            "slippage_cost": float(ntdf["slippage_cost"].sum()) if not ntdf.empty else 0.0,
                            "fomo_signals": gc["fomo_signals"],
                            "cancelled_count": gc["cancelled_count"],
                            "delayed_count": gc["delayed_count"],
                            "limit_filled_count": gc["limit_filled_count"],
                            "ttl_expired_count": gc["ttl_expired_count"],
                        }
                    )

                    for side in ("BUY", "SELL"):
                        m0_s = m0_tdf.loc[m0_tdf["side"].eq(side)]
                        n_s = ntdf.loc[ntdf["side"].eq(side)]
                        buysell_rows.append(
                            {
                                "strategy_key": e.strategy_key,
                                "display_id": e.display_id,
                                "guard_mode": e.guard_mode,
                                "profile": prof,
                                "fill_policy": out_ftag,
                                "side": side,
                                "m0_trades": int(len(m0_s)),
                                "trades": int(len(n_s)),
                                "m0_net_pnl": float(m0_s["pnl_own_entry"].sum()) if not m0_s.empty else 0.0,
                                "net_pnl": float(n_s["pnl_own_entry"].sum()) if not n_s.empty else 0.0,
                            }
                        )

                    m0_ts = m0_tdf["signal_id"].astype(str).map(m0_sig_tmap).fillna(m0_tdf["entry_time_ms"]).astype(np.int64).to_numpy() if not m0_tdf.empty else np.array([], dtype=np.int64)
                    n_ts = ntdf["signal_id"].astype(str).map(sig_tmap).fillna(ntdf["entry_time_ms"]).astype(np.int64).to_numpy() if not ntdf.empty else np.array([], dtype=np.int64)
                    for yp in YEARLY_PERIODS:
                        m0_y = float(m0_tdf["pnl_own_entry"].to_numpy(dtype=float)[(m0_ts >= int(yp["start_ms"])) & (m0_ts < int(yp["end_ms_exclusive"]))].sum()) if m0_ts.size else 0.0
                        n_y = float(own[(n_ts >= int(yp["start_ms"])) & (n_ts < int(yp["end_ms_exclusive"]))].sum()) if n_ts.size else 0.0
                        yearly_rows.append(
                            {
                                "strategy_key": e.strategy_key,
                                "display_id": e.display_id,
                                "guard_mode": e.guard_mode,
                                "profile": prof,
                                "fill_policy": out_ftag,
                                "period": yp["period"],
                                "m0_net_pnl": m0_y,
                                "net_pnl": n_y,
                                "delta_net_pnl": n_y - m0_y,
                            }
                        )

    pd.DataFrame(combo_rows).to_csv(OUT_DIR / "PER_COMBO_GUARD17.csv", index=False)
    pd.DataFrame(buysell_rows).to_csv(OUT_DIR / "BUY_SELL_GUARD17.csv", index=False)
    pd.DataFrame(yearly_rows).to_csv(OUT_DIR / "YEARLY_GUARD17.csv", index=False)

    print("[4/5] Writing signed RUN_MANIFEST.json...", flush=True)
    artifacts = [
        "GUARD17_REGISTRY.csv",
        "PORTFOLIO_SUMMARY_GUARD17.csv",
        "PER_COMBO_GUARD17.csv",
        "BUY_SELL_GUARD17.csv",
        "YEARLY_GUARD17.csv",
        "DAILY_EQUITY_GUARD17.csv",
        "TRADE_LOGS_PORTFOLIO_GUARD17_BASE.csv",
        "TRADE_LOGS_PORTFOLIO_GUARD17_STRESS.csv",
    ]
    manifest = {
        "version": GUARD17_VERSION,
        "live_registry_version": LIVE_REGISTRY_GUARD17,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_head": _git_head(),
        "parent_phase3_commit": "d5d65be6ce1b481df9ae15f84766a8709ac3d643",
        "dataset_manifest_hash": integ["manifest"]["data_manifest_hash"],
        "cost_profile_hash": canonical_cost_profiles_json_sha256(),
        "registry_hash": reg_hash,
        "artifact_sha256": {name: _sha256_file(OUT_DIR / name) for name in artifacts},
    }
    (OUT_DIR / "RUN_MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[5/5] DONE GUARD17 LAB integration in {time.time() - t0:.1f}s | registry_hash={reg_hash}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
