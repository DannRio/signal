"""Minute-level operational evidence; elapsed calendar time is never a soak test."""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from .storage import SignalStore


def _time(value: str | datetime) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Health evidence timestamps must include a timezone.")
    return parsed.astimezone(UTC)


class MonitorHealthHistory:
    """At most one sample per monitor per UTC minute, retained for 90 days."""
    def __init__(self, store: SignalStore, monitor_id: str = "default", *, now_factory=None) -> None:
        self.store, self.monitor_id = store, monitor_id
        self.now_factory = now_factory or (lambda: datetime.now(UTC))
        self._last_bucket: int | None = None
        with store._connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS monitor_health_samples (
                monitor_id TEXT NOT NULL,bucket_ms INTEGER NOT NULL,owner TEXT NOT NULL,
                run_id TEXT NOT NULL,observed_at TEXT NOT NULL,payload_json TEXT NOT NULL,
                PRIMARY KEY(monitor_id,bucket_ms))""")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_monitor_health_age ON monitor_health_samples(bucket_ms)")

    def due(self) -> bool:
        return self._last_bucket != int(_time(self.now_factory()).timestamp() // 60) * 60_000

    def record(self, status: dict[str, Any], *, paper_summary: dict[str, Any] | None = None, force: bool = False,
               lease: Any = None) -> bool:
        now = _time(status.get("observed_at") or self.now_factory())
        bucket = int(now.timestamp() // 60) * 60_000
        if self._last_bucket == bucket and not force:
            return False
        if not status.get("owner"):
            return False
        config = status.get("config", {})
        workload = {"resource": status.get("resource"), "request": config.get("request", {}),
                    "engine_config_sha256": config.get("engine_config_sha256"),
                    "paper_policy": paper_summary.get("policy") if paper_summary else None}
        digest = hashlib.sha256(json.dumps(workload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        last_scan = status.get("last_scan") or {}
        value = {"observed_at": now.isoformat(), "owner": status["owner"], "run_id": f"{status['owner']}:{status['fence']}",
                 "state": status["state"], "heartbeat_age_seconds": status.get("heartbeat_age_seconds"),
                 "scan_count": status.get("scan_count", 0), "failed_scan_count": status.get("failed_scan_count", 0),
                 "quote_count": status.get("quote_count", 0), "last_quote_at": status.get("last_quote_at"),
                 "quote_ttl_seconds": config.get("request", {}).get("maximum_quote_age_seconds", 30),
                 "scan_interval_seconds": config.get("policy", {}).get("scan_interval_seconds"),
                 "quote_interval_seconds": config.get("quote_interval_seconds"),
                 "error": bool(status.get("last_error") or status.get("quote_error") or status.get("scan_error") or status.get("delivery_error")),
                 "workload_sha256": digest, "last_scan_run_id": last_scan.get("run_id"),
                 "requested_markets": last_scan.get("requested_markets"), "analyzed_markets": last_scan.get("analyzed_markets"),
                 "paper_account": config.get("paper_account"),
                 "paper_open": paper_summary.get("open_positions", 0) if paper_summary is not None else None,
                 "paper_unresolved": paper_summary.get("unresolved_positions", 0) if paper_summary is not None else None}
        with self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if lease is not None:
                    lease._assert_connection(connection)
                    if status["owner"] != lease.owner or status["fence"] != lease.fence:
                        raise ValueError("Health status does not belong to the sampling monitor owner/fence.")
                connection.execute("""INSERT INTO monitor_health_samples VALUES (?,?,?,?,?,?)
                    ON CONFLICT(monitor_id,bucket_ms) DO UPDATE SET owner=excluded.owner,run_id=excluded.run_id,
                    observed_at=excluded.observed_at,payload_json=excluded.payload_json""",
                    (self.monitor_id, bucket, value["owner"], value["run_id"], now.isoformat(), json.dumps(value, sort_keys=True, allow_nan=False)))
                connection.execute("DELETE FROM monitor_health_samples WHERE bucket_ms < ?", (int((now - timedelta(days=90)).timestamp() // 60) * 60_000,))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        self._last_bucket = bucket
        return True

    def assess(self, *, minimum_days: float = 7, minimum_markets: int = 20, lookback_days: int = 30) -> dict[str, Any]:
        if isinstance(minimum_days, bool) or not math.isfinite(minimum_days) or not 0 < minimum_days <= 90:
            raise ValueError("minimum_days must be positive and at most 90.")
        if isinstance(minimum_markets, bool) or not isinstance(minimum_markets, int) or minimum_markets < 1:
            raise ValueError("minimum_markets must be a positive integer.")
        if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or not minimum_days <= lookback_days <= 90:
            raise ValueError("lookback_days must cover minimum_days and be at most 90.")
        now = _time(self.now_factory())
        with self.store._connection() as connection:
            rows = connection.execute("SELECT payload_json FROM monitor_health_samples WHERE monitor_id=? AND bucket_ms>=? AND bucket_ms<=? ORDER BY bucket_ms",
                                      (self.monitor_id, int((now - timedelta(days=lookback_days)).timestamp() * 1000), int(now.timestamp() * 1000))).fetchall()
            has_maintenance = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_maintenance_state'").fetchone()
            receipt = connection.execute("SELECT payload_json FROM storage_maintenance_state WHERE name='last_backup_verification'").fetchone() if has_maintenance else None
        all_samples = [json.loads(row[0]) for row in rows]
        latest_workload = all_samples[-1]["workload_sha256"] if all_samples else None
        samples = [sample for sample in all_samples if sample["workload_sha256"] == latest_workload]
        sampled_seconds, healthy_seconds, cadence_gaps = 0.0, 0.0, 0
        for left, right in zip(samples, samples[1:], strict=False):
            distance = (_time(right["observed_at"]) - _time(left["observed_at"])).total_seconds()
            if distance <= 0:
                continue
            if distance > 90 or left["run_id"] != right["run_id"]:
                cadence_gaps += 1
                continue
            observed = min(distance, 60)
            sampled_seconds += observed
            if all(sample["state"] == "running" and not sample["error"] for sample in (left, right)):
                healthy_seconds += observed
        span = (_time(samples[-1]["observed_at"]) - _time(samples[0]["observed_at"])).total_seconds() if len(samples) > 1 else 0
        scan_count = max(0, samples[-1]["scan_count"] - samples[0]["scan_count"]) if samples else 0
        failed = max(0, samples[-1]["failed_scan_count"] - samples[0]["failed_scan_count"]) if samples else 0
        quote_count = max(0, samples[-1]["quote_count"] - samples[0]["quote_count"]) if samples else 0
        exposure = [sample for sample in samples if (sample["paper_open"] or 0) > 0]
        quote_ages = [max(0.0, (_time(sample["observed_at"]) - _time(sample["last_quote_at"])).total_seconds())
                      if sample["last_quote_at"] else None for sample in exposure]
        late_quotes = sum(age is None or age > sample["quote_ttl_seconds"] for sample, age in zip(exposure, quote_ages, strict=True))
        unresolved = max((sample["paper_unresolved"] or 0 for sample in samples), default=0)
        workload_counts = [sample["analyzed_markets"] for sample in samples if sample["analyzed_markets"] is not None and sample["state"] == "running"]
        verification = json.loads(receipt[0]) if receipt else None
        restore_verified = bool(verification and verification.get("verified") is True and verification.get("restored_to")
                                and verification.get("protected_records_match") is True
                                and verification.get("replays", {}).get("requested") is True
                                and verification.get("replays", {}).get("passed", True) is True
                                and verification.get("replays", {}).get("remaining_unchecked", 0) == 0
                                and timedelta(0) <= now - _time(verification["verified_at"]) <= timedelta(days=lookback_days))
        coverage = 100 * sampled_seconds / span if span else 0.0
        age = max(0.0, (now - _time(samples[-1]["observed_at"])).total_seconds()) if samples else None
        checks = {
            "recorded_healthy_duration": healthy_seconds >= minimum_days * 86400,
            "minute_cadence_coverage": span > 0 and coverage >= 99 and cadence_gaps == 0,
            "successful_scans_without_failures": scan_count > 0 and failed == 0,
            "open_position_quote_observations": len(exposure) >= 2 and quote_count > 0 and late_quotes == 0,
            "no_unresolved_exposure": bool(samples) and all(sample["paper_unresolved"] is not None for sample in samples) and unresolved == 0,
            "measured_workload": bool(workload_counts) and min(workload_counts) >= minimum_markets,
            "isolated_restore_and_replay_verified": restore_verified,
            "recent_health_evidence": age is not None and age <= 90,
        }
        demonstrated = all(checks.values())
        return {"status": "demonstrated" if demonstrated else "unproven" if not checks["recorded_healthy_duration"] else "blocked",
                "ready": demonstrated, "monitor_id": self.monitor_id, "assessed_at": now.isoformat(),
                "requirements": {"minimum_days": minimum_days, "minimum_markets": minimum_markets, "lookback_days": lookback_days,
                                 "sample_interval_seconds": 60, "retention_days": 90},
                "checks": checks, "unproven_or_failed": [key for key, passed in checks.items() if not passed],
                "actuals": {"samples": len(samples), "all_workload_samples": len(all_samples), "workload_sha256": latest_workload,
                            "workload_groups": dict(Counter(sample["workload_sha256"] for sample in all_samples)),
                            "calendar_span_days": span / 86400, "sampled_days": sampled_seconds / 86400,
                            "healthy_recorded_days": healthy_seconds / 86400, "minute_coverage_percent": coverage,
                            "cadence_gaps": cadence_gaps, "scan_cycles": scan_count, "failed_scan_cycles": failed,
                            "quote_polls": quote_count, "exposure_samples": len(exposure), "late_quote_samples": late_quotes,
                            "maximum_unresolved_positions": unresolved, "minimum_sampled_analyzed_markets": min(workload_counts) if workload_counts else None,
                            "last_sample_age_seconds": age, "isolated_restore_verified": restore_verified},
                "restore_evidence": verification,
                "limitations": ["Readiness describes the recorded workload and configuration; it does not demonstrate a trading edge.",
                                "Calendar time, sparse samples, changed workloads, and unexplained restarts do not count as continuous healthy operation.",
                                "Quote samples cannot establish continuous prices between observations.",
                                "A backup checksum alone is not an isolated restore drill."]}
