"""Offline contract tests: no production DB or exchange calls."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from autotrade_v3.dashboard import reconcile_data as api

def test_auth_and_source_validation(monkeypatch):
    monkeypatch.setenv("RECONCILE_READ_TOKEN", "x" * 32)
    monkeypatch.setenv("RECONCILE_SOURCE_ID", "test")
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.get("/api/v3/reconcile/meta").status_code == 401
    headers = {"Authorization": "Bearer " + "x" * 32}
    assert client.get("/api/v3/reconcile/meta", headers=headers).json()["source_id"] == "test"
    assert client.get("/api/v3/reconcile/rows/unknown?from_ms=1&to_ms=2", headers=headers).status_code == 404
    assert client.get("/api/v3/reconcile/rows/candles?from_ms=2&to_ms=1", headers=headers).status_code == 422
    assert client.get("/api/v3/reconcile/rows/candles?from_ms=1&to_ms=2&after_ms=1", headers=headers).status_code == 422

def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("RECONCILE_READ_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(api.router)
    assert TestClient(app).get("/api/v3/reconcile/meta").status_code == 503

def test_page_and_read_only(monkeypatch):
    monkeypatch.setenv("RECONCILE_READ_TOKEN", "x" * 32)
    monkeypatch.setenv("RECONCILE_SOURCE_ID", "test")
    from contextlib import nullcontext
    from decimal import Decimal
    calls = []
    class Conn:
        def begin(self):
            return nullcontext()
        def execute(self, stmt, params=None):
            calls.append((str(stmt), params))
            return self
        def mappings(self):
            return [
                {"_cursor_ms": 5, "_cursor_key": "BTC-USDT", "open": Decimal("1.23")},
                {"_cursor_ms": 5, "_cursor_key": "ETH-USDT", "open": Decimal("1.24")},
            ]
    class Engine:
        def connect(self):
            return nullcontext(Conn())
    monkeypatch.setattr(api, "_engine", lambda: Engine())
    app = FastAPI()
    app.include_router(api.router)
    response = TestClient(app).get("/api/v3/reconcile/rows/candles?from_ms=1&to_ms=10&limit=1",
                                  headers={"Authorization": "Bearer " + "x" * 32})
    assert response.status_code == 200
    data = response.json()
    assert data["rows"] == [{"open": "1.23"}]
    assert data["next_cursor"] == {"after_ms": 5, "after_key": "BTC-USDT"}
    assert calls[0][0] == "SET TRANSACTION READ ONLY"
    assert calls[1][1]["limit"] == 2
    assert "SELECT *" not in calls[1][0]


def test_one_token_uses_default_source(monkeypatch):
    monkeypatch.setenv("RECONCILE_READ_TOKEN", "x" * 32)
    monkeypatch.delenv("RECONCILE_SOURCE_ID", raising=False)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.get("/api/v3/reconcile/meta").status_code == 401
    data = client.get("/api/v3/reconcile/meta",
                      headers={"Authorization": "Bearer " + "x" * 32}).json()
    assert data["source_id"] == "nhanhoa-autotrade-v3"


def test_shared_engine_credentials_keep_read_only_pool(monkeypatch):
    monkeypatch.delenv("RECONCILE_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture/engine")
    captured = []
    sentinel = object()

    def create(url, **kwargs):
        captured.append((url, kwargs))
        return sentinel

    monkeypatch.setattr(api, "create_engine", create)
    api._engine.cache_clear()
    try:
        assert api._engine() is sentinel
        url, kwargs = captured[0]
        assert url == "postgresql+psycopg://fixture/engine"
        assert kwargs["pool_size"] == 1
        assert kwargs["max_overflow"] == 0
        assert "default_transaction_read_only=on" in kwargs["connect_args"]["options"]
        assert "statement_timeout=3000" in kwargs["connect_args"]["options"]
        api._engine.cache_clear()
        monkeypatch.setenv("RECONCILE_DATABASE_URL", "postgres://fixture/readonly")
        assert api._engine() is sentinel
        assert captured[1][0] == "postgresql+psycopg://fixture/readonly"
    finally:
        api._engine.cache_clear()


def test_build_identity_uses_valid_metadata_only(monkeypatch):
    names = ("RECONCILE_BUILD_SHA", "AUTOTRADE_IMAGE_REVISION", "SOURCE_COMMIT",
             "GIT_COMMIT", "COOLIFY_COMMIT", "GITHUB_SHA", "COMMIT_SHA",
             "RAILWAY_GIT_COMMIT_SHA", "RENDER_GIT_COMMIT")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    assert api._build_identity() == (None, "unavailable")
    monkeypatch.setenv("SOURCE_COMMIT", "not-a-sha")
    monkeypatch.setenv("COOLIFY_COMMIT", "a" * 40)
    assert api._build_identity() == ("a" * 40, "COOLIFY_COMMIT")
    monkeypatch.setenv("AUTOTRADE_IMAGE_REVISION", "b" * 40)
    assert api._build_identity() == ("b" * 40, "AUTOTRADE_IMAGE_REVISION")
    monkeypatch.setenv("RECONCILE_BUILD_SHA", "c" * 40)
    assert api._build_identity() == ("c" * 40, "RECONCILE_BUILD_SHA")
