"""Bounded public integration pilot, not an operational soak or strategy approval."""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from signal_bot.campaigns import ResearchCampaigns
from signal_bot.config import RegimeBotConfig
from signal_bot.engine import RegimeSignalEngine
from signal_bot.futures_evidence import FundingEvidenceCollector
from signal_bot.history import HistoryService
from signal_bot.monitoring import ManagedMonitor, MonitorPolicy
from signal_bot.operations import market_access, paper_account
from signal_bot.paper_monitor import observe_paper_scan
from signal_bot.replay import ReplayStore
from signal_bot.runtime import RequestDeadline, RuntimeMetrics
from signal_bot.scanner import MarketScanner, ScanRequest
from signal_bot.service import CCXTMarketDataClient
from signal_bot.storage import SignalStore
from signal_bot.storage_maintenance import StorageMaintenance


class _BoundedHistoryClient:
    """Adapt history argument order to one hardened, shared public client."""

    def __init__(self, client, *, deadline, maximum_operations=120):
        if isinstance(maximum_operations, bool) or not isinstance(maximum_operations, int) or maximum_operations < 1:
            raise ValueError("maximum_operations must be a positive integer.")
        self.client, self.deadline = client, deadline
        self.maximum_operations, self.operations = maximum_operations, 0

    @property
    def timeframes(self):
        return self.client.timeframes

    def _before_operation(self):
        self.deadline.check("bounded public history")
        if self.operations >= self.maximum_operations:
            raise RuntimeError("Public-history request operation limit reached before download completed.")
        self.operations += 1

    def load_markets(self):
        self._before_operation()
        return self.client.load_markets()

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self._before_operation()
        # HistoryClient uses (since, limit); the hardened client uses
        # (limit, since). Keywords avoid swapping a timestamp and row count.
        return self.client.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=limit)


def _pin_scan_replay(store, runs):
    """Retain real evidence from this pilot, including its candle dependencies."""
    archive = ReplayStore(store)
    for run in runs:
        for item in run.get("items", []):
            snapshot_id = item.get("replay_id")
            if item.get("status") != "analyzed" or not snapshot_id:
                continue
            snapshot = archive.get(snapshot_id)
            with store._connection() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO replay_pins VALUES (?,?,?,?)",
                    (snapshot_id, "public_integration_pilot", run["run_id"], datetime.now(UTC).isoformat()),
                )
            return {"snapshot_id": snapshot_id, "run_id": run["run_id"], "symbol": snapshot["candidate"]["symbol"]}
    raise RuntimeError("Public pilot has no captured scan replay to verify after restoration.")


def _verify_pilot_restore(maintenance, backup, *, output_dir, snapshot_id):
    restore_to = (Path(output_dir) / "pilot-restores" / f"restored-{uuid4().hex}.sqlite3").resolve()
    receipt = maintenance.verify_backup(backup["path"], restore_to=restore_to, verify_replays=True)
    restored_path, source_path = receipt.get("restored_to"), receipt.get("path")
    isolated = (
        receipt.get("verified") is True and receipt.get("protected_records_match") is True
        and isinstance(restored_path, str) and Path(restored_path).resolve() == restore_to
        and restore_to.is_file() and restore_to != Path(backup["path"]).resolve()
        and isinstance(source_path, str) and Path(source_path).resolve() == Path(backup["path"]).resolve()
    )
    replays = receipt.get("replays", {})
    checked, results = replays.get("checked"), replays.get("results", [])
    replayed = (
        isolated and replays.get("requested") is True and replays.get("passed") is True
        and type(checked) is int and checked >= 1 and replays.get("pinned_snapshots") == checked
        and replays.get("remaining_unchecked") == 0 and len(results) == checked
        and all(row.get("passed") is True for row in results)
        and any(row.get("snapshot_id") == snapshot_id for row in results)
    )
    return ({**backup, "requested_restore_to": str(restore_to), "restore_verification": receipt},
            {"isolated_restore_verified": isolated, "restored_scan_replay_verified": replayed})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="artifacts/production-public.json")
    parser.add_argument("--db", default="artifacts/production-public.db")
    parser.add_argument("--historical-days", type=int, default=90)
    args = parser.parse_args()
    if not 90 <= args.historical_days <= 120:
        parser.error("historical-days must be from 90 through 120 for this bounded integration pilot.")
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    output = {"started_at": datetime.now(UTC).isoformat(), "execution_enabled": False,
              "external_alerts_enabled": False, "operational_soak_completed": False,
              "strategy_profitability_demonstrated": False, "checks": {}}
    try:
        store = SignalStore(args.db)
        config = RegimeBotConfig()
        scanner = MarketScanner(RegimeSignalEngine(config), store=store)
        request = ScanRequest(exchange_id="kucoinfutures", symbols=("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"))
        tracker = paper_account(store, config, account_id="public-integration-pilot")
        runs = []
        monitor = ManagedMonitor(scanner, request, store=store, tracker=tracker,
                                 policy=MonitorPolicy(scan_interval_seconds=1, quote_interval_seconds=1),
                                 on_scan=lambda report: runs.append(report.to_dict()),
                                 observe_scan=lambda scanner, account, report: observe_paper_scan(scanner, account, report, request=request))
        output["monitor"] = monitor.run(iterations=3)
        output["scans"] = runs
        output["paper"] = tracker.summary()
        output["checks"]["managed_public_scans"] = len(runs) == 3 and all(row["status"] == "complete" for row in runs)
        output["checks"]["monitor_stopped_cleanly"] = output["monitor"]["state"] == "stopped" and not output["monitor"].get("last_error")
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        with market_access(store):
            rates = FundingEvidenceCollector(CCXTMarketDataClient("kucoinfutures", "swap")).collect("BTC/USDT:USDT", now - timedelta(days=7), now)
        output["funding_rate_collection"] = rates
        output["checks"]["public_rate_collection_finished"] = rates["collection_finished"]
        output["checks"]["rate_only_remains_incomplete"] = rates["complete"] is False and rates["rate_coverage_verified"] is False
        # Keep the user's 15m/1h/4h configuration and a bounded 90-day pilot.
        # This short period is an integration exercise, not multi-regime evidence.
        history_transport = CCXTMarketDataClient("kucoinfutures", "swap")
        history_deadline = RequestDeadline.from_timeout(300)
        history_metrics = RuntimeMetrics()
        history_client = _BoundedHistoryClient(history_transport, deadline=history_deadline, maximum_operations=120)
        output["history_bounds"] = {"maximum_exchange_operations": 120, "timeout_seconds": 300,
                                    "maximum_days": 120, "timeframes": ["15m", "1h", "4h"]}
        with market_access(store):
            try:
                with history_transport.operation_context(deadline=history_deadline, metrics=history_metrics):
                    _, datasets = HistoryService(store=store, client_factory=lambda *_: history_client).download_bundle(
                        exchange_id="kucoinfutures", market_type="swap", symbol="BTC/USDT:USDT",
                        timeframes=("15m", "1h", "4h"), start=now - timedelta(days=args.historical_days), end=now,
                        output_dir=destination.parent / "pilot-history", strict_gaps=True, limit=500)
            finally:
                output["history_metrics"] = {"exchange_operations": history_client.operations, **history_metrics.to_dict()}
        campaigns = ResearchCampaigns(store)
        frozen = campaigns.freeze({"name": "Bounded public BTC integration pilot",
                                   "datasets": {"BTC/USDT:USDT": {timeframe: str(row.path) for timeframe, row in datasets.items()}},
                                   "execution_timeframe": "15m", "window_bars": 4320, "monte_carlo_simulations": 200,
                                   "prior_inspection": "unknown", "notes": "Pipeline integration only. Fixed watchlist, incomplete historical futures evidence, short sample."}, config=config)
        output["campaign_id"] = frozen["campaign_id"]
        study = campaigns.run(frozen["campaign_id"])
        output["research"] = study
        output["checks"]["frozen_research_completed"] = bool(study["assets"]) and not study["live_ready"]
        maintenance = StorageMaintenance(store)
        output["maintenance"] = maintenance.run(max_batches=4)
        output["pinned_scan_replay"] = _pin_scan_replay(store, runs)
        backup = maintenance.backup(reason="manual")
        output["backup"], restore_checks = _verify_pilot_restore(
            maintenance, backup, output_dir=destination.parent,
            snapshot_id=output["pinned_scan_replay"]["snapshot_id"],
        )
        output["checks"].update(restore_checks)
    except Exception as exc:
        output["error"] = f"{type(exc).__name__}: {exc}"
    output["completed_at"] = datetime.now(UTC).isoformat()
    output["passed"] = not output.get("error") and bool(output["checks"]) and all(output["checks"].values())
    destination.write_text(json.dumps(output, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"passed": output["passed"], "checks": output["checks"], "error": output.get("error"), "output": str(destination)}, indent=2))
    return 0 if output["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
