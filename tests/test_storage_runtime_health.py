from __future__ import annotations

import pytest

from signal_bot.storage import SignalStore, sqlite_runtime_health
from signal_bot.storage_maintenance import StorageMaintenance


@pytest.mark.parametrize("version", ("3.51.3", "3.51.4", "3.53.4", "3.50.7", "3.50.8", "3.44.6", "3.44.7"))
def test_fixed_sqlite_upstream_and_maintenance_branches_are_recognized(version):
    result = sqlite_runtime_health(version)
    assert result["status"] == "patched"
    assert result["wal_fix_available"]
    assert result["advisory_url"].startswith("https://sqlite.org/")


@pytest.mark.parametrize("version", ("3.51.2", "3.50.6", "3.44.5", "3.49.99", "3.45.6", "3.40.1"))
def test_other_old_branches_are_not_assumed_patched(version):
    result = sqlite_runtime_health(version)
    assert result["status"] == "unpatched"
    assert not result["wal_fix_available"]
    assert not result["build_backport_verified"]


@pytest.mark.parametrize("version", ("", "SQLite 3.51.3", "3.51.3-preview", "3.51", "unknown"))
def test_unknown_runtime_identity_is_explicit(version):
    assert sqlite_runtime_health(version)["status"] == "unknown"


def test_every_file_writer_uses_wal_full_and_foreign_keys(tmp_path):
    store = SignalStore(tmp_path / "db.sqlite3")
    for _ in range(2):
        with store._connection() as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_unpatched_runtime_warns_in_health_without_breaking_supported_python(tmp_path, monkeypatch):
    from signal_bot import storage

    monkeypatch.setattr(storage.sqlite3, "sqlite_version", "3.40.1")
    store = SignalStore(tmp_path / "db.sqlite3")
    status = StorageMaintenance(store).status()
    assert status["status"] == "degraded"
    assert status["runtime"]["status"] == "unpatched"
    assert any(row["code"] == "sqlite_wal_fix_missing" for row in status["warnings"])
    store.mark_alert("still-compatible", {"ok": True})
