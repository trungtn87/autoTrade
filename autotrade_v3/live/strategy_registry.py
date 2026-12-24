"""L2 strategy registry: which combo-symbols the live engine may trade, and how.

Supported registries:
- ``V3_LIVE_63_PLUS63_OPT_V1`` (default): the 61 PLUS61 strategies plus O2 ETH H4 and O8 BTC H6.
- ``V3_LIVE_49_PLUS49_GUARD17_V1``: unchanged PLUS43/GUARD17 plus six frozen direct-M15 ICT strategies.
- ``V3_LIVE_44_PLUS43_V2_1_TP_V1``: PLUS44 + TV28 D1->H8 + TP-only on 7 TV21 combos (lab 5d7231f).
- ``V3_LIVE_44_PLUS44_V1``: 23 PRUNE23 combos
  (``l2_lab10``) + 20 TV21 HTF combos (``l2_tv21``, excluding TV13) = 43 combos with Fixed TP/SL.
- ``V3_LIVE_23_LAB_11_V1`` (rollback): the 23 PRUNE23 combos of
  ``V3_LAB_11_PRUNE23@11.0.0`` with Fixed TP/SL.

Exit policy is fixed TP/SL for the inherited 43 and structure SL + RR2 for the six PLUS49 additions. The registry never
closes, reverses or reopens a position: it only decides which NEW signals L2 emits.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any


REGISTRY_LAB11_23 = "V3_LIVE_23_LAB_11_V1"
REGISTRY_PLUS44_44 = "V3_LIVE_44_PLUS44_V1"
REGISTRY_PLUS43_V2_1 = "V3_LIVE_44_PLUS43_V2_1_TP_V1"
REGISTRY_PLUS43_GUARD17 = "V3_LIVE_44_PLUS43_GUARD17_V1"
REGISTRY_PLUS49_GUARD17 = "V3_LIVE_49_PLUS49_GUARD17_V1"
REGISTRY_PLUS43_GUARD17_V2 = "V3_LIVE_44_PLUS43_GUARD17_V2"
REGISTRY_PLUS49_GUARD17_V2 = "V3_LIVE_49_PLUS49_GUARD17_V2"
REGISTRY_PLUS61_STEP1 = "V3_LIVE_49_PLUS61_STEP1_V1"
REGISTRY_PLUS61_STEP2 = "V3_LIVE_58_PLUS61_STEP2_V1"
REGISTRY_PLUS61_FINAL = "V3_LIVE_61_PLUS61_OPT_V1"
REGISTRY_PLUS63 = "V3_LIVE_63_PLUS63_OPT_V1"
DEFAULT_REGISTRY = REGISTRY_PLUS63
KNOWN_REGISTRIES = (
    REGISTRY_PLUS63,
    REGISTRY_PLUS61_FINAL,
    REGISTRY_PLUS61_STEP2,
    REGISTRY_PLUS61_STEP1,
    REGISTRY_PLUS49_GUARD17_V2,
    REGISTRY_PLUS49_GUARD17,
    REGISTRY_PLUS43_GUARD17_V2,
    REGISTRY_PLUS43_GUARD17,
    REGISTRY_PLUS43_V2_1,
    REGISTRY_PLUS44_44,
    REGISTRY_LAB11_23,
)
DEFAULT_WINDOW_BARS: dict[str, int] = {
    "BTC-USDT": 3_400,
    "ETH-USDT": 12_000,
}
MAX_WINDOW_BARS: dict[str, int] = {
    "BTC-USDT": 13_440,
    "ETH-USDT": 25_920,
}

_DIR = Path(__file__).resolve().parent / "registries"


def default_window_bars_for(symbol: str) -> int:
    return DEFAULT_WINDOW_BARS.get(str(symbol).upper(), 3_400)


def max_window_bars_for(symbol: str) -> int:
    return MAX_WINDOW_BARS.get(str(symbol).upper(), 13_440)


def canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def case_name(combo: int) -> str:
    """Stable compact live token for legacy, TV21, and PLUS49 ICT combo IDs."""
    combo = int(combo)
    if 101 <= combo <= 106:
        return f"C{combo - 90}"
    if 31001 <= combo <= 31099:
        return f"TV{combo - 31000:02d}"
    plus49_names = {
        49001: "BTC_HY08",
        49002: "ETH_HY08",
        49003: "ETH_A2",
        49004: "ETH_A3",
        49005: "ETH_V3",
        49006: "ETH_ICT07",
    }
    plus61_names = {
        61001: "N2_ETH_H2_LB48",
        61002: "N3_ETH_H2_BBKC12",
        61003: "N3_BTC_H2_BBKC12",
        61004: "N4_BTC_H1_RSI4",
        61005: "BTC_N5_H6",
        61006: "ETH_N5_H6",
        61007: "ETH_N6_H2",
        61008: "ETH_N6_H6",
        61009: "BTC_N7_H6",
        61010: "ETH_N7_H2",
        61011: "ETH_N7_H4",
        61012: "BTC_N8_H6",
        63001: "O2_ETH_H4_44",
        63002: "O8_BTC_H6_176",
    }
    if combo in plus61_names:
        return plus61_names[combo]
    if combo in plus49_names:
        return plus49_names[combo]
    return "TIER" if combo == 11 else f"C{combo}"


@dataclass(frozen=True)
class ComboSpec:
    symbol: str
    combo_id: int
    native_timeframe: str
    is_new6: bool
    entry_variant: str
    entry: dict
    layer2: str
    tp_pct: float
    sl_pct: float
    signal_variant: str = "BASELINE"
    window_bars: int | None = None
    guard_mode: str = "M0"
    guard_side_policy: str = "BOTH"
    guard_k_m15: int | None = None
    guard_retracement: float | None = None
    guard_ttl_min: int | None = None
    combo_name: str | None = None
    exit_mode: str = "FIXED_TP_SL"
    rr_ratio: float | None = None
    sl_buffer_atr: float | None = None
    min_sl_pct: float | None = None
    max_sl_pct: float | None = None
    entry_filter: str | None = None

    def __post_init__(self) -> None:
        if self.window_bars is not None:
            w = int(self.window_bars)
            max_w = max_window_bars_for(self.symbol)
            if w <= 0 or w > max_w:
                raise ValueError(
                    f"{self.symbol}/{self.combo_id}: window_bars={w} phải trong khoảng 1..{max_w}"
                )

    @property
    def effective_window_bars(self) -> int:
        return int(self.window_bars) if self.window_bars is not None else default_window_bars_for(self.symbol)

    @property
    def token(self) -> str:
        """Live name used in event_id / Discord / DB (C1..C10, TIER, C11..C16)."""
        return case_name(self.combo_id)

    @property
    def key(self) -> str:
        return f"{self.symbol}/{self.combo_id}"

    def signal_spec(self) -> dict:
        spec = {"symbol": self.symbol, "combo_id": self.combo_id, "native_timeframe": self.native_timeframe,
                "is_new6": self.is_new6, "entry_variant": self.entry_variant, "entry": self.entry,
                "layer2": self.layer2, "tp_pct": self.tp_pct, "sl_pct": self.sl_pct,
                "signal_variant": self.signal_variant, "window_bars": self.effective_window_bars}
        if self.combo_name is not None:
            spec.update(combo_name=self.combo_name, exit_mode=self.exit_mode,
                        rr_ratio=self.rr_ratio, sl_buffer_atr=self.sl_buffer_atr)
        # Added only when set, so the hashes of older registries do not change.
        for name in ("min_sl_pct", "max_sl_pct", "entry_filter"):
            if getattr(self, name) is not None:
                spec[name] = getattr(self, name)
        return spec

    @property
    def spec_hash(self) -> str:
        return canonical_sha256(self.signal_spec())

    def as_case(self) -> dict:
        """Per-combo entry/TP/SL config (what L3 needs for TP/SL)."""
        case = {"entry_variant": self.entry_variant, "entry": dict(self.entry), "layer2": self.layer2,
                "tp_pct": self.tp_pct, "sl_pct": self.sl_pct}
        if self.exit_mode != "FIXED_TP_SL":
            case.update(exit_mode=self.exit_mode, rr_ratio=self.rr_ratio, sl_buffer_atr=self.sl_buffer_atr)
        return case


@dataclass(frozen=True)
class StrategyRegistry:
    version: str
    combos: tuple[ComboSpec, ...]
    new6_signal_mode: str = "virtual_position"
    h1_both_1: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    guard_registry_hash: str | None = None

    def for_symbol(self, symbol: str) -> list[ComboSpec]:
        sym = symbol.upper()
        return [c for c in self.combos if c.symbol == sym]

    def get(self, symbol: str, combo_id: int) -> ComboSpec | None:
        sym = symbol.upper()
        for c in self.combos:
            if c.symbol == sym and c.combo_id == int(combo_id):
                return c
        return None

    def allowed(self) -> set[tuple[str, int]]:
        return {(c.symbol, c.combo_id) for c in self.combos}

    @property
    def spec_hash(self) -> str:
        return canonical_sha256({"version": self.version, "new6_signal_mode": self.new6_signal_mode,
                                 "h1_both_1": self.h1_both_1,
                                 "combos": sorted((c.signal_spec() for c in self.combos),
                                                  key=lambda x: (x["symbol"], x["combo_id"]))})

    def summary(self) -> dict:
        out: dict[str, list[str]] = {}
        for c in sorted(self.combos, key=lambda x: (x.symbol, x.combo_id)):
            out.setdefault(c.symbol, []).append(c.token + (f"[{c.signal_variant}]" if c.signal_variant != "BASELINE" else ""))
        guard_counts = {mode: sum(c.guard_mode == mode for c in self.combos) for mode in ("M0", "M1", "M2", "M3")}
        return {"version": self.version, "count": len(self.combos), "spec_hash": self.spec_hash,
                "guard_registry_hash": self.guard_registry_hash,
                "guard_modes": {c.key: c.guard_mode for c in self.combos if c.guard_mode != "M0"},
                "guard_mode_counts": guard_counts,
                "symbol_counts": {symbol: len(values) for symbol, values in out.items()},
                "new6_signal_mode": self.new6_signal_mode,
                "exit_policy": "MIXED_FIXED_TP_SL_AND_STRUCTURE_RR" if any(c.exit_mode != "FIXED_TP_SL" for c in self.combos) else "FIXED_TP_SL",
                "combos": out,
                "signal_variants": {c.key: c.signal_variant for c in self.combos if c.signal_variant != "BASELINE"}}


def _load_lab10_23() -> StrategyRegistry:
    """23 combo-symbols of V3_LAB_11_PRUNE23@11.0.0 (file ``V3_LIVE_23_LAB_11_V1.json``)."""
    raw = json.loads((_DIR / f"{REGISTRY_LAB11_23}.json").read_text(encoding="utf-8"))
    if raw["registry_version"] != REGISTRY_LAB11_23:
        raise ValueError(f"registry file declares {raw['registry_version']!r}")
    combos = tuple(
        ComboSpec(symbol=c["symbol"], combo_id=int(c["combo_id"]), native_timeframe=c["timeframe"],
                  is_new6=False, entry_variant=str(c["execution_version"]), entry={}, layer2=str(c["layer2"]),
                  tp_pct=float(c["tp_pct"]), sl_pct=float(c["sl_pct"]), signal_variant="LAB_10",
                  window_bars=(int(c["window_bars"]) if c.get("window_bars") is not None else None))
        for c in raw["combos"])
    if len(combos) != 23 or len({(c.symbol, c.combo_id) for c in combos}) != 23:
        raise ValueError(f"{REGISTRY_LAB11_23} phải có đúng 23 combo-symbol duy nhất")
    return StrategyRegistry(version=f"{REGISTRY_LAB11_23}@1.0.0", combos=combos, new6_signal_mode="virtual_position",
                            provenance={"source": "autotrade_v3.live.l2_lab10 (V3_LAB_11_PRUNE23@11.0.0)",
                                        "parent_source": dict(raw["parent_source"])})


def _load_plus44_44(name: str = REGISTRY_PLUS44_44) -> StrategyRegistry:
    """43 combo-symbols (23 PRUNE23 + 20 TV21): PLUS44, PLUS43_V2_1_TP, or PLUS43_GUARD17."""
    from .l2_tv21 import TV21_CONFIG_MAP, TV21_CONFIG_MAP_V2_1

    use_v21_tv = name in (REGISTRY_PLUS43_V2_1, REGISTRY_PLUS43_GUARD17, REGISTRY_PLUS43_GUARD17_V2)
    cfg_map = TV21_CONFIG_MAP_V2_1 if use_v21_tv else TV21_CONFIG_MAP
    raw = json.loads((_DIR / f"{name}.json").read_text(encoding="utf-8"))
    if raw["registry_version"] != name:
        raise ValueError(f"registry file declares {raw['registry_version']!r}")
    specs: list[ComboSpec] = []
    for c in raw["combos"]:
        cid = int(c["combo_id"])
        token = case_name(cid)
        gmode = str(c.get("guard_mode") or "M0")
        gside = str(c.get("guard_side_policy") or "BOTH")
        gk = int(c["guard_k_m15"]) if c.get("guard_k_m15") is not None else None
        gret = float(c["guard_retracement"]) if c.get("guard_retracement") is not None else None
        gttl = int(c["guard_ttl_min"]) if c.get("guard_ttl_min") is not None else None
        if 31001 <= cid <= 31099:
            cfg = cfg_map.get(token)
            if cfg is None or cfg.symbol != c["symbol"] or cfg.combo_id != cid or cfg.timeframe != c["timeframe"]:
                raise ValueError(f"{name}: TV21 config mismatch for {c['symbol']}/{cid}")
            specs.append(
                ComboSpec(
                    symbol=c["symbol"],
                    combo_id=cid,
                    native_timeframe=c["timeframe"],
                    is_new6=False,
                    entry_variant=str(c["execution_version"]),
                    entry={
                        "strategy_id": cfg.strategy_id,
                        "internal_variant": cfg.internal_variant,
                        "wrapper_variant": cfg.wrapper_variant,
                        "warmup_bars": cfg.warmup_bars,
                    },
                    layer2=str(c["layer2"]),
                    tp_pct=float(c["tp_pct"]),
                    sl_pct=float(c["sl_pct"]),
                    signal_variant="TV21",
                    window_bars=(int(c["window_bars"]) if c.get("window_bars") is not None else None),
                    guard_mode=gmode,
                    guard_side_policy=gside,
                    guard_k_m15=gk,
                    guard_retracement=gret,
                    guard_ttl_min=gttl,
                )
            )
        else:
            specs.append(
                ComboSpec(
                    symbol=c["symbol"],
                    combo_id=cid,
                    native_timeframe=c["timeframe"],
                    is_new6=False,
                    entry_variant=str(c["execution_version"]),
                    entry={},
                    layer2=str(c["layer2"]),
                    tp_pct=float(c["tp_pct"]),
                    sl_pct=float(c["sl_pct"]),
                    signal_variant="LAB_10",
                    window_bars=(int(c["window_bars"]) if c.get("window_bars") is not None else None),
                    guard_mode=gmode,
                    guard_side_policy=gside,
                    guard_k_m15=gk,
                    guard_retracement=gret,
                    guard_ttl_min=gttl,
                )
            )
    combos = tuple(specs)
    if len(combos) != 43 or len({(c.symbol, c.combo_id) for c in combos}) != 43:
        raise ValueError(f"{name} phải có đúng 43 combo-symbol duy nhất")
    guard_hash = str(raw["guard_registry_hash"]) if raw.get("guard_registry_hash") else None
    if name in (REGISTRY_PLUS43_GUARD17, REGISTRY_PLUS43_GUARD17_V2):
        from autotrade_v3.execution_guard import build_guard17_entries, compute_guard17_registry_hash
        from autotrade_v3.execution_guard.config import GUARD17_V2_VERSION, GUARD17_VERSION
        gver = GUARD17_V2_VERSION if name == REGISTRY_PLUS43_GUARD17_V2 else GUARD17_VERSION

        g_entries = build_guard17_entries(
            [
                {
                    "symbol": sp.symbol,
                    "combo_id": sp.combo_id,
                    "combo_name": sp.token,
                    "timeframe": sp.native_timeframe,
                    "source_group": "TV20" if 31001 <= sp.combo_id <= 31099 else "PRUNE23",
                    "tp_pct": sp.tp_pct,
                    "sl_pct": sp.sl_pct,
                }
                for sp in combos
            ],
            version=gver,
        )
        computed = compute_guard17_registry_hash(g_entries, version=gver)
        if guard_hash and guard_hash != computed:
            raise ValueError(f"{name}: guard_registry_hash mismatch {guard_hash} != {computed}")
        guard_hash = computed
    return StrategyRegistry(
        version=f"{name}@1.0.0",
        combos=combos,
        new6_signal_mode="virtual_position",
        provenance={
            "source": "autotrade_v3.live.l2_lab10 + autotrade_v3.live.l2_tv21 (PLUS44)",
            "parent_source": dict(raw["parent_source"]),
        },
        guard_registry_hash=guard_hash,
    )


def _load_plus49(name: str = REGISTRY_PLUS49_GUARD17) -> StrategyRegistry:
    """Compose the frozen six ICT strategies onto the PLUS43/GUARD17 registry (V1 or V2 parent)."""
    parent_name = REGISTRY_PLUS43_GUARD17_V2 if name == REGISTRY_PLUS49_GUARD17_V2 else REGISTRY_PLUS43_GUARD17
    raw = json.loads((_DIR / f"{name}.json").read_text(encoding="utf-8"))
    if raw.get("registry_version") != name:
        raise ValueError(f"registry file declares {raw.get('registry_version')!r}")
    if raw.get("parent_registry") != parent_name:
        raise ValueError(f"{name}: parent registry must be {parent_name}")

    parent = _load_plus44_44(parent_name)
    additions: list[ComboSpec] = []
    for c in raw.get("additions", []):
        additions.append(
            ComboSpec(
                symbol=str(c["symbol"]),
                combo_id=int(c["combo_id"]),
                native_timeframe=str(c["timeframe"]),
                is_new6=True,
                entry_variant=str(c["execution_version"]),
                entry={},
                layer2=str(c["layer2"]),
                tp_pct=float(c["tp_pct"]),
                sl_pct=float(c["sl_pct"]),
                signal_variant="PLUS49_ICT",
                window_bars=int(c["window_bars"]),
                guard_mode=str(c.get("guard_mode") or "M0"),
                combo_name=str(c["combo_name"]),
                exit_mode=str(c["exit_mode"]),
                rr_ratio=float(c["rr_ratio"]),
                sl_buffer_atr=float(c["sl_buffer_atr"]),
            )
        )
    if len(additions) != 6 or len({(c.symbol, c.combo_id) for c in additions}) != 6:
        raise ValueError(f"{name} must contain exactly six unique additions")
    if any(c.guard_mode != "M0" or c.exit_mode != "STRUCTURE_FIXED_RR" for c in additions):
        raise ValueError(f"{name}: six ICT additions must be M0 STRUCTURE_FIXED_RR")

    combos = parent.combos + tuple(additions)
    if len(combos) != 49 or len({(c.symbol, c.combo_id) for c in combos}) != 49:
        raise ValueError(f"{name} must compose exactly 49 unique combo-symbols")
    guard_counts = {mode: sum(c.guard_mode == mode for c in combos) for mode in ("M0", "M1", "M2", "M3")}
    symbol_counts = {symbol: sum(c.symbol == symbol for c in combos) for symbol in ("BTC-USDT", "ETH-USDT")}
    if guard_counts != raw.get("guard_counts") or symbol_counts != raw.get("symbol_counts"):
        raise ValueError(f"{name}: declared counts do not match composed registry")
    return StrategyRegistry(
        version=f"{name}@1.0.0",
        combos=combos,
        new6_signal_mode="direct_closed_m15",
        provenance={"source": "PLUS43_GUARD17 + autotrade_v3.strategy.plus49", "parent_source": raw["parent_source"]},
        guard_registry_hash=parent.guard_registry_hash,
    )


_CACHE: dict[str, StrategyRegistry] = {}


OVERLAY_FIELDS = frozenset({"tp_pct", "sl_pct", "rr_ratio", "sl_buffer_atr", "min_sl_pct", "max_sl_pct", "entry_filter", "guard_mode"})


def _plus61_addition(c: dict) -> ComboSpec:
    """New PLUS61 strategy. TP/SL are sized per signal; ``tp_pct``/``sl_pct`` here are only the widest allowed."""
    if case_name(int(c["combo_id"])) != c["combo_name"]:
        raise ValueError(f"unknown PLUS61 combo {c['combo_id']}/{c['combo_name']}")
    max_sl = float(c["max_sl_pct"])
    return ComboSpec(
        symbol=str(c["symbol"]), combo_id=int(c["combo_id"]), native_timeframe=str(c["timeframe"]), is_new6=False,
        entry_variant="PLUS61_NEW_V1", entry=dict(c["entry"]), layer2="NONE",
        tp_pct=round(float(c["entry"].get("tp_basis_max_sl_pct", max_sl)) * float(c["rr_ratio"]), 10), sl_pct=max_sl,
        signal_variant="PLUS61_NEW", window_bars=max_window_bars_for(c["symbol"]), guard_mode=str(c["guard_mode"]),
        combo_name=str(c["combo_name"]), rr_ratio=float(c["rr_ratio"]), min_sl_pct=float(c["min_sl_pct"]),
        max_sl_pct=max_sl)


def _load_overlay(name: str) -> StrategyRegistry:
    """A base registry plus explicit per-combo changes; everything not listed is the base's."""
    from autotrade_v3.execution_guard import build_guard17_entries, compute_guard17_registry_hash, guard_version_for_registry

    raw = json.loads((_DIR / f"{name}.json").read_text(encoding="utf-8"))
    if raw.get("registry_version") != name:
        raise ValueError(f"registry file declares {raw.get('registry_version')!r}")
    base = load_registry(raw["base_registry"])
    changes: dict[tuple[str, int], dict] = {}
    for c in raw["overrides"]:
        key = (str(c["symbol"]), int(c["combo_id"]))
        fields = {k: v for k, v in c.items() if k not in ("symbol", "combo_id", "display_id")}
        if key in changes or base.get(*key) is None or not fields or not set(fields) <= OVERLAY_FIELDS:
            raise ValueError(f"{name}: invalid override {c}")
        changes[key] = fields
    combos = tuple(replace(c, **changes.get((c.symbol, c.combo_id), {})) for c in base.combos)
    combos += tuple(_plus61_addition(c) for c in raw.get("additions", []))
    if len({(c.symbol, c.combo_id) for c in combos}) != len(combos):
        raise ValueError(f"{name}: duplicate combo in additions")
    gver = guard_version_for_registry(name)
    entries = build_guard17_entries(
        [{"symbol": c.symbol, "combo_id": c.combo_id, "combo_name": c.token, "timeframe": c.native_timeframe,
          "source_group": "TV20" if c.signal_variant == "TV21" else "PRUNE23", "tp_pct": c.tp_pct, "sl_pct": c.sl_pct}
         for c in combos if c.signal_variant not in ("PLUS49_ICT", "PLUS61_NEW")], version=gver)
    contract = {e.strategy_key: e.guard_mode for e in entries}
    wrong = [c.key for c in combos if contract.get(c.key, c.guard_mode) != c.guard_mode]
    if wrong:
        raise ValueError(f"{name}: guard modes differ from {gver}: {wrong}")
    return StrategyRegistry(
        version=f"{name}@1.0.0", combos=combos, new6_signal_mode=base.new6_signal_mode, h1_both_1=base.h1_both_1,
        provenance={"source": f"{raw['base_registry']} + overrides", "parent_source": raw["parent_source"]},
        guard_registry_hash=compute_guard17_registry_hash(entries, version=gver),
    )


def load_registry(version: str | None = None) -> StrategyRegistry:
    v = (version or DEFAULT_REGISTRY).strip().upper()
    if v not in KNOWN_REGISTRIES:
        raise ValueError(f"V3_STRATEGY_REGISTRY không hợp lệ: {version!r} (chỉ nhận {', '.join(KNOWN_REGISTRIES)})")
    if v not in _CACHE:
        if v in (REGISTRY_PLUS61_STEP1, REGISTRY_PLUS61_STEP2, REGISTRY_PLUS61_FINAL, REGISTRY_PLUS63):
            _CACHE[v] = _load_overlay(v)
        elif v in (REGISTRY_PLUS49_GUARD17, REGISTRY_PLUS49_GUARD17_V2):
            _CACHE[v] = _load_plus49(v)
        elif v in (REGISTRY_PLUS43_GUARD17, REGISTRY_PLUS43_GUARD17_V2, REGISTRY_PLUS44_44, REGISTRY_PLUS43_V2_1):
            _CACHE[v] = _load_plus44_44(v)
        else:
            _CACHE[v] = _load_lab10_23()
    return _CACHE[v]


def case_for(symbol: str, combo_id: int, registry: StrategyRegistry | None = None) -> dict | None:
    """TP/SL config for L3 from the active registry only (None if the combo is not in it)."""
    if registry is None:
        return None
    spec = registry.get(symbol, combo_id)
    return spec.as_case() if spec is not None else None
