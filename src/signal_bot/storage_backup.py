"""Consistent online backups and isolated restoration verification.

This module never copies a live SQLite file as its backup mechanism. SQLite's
online backup API creates a standalone, integrity-checked snapshot first; only
that completed snapshot is copied to recovery destinations.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import time
import zlib
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .storage_maintenance import (
    StorageMaintenanceError,
    _file_hash,
    _manifest,
    _read_manifest,
    _sync_directory,
    _write_json,
)
from .storage_metrics import canonical, utc_timestamp


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _readonly(path: Path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    return connection


def _logical_value(value):
    return {"blob_sha256": hashlib.sha256(value).hexdigest(), "bytes": len(value)} if isinstance(value, bytes) else value


def _paper_balances(connection, tables: set[str]) -> dict:
    if not {"paper_accounts", "paper_positions"}.issubset(tables):
        return {}
    from .paper import paper_account_balances

    result = {}
    for account in connection.execute("SELECT account_id,assumed_equity FROM paper_accounts ORDER BY account_id"):
        positions = [json.loads(row[0]) for row in connection.execute("SELECT payload_json FROM paper_positions WHERE account_id=?", (account[0],))]
        balances = paper_account_balances(positions, account[1])
        active = balances["active"]
        result[account[0]] = {"assumed_equity": str(Decimal(account[1])), "cash_equity_including_verified_funding": str(balances["cash_equity"]),
            "conservative_budget_equity": str(balances["budget_equity"]), "marked_equity": str(balances["marked_equity"]),
            "closed_pnl_before_funding": str(balances["realized_before_funding"]),
            "partial_realized_before_entry_fees": str(balances["partial_realized_before_entry_fees"]),
            "verified_funding_cashflow": str(balances["funding"]), "reserved_risk": str(balances["reserved_risk"]),
            "gross_notional_reserved": str(balances["gross_notional"]),
            "positions": len(positions), "open_positions": sum(position["status"] == "open" for position in active),
            "unresolved_positions": sum(position["status"] in ("unresolved", "excluded_unresolved") for position in active),
            "administratively_excluded_positions": sum(position["status"] == "excluded_unresolved" for position in active),
            "closed_positions": sum(position["status"] == "closed" for position in positions)}
    return result


def database_profile(connection) -> dict:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    counts = {name: connection.execute(f"SELECT COUNT(*) FROM {_identifier(name)}").fetchone()[0] for name in sorted(tables)}
    protected = {}
    for name in sorted(tables):
        if name not in {"signals", "datasets", "backtests", "decision_snapshots"} and not name.startswith(("paper_", "alert_", "replay_", "monitor_", "research_")):
            continue
        info = connection.execute(f"PRAGMA table_info({_identifier(name)})").fetchall()
        primary = [row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]]
        order = ",".join(_identifier(value) for value in primary) if primary else "rowid"
        digest = hashlib.sha256()
        for row in connection.execute(f"SELECT * FROM {_identifier(name)} ORDER BY {order}"):
            digest.update((canonical({key: _logical_value(row[key]) for key in row.keys()}) + "\n").encode())
        protected[name] = {"rows": counts[name], "sha256": digest.hexdigest()}
    schema = [list(row) for row in connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
    return {"table_counts": counts, "protected_tables": protected, "paper_balances": _paper_balances(connection, tables),
            "schema_sha256": hashlib.sha256(canonical(schema).encode()).hexdigest()}


def _integrity(connection) -> None:
    results = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if results != ["ok"]:
        raise StorageMaintenanceError("backup_integrity_failed", f"SQLite integrity check failed: {results[:5]}")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise StorageMaintenanceError("backup_foreign_key_failure", "Backup contains an invalid foreign-key dependency.")


def _exclusive_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with source.open("rb") as incoming, destination.open("xb") as outgoing:
            created = True
            shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        _sync_directory(destination.parent)
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
        raise


def _publish_copy(source: Path, path: Path, metadata: dict) -> dict:
    if path.exists():
        raise StorageMaintenanceError("backup_destination_exists", "Backup destination already exists; it will not be overwritten.")
    temporary = path.with_name(path.name + ".partial")
    _exclusive_copy(source, temporary)
    try:
        if _file_hash(temporary) != metadata["sha256"]:
            raise StorageMaintenanceError("backup_copy_checksum_mismatch", "Backup destination copy failed checksum verification.")
        # link is an atomic, no-overwrite publication in the destination folder.
        try:
            os.link(temporary, path)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV):
                raise
            # exFAT and some mounted backup destinations do not support hard
            # links. An exclusive copy is still safe: the manifest is published
            # only after this completed file has been fsynced and verified.
            _exclusive_copy(temporary, path)
            if _file_hash(path) != metadata["sha256"]:
                path.unlink(missing_ok=True)
                raise StorageMaintenanceError("backup_copy_checksum_mismatch", "Backup destination copy failed checksum verification.") from exc
        temporary.unlink()
        _sync_directory(path.parent)
        manifest = _manifest(metadata)
        _write_json(path.with_suffix(path.suffix + ".manifest.json"), manifest)
        return manifest
    finally:
        temporary.unlink(missing_ok=True)


def _remember(maintenance, path: Path, manifest: dict) -> None:
    with maintenance.store._connection() as connection:
        connection.execute("INSERT INTO storage_backups VALUES (?,?,?,?,?,?)",
                           (manifest["backup_id"], manifest["created_at"], manifest["kind"], str(path), "verified", canonical(manifest)))


def _prune_backups(maintenance) -> int:
    limits = {"daily": maintenance.policy.daily_backups, "weekly": maintenance.policy.weekly_backups,
              "preupgrade": maintenance.policy.preupgrade_backups, "manual": maintenance.policy.daily_backups}
    with maintenance.store._connection() as connection:
        rows = connection.execute("SELECT backup_id,kind,path,manifest_json FROM storage_backups WHERE state='verified' ORDER BY created_at DESC,backup_id DESC").fetchall()
    retained, removed = {}, 0
    for row in rows:
        kind = row["kind"]
        retained[kind] = retained.get(kind, 0) + 1
        if retained[kind] <= limits.get(kind, maintenance.policy.daily_backups):
            continue
        path = Path(row["path"])
        metadata = json.loads(row["manifest_json"])
        expected_name = f"signal-backup-{row['backup_id']}.sqlite3"
        if path.name != expected_name or path.resolve() == Path(maintenance.store.path).resolve():
            raise StorageMaintenanceError("unsafe_backup_retention_path", "A registered backup does not have its owned recovery filename.")
        manifest_path = path.with_suffix(path.suffix + ".manifest.json")
        if path.exists():
            if _file_hash(path) != metadata["sha256"]:
                raise StorageMaintenanceError("changed_backup_preserved", "An old backup changed since verification and was preserved for review.")
            path.unlink()
        manifest_path.unlink(missing_ok=True)
        _sync_directory(path.parent)
        with maintenance.store._connection() as connection:
            connection.execute("UPDATE storage_backups SET state='expired' WHERE backup_id=?", (row["backup_id"],))
        removed += 1
    return removed


def _clean_staging(directory: Path, *, keep: int) -> None:
    completed = sorted(directory.glob("signal-stage-*.sqlite3"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in completed[keep:]:
        path.unlink()
        path.with_suffix(path.suffix + ".manifest.json").unlink(missing_ok=True)
    _sync_directory(directory)


def create_backup(maintenance, *, reason: str, destination: str | Path | None) -> dict:
    if reason not in {"daily", "preupgrade", "manual"}:
        raise ValueError("Backup reason must be daily, preupgrade, or manual.")
    destination = Path(destination).resolve() if destination is not None else maintenance.backup_dir
    if destination is None:
        raise StorageMaintenanceError("backup_destination_required", "Choose a backup destination for the in-memory store.")
    destination.mkdir(parents=True, exist_ok=True)
    now = maintenance._now()
    # Daily scheduling is idempotent, but a new explicit destination still gets
    # its own recovery point. Pre-upgrade copies are always distinct.
    with maintenance.store._connection() as connection:
        history = connection.execute("SELECT path,manifest_json FROM storage_backups WHERE kind='daily' AND state='verified' ORDER BY created_at DESC").fetchall()
    if reason == "daily":
        for row in history:
            existing = json.loads(row[1])
            path = Path(row[0])
            if (utc_timestamp(existing["created_at"]).date() == now.date() and path.parent == destination / "daily" and path.is_file()
                    and _file_hash(path) == existing["sha256"] and _read_manifest(path.with_suffix(path.suffix + ".manifest.json")) == existing):
                return {"created": False, "path": str(path), "manifest_path": str(path.with_suffix(path.suffix + ".manifest.json")),
                        "created_at": existing["created_at"], "sha256": existing["sha256"], "bytes": existing["bytes"], "reason": reason,
                        "message": "A verified daily recovery point already exists for this UTC date and destination."}
    staging = maintenance.staging_dir or destination / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    with maintenance.store._connection() as connection:
        source_bytes = connection.execute("PRAGMA page_count").fetchone()[0] * connection.execute("PRAGMA page_size").fetchone()[0]
    with maintenance.store._connection() as connection:
        weekly_rows = connection.execute("SELECT path,manifest_json FROM storage_backups WHERE kind='weekly' AND state='verified'").fetchall()
    week = now.strftime("%G-W%V")
    weekly_due = reason == "daily" and not any(json.loads(row[1]).get("week") == week and Path(row[0]).parent == destination / "weekly" and Path(row[0]).is_file() for row in weekly_rows)
    requirements = {}
    for directory, copies in ((staging, 1), (destination, 2 if weekly_due else 1)):
        device = directory.stat().st_dev
        prior = requirements.get(device, (directory, 0))
        requirements[device] = (directory, prior[1] + copies * source_bytes)
    for directory, needed in requirements.values():
        if shutil.disk_usage(directory).free < maintenance.policy.minimum_free_bytes + needed:
            raise StorageMaintenanceError("insufficient_backup_space", "Insufficient free space for a consistent backup and the configured reserve.")
    backup_id = uuid4().hex
    stage = staging / f"signal-stage-{backup_id}.sqlite3"
    temporary = stage.with_suffix(stage.suffix + ".partial")
    started = time.monotonic()
    deadline = started + maintenance.policy.backup_timeout_seconds

    def check_time(*_):
        if time.monotonic() > deadline:
            raise StorageMaintenanceError("backup_deadline_exceeded", "Online backup exceeded its time budget; the live database was not modified.")

    target = sqlite3.connect(temporary, isolation_level=None)
    target.row_factory = sqlite3.Row
    try:
        target.execute("PRAGMA synchronous=FULL")
        with maintenance.store.backup_connection() as source:
            # Do not write lease heartbeats during this API call: modifying the
            # source between steps can repeatedly restart SQLite's snapshot.
            source.backup(target, pages=256, progress=check_time, sleep=.05)
        check_time()
        target.execute("PRAGMA journal_mode=DELETE")
        _integrity(target)
        profile = database_profile(target)
        check_time()
    except Exception:
        target.close()
        temporary.unlink(missing_ok=True)
        Path(str(temporary) + "-wal").unlink(missing_ok=True)
        Path(str(temporary) + "-shm").unlink(missing_ok=True)
        raise
    else:
        target.close()
    # Windows requires a writable handle for fsync; r+b preserves the completed
    # SQLite snapshot while allowing the durability flush before publication.
    with temporary.open("r+b") as stream:
        os.fsync(stream.fileno())
    os.replace(temporary, stage)
    _sync_directory(staging)
    maintenance._renew_lease()
    metadata = {"schema_version": 1, "kind": reason, "format": "sqlite_online_backup", "backup_id": backup_id,
                "created_at": now.isoformat(), "source_path": maintenance.store.path, "sqlite_version": sqlite3.sqlite_version,
                "sha256": _file_hash(stage), "bytes": stage.stat().st_size, "integrity_check": "ok",
                "foreign_key_check": "ok", "profile": profile}
    _write_json(stage.with_suffix(stage.suffix + ".manifest.json"), _manifest(metadata))
    path = destination / reason / f"signal-backup-{backup_id}.sqlite3"
    manifest = _publish_copy(stage, path, metadata)
    _remember(maintenance, path, manifest)
    weekly_path = None
    if weekly_due:
        weekly_id = uuid4().hex
        weekly_path = destination / "weekly" / f"signal-backup-{weekly_id}.sqlite3"
        weekly_manifest = _publish_copy(stage, weekly_path, {**metadata, "kind": "weekly", "backup_id": weekly_id, "week": week})
        _remember(maintenance, weekly_path, weekly_manifest)
    removed = _prune_backups(maintenance)
    _clean_staging(staging, keep=maintenance.policy.staging_copies)
    same_device = maintenance.store.path != ":memory:" and Path(maintenance.store.path).stat().st_dev == destination.stat().st_dev
    return {"created": True, "path": str(path), "manifest_path": str(path.with_suffix(path.suffix + ".manifest.json")),
            "created_at": metadata["created_at"], "sha256": metadata["sha256"], "bytes": metadata["bytes"], "reason": reason,
            "weekly_path": str(weekly_path) if weekly_path else None, "expired_backups": removed,
            "elapsed_seconds": time.monotonic() - started, "integrity_check": "ok", "paper_balances": profile["paper_balances"],
            "same_device_as_database": same_device, "warning": "This destination shares the database device; use another physical disk or a backed-up destination for device-failure recovery." if same_device else None}


def _verify_replays(connection, *, limit: int) -> dict:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"replay_pins", "decision_snapshots", "replay_frames"}.issubset(tables):
        return {"requested": True, "pinned_snapshots": 0, "checked": 0, "remaining_unchecked": 0, "results": []}
    from .replay import replay_snapshot

    count = connection.execute("SELECT COUNT(DISTINCT snapshot_id) FROM replay_pins").fetchone()[0]
    snapshots = connection.execute("SELECT DISTINCT snapshot_id FROM replay_pins ORDER BY snapshot_id LIMIT ?", (limit,)).fetchall()
    results = []
    for row in snapshots:
        snapshot_id = row[0]
        saved = connection.execute("SELECT payload_json FROM decision_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if saved is None:
            raise StorageMaintenanceError("backup_replay_missing", "A pinned replay snapshot is missing.")
        payload = json.loads(saved[0])
        frames = {}
        for timeframe, digest in payload["frames"].items():
            stored = connection.execute("SELECT payload_z FROM replay_frames WHERE sha256=?", (digest,)).fetchone()
            if stored is None:
                raise StorageMaintenanceError("backup_replay_frame_missing", "Pinned replay candle evidence is missing.")
            frames[timeframe] = json.loads(zlib.decompress(stored[0]))
        outcome = replay_snapshot({"snapshot_id": snapshot_id, **payload, "frame_data": frames})
        results.append(outcome)
    return {"requested": True, "pinned_snapshots": count, "checked": len(results), "remaining_unchecked": max(0, count - len(results)),
            "passed": all(row["passed"] for row in results), "results": results}


def validate_restore_destination(maintenance, path: str | Path, restore_to: str | Path | None) -> None:
    path = Path(path).resolve()
    if maintenance.store.path != ":memory:" and path == Path(maintenance.store.path).resolve():
        raise StorageMaintenanceError("live_database_not_backup", "Verify a completed backup, not the active database file.")
    if restore_to is not None:
        restored = Path(restore_to).resolve()
        if restored == path or maintenance.store.path != ":memory:" and restored == Path(maintenance.store.path).resolve():
            raise StorageMaintenanceError("unsafe_restore_destination", "Restoration requires a separate, unused destination.")
        if restored.exists() or any(Path(str(restored) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise StorageMaintenanceError("restore_destination_exists", "Restore destination or SQLite sidecars already exist; nothing was overwritten.")


def verify_backup(maintenance, *, path: str | Path, restore_to: str | Path | None, verify_replays: bool) -> dict:
    validate_restore_destination(maintenance, path, restore_to)
    path = Path(path).resolve()
    if maintenance.store.path != ":memory:" and path == Path(maintenance.store.path).resolve():
        raise StorageMaintenanceError("live_database_not_backup", "Verify a completed backup, not the active database file.")
    manifest = _read_manifest(path.with_suffix(path.suffix + ".manifest.json"))
    if manifest.get("format") != "sqlite_online_backup" or manifest.get("schema_version") != 1:
        raise StorageMaintenanceError("invalid_backup_manifest", "Unsupported backup format or schema.")
    if path.stat().st_size != manifest["bytes"] or _file_hash(path) != manifest["sha256"]:
        raise StorageMaintenanceError("backup_checksum_mismatch", "Backup file does not match its verified checksum.")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise StorageMaintenanceError("backup_has_live_sidecars", "A completed backup must be a standalone database without live journal files.")
    restored = None
    if restore_to is not None:
        restored = Path(restore_to).resolve()
        if restored == path or maintenance.store.path != ":memory:" and restored == Path(maintenance.store.path).resolve():
            raise StorageMaintenanceError("unsafe_restore_destination", "Restoration requires a separate, unused destination.")
        if restored.exists() or any(Path(str(restored) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise StorageMaintenanceError("restore_destination_exists", "Restore destination or SQLite sidecars already exist; nothing was overwritten.")
        restored.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(restored.parent).free < maintenance.policy.minimum_free_bytes + manifest["bytes"]:
            raise StorageMaintenanceError("insufficient_restore_space", "Insufficient free space for an isolated restore and the configured reserve.")
        _exclusive_copy(path, restored)
        if _file_hash(restored) != manifest["sha256"]:
            raise StorageMaintenanceError("restore_checksum_mismatch", "Isolated restored copy failed checksum verification.")
    checked_path = restored or path
    connection = _readonly(checked_path)
    try:
        _integrity(connection)
        profile = database_profile(connection)
        if profile != manifest["profile"]:
            raise StorageMaintenanceError("backup_profile_mismatch", "Restored table counts, protected records, or paper balances differ from the backup manifest.")
        replays = _verify_replays(connection, limit=maintenance.policy.max_verified_replays) if verify_replays else {"requested": False}
    finally:
        connection.close()
    result = {"verified": not verify_replays or replays.get("passed", True), "verified_at": maintenance._now().isoformat(),
              "path": str(path), "restored_to": str(restored) if restored else None, "integrity_check": "ok",
              "foreign_key_check": "ok", "sha256": manifest["sha256"], "table_counts": profile["table_counts"],
              "paper_balances": profile["paper_balances"], "protected_records_match": True, "replays": replays,
              "live_accounting_state_modified": False, "verification_receipt_recorded": True}
    with maintenance.store._connection() as writer:
        writer.execute("INSERT INTO storage_maintenance_state VALUES ('last_backup_verification',?) ON CONFLICT(name) DO UPDATE SET payload_json=excluded.payload_json", (canonical(result),))
    return result
