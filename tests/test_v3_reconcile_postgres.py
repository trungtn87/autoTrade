"""Opt-in integration against a disposable local PostgreSQL database."""
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from autotrade_v3.dashboard import reconcile_data as api


@pytest.fixture
def postgres(monkeypatch):
    url = os.getenv("AUTOTRADE_RECONCILE_TEST_ADMIN_URL")
    if not url:
        pytest.skip("Requires a disposable loopback PostgreSQL database")
    target = urlsplit(url)
    assert target.hostname in {"localhost", "127.0.0.1"} and target.path.startswith("/reconcile_test_")
    engine = create_engine(url)
    reader_name = f"reconcile_reader_{uuid4().hex[:12]}"
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        assert conn.scalar(text("SELECT to_regnamespace('autotrade_v3') IS NULL"))
        for migration in ("20261114000000_v3_five_layer_tables.sql", "20261129000000_v3_execution_guard.sql"):
            conn.exec_driver_sql((Path("supabase/migrations") / migration).read_text(encoding="utf-8"))
        conn.exec_driver_sql(f"CREATE ROLE {reader_name} LOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA autotrade_v3 TO {reader_name}")
        for table in api.SOURCES:
            conn.exec_driver_sql(f"GRANT SELECT ON autotrade_v3.{table} TO {reader_name}")
            conn.exec_driver_sql(
                f"CREATE POLICY fixture_read ON autotrade_v3.{table} FOR SELECT TO {reader_name} USING (true)"
            )
        conn.exec_driver_sql("""
          INSERT INTO autotrade_v3.candles
            (symbol, timeframe, open_time, open, high, low, close, volume, close_time)
          SELECT symbol, '15m', ts, 100, 101, 99, 100, 1, ts + 899999
          FROM unnest(ARRAY['BTC-USDT','ETH-USDT']) AS symbol
          CROSS JOIN generate_series(1770000300000, 1788144300000, 900000) AS ts
        """)
        conn.exec_driver_sql("ANALYZE autotrade_v3.candles")
    reader_url = make_url(url).set(username=reader_name, password=None)
    monkeypatch.setenv("RECONCILE_DATABASE_URL", reader_url.render_as_string(hide_password=False))
    api._engine.cache_clear()
    reader = api._engine()
    monkeypatch.setenv("RECONCILE_READ_TOKEN", "r" * 32)
    monkeypatch.setenv("RECONCILE_SOURCE_ID", "pg-fixture")
    try:
        yield reader, reader_name
    finally:
        reader.dispose()
        api._engine.cache_clear()
        engine.dispose()


def test_postgres_rls_and_all_sources(postgres):
    engine, reader_name = postgres
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT current_user")) == reader_name
        assert conn.scalar(text("SHOW transaction_read_only")) == "on"
        for source in api.SOURCES:
            table = f"autotrade_v3.{source}"
            assert conn.scalar(text("SELECT row_security_active(:t)"), {"t": table})
            assert conn.scalar(text("SELECT has_table_privilege(:t, 'SELECT')"), {"t": table})
            assert not conn.scalar(text("SELECT has_table_privilege(:t, 'INSERT, UPDATE, DELETE')"), {"t": table})
        plan = "\n".join(conn.scalars(text("""
            EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM autotrade_v3.candles
            WHERE timeframe='15m' AND symbol IN ('BTC-USDT','ETH-USDT')
              AND open_time BETWEEN 1770000300000 AND 1770086700000
            ORDER BY close_time, symbol COLLATE "C" LIMIT 101
        """)))
        assert "Index" in plan
        print(plan)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app, headers={"Authorization": "Bearer " + "r" * 32})
    assert client.get("/api/v3/reconcile/meta").json()["registry"]["count"] == 49
    start, end = 1770000300000, 1770086700000
    for source in api.SOURCES:
        params = {"from_ms": start, "to_ms": end, "limit": 35}
        before = perf_counter()
        response = client.get(f"/api/v3/reconcile/rows/{source}", params=params)
        print(source, round((perf_counter() - before) * 1000, 1), "ms")
        assert response.status_code == 200
        first = response.json()
        if source == "candles":
            assert len(first["rows"]) == 35
            seen = {(row["symbol"], row["open_time"]) for row in first["rows"]}
            while first["has_more"]:
                first = client.get(f"/api/v3/reconcile/rows/{source}",
                                   params={**params, **first["next_cursor"]}).json()
                keys = {(row["symbol"], row["open_time"]) for row in first["rows"]}
                assert not keys & seen
                seen |= keys
            assert len(seen) == 192
