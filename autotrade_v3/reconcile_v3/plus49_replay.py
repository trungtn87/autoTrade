"""Invoke the deployed Live L2 implementation on a read-only candle snapshot.

Run in an isolated interpreter because the Lab and Live checkouts share a
Python package name. No Runtime, DB store, or executor is instantiated.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from importlib import import_module
import json
from pathlib import Path
import sys


def main() -> None:
    checkout, request = map(Path, sys.argv[1:])
    sys.path.insert(0, str(checkout))
    import pandas as pd
    # These modules are supplied by the SHA-verified main checkout.
    Lab5Engine = import_module("autotrade_v3.live.l2_lab5").Lab5Engine
    V3Lab10Strategy = import_module("autotrade_v3.live.l2_lab10").V3Lab10Strategy
    load_registry = import_module("autotrade_v3.live.strategy_registry").load_registry

    data = json.loads(request.read_bytes())
    runtime_version = data["registry"]["version"]
    name = runtime_version.partition("@")[0]
    if name != "V3_LIVE_49_PLUS49_GUARD17_V1":
        raise ValueError("The API does not report the official PLUS49 registry")
    registry = load_registry(name)
    if registry.version != runtime_version or registry.spec_hash != data["registry"]["spec_hash"]:
        raise ValueError("PLUS49 registry identity mismatch")
    if registry.guard_registry_hash != data["registry"]["guard_registry_hash"]:
        raise ValueError("Guard registry identity mismatch")
    engine = Lab5Engine(registry, strategy=V3Lab10Strategy())
    signals = []
    missing_by_combo: dict[str, int] = defaultdict(int)
    bars = defaultdict(list)
    for candle in data["candles"]:
        bars[candle["symbol"]].append(candle)
    for symbol in ("BTC-USDT", "ETH-USDT"):
        source = sorted(bars[symbol], key=lambda row: row["open_time"])
        closes = [row["close_time"] for row in source]
        frame = pd.DataFrame(source)
        if source:
            frame.index = pd.to_datetime(frame["open_time"], unit="ms", utc=True)
        specs = [combo for combo in registry.combos if combo.symbol == symbol]
        index = bisect_left(closes, data["from_ms"])
        contiguous = 0
        while index - contiguous > 0:
            j = index - contiguous - 1
            if j < index - 1 and closes[j + 1] - closes[j] != 900_000:
                break
            contiguous += 1
        for i in range(index, len(source)):
            contiguous = contiguous + 1 if i == 0 or closes[i] - closes[i - 1] == 900_000 else 1
            ready = {c.combo_id for c in specs if c.effective_window_bars <= contiguous}
            for spec in specs:
                if spec.combo_id not in ready:
                    missing_by_combo[spec.key] += 1
            if not ready:
                continue
            window = min(contiguous, max(c.effective_window_bars for c in specs))
            for signal in engine.preview(symbol, {symbol: frame.iloc[i + 1 - window:i + 1]}):
                if signal.combo in ready:
                    signals.append({
                        "event_id": signal.event_id, "symbol": symbol, "close_ms": signal.close_time,
                        "side": signal.side, "entry": signal.entry, "tp": signal.tp, "sl": signal.sl,
                        "exit_mode": signal.exit_mode, "rr_ratio": signal.rr_ratio,
                    })
    print(json.dumps({"signals": signals, "missing_warmup": dict(missing_by_combo)}, allow_nan=False))


if __name__ == "__main__":
    main()
