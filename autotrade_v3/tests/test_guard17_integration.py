"""Integration & parity tests for V3 LAB PLUS43_GUARD17_V1 and Backtest Dashboard."""
from __future__ import annotations

from pathlib import Path
import shutil

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from autotrade_v3.dashboard import guard17_source
from autotrade_v3.execution_guard import (
    FROZEN_GUARD_PARAMS,
    GUARD17_MODES,
    build_guard17_entries,
    compute_m15_indicators_df,
    evaluate_fomo_features,
    evaluate_initial_guard,
    validate_guard17_registry,
)

M15_MS = 900_000
BASE_OPEN_MS = 1_767_312_000_000


def _sample_m15_df(n: int = 45) -> pd.DataFrame:
    rows = []
    for i in range(n):
        open_ms = BASE_OPEN_MS + i * M15_MS
        close_ms = open_ms + M15_MS - 1
        if i == 39:
            rows.append((open_ms, close_ms, 100.0, 108.0, 99.8, 107.6, 500.0))
        elif i > 39:
            # Future bars with erratic spike/crash to verify prefix invariance at bar 39
            rows.append((open_ms, close_ms, 120.0, 140.0, 80.0, 85.0, 9999.0))
        else:
            rows.append((open_ms, close_ms, 100.0, 100.6, 99.6, 100.2, 100.0))
    return pd.DataFrame(rows, columns=["open_time", "close_time", "open", "high", "low", "close", "volume"])


def test_guard17_artifacts_registry_hash_and_counts() -> None:
    bundle = guard17_source.load_guard17_bundle()
    assert bundle["verified"] is True, bundle.get("error")
    manifest = bundle["manifest"]
    assert manifest["version"] == "PLUS43_GUARD17_V1"
    assert manifest["live_registry_version"] == "V3_LIVE_44_PLUS43_GUARD17_V1"
    assert manifest["registry_hash"] == "0a4707f24944bdeabba0361d6acd530aad5c9a97e74474b63eef49712c917fee"

    reg_df: pd.DataFrame = bundle["registry"]
    assert len(reg_df) == 43
    assert int((reg_df["guard_mode"] != "M0").sum()) == 17
    assert int((reg_df["guard_mode"] == "M0").sum()) == 26
    assert reg_df["guard_mode"].value_counts().to_dict() == {"M0": 26, "M3": 7, "M2": 6, "M1": 4}
    assert set(reg_df.loc[reg_df["guard_mode"] != "M0", "strategy_key"]) == set(GUARD17_MODES.keys())

    # Fail-closed check: tampered registry fails validate_guard17_registry
    entries = build_guard17_entries(reg_df.to_dict("records"))
    validate_guard17_registry(entries)
    with pytest.raises(ValueError):
        validate_guard17_registry(entries[:-1])


def test_guard17_portfolio_summary_reconciliation_and_invariants() -> None:
    bundle = guard17_source.load_guard17_bundle()
    port = bundle["portfolio"]
    g17_b = port.loc[(port["version"] == "GUARD17") & (port["profile"] == "BASE") & (port["fill_policy"] == "FILL_C")].iloc[0]
    g17_s = port.loc[(port["version"] == "GUARD17") & (port["profile"] == "STRESS") & (port["fill_policy"] == "FILL_C")].iloc[0]
    ctrl_b = port.loc[(port["version"] == "CONTROL43") & (port["profile"] == "BASE")].iloc[0]

    assert float(ctrl_b["net_own_entry"]) == pytest.approx(1320.694017, abs=1e-4)
    assert float(g17_b["net_own_entry"]) == pytest.approx(1381.127697, abs=1e-4)
    assert float(g17_s["net_own_entry"]) == pytest.approx(1043.304263, abs=1e-4)
    assert float(g17_b["equity_diff"]) < 1e-6
    assert float(g17_b["funding_recon_diff"]) < 1e-6


def test_causal_prefix_invariance_no_future_leak() -> None:
    full_df = _sample_m15_df(45)
    prefix_df = full_df.iloc[:40].copy()
    t0 = int(prefix_df["close_time"].iloc[-1])

    ind_prefix = compute_m15_indicators_df(prefix_df, params=FROZEN_GUARD_PARAMS)
    ind_full = compute_m15_indicators_df(full_df, params=FROZEN_GUARD_PARAMS)

    f_pre = evaluate_fomo_features(symbol="BTC-USDT", timeframe="1h", side="BUY", signal_close_ms=t0, m15=ind_prefix)
    f_ful = evaluate_fomo_features(symbol="BTC-USDT", timeframe="1h", side="BUY", signal_close_ms=t0, m15=ind_full)
    assert f_pre.to_dict() == f_ful.to_dict()

    a_pre = evaluate_initial_guard(
        signal_id="s1", strategy_key="BTC-USDT/101", mode="M3", side="BUY", timeframe="1h", entry_price=107.6, features=f_pre
    )
    a_ful = evaluate_initial_guard(
        signal_id="s1", strategy_key="BTC-USDT/101", mode="M3", side="BUY", timeframe="1h", entry_price=107.6, features=f_ful
    )
    assert a_pre == a_ful


def test_guard17_source_fail_closed_on_tampered_csv(tmp_path: Path) -> None:
    src = guard17_source.guard17_output_dir()
    dst = tmp_path / "plus43_guard17"
    shutil.copytree(src, dst)
    with (dst / "PORTFOLIO_SUMMARY_GUARD17.csv").open("a", encoding="utf-8") as f:
        f.write("\n# tampered\n")
    ok, msg, _ = guard17_source.verify_guard17_artifacts(dst)
    assert not ok
    assert "SHA-256 mismatch" in msg


def test_dashboard_renders_both_guard17_and_legacy_tabs() -> None:
    app_path = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
    at = AppTest.from_file(str(app_path), default_timeout=25)
    at.run()
    assert not at.exception
    all_md = "\n".join(m.value for m in at.markdown)
    # New official PLUS43_GUARD17_V1 view
    assert 'data-testid="guard17-kpi-strip"' in all_md
    assert 'data-testid="guard17-43-table"' in all_md
    assert 'data-testid="guard17-detail-card"' in all_md
    assert "PLUS43_GUARD17_V1" in all_md
    assert "+$1,381.13" in all_md
    assert "0a4707f24944" in all_md
    # Legacy PLUS43_V2_1_TP tab remains intact
    assert 'data-testid="ninlab-top-strip"' in all_md
    assert "+$1,691.79" in all_md

    # Switch to STRESS + FILL_B and confirm live UI updates without error
    at.selectbox(key="g17_profile").select("STRESS").run()
    at.selectbox(key="g17_fill").select("FILL_B").run()
    assert not at.exception
    all_md_stress = "\n".join(m.value for m in at.markdown)
    assert "+$1,038.76" in all_md_stress
