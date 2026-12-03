from __future__ import annotations

import errno
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from signal_bot.storage import SignalStore
from signal_bot.storage_maintenance import (
    StorageMaintenance,
    StorageMaintenanceError,
    StoragePolicy,
)

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


def manager(tmp_path, *, now_factory=lambda: NOW):
    return StorageMaintenance(SignalStore(tmp_path / "live.sqlite3"), policy=StoragePolicy(minimum_free_bytes=1),
                              backup_dir=tmp_path / "recovery", now_factory=now_factory)


def test_online_backup_contains_committed_wal_and_restores_into_unused_destination(tmp_path):
    maintenance = manager(tmp_path)
    keeper = maintenance.store._new_connection()
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    try:
        maintenance.store.mark_alert("committed-in-wal", {"value": 42})
        assert Path(maintenance.store.path + "-wal").stat().st_size > 0
        backup = maintenance.backup()
        assert backup["created"]
        assert backup["integrity_check"] == "ok"
        assert not Path(backup["path"] + "-wal").exists()
        verified = maintenance.verify_backup(backup["path"], restore_to=tmp_path / "isolated" / "restored.sqlite3")
        assert verified["verified"] and verified["protected_records_match"]
        assert not verified["live_accounting_state_modified"]
        restored = sqlite3.connect(verified["restored_to"])
        try:
            assert json.loads(restored.execute("SELECT payload_json FROM alert_ledger WHERE alert_key='committed-in-wal'").fetchone()[0]) == {"value": 42}
        finally:
            restored.close()
    finally:
        keeper.close()


def test_backup_and_restore_fsync_use_writable_file_handles(tmp_path, monkeypatch):
    """Emulate Windows rejecting fsync on a read-only regular file handle."""
    from signal_bot import storage_backup

    maintenance = manager(tmp_path)
    maintenance.store.mark_alert("durable-record", {"value": 42})
    original_open, original_fsync = Path.open, storage_backup.os.fsync
    handles, flushed_files = {}, []

    def tracked_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        handles[stream.fileno()] = stream
        return stream

    def writable_fsync(descriptor):
        stream = handles.get(descriptor)
        if stream is not None and not stream.closed:
            if not stream.writable():
                raise OSError(errno.EBADF, "fsync requires a writable file handle")
            flushed_files.append(Path(stream.name))
        original_fsync(descriptor)

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr(storage_backup.os, "fsync", writable_fsync)
    backup = maintenance.backup(reason="manual")
    restored_to = tmp_path / "restored.sqlite3"
    verified = maintenance.verify_backup(backup["path"], restore_to=restored_to)
    assert verified["verified"] and verified["protected_records_match"]
    assert any(path.name.startswith("signal-stage-") and path.name.endswith(".sqlite3.partial") for path in flushed_files)
    assert restored_to in flushed_files


def test_backup_fsync_failure_is_not_published_or_recorded_as_success(tmp_path, monkeypatch):
    from signal_bot import storage_backup

    maintenance = manager(tmp_path)
    original_fsync = storage_backup.os.fsync
    failed = False

    def failing_fsync(descriptor):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError(errno.EIO, "durability flush failed")
        return original_fsync(descriptor)

    monkeypatch.setattr(storage_backup.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="durability flush failed"):
        maintenance.backup(reason="manual")
    assert failed
    assert maintenance.status()["last_successful_backup"] is None
    assert not list((tmp_path / "recovery").rglob("*.sqlite3"))
    assert not list((tmp_path / "recovery").rglob("*.manifest.json"))


def test_backup_reader_does_not_hold_store_writer_lock_and_is_read_only(tmp_path):
    maintenance = manager(tmp_path)
    with maintenance.store.backup_connection() as source:
        source.execute("BEGIN")
        source.execute("SELECT COUNT(*) FROM signals").fetchone()
        with ThreadPoolExecutor(max_workers=1) as workers:
            workers.submit(maintenance.store.mark_alert, "writer-progressed", {"ok": True}).result(timeout=2)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            source.execute("INSERT INTO alert_ledger VALUES ('bad','bad','{}')")
        source.execute("ROLLBACK")


def test_sqlite_backup_reader_does_not_include_uncommitted_data(tmp_path):
    maintenance = manager(tmp_path)
    writer = maintenance.store._new_connection()
    destination = sqlite3.connect(tmp_path / "snapshot.sqlite3")
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO alert_ledger VALUES ('uncommitted',?,'{}')", (NOW.isoformat(),))
        with maintenance.store.backup_connection() as source:
            source.backup(destination)
        assert destination.execute("SELECT COUNT(*) FROM alert_ledger WHERE alert_key='uncommitted'").fetchone()[0] == 0
        writer.execute("ROLLBACK")
    finally:
        writer.close()
        destination.close()


def test_paper_balances_pins_funding_and_alert_dedup_survive_backup_and_restore(tmp_path):
    from test_paper import NOW as PAPER_NOW
    from test_paper import SYMBOL, opened, snapshot
    from test_replay_observability import capture

    from signal_bot.paper import PaperPolicy, PaperTracker
    from signal_bot.replay import ReplayStore

    maintenance = manager(tmp_path)
    replay = ReplayStore(maintenance.store)
    replay_id = capture(replay)
    paper = PaperTracker(maintenance.store, policy=PaperPolicy(fee_bps=0, slippage_bps=0), now_factory=lambda: PAPER_NOW)
    position_id = opened(paper, snapshot(replay_id=replay_id))
    paper.observe_quote(SYMBOL, bid=100, ask=100, quote_timestamp=PAPER_NOW + timedelta(seconds=15), observed_at=PAPER_NOW + timedelta(seconds=15))
    paper.apply_funding(position_id, {"timestamp": PAPER_NOW + timedelta(seconds=10), "rate": ".001", "mark_price": "100", "source": "historical fixture"}, observed_at=PAPER_NOW + timedelta(seconds=15))
    maintenance.store.mark_alert_delivery("event", "sink", "alert", {"protected": True})
    before = paper.summary()
    backup = maintenance.backup(reason="preupgrade")
    verified = maintenance.verify_backup(backup["path"], restore_to=tmp_path / "restored.sqlite3", verify_replays=True)
    assert verified["replays"]["checked"] == 1
    assert verified["replays"]["passed"]
    restored_store = SignalStore(verified["restored_to"])
    restored_paper = PaperTracker.open_existing(restored_store, now_factory=lambda: PAPER_NOW)
    after = restored_paper.summary()
    for key in ("cash_equity_including_verified_funding", "conservative_budget_equity", "reserved_risk", "verified_funding_cashflow", "open_positions"):
        assert after[key] == before[key]
    assert restored_store.alert_deliveries("event")["sink_ids"] == {"sink"}
    assert restored_paper.positions()[0]["position_id"] == position_id
    assert restored_paper.positions()[0]["replay_evidence_available"]


@pytest.mark.parametrize("excluded", (False, True))
def test_backup_profile_matches_partial_exit_accounting_and_retains_excluded_risk(tmp_path, excluded):
    from test_paper import NOW as PAPER_NOW
    from test_paper import SYMBOL, opened, snapshot

    from signal_bot.paper import PaperPolicy, PaperTracker

    maintenance = manager(tmp_path)
    paper = PaperTracker(maintenance.store, policy=PaperPolicy(fee_bps=6, slippage_bps=0, exit_policy="scale_out_v1"), now_factory=lambda: PAPER_NOW)
    position_id = opened(paper, snapshot())
    paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=PAPER_NOW + timedelta(seconds=15), observed_at=PAPER_NOW + timedelta(seconds=15))
    position = paper.positions()[0]
    assert 0 < position["remaining_base_quantity"] < position["original_base_quantity"]
    assert position["realized_gross_pnl"] > 0
    assert position["realized_exit_fees"] > 0
    if excluded:
        paper.mark_monitoring_gap(observed_at=PAPER_NOW + timedelta(seconds=30))
        paper.exclude_unresolved(position_id, reason="missing sample fixture", source="test operator", observed_at=PAPER_NOW + timedelta(seconds=30))
    expected = paper.summary(observed_at=PAPER_NOW + timedelta(seconds=30))
    backup = maintenance.backup(reason="preupgrade")
    balances = backup["paper_balances"]["default"]
    for key in ("cash_equity_including_verified_funding", "conservative_budget_equity", "partial_realized_before_entry_fees", "reserved_risk", "gross_notional_reserved"):
        assert float(balances[key]) == pytest.approx(expected[key])
    assert Decimal(balances["cash_equity_including_verified_funding"]) == Decimal("10000.032776")
    assert balances["administratively_excluded_positions"] == int(excluded)
    if excluded:
        assert balances["unresolved_positions"] == 1
        assert Decimal(balances["reserved_risk"]) > 0
    verified = maintenance.verify_backup(backup["path"], restore_to=tmp_path / "partial-restored.sqlite3")
    assert verified["paper_balances"]["default"] == balances


@pytest.mark.parametrize("target", ("live", "existing", "sidecar", "backup"))
def test_restore_never_overwrites_live_or_existing_files(tmp_path, target):
    maintenance = manager(tmp_path)
    backup = maintenance.backup()
    destination = {"live": Path(maintenance.store.path), "backup": Path(backup["path"])}.get(target, tmp_path / "restore.sqlite3")
    if target == "existing":
        destination.write_bytes(b"preserve me")
    elif target == "sidecar":
        Path(str(destination) + "-wal").write_bytes(b"preserve journal")
    before = destination.read_bytes() if destination.exists() else None
    with pytest.raises(StorageMaintenanceError):
        maintenance.verify_backup(backup["path"], restore_to=destination)
    assert (destination.read_bytes() if destination.exists() else None) == before


@pytest.mark.parametrize("tamper", ("database", "manifest"))
def test_backup_corruption_or_manifest_tampering_fails_before_restore(tmp_path, tamper):
    maintenance = manager(tmp_path)
    backup = maintenance.backup()
    path = Path(backup["path"] if tamper == "database" else backup["manifest_path"])
    if tamper == "database":
        with path.open("ab") as stream:
            stream.write(b"corruption")
    else:
        data = json.loads(path.read_text())
        data["sha256"] = "0" * 64
        path.write_text(json.dumps(data))
    with pytest.raises(StorageMaintenanceError) as error:
        maintenance.verify_backup(backup["path"], restore_to=tmp_path / "restore.sqlite3")
    assert error.value.code in ("backup_checksum_mismatch", "manifest_checksum_mismatch")
    assert not (tmp_path / "restore.sqlite3").exists()


def test_daily_idempotency_and_status_due_follow_utc_dates(tmp_path):
    clock = [NOW]
    maintenance = manager(tmp_path, now_factory=lambda: clock[0])
    assert maintenance.status()["backup_due"]
    first = maintenance.backup()
    assert first["created"]
    second = maintenance.backup()
    assert not second["created"]
    assert second["path"] == first["path"]
    assert not maintenance.status()["backup_due"]
    assert maintenance.status()["last_successful_backup"]["created_at"] == NOW.isoformat()
    maintenance.verify_backup(first["path"])
    assert maintenance.status()["last_verified_restore"]["verified"]
    clock[0] += timedelta(days=1)
    assert maintenance.status()["backup_due"]
    assert maintenance.backup()["created"]


def test_daily_weekly_preupgrade_retention_and_small_staging(tmp_path):
    clock = [NOW]
    maintenance = manager(tmp_path, now_factory=lambda: clock[0])
    for index in range(10):
        clock[0] = NOW + timedelta(days=index * 7)
        maintenance.backup()
    for _index in range(3):
        clock[0] += timedelta(seconds=1)
        maintenance.backup(reason="preupgrade")
    with maintenance.store._connection() as connection:
        counts = {row[0]: row[1] for row in connection.execute("SELECT kind,COUNT(*) FROM storage_backups WHERE state='verified' GROUP BY kind")}
    assert counts == {"daily": 7, "weekly": 4, "preupgrade": 2}
    assert len(list((tmp_path / "recovery" / "daily").glob("*.sqlite3"))) == 7
    assert len(list((tmp_path / "recovery" / "weekly").glob("*.sqlite3"))) == 4
    assert len(list(maintenance.staging_dir.glob("*.sqlite3"))) == 1


def test_backup_works_on_destination_without_hard_link_support(tmp_path, monkeypatch):
    from signal_bot import storage_backup

    maintenance = manager(tmp_path)
    monkeypatch.setattr(storage_backup.os, "link", lambda *_: (_ for _ in ()).throw(OSError(errno.EOPNOTSUPP, "unsupported")))
    backup = maintenance.backup()
    assert maintenance.verify_backup(backup["path"])["verified"]


def test_memory_store_can_back_up_only_with_an_explicit_destination(tmp_path):
    maintenance = StorageMaintenance(SignalStore(":memory:"), policy=StoragePolicy(minimum_free_bytes=1), now_factory=lambda: NOW)
    with pytest.raises(StorageMaintenanceError) as error:
        maintenance.backup()
    assert error.value.code == "backup_destination_required"
    maintenance.store.mark_alert("embedded", {"ok": True})
    backup = maintenance.backup(destination=tmp_path / "recovery")
    assert maintenance.verify_backup(backup["path"])["verified"]


def test_failed_destination_publication_keeps_staging_bounded_and_is_not_success(tmp_path, monkeypatch):
    from signal_bot import storage_backup

    maintenance = manager(tmp_path)
    monkeypatch.setattr(storage_backup, "_publish_copy", lambda *_: (_ for _ in ()).throw(OSError("destination unavailable")))
    for _ in range(3):
        with pytest.raises(OSError, match="destination unavailable"):
            maintenance.backup(reason="manual")
        assert len(list(maintenance.staging_dir.glob("*.sqlite3"))) == 1
    assert maintenance.status()["last_successful_backup"] is None


def test_protected_research_blob_is_included_in_financial_backup_profile(tmp_path):
    maintenance = manager(tmp_path)
    with maintenance.store._connection() as connection:
        connection.execute("CREATE TABLE research_campaign_files (campaign_id TEXT PRIMARY KEY,payload BLOB NOT NULL)")
        connection.execute("INSERT INTO research_campaign_files VALUES (?,?)", ("frozen-inputs", b"compressed immutable evidence"))
    backup = maintenance.backup()
    manifest = json.loads(Path(backup["manifest_path"]).read_text())
    assert manifest["profile"]["protected_tables"]["research_campaign_files"]["rows"] == 1
    verified = maintenance.verify_backup(backup["path"], restore_to=tmp_path / "research-restored.sqlite3")
    restored = sqlite3.connect(verified["restored_to"])
    try:
        assert restored.execute("SELECT payload FROM research_campaign_files").fetchone()[0] == b"compressed immutable evidence"
    finally:
        restored.close()
