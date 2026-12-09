"""Frozen research inputs and resumable, fixed-configuration evaluations.

Hashes detect modification against the persisted manifest. This is a local audit
trail, not external notarization or proof that the researcher never saw a period.
Asset studies remain separate; they are not presented as a shared portfolio.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import platform
import shutil
import sys
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

from .config import RegimeBotConfig
from .futures_research import parse_futures_inputs
from .monitoring import MonitorLease, MonitorLeaseLost
from .profile_research import (
    MAX_COMPARISON_STUDIES,
    PROFILE_COMPARISON_MODE,
    compare_asset,
    comparison_plan,
    comparison_report,
    validate_comparison_asset,
)
from .replay import canonical_json, frame_records
from .research import ResearchService, ValidationThresholds, _prepare_research_frames
from .research_runtime import ResearchOwnership, research_context
from .storage import SignalStore
from .validation import ensure_unique_timeframes, normalize_timeframe, prepare_ohlcv
from .venue import DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE, normalize_symbol

MAX_INPUT_BYTES = 256 * 1024**2


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def code_identity() -> dict[str, Any]:
    root = Path(__file__).parent
    modules = {path.name: _hash(path.read_bytes()) for path in sorted(root.glob("*.py"))}
    packages = {}
    for name in ("market-signal-bot", "numpy", "pandas", "ccxt"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = "unavailable"
    return {"python_modules_sha256": _hash(canonical_json(modules).encode()),
            "modules": modules, "python": sys.version.split()[0],
            "platform": platform.platform(), "packages": packages}


def _write(path: Path, data: bytes) -> None:
    """Publish a fully flushed file without exposing an incomplete result."""
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _transaction(store: SignalStore):
    """Rollback failures for both short-lived files and guarded memory stores."""
    with store._connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


class ResearchCampaigns:
    def __init__(self, store: SignalStore, *, directory: str | Path | None = None) -> None:
        self.store = store
        self.directory = Path(directory or (Path(store.path).parent / "research_campaigns")).resolve()
        with store._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS research_campaigns (
                    campaign_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                    name TEXT NOT NULL, manifest_json TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL, directory TEXT NOT NULL,
                    status TEXT NOT NULL, updated_at TEXT NOT NULL,
                    result_sha256 TEXT, error TEXT
                );
                CREATE INDEX IF NOT EXISTS research_campaign_created ON research_campaigns(created_at);
                CREATE TABLE IF NOT EXISTS research_campaign_files (
                    campaign_id TEXT NOT NULL REFERENCES research_campaigns(campaign_id),
                    file_name TEXT NOT NULL, sha256 TEXT NOT NULL, payload BLOB NOT NULL,
                    PRIMARY KEY(campaign_id,file_name)
                );
            """)

    def freeze(self, spec: dict[str, Any], *, config: RegimeBotConfig | None = None) -> dict[str, Any]:
        """Copy local CSV inputs before any evaluation; never fetch during a run.

        spec datasets: {canonical_symbol: {timeframe: local_csv_path}}.
        Optional futures_inputs maps symbols to complete evidence JSON paths.
        """
        allowed = {"name", "datasets", "futures_inputs", "execution_timeframe", "starting_equity",
                   "risk_percent", "maximum_notional_multiple", "monte_carlo_simulations", "window_bars",
                   "prior_inspection", "universe_source", "thresholds", "notes", "mode"}
        comparison_fields = {"profiles", "baseline_profile", "calendar", "comparison_purpose", "prior_trials"}
        comparison = isinstance(spec, dict) and spec.get("mode") == PROFILE_COMPARISON_MODE
        if comparison:
            allowed |= comparison_fields
        if not isinstance(spec, dict) or set(spec) - allowed:
            raise ValueError("Campaign specification contains unsupported fields.")
        if spec.get("mode", "single_profile_validation") not in {"single_profile_validation", PROFILE_COMPARISON_MODE}:
            raise ValueError("Unsupported research campaign mode.")
        active_config = config or RegimeBotConfig()
        active_config.validate()
        plan = comparison_plan(spec, active_config) if comparison else None
        name = str(spec.get("name", "")).strip()
        if not name or len(name) > 160:
            raise ValueError("Campaign name must contain 1 to 160 characters.")
        datasets = spec.get("datasets")
        if not isinstance(datasets, dict) or not datasets or len(datasets) > 100:
            raise ValueError("Provide local datasets for 1 to 100 explicitly selected markets.")
        if plan is not None and len(datasets) * len(plan["profiles"]) > MAX_COMPARISON_STUDIES:
            raise ValueError(f"A profile comparison supports at most {MAX_COMPARISON_STUDIES} declared market/profile studies; use a smaller fixed experiment.")
        evidence_paths = spec.get("futures_inputs", {})
        if not isinstance(evidence_paths, dict):
            raise ValueError("futures_inputs must map markets to local evidence files.")
        normalized_evidence = {}
        selected_symbols = {normalize_symbol(symbol) for symbol in datasets}
        for symbol, path in evidence_paths.items():
            canonical = normalize_symbol(symbol)
            if canonical in normalized_evidence or canonical not in selected_symbols:
                raise ValueError("Futures evidence contains a duplicate or unused market.")
            normalized_evidence[canonical] = path
        execution = normalize_timeframe(spec.get("execution_timeframe", "15m"))
        simulations = spec.get("monte_carlo_simulations", 2000)
        if isinstance(simulations, bool) or not isinstance(simulations, int) or not 100 <= simulations <= 10000:
            raise ValueError("monte_carlo_simulations must be from 100 through 10000.")
        window = spec.get("window_bars", 2880)
        if isinstance(window, bool) or not isinstance(window, int) or window < active_config.minimum_bars + 2:
            raise ValueError("window_bars must exceed the strategy warm-up by at least two bars.")
        inspected = spec.get("prior_inspection", "unknown")
        if inspected not in {"unknown", "previously_inspected", "declared_unseen"}:
            raise ValueError("prior_inspection must be unknown, previously_inspected, or declared_unseen.")
        thresholds = ValidationThresholds(**spec.get("thresholds", {}))
        thresholds.validate()
        options = {"execution_timeframe": execution, "starting_equity": spec.get("starting_equity", 10000.0),
                   "risk_percent": spec.get("risk_percent"), "maximum_notional_multiple": spec.get("maximum_notional_multiple"),
                   "allow_short": True}
        if comparison:
            del options["execution_timeframe"]
        for key in ("starting_equity", "risk_percent", "maximum_notional_multiple"):
            value = options[key]
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                      or not 0 < value < float("inf")):
                raise ValueError(f"{key} must be a positive finite number.")
        now = datetime.now(UTC).isoformat()
        campaign_id = uuid4().hex
        destination = self.directory / campaign_id
        staging = self.directory / (".staging-" + campaign_id)
        staging.mkdir(parents=True)
        assets = {}
        try:
            for symbol, paths in sorted(datasets.items()):
                canonical = normalize_symbol(symbol)
                if canonical in assets:
                    raise ValueError("Duplicate canonical market in campaign.")
                if not isinstance(paths, dict) or not 1 <= len(paths) <= 8:
                    raise ValueError(f"{canonical} requires one to eight timeframe CSVs.")
                ensure_unique_timeframes(paths)
                paths = {normalize_timeframe(timeframe): value for timeframe, value in paths.items()}
                if execution not in paths:
                    raise ValueError(f"{canonical} requires its execution-timeframe CSV.")
                frames, metadata, raw_frames, sources = {}, {}, {}, {}
                for timeframe, value in sorted(paths.items()):
                    path = Path(value).expanduser().resolve()
                    if not path.is_file() or path.stat().st_size > MAX_INPUT_BYTES:
                        raise ValueError("Dataset must be an existing local CSV smaller than 256 MiB.")
                    with path.open("rb") as stream:
                        raw_bytes = stream.read(MAX_INPUT_BYTES + 1)
                    if len(raw_bytes) > MAX_INPUT_BYTES:
                        raise ValueError("Dataset grew beyond the 256 MiB campaign limit while reading.")
                    raw_frames[timeframe] = pd.read_csv(io.BytesIO(raw_bytes), float_precision="round_trip")
                    sources[timeframe] = (path, _hash(raw_bytes))
                normalized, data_quality = _prepare_research_frames(raw_frames, minimum_bars=active_config.minimum_bars)
                for timeframe, frame in sorted(normalized.items()):
                    path, source_hash = sources[timeframe]
                    frames[timeframe] = frame_records(frame)
                    metadata[timeframe] = {"source_path": str(path), "source_sha256": source_hash,
                                           "rows": len(frame), "start": frames[timeframe][0]["timestamp"],
                                           "end": frames[timeframe][-1]["timestamp"]}
                evidence_path = normalized_evidence.get(canonical)
                evidence = None
                if evidence_path:
                    with Path(evidence_path).open("rb") as stream:
                        evidence_bytes = stream.read(MAX_INPUT_BYTES + 1)
                    if len(evidence_bytes) > MAX_INPUT_BYTES:
                        raise ValueError("Futures evidence exceeds the 256 MiB campaign limit.")
                    evidence = parse_futures_inputs(json.loads(evidence_bytes))
                if evidence and evidence.contract_spec.symbol != canonical:
                    raise ValueError("Futures evidence belongs to another symbol.")
                coverage = validate_comparison_asset(
                    normalized, symbol=canonical, plan=plan, config=active_config, futures_inputs=evidence,
                ) if plan is not None else None
                body = canonical_json({"symbol": canonical, "frames": frames,
                                       "futures_inputs": evidence.to_dict() if evidence else None}).encode()
                if len(body) > MAX_INPUT_BYTES:
                    raise ValueError("Combined market input exceeds the 256 MiB campaign limit.")
                filename = _hash(canonical.encode())[:20] + ".json.gz"
                _write(staging / filename, gzip.compress(body, mtime=0))
                assets[canonical] = {"file": filename, "sha256": _hash(body), "bytes": len(body),
                                     "datasets": metadata, "data_quality": data_quality, "funding_evidence_supplied": evidence is not None}
                if coverage is not None:
                    assets[canonical]["comparison_coverage"] = coverage
            manifest = {"schema_version": 1, "campaign_id": campaign_id, "name": name, "frozen_at": now,
                        "exchange_id": DEFAULT_EXCHANGE_ID, "market_type": DEFAULT_MARKET_TYPE,
                        "strategy": asdict(active_config), "thresholds": asdict(thresholds), "options": options,
                        "monte_carlo_simulations": simulations, "block_lengths": [5, 10, 20],
                        "minimum_blocks": 20, "confidence": .95, "seed": 42,
                        "rolling": {"window_bars": window, "step_bars": window, "optimized": False},
                        "prior_inspection": inspected, "universe_source": str(spec.get("universe_source", "explicit_fixed_watchlist")),
                        "point_in_time_universe_verified": False, "notes": str(spec.get("notes", "")),
                        "code": code_identity(), "assets": assets}
            if plan is not None:
                manifest.update(schema_version=2, mode=PROFILE_COMPARISON_MODE, comparison=plan)
                del manifest["rolling"]
            encoded = canonical_json(manifest).encode()
            _write(staging / "manifest.json", encoded)
            os.replace(staging, destination)
            with _transaction(self.store) as connection:
                connection.execute("INSERT INTO research_campaigns VALUES (?,?,?,?,?,?,'frozen',?,NULL,NULL)",
                                   (campaign_id, now, name, encoded.decode(), _hash(encoded), str(destination), now))
                for path in sorted(destination.iterdir()):
                    body = path.read_bytes()
                    connection.execute("INSERT INTO research_campaign_files VALUES (?,?,?,?)", (campaign_id, path.name, _hash(body), body))
            return {"campaign_id": campaign_id, "status": "frozen", "manifest": manifest, "manifest_sha256": _hash(encoded)}
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            # Preserve any published directory if registry insertion failed: it is
            # recoverable evidence, not a completed registered campaign.
            raise

    def _file(self, record: dict[str, Any], filename: str) -> bytes:
        if Path(filename).name != filename:
            raise ValueError("Invalid campaign evidence filename.")
        with self.store._connection() as connection:
            row = connection.execute("SELECT sha256,payload FROM research_campaign_files WHERE campaign_id=? AND file_name=?",
                                     (record["campaign_id"], filename)).fetchone()
        if row is None or _hash(row["payload"]) != row["sha256"]:
            raise ValueError("Campaign database evidence integrity check failed.")
        campaign_id = record["campaign_id"]
        if not isinstance(campaign_id, str) or Path(campaign_id).name != campaign_id or campaign_id in {".", ".."}:
            raise ValueError("Invalid campaign identity for evidence materialization.")
        # A restored database must not reuse another installation's working
        # directory just because it still exists. Separate DB leases cannot
        # fence writes to a shared external result file.
        destination = self.directory / campaign_id
        if destination.resolve().parent != self.directory:
            raise ValueError("Campaign working directory must stay within its configured root.")
        destination.mkdir(parents=True, exist_ok=True)
        if Path(record["directory"]) != destination:
            record["directory"] = str(destination)
            with _transaction(self.store) as connection:
                connection.execute("UPDATE research_campaigns SET directory=? WHERE campaign_id=?", (str(destination), record["campaign_id"]))
        path = destination / filename
        if path.exists():
            with path.open("rb") as stream:
                content = stream.read(len(row["payload"]) + 1)
            if _hash(content) != row["sha256"]:
                label = "result" if filename == "result.json" else "manifest" if filename == "manifest.json" else "dataset"
                raise ValueError(f"Campaign {label} integrity check failed for its working copy.")
            return content
        _write(path, bytes(row["payload"]))
        return bytes(row["payload"])

    def get(self, campaign_id: str) -> dict[str, Any]:
        with self.store._connection() as connection:
            row = connection.execute("SELECT * FROM research_campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if row is None:
            raise KeyError("Research campaign does not exist.")
        record = dict(row)
        manifest_bytes = self._file(record, "manifest.json")
        if _hash(manifest_bytes) != record["manifest_sha256"] or manifest_bytes.decode() != record["manifest_json"]:
            raise ValueError("Frozen campaign manifest integrity check failed.")
        record["manifest"] = json.loads(record.pop("manifest_json"))
        if record["status"] == "completed":
            content = self._file(record, "result.json")
            if _hash(content) != record["result_sha256"]:
                raise ValueError("Campaign result integrity check failed.")
            record["result"] = json.loads(content)
        return record

    def recent(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be from 1 through 500.")
        with self.store._connection() as connection:
            rows = [dict(row) for row in connection.execute(
                "SELECT campaign_id,created_at,name,status,updated_at,manifest_sha256,result_sha256,error,manifest_json FROM research_campaigns ORDER BY created_at DESC LIMIT ?", (limit,))]
        for row in rows:
            manifest = json.loads(row.pop("manifest_json"))
            row["mode"] = manifest.get("mode", "single_profile_validation")
            if row["mode"] == PROFILE_COMPARISON_MODE:
                row["profiles"] = [profile["id"] for profile in manifest["comparison"]["profiles"]]
                row["baseline_profile"] = manifest["comparison"]["baseline_profile"]
        return rows

    def run(self, campaign_id: str) -> dict[str, Any]:
        record = self.get(campaign_id)
        if record["status"] == "completed":
            return record["result"]
        manifest = record["manifest"]
        identity = code_identity()
        if identity["python_modules_sha256"] != manifest["code"]["python_modules_sha256"]:
            raise ValueError("Code changed since this campaign was frozen. Run the recorded code version or freeze a new campaign.")
        if identity["packages"] != manifest["code"]["packages"]:
            raise ValueError("Research dependencies changed since freezing; reproduce the recorded environment.")
        if identity["python"] != manifest["code"]["python"]:
            raise ValueError("Python changed since freezing; reproduce the recorded interpreter version.")
        lease = MonitorLease(self.store, "research:" + campaign_id, lease_seconds=60)
        with ResearchOwnership(lease) as ownership:
            try:
                with research_context(ownership.checkpoint):
                    return self._run_owned(record, manifest, ownership)
            except BaseException as exc:
                try:
                    with _transaction(self.store) as connection:
                        # An expired or replaced worker must not overwrite the
                        # new owner's campaign state, even while reporting error.
                        lease._assert_connection(connection)
                        connection.execute("UPDATE research_campaigns SET status='failed',updated_at=?,error=? WHERE campaign_id=? AND status='running'",
                                           (datetime.now(UTC).isoformat(), str(exc)[:2000], campaign_id))
                except MonitorLeaseLost:
                    pass
                except Exception as cleanup_error:
                    exc.add_note(f"Recording the research failure also failed: {cleanup_error}")
                raise

    def _run_owned(self, record: dict[str, Any], manifest: dict[str, Any],
                   ownership: ResearchOwnership) -> dict[str, Any]:
        campaign_id = record["campaign_id"]
        lease = ownership.lease
        with _transaction(self.store) as connection:
            # A surviving active worker keeps its lease. After process death,
            # the expired lease permits a complete deterministic retry.
            lease._assert_connection(connection)
            changed = connection.execute("UPDATE research_campaigns SET status='running',updated_at=?,error=NULL WHERE campaign_id=? AND status IN ('frozen','failed','running')",
                                         (datetime.now(UTC).isoformat(), campaign_id)).rowcount
        if changed != 1:
            raise ValueError("Campaign was completed by another worker; reload the recorded result.")
        research = ResearchService(RegimeBotConfig.from_dict(manifest["strategy"]),
                                   thresholds=ValidationThresholds(**manifest["thresholds"]))
        results = {}

        assert_owned = ownership.assert_current

        for symbol, asset in manifest["assets"].items():
            assert_owned()
            with gzip.GzipFile(fileobj=io.BytesIO(self._file(record, asset["file"])), mode="rb") as handle:
                raw = handle.read(MAX_INPUT_BYTES + 1)
            if len(raw) != asset["bytes"] or len(raw) > MAX_INPUT_BYTES or _hash(raw) != asset["sha256"]:
                raise ValueError(f"Frozen dataset integrity check failed for {symbol}.")
            inputs = json.loads(raw)
            frames = {key: prepare_ohlcv(pd.DataFrame(value)) for key, value in inputs["frames"].items()}
            if manifest.get("mode") == PROFILE_COMPARISON_MODE:
                results[symbol] = compare_asset(
                    symbol=symbol, frames=frames, futures_inputs=inputs["futures_inputs"],
                    manifest=manifest, research=research, assert_owned=assert_owned,
                )
                continue
            options = {**manifest["options"], "symbol": symbol, "frames": frames, "futures_inputs": inputs["futures_inputs"]}
            validation = research.full_validation(**options, monte_carlo_simulations=manifest["monte_carlo_simulations"])
            assert_owned()
            rolling = research.walk_forward(**options, window_bars=manifest["rolling"]["window_bars"],
                                             step_bars=manifest["rolling"]["step_bars"])
            results[symbol] = {"validation": validation, "rolling": rolling}
        assert_owned()
        result = {"campaign_id": campaign_id, "manifest_sha256": record["manifest_sha256"],
                  "completed_at": datetime.now(UTC).isoformat(), "assets": results,
                  "scope": "separate_fixed_watchlist_asset_studies", "shared_portfolio_simulated": False,
                  "live_ready": False, "prior_inspection": manifest["prior_inspection"],
                  "point_in_time_universe_verified": False,
                  "limitations": ["Current or manually selected markets do not establish a historical point-in-time universe.",
                                  "Each market is evaluated with its own capital; returns must not be summed as a portfolio.",
                                  "Frozen inputs cannot prove that a period was unseen or prevent selection across prior trials.",
                                  "Funding and contract-rule coverage remain conditional on supplied evidence."]}
        if manifest.get("mode") == PROFILE_COMPARISON_MODE:
            result = {
                "campaign_id": campaign_id, "manifest_sha256": record["manifest_sha256"],
                "completed_at": datetime.now(UTC).isoformat(), **comparison_report(manifest, results),
            }
        encoded = canonical_json(result).encode()
        assert_owned()
        with _transaction(self.store) as connection:
            lease._assert_connection(connection)
            _write(Path(record["directory"], "result.json"), encoded)
            lease._assert_connection(connection)
            connection.execute("INSERT INTO research_campaign_files VALUES (?,?,?,?) ON CONFLICT(campaign_id,file_name) DO UPDATE SET sha256=excluded.sha256,payload=excluded.payload",
                               (campaign_id, "result.json", _hash(encoded), encoded))
            connection.execute("UPDATE research_campaigns SET status='completed',updated_at=?,result_sha256=?,error=NULL WHERE campaign_id=? AND status='running'",
                               (datetime.now(UTC).isoformat(), _hash(encoded), campaign_id))
        return result
