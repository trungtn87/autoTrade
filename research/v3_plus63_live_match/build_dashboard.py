"""Build a standalone 100% offline local dashboard for PLUS63_LIVE_MATCH_V1.

Works directly via file:/// (embedded JSON data, zero external CDN dependencies)
and also saves dashboard/data.json for programmatic consumers.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
RESEARCH_DIR = HERE.parent
DASH_DIR = HERE / "dashboard"
DASH_DIR.mkdir(parents=True, exist_ok=True)

P63_LF_DIR = RESEARCH_DIR / "v3_plus63_live_form"
P63_OPT_DIR = RESEARCH_DIR / "v3_plus63_official"


def _daily_series(df: pd.DataFrame, all_days: pd.DatetimeIndex) -> tuple[list[float], list[float]]:
    if df.empty:
        return [0.0] * len(all_days), [0.0] * len(all_days)
    exit_day = pd.to_datetime(df["exit_time_ms"], unit="ms", utc=True).dt.normalize()
    daily = df.groupby(exit_day)["pnl_own_entry"].sum().reindex(all_days, fill_value=0.0)
    eq = daily.cumsum().to_numpy(dtype=np.float64)
    peak = np.maximum.accumulate(np.maximum(eq, 0.0))
    dd = peak - eq
    return [round(float(x), 2) for x in eq], [round(float(x), 2) for x in dd]


def _pf(vals: np.ndarray) -> float:
    g = float(vals[vals > 0].sum())
    l = float(np.abs(vals[vals < 0].sum()))
    return round(g / l, 3) if l > 0 else (999.0 if g > 0 else 0.0)


def _split_metrics(df: pd.DataFrame, split: str) -> dict[str, Any]:
    if split == "DEV":
        sub = df.loc[df["entry_time_ms"] < int(pd.Timestamp("2025-11-01T00:00:00Z").timestamp() * 1000)]
    elif split == "VAL":
        s = int(pd.Timestamp("2025-11-01T00:00:00Z").timestamp() * 1000)
        e = int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000)
        sub = df.loc[(df["entry_time_ms"] >= s) & (df["entry_time_ms"] < e)]
    elif split == "HOLD":
        s = int(pd.Timestamp("2026-05-01T00:00:00Z").timestamp() * 1000)
        sub = df.loc[df["entry_time_ms"] >= s]
    else:
        sub = df
    if sub.empty:
        return {"trades": 0, "net": 0.0, "pf": 0.0, "wr": 0.0, "cdd": 0.0, "streak": 0, "buy_net": 0.0, "sell_net": 0.0}
    sub = sub.sort_values(["exit_time_ms", "strategy_key"], kind="mergesort")
    pnl = sub["pnl_own_entry"].to_numpy(dtype=np.float64)
    cum = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.maximum(cum, 0.0))
    cdd = float(np.max(peak - cum)) if len(cum) else 0.0
    max_s = cur = 0
    for v in pnl:
        if v <= 0:
            cur += 1
            if cur > max_s:
                max_s = cur
        else:
            cur = 0
    is_buy = sub["side"].eq("BUY").to_numpy()
    return {
        "trades": int(len(sub)),
        "net": round(float(pnl.sum()), 2),
        "pf": _pf(pnl),
        "wr": round(float((pnl > 0).mean() * 100.0), 2),
        "cdd": round(cdd, 2),
        "streak": int(max_s),
        "buy_net": round(float(pnl[is_buy].sum()), 2),
        "sell_net": round(float(pnl[~is_buy].sum()), 2),
    }


def build_data() -> dict[str, Any]:
    manifest = json.loads((HERE / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    reg = pd.read_csv(HERE / "REGISTRY_63_LIVE_MATCH.csv")
    port_sum = pd.read_csv(HERE / "PORTFOLIO_SUMMARY.csv")
    port_cmp = pd.read_csv(HERE / "COMPARISON_PORTFOLIOS.csv")
    ps = pd.read_csv(HERE / "PER_STRATEGY.csv")
    monthly_df = pd.read_csv(HERE / "MONTHLY_SUMMARY.csv")
    blocked_df = pd.read_csv(HERE / "BLOCKED_SIGNALS.csv")

    l_mt = pd.read_parquet(HERE / "TRADE_LEDGER_PLUS63_LIVE_MATCH.parquet")
    l_lf = pd.read_parquet(P63_LF_DIR / "TRADE_LEDGER_PLUS63_LIVE_FORM.parquet")
    l_opt = pd.read_parquet(P63_OPT_DIR / "TRADE_LEDGER_PLUS63.parquet")

    all_days = pd.date_range("2023-11-01", "2026-10-31", freq="D", tz="UTC")
    day_labels = [d.strftime("%Y-%m-%d") for d in all_days]
    val_idx = int((pd.Timestamp("2025-11-01", tz="UTC") - all_days[0]).days)
    hold_idx = int((pd.Timestamp("2026-05-01", tz="UTC") - all_days[0]).days)

    m2m_lookup: dict[tuple[str, str], dict[str, float]] = {}
    for r in port_cmp.itertuples():
        m2m_lookup[(str(r.profile), str(r.portfolio))] = {
            "full_m2m_dd": round(float(r.full_m2m_dd), 2),
            "dv_m2m_dd": round(float(r.dv_m2m_dd), 2),
            "hold_m2m_dd": round(float(r.hold_m2m_dd), 2),
            "peak_margin": round(float(r.peak_margin), 0),
            "peak_legs": int(r.peak_concurrent_legs),
            "fees": round(float(r.fees), 2),
            "funding": round(float(r.funding), 2),
            "slippage": round(float(r.slippage), 2),
        }

    # Exact per-period M2M DD for PLUS63_LIVE_MATCH_V1, PLUS63_LIVE_FORM, and PLUS63_OPT_V1
    split_m2m: dict[tuple[str, str, str], float] = {}
    for r in port_sum.itertuples():
        sp = "3Y" if str(r.period) == "FULL" else str(r.period)
        split_m2m[(str(r.profile), "PLUS63_LIVE_MATCH_V1", sp)] = round(float(r.max_dd_m2m), 2)
        split_m2m[(str(r.profile), "PLUS63_LIVE_FORM", sp)] = round(float(r.live_form_m2m_dd), 2)
        split_m2m[(str(r.profile), "PLUS63_OPT_V1", sp)] = round(float(r.plus63_opt_m2m_dd), 2)

    portfolios = ["PLUS63_LIVE_MATCH_V1", "PLUS63_LIVE_FORM", "PLUS63_OPT_V1"]
    profiles = ["STRESS", "BASE", "IDEAL"]
    splits = ["3Y", "DEV", "VAL", "HOLD"]

    step = 3
    sample_idx = sorted(set(list(range(0, len(day_labels), step)) + [len(day_labels) - 1, val_idx, hold_idx]))
    sampled_days = [day_labels[i] for i in sample_idx]
    sampled_val_idx = sample_idx.index(val_idx)
    sampled_hold_idx = sample_idx.index(hold_idx)

    summary: dict[str, dict[str, dict[str, Any]]] = {}
    curves: dict[str, dict[str, dict[str, list[float]]]] = {}
    for prof in profiles:
        summary[prof] = {}
        curves[prof] = {}
        df_map = {
            "PLUS63_LIVE_MATCH_V1": l_mt.loc[l_mt["profile"].eq(prof)],
            "PLUS63_LIVE_FORM": l_lf.loc[l_lf["profile"].eq(prof)],
            "PLUS63_OPT_V1": l_opt.loc[l_opt["profile"].eq(prof)],
        }
        for pname in portfolios:
            dfp = df_map[pname]
            eq, dd = _daily_series(dfp, all_days)
            curves[prof][pname] = {
                "eq": [eq[i] for i in sample_idx],
                "dd": [dd[i] for i in sample_idx],
            }
            summary[prof][pname] = {}
            ml = m2m_lookup[(prof, pname)]
            for sp in splits:
                m = _split_metrics(dfp, sp)
                m["m2m_dd"] = split_m2m.get((prof, pname, sp))
                m["net_over_m2m"] = round(m["net"] / m["m2m_dd"], 2) if m["m2m_dd"] else None
                m["peak_margin"] = ml["peak_margin"]
                m["peak_legs"] = ml["peak_legs"]
                m["fees"] = ml["fees"]
                m["funding"] = ml["funding"]
                m["slippage"] = ml["slippage"]
                summary[prof][pname][sp] = m

    monthly: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for prof in profiles:
        monthly[prof] = {}
        for sym in ("ALL", "BTC-USDT", "ETH-USDT"):
            sub = monthly_df.loc[monthly_df["profile"].eq(prof) & monthly_df["symbol"].eq(sym)].sort_values("month")
            monthly[prof][sym] = [
                {
                    "month": str(r.month),
                    "trades": int(r.trades),
                    "wins": int(r.wins),
                    "losses": int(r.losses),
                    "wr": round(float(r.win_rate_pct), 1),
                    "net": round(float(r.net_own), 2),
                    "cum": round(float(r.cum_net), 2),
                    "lf": round(float(r.live_form_net), 2),
                    "delta": round(float(r.delta_vs_live_form), 2),
                }
                for r in sub.itertuples()
            ]

    reg_map = reg.set_index("strategy_key")
    strategies: dict[str, list[dict[str, Any]]] = {}
    for prof in profiles:
        sub = ps.loc[ps["profile"].eq(prof)]
        rows = []
        for r in sub.itertuples():
            rm = reg_map.loc[str(r.strategy_key)]
            tags = []
            if float(rm["tp_mult"]) != 1.0 or float(rm["sl_mult"]) != 1.0:
                tags.append(f"TP×{rm['tp_mult']:.2f}/SL×{rm['sl_mult']:.2f}")
            if pd.notna(rm["sl_max_cap"]):
                tags.append(f"SL≤{float(rm['sl_max_cap'])*100:.1f}%")
            if str(rm["filter_name"]) not in ("NONE", "nan"):
                tags.append(str(rm["filter_name"]))
            if pd.notna(rm["rr_ratio"]) and str(r.source_group) == "ICT6" and float(rm["rr_ratio"]) != 2.0:
                tags.append(f"RR:{float(rm['rr_ratio']):.2f}")
            if pd.notna(rm["sl_buffer_atr"]) and float(rm["sl_buffer_atr"]) != 0.25:
                tags.append(f"BUF:{float(rm['sl_buffer_atr']):.2f}")
            if pd.notna(rm["min_sl_pct"]) and str(r.source_group) == "ICT6":
                tags.append(f"SL≥{float(rm['min_sl_pct'])*100:.1f}%")
            rows.append({
                "key": str(r.strategy_key),
                "display_id": str(r.display_id),
                "symbol": str(r.symbol),
                "group": str(r.source_group),
                "tf": str(r.timeframe),
                "guard": str(r.guard_mode),
                "veto": str(r.entry_veto),
                "blocked": int(r.blocked_trades),
                "cfg": " · ".join(tags) if tags else "Gốc (no BE/TS)",
                "trades": int(r.trades),
                "net": round(float(r.net_own), 2),
                "pf": round(float(r.profit_factor), 2),
                "wr": round(float(r.win_rate_pct), 1),
                "cdd": round(float(r.closed_dd), 2),
                "m2m": round(float(r.standalone_m2m_dd), 2),
                "dev": round(float(r.dev_net), 2),
                "val": round(float(r.val_net), 2),
                "hold": round(float(r.hold_net), 2),
                "hold_pf": round(float(r.hold_pf), 2),
                "d_lf": round(float(r.delta_vs_live_form_full), 2),
                "d_opt": round(float(r.delta_vs_plus63_opt_full), 2),
                "buy": round(float(r.buy_net), 2),
                "sell": round(float(r.sell_net), 2),
            })
        strategies[prof] = rows

    groups: dict[str, list[dict[str, Any]]] = {}
    for prof in profiles:
        sub = ps.loc[ps["profile"].eq(prof)]
        g_rows = []
        for sg in ("PRUNE23", "TV20", "ICT6", "NEW_INTRADAY", "NEW_SWING", "NEW_ORTHO"):
            gs = sub.loc[sub["source_group"].eq(sg)]
            g_rows.append({
                "group": sg,
                "count": int(len(gs)),
                "trades": int(gs["trades"].sum()),
                "blocked": int(gs["blocked_trades"].sum()),
                "net": round(float(gs["net_own"].sum()), 2),
                "dev": round(float(gs["dev_net"].sum()), 2),
                "val": round(float(gs["val_net"].sum()), 2),
                "hold": round(float(gs["hold_net"].sum()), 2),
                "d_lf": round(float(gs["delta_vs_live_form_full"].sum()), 2),
            })
        groups[prof] = g_rows

    return {
        "meta": {
            "version": manifest["version"],
            "portfolio": manifest["portfolio"],
            "supersedes": manifest["supersedes"],
            "base_no_veto_version": manifest["base_no_veto_version"],
            "status": manifest["status"],
            "owner_decision_date": manifest["owner_decision_date"],
            "live_reference": manifest["live_reference"],
            "registry_sha256": manifest["registry_sha256"],
            "entry_veto_counts": manifest["entry_veto_counts"],
            "strategy_count": manifest["strategy_count"],
            "symbol_counts": manifest["symbol_counts"],
            "initial_equity_usd": manifest["initial_equity_usd"],
            "notional_usd": manifest["notional_per_trade_usd"],
            "blocked_candidate_signals": int(len(blocked_df)),
            "blocked_would_fill_trades": int(blocked_df["would_fill_no_veto"].sum()),
            "days": sampled_days,
            "val_idx": sampled_val_idx,
            "hold_idx": sampled_hold_idx,
        },
        "summary": summary,
        "curves": curves,
        "monthly": monthly,
        "strategies": strategies,
        "groups": groups,
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>AutoTrade V3 · Local Official Benchmark · PLUS63_LIVE_MATCH_V1</title>
<style>
  :root {
    --bg: #090e17; --panel: #111927; --panel2: #162134; --border: #23324b;
    --text: #e8eff9; --muted: #8ca0be; --accent: #38bdf8; --accent2: #a78bfa;
    --green: #22c55e; --red: #ef4444; --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.45; }
  .wrap { max-width: 1420px; margin: 0 auto; padding: 18px 20px 48px; }
  .banner {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    background: linear-gradient(90deg, rgba(34,197,94,.13), rgba(56,189,248,.12));
    border: 1px solid rgba(34,197,94,.42); border-radius: 12px; padding: 12px 16px; margin-bottom: 16px; font-size: 13px;
  }
  .note-box {
    background: rgba(245,158,11,.08); border: 1px solid rgba(245,158,11,.35);
    border-radius: 10px; padding: 10px 14px; margin-bottom: 14px; font-size: 12px; color: #fde68a;
  }
  .badge { display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 600; background: rgba(56,189,248,.15); color: #7dd3fc; border: 1px solid rgba(56,189,248,.35); white-space: nowrap; }
  .badge.green { background: rgba(34,197,94,.16); color: #86efac; border-color: rgba(34,197,94,.4); }
  .badge.amber { background: rgba(245,158,11,.15); color: #fcd34d; border-color: rgba(245,158,11,.35); }
  .badge.purple { background: rgba(167,139,250,.15); color: #c4b5fd; border-color: rgba(167,139,250,.35); }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 14px; margin-bottom: 16px; }
  h1 { margin: 0; font-size: 25px; letter-spacing: -.02em; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .seg { display: inline-flex; background: var(--panel); border: 1px solid var(--border); border-radius: 9px; padding: 3px; gap: 2px; }
  .seg button { border: 0; background: transparent; color: var(--muted); padding: 6px 11px; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; }
  .seg button.active { background: var(--accent); color: #051320; }
  .grid-kpi { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .kpi-label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
  .kpi-val { font-size: 22px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .kpi-sub { font-size: 12px; margin-top: 3px; font-variant-numeric: tabular-nums; }
  .pos { color: var(--green); } .neg { color: var(--red); } .muted { color: var(--muted); }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 14px; }
  @media (max-width: 980px) { .grid-2 { grid-template-columns: 1fr; } }
  .card h2 { margin: 0 0 10px; font-size: 15px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
  svg.chart { width: 100%; height: 255px; display: block; }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 11.5px; color: var(--muted); }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 4px; vertical-align: middle; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
  th, td { padding: 8px 8px; border-bottom: 1px solid rgba(35,50,75,.72); text-align: right; white-space: nowrap; }
  th:first-child, td:first-child, th.l, td.l { text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; position: sticky; top: 0; background: var(--panel); z-index: 1; cursor: pointer; }
  tr.hl { background: rgba(56,189,248,.09); font-weight: 600; }
  tr:hover { background: rgba(255,255,255,.03); }
  .scroll-tbl { max-height: 410px; overflow: auto; border-radius: 8px; border: 1px solid rgba(35,50,75,.65); }
  .filter-bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; align-items: center; }
  select, input { background: var(--panel2); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 6px 10px; font-size: 12px; }
  footer { margin-top: 20px; color: var(--muted); font-size: 12px; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; border-top: 1px solid var(--border); padding-top: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="banner">
    <div><strong style="color:#86efac;">★ BENCHMARK LOCAL CHÍNH</strong> — <code>PLUS63_LIVE_MATCH_V1</code> (63 CL · không BE/TS · bật 7 bộ lọc vào lệnh <code>main@6075e4b</code>: 6 <code>D6</code> + 1 <code>NO_SUN</code>). <em>Live VPS &amp; DB không đổi.</em></div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;" id="metaBadges"></div>
  </div>

  <div class="note-box">
    <strong>Lưu ý đối chiếu &amp; HOLD:</strong> (1) Backtest giả định nến đồng coin kia luôn đến đúng giờ; trên live nến BTC đôi khi trễ khiến D6 của 5 chiến lược ETH bị bỏ qua — các lệnh lệch đó xếp nhóm <em>"D6 thiếu nến BTC"</em>, không tính là lỗi. (2) Quyết định giữ <code>ETH-USDT/31009</code> (TV09) và <code>BTC-USDT/104</code> (C14) được đưa ra sau khi đã xem HOLD, nên HOLD không còn là kiểm chứng độc lập cho hai chiến lược này.
  </div>

  <header>
    <div>
      <h1>AutoTrade V3 · <span style="color:var(--accent)">PLUS63_LIVE_MATCH_V1</span></h1>
      <div class="sub">Khớp hành vi live <code>main@6075e4b</code> (bỏ BE &amp; time-stop + chạy <code>entry_veto.py</code> trước guard) · Bản trước: <code>PLUS63_OPT_V1</code></div>
    </div>
    <div class="controls">
      <div class="seg" id="profileSeg">
        <button data-v="STRESS" class="active">STRESS (5 bps)</button>
        <button data-v="BASE">BASE (2 bps)</button>
        <button data-v="IDEAL">IDEAL (0 bps)</button>
      </div>
      <div class="seg" id="splitSeg">
        <button data-v="3Y" class="active">3Y</button>
        <button data-v="DEV">DEV</button>
        <button data-v="VAL">VAL</button>
        <button data-v="HOLD">HOLD</button>
      </div>
    </div>
  </header>

  <div class="grid-kpi" id="kpiGrid"></div>

  <div class="grid-2">
    <div class="card">
      <h2>
        <span>Đường cong PnL tích lũy (3 năm)</span>
        <span class="legend">
          <span><i class="dot" style="background:#38bdf8"></i>PLUS63_LIVE_MATCH_V1</span>
          <span><i class="dot" style="background:#a78bfa"></i>PLUS63_LIVE_FORM (0 lọc)</span>
          <span><i class="dot" style="background:#64748b"></i>PLUS63_OPT_V1 (cũ)</span>
        </span>
      </h2>
      <svg class="chart" id="eqChart" viewBox="0 0 650 255"></svg>
    </div>
    <div class="card">
      <h2>
        <span>Drawdown đóng theo ngày (3 năm)</span>
        <span class="legend">
          <span><i class="dot" style="background:#22c55e"></i>PLUS63_LIVE_MATCH_V1</span>
          <span><i class="dot" style="background:#a78bfa"></i>PLUS63_LIVE_FORM</span>
        </span>
      </h2>
      <svg class="chart" id="ddChart" viewBox="0 0 650 255"></svg>
    </div>
  </div>

  <div class="card" style="margin-bottom:14px;">
    <h2><span>So sánh danh mục mốc</span><span class="muted" id="cmpSub" style="font-size:12px;"></span></h2>
    <div class="scroll-tbl" style="max-height:none;">
      <table id="cmpTbl"></table>
    </div>
  </div>

  <div class="grid-2">
    <div class="card">
      <h2>
        <span>PnL theo tháng · LIVE_MATCH vs LIVE_FORM</span>
        <div class="seg" id="moSymSeg">
          <button data-v="ALL" class="active">ALL</button>
          <button data-v="BTC-USDT">BTC</button>
          <button data-v="ETH-USDT">ETH</button>
        </div>
      </h2>
      <svg class="chart" id="moChart" viewBox="0 0 650 255"></svg>
    </div>
    <div class="card">
      <h2><span>Đóng góp theo nhóm chiến lược (63 CL)</span><span class="badge purple" id="grpProfBadge">STRESS</span></h2>
      <div class="scroll-tbl" style="max-height:255px;">
        <table id="grpTbl"></table>
      </div>
    </div>
  </div>

  <div class="card" style="margin-bottom:14px;">
    <h2><span>Bảng hiệu quả 36 tháng (2023-11 → 2026-10)</span><span class="muted" id="moTblSub" style="font-size:12px;"></span></h2>
    <div class="scroll-tbl" style="max-height:340px;">
      <table id="moTbl"></table>
    </div>
  </div>

  <div class="card">
    <h2><span>Chi tiết đầy đủ 63 chiến lược (bấm tiêu đề cột để sắp xếp)</span><span class="muted" id="stratCount" style="font-size:12px;"></span></h2>
    <div class="filter-bar">
      <select id="fSym"><option value="">Tất cả coin</option><option value="BTC-USDT">BTC-USDT</option><option value="ETH-USDT">ETH-USDT</option></select>
      <select id="fGrp"><option value="">Tất cả nhóm</option><option value="PRUNE23">PRUNE23</option><option value="TV20">TV20</option><option value="ICT6">ICT6</option><option value="NEW_INTRADAY">NEW_INTRADAY</option><option value="NEW_SWING">NEW_SWING</option><option value="NEW_ORTHO">NEW_ORTHO</option></select>
      <select id="fVeto"><option value="">Mọi bộ lọc</option><option value="D6">D6 (6)</option><option value="NO_SUN">NO_SUN (1)</option><option value="NONE">NONE (56)</option></select>
      <input id="fSearch" placeholder="Tìm chiến lược (vd: C14, TV07, C1, O2)..." style="min-width:230px;" />
    </div>
    <div class="scroll-tbl" style="max-height:520px;">
      <table id="stratTbl"></table>
    </div>
  </div>

  <footer id="footInfo"></footer>
</div>

<script>
window.__DASHBOARD_DATA__ = __DATA_JSON__;
</script>
<script>
(function() {
  const DATA = window.__DASHBOARD_DATA__;
  const state = { profile: "STRESS", split: "3Y", moSym: "ALL", sortCol: "net", sortDir: -1 };

  const fmtSign = (v, d=2) => (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(d);
  const fmtUsd = (v) => fmtSign(v, 2) + " USD";
  const cls = (v, inv=false) => (inv ? v < -1e-6 : v > 1e-6) ? "pos" : ((inv ? v > 1e-6 : v < -1e-6) ? "neg" : "muted");

  function initMeta() {
    const m = DATA.meta;
    document.getElementById("metaBadges").innerHTML = `
      <span class="badge green">Chốt: ${m.owner_decision_date}</span>
      <span class="badge">BTC: ${m.symbol_counts["BTC-USDT"]} · ETH: ${m.symbol_counts["ETH-USDT"]}</span>
      <span class="badge purple">D6: ${m.entry_veto_counts.D6} · NO_SUN: ${m.entry_veto_counts.NO_SUN}</span>
      <span class="badge amber">SHA: ${m.registry_sha256.slice(0, 10)}</span>
    `;
    document.getElementById("footInfo").innerHTML = `
      <span>Benchmark chính: <strong>${m.version}</strong> · Nguồn bộ lọc: <code>${m.live_reference}</code> · Bản trước: <code>${m.supersedes}</code></span>
      <span>Vốn: $${m.initial_equity_usd} · Notional: $${m.notional_usd}/lệnh · Chặn: ${m.blocked_would_fill_trades} lệnh (${m.blocked_candidate_signals} tín hiệu)</span>
    `;
  }

  function renderKPIs() {
    const mt = DATA.summary[state.profile]["PLUS63_LIVE_MATCH_V1"][state.split];
    const lf = DATA.summary[state.profile]["PLUS63_LIVE_FORM"][state.split];
    const dNet = mt.net - lf.net;
    const dCdd = mt.cdd - lf.cdd;
    const dM2m = (mt.m2m_dd !== null && lf.m2m_dd !== null) ? mt.m2m_dd - lf.m2m_dd : null;
    const cards = [
      ["Net PnL (LIVE_MATCH)", `$${mt.net.toFixed(2)}`, `${fmtUsd(dNet)} vs LIVE_FORM`, cls(dNet)],
      ["Profit Factor", mt.pf.toFixed(3), `LIVE_FORM: ${lf.pf.toFixed(3)} (${fmtSign(mt.pf - lf.pf, 3)})`, cls(mt.pf - lf.pf)],
      ["Số lệnh", mt.trades.toLocaleString("vi-VN"), `Bỏ ${lf.trades - mt.trades} lệnh · WR ${mt.wr.toFixed(1)}%`, "muted"],
      ["Closed DD", `$${mt.cdd.toFixed(2)}`, `${fmtUsd(dCdd)} vs LIVE_FORM · Streak ${lf.streak}→${mt.streak}`, cls(dCdd, true)],
      ["M2M DD (1m exact)", mt.m2m_dd !== null ? `$${mt.m2m_dd.toFixed(2)}` : "N/A", dM2m !== null ? `${fmtSign(dM2m)} vs LF · R=${mt.net_over_m2m.toFixed(2)}` : "—", dM2m !== null ? cls(dM2m, true) : "muted"],
      ["Tải danh mục", `${mt.peak_legs} lệnh mở`, `Peak margin $${mt.peak_margin}`, "muted"],
    ];
    document.getElementById("kpiGrid").innerHTML = cards.map(([l, v, s, c]) => `
      <div class="card">
        <div class="kpi-label">${l} · ${state.split}</div>
        <div class="kpi-val">${v}</div>
        <div class="kpi-sub ${c}">${s}</div>
      </div>`).join("");
  }

  function drawLines(svgId, seriesList) {
    const svg = document.getElementById(svgId);
    const W = 650, H = 255, P = { l: 54, r: 16, t: 16, b: 28 };
    const n = DATA.meta.days.length;
    const allY = seriesList.flatMap(s => s.data).concat([0]);
    let minY = Math.min(...allY), maxY = Math.max(...allY);
    if (Math.abs(maxY - minY) < 1) { maxY += 10; minY -= 10; }
    const pad = (maxY - minY) * 0.08; minY -= pad; maxY += pad;
    const sx = i => P.l + (i / Math.max(1, n - 1)) * (W - P.l - P.r);
    const sy = v => P.t + (1 - (v - minY) / (maxY - minY)) * (H - P.t - P.b);

    let out = "";
    for (let k = 0; k <= 4; k++) {
      const yv = minY + (maxY - minY) * (k / 4);
      const y = sy(yv);
      out += `<line x1="${P.l}" y1="${y.toFixed(1)}" x2="${W - P.r}" y2="${y.toFixed(1)}" stroke="#1e2b40" stroke-width="1"/>`;
      out += `<text x="${P.l - 6}" y="${(y + 4).toFixed(1)}" fill="#8ca0be" font-size="10" text-anchor="end">${yv.toFixed(0)}</text>`;
    }
    [[DATA.meta.val_idx, "VAL"], [DATA.meta.hold_idx, "HOLD"]].forEach(([idx, lbl]) => {
      const x = sx(idx);
      out += `<line x1="${x.toFixed(1)}" y1="${P.t}" x2="${x.toFixed(1)}" y2="${H - P.b}" stroke="#334155" stroke-dasharray="4 3" stroke-width="1"/>`;
      out += `<text x="${(x + 3).toFixed(1)}" y="${P.t + 10}" fill="#94a3b8" font-size="9.5">${lbl}</text>`;
    });
    if (minY < 0 && maxY > 0) {
      const zy = sy(0);
      out += `<line x1="${P.l}" y1="${zy.toFixed(1)}" x2="${W - P.r}" y2="${zy.toFixed(1)}" stroke="#475569" stroke-width="1"/>`;
    }
    seriesList.forEach(s => {
      const pts = s.data.map((v, i) => `${sx(i).toFixed(1)},${sy(v).toFixed(1)}`).join(" ");
      out += `<polyline fill="none" stroke="${s.color}" stroke-width="${s.width || 2}" stroke-opacity="${s.opacity || 1}" points="${pts}"/>`;
    });
    [0, Math.floor(n * 0.33), Math.floor(n * 0.66), n - 1].forEach(i => {
      out += `<text x="${sx(i).toFixed(1)}" y="${H - 8}" fill="#8ca0be" font-size="10" text-anchor="middle">${DATA.meta.days[i].slice(0, 7)}</text>`;
    });
    svg.innerHTML = out;
  }

  function renderCharts() {
    const c = DATA.curves[state.profile];
    drawLines("eqChart", [
      { data: c["PLUS63_OPT_V1"].eq, color: "#64748b", width: 1.5, opacity: 0.75 },
      { data: c["PLUS63_LIVE_FORM"].eq, color: "#a78bfa", width: 1.7, opacity: 0.9 },
      { data: c["PLUS63_LIVE_MATCH_V1"].eq, color: "#38bdf8", width: 2.3 },
    ]);
    drawLines("ddChart", [
      { data: c["PLUS63_LIVE_FORM"].dd, color: "#a78bfa", width: 1.6, opacity: 0.85 },
      { data: c["PLUS63_LIVE_MATCH_V1"].dd, color: "#22c55e", width: 2.1 },
    ]);
  }

  function renderCompareTable() {
    document.getElementById("cmpSub").textContent = `${state.profile} · Kỳ: ${state.split}`;
    const names = [
      ["PLUS63_LIVE_MATCH_V1", "★ PLUS63_LIVE_MATCH_V1 (Chính · 7 lọc)", true],
      ["PLUS63_LIVE_FORM", "PLUS63_LIVE_FORM (0 lọc · không BE/TS)", false],
      ["PLUS63_OPT_V1", "PLUS63_OPT_V1 (Trước · có BE/TS)", false],
    ];
    const lf = DATA.summary[state.profile]["PLUS63_LIVE_FORM"][state.split];
    const head = `<thead><tr><th class="l">Danh mục</th><th>Trades</th><th>Net ($)</th><th>Δ vs LF</th><th>PF</th><th>WR%</th><th>Closed DD</th><th>M2M DD</th><th>Net/M2M</th><th>BUY</th><th>SELL</th></tr></thead>`;
    const body = names.map(([k, lbl, hl]) => {
      const r = DATA.summary[state.profile][k][state.split];
      const dn = r.net - lf.net;
      return `<tr class="${hl ? 'hl' : ''}">
        <td class="l">${lbl}</td>
        <td>${r.trades.toLocaleString("vi-VN")}</td>
        <td class="${cls(r.net)}">$${r.net.toFixed(2)}</td>
        <td class="${k === 'PLUS63_LIVE_FORM' ? 'muted' : cls(dn)}">${k === 'PLUS63_LIVE_FORM' ? '—' : fmtSign(dn)}</td>
        <td>${r.pf.toFixed(3)}</td>
        <td>${r.wr.toFixed(1)}%</td>
        <td>$${r.cdd.toFixed(2)}</td>
        <td>${r.m2m_dd !== null ? '$' + r.m2m_dd.toFixed(2) : '—'}</td>
        <td>${r.net_over_m2m !== null ? r.net_over_m2m.toFixed(2) : '—'}</td>
        <td class="${cls(r.buy_net)}">${fmtSign(r.buy_net)}</td>
        <td class="${cls(r.sell_net)}">${fmtSign(r.sell_net)}</td>
      </tr>`;
    }).join("");
    document.getElementById("cmpTbl").innerHTML = head + `<tbody>${body}</tbody>`;
  }

  function renderMonthly() {
    const rows = DATA.monthly[state.profile][state.moSym];
    document.getElementById("moTblSub").textContent = `${state.profile} · ${state.moSym} · ${rows.length} tháng`;
    const svg = document.getElementById("moChart");
    const W = 650, H = 255, P = { l: 48, r: 14, t: 18, b: 30 };
    const vals = rows.map(r => r.net).concat([0]);
    const minY = Math.min(...vals) * 1.12, maxY = Math.max(...vals) * 1.12;
    const sy = v => P.t + (1 - (v - minY) / Math.max(1, maxY - minY)) * (H - P.t - P.b);
    const zy = sy(0);
    const bw = (W - P.l - P.r) / rows.length;
    let out = `<line x1="${P.l}" y1="${zy.toFixed(1)}" x2="${W - P.r}" y2="${zy.toFixed(1)}" stroke="#475569"/>`;
    [minY, 0, maxY].forEach(v => {
      out += `<text x="${P.l - 5}" y="${(sy(v) + 4).toFixed(1)}" fill="#8ca0be" font-size="10" text-anchor="end">${v.toFixed(0)}</text>`;
    });
    rows.forEach((r, i) => {
      const x = P.l + i * bw + 1;
      const y = r.net >= 0 ? sy(r.net) : zy;
      const h = Math.max(1, Math.abs(sy(r.net) - zy));
      const col = r.net >= 0 ? "#22c55e" : "#ef4444";
      out += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${Math.max(2, bw - 2).toFixed(1)}" height="${h.toFixed(1)}" fill="${col}" fill-opacity="0.82"><title>${r.month}: ${fmtUsd(r.net)} (Δ vs LF: ${fmtUsd(r.delta)})</title></rect>`;
      if (i % 6 === 0 || i === rows.length - 1) {
        out += `<text x="${(x + bw / 2).toFixed(1)}" y="${H - 10}" fill="#8ca0be" font-size="9.5" text-anchor="middle">${r.month.slice(2)}</text>`;
      }
    });
    svg.innerHTML = out;

    const head = `<thead><tr><th class="l">Tháng</th><th>Lệnh</th><th>Thắng</th><th>Thua</th><th>Win%</th><th>LIVE_MATCH</th><th>LIVE_FORM</th><th>Δ vs LF</th><th>Lũy kế</th></tr></thead>`;
    const body = rows.slice().reverse().map(r => `
      <tr>
        <td class="l">${r.month}</td>
        <td>${r.trades}</td>
        <td class="pos">${r.wins}</td>
        <td class="neg">${r.losses}</td>
        <td>${r.wr.toFixed(1)}%</td>
        <td class="${cls(r.net)}">${fmtSign(r.net)}</td>
        <td class="${cls(r.lf)}">${fmtSign(r.lf)}</td>
        <td class="${cls(r.delta)}">${fmtSign(r.delta)}</td>
        <td class="${cls(r.cum)}">$${r.cum.toFixed(2)}</td>
      </tr>`).join("");
    document.getElementById("moTbl").innerHTML = head + `<tbody>${body}</tbody>`;
  }

  function renderGroups() {
    document.getElementById("grpProfBadge").textContent = state.profile;
    const rows = DATA.groups[state.profile];
    const head = `<thead><tr><th class="l">Nhóm</th><th>#CL</th><th>Trades</th><th>Chặn</th><th>DEV</th><th>VAL</th><th>HOLD</th><th>Full Net</th><th>Δ vs LF</th></tr></thead>`;
    const body = rows.map(r => `
      <tr>
        <td class="l"><strong>${r.group}</strong></td>
        <td>${r.count}</td>
        <td>${r.trades}</td>
        <td class="muted">${r.blocked}</td>
        <td class="${cls(r.dev)}">${fmtSign(r.dev)}</td>
        <td class="${cls(r.val)}">${fmtSign(r.val)}</td>
        <td class="${cls(r.hold)}">${fmtSign(r.hold)}</td>
        <td class="${cls(r.net)}"><strong>$${r.net.toFixed(2)}</strong></td>
        <td class="${cls(r.d_lf)}">${fmtSign(r.d_lf)}</td>
      </tr>`).join("");
    document.getElementById("grpTbl").innerHTML = head + `<tbody>${body}</tbody>`;
  }

  function renderStrategies() {
    const fSym = document.getElementById("fSym").value;
    const fGrp = document.getElementById("fGrp").value;
    const fVeto = document.getElementById("fVeto").value;
    const fQ = document.getElementById("fSearch").value.trim().toLowerCase();
    let rows = DATA.strategies[state.profile].filter(r =>
      (!fSym || r.symbol === fSym) &&
      (!fGrp || r.group === fGrp) &&
      (!fVeto || r.veto === fVeto) &&
      (!fQ || r.display_id.toLowerCase().includes(fQ) || r.key.toLowerCase().includes(fQ) || r.veto.toLowerCase().includes(fQ))
    );
    const col = state.sortCol, dir = state.sortDir;
    rows = rows.slice().sort((a, b) => {
      const va = a[col], vb = b[col];
      if (typeof va === "string") return va.localeCompare(vb) * dir;
      return ((va || 0) - (vb || 0)) * dir;
    });
    document.getElementById("stratCount").textContent = `${rows.length} / 63 chiến lược · ${state.profile}`;
    const cols = [
      ["display_id", "Chiến lược", "l"], ["group", "Nhóm", "l"], ["tf", "TF", "l"], ["guard", "Guard", "l"],
      ["veto", "Lọc vào lệnh", "l"], ["blocked", "Chặn", ""], ["trades", "Lệnh", ""], ["wr", "WR%", ""], ["pf", "PF", ""],
      ["dev", "DEV", ""], ["val", "VAL", ""], ["hold", "HOLD", ""], ["net", "Full Net", ""],
      ["d_lf", "Δ vs LF", ""], ["m2m", "M2M DD", ""],
    ];
    const head = `<thead><tr>${cols.map(([k, l, c]) => `<th class="${c}" data-col="${k}">${l}${state.sortCol === k ? (state.sortDir < 0 ? ' ▼' : ' ▲') : ''}</th>`).join("")}</tr></thead>`;
    const body = rows.map(r => `
      <tr>
        <td class="l"><strong>${r.display_id}</strong> <span class="muted" style="font-size:10.5px;">${r.symbol.split('-')[0]}</span></td>
        <td class="l"><span class="badge ${r.group === 'NEW_ORTHO' ? 'green' : (r.group.startsWith('NEW') ? 'purple' : '')}">${r.group}</span></td>
        <td class="l">${r.tf}</td>
        <td class="l">${r.guard}</td>
        <td class="l"><span class="badge ${r.veto === 'D6' ? 'amber' : (r.veto === 'NO_SUN' ? 'purple' : '')}">${r.veto}</span></td>
        <td class="muted">${r.blocked}</td>
        <td>${r.trades}</td>
        <td>${r.wr.toFixed(1)}%</td>
        <td>${r.pf.toFixed(2)}</td>
        <td class="${cls(r.dev)}">${fmtSign(r.dev)}</td>
        <td class="${cls(r.val)}">${fmtSign(r.val)}</td>
        <td class="${cls(r.hold)}">${fmtSign(r.hold)}</td>
        <td class="${cls(r.net)}"><strong>$${r.net.toFixed(2)}</strong></td>
        <td class="${cls(r.d_lf)}">${fmtSign(r.d_lf)}</td>
        <td>$${r.m2m.toFixed(2)}</td>
      </tr>`).join("");
    const tbl = document.getElementById("stratTbl");
    tbl.innerHTML = head + `<tbody>${body}</tbody>`;
    tbl.querySelectorAll("th[data-col]").forEach(th => {
      th.onclick = () => {
        const c = th.dataset.col;
        if (state.sortCol === c) state.sortDir *= -1;
        else { state.sortCol = c; state.sortDir = (c === "display_id" || c === "group" || c === "tf" || c === "veto") ? 1 : -1; }
        renderStrategies();
      };
    });
  }

  function renderAll() {
    renderKPIs();
    renderCharts();
    renderCompareTable();
    renderMonthly();
    renderGroups();
    renderStrategies();
  }

  function bindSeg(id, key) {
    document.getElementById(id).querySelectorAll("button").forEach(btn => {
      btn.onclick = () => {
        document.getElementById(id).querySelectorAll("button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        state[key] = btn.dataset.v;
        renderAll();
      };
    });
  }

  bindSeg("profileSeg", "profile");
  bindSeg("splitSeg", "split");
  bindSeg("moSymSeg", "moSym");
  ["fSym", "fGrp", "fVeto", "fSearch"].forEach(id => {
    document.getElementById(id).addEventListener("input", renderStrategies);
    document.getElementById(id).addEventListener("change", renderStrategies);
  });

  initMeta();
  renderAll();
})();
</script>
</body>
</html>
"""


def main() -> None:
    data = build_data()
    data_path = DASH_DIR / "data.json"
    data_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    data_path.write_text(data_json, encoding="utf-8")
    html = HTML_TEMPLATE.replace("__DATA_JSON__", data_json)
    html_path = DASH_DIR / "index.html"
    html_path.write_text(html, encoding="utf-8")
    print(f"Built {data_path} ({len(data_json):,} bytes) and {html_path} ({len(html):,} bytes)")


if __name__ == "__main__":
    main()
