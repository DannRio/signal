from __future__ import annotations

import gzip
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from signal_bot import storage as storage_module
from signal_bot.storage import SignalStore
from signal_bot.storage_maintenance import (
    StorageMaintenance,
    StorageMaintenanceError,
    StoragePolicy,
)

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


def report(*, fingerprint="decision-1", duration=2.0, status="complete", padding="", request_count=3):
    return {"status": status, "duration_seconds": duration, "padding": padding,
            "items": [{"candidate": {"symbol": "BTC/USDT:USDT"}, "signal": {"fingerprint": fingerprint, "action": "no_trade"},
                       "status": "analyzed", "actionable": False}],
            "metrics": {"counters": {"http_requests": request_count, "cache_hits": 2}, "timings_seconds": {"analysis": duration / 2}},
            "provenance": {"config_sha256": "configuration-1"}}


def scan(store, monkeypatch, *, at=NOW, result=None):
    monkeypatch.setattr(storage_module, "_utc_now", lambda: at)
    return store.record_scan(exchange_id="kucoinfutures", market_type="swap", request={"execution_timeframe": "15m", "symbols": ["BTC/USDT:USDT"]}, result=result or report())


def maintenance(store, tmp_path, **changes):
    return StorageMaintenance(store, policy=StoragePolicy(minimum_free_bytes=1, **changes), archive_dir=tmp_path / "archives", backup_dir=tmp_path / "backups", now_factory=lambda: NOW)


def remaining(store):
    with store._connection() as connection:
        return {row[0] for row in connection.execute("SELECT run_id FROM scans")}


def archive_records(batch):
    with gzip.open(batch["path"], "rt", encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def test_scan_time_index_and_final_update_are_atomic_and_do_not_double_daily_metrics(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    first = scan(store, monkeypatch, result=report(duration=10, request_count=2))
    second = scan(store, monkeypatch, at=NOW + timedelta(seconds=1), result=report(duration=5, request_count=3))
    store.update_scan_result(first, report(duration=1, request_count=4))
    with store._connection() as connection:
        assert "idx_scans_created_ms" in {row[1] for row in connection.execute("PRAGMA index_list(scans)")}
        assert connection.execute("SELECT COUNT(*) FROM scan_metrics").fetchone()[0] == 2
        summary = json.loads(connection.execute("SELECT summary_json FROM scan_daily").fetchone()[0])
        expected_bytes = connection.execute("SELECT SUM(payload_bytes) FROM scans").fetchone()[0]
    assert summary["scans"] == 2
    assert summary["elapsed_seconds"] == 6
    assert summary["maximum_elapsed_seconds"] == 5
    assert summary["http_requests"] == 7
    assert summary["payload_bytes"] == expected_bytes
    assert remaining(store) == {first, second}


def test_utc_timestamp_bucket_handles_offsets_and_retention_orders_real_time(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    offset = timezone(timedelta(hours=-2))
    first = scan(store, monkeypatch, at=datetime(2026, 12, 2, 23, 30, tzinfo=offset))
    second = scan(store, monkeypatch, at=datetime(2026, 12, 3, 0, 30, tzinfo=UTC))
    with store._connection() as connection:
        assert {row[0] for row in connection.execute("SELECT day_utc FROM scan_metrics")} == {"2026-12-03"}
    result = maintenance(store, tmp_path, max_scan_reports=1).run()
    assert result["pruned_reports"] == 1
    assert remaining(store) == {first}
    assert second not in remaining(store)
    assert result["status"]["scans"]["oldest_retained_at"] == "2026-12-03T01:30:00+00:00"


def test_age_cutoff_keeps_exact_boundary_and_compact_metrics_survive(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    old = scan(store, monkeypatch, at=NOW - timedelta(hours=72, milliseconds=1))
    boundary = scan(store, monkeypatch, at=NOW - timedelta(hours=72))
    fresh = scan(store, monkeypatch)
    result = maintenance(store, tmp_path).run()
    assert result["pruned_reports"] == 1
    assert remaining(store) == {boundary, fresh}
    assert result["status"]["metrics"]["per_scan_records"] == 3
    assert result["status"]["scans"]["oldest_age_hours"] == 72
    assert old not in remaining(store)


def test_report_and_utf8_payload_caps_can_shorten_nominal_age_window(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    ids = [scan(store, monkeypatch, at=NOW - timedelta(minutes=3 - i), result=report(padding="é" * (100 + i))) for i in range(3)]
    with store._connection() as connection:
        newest_bytes = connection.execute("SELECT payload_bytes FROM scans WHERE run_id=?", (ids[-1],)).fetchone()[0]
    result = maintenance(store, tmp_path, max_scan_reports=2, max_scan_payload_bytes=newest_bytes).run()
    assert remaining(store) == {ids[-1]}
    assert result["pruned_reports"] == 2
    assert result["status"]["scans"]["payload_bytes"] == newest_bytes
    assert result["status"]["scans"]["oldest_age_hours"] < 72
    assert not result["status"]["scans"]["retention_backlog"]


def test_bounded_batches_report_backlog_without_claiming_immediate_cap(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    for i in range(7):
        scan(store, monkeypatch, at=NOW - timedelta(days=4, minutes=i))
    manager = maintenance(store, tmp_path, batch_size=2)
    first = manager.run(max_batches=2)
    assert first["pruned_reports"] == 4
    assert first["status"]["scans"]["retention_backlog"]
    assert first["status"]["scans"]["count"] == 3
    assert manager.run(max_batches=2)["pruned_reports"] == 3


def test_selective_archives_are_self_contained_and_explicit_about_omitted_raw_reports(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    for i, fingerprint in enumerate(("same", "same", "changed", "changed")):
        scan(store, monkeypatch, at=NOW - timedelta(days=4) + timedelta(seconds=i), result=report(fingerprint=fingerprint, duration=i + 1))
    manager = maintenance(store, tmp_path)
    result = manager.run()
    batch = result["batches"][0]
    records = archive_records(batch)
    manifest = json.loads(Path(batch["manifest_path"]).read_text())
    assert records[0]["record_type"] == "archive_header"
    assert manifest["full_report_count"] == 2
    assert manifest["compact_only_count"] == 2
    assert manifest["record_count"] == 4
    assert not manifest["replay_dependencies_included"]
    full = [row for row in records[1:] if row["full_report"]]
    compact = [row for row in records[1:] if not row["full_report"]]
    assert all("request" in row and "result" in row for row in full)
    assert all("result" not in row and "omission_reason" in row for row in compact)
    assert {row["signature"] for row in compact}.issubset({row["signature"] for row in full})
    assert manager._verify_archive({"archive_id": batch["archive_id"], "directory": str(Path(batch["path"]).parent), "entries": manifest["entries"]}) == manifest


def test_archive_then_prune_resumes_after_verified_publication_interruption(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    ids = {scan(store, monkeypatch, at=NOW - timedelta(days=4, seconds=i)) for i in range(3)}
    manager = maintenance(store, tmp_path)
    monkeypatch.setattr(manager, "_prune_verified", lambda *_: (_ for _ in ()).throw(InterruptedError("simulated interruption")))
    with pytest.raises(InterruptedError):
        manager.run()
    assert remaining(store) == ids
    assert len(list((tmp_path / "archives").rglob("*.jsonl.gz"))) == 1
    resumed = maintenance(SignalStore(store.path), tmp_path).run()
    assert resumed["pruned_reports"] == 3
    assert remaining(store) == set()
    assert len(list((tmp_path / "archives").rglob("*.jsonl.gz"))) == 1


def test_publication_failure_before_manifest_never_prunes_and_can_resume(tmp_path, monkeypatch):
    from signal_bot import storage_maintenance as module

    store = SignalStore(tmp_path / "db.sqlite3")
    run_id = scan(store, monkeypatch, at=NOW - timedelta(days=4))
    manager = maintenance(store, tmp_path)
    original = module._write_json
    monkeypatch.setattr(module, "_write_json", lambda *_: (_ for _ in ()).throw(OSError("disk error")))
    with pytest.raises(OSError):
        manager.run()
    assert remaining(store) == {run_id}
    monkeypatch.setattr(module, "_write_json", original)
    assert manager.run()["pruned_reports"] == 1


def test_exact_id_and_hash_pruning_preserves_concurrent_changes_and_new_reports(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    changed = scan(store, monkeypatch, at=NOW - timedelta(days=4))
    untouched = scan(store, monkeypatch, at=NOW - timedelta(days=4, seconds=1))
    manager = maintenance(store, tmp_path)
    original = manager._prune_verified
    added = []

    def mutate_before_prune(plan, manifest):
        store.update_scan_result(changed, report(fingerprint="replacement"))
        added.append(scan(store, monkeypatch, at=NOW))
        return original(plan, manifest)

    monkeypatch.setattr(manager, "_prune_verified", mutate_before_prune)
    result = manager.run()
    assert result["pruned_reports"] == 1
    assert result["batches"][0]["changed_reports_preserved"] == 1
    assert remaining(store) == {changed, added[0]}
    assert untouched not in remaining(store)


def test_archive_corruption_blocks_pruning(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    run_id = scan(store, monkeypatch, at=NOW - timedelta(days=4))
    manager = maintenance(store, tmp_path)
    original = manager._prune_verified

    def corrupt(plan, manifest):
        path, _ = manager._archive_paths(plan)
        path.write_bytes(path.read_bytes() + b"tamper")
        return original(plan, manifest)

    monkeypatch.setattr(manager, "_prune_verified", corrupt)
    with pytest.raises(StorageMaintenanceError) as error:
        manager.run()
    assert error.value.code == "archive_checksum_mismatch"
    assert remaining(store) == {run_id}


def test_low_disk_space_preserves_reports_and_leaves_resumable_plan(tmp_path, monkeypatch):
    from signal_bot import storage_maintenance as module

    store = SignalStore(tmp_path / "db.sqlite3")
    run_id = scan(store, monkeypatch, at=NOW - timedelta(days=4))
    manager = maintenance(store, tmp_path)
    original = module.shutil.disk_usage
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 0})())
    with pytest.raises(StorageMaintenanceError) as error:
        manager.run()
    assert error.value.code == "insufficient_archive_space"
    assert remaining(store) == {run_id}
    monkeypatch.setattr(module.shutil, "disk_usage", original)
    assert manager.run()["pruned_reports"] == 1


def test_oversized_report_is_preserved_instead_of_violating_batch_memory_bound(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    run_id = scan(store, monkeypatch, at=NOW - timedelta(days=4), result=report(padding="x" * 2000))
    manager = maintenance(store, tmp_path, max_batch_bytes=1000)
    with pytest.raises(StorageMaintenanceError) as error:
        manager.run()
    assert error.value.code == "oversized_scan_archive"
    assert remaining(store) == {run_id}


def test_metrics_90_days_and_daily_year_have_independent_retention(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    for age in (4, 100, 400):
        scan(store, monkeypatch, at=NOW - timedelta(days=age))
    result = maintenance(store, tmp_path).run()
    assert result["pruned_reports"] == 3
    assert result["metrics_pruned"] == 2
    assert result["daily_summaries_pruned"] == 1
    assert result["status"]["metrics"]["per_scan_records"] == 1
    assert result["status"]["metrics"]["daily_records"] == 2


def test_retention_preserves_accounting_funding_dedup_research_and_pinned_replay_graph(tmp_path, monkeypatch):
    from test_paper import NOW as PAPER_NOW
    from test_paper import SYMBOL, opened, snapshot
    from test_replay_observability import capture

    from signal_bot.paper import PaperPolicy, PaperTracker
    from signal_bot.replay import ReplayStore
    from signal_bot.storage_backup import database_profile

    store = SignalStore(tmp_path / "db.sqlite3")
    replay = ReplayStore(store)
    snapshot_id = capture(replay)
    paper = PaperTracker(store, policy=PaperPolicy(fee_bps=0, slippage_bps=0), now_factory=lambda: PAPER_NOW)
    position_id = opened(paper, snapshot(replay_id=snapshot_id))
    paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=PAPER_NOW + timedelta(seconds=15), observed_at=PAPER_NOW + timedelta(seconds=15))
    paper.apply_funding(position_id, {"timestamp": PAPER_NOW + timedelta(seconds=10), "rate": ".001", "mark_price": 100, "source": "fixture settlement"}, observed_at=PAPER_NOW + timedelta(seconds=15))
    store.mark_alert_delivery("delivered-event", "sink", "alert", {"proof": True})
    store.record_backtest(request={"symbol": SYMBOL, "execution_timeframe": "15m"}, result={"research": True})
    scan(store, monkeypatch, at=NOW - timedelta(days=400))
    manager = maintenance(store, tmp_path, max_scan_reports=1, max_archive_bytes=1)
    with store._connection() as connection:
        before = database_profile(connection)
    result = manager.run()
    with store._connection() as connection:
        after = database_profile(connection)
    assert result["pruned_reports"] == 1
    assert result["expired_archives"] == 1
    assert after["protected_tables"] == before["protected_tables"]
    assert after["paper_balances"] == before["paper_balances"]
    assert store.alert_deliveries("delivered-event")["sink_ids"] == {"sink"}
    assert replay.replay(snapshot_id)["passed"]


def test_archive_expiration_never_touches_research_or_unregistered_files(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    scan(store, monkeypatch, at=NOW - timedelta(days=4))
    manager = maintenance(store, tmp_path)
    first = manager.run()["batches"][0]
    protected = tmp_path / "archives" / "research" / "important.jsonl.gz"
    protected.parent.mkdir()
    protected.write_bytes(b"protected experiment")
    unknown = Path(first["path"]).parent / "my-export.jsonl.gz"
    unknown.write_bytes(b"user export")
    manager.now_factory = lambda: NOW + timedelta(days=31)
    result = manager.run()
    assert result["expired_archives"] == 1
    assert not Path(first["path"]).exists()
    assert protected.read_bytes() == b"protected experiment"
    assert unknown.read_bytes() == b"user export"


def test_archive_byte_budget_includes_manifest_and_prunes_oldest_registered_archive(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    for i in range(2):
        scan(store, monkeypatch, at=NOW - timedelta(days=4, seconds=i), result=report(fingerprint=str(i)))
    manager = maintenance(store, tmp_path, batch_size=1)
    first = manager.run()["batches"][0]
    first_bytes = Path(first["path"]).stat().st_size + Path(first["manifest_path"]).stat().st_size
    manager.policy = replace(manager.policy, max_archive_bytes=first_bytes + 100)
    manager.now_factory = lambda: NOW + timedelta(seconds=1)
    second = manager.run()
    assert second["expired_archives"] >= 1
    assert not Path(first["path"]).exists()
    assert second["status"]["archives"]["registered_bytes"] <= manager.policy.max_archive_bytes


def test_expiration_resumes_if_only_one_archive_file_was_removed(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    scan(store, monkeypatch, at=NOW - timedelta(days=4))
    manager = maintenance(store, tmp_path)
    batch = manager.run()["batches"][0]
    with store._connection() as connection:
        connection.execute("UPDATE storage_archive_jobs SET state='expiring' WHERE archive_id=?", (batch["archive_id"],))
    Path(batch["path"]).unlink()
    result = manager.run()
    assert result["expired_archives"] == 1
    assert not Path(batch["manifest_path"]).exists()


def test_legacy_schema_backfill_preserves_rows_then_populates_compact_metrics(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE scans(run_id TEXT PRIMARY KEY,created_at TEXT NOT NULL,exchange_id TEXT NOT NULL,market_type TEXT NOT NULL,request_json TEXT NOT NULL,result_json TEXT NOT NULL)")
    connection.execute("INSERT INTO scans VALUES (?,?,?,?,?,?)", ("old", (NOW - timedelta(hours=1)).isoformat(), "kucoinfutures", "swap", "{}", json.dumps(report())))
    connection.commit()
    connection.close()
    store = SignalStore(path)
    manager = maintenance(store, tmp_path)
    assert manager.status()["scans"]["metadata_pending"] == 1
    result = manager.run()
    assert result["backfilled_reports"] == 1
    assert result["pruned_reports"] == 0
    assert remaining(store) == {"old"}
    assert result["status"]["metrics"]["per_scan_records"] == 1


def test_soft_database_budget_warns_without_setting_max_page_count_or_deleting_records(tmp_path, monkeypatch):
    store = SignalStore(tmp_path / "db.sqlite3")
    run_id = scan(store, monkeypatch)
    manager = maintenance(store, tmp_path, database_warning_bytes=1)
    with store._connection() as connection:
        before = connection.execute("PRAGMA max_page_count").fetchone()[0]
    result = manager.run()
    assert any(row["code"] == "database_soft_budget" for row in result["status"]["warnings"])
    assert remaining(store) == {run_id}
    with store._connection() as connection:
        assert connection.execute("PRAGMA max_page_count").fetchone()[0] == before


def test_maintenance_lease_prevents_overlapping_instances_and_recovers_after_expiry(tmp_path):
    store = SignalStore(tmp_path / "db.sqlite3")
    first, second = maintenance(store, tmp_path), maintenance(SignalStore(store.path), tmp_path)
    with first._lease():
        with pytest.raises(StorageMaintenanceError) as error:
            second.run()
        assert error.value.code == "storage_maintenance_busy"
    assert second.run()["pruned_reports"] == 0


def test_memory_status_and_fresh_noop_need_no_implicit_disk_destination(monkeypatch):
    store = SignalStore(":memory:")
    scan(store, monkeypatch)
    manager = StorageMaintenance(store, now_factory=lambda: NOW)
    assert manager.run()["pruned_reports"] == 0
    assert manager.status()["database"]["path"] == ":memory:"


@pytest.mark.parametrize("changes", ({"batch_size": 0}, {"batch_size": 2001}, {"max_scan_reports": True},
                                      {"scan_retention_hours": float("nan")}, {"metrics_retention_days": 1},
                                      {"daily_retention_days": 30}, {"staging_copies": 1.5}))
def test_invalid_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        StoragePolicy(**changes)
