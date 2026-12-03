from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from signal_bot.monitor_health import MonitorHealthHistory
from signal_bot.monitoring import MonitorLease, MonitorLeaseLost
from signal_bot.storage import SignalStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def status(now, *, count=0, failed=0, markets=20, owner="worker", state="running"):
    return {"observed_at": now.isoformat(), "owner": owner, "fence": 1, "resource": "venue:kucoinfutures:swap",
            "state": state, "heartbeat_age_seconds": 0, "scan_count": count, "failed_scan_count": failed,
            "quote_count": count, "last_quote_at": (now - timedelta(seconds=1)).isoformat(),
            "config": {"request": {"maximum_quote_age_seconds": 30, "max_markets": markets},
                       "policy": {"scan_interval_seconds": 15}, "quote_interval_seconds": 15, "paper_account": "test"},
            "last_scan": {"run_id": f"scan-{count}", "requested_markets": markets, "analyzed_markets": markets}}


def paper(*, unresolved=0):
    return {"open_positions": 1, "unresolved_positions": unresolved, "policy": {"exit_policy": "scale_out_v1"}}


def restore_receipt(store, now, *, restored_to="isolated/test.sqlite", verified=True):
    value = {"verified": verified, "verified_at": now.isoformat(), "restored_to": restored_to,
             "protected_records_match": True, "replays": {"requested": True, "passed": True, "remaining_unchecked": 0}}
    with store._connection() as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS storage_maintenance_state (name TEXT PRIMARY KEY,payload_json TEXT NOT NULL)")
        connection.execute("INSERT OR REPLACE INTO storage_maintenance_state VALUES ('last_backup_verification',?)", (json.dumps(value),))


def test_no_elapsed_samples_cannot_claim_readiness():
    clock = [NOW]
    history = MonitorHealthHistory(SignalStore(":memory:"), now_factory=lambda: clock[0])
    empty = history.assess()
    assert empty["status"] == "unproven" and not empty["ready"]
    assert empty["actuals"]["healthy_recorded_days"] == 0
    history.record(status(clock[0]), paper_summary=paper())
    one = history.assess()
    assert one["actuals"]["samples"] == 1
    assert one["actuals"]["sampled_days"] == 0
    assert not one["ready"]


def test_minute_cadence_is_bounded_and_lifecycle_sample_replaces_same_bucket():
    clock = [NOW]
    store = SignalStore(":memory:")
    history = MonitorHealthHistory(store, now_factory=lambda: clock[0])
    assert history.record(status(clock[0]), paper_summary=paper())
    assert not history.record(status(clock[0], count=1), paper_summary=paper())
    assert history.record(status(clock[0], count=1, state="stopped"), paper_summary=paper(), force=True)
    with store._connection() as connection:
        row = connection.execute("SELECT run_id,payload_json FROM monitor_health_samples").fetchone()
        assert connection.execute("SELECT COUNT(*) FROM monitor_health_samples").fetchone()[0] == 1
    assert row["run_id"] == "worker:1"
    assert json.loads(row["payload_json"])["state"] == "stopped"
    clock[0] += timedelta(days=91)
    history.record(status(clock[0]), paper_summary=paper())
    with store._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitor_health_samples").fetchone()[0] == 1


def test_health_sample_transaction_fences_superseded_worker():
    store = SignalStore(":memory:")
    history = MonitorHealthHistory(store, now_factory=lambda: NOW)
    old = MonitorLease(store, "venue:kucoinfutures:swap", now_factory=lambda: NOW)
    old.acquire()
    old.release()
    current = MonitorLease(store, old.resource, now_factory=lambda: NOW)
    current.acquire()
    value = status(NOW, owner=current.owner)
    value["fence"] = current.fence
    history.record(value, paper_summary=paper(), lease=current)
    with pytest.raises(MonitorLeaseLost):
        history.record(value, paper_summary=paper(unresolved=99), force=True, lease=old)
    with store._connection() as connection:
        sample = json.loads(connection.execute("SELECT payload_json FROM monitor_health_samples").fetchone()[0])
    assert sample["owner"] == current.owner
    assert sample["paper_unresolved"] == 0


def test_sparse_calendar_days_and_restarts_do_not_count_as_healthy_soak():
    clock = [NOW]
    history = MonitorHealthHistory(SignalStore(":memory:"), now_factory=lambda: clock[0])
    history.record(status(clock[0], count=1), paper_summary=paper())
    clock[0] += timedelta(days=7)
    history.record(status(clock[0], count=100, owner="restarted"), paper_summary=paper())
    result = history.assess()
    assert result["actuals"]["calendar_span_days"] == 7
    assert result["actuals"]["healthy_recorded_days"] == 0
    assert result["actuals"]["cadence_gaps"] == 1
    assert result["status"] == "unproven"


def test_assessor_requires_real_workload_quote_exposure_and_isolated_restore():
    clock = [NOW]
    store = SignalStore(":memory:")
    history = MonitorHealthHistory(store, now_factory=lambda: clock[0])
    for number in range(4):
        clock[0] = NOW + timedelta(minutes=number)
        history.record(status(clock[0], count=4 * number), paper_summary=paper())
    # A shortened requirement makes this a deterministic unit test, not a claim
    # that the application's seven-day production soak has been performed.
    result = history.assess(minimum_days=120 / 86400)
    assert result["status"] == "blocked"
    assert result["checks"]["measured_workload"]
    assert result["actuals"]["scan_cycles"] == 12
    restore_receipt(store, clock[0], restored_to=None)
    assert not history.assess(minimum_days=120 / 86400)["ready"]
    restore_receipt(store, clock[0])
    assert history.assess(minimum_days=120 / 86400)["ready"]
    assert not history.assess()["ready"]  # Actual default still needs seven days.


def test_failed_scans_unresolved_positions_and_workload_changes_remain_visible():
    clock = [NOW]
    store = SignalStore(":memory:")
    history = MonitorHealthHistory(store, now_factory=lambda: clock[0])
    for number in range(4):
        clock[0] = NOW + timedelta(minutes=number)
        history.record(status(clock[0], count=number, failed=int(number > 0)), paper_summary=paper(unresolved=int(number == 2)))
    result = history.assess(minimum_days=120 / 86400)
    assert result["actuals"]["failed_scan_cycles"] == 1
    assert result["actuals"]["maximum_unresolved_positions"] == 1
    assert not result["checks"]["successful_scans_without_failures"]
    clock[0] += timedelta(minutes=1)
    history.record(status(clock[0], count=5, markets=5), paper_summary=paper())
    changed = history.assess(minimum_days=120 / 86400)
    assert len(changed["actuals"]["workload_groups"]) == 2
    assert changed["actuals"]["healthy_recorded_days"] == 0
    assert changed["actuals"]["minimum_sampled_analyzed_markets"] == 5
    assert not changed["ready"]
