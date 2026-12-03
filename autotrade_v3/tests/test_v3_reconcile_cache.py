from datetime import datetime, timezone

import pytest

from autotrade_v3.collector_v3.reconcile_cache import (
    BAR, CACHE_DIR, CLOCKS, CONSISTENCY, DAY, cache_writer, read_cache, stage_snapshot,
)
from autotrade_v3.collector_v3.sources.live_api import LiveAPIError, SOURCES
from autotrade_v3.reconcile_v3 import __main__ as cli
from autotrade_v3.reconcile_v3.live_report import build_report, theoretical_m15


END = 1_800_000_000_000


def iso(stamp):
    return datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat()


def candle(symbol, close):
    return {
        "symbol": symbol, "timeframe": "15m", "open_time": close - BAR + 1,
        "close_time": close, "open": 100, "high": 102, "low": 97, "close": 101, "volume": 1,
    }


class FixtureAPI:
    def __init__(self):
        self.upper = END
        self.browse = []
        self.fail = None
        self.rows = dict.fromkeys(SOURCES, ())
        self.rows["candles"] = [
            candle(symbol, END - offset * BAR - 1)
            for symbol in ("BTC-USDT", "ETH-USDT") for offset in range(6)
        ]

    def meta(self):
        return {"source_id": "nhan-hoa-fixture", "server_time_ms": self.upper, "source_clocks": CLOCKS,
                "provenance": "persisted_postgresql", "consistency": CONSISTENCY,
                "registry": {"spec_hash": "fixture"}}

    def fetch_window(self, source, from_ms, to_ms, *, limit):
        from autotrade_v3.collector_v3.reconcile_cache import epoch_ms

        self.browse.append((source, from_ms, to_ms))
        if source == self.fail:
            raise LiveAPIError("Fixture failure")
        return [row for row in self.rows[source] if from_ms <= epoch_ms(row[CLOCKS[source]]) < to_ms]


def test_refresh_atomic_incremental_and_failure(tmp_path, monkeypatch):
    client = FixtureAPI()
    root = tmp_path / CACHE_DIR
    monkeypatch.setattr(cli, "LiveAPIClient", lambda: client)
    monkeypatch.delenv("RECONCILE_LIVE_CODE_ROOT", raising=False)
    kwargs = {"data_root": root, "output_dir": root, "repo_root": tmp_path}
    assert cli.cmd_refresh(**kwargs) == 0
    before = read_cache(root)
    assert before["report"]["L1"]["status"] == "PARTIAL"
    assert len(before["rows"]["candles"]) == 12
    client.rows["execution_orders"] = [{"event_id": "late-event", "updated_at": iso(END - 100)}]
    client.browse.clear()
    client.upper += 300
    assert cli.cmd_refresh(**kwargs) == 0
    good = read_cache(root)
    assert good["rows"]["execution_orders"][0]["event_id"] == "late-event"
    assert len(good["rows"]["candles"]) == 12
    assert all(start >= END - DAY for _, start, _ in client.browse)
    client.upper += BAR
    client.fail = "execution_finances"
    assert cli.cmd_refresh(**kwargs) == 2
    assert read_cache(root) == good
    client.fail = None
    client.upper += 4 * BAR
    assert cli.cmd_refresh(**kwargs) == 2
    assert read_cache(root) == good
    assert cli.cmd_refresh(data_root=tmp_path / "data/bingx", output_dir=root, repo_root=tmp_path) == 2


def test_daily_resweep_revisits_late_history():
    client = FixtureAPI()
    first = stage_snapshot(client, None)
    client.browse.clear()
    client.upper += DAY
    client.rows["execution_orders"] = [{"event_id": "old", "updated_at": iso(END - DAY * 4)}]
    second = stage_snapshot(client, first)
    assert second["rows"]["execution_orders"][0]["event_id"] == "old"
    assert len(second["rows"]["candles"]) == len(first["rows"]["candles"])


def test_writer_lock_releases_after_exception(tmp_path):
    with pytest.raises(RuntimeError, match="Fixture"):
        with cache_writer(tmp_path):
            with pytest.raises(LiveAPIError, match="busy"):
                with cache_writer(tmp_path):
                    pytest.fail("Two writers entered")
            raise RuntimeError("Fixture")
    with cache_writer(tmp_path):
        assert (tmp_path / ".writer.lock").exists()


def test_m15_ambiguous_and_guard_finance_join():
    client = FixtureAPI()
    signal_time = END - 2 * BAR - 1
    signal = {"event_id": "ict", "symbol": "BTC-USDT", "combo": "ICT", "side": "BUY",
              "entry": "100", "tp": "102", "sl": "99", "signal_time": iso(signal_time)}
    assert theoretical_m15(signal, [candle("BTC-USDT", signal_time + BAR)]) == {
        "status": "INCONCLUSIVE", "reason": "tp_and_sl_in_same_m15",
    }
    client.rows["strategy_signals"] = [signal]
    order = {"id": 1, "event_id": "ict", "updated_at": iso(END - 1), "avg_price": "100.5",
             "sl_price": "99", "tp_price": "103.5", "executed_qty": "0.5", "requested_qty": "1"}
    client.rows["execution_orders"] = [order]
    client.rows["execution_results"] = [{"execution_order_id": 1, "close_order_id": "liquidated",
                                        "close_type": "LIQUIDATION", "recorded_at": iso(END - 1)}]
    client.rows["execution_finances"] = [{"execution_order_id": 1, "updated_at": iso(END - 1),
                                         "gross_pnl": "1", "net_pnl": "0.92", "funding": None}]
    vetoed = {**signal, "event_id": "veto", "combo": "Other"}
    client.rows["strategy_signals"].append(vetoed)
    client.rows["execution_guard_orders"] = [
        {"signal_id": "veto", "updated_at": iso(END - 20), "guard_decision": "VETO",
         "guard_mode": "M1", "order_status": "VETOED", "decision_reason": "FOMO"}
    ]
    snapshot = stage_snapshot(client, None)
    snapshot["meta"]["combo_specs"] = [
        {"symbol": "BTC-USDT", "token": "ICT", "name": "ICT", "exit_mode": "STRUCTURE_FIXED_RR",
         "rr_ratio": 2, "guard_mode": "M0", "window_bars": 3400},
        {"symbol": "BTC-USDT", "token": "Other", "name": "Other", "guard_mode": "M1"}
    ]
    report = build_report(snapshot, None)
    filled, veto = report["trades"]
    assert filled["L3"]["status"] == "M0_NO_GUARD_ROW"
    assert filled["L4"]["partial_fill"] and filled["L4"]["liquidation_evidence"]
    assert filled["L4"]["tp_matches"] and filled["L4"]["sl_matches"]
    assert filled["L5"]["actual"]["funding"] is None
    assert filled["L5"]["status"] == "INCONCLUSIVE"
    assert veto["L3"]["decision"] == "VETO" and veto["L3"]["mode_matches"]


def test_sync_preflight_rejects_supabase_only(tmp_path, monkeypatch):
    from autotrade_v3.dashboard import sync_runner

    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://readonly:test@localhost/db")
    monkeypatch.delenv("RECONCILE_API_URL", raising=False)
    root = tmp_path / CACHE_DIR
    accepted, _ = sync_runner.trigger_manual_sync(repo_root=tmp_path, data_root=root, evidence_dir=root)
    assert not accepted
    assert sync_runner.read_sync_state(root)["last_sync_success_utc"] is None


def test_sync_timeout_releases_task_for_retry(tmp_path, monkeypatch):
    from autotrade_v3.dashboard import sync_runner

    class SlowProcess:
        pid = 123456
        returncode = None
        stdout = None
        stderr = None

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            self.returncode = 1
            return 1

    process = SlowProcess()
    monkeypatch.setattr(sync_runner, "LiveAPIClient", lambda: FixtureAPI())
    monkeypatch.setattr(sync_runner.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(sync_runner, "_process_start_marker", lambda _: "marker")
    monkeypatch.setattr(sync_runner, "_identity_alive", lambda *args: process.returncode is None)
    monkeypatch.setattr(sync_runner, "_terminate_process_tree", lambda *a, **k: setattr(process, "returncode", 1))
    root = tmp_path / CACHE_DIR
    accepted, _ = sync_runner.trigger_manual_sync(repo_root=tmp_path, data_root=root, evidence_dir=root,
                                                 cooldown_seconds=0, timeout_seconds=0)
    assert accepted
    sync_runner._ACTIVE_THREADS[str(root)].join(timeout=5)
    state = sync_runner.read_sync_state(root)
    assert state["status"] == "TIMEOUT"
    assert state["last_sync_success_utc"] is None
    assert not (root / ".sync.lock").exists()
