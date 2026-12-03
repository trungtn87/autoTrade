"""Private, bounded reconciliation export. No trading or database writes."""
from __future__ import annotations

import os
import hmac
import re
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from threading import BoundedSemaphore

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, text

from autotrade_v3.live.strategy_registry import DEFAULT_REGISTRY, load_registry
from .data import database_url


router = APIRouter(prefix="/api/v3/reconcile")
_slots = BoundedSemaphore(1)
DEFAULT_SOURCE_ID = "nhanhoa-autotrade-v3"
# table: (source clock column, stable key, approved columns)
SOURCES = {
    "candles": ("close_time", "symbol", "symbol timeframe open_time open high low close volume close_time"),
    "strategy_signals": ("signal_time", "event_id", "event_id symbol combo side signal_time entry tp sl created_at"),
    "execution_guard_orders": ("updated_at", "signal_id", "id signal_id strategy_key strategy_version registry_hash symbol combo_id combo_name timeframe side guard_mode execution_mode signal_time signal_close_ms guard_decision decision_reason confirmation_time limit_price invalidation_price expire_time expire_time_ms exchange_order_id client_order_id requested_qty filled_qty protected_qty actual_entry order_status fill_status protection_status execution_latency_ms actual_trading_fee tp_pct sl_pct created_at updated_at"),
    "execution_orders": ("updated_at", "event_id", "id event_id client_order_id symbol combo side leverage requested_qty entry_order_id entry_status executed_qty avg_price filled_at exit_mode sl_order_id sl_price sl_qty sl_status tp_order_id tp_price tp_qty tp_status protection_status stage created_at updated_at"),
    "execution_results": ("recorded_at", "close_order_id", "execution_order_id event_id close_order_id close_type closed_qty close_price realized_pnl fee closed_at recorded_at"),
    "execution_finances": ("updated_at", "execution_order_id", "execution_order_id event_id margin leverage position_value open_fee close_fee funding gross_pnl net_pnl roi_pct closed_qty is_fully_closed updated_at"),
}

def _auth(authorization: str) -> str:
    token = os.getenv("RECONCILE_READ_TOKEN", "")
    source = os.getenv("RECONCILE_SOURCE_ID", "").strip() or DEFAULT_SOURCE_ID
    if len(token) < 32:
        raise HTTPException(503, "Reconciliation is not configured")
    if not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(401, "Unauthorized")
    return source

@lru_cache(maxsize=1)
def _engine():
    url = os.getenv("RECONCILE_DATABASE_URL", "").strip() or database_url()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("Reconciliation PostgreSQL is not configured")
    return create_engine(url, pool_size=1, max_overflow=0, pool_timeout=2,
                         pool_pre_ping=True, connect_args={"connect_timeout": 3,
                         "prepare_threshold": None,
                         "options": "-c statement_timeout=3000 -c default_transaction_read_only=on"})

def _build_identity() -> tuple[str | None, str]:
    # Build-injected metadata is preferred to hosting runtime metadata.
    # A missing or invalid SHA is unknown, not a verified revision.
    for name in ("RECONCILE_BUILD_SHA", "AUTOTRADE_IMAGE_REVISION",
                 "SOURCE_COMMIT", "GIT_COMMIT", "COOLIFY_COMMIT",
                 "GITHUB_SHA", "COMMIT_SHA", "RAILWAY_GIT_COMMIT_SHA",
                 "RENDER_GIT_COMMIT"):
        value = os.getenv(name, "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{40}", value):
            return value, name
    return None, "unavailable"

def _encode(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value

def _response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store, private", "X-Content-Type-Options": "nosniff"})

@router.get("/meta")
def meta(authorization: str = Header(default="")):
    source = _auth(authorization)
    try:
        registry = load_registry(os.getenv("V3_STRATEGY_REGISTRY", DEFAULT_REGISTRY).strip().upper())
    except ValueError:
        raise HTTPException(503, "Reconciliation registry unavailable") from None
    build_sha, build_sha_source = _build_identity()
    return _response({
        "schema": 1, "source_id": source, "sources": list(SOURCES),
        "source_clocks": {name: spec[0] for name, spec in SOURCES.items()},
        "provenance": "persisted_postgresql", "consistency": "bounded_keyset_not_point_in_time",
        "registry": {**registry.summary(), "evidence": "server_config"},
        "combo_specs": [
            {"symbol": c.symbol, "combo_id": c.combo_id, "name": c.combo_name or c.token,
             "token": c.token, "guard_mode": c.guard_mode, "window_bars": c.effective_window_bars,
             "tp_pct": c.tp_pct, "sl_pct": c.sl_pct, "exit_mode": c.exit_mode, "rr_ratio": c.rr_ratio}
            for c in registry.combos
        ],
        "build_sha": build_sha,
        "build_sha_source": build_sha_source,
        "db_connection_mode": "dedicated" if os.getenv("RECONCILE_DATABASE_URL", "").strip() else "shared_engine_credentials_read_only_transaction",
        "optional_evidence": {"exchange_fills": "not_exported", "position_history": "not_exported"},
        "server_time_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
    })

@router.get("/rows/{source}")
def rows(source: str, from_ms: int = Query(ge=0), to_ms: int = Query(gt=0),
         limit: int = Query(default=500, ge=1, le=1000),
         after_ms: int | None = Query(default=None, ge=0),
         after_key: str | None = Query(default=None, max_length=512),
         authorization: str = Header(default="")):
    source_id = _auth(authorization)
    if source not in SOURCES:
        raise HTTPException(404, "Unknown source")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if not from_ms < to_ms <= now_ms or to_ms - from_ms > 31 * 86400000:
        raise HTTPException(422, "Use a bounded UTC interval of at most 31 days")
    if (after_ms is None) != (after_key is None) or (
        after_ms is not None and not from_ms <= after_ms < to_ms
    ):
        raise HTTPException(422, "Invalid cursor")
    clock, key, fields = SOURCES[source]
    candle_source = source == "candles"
    stamp = clock if candle_source else f"floor(extract(epoch from {clock}) * 1000)::bigint"
    if candle_source:
        # Use the existing (symbol, timeframe, open_time) index.
        bounds = ("open_time >= :from_ms - 899999 AND open_time < :to_ms - 899999 "
                  "AND close_time = open_time + 899999")
    else:
        bounds = (f"{clock} >= to_timestamp(:from_ms / 1000.0) "
                  f"AND {clock} < to_timestamp(:to_ms / 1000.0)")

    # Constant identifiers only; values bound separately. Candle key is unique
    # for a closed M15 timestamp and symbol in the existing candle schema.
    key_expr = f"{key}::text COLLATE \"C\""
    extra = " AND timeframe = '15m' AND symbol IN ('BTC-USDT','ETH-USDT')" if candle_source else ""
    if after_ms is not None:
        extra += f" AND ({stamp}, {key_expr}) > (:after_ms, :after_key)"
    sql = (f"SELECT {', '.join(fields.split())}, {stamp} AS _cursor_ms, "
           f"{key_expr} AS _cursor_key FROM autotrade_v3.{source} "
           f"WHERE {bounds}{extra} "
           f"ORDER BY {stamp}, {key_expr} LIMIT :limit")
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Reconciliation busy", headers={"Retry-After": "2"})
    try:
        with _engine().connect() as conn:
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                found = [dict(row) for row in conn.execute(text(sql), {
                    "from_ms": from_ms, "to_ms": to_ms, "after_ms": after_ms,
                    "after_key": after_key, "limit": limit + 1,
                }).mappings()]
    except Exception:
        raise HTTPException(503, "Reconciliation source unavailable") from None
    finally:
        _slots.release()
    page = found[:limit]
    more = len(found) > limit
    cursor = {"after_ms": page[-1]["_cursor_ms"], "after_key": page[-1]["_cursor_key"]} if more else None
    data = [{k: _encode(v) for k, v in row.items() if not k.startswith("_cursor_")} for row in page]
    return _response({"schema": 1, "source_id": source_id, "source": source,
                      "from_ms": from_ms, "to_ms": to_ms, "rows": data,
                      "next_cursor": cursor, "has_more": more,
                      "clock": clock, "provenance": "persisted_postgresql",
                      "consistency": "bounded_keyset_not_point_in_time"})
