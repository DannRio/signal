"""Durable, bounded alert delivery without blocking the market-data worker.

The immutable event id is also the receiver's idempotency key. SQLite claims
prevent concurrent local senders. They cannot make a remote HTTP acceptance and
a local receipt atomic: after a crash an idempotent receiver is still required.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from .alerts import AlertDispatcher, AlertPolicy, AlertSink
from .models import MarketSignal, to_dict
from .storage import SignalStore


def _timestamp(value: Any, name: str = "timestamp") -> datetime:
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an ISO-8601 timestamp.") from exc
    if result.tzinfo is None:
        raise ValueError(f"{name} must include a timezone.")
    return result.astimezone(UTC)


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class OutboxFullError(RuntimeError):
    code = "alert_outbox_full"


@dataclass(frozen=True)
class OutboxPolicy:
    max_pending: int = 1000
    max_attempts: int = 5
    initial_retry_seconds: float = 2.0
    maximum_retry_seconds: float = 60.0
    claim_seconds: float = 60.0
    maximum_event_age_seconds: float = 900.0
    maximum_payload_bytes: int = 131072

    def validate(self) -> None:
        for name in ("max_pending", "max_attempts", "maximum_payload_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer.")
        for name in ("initial_retry_seconds", "maximum_retry_seconds", "claim_seconds", "maximum_event_age_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite.")
        if self.initial_retry_seconds > self.maximum_retry_seconds:
            raise ValueError("initial_retry_seconds cannot exceed maximum_retry_seconds.")


class AlertOutbox:
    def __init__(self, store: SignalStore, *, sinks: tuple[AlertSink, ...] = (),
                 policy: AlertPolicy | None = None, outbox_policy: OutboxPolicy | None = None,
                 now_factory: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.policy = policy or AlertPolicy()
        self.policy.validate()
        self.outbox_policy = outbox_policy or OutboxPolicy()
        self.outbox_policy.validate()
        self.sinks = {AlertDispatcher._sink_id(sink): sink for sink in sinks}
        if len(self.sinks) != len(sinks):
            raise ValueError("Each outbox sink must have a unique delivery identity.")
        for sink in sinks:
            timeout = getattr(sink, "timeout_seconds", None)
            if timeout is not None and timeout >= self.outbox_policy.claim_seconds:
                raise ValueError("An alert sink timeout must be shorter than the delivery claim.")
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        self._initialize()

    def _now(self) -> datetime:
        return _timestamp(self.now_factory())

    def _initialize(self) -> None:
        with self.store._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS alert_outbox_events (
                    event_id TEXT PRIMARY KEY, alert_key TEXT NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alert_outbox_deliveries (
                    event_id TEXT NOT NULL REFERENCES alert_outbox_events(event_id),
                    sink_id TEXT NOT NULL, sink_name TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL, claim_owner TEXT,
                    claim_until TEXT, fence INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, delivered_at TEXT, updated_at TEXT NOT NULL,
                    PRIMARY KEY (event_id, sink_id)
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_due
                    ON alert_outbox_deliveries(status, next_attempt_at);
                CREATE INDEX IF NOT EXISTS idx_outbox_expiry
                    ON alert_outbox_events(expires_at);
            """)

    def enqueue(self, signal: MarketSignal | Mapping[str, Any], *, exchange_id: str,
                market_type: str, context: Mapping[str, Any] | None = None) -> dict[str, Any]:
        snapshot = to_dict(signal) if isinstance(signal, MarketSignal) else dict(signal)
        allowed = {value.value for value in self.policy.actions}
        if snapshot.get("action") not in allowed:
            return {"eligible": False, "reason": "action_not_alertable", "queued": 0}
        for key, threshold, maximum in (("confidence", self.policy.minimum_confidence, 100),
                                         ("consensus", self.policy.minimum_consensus, 1)):
            value = snapshot.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not threshold <= value <= maximum:
                return {"eligible": False, "reason": f"{key}_below_threshold_or_invalid", "queued": 0}
        if not self.sinks:
            return {"eligible": False, "reason": "no_sinks", "queued": 0}
        venue, kind = exchange_id.strip().lower(), market_type.strip().lower()
        fingerprint = snapshot.get("fingerprint")
        if not venue or not kind or not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("Alert venue and signal fingerprint cannot be empty.")
        event_id = hashlib.sha256("|".join((venue, kind, fingerprint)).encode()).hexdigest()
        alert_key = "|".join((venue, kind, snapshot["symbol"], snapshot["execution_timeframe"],
                              snapshot["action"], snapshot["setup_type"]))
        payload = {"event": "market_signal", "event_id": event_id,
                   "exchange_id": venue, "market_type": kind, "signal": snapshot,
                   "context": dict(context or {})}
        now = self._now()
        decision = _timestamp(snapshot["generated_at"], "signal generated_at")
        if decision > now:
            raise ValueError("Cannot queue a signal dated in the future.")
        maximum_expiry = decision + timedelta(seconds=self.outbox_policy.maximum_event_age_seconds)
        expiry = _timestamp(payload["context"]["valid_until"], "valid_until") if payload["context"].get("valid_until") else maximum_expiry
        expiry = min(expiry, maximum_expiry)
        payload["context"]["valid_until"] = expiry.isoformat()
        serialized = _dump(payload)
        if len(serialized.encode()) > self.outbox_policy.maximum_payload_bytes:
            raise ValueError("Alert payload exceeds the configured size bound.")
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._expire(connection, now)
                existing = connection.execute("SELECT * FROM alert_outbox_events WHERE event_id = ?", (event_id,)).fetchone()
                if existing:
                    # An earlier expiry, sizing snapshot and sink set are immutable.
                    connection.execute("COMMIT")
                    return {"eligible": False, "reason": "already_queued", "queued": 0, "event_id": event_id}
                receipts = connection.execute("SELECT sink_id, payload_json FROM alert_deliveries WHERE event_key = ?", (event_id,)).fetchall()
                delivered_ids = {row["sink_id"] for row in receipts}
                if receipts:
                    payload = json.loads(receipts[0]["payload_json"])
                    serialized = _dump(payload)
                    original_expiry = payload.get("context", {}).get("valid_until")
                    if original_expiry:
                        expiry = min(expiry, _timestamp(original_expiry, "original valid_until"))
                if not receipts:
                    last = connection.execute("SELECT last_sent_at FROM alert_ledger WHERE alert_key = ?", (alert_key,)).fetchone()
                    queued = connection.execute("""SELECT 1 FROM alert_outbox_events e JOIN alert_outbox_deliveries d
                        ON e.event_id = d.event_id WHERE e.alert_key = ? AND d.status IN ('pending','retry','inflight') LIMIT 1""", (alert_key,)).fetchone()
                    if queued or (last and now - _timestamp(last["last_sent_at"]) < timedelta(minutes=self.policy.cooldown_minutes)):
                        connection.execute("COMMIT")
                        return {"eligible": False, "reason": "cooldown_active", "queued": 0, "event_id": event_id}
                pending = sum(sink_id not in delivered_ids for sink_id in self.sinks) if expiry > now else 0
                count = connection.execute("SELECT COUNT(*) FROM alert_outbox_deliveries WHERE status IN ('pending','retry','inflight')").fetchone()[0]
                if count + pending > self.outbox_policy.max_pending:
                    raise OutboxFullError("Alert outbox capacity reached; the new event was not queued.")
                connection.execute("INSERT INTO alert_outbox_events VALUES (?, ?, ?, ?, ?)",
                                   (event_id, alert_key, now.isoformat(), expiry.isoformat(), serialized))
                for sink_id, sink in self.sinks.items():
                    status = "delivered" if sink_id in delivered_ids else "expired" if expiry <= now else "pending"
                    connection.execute("""INSERT INTO alert_outbox_deliveries
                        (event_id,sink_id,sink_name,status,next_attempt_at,updated_at) VALUES (?,?,?,?,?,?)""",
                        (event_id, sink_id, sink.name, status, now.isoformat(), now.isoformat()))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return {"eligible": pending > 0, "reason": "queued" if pending else "expired_or_delivered",
                "event_id": event_id, "queued": pending}

    def enqueue_report(self, report: Any) -> list[dict[str, Any]]:
        payload = report.to_dict() if hasattr(report, "to_dict") else report
        results = []
        now = self._now()
        for item in payload.get("items", []):
            if not item.get("actionable") or not item.get("signal") or not item.get("valid_until"):
                continue
            if _timestamp(item["valid_until"], "valid_until") <= now:
                continue
            results.append(self.enqueue(item["signal"], exchange_id=payload["exchange_id"], market_type=payload["market_type"],
                                        context={"scan_run_id": payload.get("run_id"), "valid_until": item["valid_until"],
                                                 "contract_plan": item.get("contract_plan"), "replay_id": item.get("replay_id"),
                                                 "config_sha256": payload.get("provenance", {}).get("config_sha256")}))
        return results

    @staticmethod
    def _expire(connection: Any, now: datetime) -> None:
        connection.execute("""UPDATE alert_outbox_deliveries SET status='expired', claim_owner=NULL,
            claim_until=NULL, updated_at=? WHERE status IN ('pending','retry','inflight')
            AND event_id IN (SELECT event_id FROM alert_outbox_events WHERE expires_at <= ?)
            AND (status != 'inflight' OR claim_until <= ?)""", (now.isoformat(), now.isoformat(), now.isoformat()))

    def _claim(self) -> dict[str, Any] | None:
        now = self._now()
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._expire(connection, now)
                connection.execute("""UPDATE alert_outbox_deliveries SET status='failed',
                    last_error='Delivery outcome unknown after final claim expired.', updated_at=?
                    WHERE status='inflight' AND claim_until <= ? AND attempts >= ?""",
                    (now.isoformat(), now.isoformat(), self.outbox_policy.max_attempts))
                rows = connection.execute("""SELECT d.*, e.payload_json, e.expires_at, e.alert_key
                    FROM alert_outbox_deliveries d JOIN alert_outbox_events e ON d.event_id=e.event_id
                    WHERE ((d.status IN ('pending','retry') AND d.next_attempt_at <= ?)
                        OR (d.status='inflight' AND d.claim_until <= ?)) AND e.expires_at > ?
                    ORDER BY e.expires_at, e.created_at, d.sink_id LIMIT ?""",
                    (now.isoformat(), now.isoformat(), now.isoformat(), self.outbox_policy.max_pending)).fetchall()
                row = next((row for row in rows if row["sink_id"] in self.sinks), None)
                if row is None:
                    connection.execute("COMMIT")
                    return None
                owner = uuid4().hex
                fence = row["fence"] + 1
                connection.execute("""UPDATE alert_outbox_deliveries SET status='inflight', attempts=attempts+1,
                    claim_owner=?, claim_until=?, fence=?, updated_at=? WHERE event_id=? AND sink_id=?""",
                    (owner, (now + timedelta(seconds=self.outbox_policy.claim_seconds)).isoformat(), fence,
                     now.isoformat(), row["event_id"], row["sink_id"]))
                connection.execute("COMMIT")
                return {**dict(row), "claim_owner": owner, "fence": fence, "attempts": row["attempts"] + 1}
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def _finish(self, claim: dict[str, Any], error: str | None, *, expired: bool = False) -> dict[str, Any]:
        now = self._now()
        if expired:
            status = "expired"
        elif error is None:
            status = "delivered"
        elif now >= _timestamp(claim["expires_at"]):
            status = "expired"
        else:
            status = "failed" if claim["attempts"] >= self.outbox_policy.max_attempts else "retry"
        delay = min(self.outbox_policy.maximum_retry_seconds,
                    self.outbox_policy.initial_retry_seconds * 2 ** min(claim["attempts"] - 1, 30))
        next_attempt = now + timedelta(seconds=delay)
        if status == "retry" and next_attempt >= _timestamp(claim["expires_at"]):
            status = "expired"
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute("""UPDATE alert_outbox_deliveries SET status=?, next_attempt_at=?,
                    claim_owner=NULL, claim_until=NULL, last_error=?, delivered_at=?, updated_at=?
                    WHERE event_id=? AND sink_id=? AND claim_owner=? AND fence=? AND status='inflight'""",
                    (status, next_attempt.isoformat(), error[:1000] if error else None,
                     now.isoformat() if status == "delivered" else None, now.isoformat(),
                     claim["event_id"], claim["sink_id"], claim["claim_owner"], claim["fence"])).rowcount
                if changed and status == "delivered":
                    previous = connection.execute("SELECT 1 FROM alert_deliveries WHERE event_key=? LIMIT 1", (claim["event_id"],)).fetchone()
                    connection.execute("INSERT OR IGNORE INTO alert_deliveries VALUES (?, ?, ?, ?, ?)",
                                       (claim["event_id"], claim["sink_id"], claim["alert_key"], now.isoformat(), claim["payload_json"]))
                    if previous is None:
                        connection.execute("""INSERT INTO alert_ledger VALUES (?, ?, ?)
                            ON CONFLICT(alert_key) DO UPDATE SET last_sent_at=excluded.last_sent_at, payload_json=excluded.payload_json""",
                            (claim["alert_key"], now.isoformat(), claim["payload_json"]))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return {"event_id": claim["event_id"], "sink_id": claim["sink_id"],
                "status": status if changed else "claim_lost", "attempts": claim["attempts"], "error": error}

    def drain(self, *, max_items: int = 10, before_send: Callable[[], None] | None = None) -> list[dict[str, Any]]:
        if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 1000:
            raise ValueError("max_items must be an integer between 1 and 1000.")
        results = []
        for _ in range(max_items):
            if before_send:
                before_send()
            claim = self._claim()
            if claim is None:
                break
            try:
                if before_send:
                    before_send()
                if self._now() >= _timestamp(claim["expires_at"]):
                    results.append(self._finish(claim, "Signal expired before delivery.", expired=True))
                    continue
                self.sinks[claim["sink_id"]].send(json.loads(claim["payload_json"]))
            except Exception as exc:
                results.append(self._finish(claim, f"{type(exc).__name__}: {exc}"))
            else:
                results.append(self._finish(claim, None))
        return results

    def status(self) -> dict[str, Any]:
        now = self._now()
        with self.store._connection() as connection:
            self._expire(connection, now)
            counts = {row["status"]: row["n"] for row in connection.execute("SELECT status, COUNT(*) AS n FROM alert_outbox_deliveries GROUP BY status")}
            oldest = connection.execute("""SELECT MIN(e.created_at) FROM alert_outbox_events e JOIN alert_outbox_deliveries d
                ON e.event_id=d.event_id WHERE d.status IN ('pending','retry','inflight')""").fetchone()[0]
        return {"counts": counts, "pending": sum(counts.get(key, 0) for key in ("pending", "retry", "inflight")),
                "capacity": self.outbox_policy.max_pending, "oldest_pending_at": oldest,
                "configured_sinks": [sink.name for sink in self.sinks.values()], "observed_at": now.isoformat()}

    def events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000.")
        with self.store._connection() as connection:
            rows = connection.execute("""SELECT d.event_id,d.sink_name,d.status,d.attempts,d.next_attempt_at,d.last_error,
                d.delivered_at,d.updated_at,e.created_at,e.expires_at FROM alert_outbox_deliveries d
                JOIN alert_outbox_events e ON e.event_id=d.event_id ORDER BY e.created_at DESC,d.sink_name LIMIT ?""", (limit,)).fetchall()
        return [dict(row) for row in rows]
