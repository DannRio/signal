"""Local operational coordination; public market data and paper observations only."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from .config import RegimeBotConfig
from .monitoring import MonitorLease, venue_resource
from .paper import PaperPolicy, PaperTracker
from .runtime import priority_context
from .storage import SignalStore
from .storage_maintenance import StorageMaintenance
from .venue import DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE


@contextmanager
def market_access(store: SignalStore):
    """Exclude competing local clients while one operation owns the venue.

    The database must be shared by local processes. This cannot coordinate other
    computers or applications using their own databases or exchange limiters.
    """
    lease = MonitorLease(store, venue_resource(DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE), lease_seconds=45)
    lease.acquire()
    stopped = threading.Event()
    error: list[Exception] = []

    def renew() -> None:
        while not stopped.wait(5):
            try:
                lease.renew()
            except Exception as exc:
                error.append(exc)
                return

    worker = threading.Thread(target=renew, name="public-market-lease", daemon=True)
    worker.start()

    def checkpoint() -> None:
        if error:
            raise RuntimeError("Public-data ownership was lost; this operation must stop.") from error[0]
        lease.assert_current()

    try:
        with priority_context(checkpoint):
            yield lease
            checkpoint()
    finally:
        stopped.set()
        worker.join(timeout=5)
        lease.release()


def paper_account(store: SignalStore, config: RegimeBotConfig, *, account_id: str = "default",
                  equity: float = 10000, quote_age: float = 30, overrides: dict[str, Any] | None = None) -> PaperTracker:
    """Restore the recorded policy unless a policy change is explicitly requested."""
    existing = PaperTracker.open_existing(store, account_id=account_id)
    if existing is not None and float(existing.policy.assumed_equity) != float(equity):
        raise ValueError("Scan equity must match this paper account's recorded starting equity; choose a new account for a different baseline.")
    if existing is not None and overrides is None:
        if existing.policy.observation_mode != "quotes":
            raise ValueError("This account uses closed-bar observations. Choose a quote-mode account for the monitor.")
        return existing
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("Paper policy overrides must be an object.")
    values = {"assumed_equity": equity, "maximum_quote_age_seconds": quote_age,
              **(asdict(existing.policy) if existing is not None else {}), **(overrides or {})}
    policy = PaperPolicy.from_config(config, **values)
    if float(policy.assumed_equity) != float(equity):
        raise ValueError("Paper assumed_equity must match the scan equity for a new or explicitly changed policy.")
    if policy.observation_mode != "quotes":
        raise ValueError("Scanner paper tracking requires observation_mode='quotes'.")
    return PaperTracker(store, account_id=account_id, policy=policy)


class MaintenanceWorker:
    """Bounded maintenance and daily verified backups, away from quote scheduling."""
    def __init__(self, maintenance: StorageMaintenance, *, interval_seconds: float = 900) -> None:
        self.maintenance = maintenance
        if interval_seconds < 1:
            raise ValueError("Maintenance interval must be at least one second.")
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None

    def _record(self, **value: Any) -> None:
        value["updated_at"] = datetime.now(UTC).isoformat()
        with self.maintenance.store._connection() as connection:
            connection.execute("INSERT INTO storage_maintenance_state VALUES ('worker',?) ON CONFLICT(name) DO UPDATE SET payload_json=excluded.payload_json",
                               (json.dumps(value, sort_keys=True, allow_nan=False),))

    def cycle(self) -> dict[str, Any]:
        try:
            self._record(state="running", error=None)
            result = self.maintenance.run(max_batches=4)
            status = result["status"]
            verification = None
            backup = status.get("last_successful_backup")
            if status["backup_due"] and self.maintenance.store.path != ":memory:":
                backup = self.maintenance.backup(reason="daily")
            if backup is not None:
                receipt = status.get("last_verified_restore")
                same_verified_backup = (receipt is not None and receipt.get("verified") is True
                                        and receipt.get("path") == backup["path"]
                                        and receipt.get("sha256") == backup.get("sha256")
                                        and receipt.get("replays", {}).get("requested") is True
                                        and receipt.get("replays", {}).get("passed", True) is True)
                verification = receipt if same_verified_backup else self.maintenance.verify_backup(backup["path"], verify_replays=True)
                if verification.get("verified") is not True:
                    raise RuntimeError("The latest backup failed deterministic restoration/replay verification.")
            self.last_error = None
            self._record(state="waiting", error=None, last_completed_at=datetime.now(UTC).isoformat(),
                         pruned_reports=result["pruned_reports"], backup_verified=verification is not None and verification.get("verified") is True)
            return result
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            try:
                self._record(state="degraded", error=self.last_error)
            except Exception:
                # Preserve the in-process admission pause even when disk-full
                # or an unavailable database also prevents the error receipt.
                pass
            raise

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.cycle()
            except Exception:
                # Persisted status and in-process error are exposed to health.
                # A failed maintenance task never silently claims a successful backup.
                pass
            self._stop.wait(self.interval_seconds)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="signal-storage-maintenance", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def status(self) -> dict[str, Any]:
        try:
            with self.maintenance.store._connection() as connection:
                row = connection.execute("SELECT payload_json FROM storage_maintenance_state WHERE name='worker'").fetchone()
            record = json.loads(row[0]) if row else None
            read_error = None
        except Exception as exc:
            record, read_error = None, f"{type(exc).__name__}: {exc}"
        return {"local_worker_alive": bool(self._thread and self._thread.is_alive()),
                "local_error": self.last_error, "last_record": record, "read_error": read_error}
