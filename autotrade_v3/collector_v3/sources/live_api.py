"""Bounded HTTPS client for the private V3 reconciliation API.

This transport does not mutate the warehouse. The caller must stage all
sources, validate coverage and publish the cache/cursor together.
"""
from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

SOURCES = (
    "candles", "strategy_signals", "execution_guard_orders",
    "execution_orders", "execution_results", "execution_finances",
)

class LiveAPIError(RuntimeError):
    pass

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class LiveAPIClient:
    def __init__(self, base_url: str | None = None, token: str | None = None,
                 expected_source: str | None = None, timeout: float = 15):
        self.base_url = (base_url if base_url is not None else os.getenv("RECONCILE_API_URL", "")).rstrip("/")
        self.token = token if token is not None else os.getenv("RECONCILE_READ_TOKEN", "")
        self.expected_source = expected_source if expected_source is not None else os.getenv("RECONCILE_SOURCE_ID", "")
        parsed = urlsplit(self.base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.query or parsed.fragment or len(self.token) < 32 or
                not self.expected_source):
            raise LiveAPIError("HTTPS API, source ID and private token are required")
        self.timeout = timeout
        self.source_clocks: dict[str, str] = {}
        self.opener = build_opener(_NoRedirect())

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = self.base_url + "/api/v3/reconcile/" + path
        if params:
            url += "?" + urlencode(params)
        req = Request(url, headers={"Authorization": "Bearer " + self.token,
                                    "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise LiveAPIError("API page exceeds size limit")
            result = json.loads(raw)
        except HTTPError as exc:
            raise LiveAPIError(f"Reconciliation HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise LiveAPIError("Reconciliation request or decoding failed") from None
        if not isinstance(result, dict) or result.get("schema") != 1:
            raise LiveAPIError("Unsupported API response")
        if result.get("source_id") != self.expected_source:
            raise LiveAPIError("Unexpected data source")
        return result

    def meta(self) -> dict:
        result = self._get("meta")
        if not set(SOURCES).issubset(result.get("sources") or []):
            raise LiveAPIError("Required sources missing")
        self.source_clocks = result.get("source_clocks") or {}
        return result

    def fetch_window(self, source: str, from_ms: int, to_ms: int,
                     *, limit: int = 500, max_pages: int = 200) -> list[dict]:
        if source not in SOURCES or not 0 <= from_ms < to_ms or not 1 <= limit <= 1000:
            raise LiveAPIError("Invalid source or window")
        if to_ms - from_ms > 31 * 86400000 or max_pages < 1:
            raise LiveAPIError("Window or page budget exceeded")
        params: dict[str, str | int] = {"from_ms": from_ms, "to_ms": to_ms, "limit": limit}
        collected = []
        previous = None
        for _ in range(max_pages):
            page = self._get("rows/" + source, params)
            if (page.get("source") != source or page.get("from_ms") != from_ms or
                    page.get("to_ms") != to_ms):
                raise LiveAPIError("Response window mismatch")
            if page.get("clock") != self.source_clocks.get(source) or (
                page.get("consistency") != "bounded_keyset_not_point_in_time"
                or page.get("provenance") != "persisted_postgresql"
            ):
                raise LiveAPIError("Invalid source clock or provenance")
            rows = page.get("rows")
            if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(row, dict) for row in rows):
                raise LiveAPIError("Invalid API rows")
            collected.extend(rows)
            cursor = page.get("next_cursor")
            more = page.get("has_more")
            if more is False and cursor is None:
                return collected
            if more is not True or not isinstance(cursor, dict) or not rows:
                raise LiveAPIError("Invalid page continuation")
            stamp, key = cursor.get("after_ms"), cursor.get("after_key")
            if type(stamp) is not int or not from_ms <= stamp < to_ms or not isinstance(key, str):
                raise LiveAPIError("Invalid cursor")
            current = (stamp, key)
            if previous is not None and current <= previous:
                raise LiveAPIError("Non-advancing cursor")
            previous = current
            params.update(after_ms=stamp, after_key=key)
        raise LiveAPIError("Page budget exceeded; no completed window")
