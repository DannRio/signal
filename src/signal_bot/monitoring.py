"""A fenced, restartable monitor with one serial exchange owner.

Quotes yield ahead of the next scan network operation. They never use another
CCXT instance or limiter. An already executing synchronous HTTP request cannot
be preempted; late observations remain explicit paper gaps. Delivery and lease
heartbeats run independently and do not touch the exchange.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from .monitor_health import MonitorHealthHistory
from .runtime import MonitorInterrupted, priority_checkpoint, priority_context
from .storage import SignalStore


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Monitor timestamps must include a timezone.")
    return value.astimezone(UTC)


def _parse(value: str) -> datetime:
    return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def venue_resource(exchange_id: str, market_type: str) -> str:
    return f"venue:{exchange_id.strip().lower()}:{market_type.strip().lower()}"


class MonitorAlreadyRunning(RuntimeError):
    code = "monitor_already_running"


class MonitorLeaseLost(RuntimeError):
    code = "monitor_lease_lost"


@dataclass(frozen=True)
class MonitorPolicy:
    scan_interval_seconds: float = 15.0
    quote_interval_seconds: float = 15.0
    heartbeat_seconds: float = 5.0
    lease_seconds: float = 45.0
    stale_after_seconds: float = 30.0

    def validate(self) -> None:
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite.")
        if self.lease_seconds < 3 * self.heartbeat_seconds:
            raise ValueError("lease_seconds must be at least three heartbeat intervals.")
        if self.stale_after_seconds < 2 * self.heartbeat_seconds:
            raise ValueError("stale_after_seconds must be at least two heartbeat intervals.")


class MonitorState:
    """Read/control surface. Reading never acquires a venue or starts a worker."""

    def __init__(self, store: SignalStore, monitor_id: str = "default", *, now_factory: Callable[[], datetime] | None = None) -> None:
        if not isinstance(monitor_id, str) or not monitor_id.strip() or len(monitor_id) > 128:
            raise ValueError("monitor_id must contain 1 to 128 characters.")
        self.store, self.monitor_id = store, monitor_id.strip()
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        with store._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS monitor_leases (
                    resource TEXT PRIMARY KEY, owner TEXT NOT NULL, fence INTEGER NOT NULL,
                    expires_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS managed_monitors (
                    monitor_id TEXT PRIMARY KEY, resource TEXT NOT NULL,
                    owner TEXT NOT NULL, fence INTEGER NOT NULL, pid INTEGER NOT NULL,
                    state TEXT NOT NULL, desired_state TEXT NOT NULL,
                    started_at TEXT NOT NULL, stopped_at TEXT,
                    heartbeat_at TEXT NOT NULL, last_scan_started_at TEXT,
                    last_scan_finished_at TEXT, last_success_at TEXT,
                    last_quote_at TEXT, last_quote_attempt_at TEXT,
                    last_error TEXT, scan_error TEXT, quote_error TEXT, delivery_error TEXT,
                    open_positions INTEGER NOT NULL DEFAULT 0,
                    scan_count INTEGER NOT NULL DEFAULT 0, quote_count INTEGER NOT NULL DEFAULT 0,
                    failed_scan_count INTEGER NOT NULL DEFAULT 0, last_scan_json TEXT,
                    config_json TEXT NOT NULL
                );
            """)
            connection.execute("BEGIN IMMEDIATE")
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(managed_monitors)")}
                for name, declaration in (("failed_scan_count", "INTEGER NOT NULL DEFAULT 0"), ("last_scan_json", "TEXT")):
                    if name not in columns:
                        connection.execute(f"ALTER TABLE managed_monitors ADD COLUMN {name} {declaration}")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def _now(self) -> datetime:
        return _utc(self.now_factory())

    def status(self) -> dict[str, Any]:
        now = self._now()
        with self.store._connection() as connection:
            row = connection.execute("""SELECT m.*, l.expires_at AS lease_expires_at,
                l.owner AS lease_owner,l.fence AS lease_fence FROM managed_monitors m
                LEFT JOIN monitor_leases l ON m.resource=l.resource WHERE m.monitor_id=?""", (self.monitor_id,)).fetchone()
        if row is None:
            return {"monitor_id": self.monitor_id, "exists": False, "state": "stopped", "running": False,
                    "desired_state": "stopped", "lease_active": False, "observed_at": now.isoformat()}
        value = dict(row)
        config = json.loads(value.pop("config_json"))
        scan_json = value.pop("last_scan_json", None)
        value["last_scan"] = json.loads(scan_json) if scan_json else None
        age = max(0.0, (now - _parse(value["heartbeat_at"])).total_seconds())
        active = (value["lease_owner"] == value["owner"] and value["lease_fence"] == value["fence"]
                  and value["lease_expires_at"] is not None and _parse(value["lease_expires_at"]) > now)
        stale_after = config["policy"]["stale_after_seconds"]
        health_reasons = []
        if value["state"] != "stopped" and (not active or age > stale_after):
            value["state"] = "stale"
            health_reasons.append("lease_expired_or_heartbeat_stale")
        elif value["state"] != "stopped" and value["open_positions"]:
            quote_age = (now - _parse(value["last_quote_at"] or value["started_at"])).total_seconds()
            if quote_age > stale_after:
                value["state"] = "degraded"
                health_reasons.append("open_position_quotes_overdue")
        if value["state"] not in {"stopped", "stale"}:
            started = value["last_scan_started_at"]
            finished = value["last_scan_finished_at"]
            budget = config.get("request", {}).get("scan_timeout_seconds", 180)
            if started and (not finished or _parse(finished) < _parse(started)) and (now - _parse(started)).total_seconds() > budget + stale_after:
                value["state"] = "degraded"
                health_reasons.append("scan_exceeded_request_budget")
        value.update(exists=True, running=active and value["state"] != "stopped", lease_active=active,
                     heartbeat_age_seconds=round(age, 3), config=config, observed_at=now.isoformat(), health_reasons=health_reasons,
                     run_id=f"{value['owner']}:{value['fence']}", counters_scope="monitor_lifetime; compare deltas within an owner/run")
        value.pop("lease_owner", None)
        value.pop("lease_fence", None)
        return value

    def venue_owner(self, exchange_id: str, market_type: str) -> dict[str, Any] | None:
        now = self._now()
        with self.store._connection() as connection:
            row = connection.execute("""SELECT m.monitor_id,l.owner,l.fence,l.expires_at FROM monitor_leases l
                LEFT JOIN managed_monitors m ON m.resource=l.resource AND m.owner=l.owner AND m.fence=l.fence
                WHERE l.resource=? AND l.expires_at > ?""",
                (venue_resource(exchange_id, market_type), now.isoformat())).fetchone()
        return dict(row) if row else None

    def request_stop(self) -> dict[str, Any]:
        with self.store._connection() as connection:
            connection.execute("UPDATE managed_monitors SET desired_state='stopped' WHERE monitor_id=?", (self.monitor_id,))
        return self.status()

    def readiness(self, **kwargs: Any) -> dict[str, Any]:
        return MonitorHealthHistory(self.store, self.monitor_id, now_factory=self.now_factory).assess(**kwargs)

    def _start(self, lease: MonitorLease, config: dict[str, Any]) -> None:
        now = self._now().isoformat()
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                lease._assert_connection(connection)
                connection.execute("""INSERT INTO managed_monitors
                    (monitor_id,resource,owner,fence,pid,state,desired_state,started_at,heartbeat_at,config_json)
                    VALUES (?,?,?,?,?,'warming','running',?,?,?)
                    ON CONFLICT(monitor_id) DO UPDATE SET resource=excluded.resource,owner=excluded.owner,
                    fence=excluded.fence,pid=excluded.pid,state='warming',desired_state='running',
                    started_at=excluded.started_at,stopped_at=NULL,heartbeat_at=excluded.heartbeat_at,
                    last_scan_started_at=NULL,last_scan_finished_at=NULL,last_success_at=NULL,
                    last_quote_at=NULL,last_quote_attempt_at=NULL,last_scan_json=NULL,open_positions=0,
                    last_error=NULL,scan_error=NULL,quote_error=NULL,delivery_error=NULL,config_json=excluded.config_json""",
                    (self.monitor_id, lease.resource, lease.owner, lease.fence, os.getpid(), now, now,
                     json.dumps(config, sort_keys=True, allow_nan=False)))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def _update(self, lease: MonitorLease, **values: Any) -> None:
        allowed = {"state", "desired_state", "stopped_at", "heartbeat_at", "last_scan_started_at", "last_scan_finished_at",
                   "last_success_at", "last_quote_at", "last_quote_attempt_at", "last_error", "scan_error", "quote_error",
                   "delivery_error", "open_positions", "scan_count", "quote_count", "failed_scan_count", "last_scan_json"}
        if not values or not values.keys() <= allowed:
            raise ValueError("Invalid managed monitor state update.")
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                lease._assert_connection(connection)
                changed = connection.execute(f"UPDATE managed_monitors SET {','.join(key + '=?' for key in values)} WHERE monitor_id=? AND owner=? AND fence=?",
                                             (*values.values(), self.monitor_id, lease.owner, lease.fence)).rowcount
                if changed != 1:
                    raise MonitorLeaseLost("A newer monitor owns the persisted state.")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise


class MonitorLease:
    def __init__(self, store: SignalStore, resource: str, *, lease_seconds: float = 45,
                 now_factory: Callable[[], datetime] | None = None, owner: str | None = None) -> None:
        if not resource or not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("A lease needs a resource and a positive finite duration.")
        self.store, self.resource, self.lease_seconds = store, resource, lease_seconds
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        self.owner, self.fence = owner or uuid4().hex, 0
        MonitorState(store, now_factory=self.now_factory)

    def _now(self) -> datetime:
        return _utc(self.now_factory())

    def acquire(self) -> int:
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # Waiting for either the store lock or SQLite's write lock must
                # not consume the new lease before it has even been acquired.
                now = self._now()
                row = connection.execute("SELECT * FROM monitor_leases WHERE resource=?", (self.resource,)).fetchone()
                if row is not None and _parse(row["expires_at"]) > now:
                    raise MonitorAlreadyRunning("A live monitor already owns this venue in this database.")
                fence = row["fence"] + 1 if row else 1
                connection.execute("""INSERT INTO monitor_leases VALUES (?,?,?,?,?)
                    ON CONFLICT(resource) DO UPDATE SET owner=excluded.owner,fence=excluded.fence,
                    expires_at=excluded.expires_at,updated_at=excluded.updated_at""",
                    (self.resource, self.owner, fence, (now + timedelta(seconds=self.lease_seconds)).isoformat(), now.isoformat()))
                connection.execute("COMMIT")
                self.fence = fence
                return fence
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def _assert_connection(self, connection: Any) -> None:
        row = connection.execute("SELECT owner,fence,expires_at FROM monitor_leases WHERE resource=?", (self.resource,)).fetchone()
        if row is None or row["owner"] != self.owner or row["fence"] != self.fence or _parse(row["expires_at"]) <= self._now():
            raise MonitorLeaseLost("Monitor lease expired or was replaced; this worker is fenced out.")

    def assert_current(self) -> None:
        with self.store._connection() as connection:
            self._assert_connection(connection)

    def renew(self) -> None:
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # Check expiry only after obtaining the write lock. A timestamp
                # captured before a long wait could otherwise revive expiry.
                now = self._now()
                changed = connection.execute("""UPDATE monitor_leases SET expires_at=?,updated_at=?
                    WHERE resource=? AND owner=? AND fence=? AND expires_at > ?""",
                    ((now + timedelta(seconds=self.lease_seconds)).isoformat(), now.isoformat(), self.resource, self.owner, self.fence, now.isoformat())).rowcount
                if changed != 1:
                    raise MonitorLeaseLost("Cannot renew an expired or superseded monitoring lease.")
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def release(self) -> None:
        now = self._now().isoformat()
        with self.store._connection() as connection:
            connection.execute("UPDATE monitor_leases SET expires_at=?,updated_at=? WHERE resource=? AND owner=? AND fence=?",
                               (now, now, self.resource, self.owner, self.fence))


class ManagedMonitor:
    def __init__(self, scanner: Any, request: Any, *, store: SignalStore,
                 tracker: Any = None, outbox: Any = None, policy: MonitorPolicy | None = None,
                 monitor_id: str = "default", on_scan: Callable[[Any], None] | None = None,
                 on_started: Callable[[], None] | None = None,
                 observe_scan: Callable[[Any, Any, Any], Any] | None = None,
                 now_factory: Callable[[], datetime] | None = None,
                 monotonic_factory: Callable[[], float] = time.monotonic) -> None:
        self.scanner, self.request, self.store = scanner, request, store
        self.tracker, self.outbox = tracker, outbox
        self.policy = policy or MonitorPolicy()
        self.policy.validate()
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        self.monotonic = monotonic_factory
        self.state = MonitorState(store, monitor_id, now_factory=self.now_factory)
        self.health_history = MonitorHealthHistory(store, monitor_id, now_factory=self.now_factory)
        self.lease = MonitorLease(store, venue_resource(request.exchange_id, request.market_type),
                                  lease_seconds=self.policy.lease_seconds, now_factory=self.now_factory)
        self.on_scan, self.observe_scan = on_scan, observe_scan
        self.on_started = on_started
        self._stop = threading.Event()
        self._worker_stop = threading.Event()
        self._external_stop: threading.Event | None = None
        self._quote_due = 0.0
        self._scan_count, self._quote_count = 0, 0
        self._failed_scan_count = 0
        self._worker_error: BaseException | None = None
        self._scan_error: str | None = None
        self._quote_error: str | None = None
        self._delivery_error: str | None = None
        quote_ttl = float(getattr(request, "maximum_quote_age_seconds", 30))
        gap = float(getattr(getattr(tracker, "policy", None), "maximum_observation_gap_seconds", 60))
        self.quote_interval_seconds = min(self.policy.quote_interval_seconds, quote_ttl / 2, gap / 2)

    def _now(self) -> datetime:
        return _utc(self.now_factory())

    def status(self) -> dict[str, Any]:
        return self.state.status()

    def stop(self) -> None:
        self._stop.set()
        self.state.request_stop()

    def _assert_running(self) -> None:
        if self._stop.is_set() or (self._external_stop is not None and self._external_stop.is_set()):
            raise MonitorInterrupted("Monitor stop requested.")
        try:
            self.lease.assert_current()
            with self.store._connection() as connection:
                row = connection.execute("SELECT desired_state FROM managed_monitors WHERE monitor_id=? AND owner=? AND fence=?",
                                         (self.state.monitor_id, self.lease.owner, self.lease.fence)).fetchone()
            if row is None or row["desired_state"] != "running":
                raise MonitorInterrupted("Monitor stop requested in persistent control state.")
        except MonitorLeaseLost as exc:
            raise MonitorInterrupted(str(exc)) from exc

    def _health(self) -> None:
        try:
            while not self._worker_stop.wait(self.policy.heartbeat_seconds):
                self.lease.renew()
                self.state._update(self.lease, heartbeat_at=self._now().isoformat())
                self._record_health()
        except BaseException as exc:
            self._worker_error = exc
            self._stop.set()

    def _record_health(self, *, force: bool = False) -> None:
        if not force and not self.health_history.due():
            return
        self.lease.assert_current()
        status = self.state.status()
        if status.get("owner") != self.lease.owner or status.get("fence") != self.lease.fence:
            raise MonitorLeaseLost("A superseded worker cannot publish another owner's health sample.")
        paper = self.tracker.summary() if self.tracker is not None and hasattr(self.tracker, "summary") else None
        self.health_history.record(status, paper_summary=paper, force=force, lease=self.lease)

    def _delivery(self) -> None:
        try:
            while not self._worker_stop.is_set():
                results = self.outbox.drain(max_items=1, before_send=self._assert_running)
                if results:
                    self._delivery_error = next((item.get("error") or item["status"] for item in results if item["status"] in {"retry", "failed", "claim_lost"}), None)
                    self.state._update(self.lease, delivery_error=self._delivery_error)
                else:
                    self._worker_stop.wait(.25)
        except MonitorInterrupted:
            return
        except BaseException as exc:
            # Losing durable delivery evidence is a monitor failure, not a
            # healthy heartbeat with an unreported dead worker.
            self._worker_error = exc
            self._stop.set()

    def _checkpoint(self) -> None:
        self._assert_running()
        if self.tracker is None or self.monotonic() < self._quote_due:
            return
        self._quote_due = self.monotonic() + self.quote_interval_seconds
        positions = self.tracker.positions(status="open", limit=1000)
        from .paper_monitor import prepare_paper_contexts

        context_result = prepare_paper_contexts(self.scanner, self.tracker, request=self.request,
                                                observed_at=self._now(), timeout_seconds=min(10, self.quote_interval_seconds))
        pending = set(context_result["pending_symbols"])
        positions = self.tracker.positions(status="open", limit=1000)
        symbols = tuple(sorted({position["symbol"] for position in positions} - pending))
        self.state._update(self.lease, open_positions=len(positions))
        if not symbols:
            if context_result["errors"]:
                self._quote_error = json.dumps(context_result["errors"], default=str)[:1000]
                self.state._update(self.lease, state="degraded", quote_error=self._quote_error, last_error=self._quote_error)
            return
        self.state._update(self.lease, last_quote_attempt_at=self._now().isoformat())
        errors = [item["message"] for item in context_result["errors"]]
        quotes: dict[str, Any] = {}
        try:
            quotes = self.scanner.paper_quotes(symbols)
        except Exception as exc:
            errors.append(f"Quote retrieval failed: {type(exc).__name__}: {exc}")
        self._assert_running()
        valid_times = []
        now = self._now()
        for symbol in symbols:
            try:
                quote = quotes.get(symbol)
                if quote is None:
                    raise ValueError("No executable quote was returned.")
                quote = quote.to_dict() if hasattr(quote, "to_dict") else quote
                quote_time = _parse(str(quote["quote_timestamp"]))
                age = (now - quote_time).total_seconds()
                if age < 0 or age > float(getattr(self.request, "maximum_quote_age_seconds", 30)):
                    raise ValueError("The executable quote is future-dated or stale.")
                observations = self.tracker.observe_quote(symbol, bid=quote.get("bid"), ask=quote.get("ask"),
                                                           quote_timestamp=quote_time, observed_at=now)
                if any(item.get("status") == "unresolved" for item in observations):
                    errors.append(f"{symbol}: monitoring gap or unresolved quote observation.")
                if observations:
                    valid_times.append(quote_time)
                else:
                    previous = [position.get("last_quote_timestamp") for position in positions if position["symbol"] == symbol]
                    if previous and all(previous):
                        # A duplicate or pre-context quote can be valid market
                        # data while adding no qualified position observation.
                        valid_times.append(min(_parse(value) for value in previous))
            except (ValueError, TypeError, KeyError) as exc:
                self.tracker.mark_monitoring_gap(symbol=symbol, reason="quote_observation_unavailable", observed_at=now)
                errors.append(f"{symbol}: {exc}")
        self._quote_error = "; ".join(errors)[:1000] or None
        self._quote_count += 1
        values = {"quote_count": self._quote_count, "quote_error": self._quote_error,
                  "last_error": self._quote_error or self._scan_error or self._delivery_error}
        if valid_times and len(valid_times) == len(symbols):
            values["last_quote_at"] = min(valid_times).isoformat()
        if errors:
            values["state"] = "degraded"
        self.state._update(self.lease, **values)
        # A slow quote request must not recursively starve the pending scan at
        # its next checkpoint. The next interval starts after this observation.
        self._quote_due = self.monotonic() + self.quote_interval_seconds

    def run(self, *, iterations: int = 0, stop_event: threading.Event | None = None) -> dict[str, Any]:
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 0:
            raise ValueError("iterations must be a nonnegative integer.")
        self._external_stop = stop_event
        self._stop.clear()
        self._worker_stop.clear()
        self._worker_error = None
        self._scan_error, self._quote_error, self._delivery_error = None, None, None
        self.lease.acquire()
        workers = []
        completed = 0
        try:
            request = asdict(self.request) if is_dataclass(self.request) else vars(self.request)
            config = getattr(getattr(self.scanner, "engine", None), "config", None)
            config_hash = hashlib.sha256(json.dumps(asdict(config), sort_keys=True, allow_nan=False).encode()).hexdigest() if is_dataclass(config) else None
            self.state._start(self.lease, {"policy": asdict(self.policy), "request": request,
                                           "paper_account": getattr(self.tracker, "account_id", None),
                                           "engine_config_sha256": config_hash,
                                           "quote_interval_seconds": self.quote_interval_seconds})
            initial = self.state.status()
            self._scan_count, self._quote_count = initial["scan_count"], initial["quote_count"]
            self._failed_scan_count = initial["failed_scan_count"]
            self._record_health(force=True)
            health = threading.Thread(target=self._health, name="signal-monitor-heartbeat", daemon=True)
            health.start()
            workers.append(health)
            if self.outbox is not None:
                delivery = threading.Thread(target=self._delivery, name="signal-alert-outbox", daemon=True)
                delivery.start()
                workers.append(delivery)
            if self.on_started is not None:
                self.on_started()
            if hasattr(self.scanner, "prepare_monitor"):
                self.scanner.prepare_monitor(self.request)
            self._quote_due = 0.0
            scan_due = self.monotonic()
            with priority_context(self._checkpoint):
                while iterations == 0 or completed < iterations:
                    priority_checkpoint()
                    if self.monotonic() < scan_due:
                        self._stop.wait(min(.25, max(.01, scan_due - self.monotonic())))
                        continue
                    self.state._update(self.lease, last_scan_started_at=self._now().isoformat())
                    scan_ok = False
                    last_scan = {"status": "failed", "run_id": None}
                    try:
                        report = self.scanner.scan(self.request)
                        self._assert_running()
                        payload = report.to_dict() if hasattr(report, "to_dict") else report
                        last_scan = {key: payload.get(key) for key in ("run_id", "status", "requested_markets", "analyzed_markets")}
                        self._scan_error = None if payload.get("status") in {"complete", "empty"} else f"Scan finished with status {payload.get('status', 'unknown')}."
                        scan_ok = self._scan_error is None
                        if self.tracker is not None:
                            if self.observe_scan is not None:
                                result = self.observe_scan(self.scanner, self.tracker, report)
                            else:
                                result = {"admissions": self.tracker.process_scan(report), "errors": []}
                            if result and result.get("errors"):
                                self._scan_error = "Paper observation errors: " + json.dumps(result["errors"], default=str)[:800]
                                scan_ok = False
                        self._assert_running()
                        if self.outbox is not None:
                            self.outbox.enqueue_report(report)
                        if self.on_scan is not None:
                            self.on_scan(report)
                    except Exception as exc:
                        self._scan_error = f"{type(exc).__name__}: {exc}"[:1000]
                        scan_ok = False
                    self._assert_running()
                    self._scan_count += 1
                    if not scan_ok:
                        self._failed_scan_count += 1
                    error = self._scan_error or self._quote_error or self._delivery_error
                    values = {"scan_count": self._scan_count, "last_scan_finished_at": self._now().isoformat(),
                              "scan_error": self._scan_error, "last_error": error,
                              "failed_scan_count": self._failed_scan_count,
                              "last_scan_json": json.dumps(last_scan, sort_keys=True, allow_nan=False),
                              "state": "degraded" if error else "running"}
                    if scan_ok:
                        values["last_success_at"] = self._now().isoformat()
                    self.state._update(self.lease, **values)
                    completed += 1
                    scan_due = self.monotonic() + self.policy.scan_interval_seconds
                    priority_checkpoint()
        except MonitorInterrupted:
            pass
        except Exception as exc:
            self._scan_error = f"Monitor failed: {type(exc).__name__}: {exc}"[:1000]
            raise
        finally:
            self._worker_stop.set()
            self._stop.set()
            for worker in workers:
                worker.join(timeout=1.0)
            try:
                self.state._update(self.lease, state="stopped", desired_state="stopped", stopped_at=self._now().isoformat(),
                                   last_error=str(self._worker_error)[:1000] if self._worker_error else self._scan_error or self._quote_error or self._delivery_error)
                self._record_health(force=True)
            except MonitorLeaseLost:
                pass
            finally:
                self.lease.release()
        if self._worker_error is not None:
            raise RuntimeError("Managed monitor stopped because a background worker lost durable state.") from self._worker_error
        return self.status()
