import json
from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient

from signal_bot.api import create_app
from signal_bot.storage import SignalStore


def test_operations_reports_stopped_monitor_separately_from_web(tmp_path):
    client = TestClient(create_app(store=SignalStore(tmp_path / "app.db")))
    status = client.get("/v1/operations/status").json()
    assert status["monitor"]["state"] == "stopped"
    assert status["monitor"]["running"] is False
    assert status["storage"]["database"]["synchronous"] == "FULL"
    assert status["storage"]["backup_due"] is True
    assert status["execution_enabled"] is False
    health = client.get("/health").json()
    assert health["web_status"] == "online"
    assert health["monitor_running"] is False


def test_dashboard_backup_performs_verified_isolated_restore(tmp_path):
    store = SignalStore(tmp_path / "app.db")
    client = TestClient(create_app(store=store))
    response = client.post("/v1/storage/backup", json={"reason": "manual"})
    assert response.status_code == 200, response.text
    verification = response.json()["restore_verification"]
    assert verification["verified"]
    assert verification["isolated_restore"]
    assert verification["restored_to"] != verification["path"]
    assert verification["restored_to"] is not None
    assert verification["temporary_restore_removed"]
    assert not Path(verification["restored_to"]).exists()
    assert verification["live_accounting_state_modified"] is False
    assert client.get("/v1/storage/status").json()["last_verified_restore"]["sha256"] == verification["sha256"]


def test_missing_funding_is_diagnostic_and_not_promoted(tmp_path):
    client = TestClient(create_app(store=SignalStore(tmp_path / "app.db")))
    response = client.post("/v1/research/funding/reconcile", json={"rate_collection": {}})
    assert response.status_code == 200
    result = response.json()
    assert result["complete"] is False
    assert result["futures_inputs"] is None
    assert result["diagnostics"]


def test_new_operations_mutations_require_the_configured_key(tmp_path, monkeypatch):
    monkeypatch.setenv("SIGNAL_API_KEY", "test-key-only")
    client = TestClient(create_app(store=SignalStore(tmp_path / "app.db")))
    for route in ("/monitor/start", "/monitor/stop", "/storage/backup", "/storage/maintain", "/paper/resume", "/research/campaigns/freeze"):
        assert client.post("/v1" + route, json={}).status_code == 401
    assert client.get("/v1/operations/status", headers={"X-API-Key": "test-key-only"}).status_code == 200


def test_real_frozen_evaluation_remains_insufficient_for_flat_data(tmp_path):
    path = tmp_path / "candles.csv"
    pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=1500, freq="15min", tz="UTC"),
                  "open": 100., "high": 101., "low": 99., "close": 100., "volume": 1000.}).to_csv(path, index=False)
    client = TestClient(create_app(store=SignalStore(tmp_path / "app.db")))
    frozen = client.post("/v1/research/campaigns/freeze", json={"name": "Flat-data integration",
                         "datasets": {"BTC/USDT:USDT": {"15m": str(path)}}, "monte_carlo_simulations": 100,
                         "window_bars": 500})
    assert frozen.status_code == 200, frozen.text
    campaign_id = frozen.json()["campaign_id"]
    response = client.post(f"/v1/research/campaigns/{campaign_id}/run")
    assert response.status_code == 200, response.text
    result = response.json()
    study = result["assets"]["BTC/USDT:USDT"]["validation"]
    assert study["base"]["summary"]["trades"] == 0
    assert study["gate"]["live_ready"] is False
    assert study["dependence"]["status"] == "INSUFFICIENT_EVIDENCE"
    assert result["shared_portfolio_simulated"] is False
    assert client.get(f"/v1/research/campaigns/{campaign_id}").json()["result"] == result
    json.dumps(result, allow_nan=False)
