from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from test_scanner import NOW, FakeService, FakeUniverse

from signal_bot import machine_cli
from signal_bot.api import create_app
from signal_bot.monitoring import MonitorState
from signal_bot.scanner import MarketScanner, ScanInProgressError, ScanRequest
from signal_bot.storage import SignalStore


def scanner(store):
    return MarketScanner(store=store, universe_provider=FakeUniverse(),
                         service_factory=lambda _engine: FakeService(), now_factory=lambda: NOW)


def test_scan_response_is_json_safe_and_status_is_persisted():
    store = SignalStore(":memory:")
    client = TestClient(create_app(store=store, scanner=scanner(store)))
    response = client.post("/v1/scan", json={"symbols": ["AAA/USDT", "BBB/USDT"]})
    assert response.status_code == 200
    report = response.json()
    assert report["status"] == "complete"
    assert report["items"][0]["contract_plan"]["contracts"] > 0
    assert len(report["provenance"]["config_sha256"]) == 64
    status = client.get("/v1/scanner/status").json()
    assert status["last_scan"]["run_id"] == report["run_id"]
    assert status["last_scan"]["actionable_at_scan_time"] == report["actionable_markets"]


def test_overlapping_scan_returns_conflict():
    class Busy:
        def scan(self, request):
            raise ScanInProgressError("Scan is already running.")
    client = TestClient(create_app(store=SignalStore(":memory:"), scanner=Busy()))
    response = client.post("/v1/scan", json={"symbols": ["BTC/USDT"]})
    assert response.status_code == 409


def test_api_validates_quote_freshness_before_network():
    client = TestClient(create_app(store=SignalStore(":memory:")))
    response = client.post("/v1/scan", json={"symbols": ["BTC/USDT"], "maximum_quote_age_seconds": 0})
    assert response.status_code == 422
    assert "maximum_quote_age_seconds" in response.json()["detail"]


def test_monitor_surfaces_sink_failures_without_sending_notifications(monkeypatch, capsys, tmp_path):
    path = tmp_path / "monitor.db"
    store = SignalStore(path)
    report = scanner(store).scan(ScanRequest(exchange_id="kucoinfutures", symbols=("AAA/USDT", "BBB/USDT")))
    qualified = next(item for item in report.items if item.actionable)
    now = datetime.now(UTC)
    monitored_item = replace(qualified, signal=replace(qualified.signal, generated_at=now - timedelta(seconds=1)),
                              valid_until=(now + timedelta(minutes=1)).isoformat())
    monitor_report = replace(report, items=(monitored_item,), run_id="test", generated_at=now.isoformat())
    attempted = threading.Event()

    class UnavailableSink:
        name = "capture_failure"

        def send(self, payload):
            assert payload["context"]["contract_plan"] == qualified.contract_plan
            attempted.set()
            raise RuntimeError("temporary outage")

    def observe_delivery(_report):
        assert attempted.wait(2)
        deadline = time.monotonic() + 2
        while not MonitorState(store).status().get("delivery_error") and time.monotonic() < deadline:
            time.sleep(.005)
        assert MonitorState(store).status()["delivery_error"]

    monkeypatch.setattr(machine_cli, "MarketScanner", lambda *args, **kwargs: SimpleNamespace(scan=lambda request: monitor_report))
    monkeypatch.setattr(machine_cli, "_alert_sinks", lambda value: (UnavailableSink(),))
    monkeypatch.setattr(machine_cli, "_print_scan", observe_delivery)
    result = machine_cli.main(["--db", str(path), "monitor", "--symbols", "BBB/USDT", "--iterations", "1", "--alert-sinks", "console"])
    assert result == 2
    output = json.loads(capsys.readouterr().out)
    assert "temporary outage" in output["last_error"]
    with store._connection() as connection:
        delivery = connection.execute("SELECT status,attempts FROM alert_outbox_deliveries").fetchone()
    assert tuple(delivery) == ("retry", 1)
