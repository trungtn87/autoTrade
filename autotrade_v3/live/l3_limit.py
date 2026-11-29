"""L3-owned persistent Limit lifecycle. Guard supplies decisions, never exchange writes."""
from __future__ import annotations

import hashlib
import logging
import threading
from decimal import Decimal
from typing import Any

from autotrade_v3.execution_guard import GUARD17_VERSION
from .l3_execution import L3Executor, V3Signal
from .l4_control import FILLED, TERMINAL_UNFILLED, UNKNOWN, ControlLog, L4Reader, extract_order, order_id_of
from .sanitize import clean_text
from .store import CLAIMED, GUARD_ACTIVE_STATUSES, ms_to_dt
from .transport import BingXApiError

log = logging.getLogger("autotrade_v3.l3_limit")
M3_TERMINAL_STATES = {"FILLED", "CANCELLED", "EXPIRED"}


def guard_client_order_id(signal_id: str) -> str:
    digest = hashlib.sha256(f"v3|guard_limit|{signal_id}".encode()).hexdigest()[:28]
    return f"v3g-{digest}"


def _sig_to_dict(sig: V3Signal) -> dict[str, Any]:
    return {
        "event_id": sig.event_id,
        "symbol": sig.symbol,
        "combo": int(sig.combo),
        "combo_name": sig.combo_name,
        "side": sig.side,
        "timeframe": sig.timeframe,
        "close_time": int(sig.close_time),
        "entry": float(sig.entry),
        "tp": float(sig.tp),
        "sl": float(sig.sl),
        "tp_pct": float(sig.tp_pct) if sig.tp_pct is not None else None,
        "sl_pct": float(sig.sl_pct) if sig.sl_pct is not None else None,
        "registry_version": sig.registry_version,
        "spec_hash": sig.spec_hash,
        "signal_variant": sig.signal_variant,
    }


def _dict_to_sig(d: dict[str, Any]) -> V3Signal:
    return V3Signal(
        event_id=str(d["event_id"]),
        symbol=str(d["symbol"]),
        combo=int(d["combo"]),
        combo_name=str(d["combo_name"]),
        side=str(d["side"]),
        timeframe=str(d["timeframe"]),
        close_time=int(d["close_time"]),
        entry=float(d["entry"]),
        tp=float(d["tp"]),
        sl=float(d["sl"]),
        tp_pct=float(d["tp_pct"]) if d.get("tp_pct") is not None else None,
        sl_pct=float(d["sl_pct"]) if d.get("sl_pct") is not None else None,
        registry_version=d.get("registry_version"),
        spec_hash=d.get("spec_hash"),
        signal_variant=d.get("signal_variant"),
    )


def _fmt_qty_dec(qty: Decimal) -> str:
    return format(qty.normalize(), "f") if qty != 0 else "0"


class L3LimitLifecycle:
    """Durable admission, exchange submission, exact-ID reconciliation and polling.

    The process assumes the existing single-writer deployment contract.
    Independent per-order locks serialize POST/GET/cancel and protection.
    """

    def __init__(self, *, settings, executor: L3Executor | None, client, store,
                 reader: L4Reader, control: ControlLog, alert, registry_hash: str,
                 clock_ms, poll_sleep_sec: float = 5.0):
        self.settings = settings
        self.executor = executor
        self.client = client
        self.store = store
        self.reader = reader
        self.control = control
        self.alert = alert
        self.registry_hash = registry_hash
        self.clock_ms = clock_ms
        self.poll_sleep_sec = max(0.01, float(poll_sleep_sec))
        self._lock = threading.RLock()
        self._locks: dict[str, Any] = {}
        self._halted_strategies: set[str] = set()
        self._rows: dict[str, dict[str, Any]] = {}
        self._dirty: dict[str, dict[str, Any]] = {}
        self._submitting: set[str] = set()
        self._workers: dict[str, threading.Thread] = {}
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None

    def _key_lock(self, key: str):
        with self._lock:
            return self._locks.setdefault(key, threading.RLock())

    def is_halted(self, key: str) -> bool:
        with self._lock:
            return key in self._halted_strategies

    def halted(self) -> list[str]:
        with self._lock:
            return sorted(self._halted_strategies)

    def _remember(self, sid: str, fields: dict[str, Any]) -> None:
        with self._lock:
            if sid in self._rows:
                self._rows[sid].update(fields)

    def _get_row(self, sid: str) -> dict[str, Any] | None:
        with self._lock:
            if sid in self._dirty and sid in self._rows:
                return dict(self._rows[sid])
        try:
            row = self.store.get_guard_order(sid)
        except Exception:
            with self._lock:
                if sid in self._rows:
                    return dict(self._rows[sid])
            raise
        if row is not None:
            with self._lock:
                self._rows[sid] = dict(row)
        return row

    def _store_upsert(self, row: dict[str, Any]) -> None:
        self.store.upsert_guard_order(row)

    def _store_update(self, signal_id: str, fields: dict[str, Any], *, symbol: str | None = None) -> None:
        # After an exchange POST, keep local evidence even during a DB outage.
        # Never use this best-effort path for initial admission.
        with self._lock:
            self._remember(signal_id, fields)
            pending = {**self._dirty.get(signal_id, {}), **fields}
        try:
            self.store.update_guard_order(signal_id, pending)
        except Exception as exc:
            with self._lock:
                self._dirty[signal_id] = pending
            self.control.report("L3", "limit_db_update", f"Limit state not persisted: {type(exc).__name__}",
                                symbol=symbol, event_id=signal_id)
        else:
            with self._lock:
                self._dirty.pop(signal_id, None)

    def _alert_guard(self, kind: str, row: dict[str, Any]) -> None:
        if self.alert is not None and hasattr(self.alert, "guard_event"):
            try:
                self.alert.guard_event(kind, row)
            except Exception as exc:
                log.error("V3_LIMIT_ALERT_FAILED kind=%s error=%s", kind, type(exc).__name__)

    def start(self) -> None:
        if self.executor is None or self._monitor_thread is not None:
            return
        self._monitor_thread = threading.Thread(target=self._monitor, name="v3-l3-limit-monitor", daemon=True)
        self._monitor_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=2)

    def _monitor(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self.control.report("L3", "limit_monitor", f"Limit monitor failure: {type(exc).__name__}")
            self._stop_event.wait(self.poll_sleep_sec)

    def poll_once(self) -> None:
        try:
            rows = self.store.load_active_guard_orders()
        except Exception as exc:
            self.control.report("L3", "limit_monitor_db", f"Limit monitor DB failure: {type(exc).__name__}")
            rows = []
        candidates = {str(r["signal_id"]): r for r in rows if r.get("guard_mode") == "M3"}
        with self._lock:
            for sid, row in self._rows.items():
                if row.get("order_status") in GUARD_ACTIVE_STATUSES or sid in self._dirty:
                    candidates[sid] = dict(row)
            for sid in candidates:
                worker = self._workers.get(sid)
                if sid in self._submitting or (worker is not None and worker.is_alive()):
                    continue
                worker = threading.Thread(target=self._poll_order, args=(sid,),
                                          name="v3-l3-limit-" + sid[-32:], daemon=True)
                self._workers[sid] = worker
                worker.start()
            for sid in list(self._workers):
                if not self._workers[sid].is_alive():
                    self._workers.pop(sid, None)
            # Terminal cache entries are retained only while writes are outstanding.
            for sid in list(self._rows):
                if (self._rows[sid].get("order_status") in M3_TERMINAL_STATES
                        and sid not in self._dirty and sid not in self._submitting
                        and sid not in self._workers):
                    self._rows.pop(sid, None)

    def _poll_order(self, sid: str) -> None:
        try:
            with self._key_lock(sid):
                with self._lock:
                    if sid in self._submitting:
                        return
                    dirty = dict(self._dirty.get(sid, {}))
                if dirty:
                    self._store_update(sid, dirty)
                row = self._get_row(sid)
                if row is None or row.get("order_status") in M3_TERMINAL_STATES:
                    return
                rec = self._reconcile_locked(sid)
                if rec.get("order_status") in M3_TERMINAL_STATES:
                    return
                latest = self._get_row(sid) or row
                expiry = int(latest.get("expire_time_ms") or 0)
                if (expiry and self.clock_ms() >= expiry) or latest.get("protection_status") == "FAILED":
                    self._cancel_locked(latest, target_terminal="EXPIRED" if expiry and self.clock_ms() >= expiry
                                        else "CANCELLED", reason="LIMIT_TTL_EXPIRED" if expiry and self.clock_ms() >= expiry
                                        else "LIMIT_PROTECTION_FAILED")
        except Exception as exc:
            self.control.report("L3", "limit_monitor_order", f"Limit reconciliation failure: {type(exc).__name__}",
                                event_id=sid)

    def _has_active_strategy_order(self, strategy_key: str, exclude_signal_id: str | None = None) -> bool:
        return any(
            str(r.get("strategy_key")) == strategy_key and str(r.get("signal_id")) != str(exclude_signal_id)
            for r in self.store.load_active_guard_orders()
        )

    def submit(self, sig: V3Signal, skey: str, init, feat) -> threading.Thread | None:
        # One admission lock per strategy; no database failure may reach the POST.
        with self._key_lock("strategy:" + skey):
            try:
                return self._submit_m3_limit(sig, skey, init, feat)
            except Exception as exc:
                self.control.report("L3", "limit_admission", f"Limit blocked before POST: {type(exc).__name__}",
                                    symbol=sig.symbol, event_id=sig.event_id)
                return None

    def _submit_m3_limit(self, sig: V3Signal, skey: str, init, feat) -> threading.Thread | None:
        if self._stop_event.is_set() or self.executor is None or self.is_halted(skey):
            return None
        assert init.limit_price is not None and init.expire_time_ms is not None
        if self.store.get_guard_order(sig.event_id) is not None:
            return None
        if self._has_active_strategy_order(skey, exclude_signal_id=sig.event_id):
            self._store_upsert({
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": GUARD17_VERSION,
                "registry_hash": self.registry_hash, "symbol": sig.symbol, "combo_id": int(sig.combo),
                "combo_name": sig.combo_name, "timeframe": sig.timeframe, "side": sig.side.upper(),
                "guard_mode": "M3", "execution_mode": "live", "signal_time": ms_to_dt(sig.close_time),
                "signal_close_ms": int(sig.close_time), "fomo_features": feat.to_dict(),
                "guard_decision": "SKIPPED_PENDING", "decision_reason": "SKIPPED_BY_PENDING_ORDER",
                "order_status": "CANCELLED", "fill_status": "UNFILLED", "protection_status": "NONE",
                "tp_pct": sig.tp_pct, "sl_pct": sig.sl_pct, "raw_state": {"signal": _sig_to_dict(sig)},
            })
            return None

        coid = guard_client_order_id(sig.event_id)
        existing = self.store.get_guard_order(sig.event_id) if hasattr(self.store, "get_guard_order") else None
        if existing is not None and existing.get("client_order_id") == coid:
            return None  # Idempotent duplicate signal guard

        qty = round(float(self.settings.notional_usdt) / float(init.limit_price), 4)
        if qty <= 0 or self.clock_ms() >= int(init.expire_time_ms):
            return None
        row = {
            "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": GUARD17_VERSION,
            "registry_hash": self.registry_hash, "symbol": sig.symbol, "combo_id": int(sig.combo),
            "combo_name": sig.combo_name, "timeframe": sig.timeframe, "side": sig.side.upper(),
            "guard_mode": "M3", "execution_mode": "live", "signal_time": ms_to_dt(sig.close_time),
            "signal_close_ms": int(sig.close_time), "fomo_features": feat.to_dict(),
            "guard_decision": "PENDING_LIMIT", "decision_reason": init.reason,
            "limit_price": float(init.limit_price), "invalidation_price": float(init.invalidation_price or 0.0),
            "expire_time": ms_to_dt(init.expire_time_ms), "expire_time_ms": int(init.expire_time_ms),
            "client_order_id": coid, "requested_qty": qty, "filled_qty": 0.0, "protected_qty": 0.0,
            "order_status": "CREATED", "fill_status": "UNFILLED", "protection_status": "NONE",
            "tp_pct": sig.tp_pct, "sl_pct": sig.sl_pct,
            "raw_state": {"signal": _sig_to_dict(sig), "features": feat.to_dict(), "fill_steps": 0},
        }
        # Atomic durable claim, never an overwrite of an existing signal.
        if self.store.claim_guard_order(row) != CLAIMED:
            return None
        with self._lock:
            self._rows[sig.event_id] = row
            self._submitting.add(sig.event_id)

        t = threading.Thread(
            target=self._execute_m3_submit_safe,
            args=(sig, skey, coid, qty, float(init.limit_price)),
            name=f"v3-guard-{sig.symbol}-{sig.combo_name}",
            daemon=True,
        )
        try:
            t.start()
        except Exception:
            with self._lock:
                self._submitting.discard(sig.event_id)
            raise
        return t

    def _execute_m3_submit_safe(self, sig: V3Signal, skey: str, coid: str, qty: float, limit_px: float) -> dict[str, Any]:
        with self._key_lock(sig.event_id):
            try:
                return self._execute_m3_submit_locked(sig, skey, coid, qty, limit_px)
            finally:
                with self._lock:
                    self._submitting.discard(sig.event_id)

    def _execute_m3_submit_locked(self, sig: V3Signal, skey: str, coid: str, qty: float, limit_px: float) -> dict[str, Any]:
        t_submit = int(self.clock_ms())
        try:
            # This write is deliberately strict, unlike post-fill bookkeeping.
            if not self.store.mark_guard_submitted(sig.event_id):
                return {"signal_id": sig.event_id, "order_status": "NOT_CLAIMED"}
        except Exception as exc:
            self.control.report("L3", "limit_submit_db", f"Limit blocked before POST: {type(exc).__name__}",
                                symbol=sig.symbol, event_id=sig.event_id)
            return {"signal_id": sig.event_id, "order_status": "CREATED"}
        self._remember(sig.event_id, {"order_status": "SUBMITTED"})
        row = self._get_row(sig.event_id) or {}
        expiry = int(row.get("expire_time_ms") or 0)
        if self._stop_event.is_set() or (expiry and self.clock_ms() >= expiry):
            self._store_update(sig.event_id, {"order_status": "EXPIRED"}, symbol=sig.symbol)
            return {"signal_id": sig.event_id, "order_status": "EXPIRED"}
        try:
            payload = self.client.place_limit_entry(
                sig.symbol, sig.side.upper(), qty, limit_px, self.settings.leverage, client_order_id=coid
            )
            order = extract_order(payload)
            ex_oid = order_id_of(order) or None
            self._store_update(
                sig.event_id,
                {"exchange_order_id": ex_oid, "order_status": "PENDING_LIMIT"},
                symbol=sig.symbol,
            )
            self._alert_guard("guard_limit_submitted", {
                "signal_id": sig.event_id, "symbol": sig.symbol, "combo": sig.combo_name,
                "side": sig.side, "guard_mode": "M3", "limit_price": limit_px,
                "reason": "M3_PULLBACK_LIMIT", "time_ms": t_submit,
            })
        except BingXApiError as exc:
            self._store_update(
                sig.event_id,
                {"order_status": "CANCELLED", "decision_reason": f"EXCHANGE_REJECTED_{exc.code}"},
                symbol=sig.symbol,
            )
            self.control.report("L3", "guard_limit_reject", f"BingX từ chối Limit: {exc.code} {exc.message}",
                                symbol=sig.symbol, event_id=sig.event_id, error_code=str(exc.code))
            return {"signal_id": sig.event_id, "status": "CANCELLED", "error": str(exc)}
        except Exception as exc:
            # NEVER treat timeout / network error as "not created" — require reconciliation by clientOrderId
            self._store_update(
                sig.event_id,
                {"order_status": "RECONCILIATION_REQUIRED", "decision_reason": f"POST_TIMEOUT:{clean_text(exc, 120)}"},
                symbol=sig.symbol,
            )
            self.control.report("L3", "guard_limit_timeout",
                                f"POST Limit mất phản hồi ({type(exc).__name__}); giữ clientOrderId={coid} để đối soát",
                                symbol=sig.symbol, event_id=sig.event_id, error_code="LIMIT_POST_UNKNOWN")

        return self.reconcile_order(sig.event_id, submit_ms=t_submit)

    def reconcile_order(self, signal_id: str, *, submit_ms: int | None = None) -> dict[str, Any]:
        """Reconcile M3 order with BingX, protect any new partial/full fill, handle cancel/timeout."""
        with self._key_lock(signal_id):
            return self._reconcile_locked(signal_id, submit_ms=submit_ms)

    def _reconcile_locked(self, signal_id: str, *, submit_ms: int | None = None) -> dict[str, Any]:
        row = self._get_row(signal_id)
        if row is None:
            return {"signal_id": signal_id, "status": "NOT_IN_STORE"}
        if row.get("order_status") in M3_TERMINAL_STATES:
            return {"signal_id": signal_id, "order_status": row["order_status"]}
        symbol = str(row["symbol"])
        coid = row.get("client_order_id")
        ex_oid = row.get("exchange_order_id")
        sig_dict = (row.get("raw_state") or {}).get("signal")
        if not sig_dict:
            return {"signal_id": signal_id, "status": "MISSING_SIGNAL_STATE"}
        sig = _dict_to_sig(sig_dict)
        skey = str(row["strategy_key"])

        ev = self.reader.confirm_order(symbol, order_id=ex_oid, client_order_id=coid)
        if ev.order_id and not ex_oid:
            self._store_update(signal_id, {"exchange_order_id": ev.order_id}, symbol=symbol)

        if ev.status == UNKNOWN:
            self._store_update(signal_id, {"order_status": "RECONCILIATION_REQUIRED"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "RECONCILIATION_REQUIRED"}

        if ev.status == "NOT_FOUND" and not ex_oid and row.get("order_status") in (
                "CREATED", "SUBMITTED", "RECONCILIATION_REQUIRED") and not row.get("filled_qty"):
            # BingX confirmed order does not exist (109421)
            self._store_update(signal_id, {"order_status": "CANCELLED", "decision_reason": "TIMEOUT_CONFIRMED_NOT_FOUND"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "CANCELLED"}

        if ev.status == "NOT_FOUND" or not ev.order_id:
            self._store_update(signal_id, {"order_status": "RECONCILIATION_REQUIRED"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "RECONCILIATION_REQUIRED"}

        # Check P0 filled quantity delta -> MUST protect immediately even on partial fill!
        filled_dec = Decimal(str(ev.executed_qty_raw or ev.executed_qty or "0"))
        prot_dec = Decimal(str(row.get("protected_qty") or "0"))
        raw_state = dict(row.get("raw_state") or {})
        # Track attempted/settled tranches separately from confirmed protected qty.
        handled_dec = Decimal(str(raw_state.get("handled_qty") or prot_dec))
        delta_dec = filled_dec - handled_dec
        fill_steps = int(raw_state.get("fill_steps") or 0)
        prot_status = str(row.get("protection_status") or "NONE")

        if delta_dec > Decimal("0") and (ev.avg_price <= 0 or self.executor is None):
            self._store_update(signal_id, {"order_status": "RECONCILIATION_REQUIRED",
                                          "filled_qty": float(filled_dec)}, symbol=symbol)
            self.control.report("L3", "limit_fill_evidence_missing",
                                "Positive fill without usable price/executor; protection not confirmed",
                                symbol=symbol, event_id=signal_id)
            return {"signal_id": signal_id, "order_status": "RECONCILIATION_REQUIRED"}
        if delta_dec > Decimal("0") and self.executor is not None:
            delta_str = _fmt_qty_dec(delta_dec)
            raw_entry = {"guard_limit": True, "confirm": ev.as_dict(), "strategy": sig.identity()}
            prot_res = self.executor.protect_limit_fill(
                sig,
                entry_order_id=ev.order_id or ex_oid,
                client_order_id_val=str(coid or guard_client_order_id(signal_id)),
                evidence=ev,
                raw_entry=raw_entry,
                delta_qty=delta_str,
                step_index=fill_steps,
            )
            fill_steps += 1
            raw_state["fill_steps"] = fill_steps
            raw_state["handled_qty"] = str(filled_dec)
            raw_state["last_protection_stage"] = str(prot_res.get("stage") or "")
            raw_state["force_close_confirmed"] = bool(
                ((prot_res.get("protection") or {}).get("force_close") or {}).get("confirmed")
            )
            sl_confirmed = ((prot_res.get("protection") or {}).get("sl") or {}).get("status") == "confirmed"
            if prot_res.get("stage") == "protected":
                prot_dec += delta_dec
                prot_status = "CONFIRMED" if prot_dec == filled_dec else "FAILED"
            elif sl_confirmed:
                prot_dec += delta_dec
                prot_status = "SL_ONLY_TP_MISSING" if prot_dec == filled_dec else "FAILED"
                with self._lock:
                    self._halted_strategies.add(skey)
            else:
                prot_status = "FAILED"
                with self._lock:
                    self._halted_strategies.add(skey)

            if sl_confirmed:
                self._store_update(
                    signal_id,
                    {
                        "filled_qty": float(filled_dec),
                        "protected_qty": float(prot_dec),
                        "actual_entry": float(ev.avg_price),
                        "protection_status": prot_status,
                        "execution_latency_ms": (int(self.clock_ms()) - submit_ms) if submit_ms else row.get("execution_latency_ms"),
                        "fill_status": "FILLED" if ev.status == FILLED else "PARTIAL",
                        "raw_state": raw_state,
                    },
                    symbol=symbol,
                )
                if ev.status != FILLED:
                    self._alert_guard("guard_partial_fill", {
                        "signal_id": signal_id, "symbol": symbol, "combo": sig.combo_name,
                        "side": sig.side, "guard_mode": "M3", "filled_qty": float(filled_dec),
                        "actual_entry": ev.avg_price, "reason": "PARTIAL_FILL_PROTECTED",
                    })
                if prot_status != "CONFIRMED":
                    self._alert_guard("guard_protection_error", {
                        "signal_id": signal_id, "symbol": symbol, "combo": sig.combo_name,
                        "side": sig.side, "guard_mode": "M3", "filled_qty": float(filled_dec),
                        "reason": f"TP_INCOMPLETE:{prot_res.get('stage')}",
                    })
            else:
                self._store_update(
                    signal_id,
                    {
                        "filled_qty": float(filled_dec),
                        "actual_entry": float(ev.avg_price),
                        "protection_status": "FAILED",
                        "fill_status": "FILLED" if ev.status == FILLED else "PARTIAL",
                        "raw_state": raw_state,
                    },
                    symbol=symbol,
                )
                self._alert_guard("guard_protection_error", {
                    "signal_id": signal_id, "symbol": symbol, "combo": sig.combo_name,
                    "side": sig.side, "guard_mode": "M3", "filled_qty": float(filled_dec),
                    "reason": f"PROTECTION_FAILED:{prot_res.get('stage')}",
                })

        if prot_status == "FAILED" and not raw_state.get("force_close_confirmed"):
            self._store_update(signal_id, {"order_status": "RECONCILIATION_REQUIRED"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "RECONCILIATION_REQUIRED",
                    "exchange_status": ev.status, "protection_status": prot_status}
        if ev.status == FILLED and filled_dec > 0:
            self._store_update(signal_id, {"order_status": "FILLED", "fill_status": "FILLED"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "FILLED", "filled_qty": float(filled_dec), "protection_status": prot_status}

        if ev.status in TERMINAL_UNFILLED:
            term = "EXPIRED" if ev.status == "EXPIRED" else "CANCELLED"
            self._store_update(
                signal_id,
                {"order_status": term, "fill_status": "PARTIAL_CLOSED" if filled_dec > 0 else "UNFILLED"},
                symbol=symbol,
            )
            return {"signal_id": signal_id, "order_status": term, "filled_qty": float(filled_dec)}

        new_status = "PARTIALLY_FILLED" if filled_dec > 0 else "PENDING_LIMIT"
        self._store_update(signal_id, {"order_status": new_status}, symbol=symbol)
        return {"signal_id": signal_id, "order_status": new_status, "filled_qty": float(filled_dec)}

    def _cancel_and_reconcile(self, row: dict[str, Any], *, target_terminal: str, reason: str) -> dict[str, Any]:
        """Cancel resting M3 limit order and ALWAYS query BingX to resolve any cancel/fill race."""
        sid = str(row["signal_id"])
        with self._key_lock(sid):
            latest = self._get_row(sid)
            if latest is None:
                return {"signal_id": sid, "order_status": "RECONCILIATION_REQUIRED"}
            if latest.get("order_status") in M3_TERMINAL_STATES:
                return {"signal_id": sid, "order_status": latest["order_status"]}
            return self._cancel_locked(latest, target_terminal=target_terminal, reason=reason)

    def _cancel_locked(self, row: dict[str, Any], *, target_terminal: str, reason: str) -> dict[str, Any]:
        sid = str(row["signal_id"])
        symbol = str(row["symbol"])
        ex_oid = row.get("exchange_order_id")
        coid = row.get("client_order_id")

        self._store_update(sid, {"order_status": "CANCEL_REQUESTED", "decision_reason": reason}, symbol=symbol)
        try:
            self.client.cancel_order(symbol, order_id=ex_oid, client_order_id=coid)
        except Exception as exc:
            # Cancel rejection/error often means the order already filled or raced — MUST reconcile!
            self.control.report("L3", "guard_limit_cancel",
                                f"Hủy Limit ({reason}) gặp phản hồi: {exc}; kiểm tra fill trước khi kết thúc",
                                symbol=symbol, event_id=sid)

        rec = self.reconcile_order(sid)
        latest = self._get_row(sid) or row
        if rec.get("order_status") in ("CANCELLED", "EXPIRED"):
            filled_qty = float(latest.get("filled_qty") or 0.0)
            self._store_update(
                sid,
                {
                    "order_status": target_terminal,
                    "decision_reason": reason,
                    "fill_status": "PARTIAL_CANCELLED" if filled_qty > 0 else "UNFILLED",
                },
                symbol=symbol,
            )
            self._alert_guard("guard_limit_terminal", {
                "signal_id": sid, "symbol": symbol, "combo": latest.get("combo_name"),
                "side": latest.get("side"), "guard_mode": "M3",
                "filled_qty": filled_qty if filled_qty > 0 else None,
                "reason": reason, "time_ms": self.clock_ms(),
            })
            return {"signal_id": sid, "order_status": target_terminal, "filled_qty": filled_qty}
        return rec

