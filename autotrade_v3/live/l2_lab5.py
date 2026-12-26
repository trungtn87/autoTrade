"""L2 adapter for ``V3_LIVE_23_LAB_11_V1``: calculate each symbol independently.

No strategy logic is re-implemented here. ``V3Lab10Strategy.generate_signals_for_combos`` is the single
source of signals (indicators, Layer 2, ETH-C15 V5 filter, BTC-C14 H3a Kumo band, ETH-C1 H1_BOTH_1, exit
parameters). This module only:

* converts live M15 candles (``open_time`` ms) to the lab frame format,
* restricts the lab output to the combo-symbols of the active registry (exactly 23),
* keeps only signals that close on the latest closed M15 bar of the symbol,
* maps each lab ``Signal`` to the ``V3Signal`` that L3 already consumes.

The active Lab 10 signal rules consume each symbol's own closed M15 candles. BTC
must never wait for ETH or vice versa. Time alignment uses each frame's UTC timestamps.
"""
from __future__ import annotations

import logging
from collections.abc import Collection, Iterator
from contextlib import nullcontext
from dataclasses import replace

import pandas as pd

from .l2_entry_filters import ENTRY_FILTERS, allows_entry
from .l2_resampler import TimeframeCloseGate
from .l2_tv21 import TV21_CONFIG_MAP, TV21ComboConfig, generate_tv21_signals_from_m15
from .l3_execution import V3Signal
from .strategy_registry import ComboSpec, StrategyRegistry, default_window_bars_for

log = logging.getLogger("autotrade_v3.l2")

M15_MS = 900_000
BTC = "BTC-USDT"
ETH = "ETH-USDT"
# ETH history needed by the 4H EMA150 / H1 features of the lab strategy (same as V3_LAB_4_TOP23).
LAB5_WINDOW_BARS = 12_000
# ETH C14 sizes its SL per signal (1 x ATR14 H1, clamped 0.6%..1.2%), in the lab too. Its registry
# ``sl_pct`` is only the nominal value and must not replace the per-signal SL. TP is the registry's.
DYNAMIC_SL_KEYS: frozenset[tuple[str, int]] = frozenset({(ETH, 104)})


def registry_exit(spec: ComboSpec | None, *, side: str, entry: float, tp_pct: float, sl_pct: float,
                  ) -> tuple[float, float, float, float]:
    """(tp, sl, tp_pct, sl_pct) with the registry as the single source of the exit levels.

    ``tp_pct``/``sl_pct`` are the strategy code's own values, kept only without a spec
    or for a combo whose SL is computed per signal.
    """
    if spec is not None:
        tp_pct = float(spec.tp_pct)
        if (spec.symbol, int(spec.combo_id)) not in DYNAMIC_SL_KEYS:
            sl_pct = float(spec.sl_pct)
    d = 1.0 if side == "BUY" else -1.0
    return entry * (1.0 + d * tp_pct), entry * (1.0 - d * sl_pct), tp_pct, sl_pct


def to_lab_frame(candles: pd.DataFrame) -> pd.DataFrame:
    """Live candles (``open_time`` ms, open/high/low/close/volume) -> UTC DatetimeIndex (ns) frame."""
    d = candles.copy()
    if not isinstance(d.index, pd.DatetimeIndex):
        idx = pd.to_datetime(d["open_time"].astype("int64"), unit="ms", utc=True)
        d.index = pd.DatetimeIndex(idx).as_unit("ns")
    d = d.sort_index()
    d = d[~d.index.duplicated(keep="last")]
    return d[["open", "high", "low", "close", "volume"]].astype(float)


class Lab5Engine:
    """Runs PRUNE23 (V3_LAB_5/10) and TV21 (l2_tv21) on closed M15 frames for one registry."""

    def __init__(self, registry: StrategyRegistry, strategy=None) -> None:
        tv21_specs = [c for c in registry.combos if c.signal_variant == "TV21"]
        ict_specs = [c for c in registry.combos if c.signal_variant == "PLUS49_ICT"]
        new_specs = [c for c in registry.combos if c.signal_variant == "PLUS61_NEW"]
        lab_specs = [c for c in registry.combos if c.signal_variant not in {"TV21", "PLUS49_ICT", "PLUS61_NEW"}]

        if strategy is None and lab_specs:
            from autotrade_v3.lab.v3_lab_5_loader import load_v3_lab_5_strategy
            strategy = load_v3_lab_5_strategy()
        self.strategy = strategy
        self.registry_version: str = registry.version
        self.registry_spec_hash: str = registry.spec_hash
        self.spec_hash: str = strategy.get_spec_hash() if strategy is not None else registry.spec_hash
        self.allowed: set[tuple[str, int]] = {(c.symbol, int(c.combo_id)) for c in registry.combos}
        # Dispatch can decide BUY/SELL conflicts within a group only if it owns the entire combo.
        if len(self.allowed) != len(registry.combos):
            raise ValueError(f"{registry.version}: duplicate symbol/combo")
        self.lab_allowed: set[tuple[str, int]] = {(c.symbol, int(c.combo_id)) for c in lab_specs}
        self.combo_windows: dict[tuple[str, int], int] = {
            (c.symbol, int(c.combo_id)): c.effective_window_bars for c in registry.combos
        }
        self.lab_specs: dict[tuple[str, int], ComboSpec] = {(c.symbol, int(c.combo_id)): c for c in lab_specs}
        unknown = [c.key for c in registry.combos
                   if c.entry_filter is not None and (c.entry_filter not in ENTRY_FILTERS or c not in lab_specs)]
        if unknown:
            raise ValueError(f"{registry.version}: unsupported entry filter for {unknown}")
        if self.lab_allowed:
            if strategy is None:
                raise ValueError(f"{registry.version}: missing lab strategy for PRUNE23 combos")
            lab_keys = {(c.symbol, int(c.combo_id)) for c in strategy.spec().combos}
            if not self.lab_allowed <= lab_keys:
                raise ValueError(f"{registry.version}: combo không có trong V3_LAB_5: {sorted(self.lab_allowed - lab_keys)}")

        self.tv21_configs: dict[tuple[str, int], TV21ComboConfig] = {}
        for spec in tv21_specs:
            cfg = TV21_CONFIG_MAP.get(spec.token)
            if cfg is None or cfg.symbol != spec.symbol or cfg.combo_id != int(spec.combo_id):
                raise ValueError(f"{registry.version}: unknown TV21 combo {spec.symbol}/{spec.combo_id}")
            # Timeframe and TP/SL come from the registry, never from a map picked by registry name.
            self.tv21_configs[(cfg.symbol, cfg.combo_id)] = replace(
                cfg, timeframe=spec.native_timeframe, tp_pct=float(spec.tp_pct), sl_pct=float(spec.sl_pct)
            )
        self.tv21_gate: TimeframeCloseGate = TimeframeCloseGate()
        self.ict_engine = None
        if ict_specs:
            from .l2_plus49_ict import Plus49ICTEngine

            self.ict_engine = Plus49ICTEngine(ict_specs, registry.version)
        self.new_engine = None
        if new_specs:
            from .l2_plus61_new import Plus61NewEngine

            self.new_engine = Plus61NewEngine(new_specs, registry.version)

    def calculate(self, symbol: str, frames: dict[str, pd.DataFrame], *, use_gate: bool = True) -> list[V3Signal]:
        """Keep the original flat result order for callers that collect all groups."""
        batches = dict(self.calculate_groups(symbol, frames, use_gate=use_gate))
        return [s for name in ("PRUNE", "TV21", "ICT", "PLUS61_NEW") for s in batches.get(name, ())]

    def calculate_groups(self, symbol: str, frames: dict[str, pd.DataFrame], *,
                         completed: Collection[str] = (), use_gate: bool = True
                         ) -> Iterator[tuple[str, list[V3Signal]]]:
        """Yield complete, disjoint combo groups, fastest first, including empty results."""
        symbol = str(symbol).upper()
        frame = frames.get(symbol)
        if frame is None or frame.empty:
            return

        lab_allowed = getattr(self, "lab_allowed", None)
        if lab_allowed is None:
            lab_allowed = self.allowed
        tv21_configs = getattr(self, "tv21_configs", None) or {}
        ict_engine = getattr(self, "ict_engine", None)
        lab_symbol_combos = [(sym, cid) for (sym, cid) in lab_allowed if sym == symbol]
        tv21_symbol_configs = [cfg for (sym, _), cfg in sorted(tv21_configs.items()) if sym == symbol]
        has_ict = bool(ict_engine and any(sym == symbol for sym, _ in ict_engine.specs))
        new_engine = getattr(self, "new_engine", None)
        has_new = bool(new_engine and any(sym == symbol for sym, _ in new_engine.specs))
        if has_new and "PLUS61_NEW" not in completed:
            with new_engine.gate.batch() if use_gate else nullcontext():
                signals = new_engine.calculate(symbol, frame, use_gate=use_gate)
            yield "PLUS61_NEW", signals
        if tv21_symbol_configs and "TV21" not in completed:
            gate = getattr(self, "tv21_gate", None) if use_gate else None
            tv21_spec_hash = getattr(self, "registry_spec_hash", None) or self.spec_hash
            signals = []
            with gate.batch() if gate else nullcontext():
                for cfg in tv21_symbol_configs:
                    signals.extend(generate_tv21_signals_from_m15(
                        frame, cfg, only_latest_closed=True, gate=gate,
                        registry_version=self.registry_version, spec_hash=tv21_spec_hash,
                    ))
            yield "TV21", signals
        if has_ict and "ICT" not in completed:
            yield "ICT", ict_engine.calculate(symbol, frame)

        out: list[V3Signal] = []
        if lab_symbol_combos and "PRUNE" not in completed:
            combo_windows = getattr(self, "combo_windows", None) or {}
            default_w = default_window_bars_for(symbol)
            lab_specs = getattr(self, "lab_specs", None) or {}
            groups: dict[int, set[tuple[str, int]]] = {}
            for key in lab_symbol_combos:
                w = int(combo_windows.get(key, default_w))
                groups.setdefault(w, set()).add(key)

            for window_bars in sorted(groups):
                group_combos = groups[window_bars]
                data = {symbol: to_lab_frame(frame.tail(window_bars))}
                mine = data[symbol]
                if mine.empty:
                    continue
                latest_close_ms = int(mine.index[-1].value // 1_000_000) + M15_MS - 1
                sigs = self.strategy.generate_signals_for_combos(
                    data, allowed_combos=group_combos, symbols=[symbol],
                    only_approved=True, only_warmup_ready=True)
                for s in sigs:
                    if s.symbol != symbol or int(s.signal_close_ms) != latest_close_ms:
                        continue
                    if (s.symbol, int(s.combo_id)) not in group_combos:
                        continue  # defensive: never hand a combo outside the registry to L3
                    spec = lab_specs.get((s.symbol, int(s.combo_id)))
                    if spec is not None and spec.entry_filter and not allows_entry(spec.entry_filter, mine):
                        log.info("V3_L2_ENTRY_FILTERED combo=%s filter=%s side=%s close_ms=%s",
                                 spec.key, spec.entry_filter, s.side, int(s.signal_close_ms))
                        continue
                    entry = float(s.entry_price)
                    tp, sl, tp_pct, sl_pct = registry_exit(
                        spec, side=str(s.side), entry=entry,
                        tp_pct=float(s.tp_pct), sl_pct=float(s.sl_pct))
                    out.append(V3Signal(
                        event_id=f"{s.symbol}|{s.timeframe}|{s.combo_name}|{s.side}|{int(s.signal_close_ms)}",
                        symbol=s.symbol, combo=int(s.combo_id), combo_name=str(s.combo_name), side=s.side,
                        timeframe=str(s.timeframe), close_time=int(s.signal_close_ms), entry=entry,
                        tp=tp, sl=sl, tp_pct=tp_pct, sl_pct=sl_pct,
                        registry_version=self.registry_version, spec_hash=self.spec_hash,
                        signal_variant=None,
                    ))

            yield "PRUNE", out

    def preview(self, symbol: str, frames: dict[str, pd.DataFrame]) -> list[V3Signal]:
        """Read-only evaluation without advancing the TV21 close gate."""
        return self.calculate(symbol, frames, use_gate=False)
