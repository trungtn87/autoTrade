"""Integration & parity tests for V3 LAB PLUS43_GUARD17_V1 using the original NinLab UI."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from autotrade_v3.dashboard import plus44_source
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
BINGX_GUARD17_DIR = (
    Path(__file__).resolve().parents[2]
    / "research"
    / "v3_lab_11_plus31"
    / "outputs"
    / "plus43_guard17"
)


def _sample_m15_df(n: int = 45) -> pd.DataFrame:
    rows = []
    for i in range(n):
        open_ms = BASE_OPEN_MS + i * M15_MS
        close_ms = open_ms + M15_MS - 1
        if i == 39:
            rows.append((open_ms, close_ms, 100.0, 108.0, 99.8, 107.6, 500.0))
        elif i > 39:
            rows.append((open_ms, close_ms, 120.0, 140.0, 80.0, 85.0, 9999.0))
        else:
            rows.append((open_ms, close_ms, 100.0, 100.6, 99.6, 100.2, 100.0))
    return pd.DataFrame(rows, columns=["open_time", "close_time", "open", "high", "low", "close", "volume"])


def test_guard17_artifacts_registry_hash_and_counts() -> None:
    manifest = json.loads((BINGX_GUARD17_DIR / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "PLUS43_GUARD17_V1"
    assert manifest["live_registry_version"] == "V3_LIVE_44_PLUS43_GUARD17_V1"
    assert manifest["registry_hash"] == "0a4707f24944bdeabba0361d6acd530aad5c9a97e74474b63eef49712c917fee"

    reg_df = pd.read_csv(BINGX_GUARD17_DIR / "GUARD17_REGISTRY.csv")
    assert len(reg_df) == 43
    assert int((reg_df["guard_mode"] != "M0").sum()) == 17
    assert int((reg_df["guard_mode"] == "M0").sum()) == 26
    assert reg_df["guard_mode"].value_counts().to_dict() == {"M0": 26, "M3": 7, "M2": 6, "M1": 4}
    assert set(reg_df.loc[reg_df["guard_mode"] != "M0", "strategy_key"]) == set(GUARD17_MODES.keys())

    entries = build_guard17_entries(reg_df.to_dict("records"))
    validate_guard17_registry(entries)
    with pytest.raises(ValueError):
        validate_guard17_registry(entries[:-1])


def test_guard17_portfolio_summary_reconciliation_and_invariants() -> None:
    port = pd.read_csv(BINGX_GUARD17_DIR / "PORTFOLIO_SUMMARY_GUARD17.csv")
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


def test_plus44_source_fail_closed_on_tampered_csv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = plus44_source.DEFAULT_OUTPUT
    dst = tmp_path / "plus43_guard17_all_signals"
    shutil.copytree(src, dst)
    with (dst / "PORTFOLIO_SUMMARY_ALL_SIGNALS.csv").open("a", encoding="utf-8") as f:
        f.write("\n# tampered\n")
    monkeypatch.setenv("AUTOTRADE_PLUS43_ALL_SIGNALS_DIR", str(dst))
    runs = plus44_source.list_runs()
    assert runs
    ver = plus44_source.verify(runs[0])
    assert not ver.passed


def test_dashboard_renders_original_ui_with_guard17_backtest_data() -> None:
    app_path = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
    at = AppTest.from_file(str(app_path), default_timeout=25)
    at.run()
    assert not at.exception
    all_md = "\n".join(m.value for m in at.markdown)
    # Original NinLab single-page UI (no extra GUARD17 tabs or custom strip)
    assert 'data-testid="guard17-kpi-strip"' not in all_md
    assert 'data-testid="ninlab-top-strip"' in all_md
    assert 'data-testid="ninlab-combo-table"' in all_md
    assert "V3PLUS49_OFFICIAL" in all_md
    assert "+$2,148.92" in all_md
