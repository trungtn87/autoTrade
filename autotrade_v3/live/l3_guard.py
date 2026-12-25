"""Persistent LIVE Execution Guard 15m (GUARD17) engine sitting between L2 and L3.

Responsibilities:
- Consumes raw V3Signal from L2Strategy without modifying L2 signal rules.
- Computes closed-bar M15 FOMO features and initial decisions via ``autotrade_v3.execution_guard``.
- Supports ``off`` (M0 passthrough), ``shadow`` (log guard telemetry while trading M0),
  and ``live`` (M1 veto, M2 persistent 15m confirm, M3 persistent Limit state machine).
- Delegates all Limit submission, exchange cancellation and fill protection to L3.
- Owns M15 confirmation and invalidation decisions, not exchange writes.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import pandas as pd

from autotrade_v3.execution_guard import (
    FROZEN_GUARD_PARAMS,
    GuardMode,
    canonical_strategy_key,
    check_m3_inv_a_bar,
    compute_guard17_registry_hash,
    compute_m15_indicators_df,
    evaluate_fomo_features,
    evaluate_initial_guard,
    evaluate_m2_confirmation,
    get_guard_mode,
    guard_version_for_registry,
    parse_strategy_overrides,
)
from autotrade_v3.execution_guard.entry_veto import (
    D6_STRATEGY_KEYS,
    REASON_PEER_UNAVAILABLE,
    EntryVetoDecision,
    REASON_D6,
    evaluate_entry_veto,
    has_closed_bar,
    peer_symbol_for,
)
from autotrade_v3.execution_guard.registry import build_guard17_entries

from .l4_control import ControlLog, L4Reader
from .l3_execution import L3Executor, V3Signal
from .store import ms_to_dt

from .l3_limit import L3LimitLifecycle, M3_TERMINAL_STATES, _dict_to_sig, _sig_to_dict
from .l3_limit import guard_client_order_id as guard_client_order_id

log = logging.getLogger("autotrade_v3.l3_guard")


class ExecutionGuardLive:
    """Thread-safe persistent Execution Guard dispatcher wrapping ``L3Executor``."""

    def __init__(
        self,
        *,
        settings,
        registry,
        executor: L3Executor | None,
        client,
        store,
        reader: L4Reader,
        control: ControlLog,
        alert=None,
        candle_loader: Callable[[str], pd.DataFrame] | None = None,
        clock_ms: Callable[[], int] | None = None,
        poll_sleep_sec: float = 5.0,
        peer_wait_sec: float = 90.0,
        peer_poll_sec: float = 2.0,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.executor = executor
        self.client = client
        self.store = store
        self.reader = reader
        self.control = control
        self.alert = alert
        self.candle_loader = candle_loader
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.poll_sleep_sec = float(poll_sleep_sec)

        self.enabled: bool = bool(getattr(settings, "execution_guard_enabled", True))
        raw_mode = str(getattr(settings, "execution_guard_mode", "live") or "live").strip().lower()
        self.execution_mode: str = raw_mode if raw_mode in ("off", "shadow", "live") else "live"
        self.overrides: dict[str, GuardMode] = parse_strategy_overrides(
            getattr(settings, "execution_guard_strategy_override", "")
        )
        raw_veto = str(getattr(settings, "entry_veto_mode", "off") or "off").strip().lower()
        if raw_veto not in ("off", "shadow", "live"):
            log.error("V3_ENTRY_VETO_INVALID_MODE mode=%r fallback=off", raw_veto)
            raw_veto = "off"
        self.entry_veto_mode: str = raw_veto
        # D6 peer candles may arrive well after this coin's (BTC seen ~35 s late): a signal that needs them
        # waits on its own thread, at most ``peer_wait_sec`` after the signal candle closed.
        self.peer_wait_ms: int = max(0, int(float(peer_wait_sec) * 1000))
        self.peer_poll_sec: float = max(0.1, float(peer_poll_sec))
        self._sleep: Callable[[float], None] = time.sleep
        self._veto_counts: dict[str, int] = {
            "blocked_d6": 0, "blocked_no_sun": 0, "would_block": 0, "peer_unavailable": 0,
        }
        self.guard_version: str = guard_version_for_registry(getattr(registry, "version", None))
        self.registry_hash: str = self._compute_reg_hash()
        self._lock = threading.RLock()
        self._latest_candles: dict[str, pd.DataFrame] = {}
        self.limit_lifecycle = L3LimitLifecycle(
            settings=settings, executor=executor, client=client, store=store, reader=reader,
            control=control, alert=alert, registry_hash=self.registry_hash,
            guard_version=self.guard_version,
            clock_ms=self.clock_ms, poll_sleep_sec=poll_sleep_sec,
        )

    def _compute_reg_hash(self) -> str:
        if self.registry is None:
            return "NONE"
        if getattr(self.registry, "guard_registry_hash", None):
            return str(self.registry.guard_registry_hash)
        try:
            entries = build_guard17_entries(
                [
                    {
                        "symbol": c.symbol,
                        "combo_id": c.combo_id,
                        "combo_name": c.token,
                        "timeframe": c.native_timeframe,
                        "source_group": "TV20" if 31001 <= c.combo_id <= 31099 else "PRUNE23",
                        "tp_pct": c.tp_pct,
                        "sl_pct": c.sl_pct,
                    }
                    for c in self.registry.combos
                ]
            )
            return compute_guard17_registry_hash(entries)
        except Exception:
            return str(self.registry.spec_hash)

    def effective_mode_for(self, symbol: str, combo_id: int) -> GuardMode:
        if not self.enabled or self.execution_mode == "off":
            return "M0"
        skey = canonical_strategy_key(symbol, combo_id)
        if skey in self.overrides:
            return self.overrides[skey]
        if self.registry is not None:
            spec = self.registry.get(symbol, combo_id)
            if spec is not None and getattr(spec, "guard_mode", None) in ("M0", "M1", "M2", "M3"):
                return spec.guard_mode  # type: ignore[return-value]
        return get_guard_mode(symbol, combo_id, overrides=self.overrides, enabled=self.enabled)

    def _get_candles(self, symbol: str) -> pd.DataFrame | None:
        sym = symbol.upper()
        with self._lock:
            cached = self._latest_candles.get(sym)
        if cached is not None and not cached.empty:
            return cached
        if self.candle_loader is not None:
            df = self.candle_loader(sym)
            if df is not None and not df.empty:
                with self._lock:
                    self._latest_candles[sym] = df
                return df
        return None

    def update_candles(self, symbol: str, candles: pd.DataFrame) -> None:
        if candles is not None and not candles.empty:
            with self._lock:
                self._latest_candles[symbol.upper()] = candles

    def _tick_size(self, symbol: str) -> float | None:
        if self.client is None or not hasattr(self.client, "get_contract_rules"):
            return None
        try:
            rules = self.client.get_contract_rules(symbol)
            if isinstance(rules, dict) and rules.get("pricePrecision") is not None:
                prec = int(rules["pricePrecision"])
                if prec >= 0:
                    return 10.0 ** (-prec)
        except Exception:
            return None
        return None

    def _store_upsert(self, row: dict[str, Any]) -> None:
        try:
            self.store.upsert_guard_order(row)
        except Exception as exc:
            self.control.report("L3", "guard_db_upsert", f"Không lưu được execution_guard_orders: {exc}",
                                symbol=row.get("symbol"), event_id=row.get("signal_id"))

    def _store_update(self, signal_id: str, fields: dict[str, Any], *, symbol: str | None = None) -> bool:
        try:
            self.store.update_guard_order(signal_id, fields)
            return True
        except Exception as exc:
            self.control.report("L3", "guard_db_update", f"Không cập nhật được execution_guard_orders: {exc}",
                                symbol=symbol, event_id=signal_id)
            return False

    def _alert_guard(self, kind: str, row: dict[str, Any]) -> None:
        if self.alert is not None and hasattr(self.alert, "guard_event"):
            try:
                self.alert.guard_event(kind, row)
            except Exception as exc:
                log.error("V3_GUARD_ALERT_FAILED kind=%s error=%s", kind, type(exc).__name__)

    def _peer_candles(self, peer: str, close_ms: int) -> pd.DataFrame | None:
        """Peer M15 bars, re-loaded once from the loader when the cache misses the bar closing at ``close_ms``."""
        df = self._get_candles(peer)
        if has_closed_bar(df, close_ms) or self.candle_loader is None:
            return df
        try:
            fresh = self.candle_loader(peer.upper())
        except Exception as exc:
            log.warning("V3_ENTRY_VETO_PEER_LOAD_FAILED peer=%s error=%s", peer, type(exc).__name__)
            return df
        if fresh is None or fresh.empty:
            return df
        self.update_candles(peer, fresh)
        return fresh

    def _late_peer(self, sig: V3Signal) -> str | None:
        """The coin whose candle this D6 signal still has to wait for, if waiting is still worthwhile."""
        if self.entry_veto_mode == "off" or canonical_strategy_key(sig.symbol, sig.combo) not in D6_STRATEGY_KEYS:
            return None
        peer = peer_symbol_for(sig.symbol)
        if not peer or self.candle_loader is None or self.clock_ms() >= int(sig.close_time) + self.peer_wait_ms:
            return None
        return None if has_closed_bar(self._peer_candles(peer, int(sig.close_time)), int(sig.close_time)) else peer

    def _wait_then_submit(self, sig: V3Signal, peer: str, candles_df: pd.DataFrame | None) -> None:
        close_ms = int(sig.close_time)
        try:
            # Bounded by the clock and by the number of polls, so a stuck clock cannot hold an entry.
            for _ in range(int(self.peer_wait_ms / 1000 / self.peer_poll_sec) + 1):
                if self.clock_ms() >= close_ms + self.peer_wait_ms:
                    break
                self._sleep(self.peer_poll_sec)
                if has_closed_bar(self._peer_candles(peer, close_ms), close_ms):
                    break
            log.warning("V3_ENTRY_VETO_PEER_WAITED strategy_key=%s peer=%s after_close_ms=%s",
                        canonical_strategy_key(sig.symbol, sig.combo), peer, self.clock_ms() - close_ms)
        except Exception as exc:  # a failed wait must not lose the entry
            log.error("V3_ENTRY_VETO_PEER_WAIT_FAILED peer=%s error=%s", peer, type(exc).__name__)
        try:
            self._submit_now(sig, candles_df)
        except Exception as exc:
            self.control.report("L3", "guard_wait_submit", f"Không chuyển được tín hiệu sau khi chờ nến: {exc}",
                                symbol=sig.symbol, event_id=sig.event_id)

    def _count_veto(self, key: str) -> None:
        with self._lock:
            self._veto_counts[key] += 1

    def _entry_veto(self, sig: V3Signal) -> EntryVetoDecision | None:
        """Evaluate D6 / NO_SUN for a fresh entry. Fail-open on any internal error."""
        if self.entry_veto_mode == "off":
            return None
        skey = canonical_strategy_key(sig.symbol, sig.combo)
        peer_bars = None
        if skey in D6_STRATEGY_KEYS:
            peer = peer_symbol_for(sig.symbol)
            peer_bars = self._peer_candles(peer, int(sig.close_time)) if peer else None
        try:
            decision = evaluate_entry_veto(
                symbol=sig.symbol,
                combo_id=int(sig.combo),
                side=sig.side.upper(),
                signal_close_ms=int(sig.close_time),
                peer_bars=peer_bars,
            )
        except Exception as exc:  # never let the veto break entry flow
            log.error("V3_ENTRY_VETO_ERROR strategy_key=%s error=%s", skey, type(exc).__name__)
            return None
        if decision is None:
            return None
        if decision.reason == REASON_PEER_UNAVAILABLE:
            action = "FAIL_OPEN"
            self._count_veto("peer_unavailable")
        elif decision.blocked:
            action = "BLOCKED" if self.entry_veto_mode == "live" else "WOULD_BLOCK"
            if action == "WOULD_BLOCK":
                self._count_veto("would_block")
            else:
                self._count_veto("blocked_d6" if decision.reason == REASON_D6 else "blocked_no_sun")
        else:
            return decision
        log.warning("V3_ENTRY_VETO reason=%s action=%s strategy_key=%s signal_close_ms=%s peer_atr=%s",
                    decision.reason, action, decision.strategy_key, decision.signal_close_ms, decision.peer_atr)
        self.control.report(
            "L3", "entry_veto",
            f"{decision.reason} {action} {decision.strategy_key} signal_close_ms={decision.signal_close_ms}"
            f" peer_atr={decision.peer_atr}",
            symbol=sig.symbol, event_id=sig.event_id, error_code=decision.reason,
            details={"action": action, "mode": self.entry_veto_mode, "reason": decision.reason,
                     "strategy_key": decision.strategy_key, "signal_close_ms": decision.signal_close_ms,
                     "peer_atr": decision.peer_atr},
        )
        return decision

    def submit(self, sig: V3Signal, candles_df: pd.DataFrame | None = None):
        """Entry point wired cleanly as L2Strategy's executor target."""
        if self.executor is None:
            return None
        if candles_df is not None:
            self.update_candles(sig.symbol, candles_df)

        peer = self._late_peer(sig)
        if peer is None:
            return self._submit_now(sig, candles_df)
        waiter = threading.Thread(target=self._wait_then_submit, args=(sig, peer, candles_df),
                                  name=f"v3-l3-wait-{sig.symbol}-{sig.combo_name}", daemon=True)
        waiter.start()
        return waiter

    def _submit_now(self, sig: V3Signal, candles_df: pd.DataFrame | None):
        # Entry veto runs before the Guard17 state machine (and before M0 passthrough).
        veto = self._entry_veto(sig)
        if veto is not None and veto.blocked and self.entry_veto_mode == "live":
            return None

        skey = canonical_strategy_key(sig.symbol, sig.combo)
        eff_mode = self.effective_mode_for(sig.symbol, sig.combo)

        if eff_mode == "M0" or self.execution_mode == "off" or not self.enabled:
            return self.executor.submit(sig)

        c_df = candles_df if candles_df is not None else self._get_candles(sig.symbol)
        if c_df is None or c_df.empty:
            self.control.report("L3", "guard_missing_candles",
                                f"Không có nến M15 để đánh giá Guard ({skey}); fallback M0 passthrough",
                                symbol=sig.symbol, event_id=sig.event_id)
            return self.executor.submit(sig)

        m15_ind = compute_m15_indicators_df(c_df, params=FROZEN_GUARD_PARAMS)
        feat = evaluate_fomo_features(
            symbol=sig.symbol,
            timeframe=sig.timeframe,
            side=sig.side.upper(),  # type: ignore[arg-type]
            signal_close_ms=sig.close_time,
            m15=m15_ind,
            params=FROZEN_GUARD_PARAMS,
        )
        init = evaluate_initial_guard(
            signal_id=sig.event_id,
            strategy_key=skey,
            mode=eff_mode,
            side=sig.side.upper(),  # type: ignore[arg-type]
            timeframe=sig.timeframe,
            entry_price=sig.entry,
            features=feat,
            tick_size=self._tick_size(sig.symbol),
            params=FROZEN_GUARD_PARAMS,
        )

        # Shadow mode logs full telemetry without altering live execution
        if self.execution_mode == "shadow":
            self._store_upsert({
                "signal_id": sig.event_id,
                "strategy_key": skey,
                "strategy_version": self.guard_version,
                "registry_hash": self.registry_hash,
                "symbol": sig.symbol,
                "combo_id": int(sig.combo),
                "combo_name": sig.combo_name,
                "timeframe": sig.timeframe,
                "side": sig.side.upper(),
                "guard_mode": eff_mode,
                "execution_mode": "shadow",
                "signal_time": ms_to_dt(sig.close_time),
                "signal_close_ms": int(sig.close_time),
                "fomo_features": feat.to_dict(),
                "guard_decision": f"SHADOW_{init.action}",
                "decision_reason": init.reason,
                "limit_price": init.limit_price,
                "invalidation_price": init.invalidation_price,
                "expire_time": ms_to_dt(init.expire_time_ms),
                "expire_time_ms": init.expire_time_ms,
                "order_status": "SHADOW_LOGGED",
                "fill_status": "PASSTHROUGH_M0",
                "protection_status": "DELEGATED_L3",
                "tp_pct": sig.tp_pct,
                "sl_pct": sig.sl_pct,
                "raw_state": {"signal": _sig_to_dict(sig)},
            })
            return self.executor.submit(sig)

        # LIVE mode enforcement
        if init.action == "MARKET_NOW":
            self._store_upsert({
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": self.guard_version,
                "registry_hash": self.registry_hash, "symbol": sig.symbol, "combo_id": int(sig.combo),
                "combo_name": sig.combo_name, "timeframe": sig.timeframe, "side": sig.side.upper(),
                "guard_mode": eff_mode, "execution_mode": "live", "signal_time": ms_to_dt(sig.close_time),
                "signal_close_ms": int(sig.close_time), "fomo_features": feat.to_dict(),
                "guard_decision": "MARKET_NOW", "decision_reason": init.reason,
                "order_status": "FILLED", "fill_status": "DELEGATED_L3", "protection_status": "DELEGATED_L3",
                "tp_pct": sig.tp_pct, "sl_pct": sig.sl_pct, "raw_state": {"signal": _sig_to_dict(sig)},
            })
            return self.executor.submit(sig)

        if init.action == "CANCELLED":
            self._store_upsert({
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": self.guard_version,
                "registry_hash": self.registry_hash, "symbol": sig.symbol, "combo_id": int(sig.combo),
                "combo_name": sig.combo_name, "timeframe": sig.timeframe, "side": sig.side.upper(),
                "guard_mode": eff_mode, "execution_mode": "live", "signal_time": ms_to_dt(sig.close_time),
                "signal_close_ms": int(sig.close_time), "fomo_features": feat.to_dict(),
                "guard_decision": "VETO", "decision_reason": init.reason,
                "order_status": "CANCELLED", "fill_status": "UNFILLED", "protection_status": "NONE",
                "tp_pct": sig.tp_pct, "sl_pct": sig.sl_pct, "raw_state": {"signal": _sig_to_dict(sig)},
            })
            self._alert_guard("guard_veto", {"signal_id": sig.event_id, "symbol": sig.symbol,
                                             "combo": sig.combo_name, "side": sig.side, "guard_mode": eff_mode,
                                             "reason": init.reason, "time_ms": sig.close_time})
            return None

        if init.action == "WAIT_CONFIRM":
            self._store_upsert({
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": self.guard_version,
                "registry_hash": self.registry_hash, "symbol": sig.symbol, "combo_id": int(sig.combo),
                "combo_name": sig.combo_name, "timeframe": sig.timeframe, "side": sig.side.upper(),
                "guard_mode": "M2", "execution_mode": "live", "signal_time": ms_to_dt(sig.close_time),
                "signal_close_ms": int(sig.close_time), "fomo_features": feat.to_dict(),
                "guard_decision": "WAIT_CONFIRM", "decision_reason": init.reason,
                "expire_time": ms_to_dt(init.expire_time_ms), "expire_time_ms": init.expire_time_ms,
                "order_status": "WAIT_CONFIRM", "fill_status": "UNFILLED", "protection_status": "NONE",
                "tp_pct": sig.tp_pct, "sl_pct": sig.sl_pct,
                "raw_state": {"signal": _sig_to_dict(sig), "features": feat.to_dict()},
            })
            self._alert_guard("guard_cooldown", {"signal_id": sig.event_id, "symbol": sig.symbol,
                                                 "combo": sig.combo_name, "side": sig.side, "guard_mode": "M2",
                                                 "reason": init.reason, "time_ms": sig.close_time})
            return None

        # M3: PENDING_LIMIT
        return self._submit_m3_limit(sig, skey, init, feat)

    def _submit_m3_limit(self, sig: V3Signal, skey: str, init, feat) -> threading.Thread | None:
        return self.limit_lifecycle.submit(sig, skey, init, feat)

    def reconcile_order(self, signal_id: str, *, submit_ms: int | None = None) -> dict[str, Any]:
        return self.limit_lifecycle.reconcile_order(signal_id, submit_ms=submit_ms)

    def _cancel_and_reconcile(self, row: dict[str, Any], *, target_terminal: str, reason: str) -> dict[str, Any]:
        return self.limit_lifecycle._cancel_and_reconcile(row, target_terminal=target_terminal, reason=reason)

    def on_closed_candle(self, symbol: str, candles: pd.DataFrame, *, now_ms: int | None = None) -> None:
        """Advance M2 cooldown confirmations and M3 INV_A / TTL checks on each newly closed M15 candle."""
        sym = symbol.upper()
        self.update_candles(sym, candles)
        if candles is None or candles.empty:
            return
        m15_ind = compute_m15_indicators_df(candles, params=FROZEN_GUARD_PARAMS)
        if m15_ind.n_bars == 0:
            return
        cur_close_ms = int(m15_ind.close_ms[-1])
        cur_close_px = float(m15_ind.closes[-1])
        cur_ms = int(now_ms) if now_ms is not None else int(self.clock_ms())

        try:
            active_rows = [r for r in self.store.load_active_guard_orders() if str(r.get("symbol")).upper() == sym]
        except Exception:
            return

        for row in active_rows:
            sid = str(row["signal_id"])
            gmode = str(row["guard_mode"])
            status = str(row["order_status"])
            raw_state = dict(row.get("raw_state") or {})
            sig_dict = raw_state.get("signal")
            if not sig_dict:
                continue
            sig = _dict_to_sig(sig_dict)

            if gmode == "M2" and status == "WAIT_CONFIRM":
                exp_ms = int(row.get("expire_time_ms") or (sig.close_time + 2 * 900_000))
                if cur_ms > exp_ms:
                    self._store_update(sid, {"order_status": "EXPIRED", "decision_reason": "COOLDOWN_EXPIRED_STALE"}, symbol=sym)
                    continue
                # Reconstruct features at original signal close_ms
                try:
                    feat = evaluate_fomo_features(
                        symbol=sym, timeframe=sig.timeframe, side=sig.side.upper(),  # type: ignore[arg-type]
                        signal_close_ms=sig.close_time, m15=m15_ind, params=FROZEN_GUARD_PARAMS,
                    )
                except ValueError:
                    continue
                m2 = evaluate_m2_confirmation(side=sig.side.upper(), features=feat, m15=m15_ind, params=FROZEN_GUARD_PARAMS)  # type: ignore[arg-type]
                if not m2.resolved:
                    continue
                if not m2.confirmed:
                    self._store_update(sid, {
                        "order_status": "CANCELLED",
                        "decision_reason": m2.reason,
                        "confirmation_time": ms_to_dt(m2.confirm_bar_close_ms),
                    }, symbol=sym)
                    self._alert_guard("guard_veto", {
                        "signal_id": sid, "symbol": sym, "combo": sig.combo_name,
                        "side": sig.side, "guard_mode": "M2", "reason": m2.reason, "time_ms": cur_close_ms,
                    })
                    continue
                # Re-check admission & rollback gate before dispatching delayed entry
                eff_now = self.effective_mode_for(sym, sig.combo)
                if not self.enabled or self.execution_mode != "live":
                    self._store_update(sid, {"order_status": "CANCELLED", "decision_reason": "M2_BLOCKED_AT_CONFIRM"}, symbol=sym)
                    continue
                persisted = self._store_update(sid, {
                    "order_status": "FILLED",
                    "guard_decision": "COOLDOWN_CONFIRMED",
                    "decision_reason": m2.reason if eff_now != "M0" else "M2_CONFIRMED_PASSTHROUGH",
                    "confirmation_time": ms_to_dt(m2.confirm_bar_close_ms),
                    "fill_status": "DELEGATED_L3",
                    "protection_status": "DELEGATED_L3",
                }, symbol=sym)
                if persisted and self.executor is not None:
                    self.executor.submit(sig)
                continue

            if gmode == "M3" and status in ("PENDING_LIMIT", "PARTIALLY_FILLED", "RECONCILIATION_REQUIRED"):
                rec = self.reconcile_order(sid)
                if rec.get("order_status") in M3_TERMINAL_STATES:
                    continue
                latest = self.store.get_guard_order(sid) or row
                if (latest.get("raw_state") or {}).get("entry_terminal_status"):
                    continue
                exp_ms = int(row.get("expire_time_ms") or 0)
                if exp_ms and cur_ms >= exp_ms:
                    self._cancel_and_reconcile(row, target_terminal="EXPIRED", reason="LIMIT_TTL_EXPIRED")
                    continue
                # Causal INV_A: strictly closed M15 bars after T0
                if cur_close_ms > int(sig.close_time):
                    feats = row.get("fomo_features") or raw_state.get("features") or {}
                    c_low = feats.get("cluster_low")
                    c_high = feats.get("cluster_high")
                    if c_low is not None and c_high is not None:
                        if check_m3_inv_a_bar(
                            side=sig.side.upper(),  # type: ignore[arg-type]
                            m15_close=cur_close_px,
                            cluster_low=float(c_low),
                            cluster_high=float(c_high),
                        ):
                            self._cancel_and_reconcile(row, target_terminal="CANCELLED", reason="LIMIT_INVALIDATED_M15_CLOSE")

    def recover_pending(self, *, now_ms: int | None = None) -> list[dict[str, Any]]:
        """Reconcile all persisted active guard orders on startup/restart."""
        cur_ms = int(now_ms) if now_ms is not None else int(self.clock_ms())
        results: list[dict[str, Any]] = []
        try:
            active = self.store.load_active_guard_orders()
        except Exception as exc:
            self.control.report("L3", "guard_recover_load", f"Không tải được active guard orders khi khởi động: {exc}")
            return results

        for row in active:
            sid = str(row["signal_id"])
            gmode = str(row["guard_mode"])
            exp_ms = int(row.get("expire_time_ms") or 0)
            if gmode == "M2":
                if exp_ms and cur_ms > exp_ms:
                    self._store_update(sid, {"order_status": "EXPIRED", "decision_reason": "RESTART_M2_STALE_EXPIRED"}, symbol=row.get("symbol"))
                    results.append({"signal_id": sid, "action": "EXPIRED_M2_ON_RESTART"})
                else:
                    candles = self._get_candles(str(row["symbol"]))
                    if candles is not None and not candles.empty:
                        self.on_closed_candle(str(row["symbol"]), candles, now_ms=cur_ms)
                    results.append({"signal_id": sid, "action": "CHECKED_M2_ON_RESTART"})
            elif gmode == "M3":
                rec = self.reconcile_order(sid)
                if (rec.get("order_status") not in M3_TERMINAL_STATES and exp_ms and cur_ms >= exp_ms
                        and not ((self.store.get_guard_order(sid) or row).get("raw_state") or {}).get("entry_terminal_status")):
                    rec = self._cancel_and_reconcile(row, target_terminal="EXPIRED", reason="RESTART_TTL_EXPIRED")
                results.append({"signal_id": sid, "action": "RECOVERED_M3", **rec})
        return results

    def cancel_pending_for_rollback(self, strategy_key: str | None = None) -> list[dict[str, Any]]:
        """Safe rollback: reconcile partial fills first, protect filled qty, then cancel open Limit/Cooldown."""
        out: list[dict[str, Any]] = []
        for row in self.store.load_active_guard_orders():
            if strategy_key and str(row.get("strategy_key")) != strategy_key.upper():
                continue
            sid = str(row["signal_id"])
            if row["guard_mode"] == "M2":
                self._store_update(sid, {"order_status": "CANCELLED", "decision_reason": "ROLLBACK_CANCELLED"}, symbol=row.get("symbol"))
                out.append({"signal_id": sid, "order_status": "CANCELLED"})
            elif row["guard_mode"] == "M3":
                out.append(self._cancel_and_reconcile(row, target_terminal="CANCELLED", reason="ROLLBACK_CANCELLED"))
        return out

    def status(self) -> dict[str, Any]:
        counts = {"wait_confirm": 0, "pending_limit": 0, "partially_filled": 0, "filled": 0, "cancelled": 0, "expired": 0, "shadow": 0}
        try:
            for r in self.store.list_guard_orders(limit=500):
                st = str(r.get("order_status") or "").upper()
                if st == "WAIT_CONFIRM":
                    counts["wait_confirm"] += 1
                elif st in ("CREATED", "SUBMITTED", "PENDING_LIMIT", "RECONCILIATION_REQUIRED"):
                    counts["pending_limit"] += 1
                elif st == "PARTIALLY_FILLED":
                    counts["partially_filled"] += 1
                elif st == "FILLED":
                    counts["filled"] += 1
                elif st == "CANCELLED":
                    counts["cancelled"] += 1
                elif st == "EXPIRED":
                    counts["expired"] += 1
                elif st == "SHADOW_LOGGED":
                    counts["shadow"] += 1
        except Exception:
            pass
        with self._lock:
            veto_counts = dict(self._veto_counts)
        return {
            "version": self.guard_version,
            "enabled": self.enabled,
            "execution_mode": self.execution_mode,
            "registry_hash": self.registry_hash,
            "overrides": dict(self.overrides),
            "counts": counts,
            "entry_veto": {"mode": self.entry_veto_mode, **veto_counts},
        }
