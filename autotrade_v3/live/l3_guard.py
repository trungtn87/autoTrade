"""Persistent LIVE Execution Guard 15m (GUARD17) engine sitting between L2 and L3.

Responsibilities:
- Consumes raw V3Signal from L2Strategy without modifying L2 signal rules.
- Computes closed-bar M15 FOMO features and initial decisions via ``autotrade_v3.execution_guard``.
- Supports ``off`` (M0 passthrough), ``shadow`` (log guard telemetry while trading M0),
  and ``live`` (M1 veto, M2 persistent 15m confirm, M3 persistent Limit state machine).
- Enforces P0 position protection immediately on any partial or full Limit fill,
  idempotent clientOrderId, timeout/cancel reconciliation, INV_A invalidation,
  absolute TTL expiry, restart recovery, and global/per-strategy rollback.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

import pandas as pd

from autotrade_v3.execution_guard import (
    FROZEN_GUARD_PARAMS,
    GUARD17_VERSION,
    GuardMode,
    canonical_strategy_key,
    check_m3_inv_a_bar,
    compute_guard17_registry_hash,
    compute_m15_indicators_df,
    evaluate_fomo_features,
    evaluate_initial_guard,
    evaluate_m2_confirmation,
    get_guard_mode,
    parse_strategy_overrides,
)
from autotrade_v3.execution_guard.registry import build_guard17_entries

from .l4_control import ACTIVE, FILLED, TERMINAL_UNFILLED, UNKNOWN, ControlLog, L4Reader, OrderEvidence, extract_order, order_id_of
from .l3_execution import L3Executor, V3Signal
from .sanitize import clean_text
from .store import ms_to_dt
from .transport import BingXApiError

log = logging.getLogger("autotrade_v3.l3_guard")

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
        raw_mode = str(getattr(settings, "execution_guard_mode", "shadow") or "shadow").strip().lower()
        self.execution_mode: str = raw_mode if raw_mode in ("off", "shadow", "live") else "shadow"
        self.overrides: dict[str, GuardMode] = parse_strategy_overrides(
            getattr(settings, "execution_guard_strategy_override", "")
        )
        self.registry_hash: str = self._compute_reg_hash()
        self._lock = threading.RLock()
        self._halted_strategies: set[str] = set()
        self._latest_candles: dict[str, pd.DataFrame] = {}
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None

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
            self.control.report("L3_GUARD", "db_upsert", f"Không lưu được execution_guard_orders: {exc}",
                                symbol=row.get("symbol"), event_id=row.get("signal_id"))

    def _store_update(self, signal_id: str, fields: dict[str, Any], *, symbol: str | None = None) -> None:
        try:
            self.store.update_guard_order(signal_id, fields)
        except Exception as exc:
            self.control.report("L3_GUARD", "db_update", f"Không cập nhật được execution_guard_orders: {exc}",
                                symbol=symbol, event_id=signal_id)

    def _alert_guard(self, kind: str, row: dict[str, Any]) -> None:
        if self.alert is not None and hasattr(self.alert, "guard_event"):
            try:
                self.alert.guard_event(kind, row)
            except Exception as exc:
                log.error("V3_GUARD_ALERT_FAILED kind=%s error=%s", kind, type(exc).__name__)

    def submit(self, sig: V3Signal, candles_df: pd.DataFrame | None = None):
        """Entry point wired cleanly as L2Strategy's executor target."""
        if self.executor is None:
            return None
        if candles_df is not None:
            self.update_candles(sig.symbol, candles_df)

        skey = canonical_strategy_key(sig.symbol, sig.combo)
        eff_mode = self.effective_mode_for(sig.symbol, sig.combo)

        if eff_mode == "M0" or self.execution_mode == "off" or not self.enabled:
            return self.executor.submit(sig)

        with self._lock:
            if skey in self._halted_strategies:
                self.control.report("L3_GUARD", "strategy_halted",
                                    f"Bỏ qua tín hiệu mới cho {skey}: chiến lược đang tạm khóa vì lỗi bảo vệ trước đó",
                                    symbol=sig.symbol, event_id=sig.event_id, error_code="GUARD_STRATEGY_HALTED")
                return None

        c_df = candles_df if candles_df is not None else self._get_candles(sig.symbol)
        if c_df is None or c_df.empty:
            self.control.report("L3_GUARD", "missing_candles",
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
                "strategy_version": GUARD17_VERSION,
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
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": GUARD17_VERSION,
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
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": GUARD17_VERSION,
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
                "signal_id": sig.event_id, "strategy_key": skey, "strategy_version": GUARD17_VERSION,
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

    def _has_active_strategy_order(self, strategy_key: str, exclude_signal_id: str | None = None) -> bool:
        try:
            for r in self.store.load_active_guard_orders():
                if str(r.get("strategy_key")) == strategy_key and str(r.get("signal_id")) != str(exclude_signal_id):
                    return True
        except Exception:
            pass
        return False

    def _submit_m3_limit(self, sig: V3Signal, skey: str, init, feat) -> threading.Thread | None:
        assert init.limit_price is not None and init.expire_time_ms is not None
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
        self._store_upsert({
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
        })

        t = threading.Thread(
            target=self._execute_m3_submit_safe,
            args=(sig, skey, coid, qty, float(init.limit_price)),
            name=f"v3-guard-{sig.symbol}-{sig.combo_name}",
            daemon=True,
        )
        t.start()
        return t

    def _execute_m3_submit_safe(self, sig: V3Signal, skey: str, coid: str, qty: float, limit_px: float) -> dict[str, Any]:
        t_submit = int(self.clock_ms())
        try:
            self._store_update(sig.event_id, {"order_status": "SUBMITTED"}, symbol=sig.symbol)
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
            self.control.report("L3_GUARD", "limit_reject", f"BingX từ chối Limit: {exc.code} {exc.message}",
                                symbol=sig.symbol, event_id=sig.event_id, error_code=str(exc.code))
            return {"signal_id": sig.event_id, "status": "CANCELLED", "error": str(exc)}
        except Exception as exc:
            # NEVER treat timeout / network error as "not created" — require reconciliation by clientOrderId
            self._store_update(
                sig.event_id,
                {"order_status": "RECONCILIATION_REQUIRED", "decision_reason": f"POST_TIMEOUT:{clean_text(exc, 120)}"},
                symbol=sig.symbol,
            )
            self.control.report("L3_GUARD", "limit_timeout",
                                f"POST Limit mất phản hồi ({type(exc).__name__}); giữ clientOrderId={coid} để đối soát",
                                symbol=sig.symbol, event_id=sig.event_id, error_code="LIMIT_POST_UNKNOWN")

        return self.reconcile_order(sig.event_id, submit_ms=t_submit)

    def reconcile_order(self, signal_id: str, *, submit_ms: int | None = None) -> dict[str, Any]:
        """Reconcile M3 order with BingX, protect any new partial/full fill, handle cancel/timeout."""
        row = self.store.get_guard_order(signal_id)
        if row is None:
            return {"signal_id": signal_id, "status": "NOT_IN_STORE"}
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

        if ev.status == "NOT_FOUND" and row.get("order_status") == "RECONCILIATION_REQUIRED":
            # BingX confirmed order does not exist (109421)
            self._store_update(signal_id, {"order_status": "CANCELLED", "decision_reason": "TIMEOUT_CONFIRMED_NOT_FOUND"}, symbol=symbol)
            return {"signal_id": signal_id, "order_status": "CANCELLED"}

        # Check P0 filled quantity delta -> MUST protect immediately even on partial fill!
        filled_dec = Decimal(str(ev.executed_qty_raw or ev.executed_qty or "0"))
        prot_dec = Decimal(str(row.get("protected_qty") or "0"))
        delta_dec = filled_dec - prot_dec

        raw_state = dict(row.get("raw_state") or {})
        fill_steps = int(raw_state.get("fill_steps") or 0)
        prot_status = str(row.get("protection_status") or "NONE")

        if delta_dec > Decimal("0") and ev.avg_price > 0 and self.executor is not None:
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
            sl_confirmed = ((prot_res.get("protection") or {}).get("sl") or {}).get("status") == "confirmed"
            if prot_res.get("stage") == "protected":
                prot_dec = filled_dec
                prot_status = "CONFIRMED"
            elif sl_confirmed:
                prot_dec = filled_dec
                prot_status = "SL_ONLY_TP_MISSING"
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
        symbol = str(row["symbol"])
        ex_oid = row.get("exchange_order_id")
        coid = row.get("client_order_id")

        self._store_update(sid, {"order_status": "CANCEL_REQUESTED", "decision_reason": reason}, symbol=symbol)
        try:
            self.client.cancel_order(symbol, order_id=ex_oid, client_order_id=coid)
        except Exception as exc:
            # Cancel rejection/error often means the order already filled or raced — MUST reconcile!
            self.control.report("L3_GUARD", "limit_cancel",
                                f"Hủy Limit ({reason}) gặp phản hồi: {exc}; kiểm tra fill trước khi kết thúc",
                                symbol=symbol, event_id=sid)

        rec = self.reconcile_order(sid)
        latest = self.store.get_guard_order(sid) or row
        if rec.get("order_status") != "FILLED":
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
                with self._lock:
                    halted = str(row["strategy_key"]) in self._halted_strategies
                if not self.enabled or self.execution_mode == "off" or halted:
                    self._store_update(sid, {"order_status": "CANCELLED", "decision_reason": "M2_BLOCKED_AT_CONFIRM"}, symbol=sym)
                    continue
                self._store_update(sid, {
                    "order_status": "FILLED",
                    "guard_decision": "COOLDOWN_CONFIRMED",
                    "decision_reason": m2.reason if eff_now != "M0" else "M2_CONFIRMED_PASSTHROUGH",
                    "confirmation_time": ms_to_dt(m2.confirm_bar_close_ms),
                    "fill_status": "DELEGATED_L3",
                    "protection_status": "DELEGATED_L3",
                }, symbol=sym)
                if self.executor is not None:
                    self.executor.submit(sig)
                continue

            if gmode == "M3" and status in ("PENDING_LIMIT", "PARTIALLY_FILLED", "RECONCILIATION_REQUIRED"):
                rec = self.reconcile_order(sid)
                if rec.get("order_status") in M3_TERMINAL_STATES:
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
            self.control.report("L3_GUARD", "recover_load", f"Không tải được active guard orders khi khởi động: {exc}")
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
                if rec.get("order_status") not in M3_TERMINAL_STATES and exp_ms and cur_ms >= exp_ms:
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
        return {
            "version": GUARD17_VERSION,
            "enabled": self.enabled,
            "execution_mode": self.execution_mode,
            "registry_hash": self.registry_hash,
            "overrides": dict(self.overrides),
            "halted_strategies": sorted(self._halted_strategies),
            "counts": counts,
        }
