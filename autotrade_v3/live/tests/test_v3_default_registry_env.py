"""Default registry resolution from an EMPTY environment (what a fresh VPS process sees)."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from autotrade_v3.execution_guard.config import GUARD17_V2_MODES
from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.strategy_registry import (
    REGISTRY_PLUS49_GUARD17,
    REGISTRY_PLUS49_GUARD17_V2,
    load_registry,
)

LAB_CSV = Path(__file__).parent / "fixtures" / "lab_plus61_semantics.csv"


@pytest.fixture()
def empty_env(monkeypatch):
    monkeypatch.delenv("V3_STRATEGY_REGISTRY", raising=False)
    return monkeypatch


def test_settings_default_registry_is_v2_from_empty_env(empty_env) -> None:
    assert V3Settings().strategy_registry == REGISTRY_PLUS49_GUARD17_V2


def test_live_path_resolves_to_v2_with_guard_v2_modes(empty_env) -> None:
    reg = load_registry(V3Settings().strategy_registry)  # same path as app.py -> L2Strategy
    assert reg.version.startswith(REGISTRY_PLUS49_GUARD17_V2)
    assert len(reg.combos) == 49
    by_key = {c.key: c for c in reg.combos}
    for key in ("BTC-USDT/2", "ETH-USDT/6", "ETH-USDT/31017"):
        assert by_key[key].guard_mode == GUARD17_V2_MODES.get(key, "M0"), key


def test_rollback_env_loads_v1(monkeypatch) -> None:
    monkeypatch.setenv("V3_STRATEGY_REGISTRY", REGISTRY_PLUS49_GUARD17)
    assert V3Settings().strategy_registry == REGISTRY_PLUS49_GUARD17
    assert load_registry(V3Settings().strategy_registry).version.startswith(REGISTRY_PLUS49_GUARD17)


def test_pr1_tpsl_present_in_default_registry(empty_env) -> None:
    """The 12 combos changed by PLUS61 PR 1 (#210) must carry lab TP/SL in the default registry."""
    rows = {(r["symbol"], int(r["combo_id"])): r for r in csv.DictReader(LAB_CSV.open(encoding="utf-8"))}
    reg = load_registry(V3Settings().strategy_registry)
    pr1 = [
        ("BTC-USDT", 4), ("BTC-USDT", 6), ("BTC-USDT", 7), ("BTC-USDT", 10), ("BTC-USDT", 101), ("BTC-USDT", 31020),
        ("ETH-USDT", 103), ("ETH-USDT", 104), ("ETH-USDT", 105), ("ETH-USDT", 31009), ("ETH-USDT", 31014), ("ETH-USDT", 31015),
    ]
    by_key = {(c.symbol, c.combo_id): c for c in reg.combos}
    for k in pr1:
        r = rows[k]
        assert abs(by_key[k].tp_pct - float(r["tp_pct"])) < 1e-9, k
        assert abs(by_key[k].sl_pct - float(r["sl_pct"])) < 1e-9, k
