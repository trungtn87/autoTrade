"""GUARD17 (PLUS43_GUARD17_V1) section renderer for the V3 LAB Backtest Dashboard."""
from __future__ import annotations

import html
from typing import Any

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from autotrade_v3.dashboard import guard17_source, plus44_source
from autotrade_v3.dashboard.ui_shared import style_plotly
from autotrade_v3.execution_guard import FROZEN_GUARD_PARAMS


def _fmt_money(v: float) -> str:
    sign = "+" if v >= 0 else "-"
    return f"{sign}${abs(v):,.2f}"


def render_guard17_dashboard() -> None:
    """Render official PLUS43_GUARD17_V1 overview, comparison, 43-strategy table & detail view."""
    bundle = guard17_source.load_guard17_bundle()
    if not bundle.get("verified"):
        st.error(f"LỖI XÁC MINH DỮ LIỆU GUARD17 (fail-closed): {bundle.get('error', 'unknown')}")
        return

    manifest: dict[str, Any] = bundle["manifest"]
    reg_df: pd.DataFrame = bundle["registry"]
    port_df: pd.DataFrame = bundle["portfolio"]
    combo_df: pd.DataFrame = bundle["per_combo"]
    bs_df: pd.DataFrame = bundle["buy_sell"]
    yr_df: pd.DataFrame = bundle["yearly"]
    eq_df: pd.DataFrame = bundle["daily_equity"]

    # Header & Default Controls (Defaults: GUARD17, BASE, FILL_C, OWN_ENTRY)
    st.markdown(
        '<div style="background:#0f172a;border:1px solid #35445b;border-radius:10px;padding:10px 14px;margin-bottom:10px">'
        f'<strong style="color:#36e394">PHIÊN BẢN CHÍNH THỨC: {html.escape(str(manifest.get("version", "PLUS43_GUARD17_V1")))}</strong> · '
        f'Danh mục: <code>PLUS43_GUARD17</code> · '
        f'Tổng: <strong>{len(reg_df)}</strong> chiến lược '
        f'(<strong>{int((reg_df["guard_mode"] != "M0").sum())}</strong> nâng cấp / '
        f'<strong>{int((reg_df["guard_mode"] == "M0").sum())}</strong> giữ nguyên M0) · '
        f'Registry hash: <code>{html.escape(str(manifest.get("registry_hash", ""))[:12])}</code>'
        '</div>',
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4 = st.columns([1.2, 1.2, 1.4, 2.0])
    with c1:
        profile = st.selectbox("Chi phí (Profile)", ["BASE", "STRESS"], index=0, key="g17_profile")
    with c2:
        fill_policy = st.selectbox("Mô hình khớp M3", ["FILL_C", "FILL_B"], index=0, key="g17_fill")
    with c3:
        acct_basis = st.selectbox(
            "Cơ sở kế toán Portfolio",
            ["OWN_ENTRY", "VWAP"],
            index=0,
            key="g17_basis",
            help="Không trộn Own Entry với VWAP",
        )
    with c4:
        cmp_version = st.selectbox(
            "So sánh phiên bản",
            ["GUARD17 vs CONTROL43", "GUARD17 vs GUARD12", "GUARD17 vs PLUS43_V2_1_TP_ONLY", "PRUNE23_GUARD17 vs CONTROL", "TV20_GUARD17 vs CONTROL"],
            index=0,
            key="g17_cmp",
        )

    g17_row = port_df.loc[
        (port_df["version"] == "GUARD17")
        & (port_df["profile"] == profile)
        & (port_df["fill_policy"] == fill_policy)
    ].iloc[0]

    is_vwap = acct_basis == "VWAP"
    p_net = float(g17_row["net_vwap"] if is_vwap else g17_row["net_own_entry"])
    p_roi = float(g17_row["roi_vwap_pct"] if is_vwap else g17_row["roi_own_pct"])
    p_pf = float(g17_row["profit_factor_vwap"] if is_vwap else g17_row["profit_factor_own"])
    p_delta = float(g17_row["delta_vwap_vs_ctrl"] if is_vwap else g17_row["delta_own_vs_ctrl"])
    p_wr = float(g17_row["win_rate_pct"])
    p_trades = int(g17_row["trades"])
    p_dd_usd = float(g17_row["m2m_dd_usd"])
    p_dd_pct = float(g17_row["m2m_dd_pct"])
    p_fund = float(g17_row["funding_cost"])
    p_fee = float(g17_row["fee_total"])
    p_slip = float(g17_row["slippage_cost"])
    basis_lbl = "VWAP (Tài khoản BingX gộp)" if is_vwap else "Own Entry (Theo entry riêng từng lệnh)"

    st.markdown(
        f'<div class="nl-grid" data-testid="guard17-kpi-strip">'
        f'<div class="nl-tile"><div class="nl-tile-lbl">Net PnL ({html.escape(profile)} · {html.escape(fill_policy)})</div>'
        f'<div class="nl-tile-val {"nl-good" if p_net >= 0 else "nl-bad"}">{html.escape(_fmt_money(p_net))}</div>'
        f'<div class="nl-tile-sub">So với Control43: {html.escape(_fmt_money(p_delta))} · {html.escape(basis_lbl)}</div></div>'
        f'<div class="nl-tile"><div class="nl-tile-lbl">ROI (Vốn $1,000)</div>'
        f'<div class="nl-tile-val nl-cyan">{p_roi:+.2f}%</div>'
        f'<div class="nl-tile-sub">Profit Factor: {p_pf:.2f}</div></div>'
        f'<div class="nl-tile"><div class="nl-tile-lbl">Win Rate & Số lệnh</div>'
        f'<div class="nl-tile-val">{p_wr:.2f}%</div>'
        f'<div class="nl-tile-sub">{p_trades:,} lệnh khớp (từ {int(g17_row["total_signals"]):,} tín hiệu)</div></div>'
        f'<div class="nl-tile"><div class="nl-tile-lbl">M2M Max Drawdown</div>'
        f'<div class="nl-tile-val nl-warn">${p_dd_usd:,.2f}</div>'
        f'<div class="nl-tile-sub">{p_dd_pct:.2f}% từ đỉnh · ΔDD vs Ctrl: {float(g17_row["delta_dd_vs_ctrl"]):+.2f}$</div></div>'
        f'<div class="nl-tile"><div class="nl-tile-lbl">Chi phí giao dịch 3Y</div>'
        f'<div class="nl-tile-val" style="font-size:1.12rem">${p_fee:,.2f} phí</div>'
        f'<div class="nl-tile-sub">Slippage ${p_slip:,.2f} · Funding ${p_fund:,.2f}</div></div>'
        f'<div class="nl-tile"><div class="nl-tile-lbl">Hành vi Guard 15m</div>'
        f'<div class="nl-tile-val" style="font-size:1.12rem">{int(g17_row["fomo_signals"])} FOMO</div>'
        f'<div class="nl-tile-sub">Hủy {int(g17_row["cancelled_count"])} · Limit {int(g17_row["limit_fills"])} · TTL {int(g17_row["ttl_expired"])}</div></div>'
        f'</div>',
        unsafe_allow_html=True,
    )

    # Equity Curve & Version Comparison
    col_eq, col_cmp = st.columns([1.35, 1.0])
    with col_eq:
        fig = go.Figure()
        trace_specs = [("GUARD17", fill_policy, "#36e394", "solid")]
        if "CONTROL43" in cmp_version or "PRUNE23" in cmp_version or "TV20" in cmp_version:
            trace_specs.append(("CONTROL43", "NONE", "#94a3b8", "dot"))
        if "GUARD12" in cmp_version:
            trace_specs.append(("GUARD12", fill_policy, "#35d9ff", "dash"))
        for vname, fpol, col, dash in trace_specs:
            sub = eq_df.loc[(eq_df["version"] == vname) & (eq_df["fill_policy"] == fpol) & (eq_df["profile"] == profile)].sort_values("date_utc")
            if not sub.empty:
                fig.add_trace(
                    go.Scatter(
                        x=sub["date_utc"],
                        y=sub["equity_vwap"],
                        mode="lines",
                        name=f"{vname} ({fpol})",
                        line=dict(color=col, width=2.2, dash=dash),
                    )
                )
        fig.update_layout(title=f"Đường vốn BINGX_PORTFOLIO · {profile} ({fill_policy}) — Basis M2M AccountLedger")
        st.plotly_chart(style_plotly(fig, height=340), use_container_width=True, config={"displayModeBar": False})

    with col_cmp:
        # Build explicit version comparison rows without mixing accounting bases
        cmp_rows_html = ""
        p43_runs = {r.cost_profile: r for r in plus44_source.list_runs()}
        p43_prev = p43_runs.get(profile)
        if p43_prev is not None:
            cmp_rows_html += (
                f"<tr><td><strong>PLUS43_V2_1_TP_ONLY</strong> <span class='nl-badge nl-b-off'>ALL_SIGNALS</span></td>"
                f"<td style='text-align:right'>{int(p43_prev.entry_count or 0):,}</td>"
                f"<td style='text-align:right'>${float(p43_prev.net_profit or 0.0):,.2f}</td>"
                f"<td style='text-align:right'>—</td>"
                f"<td style='text-align:right'>{float(p43_prev.max_drawdown_m2m_pct or 0.0):.2f}%</td></tr>"
            )
        show_versions = [
            ("CONTROL43", "NONE"),
            ("GUARD12", fill_policy),
            ("GUARD17", fill_policy),
            ("PRUNE23_CONTROL", "NONE"),
            ("PRUNE23_GUARD17", fill_policy),
            ("TV20_CONTROL", "NONE"),
            ("TV20_GUARD17", fill_policy),
        ]
        for vn, fp in show_versions:
            sub = port_df.loc[(port_df["version"] == vn) & (port_df["fill_policy"] == fp) & (port_df["profile"] == profile)]
            if sub.empty:
                continue
            r = sub.iloc[0]
            nv = float(r["net_vwap"] if is_vwap else r["net_own_entry"])
            rv = float(r["roi_vwap_pct"] if is_vwap else r["roi_own_pct"])
            cmp_rows_html += (
                f"<tr><td><strong>{html.escape(vn)}</strong> <span class='nl-badge nl-b-sync'>BINGX</span></td>"
                f"<td style='text-align:right'>{int(r['trades']):,}</td>"
                f"<td style='text-align:right'>${nv:,.2f}</td>"
                f"<td style='text-align:right'>{rv:+.1f}%</td>"
                f"<td style='text-align:right'>${float(r['m2m_dd_usd']):,.2f} ({float(r['m2m_dd_pct']):.2f}%)</td></tr>"
            )
        st.markdown(
            f'<div style="font-weight:700;margin:4px 0">So sánh phiên bản ({html.escape(profile)} · {html.escape(acct_basis)} — KHÔNG trộn Standalone/Portfolio)</div>'
            f'<div class="nl-table-wrap"><table class="nl-table"><thead><tr>'
            f'<th>Phiên bản / Loại</th><th style="text-align:right">Lệnh</th>'
            f'<th style="text-align:right">Net PnL</th><th style="text-align:right">ROI</th>'
            f'<th style="text-align:right">Max DD</th></tr></thead><tbody>{cmp_rows_html}</tbody></table></div>',
            unsafe_allow_html=True,
        )

    # 43-Strategy Table + 5 Filters + Mobile Responsive Styles
    st.markdown(
        '<style>'
        '@media(max-width:640px){.g17-hide-sm{display:none!important}}'
        '</style>',
        unsafe_allow_html=True,
    )
    st.markdown(f"**Bảng 43 chiến lược Standalone (`M0` vs `GUARD17` · `{profile}` · `{fill_policy}` · Own Entry)**")
    f1, f2, f3, f4, f5 = st.columns(5)
    with f1:
        f_sym = st.selectbox("Symbol", ["Tất cả", "BTC-USDT", "ETH-USDT"], key="g17_f_sym")
    with f2:
        f_grp = st.selectbox("Nhóm", ["Tất cả", "PRUNE23", "TV20"], key="g17_f_grp")
    with f3:
        f_mode = st.selectbox("Guard Mode", ["Tất cả", "M3", "M2", "M1", "M0"], key="g17_f_mode")
    with f4:
        tfs = ["Tất cả"] + sorted(combo_df["timeframe"].astype(str).unique().tolist())
        f_tf = st.selectbox("Timeframe", tfs, key="g17_f_tf")
    with f5:
        f_dir = st.selectbox("Biến động Delta", ["Tất cả", "Tăng (>0)", "Không tăng (<=0)"], key="g17_f_dir")

    tbl = combo_df.loc[(combo_df["profile"] == profile) & (combo_df["fill_policy"] == fill_policy)].copy()
    if f_sym != "Tất cả":
        tbl = tbl.loc[tbl["symbol"] == f_sym]
    if f_grp != "Tất cả":
        tbl = tbl.loc[tbl["source_group"] == f_grp]
    if f_mode != "Tất cả":
        tbl = tbl.loc[tbl["guard_mode"] == f_mode]
    if f_tf != "Tất cả":
        tbl = tbl.loc[tbl["timeframe"] == f_tf]
    if f_dir == "Tăng (>0)":
        tbl = tbl.loc[tbl["delta_net_pnl"] > 1e-6]
    elif f_dir == "Không tăng (<=0)":
        tbl = tbl.loc[tbl["delta_net_pnl"] <= 1e-6]

    tbl = tbl.sort_values(["delta_net_pnl", "net_pnl"], ascending=[False, False])
    tbl_html = ""
    for r in tbl.to_dict("records"):
        dnet = float(r["delta_net_pnl"])
        dcls = "nl-good" if dnet > 1e-6 else ("nl-bad" if dnet < -1e-6 else "nl-mute")
        gm = str(r["guard_mode"])
        bcls = "nl-b-sync" if gm != "M0" else "nl-b-off"
        tbl_html += (
            f"<tr>"
            f"<td><strong>{html.escape(str(r['display_id']))}</strong></td>"
            f"<td>{html.escape(str(r['symbol']).split('-')[0])}</td>"
            f"<td>{html.escape(str(r['timeframe']))}</td>"
            f"<td><span class='nl-badge {bcls}'>{html.escape(gm)}</span></td>"
            f"<td class='g17-hide-sm' style='text-align:right'>{int(r['trades'])}</td>"
            f"<td class='g17-hide-sm' style='text-align:right'>{float(r['win_rate_pct']):.1f}%</td>"
            f"<td class='g17-hide-sm' style='text-align:right'>{float(r['profit_factor']):.2f}</td>"
            f"<td style='text-align:right'>${float(r['net_pnl']):,.2f}</td>"
            f"<td class='g17-hide-sm' style='text-align:right'>{float(r['roi_pct']):+.1f}%</td>"
            f"<td class='g17-hide-sm' style='text-align:right'>${float(r['max_dd_usd']):,.2f}</td>"
            f"<td style='text-align:right' class='{dcls}'>{dnet:+.2f}</td>"
            f"</tr>"
        )
    st.markdown(
        f'<div class="nl-table-wrap" data-testid="guard17-43-table"><table class="nl-table"><thead><tr>'
        f'<th>Combo</th><th>Coin</th><th>TF</th><th>Guard</th>'
        f'<th class="g17-hide-sm" style="text-align:right">Lệnh</th>'
        f'<th class="g17-hide-sm" style="text-align:right">WR</th>'
        f'<th class="g17-hide-sm" style="text-align:right">PF</th>'
        f'<th style="text-align:right">Net PnL</th>'
        f'<th class="g17-hide-sm" style="text-align:right">ROI</th>'
        f'<th class="g17-hide-sm" style="text-align:right">Max DD</th>'
        f'<th style="text-align:right">ΔNet vs M0</th>'
        f'</tr></thead><tbody>{tbl_html}</tbody></table></div>',
        unsafe_allow_html=True,
    )

    # Strategy Detail Inspector
    st.markdown("---")
    all_keys = reg_df.sort_values(["guard_mode", "display_id"], ascending=[False, True])["strategy_key"].tolist()
    label_map = {str(r["strategy_key"]): f"{r['display_id']} ({r['strategy_key']} · {r['guard_mode']} · {r['timeframe']})" for r in reg_df.to_dict("records")}
    sel_key = st.selectbox("Chi tiết chiến lược GUARD17", all_keys, format_func=lambda k: label_map.get(k, k), key="g17_detail_key")

    reg_row = reg_df.loc[reg_df["strategy_key"] == sel_key].iloc[0]
    det_b = combo_df.loc[(combo_df["strategy_key"] == sel_key) & (combo_df["profile"] == "BASE") & (combo_df["fill_policy"] == fill_policy)].iloc[0]
    det_s = combo_df.loc[(combo_df["strategy_key"] == sel_key) & (combo_df["profile"] == "STRESS") & (combo_df["fill_policy"] == fill_policy)].iloc[0]

    dc1, dc2 = st.columns([1.0, 1.4])
    with dc1:
        st.markdown(
            f'<div class="nl-rec-box" data-testid="guard17-detail-card">'
            f'<strong>{html.escape(str(reg_row["display_id"]))}</strong> · Canonical Key: <code>{html.escape(sel_key)}</code><br>'
            f'Nhóm: <strong>{html.escape(str(reg_row["source_group"]))}</strong> · TF: <strong>{html.escape(str(reg_row["timeframe"]))}</strong> · '
            f'TP/SL gốc: <code>{float(reg_row["tp_pct"])*100:.2f}% / {float(reg_row["sl_pct"])*100:.2f}%</code><br>'
            f'Guard Mode: <strong>{html.escape(str(reg_row["guard_mode"]))}</strong> · Side: <code>{html.escape(str(reg_row["side_policy"]))}</code> · '
            f'k=<code>{int(reg_row["k_m15"])}</code> · Wick th=<code>{FROZEN_GUARD_PARAMS.wick_threshold}</code> · INV=<code>{FROZEN_GUARD_PARAMS.invalidation_policy}</code><br>'
            f'BASE: M0 <code>${float(det_b["m0_net_pnl"]):.2f}</code> → GUARD17 <code>${float(det_b["net_pnl"]):.2f}</code> (<strong>{float(det_b["delta_net_pnl"]):+.2f}</strong>) · '
            f'STRESS: <code>${float(det_s["m0_net_pnl"]):.2f}</code> → <code>${float(det_s["net_pnl"]):.2f}</code> (<strong>{float(det_s["delta_net_pnl"]):+.2f}</strong>)<br>'
            f'FOMO ({html.escape(profile)}): <strong>{int(det_b["fomo_signals"] if profile == "BASE" else det_s["fomo_signals"])}</strong> · '
            f'Hủy: <strong>{int(det_b["cancelled_count"] if profile == "BASE" else det_s["cancelled_count"])}</strong> · '
            f'Trì hoãn: <strong>{int(det_b["delayed_count"] if profile == "BASE" else det_s["delayed_count"])}</strong> · '
            f'Limit khớp: <strong>{int(det_b["limit_filled_count"] if profile == "BASE" else det_s["limit_filled_count"])}</strong> · '
            f'Hết TTL: <strong>{int(det_b["ttl_expired_count"] if profile == "BASE" else det_s["ttl_expired_count"])}</strong>'
            f'</div>',
            unsafe_allow_html=True,
        )
        sub_bs = bs_df.loc[(bs_df["strategy_key"] == sel_key) & (bs_df["profile"] == profile) & (bs_df["fill_policy"] == fill_policy)]
        sub_yr = yr_df.loc[(yr_df["strategy_key"] == sel_key) & (yr_df["profile"] == profile) & (yr_df["fill_policy"] == fill_policy)]
        st.dataframe(sub_bs[["side", "m0_trades", "trades", "m0_net_pnl", "net_pnl"]], use_container_width=True, hide_index=True)
        st.dataframe(sub_yr[["period", "m0_net_pnl", "net_pnl", "delta_net_pnl"]], use_container_width=True, hide_index=True)

    with dc2:
        tr_df = guard17_source.load_combo_portfolio_trades(profile=profile, strategy_key=sel_key)
        if not tr_df.empty:
            tr_sorted = tr_df.sort_values("exit_time_ms")
            cum = np.cumsum(tr_sorted["pnl_own_entry"].to_numpy(dtype=float))
            peaks = np.maximum.accumulate(np.concatenate(([0.0], cum)))[1:]
            dd = cum - peaks
            fig_d = go.Figure()
            fig_d.add_trace(go.Scatter(x=list(range(1, len(cum) + 1)), y=cum, mode="lines", name="Cum PnL Own Entry ($)", line=dict(color="#36e394", width=2)))
            fig_d.add_trace(go.Scatter(x=list(range(1, len(dd) + 1)), y=dd, mode="lines", name="Drawdown ($)", line=dict(color="#ff6673", width=1.6)))
            fig_d.update_layout(title=f"Equity & Drawdown giao dịch Portfolio ({profile} · {fill_policy})")
            st.plotly_chart(style_plotly(fig_d, height=260), use_container_width=True, config={"displayModeBar": False})
            cols_show = [c for c in ("side", "entry_px_fill", "exit_px_fill", "exit_reason", "pnl_own_entry", "fee_total", "guard_reason", "limit_price") if c in tr_sorted.columns]
            st.dataframe(tr_sorted[cols_show].tail(30), use_container_width=True, hide_index=True)
        else:
            st.info("Chưa có log giao dịch chi tiết cho chiến lược này.")
