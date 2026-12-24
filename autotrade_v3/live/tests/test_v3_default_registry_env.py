"""Default registry resolution from an EMPTY environment (what a fresh VPS process sees)."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from autotrade_v3.execution_guard.config import GUARD17_V3_MODES
from autotrade_v3.live.config import V3Settings
from autotrade_v3.live.strategy_registry import (
    REGISTRY_PLUS49_GUARD17,
    REGISTRY_PLUS49_GUARD17_V2,
    REGISTRY_PLUS63,
    load_registry,
)

LAB_CSV = Path(__file__).parent / "fixtures" / "lab_plus61_semantics.csv"


@pytest.fixture()
def empty_env(monkeypatch):
    monkeypatch.delenv("V3_STRATEGY_REGISTRY", raising=False)
    return monkeypatch


def test_settings_default_registry_is_plus63_from_empty_env(empty_env) -> None:
    assert V3Settings().strategy_registry == REGISTRY_PLUS63


def test_live_path_uses_the_plus61_guard_modes(empty_env) -> None:
    reg = load_registry(V3Settings().strategy_registry)  # same path as app.py -> L2Strategy
    assert reg.version.startswith(REGISTRY_PLUS63)
    assert len(reg.combos) == 63
    by_key = {c.key: c for c in reg.combos}
    for key in ("BTC-USDT/2", "ETH-USDT/6", "ETH-USDT/31017", "ETH-USDT/31007"):
        assert by_key[key].guard_mode == GUARD17_V3_MODES.get(key, "M0"), key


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


def test_default_matches_the_lab_on_every_entry_field(empty_env) -> None:
    """All 63. Breakeven and time-stop are left out on purpose: the owner does not want open orders edited."""
    def num(v):
        return float(v) if v not in ("", None) else None

    rows = {(r["symbol"], int(r["combo_id"])): r for path in (LAB_CSV, LAB_CSV.with_name("lab_plus63_ortho_semantics.csv"))
            for r in csv.DictReader(path.open(encoding="utf-8"))}
    reg = load_registry(V3Settings().strategy_registry)
    assert {(c.symbol, c.combo_id) for c in reg.combos} == set(rows) and len(rows) == 63
    for c in reg.combos:
        r = rows[(c.symbol, c.combo_id)]
        assert (c.guard_mode, c.entry_filter or "NONE") == (r["guard_mode"], r["filter_name"]), c.key
        fields = (("rr_ratio", "sl_buffer_atr", "min_sl_pct", "max_sl_pct") if c.exit_mode == "STRUCTURE_FIXED_RR"
                  else ("rr_ratio", "min_sl_pct", "max_sl_pct") if c.signal_variant == "PLUS61_NEW"
                  else ("tp_pct", "sl_pct"))
        for f in fields:
            assert getattr(c, f) == pytest.approx(num(r[f]), abs=1e-9), (c.key, f)


def test_older_registry_hashes_are_untouched() -> None:
    assert load_registry(REGISTRY_PLUS49_GUARD17).spec_hash == (
        "947fba4bd3cebf05078cf4e5eb3295c0418b69fcb456239a9ffd05d7ccdd309b")  # as reported by production
