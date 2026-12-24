"""Canonical GUARD17 43-strategy registry builder, validator, and SHA256 hasher."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Iterable

from .config import (
    GUARD17_MODES,
    GUARD17_V2_MODES,
    GUARD17_VERSION,
    GUARD17_V2_VERSION,
    GUARD17_V3_MODES,
    GUARD17_V3_VERSION,
    SIDE_POLICY,
    GuardMode,
    canonical_strategy_key,
    get_timeframe_guard_spec,
)


# version -> (modes, expected mode counts over the 43 strategies)
_CONTRACTS: dict[str, tuple[dict[str, GuardMode], dict[str, int]]] = {
    GUARD17_VERSION: (GUARD17_MODES, {"M3": 7, "M2": 6, "M1": 4, "M0": 26}),
    GUARD17_V2_VERSION: (GUARD17_V2_MODES, {"M3": 9, "M2": 5, "M1": 4, "M0": 25}),
    GUARD17_V3_VERSION: (GUARD17_V3_MODES, {"M3": 9, "M2": 5, "M1": 3, "M0": 26}),
}


@dataclass(frozen=True)
class Guard17Entry:
    strategy_key: str
    symbol: str
    combo_id: int
    combo_name: str
    display_id: str
    source_group: str
    timeframe: str
    guard_mode: GuardMode
    side_policy: str
    k_m15: int
    m3_retracement: float | None
    m3_ttl_min: int | None
    spec_compat: str
    tp_pct: float
    sl_pct: float

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "strategy_key": self.strategy_key,
            "symbol": self.symbol,
            "combo_id": self.combo_id,
            "combo_name": self.combo_name,
            "display_id": self.display_id,
            "source_group": self.source_group,
            "timeframe": self.timeframe,
            "guard_mode": self.guard_mode,
            "side_policy": self.side_policy,
            "k_m15": self.k_m15,
            "m3_retracement": self.m3_retracement,
            "m3_ttl_min": self.m3_ttl_min,
            "spec_compat": self.spec_compat,
            "tp_pct": round(float(self.tp_pct), 10),
            "sl_pct": round(float(self.sl_pct), 10),
        }


def build_guard17_entries(raw_combos: Iterable[dict[str, object]], *, version: str = GUARD17_VERSION) -> list[Guard17Entry]:
    """Construct validated GUARD17 entries from canonical combo dictionaries."""
    modes, _ = _CONTRACTS[version]
    entries: list[Guard17Entry] = []
    for raw in raw_combos:
        sym = str(raw["symbol"]).strip().upper()
        cid = int(raw["combo_id"])
        cname = str(raw.get("combo_name") or "")
        did = str(raw.get("display_id") or (cname if cname.startswith("TV") else f"{sym}/{cname}"))
        tf = str(raw["timeframe"]).strip()
        src = str(raw.get("source_group") or ("TV20" if 31001 <= cid <= 31099 else "PRUNE23"))
        key = canonical_strategy_key(sym, cid)
        mode = modes.get(key, "M0")
        tf_spec = get_timeframe_guard_spec(tf)
        entries.append(
            Guard17Entry(
                strategy_key=key,
                symbol=sym,
                combo_id=cid,
                combo_name=cname,
                display_id=did,
                source_group=src,
                timeframe=tf,
                guard_mode=mode,
                side_policy=SIDE_POLICY,
                k_m15=int(tf_spec.k),
                m3_retracement=float(tf_spec.retracement) if mode == "M3" else None,
                m3_ttl_min=int(tf_spec.ttl_min) if mode == "M3" else None,
                spec_compat=tf_spec.spec_compat,
                tp_pct=float(raw["tp_pct"]),
                sl_pct=float(raw["sl_pct"]),
            )
        )
    entries.sort(key=lambda e: (e.symbol, e.combo_id))
    validate_guard17_registry(entries, version=version)
    return entries


def validate_guard17_registry(entries: list[Guard17Entry], *, version: str = GUARD17_VERSION) -> None:
    """Enforce exact GUARD17 invariants: 43 unique keys, per-version mode counts."""
    modes, expected_counts = _CONTRACTS[version]
    if len(entries) != 43:
        raise ValueError(f"{version} must contain exactly 43 strategies, got {len(entries)}")
    keys = [e.strategy_key for e in entries]
    if len(set(keys)) != 43:
        raise ValueError(f"{version} contains duplicate strategy_key entries")
    for e in entries:
        expected_key = canonical_strategy_key(e.symbol, e.combo_id)
        if e.strategy_key != expected_key:
            raise ValueError(f"Key mismatch: {e.strategy_key!r} != {expected_key!r}")
        if e.guard_mode != modes.get(e.strategy_key, "M0"):
            raise ValueError(f"Mode mismatch for {e.strategy_key}: {e.guard_mode}")
        if e.side_policy != "BOTH":
            raise ValueError(f"Invalid side_policy for {e.strategy_key}: {e.side_policy!r}")

    counts: dict[str, int] = {"M0": 0, "M1": 0, "M2": 0, "M3": 0}
    for e in entries:
        counts[e.guard_mode] += 1
    if counts != expected_counts:
        raise ValueError(f"{version} mode counts mismatch: {counts} vs {expected_counts}")


def compute_guard17_registry_hash(entries: list[Guard17Entry], *, version: str = GUARD17_VERSION) -> str:
    """Deterministic SHA256 hash shared identically across V3 LAB and V3 LIVE."""
    validate_guard17_registry(entries, version=version)
    payload = {
        "version": version,
        "side_policy": SIDE_POLICY,
        "entries": [e.to_canonical_dict() for e in sorted(entries, key=lambda x: (x.symbol, x.combo_id))],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
