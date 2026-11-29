"""Isolated real PostgreSQL check for the V3 migration and V3 PostgresStore.

Requires dev-only `pip install pgserver`. No application DATABASE_URL, exchange
client, credentials or production data are used.
"""
from pathlib import Path
import sys
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory

import pandas as pd
import pgserver
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from autotrade_v3.live.store import CLAIMED, EXISTS, CandleStore, PostgresStore

MIGRATION = (ROOT / "supabase/migrations/20261114000000_v3_five_layer_tables.sql").read_text()
MIGRATION_GUARD = (ROOT / "supabase/migrations/20261129000000_v3_execution_guard.sql").read_text()
TABLES = {
    "candles",
    "strategy_signals",
    "execution_orders",
    "execution_results",
    "execution_finances",
    "control_logs",
    "execution_guard_orders",
}

with TemporaryDirectory(prefix="v3-pg-") as tmp:
    server = pgserver.get_server(Path(tmp) / "pgdata", cleanup_mode="delete")
    uri = server.get_uri()
    try:
        with psycopg.connect(uri, autocommit=True) as con:
            # Simulate the legacy tables that must stay untouched.
            con.execute("create table public.candles(symbol text, timeframe text, open_time bigint, open double precision,"
                        " high double precision, low double precision, close double precision, volume double precision,"
                        " close_time bigint, primary key(symbol,timeframe,open_time))")
            con.execute("insert into public.candles values ('BTC-USDT','15m',1000,1,2,0.5,1.5,10,1999),"
                        "('ETH-USDT','15m',1000,1,2,0.5,1.5,10,1999)")
            con.execute("create table public.system_events(id serial primary key, payload text)")
            con.execute("insert into public.system_events(payload) values ('keep me')")
            con.execute("create schema autotrade_analytics")
            con.execute("create table autotrade_analytics.bingx_orders(order_id varchar(90) primary key, symbol text,"
                        " side text, position_side text, type text, status text, avg_price float, filled_qty float,"
                        " updated_ms bigint, raw json)")
            con.execute("create table autotrade_analytics.bingx_fills(trade_id varchar(90), order_id varchar(90),"
                        " symbol text, qty float, price float, realized_pnl float, fee float, timestamp_ms bigint,"
                        " primary key(trade_id, symbol))")
            # Gate must fail before migration, and must not create any table.
            from autotrade_v3.live.schema_gate import (
                SchemaGateError, check_startup_schema, validate_schema,
            )

            check_startup_schema("", False)  # offline smoke is preserved
            try:
                check_startup_schema("", True)
            except SchemaGateError:
                pass
            else:
                raise AssertionError("trading credentials must require PostgreSQL")
            con.execute(MIGRATION)
            try:
                validate_schema(uri)
            except SchemaGateError as exc:
                assert "missing table autotrade_v3.execution_guard_orders" in str(exc), str(exc)
            else:
                raise AssertionError("schema gate allowed missing Guard migration")
            assert con.execute("select to_regclass('autotrade_v3.execution_guard_orders')").fetchone()[0] is None
            for _ in range(2):   # idempotent: second run is a no-op
                con.execute(MIGRATION)
                con.execute(MIGRATION_GUARD)
            got = {r[0] for r in con.execute(
                "select table_name from information_schema.tables where table_schema='autotrade_v3'").fetchall()}
            assert got == TABLES, got
            validate_schema(uri)
            check_startup_schema(uri, True)
            print("PASS: V3 schema gate blocks missing migration and passes approved schema")
            assert con.execute("select count(*) from autotrade_v3.candles").fetchone()[0] == 2
            assert con.execute("select payload from public.system_events").fetchone()[0] == "keep me"
            assert con.execute("select count(*) from public.candles").fetchone()[0] == 2
            cols = [r[0] for r in con.execute(
                "select column_name from information_schema.columns where table_schema='autotrade_v3'"
                " and table_name='strategy_signals' order by ordinal_position").fetchall()]
            assert cols == ["event_id", "symbol", "combo", "side", "signal_time", "entry", "tp", "sl", "created_at"], cols
            assert "DROP " not in MIGRATION.upper() and "ALTER TABLE PUBLIC" not in MIGRATION.upper()

        store = PostgresStore(uri)
        now = datetime.now(timezone.utc)
        store.insert_signal({"event_id": "E1", "symbol": "BTC-USDT", "combo": "C1", "side": "BUY", "signal_time": now,
                             "entry": 100000.0, "tp": 102000.0, "sl": 99200.0})
        store.insert_signal({"event_id": "E1", "symbol": "BTC-USDT", "combo": "C1", "side": "BUY", "signal_time": now,
                             "entry": 1.0, "tp": 2.0, "sl": 0.5})   # duplicate ignored, original kept
        row = {"event_id": "E1", "client_order_id": "v3e-abc", "symbol": "BTC-USDT", "combo": "C1", "side": "BUY",
               "leverage": 50, "requested_qty": 0.001}
        assert store.claim_execution(row) == CLAIMED
        assert store.claim_execution(row) == EXISTS
        assert store.claim_execution({**row, "event_id": "E2"}) == EXISTS   # same clientOrderId
        store.update_execution("E1", {"stage": "protected", "entry_order_id": "111", "entry_status": "FILLED",
                                      "executed_qty": "0.001", "avg_price": 100000.0, "filled_at": now,
                                      "sl_order_id": "222", "tp_order_id": "333", "trailing_order_id": "444",
                                      "raw_entry": {"post": {"apiKey": "secret"}}, "raw_protection": {"sl": {}},
                                      "error": None, "not_a_column": 1})
        store.append_evidence("E1", {"mechanism": 1, "signature": "zzz"})
        store.append_evidence("E1", {"mechanism": 2})
        log_id = store.insert_control_log({"layer": "L3", "step": "sl_place", "message": "x https://discord.com/api/webhooks/1/2",
                                           "details": {"token": "t"}, "event_id": "E1"})
        store.set_discord_status(log_id, "sent")
        execs = store.executions_for_sync(now - timedelta(days=7))
        assert len(execs) == 1 and execs[0]["entry_order_id"] == "111"
        from autotrade_v3.live.l4_control import ControlLog, project_results

        class History:   # BingX order-history GET (MOCK); V3 never reads the V2 archive
            def get_order_history(self, symbol, start_ms, end_ms, required_ids=None):
                return [{"orderId": "111", "symbol": symbol, "status": "FILLED", "commission": "-0.05"},
                        {"orderId": "333", "symbol": symbol, "status": "FILLED", "executedQty": "0.0005",
                         "avgPrice": "102000", "updateTime": 1763000000000, "profit": "1", "commission": "-0.03"}]
        client = History()
        counts = project_results(store, ControlLog(store), client)
        assert counts == {"executions": 1, "results": 1, "finances": 1}, counts
        project_results(store, ControlLog(store), client)   # upserts are idempotent
        with psycopg.connect(uri) as con:
            ex = con.execute("select stage, l4_evidence, raw_entry::text from autotrade_v3.execution_orders").fetchone()
            assert ex[0] == "protected" and len(ex[1]) == 2 and "secret" not in ex[2] and "zzz" not in str(ex[1])
            cl = con.execute("select discord_status, message, details::text from autotrade_v3.control_logs").fetchone()
            assert cl[0] == "sent" and "webhooks/1" not in cl[1] and '"t"' not in cl[2]
            assert con.execute("select count(*) from autotrade_v3.execution_results").fetchone()[0] == 1
            fin = con.execute("select leverage, gross_pnl, is_fully_closed from autotrade_v3.execution_finances").fetchone()
            assert float(fin[0]) == 50 and float(fin[1]) == 1.0 and fin[2] is False
            assert con.execute("select entry from autotrade_v3.strategy_signals").fetchone()[0] == 100000

        cs = CandleStore(uri)
        assert cs.table == "autotrade_v3.candles"
        frame = pd.DataFrame([{"open_time": 2000 + i, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 3,
                               "close_time": 2999 + i} for i in range(5)])
        cs.upsert("BTC-USDT", "15m", frame)
        cs.trim("BTC-USDT", "15m", 3)
        assert cs.stats("BTC-USDT", "15m")["count"] == 3
        assert list(cs.load("BTC-USDT", "15m")["open_time"]) == [2002, 2003, 2004]

        # Guard table check (additive, idempotent)
        store.upsert_guard_order({
            "signal_id": "SIG_G1",
            "strategy_key": "BTC-USDT/101",
            "strategy_version": "PLUS43_GUARD17_V1",
            "registry_hash": "hash123",
            "symbol": "BTC-USDT",
            "combo_id": 101,
            "combo_name": "C11",
            "timeframe": "1h",
            "side": "BUY",
            "guard_mode": "M3",
            "execution_mode": "live",
            "signal_time": now,
            "signal_close_ms": 1763000000000,
            "fomo_features": {"range_atr": 3.0},
            "guard_decision": "PENDING_LIMIT",
            "decision_reason": "M3_PULLBACK_LIMIT",
            "limit_price": 99500.0,
            "invalidation_price": 99000.0,
            "expire_time": now + timedelta(minutes=30),
            "expire_time_ms": 1763001800000,
            "client_order_id": "v3g-sig1",
            "requested_qty": 0.001,
            "filled_qty": 0.0,
            "protected_qty": 0.0,
            "order_status": "PENDING_LIMIT",
            "fill_status": "UNFILLED",
            "protection_status": "NONE",
            "tp_pct": 0.018,
            "sl_pct": 0.009,
            "raw_state": {"signal": {"event_id": "SIG_G1"}},
        })
        assert len(store.load_active_guard_orders()) == 1
        store.update_guard_order("SIG_G1", {"order_status": "FILLED", "filled_qty": 0.001, "protected_qty": 0.001, "fill_status": "FILLED", "protection_status": "CONFIRMED"})
        assert len(store.load_active_guard_orders()) == 0
        # A new Limit intent is a durable insert-only claim, not an upsert.
        with psycopg.connect(uri) as con:
            from psycopg.rows import dict_row
            with con.cursor(row_factory=dict_row) as cur:
                cur.execute("select * from autotrade_v3.execution_guard_orders where signal_id='SIG_G1'")
                claim_row = cur.fetchone()
        assert claim_row is not None
        claim_row.update(signal_id="SIG_G2", client_order_id="v3g-sig2", order_status="CREATED")
        assert store.claim_guard_order(claim_row) == CLAIMED
        assert store.claim_guard_order(claim_row) == EXISTS
        assert store.mark_guard_submitted("SIG_G2") is True
        assert store.mark_guard_submitted("SIG_G2") is False
        assert store.get_guard_order("SIG_G2")["order_status"] == "SUBMITTED"
        store.update_guard_order("SIG_G2", {"order_status": "CANCELLED"})
        assert len(store.load_active_guard_orders()) == 0
        # Exercise the real Guard recovery error path against real PostgreSQL.
        # Inject only the load failure; ControlLog and its database write are real.
        from types import SimpleNamespace
        from unittest.mock import patch
        from autotrade_v3.live.l3_guard import ExecutionGuardLive
        from autotrade_v3.live.l4_control import L4Reader

        control = ControlLog(store)
        guard = ExecutionGuardLive(
            settings=SimpleNamespace(execution_guard_mode="shadow"),
            registry=None, executor=None, client=None, store=store,
            reader=L4Reader(None, store, control), control=control,
        )
        assert guard.recover_pending() == []
        with patch.object(store, "load_active_guard_orders", side_effect=RuntimeError("guard recovery test")):
            assert guard.recover_pending() == []
        assert control.db_failures == 0
        assert control.recent[-1]["id"] is not None
        with psycopg.connect(uri) as con:
            record = con.execute(
                "select layer, step, message from autotrade_v3.control_logs where id=%s",
                (control.recent[-1]["id"],),
            ).fetchone()
            assert record is not None and record[:2] == ("L3", "guard_recover_load")
            assert "guard recovery test" in record[2]
        print("PASS: Guard recovery error persists as L3 in real PostgreSQL")

        print("PASS: V3 migration (7 tables, idempotent, legacy untouched) + PostgresStore on isolated PostgreSQL",
              "")
    finally:
        server.cleanup()
