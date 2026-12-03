from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from signal_bot import machine_cli
from signal_bot.api import create_app
from signal_bot.monitoring import (
    ManagedMonitor,
    MonitorAlreadyRunning,
    MonitorLease,
    MonitorState,
    venue_resource,
)
from signal_bot.operations import MaintenanceWorker, market_access
from signal_bot.paper_monitor import observe_paper_scan
from signal_bot.runtime import priority_checkpoint
from signal_bot.scanner import ScanRequest
from signal_bot.storage import SignalStore


def maintenance_stub(store, *, due=False, receipt=None):
    worker = SimpleNamespace(store=store, calls=[], verification={"verified": True})

    def run(**kwargs):
        return {"pruned_reports": 0, "status": {"backup_due": due,
                "last_successful_backup": {"path": "fixture.sqlite", "sha256": "abc"},
                "last_verified_restore": receipt}}

    def verify(path, **kwargs):
        worker.calls.append(path)
        return worker.verification

    worker.run = run
    worker.verify_backup = verify
    return worker


def test_maintenance_initial_write_failure_pauses_admissions_and_stays_observable(monkeypatch):
    worker = MaintenanceWorker(maintenance_stub(SignalStore(":memory:")))

    def failed_record(**values):
        raise OSError("disk full")

    monkeypatch.setattr(worker, "_record", failed_record)
    with pytest.raises(OSError, match="disk full"):
        worker.cycle()
    status = worker.status()
    assert "disk full" in status["local_error"]
    assert status["read_error"]  # This minimal fixture has no maintenance-state table.


def test_failed_restore_is_retried_even_when_backup_is_no_longer_due(monkeypatch):
    maintenance = maintenance_stub(SignalStore(":memory:"), receipt={"verified": False, "path": "fixture.sqlite", "sha256": "abc"})
    maintenance.verification = {"verified": False}
    worker = MaintenanceWorker(maintenance)
    states = []
    monkeypatch.setattr(worker, "_record", lambda **values: states.append(values))
    with pytest.raises(RuntimeError, match="failed"):
        worker.cycle()
    assert worker.last_error
    assert states[-1]["state"] == "degraded"
    maintenance.verification = {"verified": True}
    worker.cycle()
    assert maintenance.calls == ["fixture.sqlite", "fixture.sqlite"]
    assert worker.last_error is None
    assert states[-1]["backup_verified"] is True


def test_maintenance_reuses_only_matching_successful_restore_receipt(monkeypatch):
    receipt = {"verified": True, "path": "fixture.sqlite", "sha256": "abc", "replays": {"requested": True, "passed": True}}
    maintenance = maintenance_stub(SignalStore(":memory:"), receipt=receipt)
    worker = MaintenanceWorker(maintenance)
    monkeypatch.setattr(worker, "_record", lambda **values: None)
    worker.cycle()
    assert maintenance.calls == []
    receipt["sha256"] = "old-backup"
    worker.cycle()
    assert maintenance.calls == ["fixture.sqlite"]


def test_manual_market_access_owns_venue_and_fences_network_checkpoints():
    store = SignalStore(":memory:")
    with pytest.raises(Exception, match="lease expired|fenced out"):
        with market_access(store) as lease:
            assert MonitorState(store).venue_owner("kucoinfutures", "swap")
            with pytest.raises(MonitorAlreadyRunning):
                MonitorLease(store, lease.resource).acquire()
            lease.release()
            priority_checkpoint()
    assert MonitorState(store).venue_owner("kucoinfutures", "swap") is None


def test_monitor_maintenance_callback_only_runs_after_lease_acquisition():
    store = SignalStore(":memory:")
    owner = MonitorLease(store, venue_resource("kucoinfutures", "swap"))
    owner.acquire()
    calls = []
    monitor = ManagedMonitor(None, ScanRequest("kucoinfutures"), store=store, on_started=lambda: calls.append(True))
    with pytest.raises(MonitorAlreadyRunning):
        monitor.run(iterations=1)
    assert calls == []
    owner.release()


def test_api_live_operations_are_blocked_but_saved_status_remains_readable():
    store = SignalStore(":memory:")
    lease = MonitorLease(store, venue_resource("kucoinfutures", "swap"))
    lease.acquire()
    client = TestClient(create_app(store=store))
    for route, payload in (("/v1/scan", {}), ("/v1/market-snapshot", {}), ("/v1/history/download", {}),
                            ("/v1/backtest/live", {}), ("/v1/research/validate", {}), ("/v1/monitor/start", {})):
        assert client.post(route, json=payload).status_code == 409
    assert client.get("/v1/live-signal").status_code == 409
    assert client.get("/v1/monitor/status").status_code == 200
    assert client.get("/v1/operations/status").status_code == 200
    lease.release()


def test_health_and_operations_return_degraded_503_when_state_cannot_be_read(monkeypatch):
    client = TestClient(create_app(store=SignalStore(":memory:")))

    def unavailable(self):
        raise OSError("database read unavailable")

    monkeypatch.setattr(MonitorState, "status", unavailable)
    for route in ("/health", "/v1/operations/status"):
        response = client.get(route)
        assert response.status_code == 503
        assert response.json()["status"] == "degraded"
        assert response.json()["code"] == "operational_state_unavailable"


def test_readiness_endpoint_starts_unproven_and_does_not_start_monitor():
    store = SignalStore(":memory:")
    client = TestClient(create_app(store=store))
    result = client.get("/v1/monitor/readiness")
    assert result.status_code == 200
    assert result.json()["status"] == "unproven"
    assert result.json()["actuals"]["healthy_recorded_days"] == 0
    assert MonitorState(store).venue_owner("kucoinfutures", "swap") is None


def test_readiness_cli_reports_zero_elapsed_days_as_unproven(tmp_path, capsys):
    code = machine_cli.main(["--db", str(tmp_path / "readiness.db"), "monitor-readiness", "--minimum-days", "7", "--minimum-markets", "20"])
    assert code == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "unproven"
    assert result["actuals"]["healthy_recorded_days"] == 0


def test_api_start_lease_race_returns_conflict_without_starting_maintenance(monkeypatch):
    store = SignalStore(":memory:")
    lease = MonitorLease(store, venue_resource("kucoinfutures", "swap"))
    lease.acquire()
    starts = []
    monkeypatch.setattr(MonitorState, "venue_owner", lambda *args: None)
    monkeypatch.setattr(MaintenanceWorker, "start", lambda self: starts.append(True))
    client = TestClient(create_app(store=store))
    result = client.post("/v1/monitor/start", json={"track_paper": False})
    assert result.status_code == 409
    assert starts == []
    lease.release()


def test_api_monitor_start_stop_uses_persisted_control_and_no_notifications(monkeypatch):
    store = SignalStore(":memory:")
    scanner = SimpleNamespace(scan=lambda request: {"status": "complete", "items": []})
    monkeypatch.setattr(MaintenanceWorker, "start", lambda self: None)
    with TestClient(create_app(store=store, scanner=scanner)) as client:
        response = client.post("/v1/monitor/start", json={"track_paper": False})
        assert response.status_code == 200
        assert response.json()["accepted"]
        assert client.post("/v1/monitor/start", json={"track_paper": False}).status_code == 409
        assert client.post("/v1/scan", json={}).status_code == 409
        assert client.post("/v1/monitor/stop").json()["desired_state"] == "stopped"
        deadline = time.monotonic() + 3
        while MonitorState(store).status()["state"] != "stopped" and time.monotonic() < deadline:
            time.sleep(.01)
        assert MonitorState(store).status()["state"] == "stopped"
    assert MonitorState(store).status()["lease_active"] is False
    with store._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM alert_outbox_deliveries").fetchone()[0] == 0


def test_cli_benchmark_claims_venue_for_discovery_and_every_trial(tmp_path, monkeypatch, capsys):
    path = tmp_path / "benchmark.db"
    store = SignalStore(path)
    owners = []

    class Scanner:
        def discover_universe(self, request):
            owners.append(MonitorState(store).venue_owner("kucoinfutures", "swap")["owner"])
            return SimpleNamespace(candidates=(SimpleNamespace(symbol="BTC/USDT:USDT"),))

        def scan(self, request):
            owners.append(MonitorState(store).venue_owner("kucoinfutures", "swap")["owner"])
            return SimpleNamespace(to_dict=lambda: {"status": "complete", "items": [], "metrics": {}, "duration_seconds": 0.1})

    monkeypatch.setattr(machine_cli, "MarketScanner", lambda *args, **kwargs: Scanner())
    assert machine_cli.main(["--db", str(path), "benchmark", "--auto-universe", "--repetitions", "1"]) == 0
    assert len(owners) == 3 and len(set(owners)) == 1
    assert MonitorState(store).venue_owner("kucoinfutures", "swap") is None
    assert len(json.loads(capsys.readouterr().out)["measurements"]) == 2


def test_paper_context_refresh_keeps_existing_execution_timeframe():
    now = datetime(2026, 1, 1, 12, 6, tzinfo=UTC)
    position = {"symbol": "BTC/USDT:USDT", "execution_timeframe": "5m", "policy": {"exit_policy": "scale_out_v1"},
                "last_policy_close": now.replace(minute=0).isoformat(), "last_quote_timestamp": now.isoformat()}
    received, requested, gaps = [], [], []
    def context(symbol, **value):
        received.append(value)
        position["last_policy_close"] = now.replace(minute=5).isoformat()
        return [{"status": "open"}]

    tracker = SimpleNamespace(positions=lambda **kwargs: [] if kwargs.get("status") == "unresolved" else [position], _now=lambda: now,
                              observe_quote=lambda *args, **kwargs: [], observe_context=context,
                              mark_monitoring_gap=lambda **kwargs: gaps.append(kwargs), process_scan=lambda report: {}, summary=lambda: {})

    def contexts(symbols, request):
        requested.append(request)
        return {symbols[0]: {"timeframe": "5m", "open_time": "2026-01-01T12:00:00+00:00", "high": 101, "low": 99, "close": 100, "atr": 1}}

    scanner = SimpleNamespace(paper_contexts=contexts, paper_quotes=lambda symbols: {symbols[0]: {"bid": 100, "ask": 100, "quote_timestamp": now.isoformat()}})
    report = {"items": [{"candidate": {"symbol": position["symbol"], "quote_timestamp": now.isoformat()},
                          "management_context": {"timeframe": "15m"}}]}
    result = observe_paper_scan(scanner, tracker, report, request=ScanRequest("kucoinfutures", execution_timeframe="15m"))
    assert not result["errors"] and not gaps
    assert requested[0].execution_timeframe == "5m"
    assert received[0]["timeframe"] == "5m"


def test_due_but_unpublished_context_waits_then_records_unresolved_gap():
    from test_paper import SYMBOL, snapshot

    from signal_bot.paper import PaperPolicy, PaperTracker

    clock = [datetime(2026, 1, 1, 12, 14, 50, tzinfo=UTC)]
    paper = PaperTracker(SignalStore(":memory:"), policy=PaperPolicy(exit_policy="scale_out_v1", fee_bps=0, slippage_bps=0),
                         now_factory=lambda: clock[0])
    assert paper.process_scan(snapshot(now=clock[0]))["opened"] == 1
    scanner = SimpleNamespace(paper_contexts=lambda symbols, request: {},
                              paper_quotes=lambda symbols: pytest.fail("A pending context must not publish a quote exit."))
    clock[0] = datetime(2026, 1, 1, 12, 15, 1, tzinfo=UTC)
    first = observe_paper_scan(scanner, paper, snapshot(now=clock[0]), request=ScanRequest("kucoinfutures"))
    assert not first["errors"]
    assert first["pending_contexts"] == [SYMBOL]
    assert first["admissions"]["blocked"] == "closed_context_pending"
    assert paper.positions()[0]["status"] == "open"
    clock[0] = datetime(2026, 1, 1, 12, 15, 51, tzinfo=UTC)
    second = observe_paper_scan(scanner, paper, snapshot(now=clock[0]), request=ScanRequest("kucoinfutures"))
    assert second["errors"][0]["code"] == "paper_context_gap"
    assert paper.positions()[0]["status"] == "unresolved"
