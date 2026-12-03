"""Lab/Live report using closed M15 and persisted execution evidence."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import TypedDict

from autotrade_v3.collector_v3.reconcile_cache import BAR, SYMBOLS, WARMUP, epoch_ms
from autotrade_v3.collector_v3.sources.live_api import LiveAPIError


class CandleCoverage(TypedDict):
    latest_close_ms: int
    gaps: list[int]
    warmup_bars: int
    required_max: int


def replay(snapshot: dict, checkout: Path, sha: str) -> dict:
    try:
        status = subprocess.run(
            ["git", "-C", str(checkout), "--no-optional-locks", "status", "--porcelain"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout
        actual_sha = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise LiveAPIError("Cannot verify Live code checkout") from None
    if status or actual_sha != sha:
        raise LiveAPIError("Live code checkout differs from the configured SHA")
    declared_sha = snapshot["meta"].get("build_sha")
    if declared_sha and declared_sha != sha:
        raise LiveAPIError("Configured Live SHA differs from the API build SHA")
    data = {"registry": snapshot["meta"]["registry"], "from_ms": snapshot["compare_from_ms"],
            "candles": snapshot["rows"]["candles"]}
    helper = Path(__file__).with_name("plus49_replay.py")
    with tempfile.TemporaryDirectory() as directory:
        request = Path(directory) / "input.json"
        request.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(helper), str(checkout), str(request)],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=120,
            )
            output = json.loads(proc.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise LiveAPIError("PLUS49 replay failed or exceeded its time limit") from None
    output["sha"] = sha
    output["build_sha_reported"] = bool(declared_sha)
    return output


def _number(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        return None
    return n if n.is_finite() else None


def _prices_match(expected, actual) -> bool:
    left, right = _number(expected), _number(actual)
    return left is not None and right is not None and abs(left - right) <= max(abs(left) * Decimal("0.000001"), Decimal("0.00000001"))


def theoretical_m15(signal: dict, bars: list[dict]) -> dict:
    """A signal-price model at 100 USDT, before fees and funding."""
    entry, tp, sl = (_number(signal.get(k)) for k in ("entry", "tp", "sl"))
    if entry is None or tp is None or sl is None or entry <= 0:
        return {"status": "PARTIAL", "reason": "missing_prices"}
    buy = signal["side"].upper() == "BUY"
    previous = epoch_ms(signal["signal_time"])
    for row in bars:
        closed = row["close_time"]
        if closed <= previous:
            continue
        if closed != previous + BAR:
            return {"status": "INCONCLUSIVE", "reason": "m15_gap"}
        previous = closed
        lo, hi = _number(row["low"]), _number(row["high"])
        if lo is None or hi is None:
            return {"status": "INCONCLUSIVE", "reason": "missing_m15_range"}
        tp_hit, sl_hit = (hi >= tp, lo <= sl) if buy else (lo <= tp, hi >= sl)
        if tp_hit and sl_hit:
            return {"status": "INCONCLUSIVE", "reason": "tp_and_sl_in_same_m15"}
        if tp_hit or sl_hit:
            exit_price = tp if tp_hit else sl
            gross = (exit_price - entry) / entry * 100 * (1 if buy else -1)
            return {"status": "ESTIMATED", "reason": "tp" if tp_hit else "sl",
                    "gross_pnl": str(gross), "exit_ms": closed}
    return {"status": "PARTIAL", "reason": "no_exit_in_available_bars"}


def build_report(snapshot: dict, lab: dict | None) -> dict:
    rows = snapshot["rows"]
    from_ms, upper = snapshot["compare_from_ms"], snapshot["upper_ms"]
    bars = {sym: sorted((row for row in rows["candles"] if row["symbol"] == sym),
                        key=lambda row: row["open_time"]) for sym in SYMBOLS}
    l1: dict[str, CandleCoverage] = {}
    expected_close = upper // BAR * BAR - 1
    for symbol, candles in bars.items():
        closes = {row["close_time"] for row in candles}
        last = max(closes, default=0)
        if last < expected_close - 2 * BAR:
            raise LiveAPIError(f"Stale or missing closed M15 data: {symbol}")
        first = from_ms + BAR - 1
        gaps = [stamp for stamp in range(first, expected_close + 1, BAR) if stamp not in closes]
        warmup = 0
        while first - (warmup + 1) * BAR in closes:
            warmup += 1
        l1[symbol] = {"latest_close_ms": last, "gaps": gaps, "warmup_bars": warmup,
                      "required_max": WARMUP[symbol]}
    signals = {s["event_id"]: s for s in rows["strategy_signals"]
               if s["symbol"] in bars and from_ms <= epoch_ms(s["signal_time"]) < upper}
    replayed = {s["event_id"]: s for s in (lab or {}).get("signals", [])}
    lab_only = sorted(replayed.keys() - signals.keys()) if lab else []
    live_only = sorted(signals.keys() - replayed.keys()) if lab else []
    unmatched = sorted(lab_only + live_only)
    mismatched = sorted(key for key in signals.keys() & replayed.keys()
                        if not all(_prices_match(replayed[key][p], signals[key][p]) for p in ("entry", "tp", "sl")))
    guard = {row["signal_id"]: row for row in rows["execution_guard_orders"]}
    orders = {row["event_id"]: row for row in rows["execution_orders"]}
    finances = {row["execution_order_id"]: row for row in rows["execution_finances"]}
    executions = defaultdict(list)
    for row in rows["execution_results"]:
        executions[row["execution_order_id"]].append(row)

    specs = {(c["symbol"], c["name"]): c for c in snapshot["meta"].get("combo_specs", [])}
    for c in snapshot["meta"].get("combo_specs", []):
        specs.setdefault((c["symbol"], c["token"]), c)
    trades = []
    for key, s in sorted(signals.items()):
        g, o = guard.get(key) or {}, orders.get(key) or {}
        f = finances.get(o.get("id"))
        legs = executions.get(o.get("id"), [])
        spec = specs.get((s["symbol"], s["combo"]), {})
        expected_mode = spec.get("guard_mode")
        decision = g.get("guard_decision")
        order_status = g.get("order_status") or o.get("entry_status")
        l3 = {"mode": g.get("guard_mode"), "registry_mode": expected_mode,
              "mode_matches": g.get("guard_mode") == expected_mode if g and expected_mode else None,
              "status": "OBSERVED" if g else "M0_NO_GUARD_ROW" if expected_mode == "M0" else "PARTIAL", "execution_mode": g.get("execution_mode"),
              "decision": decision, "reason": g.get("decision_reason"), "state": order_status,
              "filled_qty": g.get("filled_qty"), "protection_status": g.get("protection_status"),
              "confirmation_time": g.get("confirmation_time"), "expire_time_ms": g.get("expire_time_ms")}
        live_entry = _number(o.get("avg_price"))
        expected_entry = _number(s["entry"])
        fill = _number(o.get("executed_qty"))
        requested = _number(o.get("requested_qty"))
        signal_tp, signal_sl = _number(s["tp"]), _number(s["sl"])
        expected_tp = expected_sl = None
        buy = s["side"].upper() == "BUY"
        direction = 1 if buy else -1
        if live_entry is not None and spec:
            rr = _number(spec.get("rr_ratio"))
            tp_pct, sl_pct = _number(spec.get("tp_pct")), _number(spec.get("sl_pct"))
            if spec["exit_mode"] == "STRUCTURE_FIXED_RR" and signal_sl is not None and rr:
                if (live_entry - signal_sl) * direction > 0:
                    expected_sl = signal_sl
                    expected_tp = live_entry + rr * (live_entry - signal_sl)
            elif spec["exit_mode"] == "FIXED_TP_SL" and tp_pct is not None and sl_pct is not None:
                expected_tp = live_entry * (1 + direction * tp_pct)
                expected_sl = live_entry * (1 - direction * sl_pct)
        l4 = {"live_entry": o.get("avg_price"), "live_tp": o.get("tp_price"), "live_sl": o.get("sl_price"),
              "requested_qty": o.get("requested_qty"), "executed_qty": o.get("executed_qty"),
              "protected_sl_qty": o.get("sl_qty"), "protected_tp_qty": o.get("tp_qty"),
              "partial_fill": 0 < fill < requested if fill is not None and requested is not None else None,
              "signal_tp": str(signal_tp), "signal_sl": str(signal_sl),
              "expected_tp": str(expected_tp) if expected_tp is not None else None,
              "expected_sl": str(expected_sl) if expected_sl is not None else None,
              "entry_delta": str(live_entry - expected_entry) if live_entry and expected_entry else None,
              "tp_matches": _prices_match(expected_tp, o.get("tp_price")) if o.get("tp_price") and expected_tp is not None else None,
              "sl_matches": _prices_match(expected_sl, o.get("sl_price")) if o.get("sl_price") and expected_sl is not None else None,
              "liquidation_evidence": any("LIQUID" in str(leg.get("close_type")).upper() for leg in legs),
              "close_legs": legs}
        theoretical = theoretical_m15(s, bars[s["symbol"]])
        actual = {name: f.get(name) for name in (
            "gross_pnl", "net_pnl", "open_fee", "close_fee", "funding", "is_fully_closed"
        )} if f else {}
        actual_gross = _number(actual.get("gross_pnl"))
        actual_notional = _number(f.get("position_value")) if f else None
        normalized_gross = (actual_gross * 100 / actual_notional
                            if actual_gross is not None and actual_notional else None)
        estimated_gross = _number(theoretical.get("gross_pnl"))
        l5 = {"actual": actual, "theoretical": theoretical,
              "gross_delta_per_100_usdt": str(normalized_gross - estimated_gross)
              if normalized_gross is not None and estimated_gross is not None and actual.get("is_fully_closed") else None,
              "status": "INCONCLUSIVE" if theoretical["status"] == "INCONCLUSIVE" else "PARTIAL"}
        input_state = l1[s["symbol"]]
        cause = "unresolved"
        if input_state["gaps"] or input_state["warmup_bars"] < int(spec.get("window_bars") or WARMUP[s["symbol"]]):
            cause = "input"
        elif key in mismatched:
            cause = "strategy"
        elif (live_entry is not None and not _prices_match(live_entry, expected_entry)
              or l4["partial_fill"] or l4["liquidation_evidence"]
              or l4["tp_matches"] is False or l4["sl_matches"] is False):
            cause = "execution"
        trades.append({"signal": s, "L3": l3, "L4": l4, "L5": l5, "difference_area": cause})
    l1_ok = all(not s["gaps"] and s["warmup_bars"] >= s["required_max"] for s in l1.values())
    l2_status = "PARTIAL"
    if lab and l1_ok and not lab["missing_warmup"] and lab["build_sha_reported"]:
        l2_status = "DIFF" if unmatched or mismatched else "MATCH"
    return {
        "L1": {"status": "MATCH" if l1_ok else "PARTIAL", "symbols": l1},
        "L2": {"status": l2_status, "matched": len(signals.keys() & replayed.keys()) - len(mismatched),
               "lab_only": lab_only, "live_only": live_only, "price_mismatch": mismatched,
               "indicator_evidence": "reconstructed_from_closed_m15; no persisted Live values",
               "replay": {k: v for k, v in (lab or {}).items() if k != "signals"}},
        "L3": {"status": "PARTIAL", "joined": sum(key in guard for key in signals),
               "missing_non_m0": sum(t["L3"]["status"] == "PARTIAL" for t in trades),
               "mode_mismatches": sum(t["L3"]["mode_matches"] is False for t in trades)},
        "L4": {"status": "PARTIAL", "joined": sum(key in orders for key in signals),
               "optional_evidence": snapshot["meta"].get("optional_evidence", {})},
        "L5": {"status": "PARTIAL", "model": "signal-price, 100 USDT gross, closed M15 only",
               "inconclusive": sum(t["L5"]["status"] == "INCONCLUSIVE" for t in trades)},
        "trades": trades,
    }
