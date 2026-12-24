"""Long strategy tokens are shortened for display only (dashboard and Discord); stored names do not change."""
from __future__ import annotations

import re
from pathlib import Path

from autotrade_v3.live.combo_labels import COMBO_LABELS, combo_label
from autotrade_v3.live.l5_alert import closed_message, signal_embed, signal_message, success_embed, success_message
from autotrade_v3.live.strategy_registry import load_registry

APP_JS = Path(__file__).resolve().parents[2] / "dashboard" / "static" / "app.js"


def test_every_live_strategy_has_a_short_label_unique_within_its_coin() -> None:
    labels = [(c.symbol, combo_label(c.combo_name or c.token)) for c in load_registry().combos]
    assert [x for x in labels if len(x[1]) > 6] == []
    assert len(set(labels)) == len(labels)


def test_new_strategy_names() -> None:
    assert [combo_label(n) for n in ("N2_ETH_H2_LB48", "ETH_N6_H2", "ETH_N6_H6", "O8_BTC_H6_176", "C1", "TV07")] == [
        "N2", "N6-H2", "N6-H6", "O8", "C1", "TV07"]


def test_dashboard_uses_the_same_labels_as_discord() -> None:
    block = re.search(r"const COMBO_LABELS = Object\.freeze\(\{(.*?)\}\);", APP_JS.read_text(encoding="utf-8"), re.S)
    assert dict(re.findall(r"(\w+): '([^']+)'", block.group(1))) == COMBO_LABELS


def test_discord_messages_show_the_short_label() -> None:
    row = {"symbol": "ETH-USDT", "side": "SELL", "combo": "N2_ETH_H2_LB48", "entry": 1.0, "tp": 1.0, "sl": 1.0}
    for message in (signal_message(row), success_message(row), closed_message(row), str(signal_embed(row)),
                    str(success_embed(row))):
        assert "N2" in message and "LB48" not in message
