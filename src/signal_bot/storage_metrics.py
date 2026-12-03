"""Compact scan observations and independently retained UTC daily summaries."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from typing import Any

_SUM_FIELDS = (
    "scans", "failed_scans", "degraded_scans", "analyzed_markets", "failed_markets",
    "actionable_markets", "elapsed_seconds", "http_requests", "exchange_operation_attempts",
    "cache_hits", "signal_cache_hits", "payload_bytes",
)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def utc_timestamp(value: str | datetime) -> datetime:
    value = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    # The original journal used UTC; accept its older naive representations.
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def epoch_ms(value: str | datetime) -> int:
    return int(utc_timestamp(value).timestamp() * 1000)


def initialize_metrics(connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS scan_metrics (
        run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
        day_utc TEXT NOT NULL, exchange_id TEXT NOT NULL, market_type TEXT NOT NULL,
        workload_hash TEXT NOT NULL, status TEXT NOT NULL, metrics_json TEXT NOT NULL)""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_scan_metrics_time ON scan_metrics(created_at_ms,run_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_scan_metrics_workload ON scan_metrics(day_utc,exchange_id,market_type,workload_hash)")
    connection.execute("""CREATE TABLE IF NOT EXISTS scan_daily (
        day_utc TEXT NOT NULL, exchange_id TEXT NOT NULL, market_type TEXT NOT NULL,
        workload_hash TEXT NOT NULL, summary_json TEXT NOT NULL,
        PRIMARY KEY(day_utc,exchange_id,market_type,workload_hash)) WITHOUT ROWID""")


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else 0.0


def compact_scan(*, request: dict, result: dict, payload_bytes: int) -> dict:
    items = result.get("items", [])
    items = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    metrics = result.get("metrics", {})
    metrics = metrics if isinstance(metrics, dict) else {}
    counters = metrics.get("counters", {})
    counters = counters if isinstance(counters, dict) else {}
    timings = metrics.get("timings_seconds", {})
    timings = timings if isinstance(timings, dict) else {}
    provenance = result.get("provenance", {})
    provenance = provenance if isinstance(provenance, dict) else {}
    workload = {"request": request, "symbols": sorted(str(item.get("candidate", {}).get("symbol", "")) for item in items),
                "config_sha256": provenance.get("config_sha256")}
    status = str(result.get("status", "unknown"))
    elapsed = _number(result.get("duration_seconds", result.get("elapsed_seconds", metrics.get("elapsed_seconds", timings.get("scan_total", 0)))))
    return {
        "workload_hash": hashlib.sha256(canonical(workload).encode()).hexdigest(),
        "status": status, "scans": 1, "failed_scans": int(status == "failed"), "degraded_scans": int(status == "degraded"),
        "analyzed_markets": sum(item.get("status") == "analyzed" for item in items),
        "failed_markets": sum(item.get("status") == "failed" for item in items),
        "actionable_markets": sum(item.get("actionable") is True for item in items),
        "elapsed_seconds": elapsed, "http_requests": _number(counters.get("http_requests")),
        "exchange_operation_attempts": _number(counters.get("exchange_operation_attempts")),
        "cache_hits": _number(counters.get("cache_hits")), "signal_cache_hits": _number(counters.get("signal_cache_hits")),
        "payload_bytes": payload_bytes, "execution_timeframe": request.get("execution_timeframe"),
        "config_sha256": provenance.get("config_sha256"),
        "timings_seconds": {str(key): _number(value) for key, value in list(timings.items())[:100]},
        "counters": {str(key): _number(value) for key, value in list(counters.items())[:100]},
    }


def _adjust_daily(connection, key: tuple, value: dict, sign: int, timestamp_ms: int, *, previous: dict | None = None) -> None:
    row = connection.execute("SELECT summary_json FROM scan_daily WHERE day_utc=? AND exchange_id=? AND market_type=? AND workload_hash=?", key).fetchone()
    summary = json.loads(row[0]) if row else {field: 0 for field in _SUM_FIELDS}
    for field in _SUM_FIELDS:
        summary[field] += sign * value[field] - (previous[field] if previous else 0)
    if summary["scans"] <= 0:
        connection.execute("DELETE FROM scan_daily WHERE day_utc=? AND exchange_id=? AND market_type=? AND workload_hash=?", key)
        return
    # Updates remove the old contribution before adding the replacement. The
    # metric row has already been upserted, so maxima/bounds can be recomputed
    # only when an existing maximum might have changed.
    if sign < 0 or "first_scan_ms" not in summary or (previous and previous["elapsed_seconds"] >= summary.get("maximum_elapsed_seconds", 0) and value["elapsed_seconds"] < previous["elapsed_seconds"]):
        bounds = connection.execute("SELECT MIN(created_at_ms),MAX(created_at_ms) FROM scan_metrics WHERE day_utc=? AND exchange_id=? AND market_type=? AND workload_hash=?", key).fetchone()
        durations = connection.execute("SELECT metrics_json FROM scan_metrics WHERE day_utc=? AND exchange_id=? AND market_type=? AND workload_hash=?", key)
        summary.update(first_scan_ms=bounds[0] or timestamp_ms, last_scan_ms=bounds[1] or timestamp_ms,
                       maximum_elapsed_seconds=max((json.loads(item[0])["elapsed_seconds"] for item in durations), default=0.0))
    else:
        summary["first_scan_ms"] = min(summary["first_scan_ms"], timestamp_ms)
        summary["last_scan_ms"] = max(summary["last_scan_ms"], timestamp_ms)
        summary["maximum_elapsed_seconds"] = max(summary["maximum_elapsed_seconds"], value["elapsed_seconds"])
    connection.execute("INSERT INTO scan_daily VALUES (?,?,?,?,?) ON CONFLICT(day_utc,exchange_id,market_type,workload_hash) DO UPDATE SET summary_json=excluded.summary_json", (*key, canonical(summary)))


def upsert_scan_metrics(connection, *, run_id: str, created_at: str, exchange_id: str,
                        market_type: str, request: dict, result: dict, payload_bytes: int) -> None:
    timestamp = utc_timestamp(created_at)
    timestamp_ms = epoch_ms(timestamp)
    day = timestamp.date().isoformat()
    value = compact_scan(request=request, result=result, payload_bytes=payload_bytes)
    old = connection.execute("SELECT day_utc,exchange_id,market_type,workload_hash,created_at_ms,metrics_json FROM scan_metrics WHERE run_id=?", (run_id,)).fetchone()
    key = (day, exchange_id, market_type, value["workload_hash"])
    connection.execute("""INSERT INTO scan_metrics VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(run_id) DO UPDATE SET created_at=excluded.created_at,created_at_ms=excluded.created_at_ms,
        day_utc=excluded.day_utc,exchange_id=excluded.exchange_id,market_type=excluded.market_type,
        workload_hash=excluded.workload_hash,status=excluded.status,metrics_json=excluded.metrics_json""",
                       (run_id, timestamp.isoformat(), timestamp_ms, *key, value["status"], canonical(value)))
    previous = json.loads(old[5]) if old else None
    if old and tuple(old[:4]) == key:
        _adjust_daily(connection, key, value, 1, timestamp_ms, previous=previous)
    else:
        if old:
            _adjust_daily(connection, tuple(old[:4]), previous, -1, old[4])
        _adjust_daily(connection, key, value, 1, timestamp_ms)


def archive_signature(request: dict, result: dict) -> str:
    """Sample routine diagnostics by decision/configuration state, not wall time."""
    items = []
    for item in result.get("items", []):
        signal = item.get("signal") or {}
        items.append({"symbol": item.get("candidate", {}).get("symbol"), "fingerprint": signal.get("fingerprint"),
                      "action": signal.get("action"), "status": item.get("status"), "actionable": item.get("actionable"),
                      "error_code": item.get("error_code"), "blocked_reasons": item.get("blocked_reasons", [])})
    return hashlib.sha256(canonical({"request": request, "status": result.get("status"), "items": items,
        "error_code": result.get("error_code"), "errors": result.get("errors", []),
        "rejections": result.get("rejections", []), "config_sha256": result.get("provenance", {}).get("config_sha256")}).encode()).hexdigest()
