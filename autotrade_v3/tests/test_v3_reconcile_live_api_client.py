import pytest
from autotrade_v3.collector_v3.sources.live_api import LiveAPIClient, LiveAPIError

def client():
    return LiveAPIClient("https://example.invalid", "x" * 32, "test")

def test_reject_insecure_url():
    with pytest.raises(LiveAPIError):
        LiveAPIClient("http://example.invalid", "x" * 32, "test")

def test_keyset_pages(monkeypatch):
    c = client()
    calls = []
    def get(path, params):
        calls.append(dict(params))
        more = len(calls) == 1
        return {"source": "candles", "from_ms": 1, "to_ms": 10, "clock": None,
                "consistency": "bounded_keyset_not_point_in_time", "provenance": "persisted_postgresql",
                "rows": [{"symbol": "BTC-USDT" if more else "ETH-USDT"}],
                "has_more": more,
                "next_cursor": {"after_ms": 5, "after_key": "BTC-USDT"} if more else None}
    monkeypatch.setattr(c, "_get", get)
    assert len(c.fetch_window("candles", 1, 10)) == 2
    assert calls[1]["after_ms"] == 5

def test_failed_page_does_not_return_partial(monkeypatch):
    c = client()
    calls = []
    def get(path, params):
        calls.append(path)
        if len(calls) > 1:
            raise LiveAPIError("failed")
        return {"source": "candles", "from_ms": 1, "to_ms": 10, "clock": None,
                "consistency": "bounded_keyset_not_point_in_time", "provenance": "persisted_postgresql",
                "rows": [{}], "has_more": True,
                "next_cursor": {"after_ms": 5, "after_key": "BTC-USDT"}}
    monkeypatch.setattr(c, "_get", get)
    with pytest.raises(LiveAPIError):
        c.fetch_window("candles", 1, 10)

def test_page_budget(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "_get", lambda *args: {
        "source": "candles", "from_ms": 1, "to_ms": 10, "clock": None,
                "consistency": "bounded_keyset_not_point_in_time", "provenance": "persisted_postgresql", "rows": [{}],
        "has_more": True, "next_cursor": {"after_ms": 5, "after_key": "BTC-USDT"}})
    with pytest.raises(LiveAPIError):
        c.fetch_window("candles", 1, 10, max_pages=1)
