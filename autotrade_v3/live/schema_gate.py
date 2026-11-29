"""Read-only deployment schema gate for the approved V3 migrations.

Run with the actual Engine DATABASE_URL before replacing the old container:
    python -m autotrade_v3.live.schema_gate
Also enforced before the default Engine lifespan starts. Never applies DDL,
changes permissions or contacts BingX. Offline no-credential startup is separate.
"""
from __future__ import annotations

import os
import sys

import psycopg

# Required columns/types from the two approved V3 migrations. Extend alongside
# future migrations; extra columns are allowed for backwards compatibility.
REQUIRED: dict[str, dict[str, str]] = {
    "candles": {
        "symbol": "text",
        "timeframe": "text",
        "open_time": "bigint",
        "open": "double precision",
        "high": "double precision",
        "low": "double precision",
        "close": "double precision",
        "volume": "double precision",
        "close_time": "bigint",
        "created_at": "timestamp with time zone"
    },
    "strategy_signals": {
        "event_id": "text",
        "symbol": "text",
        "combo": "text",
        "side": "text",
        "signal_time": "timestamp with time zone",
        "entry": "numeric",
        "tp": "numeric",
        "sl": "numeric",
        "created_at": "timestamp with time zone"
    },
    "execution_orders": {
        "id": "bigint",
        "event_id": "text",
        "client_order_id": "text",
        "symbol": "text",
        "combo": "text",
        "side": "text",
        "leverage": "integer",
        "requested_qty": "numeric",
        "entry_order_id": "text",
        "entry_status": "text",
        "executed_qty": "numeric",
        "avg_price": "numeric",
        "filled_at": "timestamp with time zone",
        "exit_mode": "text",
        "sl_order_id": "text",
        "sl_price": "numeric",
        "sl_qty": "numeric",
        "sl_status": "text",
        "tp_order_id": "text",
        "tp_price": "numeric",
        "tp_qty": "numeric",
        "tp_status": "text",
        "trailing_order_id": "text",
        "trailing_activation_price": "numeric",
        "trailing_callback_rate": "numeric",
        "trailing_qty": "numeric",
        "trailing_status": "text",
        "protection_status": "text",
        "stage": "text",
        "error": "text",
        "raw_entry": "jsonb",
        "raw_protection": "jsonb",
        "l4_evidence": "jsonb",
        "created_at": "timestamp with time zone",
        "updated_at": "timestamp with time zone"
    },
    "execution_results": {
        "id": "bigint",
        "execution_order_id": "bigint",
        "event_id": "text",
        "close_order_id": "text",
        "close_type": "text",
        "closed_qty": "numeric",
        "close_price": "numeric",
        "realized_pnl": "numeric",
        "fee": "numeric",
        "closed_at": "timestamp with time zone",
        "raw": "jsonb",
        "recorded_at": "timestamp with time zone"
    },
    "execution_finances": {
        "id": "bigint",
        "execution_order_id": "bigint",
        "event_id": "text",
        "margin": "numeric",
        "leverage": "numeric",
        "position_value": "numeric",
        "open_fee": "numeric",
        "close_fee": "numeric",
        "funding": "numeric",
        "gross_pnl": "numeric",
        "net_pnl": "numeric",
        "roi_pct": "numeric",
        "closed_qty": "numeric",
        "is_fully_closed": "boolean",
        "raw": "jsonb",
        "updated_at": "timestamp with time zone"
    },
    "control_logs": {
        "id": "bigint",
        "created_at": "timestamp with time zone",
        "layer": "text",
        "symbol": "text",
        "event_id": "text",
        "order_id": "text",
        "step": "text",
        "error_code": "text",
        "message": "text",
        "details": "jsonb",
        "discord_status": "text"
    },
    "execution_guard_orders": {
        "id": "bigint",
        "signal_id": "text",
        "strategy_key": "text",
        "strategy_version": "text",
        "registry_hash": "text",
        "symbol": "text",
        "combo_id": "integer",
        "combo_name": "text",
        "timeframe": "text",
        "side": "text",
        "guard_mode": "text",
        "execution_mode": "text",
        "signal_time": "timestamp with time zone",
        "signal_close_ms": "bigint",
        "fomo_features": "jsonb",
        "guard_decision": "text",
        "decision_reason": "text",
        "confirmation_time": "timestamp with time zone",
        "limit_price": "numeric",
        "invalidation_price": "numeric",
        "expire_time": "timestamp with time zone",
        "expire_time_ms": "bigint",
        "exchange_order_id": "text",
        "client_order_id": "text",
        "requested_qty": "numeric",
        "filled_qty": "numeric",
        "protected_qty": "numeric",
        "actual_entry": "numeric",
        "order_status": "text",
        "fill_status": "text",
        "protection_status": "text",
        "execution_latency_ms": "integer",
        "actual_trading_fee": "numeric",
        "tp_pct": "numeric",
        "sl_pct": "numeric",
        "raw_state": "jsonb",
        "created_at": "timestamp with time zone",
        "updated_at": "timestamp with time zone"
    }
}
UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "candles": (("symbol", "timeframe", "open_time"),),
    "strategy_signals": (("event_id",),),
    "execution_orders": (("event_id",), ("client_order_id",)),
    "execution_results": (("close_order_id",),),
    "execution_finances": (("execution_order_id",),),
    "execution_guard_orders": (("signal_id",), ("client_order_id",)),
}


class SchemaGateError(RuntimeError):
    """Safe, credential-free startup failure."""


def validate_schema(database_url: str) -> None:
    """Fail closed if the actual Engine role cannot use the approved schema."""
    if not database_url.startswith(("postgres://", "postgresql://")):
        raise SchemaGateError("PostgreSQL DATABASE_URL required")
    try:
        with psycopg.connect(database_url, connect_timeout=10, prepare_threshold=None) as con:
            con.execute("SET TRANSACTION READ ONLY")
            con.execute("SET LOCAL statement_timeout = '5s'")
            con.execute("SET LOCAL lock_timeout = '5s'")
            rows = con.execute(
                """
                SELECT c.relname, c.oid, c.relrowsecurity,
                       row_security_active(c.oid),
                       has_schema_privilege(n.oid, 'USAGE'),
                       has_table_privilege(c.oid, 'SELECT'),
                       has_table_privilege(c.oid, 'INSERT'),
                       has_table_privilege(c.oid, 'UPDATE'),
                       has_table_privilege(c.oid, 'DELETE')
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='autotrade_v3' AND c.relkind IN ('r','p')
                """
            ).fetchall()
            relations = {row[0]: row for row in rows}
            for table, required in REQUIRED.items():
                row = relations.get(table)
                if row is None:
                    raise SchemaGateError(f"missing table autotrade_v3.{table}")
                if not row[2] or row[3]:
                    raise SchemaGateError(f"RLS incompatible with Engine role: {table}")
                if not all(row[4:8]) or (table == "candles" and not row[8]):
                    raise SchemaGateError(f"Engine role lacks required privileges: {table}")
                oid = row[1]
                columns = dict(con.execute(
                    "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
                    "WHERE attrelid=%s AND attnum>0 AND NOT attisdropped", (oid,)
                ).fetchall())
                for column, expected in required.items():
                    if columns.get(column) != expected:
                        raise SchemaGateError(f"missing/incompatible column {table}.{column}")
                keys = con.execute(
                    """
                    SELECT ARRAY(SELECT a.attname::text
                        FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                        JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
                        WHERE k.ord<=i.indnkeyatts ORDER BY k.ord)
                    FROM pg_index i WHERE i.indrelid=%s AND i.indisunique
                        AND i.indisvalid AND i.indisready AND i.indpred IS NULL
                        AND i.indexprs IS NULL
                    """, (oid,)
                ).fetchall()
                available = {tuple(k[0]) for k in keys}
                for key in UNIQUE_KEYS.get(table, ()):
                    if key not in available:
                        raise SchemaGateError(f"missing unique key {table}({','.join(key)})")
                if "id" in required:
                    seq = con.execute(
                        "SELECT pg_get_serial_sequence(%s, 'id')",
                        (f"autotrade_v3.{table}",)
                    ).fetchone()
                    if seq is None or not seq[0]:
                        raise SchemaGateError(f"missing identity sequence: {table}")
                    allowed = con.execute(
                        "SELECT has_sequence_privilege(%s, 'USAGE')", (seq[0],)
                    ).fetchone()
                    if not allowed or not allowed[0]:
                        raise SchemaGateError(f"Engine role lacks identity sequence access: {table}")
    except SchemaGateError:
        raise
    except Exception as exc:
        # Never include a DSN, server error text or chained exception in public logs.
        raise SchemaGateError(f"database preflight failed ({type(exc).__name__})") from None


def check_startup_schema(database_url: str, execution_enabled: bool) -> None:
    if not database_url and not execution_enabled:
        return  # offline smoke / no exchange credentials
    validate_schema(database_url)


def main() -> int:
    try:
        validate_schema(os.getenv("DATABASE_URL", ""))
    except SchemaGateError as exc:
        print(f"V3_SCHEMA_GATE BLOCKED: {exc}", file=sys.stderr)
        return 1
    print("V3_SCHEMA_GATE PASS: approved V3 tables and Engine role")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
