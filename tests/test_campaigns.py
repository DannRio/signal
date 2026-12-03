import gzip
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pandas as pd
import pytest

from signal_bot.campaigns import ResearchCampaigns
from signal_bot.storage import SignalStore


@pytest.fixture
def frozen(tmp_path):
    path = tmp_path / "candles.csv"
    pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=1500, freq="15min", tz="UTC"),
                  "open": 100., "high": 101., "low": 99., "close": 100., "volume": 1000.}).to_csv(path, index=False)
    service = ResearchCampaigns(SignalStore(tmp_path / "research.db"))
    record = service.freeze({"name": "Frozen baseline", "datasets": {"BTC/USDT:USDT": {"15m": str(path)}},
                             "monte_carlo_simulations": 100, "window_bars": 500})
    return service, record, path


class RecordingResearch:
    calls = []

    def __init__(self, *args, **kwargs):
        pass

    def full_validation(self, **kwargs):
        self.calls.append(kwargs)
        return {"first_close": float(kwargs["frames"]["15m"]["close"].iloc[0]), "live_ready": False}

    def walk_forward(self, **kwargs):
        return {"window_bars": kwargs["window_bars"], "step_bars": kwargs["step_bars"], "optimized": False}


def test_source_edits_cannot_change_frozen_run_and_result_is_reused(frozen, monkeypatch):
    service, record, path = frozen
    path.write_text("changed outside frozen inputs", encoding="utf-8")
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    result = service.run(record["campaign_id"])
    asset = result["assets"]["BTC/USDT:USDT"]
    assert asset["validation"]["first_close"] == 100
    assert asset["rolling"]["window_bars"] == asset["rolling"]["step_bars"]
    assert result["shared_portfolio_simulated"] is False
    assert result["prior_inspection"] == "unknown"
    assert result["live_ready"] is False
    assert service.run(record["campaign_id"]) == result


def test_modified_frozen_data_is_rejected_before_research(frozen, monkeypatch):
    service, record, _ = frozen
    entry = service.get(record["campaign_id"])
    from pathlib import Path
    asset = next(iter(record["manifest"]["assets"].values()))
    with gzip.open(Path(entry["directory"]) / asset["file"], "wb") as handle:
        handle.write(b"{}")
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    with pytest.raises(ValueError, match="dataset integrity"):
        service.run(record["campaign_id"])
    assert service.get(record["campaign_id"])["status"] == "failed"


def test_manifest_and_result_modifications_are_detected(frozen, monkeypatch):
    service, record, _ = frozen
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    service.run(record["campaign_id"])
    entry = service.get(record["campaign_id"])
    from pathlib import Path
    Path(entry["directory"], "result.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="result integrity"):
        service.get(record["campaign_id"])
    Path(entry["directory"], "manifest.json").write_text(json.dumps({"forged": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest integrity"):
        service.get(record["campaign_id"])


def test_changed_code_cannot_silently_rerun_old_campaign(frozen, monkeypatch):
    service, record, _ = frozen
    monkeypatch.setattr("signal_bot.campaigns.code_identity", lambda: {"python_modules_sha256": "different"})
    with pytest.raises(ValueError, match="Code changed"):
        service.run(record["campaign_id"])


@pytest.mark.parametrize("fault", ["conflicting_duplicate", "gap", "duplicate_timeframe"])
def test_campaign_freeze_rejects_broken_history_before_normalization(frozen, fault):
    service, _, path = frozen
    frame = pd.read_csv(path)
    if fault == "conflicting_duplicate":
        duplicate = frame.iloc[:1].copy()
        duplicate["close"] = 100.5
        frame = pd.concat([frame, duplicate], ignore_index=True)
    elif fault == "gap":
        frame = frame.drop(index=100)
    frame.to_csv(path, index=False)
    paths = {"15m": str(path)}
    if fault == "duplicate_timeframe":
        paths[" 15M "] = str(path)
    with pytest.raises(ValueError):
        service.freeze({"name": "Bad inputs", "datasets": {"BTC/USDT:USDT": paths}})


def test_verified_database_restore_recovers_all_campaign_inputs(frozen, monkeypatch, tmp_path):
    import shutil

    from signal_bot.storage_maintenance import StorageMaintenance

    service, record, source = frozen
    maintenance = StorageMaintenance(service.store)
    backup = maintenance.backup(reason="manual")
    destination = tmp_path / "other-machine" / "restored.db"
    verified = maintenance.verify_backup(backup["path"], restore_to=destination)
    assert verified["verified"]
    shutil.rmtree(service.directory)
    source.unlink()
    restored = ResearchCampaigns(SignalStore(destination))
    assert restored.get(record["campaign_id"])["manifest"] == record["manifest"]
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    result = restored.run(record["campaign_id"])
    assert result["assets"]["BTC/USDT:USDT"]["validation"]["first_close"] == 100


def test_restored_campaign_uses_isolated_working_directory_while_original_still_exists(frozen, monkeypatch, tmp_path):
    from signal_bot.storage_maintenance import StorageMaintenance

    service, record, _ = frozen
    campaign_id = record["campaign_id"]
    original_directory = Path(service.get(campaign_id)["directory"])
    maintenance = StorageMaintenance(service.store)
    backup = maintenance.backup(reason="manual")
    restored_database = tmp_path / "isolated-recovery" / "restored.db"
    maintenance.verify_backup(backup["path"], restore_to=restored_database)
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    service.run(campaign_id)
    original_result = (original_directory / "result.json").read_bytes()
    restored = ResearchCampaigns(SignalStore(restored_database))
    restored_record = restored.get(campaign_id)
    recovered_directory = Path(restored_record["directory"])
    assert recovered_directory == restored.directory / campaign_id
    assert recovered_directory != original_directory
    restored.run(campaign_id)
    assert (original_directory / "result.json").read_bytes() == original_result
    assert (recovered_directory / "result.json").is_file()
    assert service.get(campaign_id)["directory"] == str(original_directory)


def test_freeze_failure_rolls_back_memory_store_and_allows_retry(frozen, tmp_path):
    _, _, source = frozen
    service = ResearchCampaigns(SignalStore(":memory:"), directory=tmp_path / "memory-campaigns")
    with service.store._connection() as connection:
        connection.execute("CREATE TRIGGER fail_campaign_file BEFORE INSERT ON research_campaign_files BEGIN SELECT RAISE(ABORT, 'injected blob failure'); END")
    spec = {"name": "Rollback fixture", "datasets": {"BTC/USDT:USDT": {"15m": str(source)}}, "window_bars": 500, "monte_carlo_simulations": 100}
    with pytest.raises(sqlite3.IntegrityError, match="injected blob failure"):
        service.freeze(spec)
    with service.store._connection() as connection:
        assert not connection.in_transaction
        assert connection.execute("SELECT COUNT(*) FROM research_campaigns").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM research_campaign_files").fetchone()[0] == 0
        connection.execute("DROP TRIGGER fail_campaign_file")
    assert service.freeze(spec)["status"] == "frozen"


def test_result_commit_failure_rolls_back_memory_store_and_retries_deterministically(frozen, tmp_path, monkeypatch):
    _, _, source = frozen
    service = ResearchCampaigns(SignalStore(":memory:"), directory=tmp_path / "memory-campaigns")
    record = service.freeze({"name": "Result rollback", "datasets": {"BTC/USDT:USDT": {"15m": str(source)}},
                             "window_bars": 500, "monte_carlo_simulations": 100})
    campaign_id = record["campaign_id"]
    with service.store._connection() as connection:
        connection.execute("CREATE TRIGGER fail_campaign_result BEFORE INSERT ON research_campaign_files WHEN NEW.file_name='result.json' BEGIN SELECT RAISE(ABORT, 'injected result failure'); END")
    monkeypatch.setattr("signal_bot.campaigns.ResearchService", RecordingResearch)
    with pytest.raises(sqlite3.IntegrityError, match="injected result failure"):
        service.run(campaign_id)
    with service.store._connection() as connection:
        assert not connection.in_transaction
        assert connection.execute("SELECT status FROM research_campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()[0] == "failed"
        assert connection.execute("SELECT COUNT(*) FROM research_campaign_files WHERE file_name='result.json'").fetchone()[0] == 0
        connection.execute("DROP TRIGGER fail_campaign_result")
    result = service.run(campaign_id)
    assert result["assets"]["BTC/USDT:USDT"]["validation"]["first_close"] == 100
    assert service.get(campaign_id)["status"] == "completed"


def test_lost_campaign_fence_cannot_publish_or_overwrite_newer_worker_result(frozen, monkeypatch):
    from signal_bot.monitoring import MonitorLeaseLost
    from signal_bot.replay import canonical_json

    service, record, _ = frozen
    campaign_id = record["campaign_id"]
    newer_result = {"campaign_id": campaign_id, "newer_worker": True}
    encoded = canonical_json(newer_result).encode()

    class ReplacedResearch(RecordingResearch):
        def full_validation(self, **kwargs):
            with service.store._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("UPDATE monitor_leases SET owner='replacement',fence=fence+1,expires_at=? WHERE resource=?",
                                   ((datetime.now(UTC) + timedelta(minutes=1)).isoformat(), "research:" + campaign_id))
                connection.execute("INSERT INTO research_campaign_files VALUES (?,?,?,?)", (campaign_id, "result.json", sha256(encoded).hexdigest(), encoded))
                connection.execute("UPDATE research_campaigns SET status='completed',result_sha256=? WHERE campaign_id=?", (sha256(encoded).hexdigest(), campaign_id))
                connection.execute("COMMIT")
            return super().full_validation(**kwargs)

    monkeypatch.setattr("signal_bot.campaigns.ResearchService", ReplacedResearch)
    with pytest.raises(MonitorLeaseLost):
        service.run(campaign_id)
    assert service.get(campaign_id)["result"] == newer_result
    with service.store._connection() as connection:
        lease = connection.execute("SELECT owner,fence FROM monitor_leases WHERE resource=?", ("research:" + campaign_id,)).fetchone()
    assert lease["owner"] == "replacement"
    assert lease["fence"] == 2
