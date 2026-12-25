"""Short strategy names for people (Discord; the dashboard keeps the same table in ``app.js``).

Display only: registry tokens, event ids and stored rows keep the full names.
"""
from __future__ import annotations

from typing import Any

COMBO_LABELS: dict[str, str] = {
    "N2_ETH_H2_LB48": "N2",
    "N3_ETH_H2_BBKC12": "N3",
    "N3_BTC_H2_BBKC12": "N3",
    "N4_BTC_H1_RSI4": "N4",
    "BTC_N5_H6": "N5",
    "ETH_N5_H6": "N5",
    "ETH_N6_H2": "N6-H2",
    "ETH_N6_H6": "N6-H6",
    "BTC_N7_H6": "N7",
    "ETH_N7_H2": "N7-H2",
    "ETH_N7_H4": "N7-H4",
    "BTC_N8_H6": "N8",
    "O2_ETH_H4_44": "O2",
    "O8_BTC_H6_176": "O8",
    "PLUS49_BTC_HY08_PO3_ADX_REGIME": "HY08",
    "PLUS49_ETH_HY08_PO3_ADX_REGIME": "HY08",
    "PLUS49_ETH_A2_BB_KC_SQUEEZE": "A2",
    "PLUS49_ETH_A3_ADX_CHOP": "A3",
    "PLUS49_ETH_V3_BBW_PCT_35": "V3",
    "PLUS49_ETH_ICT07_POWER_OF_THREE": "ICT07",
}


def combo_label(name: Any) -> str:
    return COMBO_LABELS.get(str(name), str(name))
