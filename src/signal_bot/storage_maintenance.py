"""Bounded SQLite retention with verified, resumable diagnostic archives.

Only routine scans/metrics/summaries are pruned here. Accounting, deduplication,
research, replay pins and their dependent records are deliberately outside this
retention set. A raw diagnostic archive samples stable daily decision states;
its manifest explicitly distinguishes full reports from compact-only records.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Any
from uuid import uuid4

from .storage import SignalStore, sqlite_runtime_health
from .storage_metrics import (
    archive_signature,
    canonical,
    compact_scan,
    epoch_ms,
    upsert_scan_metrics,
    utc_timestamp,
)

_ARCHIVE_SELECTION = "one full report per UTC day and stable decision/configuration state within each self-contained batch; repeated routine states retain compact metrics and original row hashes"
_SCAN_COLUMNS = ("run_id", "created_at", "exchange_id", "market_type", "request_json", "result_json")


class StorageMaintenanceError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class StoragePolicy:
    scan_retention_hours: float = 72
    max_scan_reports: int = 20000
    max_scan_payload_bytes: int = 2 * 1024**3
    metrics_retention_days: int = 90
    daily_retention_days: int = 365
    archive_retention_days: int = 30
    max_archive_bytes: int = 10 * 1024**3
    database_warning_bytes: int = 5 * 1024**3
    minimum_free_bytes: int = 256 * 1024**2
    batch_size: int = 250
    max_batch_bytes: int = 64 * 1024**2
    maintenance_timeout_seconds: float = 30
    backup_timeout_seconds: float = 120
    daily_backups: int = 7
    weekly_backups: int = 4
    preupgrade_backups: int = 2
    staging_copies: int = 1
    max_verified_replays: int = 20

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite.")
            if name not in {"scan_retention_hours", "maintenance_timeout_seconds", "backup_timeout_seconds"} and not isinstance(value, int):
                raise ValueError(f"{name} must be an integer.")
        if self.batch_size > 2000:
            raise ValueError("batch_size cannot exceed 2000.")
        if self.metrics_retention_days * 24 < self.scan_retention_hours or self.daily_retention_days < self.metrics_retention_days:
            raise ValueError("Metric retention must cover scan retention, and daily retention must cover metrics.")


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_directory(path: Path) -> None:
    # Windows does not expose POSIX directory fsync through os.open. Files are
    # fsynced on both platforms before same-directory atomic publication.
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_name(path.name + ".partial")
    with temporary.open("wb") as stream:
        stream.write(canonical(payload).encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_directory(path.parent)


def _manifest(payload: dict) -> dict:
    return {**payload, "manifest_sha256": hashlib.sha256(canonical(payload).encode()).hexdigest()}


def _read_manifest(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    checksum = payload.pop("manifest_sha256", None)
    if checksum != hashlib.sha256(canonical(payload).encode()).hexdigest():
        raise StorageMaintenanceError("manifest_checksum_mismatch", "Storage manifest checksum does not match.")
    return {**payload, "manifest_sha256": checksum}


def _scan_hash(row) -> str:
    return hashlib.sha256(canonical({key: row[key] for key in _SCAN_COLUMNS}).encode()).hexdigest()


def _size(path: Path | None) -> int:
    return path.stat().st_size if path is not None and path.is_file() else 0


class StorageMaintenance:
    def __init__(self, store: SignalStore, *, policy: StoragePolicy | None = None,
                 archive_dir: str | Path | None = None, backup_dir: str | Path | None = None,
                 now_factory=None) -> None:
        self.store, self.policy = store, policy or StoragePolicy()
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        base = None if store.path == ":memory:" else Path(store.path).resolve().parent / f"{Path(store.path).stem}_maintenance"
        self.archive_dir = Path(archive_dir).resolve() if archive_dir is not None else base / "archives" if base else None
        self.backup_dir = Path(backup_dir).resolve() if backup_dir is not None else base / "backups" if base else None
        self.staging_dir = base / "staging" if base else None
        self._lease_state = threading.local()
        self._initialize()

    def _now(self) -> datetime:
        return utc_timestamp(self.now_factory())

    def _initialize(self) -> None:
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("""CREATE TABLE IF NOT EXISTS storage_archive_jobs (
                    archive_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, state TEXT NOT NULL,
                    plan_json TEXT NOT NULL, manifest_json TEXT, pruned_count INTEGER NOT NULL DEFAULT 0,
                    changed_count INTEGER NOT NULL DEFAULT 0)""")
                connection.execute("CREATE INDEX IF NOT EXISTS idx_archive_jobs_state ON storage_archive_jobs(state,created_at)")
                connection.execute("""CREATE TABLE IF NOT EXISTS storage_archive_samples (
                    day_utc TEXT NOT NULL, signature TEXT NOT NULL, archive_id TEXT NOT NULL,run_id TEXT NOT NULL,
                    PRIMARY KEY(day_utc,signature)) WITHOUT ROWID""")
                connection.execute("""CREATE TABLE IF NOT EXISTS storage_maintenance_leases (
                    name TEXT PRIMARY KEY,owner TEXT NOT NULL,expires_at_ms INTEGER NOT NULL)""")
                connection.execute("CREATE TABLE IF NOT EXISTS storage_maintenance_state (name TEXT PRIMARY KEY,payload_json TEXT NOT NULL)")
                connection.execute("""CREATE TABLE IF NOT EXISTS storage_backups (
                    backup_id TEXT PRIMARY KEY,created_at TEXT NOT NULL,kind TEXT NOT NULL,
                    path TEXT NOT NULL,state TEXT NOT NULL,manifest_json TEXT NOT NULL)""")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @contextmanager
    def _lease(self):
        owner = uuid4().hex
        now_ms = epoch_ms(self._now())
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute("SELECT owner,expires_at_ms FROM storage_maintenance_leases WHERE name='storage' ").fetchone()
                if existing and existing["expires_at_ms"] > now_ms:
                    raise StorageMaintenanceError("storage_maintenance_busy", "Another storage maintenance operation holds the lease.")
                connection.execute("INSERT INTO storage_maintenance_leases VALUES ('storage',?,?) ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,expires_at_ms=excluded.expires_at_ms", (owner, now_ms + 300000))
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        self._lease_state.owner = owner
        try:
            yield
        finally:
            with self.store._connection() as connection:
                connection.execute("DELETE FROM storage_maintenance_leases WHERE name='storage' AND owner=?", (owner,))
            self._lease_state.owner = None

    def _renew_lease(self, connection=None) -> None:
        if connection is None:
            with self.store._connection() as active:
                self._renew_lease(active)
            return
        cursor = connection.execute("UPDATE storage_maintenance_leases SET expires_at_ms=? WHERE name='storage' AND owner=?",
                                    (epoch_ms(self._now()) + 300000, getattr(self._lease_state, "owner", None)))
        if cursor.rowcount != 1:
            raise StorageMaintenanceError("storage_lease_lost", "Storage maintenance lease was replaced; no rows were pruned.")

    def status(self) -> dict[str, Any]:
        now = self._now()
        cutoff = epoch_ms(now - timedelta(hours=self.policy.scan_retention_hours))
        with self.store._connection() as connection:
            connection.execute("BEGIN")
            try:
                scans = connection.execute("SELECT COUNT(*) AS count,COALESCE(SUM(payload_bytes),0) AS payload_bytes,SUM(created_at_ms IS NULL OR payload_bytes IS NULL OR metrics_indexed=0) AS unindexed,MIN(created_at_ms) AS oldest_ms,MAX(created_at_ms) AS newest_ms,SUM(created_at_ms < ?) AS overdue FROM scans", (cutoff,)).fetchone()
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                synchronous = connection.execute("PRAGMA synchronous").fetchone()[0]
                page_size = connection.execute("PRAGMA page_size").fetchone()[0]
                pages = connection.execute("PRAGMA page_count").fetchone()[0]
                free_pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
                metric_count = connection.execute("SELECT COUNT(*) FROM scan_metrics").fetchone()[0]
                daily_count = connection.execute("SELECT COUNT(*) FROM scan_daily").fetchone()[0]
                summaries = [{"day_utc": row[0], "exchange_id": row[1], "market_type": row[2], "workload_hash": row[3], **json.loads(row[4])}
                             for row in connection.execute("SELECT * FROM scan_daily ORDER BY day_utc DESC LIMIT 14")]
                jobs = connection.execute("SELECT state,COUNT(*) AS count FROM storage_archive_jobs GROUP BY state").fetchall()
                archives = connection.execute("SELECT plan_json,manifest_json FROM storage_archive_jobs WHERE state IN ('pruned','expiring')").fetchall()
                backups = connection.execute("SELECT created_at,kind,path,manifest_json FROM storage_backups WHERE state='verified' ORDER BY created_at DESC,CASE kind WHEN 'weekly' THEN 1 ELSE 0 END,backup_id DESC").fetchall()
                verification = connection.execute("SELECT payload_json FROM storage_maintenance_state WHERE name='last_backup_verification'").fetchone()
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        database = None if self.store.path == ":memory:" else Path(self.store.path).resolve()
        wal = Path(str(database) + "-wal") if database else None
        parent = database.parent if database else self.archive_dir or self.backup_dir
        free_bytes = shutil.disk_usage(parent).free if parent is not None and parent.exists() else None
        runtime = sqlite_runtime_health()
        warnings = []
        physical_bytes = _size(database) + _size(wal)
        if not runtime["wal_fix_available"]:
            warnings.append({"code": "sqlite_wal_fix_missing", "message": f"SQLite {runtime['version']} is not verified to include the WAL-reset fix; use {runtime['recommended_version']}."})
        if physical_bytes >= self.policy.database_warning_bytes:
            warnings.append({"code": "database_soft_budget", "message": "Database plus WAL exceeds the soft storage budget; protected records are not automatically deleted."})
        if free_bytes is not None and free_bytes < self.policy.minimum_free_bytes:
            warnings.append({"code": "low_disk_space", "message": "Free disk space is below the configured reserve."})
        if scans["unindexed"]:
            warnings.append({"code": "legacy_scan_metadata_pending", "message": "Legacy reports require bounded metadata backfill; payload-byte accounting is incomplete until it finishes."})
        archived_bytes = sum(sum(_size(path) for path in self._archive_paths(json.loads(row[0]))) for row in archives)
        last_backup = next(({"created_at": row[0], "kind": row[1], "path": row[2], "sha256": json.loads(row[3])["sha256"]}
                            for row in backups if Path(row[2]).is_file()), None)
        daily_backup = next((row for row in backups if row[1] == "daily" and Path(row[2]).is_file()), None)
        overdue = int(scans["overdue"] or 0)
        over_count = max(0, scans["count"] - self.policy.max_scan_reports)
        over_bytes = max(0, scans["payload_bytes"] - self.policy.max_scan_payload_bytes)
        return {"status": "degraded" if warnings else "healthy", "warnings": warnings, "runtime": runtime,
                "database": {"path": str(database) if database else ":memory:", "journal_mode": journal_mode,
                    "synchronous": "FULL" if synchronous == 2 else str(synchronous), "db_bytes": _size(database),
                    "wal_bytes": _size(wal), "physical_bytes": physical_bytes, "logical_page_bytes": pages * page_size,
                    "reusable_page_bytes": free_pages * page_size, "free_space_bytes": free_bytes,
                    "soft_budget_bytes": self.policy.database_warning_bytes},
                "scans": {"count": scans["count"], "payload_bytes": scans["payload_bytes"], "metadata_pending": int(scans["unindexed"] or 0),
                    "oldest_retained_at": datetime.fromtimestamp(scans["oldest_ms"] / 1000, UTC).isoformat() if scans["oldest_ms"] is not None else None,
                    "newest_retained_at": datetime.fromtimestamp(scans["newest_ms"] / 1000, UTC).isoformat() if scans["newest_ms"] is not None else None,
                    "oldest_age_hours": max(0, (epoch_ms(now) - scans["oldest_ms"]) / 3600000) if scans["oldest_ms"] is not None else None,
                    "overdue_reports": overdue, "over_report_cap": over_count, "over_payload_bytes": over_bytes,
                    "retention_backlog": bool(overdue or over_count or over_bytes or scans["unindexed"])},
                "metrics": {"per_scan_records": metric_count, "daily_records": daily_count, "recent_daily_summaries": summaries},
                "archives": {"directory": str(self.archive_dir) if self.archive_dir else None, "registered_bytes": archived_bytes,
                    "jobs": {row[0]: row[1] for row in jobs}, "selection_policy": _ARCHIVE_SELECTION,
                    "research_and_pinned_replay_protected": True},
                "last_successful_backup": last_backup,
                "backup_due": daily_backup is None or utc_timestamp(daily_backup[0]).date() < now.date(),
                "last_verified_restore": json.loads(verification[0]) if verification else None,
                "policy": asdict(self.policy)}

    def _backfill(self) -> int:
        count = 0
        used_bytes = 0
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._renew_lease(connection)
                candidates = connection.execute("SELECT run_id,length(CAST(request_json AS BLOB))+length(CAST(result_json AS BLOB)) AS bytes FROM scans WHERE created_at_ms IS NULL OR payload_bytes IS NULL OR metrics_indexed=0 ORDER BY julianday(created_at),run_id LIMIT ?", (self.policy.batch_size,)).fetchall()
                for candidate in candidates:
                    size = candidate["bytes"]
                    if used_bytes + size > self.policy.max_batch_bytes:
                        if not count:
                            raise StorageMaintenanceError("oversized_scan_archive", "Legacy report exceeds the configured batch byte limit; increase max_batch_bytes to index/archive it safely.")
                        break
                    row = connection.execute("SELECT * FROM scans WHERE run_id=?", (candidate["run_id"],)).fetchone()
                    timestamp = epoch_ms(row["created_at"])
                    if not row["metrics_indexed"]:
                        upsert_scan_metrics(connection, run_id=row["run_id"], created_at=row["created_at"], exchange_id=row["exchange_id"],
                                            market_type=row["market_type"], request=json.loads(row["request_json"]), result=json.loads(row["result_json"]), payload_bytes=size)
                    connection.execute("UPDATE scans SET created_at_ms=?,payload_bytes=?,metrics_indexed=1 WHERE run_id=?", (timestamp, size, row["run_id"]))
                    count += 1
                    used_bytes += size
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return count

    def _plan_archive(self) -> dict | None:
        now = self._now()
        cutoff = epoch_ms(now - timedelta(hours=self.policy.scan_retention_hours))
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._renew_lease(connection)
                pending = connection.execute("SELECT plan_json FROM storage_archive_jobs WHERE state IN ('planned','verified') ORDER BY created_at,archive_id LIMIT 1").fetchone()
                if pending:
                    connection.execute("COMMIT")
                    return json.loads(pending[0])
                total_count, total_bytes = connection.execute("SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM scans").fetchone()
                rows = connection.execute("SELECT run_id,created_at_ms,payload_bytes FROM scans WHERE created_at_ms IS NOT NULL AND payload_bytes IS NOT NULL AND metrics_indexed=1 ORDER BY created_at_ms,run_id LIMIT ?", (self.policy.batch_size,)).fetchall()
                entries, selected_bytes, seen = [], 0, set()
                for row in rows:
                    if row["created_at_ms"] >= cutoff and total_count <= self.policy.max_scan_reports and total_bytes <= self.policy.max_scan_payload_bytes:
                        break
                    if selected_bytes + row["payload_bytes"] > self.policy.max_batch_bytes:
                        if not entries:
                            raise StorageMaintenanceError("oversized_scan_archive", "Oldest report exceeds the configured archive batch byte limit; increase max_batch_bytes to archive it safely.")
                        break
                    row = connection.execute("SELECT * FROM scans WHERE run_id=?", (row["run_id"],)).fetchone()
                    request, result = json.loads(row["request_json"]), json.loads(row["result_json"])
                    signature = archive_signature(request, result)
                    day = utc_timestamp(row["created_at"]).date().isoformat()
                    include_full = (day, signature) not in seen
                    seen.add((day, signature))
                    entries.append({"run_id": row["run_id"], "row_sha256": _scan_hash(row), "full_report": include_full,
                                    "day_utc": day, "signature": signature})
                    total_count -= 1
                    total_bytes -= row["payload_bytes"]
                    selected_bytes += row["payload_bytes"]
                if not entries:
                    connection.execute("COMMIT")
                    return None
                if self.archive_dir is None:
                    raise StorageMaintenanceError("archive_directory_required", "An archive directory is required for in-memory retention.")
                plan = {"archive_id": uuid4().hex, "created_at": now.isoformat(), "entries": entries,
                        "directory": str(self.archive_dir / "routine_scans"), "source_payload_bytes": selected_bytes}
                connection.execute("INSERT INTO storage_archive_jobs (archive_id,created_at,state,plan_json) VALUES (?,?,'planned',?)",
                                   (plan["archive_id"], plan["created_at"], canonical(plan)))
                connection.execute("COMMIT")
                return plan
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _archive_paths(plan: dict) -> tuple[Path, Path]:
        root = Path(plan["directory"])
        return root / f"scan-{plan['archive_id']}.jsonl.gz", root / f"scan-{plan['archive_id']}.manifest.json"

    def _verify_archive(self, plan: dict) -> dict:
        data_path, manifest_path = self._archive_paths(plan)
        manifest = _read_manifest(manifest_path)
        if manifest.get("kind") != "routine_scan_diagnostics" or manifest.get("archive_id") != plan["archive_id"] or manifest.get("entries") != plan["entries"]:
            raise StorageMaintenanceError("archive_plan_mismatch", "Archive manifest does not match its exact pending row IDs.")
        if _file_hash(data_path) != manifest["gzip_sha256"]:
            raise StorageMaintenanceError("archive_checksum_mismatch", "Compressed archive checksum does not match.")
        digest, found, total_bytes = hashlib.sha256(), [], 0
        with gzip.open(data_path, "rb") as stream:
            for index, line in enumerate(stream):
                digest.update(line)
                total_bytes += len(line)
                record = json.loads(line)
                if index == 0:
                    if record.get("archive_id") != plan["archive_id"] or record.get("record_type") != "archive_header":
                        raise StorageMaintenanceError("archive_header_mismatch", "Archive header is not the expected batch.")
                else:
                    found.append({"run_id": record["run_id"], "row_sha256": record["row_sha256"], "full_report": record["full_report"],
                                  "day_utc": record["day_utc"], "signature": record["signature"]})
        if digest.hexdigest() != manifest["uncompressed_sha256"] or total_bytes != manifest["uncompressed_bytes"] or found != plan["entries"]:
            raise StorageMaintenanceError("archive_records_mismatch", "Archive records, counts, or uncompressed checksum do not match.")
        return manifest

    def _publish_archive(self, plan: dict) -> dict | None:
        data_path, manifest_path = self._archive_paths(plan)
        if data_path.is_file() and manifest_path.is_file():
            return self._verify_archive(plan)
        data_path.parent.mkdir(parents=True, exist_ok=True)
        available = shutil.disk_usage(data_path.parent).free
        if available < self.policy.minimum_free_bytes + plan["source_payload_bytes"]:
            raise StorageMaintenanceError("insufficient_archive_space", "Insufficient free space to publish and verify this archive safely.")
        rows = []
        with self.store._connection() as connection:
            connection.execute("BEGIN")
            try:
                for entry in plan["entries"]:
                    row = connection.execute("SELECT * FROM scans WHERE run_id=?", (entry["run_id"],)).fetchone()
                    if row is None or _scan_hash(row) != entry["row_sha256"]:
                        connection.execute("COMMIT")
                        with self.store._connection() as writer:
                            writer.execute("UPDATE storage_archive_jobs SET state='cancelled' WHERE archive_id=?", (plan["archive_id"],))
                        return None
                    rows.append(dict(row))
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        temporary = data_path.with_name(data_path.name + ".partial")
        digest, uncompressed_bytes = hashlib.sha256(), 0
        with temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                header = {"record_type": "archive_header", "schema_version": 1, "archive_id": plan["archive_id"],
                          "created_at": plan["created_at"], "selection_policy": _ARCHIVE_SELECTION, "replay_dependencies_included": False}
                for record in chain((header,), self._archive_records(plan, rows)):
                    line = (canonical(record) + "\n").encode()
                    digest.update(line)
                    uncompressed_bytes += len(line)
                    compressed.write(line)
                    self._renew_lease()
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, data_path)
        _sync_directory(data_path.parent)
        manifest = _manifest({"schema_version": 1, "kind": "routine_scan_diagnostics", "archive_id": plan["archive_id"],
            "created_at": plan["created_at"], "selection_policy": _ARCHIVE_SELECTION, "entries": plan["entries"],
            "record_count": len(plan["entries"]), "full_report_count": sum(item["full_report"] for item in plan["entries"]),
            "compact_only_count": sum(not item["full_report"] for item in plan["entries"]),
            "gzip_sha256": _file_hash(data_path), "compressed_bytes": data_path.stat().st_size,
            "uncompressed_sha256": digest.hexdigest(), "uncompressed_bytes": uncompressed_bytes,
            "data_file": data_path.name, "replay_dependencies_included": False, "runtime": sqlite_runtime_health()})
        _write_json(manifest_path, manifest)
        return self._verify_archive(plan)

    @staticmethod
    def _archive_records(plan: dict, rows: list[dict]):
        for entry, row in zip(plan["entries"], rows, strict=True):
            request, result = json.loads(row["request_json"]), json.loads(row["result_json"])
            record = {"record_type": "scan", **entry, "created_at": row["created_at"], "exchange_id": row["exchange_id"], "market_type": row["market_type"],
                      "metrics": compact_scan(request=request, result=result, payload_bytes=row["payload_bytes"])}
            if entry["full_report"]:
                record.update(request=request, result=result)
            else:
                record["omission_reason"] = "unchanged_routine_state_already_sampled; raw payload intentionally not retained"
            yield record

    def _prune_verified(self, plan: dict, manifest: dict) -> dict:
        # Re-read the published files immediately before the exact-ID deletion.
        self._verify_archive(plan)
        removed, changed = 0, 0
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._renew_lease(connection)
                for entry in plan["entries"]:
                    row = connection.execute("SELECT * FROM scans WHERE run_id=?", (entry["run_id"],)).fetchone()
                    if row is None:
                        continue
                    if _scan_hash(row) != entry["row_sha256"]:
                        changed += 1
                        continue
                    removed += connection.execute("DELETE FROM scans WHERE run_id=?", (entry["run_id"],)).rowcount
                    if entry["full_report"]:
                        connection.execute("INSERT OR IGNORE INTO storage_archive_samples VALUES (?,?,?,?)",
                                           (entry["day_utc"], entry["signature"], plan["archive_id"], entry["run_id"]))
                connection.execute("UPDATE storage_archive_jobs SET state='pruned',manifest_json=?,pruned_count=?,changed_count=? WHERE archive_id=?",
                                   (canonical(manifest), removed, changed, plan["archive_id"]))
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        data_path, manifest_path = self._archive_paths(plan)
        return {"archive_id": plan["archive_id"], "path": str(data_path), "manifest_path": str(manifest_path),
                "pruned_reports": removed, "changed_reports_preserved": changed,
                "full_reports": manifest["full_report_count"], "compact_records": manifest["compact_only_count"]}

    def _prune_summaries(self) -> dict:
        now = self._now()
        metric_cutoff = epoch_ms(now - timedelta(days=self.policy.metrics_retention_days))
        day_cutoff = (now - timedelta(days=self.policy.daily_retention_days)).date().isoformat()
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                metrics = connection.execute("DELETE FROM scan_metrics WHERE run_id IN (SELECT run_id FROM scan_metrics WHERE created_at_ms<? ORDER BY created_at_ms,run_id LIMIT ?)", (metric_cutoff, self.policy.batch_size)).rowcount
                daily = connection.execute("DELETE FROM scan_daily WHERE (day_utc,exchange_id,market_type,workload_hash) IN (SELECT day_utc,exchange_id,market_type,workload_hash FROM scan_daily WHERE day_utc<? ORDER BY day_utc LIMIT ?)", (day_cutoff, self.policy.batch_size)).rowcount
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {"metrics_pruned": metrics, "daily_summaries_pruned": daily}

    def _prune_archives(self) -> int:
        cutoff = self._now() - timedelta(days=self.policy.archive_retention_days)
        with self.store._connection() as connection:
            rows = connection.execute("SELECT archive_id,created_at,state,plan_json,manifest_json FROM storage_archive_jobs WHERE state IN ('pruned','expiring') ORDER BY created_at,archive_id").fetchall()
        registered = [(row, json.loads(row["manifest_json"])) for row in rows]
        total_bytes = sum(sum(_size(path) for path in self._archive_paths(json.loads(item[0]["plan_json"]))) for item in registered)
        removed = 0
        for row, manifest in registered:
            if removed >= self.policy.batch_size:
                break
            if row["state"] != "expiring" and utc_timestamp(row["created_at"]) >= cutoff and total_bytes <= self.policy.max_archive_bytes:
                continue
            plan = json.loads(row["plan_json"])
            data_path, manifest_path = self._archive_paths(plan)
            existing_bytes = _size(data_path) + _size(manifest_path)
            # Only this module's registered routine files are eligible. Research
            # exports and unknown files elsewhere in the directory are untouched.
            if row["state"] == "pruned" and (data_path.exists() or manifest_path.exists()):
                self._verify_archive(plan)
            elif row["state"] == "expiring":
                if data_path.exists() and _file_hash(data_path) != manifest["gzip_sha256"]:
                    raise StorageMaintenanceError("changed_archive_preserved", "An archive changed during expiration and was preserved.")
                if manifest_path.exists() and _read_manifest(manifest_path) != manifest:
                    raise StorageMaintenanceError("changed_archive_preserved", "An archive manifest changed during expiration and was preserved.")
            with self.store._connection() as connection:
                connection.execute("UPDATE storage_archive_jobs SET state='expiring' WHERE archive_id=?", (row["archive_id"],))
            data_path.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)
            if data_path.parent.exists():
                _sync_directory(data_path.parent)
            with self.store._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    self._renew_lease(connection)
                    connection.execute("DELETE FROM storage_archive_samples WHERE archive_id=?", (row["archive_id"],))
                    connection.execute("UPDATE storage_archive_jobs SET state='expired',plan_json=?,manifest_json=? WHERE archive_id=?",
                                       (canonical({"archive_id": plan["archive_id"], "created_at": plan["created_at"]}),
                                        canonical({"expired_at": self._now().isoformat(), "manifest_sha256": manifest["manifest_sha256"]}), row["archive_id"]))
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
            total_bytes -= existing_bytes
            removed += 1
        with self.store._connection() as connection:
            connection.execute("DELETE FROM storage_archive_jobs WHERE archive_id IN (SELECT archive_id FROM storage_archive_jobs WHERE state IN ('expired','cancelled') AND created_at<? ORDER BY created_at LIMIT ?)",
                               ((self._now() - timedelta(days=self.policy.metrics_retention_days)).isoformat(), self.policy.batch_size))
        return removed

    def run(self, *, max_batches: int = 1) -> dict[str, Any]:
        if isinstance(max_batches, bool) or not isinstance(max_batches, int) or not 1 <= max_batches <= 100:
            raise ValueError("max_batches must be an integer from 1 through 100.")
        started = time.monotonic()
        deadline = started + self.policy.maintenance_timeout_seconds
        batches, backfilled, cancelled = [], 0, 0
        with self._lease():
            for _ in range(max_batches):
                if time.monotonic() >= deadline:
                    break
                backfilled += self._backfill()
                with self.store._connection() as connection:
                    count = connection.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
                    pending = connection.execute("SELECT COUNT(*) FROM storage_archive_jobs WHERE state IN ('planned','verified')").fetchone()[0]
                if not count and not pending:
                    break
                plan = self._plan_archive()
                if plan is None:
                    break
                manifest = self._publish_archive(plan)
                if manifest is None:
                    cancelled += 1
                    continue
                with self.store._connection() as connection:
                    connection.execute("UPDATE storage_archive_jobs SET state='verified',manifest_json=? WHERE archive_id=?", (canonical(manifest), plan["archive_id"]))
                batches.append(self._prune_verified(plan, manifest))
            summary = self._prune_summaries()
            expired = self._prune_archives()
            with self.store._connection() as connection:
                checkpoint = list(connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
                connection.execute("INSERT INTO storage_maintenance_state VALUES ('last_run',?) ON CONFLICT(name) DO UPDATE SET payload_json=excluded.payload_json",
                                   (canonical({"completed_at": self._now().isoformat(), "pruned_reports": sum(item["pruned_reports"] for item in batches)}),))
        return {"completed_at": self._now().isoformat(), "elapsed_seconds": time.monotonic() - started,
                "backfilled_reports": backfilled, "batches": batches, "cancelled_changed_batches": cancelled,
                "pruned_reports": sum(item["pruned_reports"] for item in batches), "expired_archives": expired,
                **summary, "checkpoint": {"busy": checkpoint[0], "wal_pages": checkpoint[1], "checkpointed_pages": checkpoint[2]},
                "status": self.status()}

    def backup(self, *, reason: str = "daily", destination: str | Path | None = None) -> dict[str, Any]:
        from .storage_backup import _clean_staging, create_backup

        with self._lease():
            try:
                return create_backup(self, reason=reason, destination=destination)
            finally:
                target = Path(destination).resolve() if destination is not None else self.backup_dir
                staging = self.staging_dir or (target / ".staging" if target else None)
                if staging is not None and staging.exists():
                    _clean_staging(staging, keep=self.policy.staging_copies)

    def verify_backup(self, path: str | Path, *, restore_to: str | Path | None = None,
                      verify_replays: bool = False) -> dict[str, Any]:
        from .storage_backup import validate_restore_destination, verify_backup

        validate_restore_destination(self, path, restore_to)
        with self._lease():
            return verify_backup(self, path=path, restore_to=restore_to, verify_replays=verify_replays)

    def verify_isolated_restore(self, path: str | Path, *, verify_replays: bool = True) -> dict[str, Any]:
        """Restore and read a separate copy, then remove that disposable drill.

        The retained backup and its manifest are unchanged. The receipt records
        that the restored file was temporary, so it is not mistaken for another
        retained recovery copy.
        """
        from tempfile import TemporaryDirectory

        from .storage_backup import verify_backup

        with self._lease():
            if self.staging_dir is not None:
                self.staging_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="restore-check-", dir=self.staging_dir) as directory:
                result = verify_backup(self, path=path, restore_to=Path(directory) / "restored.sqlite3",
                                       verify_replays=verify_replays)
            result = {**result, "isolated_restore": True, "temporary_restore_removed": True}
            with self.store._connection() as writer:
                writer.execute("INSERT INTO storage_maintenance_state VALUES ('last_backup_verification',?) "
                               "ON CONFLICT(name) DO UPDATE SET payload_json=excluded.payload_json", (canonical(result),))
            return result
