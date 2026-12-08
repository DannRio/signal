from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from .alerts import (
    AlertPolicy,
    ConsoleAlertSink,
    JsonlAlertSink,
    WebhookAlertSink,
)
from .api import create_app
from .campaigns import ResearchCampaigns
from .config import RegimeBotConfig
from .decision_explanations import strategy_definition
from .engine import RegimeSignalEngine
from .evaluation import paper_evaluation
from .futures_evidence import FundingEvidenceCollector, reconcile_funding_evidence
from .futures_research import parse_futures_inputs
from .history import HistoryService
from .models import SignalAction, to_dict
from .monitoring import ManagedMonitor, MonitorPolicy, MonitorState
from .observability import summarize_scans
from .operations import MaintenanceWorker, market_access, paper_account
from .outbox import AlertOutbox
from .paper import PaperTracker
from .paper_monitor import observe_paper_scan
from .profiles import (
    DEFAULT_PROFILE_ID,
    normalize_timeframes,
    profile_catalog,
    resolve_profile,
    timeframe_plan,
)
from .replay import ReplayStore, replay_snapshot
from .research import ResearchService
from .scanner import MarketScanner, ScanRequest
from .service import CCXTMarketDataClient
from .storage import SignalStore
from .storage_maintenance import StorageMaintenance
from .venue import (
    DEFAULT_EXCHANGE_ID,
    DEFAULT_MARKET_TYPE,
    DEFAULT_QUOTE_CURRENCIES,
    KUCOIN_MAX_KLINE_LIMIT,
    enforce_venue,
    normalize_quote_currencies,
    normalize_symbol,
    normalize_symbols,
    validate_kline_limit,
    validate_notional_multiple,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="signal-machine",
        description=(
            "Professional signal research machine: dashboard, scanner, history, "
            "backtests, robustness validation, and persistent monitoring."
        ),
    )
    parser.add_argument("--config", default="")
    parser.add_argument("--db", default="data/signal_machine.db")
    subparsers = parser.add_subparsers(dest="command", required=True)

    profiles = subparsers.add_parser("profiles", help="Show configured timeframe profiles or preview a selection, without market access.")
    _add_profile_arguments(profiles)

    dashboard = subparsers.add_parser("dashboard", help="Run the local dashboard.")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8081)

    download = subparsers.add_parser("download", help="Download paginated OHLCV history.")
    _add_market_arguments(download)
    download.add_argument("--timeframes", default="15m,1h,4h")
    download.add_argument("--start", required=True)
    download.add_argument("--end", required=True)
    download.add_argument("--output-dir", default="data/history")
    download.add_argument("--strict-gaps", action="store_true")
    download.add_argument("--json", action="store_true")

    scan = subparsers.add_parser("scan", help="Scan and rank multiple markets.")
    _add_scan_arguments(scan)
    scan.add_argument("--json", action="store_true")

    metrics = subparsers.add_parser("metrics", help="Summarize measured scans by matching workload and cache state.")
    metrics.add_argument("--limit", type=int, default=100)
    snapshots = subparsers.add_parser("snapshots", help="List retained reproducible decisions.")
    snapshots.add_argument("--limit", type=int, default=50)
    replay = subparsers.add_parser("replay", help="Verify a frozen decision offline, or export its complete inputs.")
    replay.add_argument("snapshot_id", nargs="?")
    replay.add_argument("--file", default="", help="Replay a previously exported JSON snapshot.")
    replay.add_argument("--export", default="", help="Export complete snapshot JSON to this path.")
    paper_status = subparsers.add_parser("paper-status", help="Show paper observations and unresolved exposure.")
    paper_status.add_argument("--account", default="default")
    paper_evaluate = subparsers.add_parser("paper-evaluate", help="Evaluate actual shared-account outcomes with calendar blocks.")
    paper_evaluate.add_argument("--account", default="default")
    paper_evaluate.add_argument("--simulations", type=int, default=2000)
    paper_resume = subparsers.add_parser("paper-resume", help="Record an explicit risk-reference reset; unresolved exposure stays reserved.")
    paper_resume.add_argument("--account", default="default")
    paper_resume.add_argument("--reason", required=True)
    reconcile = subparsers.add_parser("paper-reconcile", help="Replay sourced missing observations under the recorded position policy.")
    reconcile.add_argument("--account", default="default")
    reconcile.add_argument("--file", required=True, help="JSON with position_id, observations, source and reason.")
    subparsers.add_parser("storage-status", help="Show actual database/WAL usage, retention backlog and verified backups.")
    maintenance = subparsers.add_parser("storage-maintain", help="Run bounded retention/archive batches.")
    maintenance.add_argument("--max-batches", type=int, default=4)
    backup = subparsers.add_parser("backup", help="Create an online SQLite backup and verify an isolated restore.")
    backup.add_argument("--reason", choices=("manual", "daily", "preupgrade"), default="manual")
    backup.add_argument("--destination", default=None)
    backup.add_argument("--verify-replays", action="store_true")
    verify = subparsers.add_parser("verify-backup", help="Verify backup integrity without replacing the working database.")
    verify.add_argument("path")
    verify.add_argument("--restore-to", default=None)
    verify.add_argument("--verify-replays", action="store_true")
    subparsers.add_parser("monitor-status", help="Read the persisted worker heartbeat, quote and scan health.")
    subparsers.add_parser("monitor-stop", help="Request a graceful stop from the current managed monitor.")
    readiness = subparsers.add_parser("monitor-readiness", help="Assess recorded monitor soak evidence; no elapsed history stays unproven.")
    readiness.add_argument("--minimum-days", type=float, default=7)
    readiness.add_argument("--minimum-markets", type=int, default=20)
    frozen = subparsers.add_parser("campaign-freeze", help="Freeze local data, code, parameters and evaluation rules before a run.")
    frozen.add_argument("--spec", required=True)
    campaign = subparsers.add_parser("campaign-run", help="Run a frozen campaign offline; verify all hashes before evaluation.")
    campaign.add_argument("campaign_id")
    campaigns = subparsers.add_parser("campaign-status", help="Inspect an immutable campaign or list recent campaigns.")
    campaigns.add_argument("campaign_id", nargs="?")
    funding = subparsers.add_parser("collect-funding", help="Preserve public funding rates; marks and independent schedules remain required.")
    funding.add_argument("--symbol", required=True, type=normalize_symbol)
    funding.add_argument("--start", required=True, help="Timezone-aware ISO timestamp.")
    funding.add_argument("--end", required=True, help="Timezone-aware ISO timestamp.")
    funding.add_argument("--output", required=True)
    reconcile_funding = subparsers.add_parser("reconcile-funding", help="Verify rate/mark/schedule evidence and export complete futures inputs.")
    reconcile_funding.add_argument("--file", required=True)
    reconcile_funding.add_argument("--output", required=True)
    benchmark = subparsers.add_parser("benchmark", help="Measure uncached and cached scans; public data only, no alerts or orders.")
    _add_scan_arguments(benchmark)
    benchmark.add_argument("--repetitions", type=int, default=2)

    backtest = subparsers.add_parser(
        "backtest-live",
        help="Download historical data and run a cost-aware backtest.",
    )
    _add_research_arguments(backtest)
    backtest.add_argument("--json", action="store_true")

    validate = subparsers.add_parser(
        "validate",
        help="Run chronological OOS, cost stress, and Monte Carlo validation.",
    )
    _add_research_arguments(validate)
    validate.add_argument("--monte-carlo", type=int, default=2000)
    validate.add_argument("--json", action="store_true")

    monitor = subparsers.add_parser(
        "monitor",
        help="Continuously scan, journal, and alert on confirmed signals.",
    )
    _add_scan_arguments(monitor)
    monitor.add_argument("--interval-seconds", type=int, default=15, help="Delay between completed scans; candle work is reused until inputs change.")
    monitor.add_argument("--quote-interval-seconds", type=int, default=15, help="Priority quote target; a synchronous in-flight HTTP request cannot be preempted.")
    monitor.add_argument("--iterations", type=int, default=0)
    monitor.add_argument(
        "--alert-sinks",
        default="console,jsonl",
        help="Comma-separated: console,jsonl,webhook.",
    )
    monitor.add_argument("--alert-cooldown-minutes", type=int, default=60)
    monitor.add_argument("--minimum-alert-confidence", type=float, default=0.0)
    monitor.add_argument("--minimum-alert-consensus", type=float, default=0.0)
    monitor.add_argument("--paper", action="store_true", help="Observe a hypothetical portfolio; never submit orders.")
    monitor.add_argument("--paper-account", default="default")
    monitor.add_argument("--paper-risk-budget-percent", type=float, default=2.0)
    monitor.add_argument("--paper-max-positions", type=int, default=5)
    monitor.add_argument("--paper-policy-file", default="", help="Explicit JSON policy overrides; otherwise existing accounts retain their recorded policy.")
    return parser


def _add_market_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--exchange",
        default=DEFAULT_EXCHANGE_ID,
        choices=(DEFAULT_EXCHANGE_ID,),
    )
    parser.add_argument(
        "--market-type",
        default=DEFAULT_MARKET_TYPE,
        choices=(DEFAULT_MARKET_TYPE,),
    )
    parser.add_argument(
        "--symbol",
        required=True,
        type=normalize_symbol,
        help="KuCoin USDT perpetual in CCXT notation, e.g. BTC/USDT:USDT.",
    )


def _add_profile_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", dest="profile_id", default=None, help="Named timeframe profile, or custom. Omitted fields use the 15m baseline.")
    parser.add_argument("--execution-timeframe", default=None)
    parser.add_argument("--context-timeframes", default=None)


def _add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--exchange",
        default=DEFAULT_EXCHANGE_ID,
        choices=(DEFAULT_EXCHANGE_ID,),
    )
    parser.add_argument(
        "--market-type",
        default=DEFAULT_MARKET_TYPE,
        choices=(DEFAULT_MARKET_TYPE,),
    )
    parser.add_argument("--symbols", default="")
    parser.add_argument("--auto-universe", action="store_true")
    parser.add_argument(
        "--quote-currencies",
        default=",".join(DEFAULT_QUOTE_CURRENCIES),
    )
    parser.add_argument("--max-markets", type=int, default=20)
    parser.add_argument(
        "--minimum-quote-volume", type=float, default=1_000_000.0
    )
    parser.add_argument("--maximum-spread-bps", type=float, default=25.0)
    parser.add_argument("--maximum-quote-age-seconds", type=float, default=30.0)
    parser.add_argument("--maximum-staleness-bars", type=int, default=1, choices=(1, 2, 3))
    parser.add_argument("--scan-timeout-seconds", type=float, default=180.0)
    parser.add_argument("--no-candle-cache", action="store_true", help="Fetch full windows for baseline measurements.")
    parser.add_argument("--no-replay-capture", action="store_true", help="Disable rolling diagnostic snapshots for this scan.")
    _add_profile_arguments(parser)
    parser.add_argument(
        "--limit",
        type=validate_kline_limit,
        default=KUCOIN_MAX_KLINE_LIMIT,
    )
    parser.add_argument("--equity", type=float, default=10_000.0)
    parser.add_argument("--risk-percent", type=float, default=None)
    parser.add_argument(
        "--maximum-notional-multiple",
        type=validate_notional_multiple,
        default=None,
        help="Position-notional cap as a multiple of equity; does not set KuCoin leverage.",
    )


def _add_research_arguments(parser: argparse.ArgumentParser) -> None:
    _add_market_arguments(parser)
    _add_profile_arguments(parser)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--equity", type=float, default=10_000.0)
    parser.add_argument("--risk-percent", type=float, default=None)
    parser.add_argument(
        "--maximum-notional-multiple",
        type=validate_notional_multiple,
        default=None,
        help="Position-notional cap as a multiple of equity; does not set KuCoin leverage.",
    )
    parser.add_argument("--output-dir", default="data/history")
    parser.add_argument("--strict-gaps", action="store_true")
    parser.add_argument("--futures-inputs", default="", help="JSON file containing sourced contract and historical funding evidence.")


def _config(path: str) -> RegimeBotConfig:
    return RegimeBotConfig.from_json(path) if path else RegimeBotConfig()


def _items(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


def _scan_request(args: argparse.Namespace) -> ScanRequest:
    exchange_id, market_type = enforce_venue(args.exchange, args.market_type)
    symbols = normalize_symbols(_items(args.symbols))
    auto = bool(args.auto_universe)
    if not symbols and not auto:
        auto = True
    profile = resolve_profile(args.profile_id, args.execution_timeframe, args.context_timeframes)
    return ScanRequest(
        exchange_id=exchange_id,
        market_type=market_type,
        execution_timeframe=profile["execution_timeframe"],
        context_timeframes=tuple(profile["context_timeframes"]),
        profile_id=profile["id"],
        symbols=symbols,
        auto_universe=auto,
        quote_currencies=normalize_quote_currencies(
            _items(args.quote_currencies)
        ),
        max_markets=args.max_markets,
        minimum_quote_volume=args.minimum_quote_volume,
        maximum_spread_bps=args.maximum_spread_bps,
        maximum_quote_age_seconds=args.maximum_quote_age_seconds,
        maximum_staleness_bars=args.maximum_staleness_bars,
        scan_timeout_seconds=args.scan_timeout_seconds,
        limit=args.limit,
        equity=args.equity,
        risk_percent=args.risk_percent,
        maximum_notional_multiple=args.maximum_notional_multiple,
        use_candle_cache=not args.no_candle_cache,
        capture_replay=not args.no_replay_capture,
    )


def _research_frames(
    history: HistoryService,
    args: argparse.Namespace,
):
    profile = resolve_profile(args.profile_id, args.execution_timeframe, args.context_timeframes)
    timeframes = tuple(profile["timeframes"])
    return history.download_bundle(
        exchange_id=args.exchange,
        market_type=args.market_type,
        symbol=args.symbol,
        timeframes=timeframes,
        start=args.start,
        end=args.end,
        output_dir=args.output_dir,
        strict_gaps=args.strict_gaps,
        limit=KUCOIN_MAX_KLINE_LIMIT,
    )


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _print_scan(report) -> None:
    print(
        f"{report.exchange_id} {report.market_type} | "
        f"{report.status.upper()} | {report.analyzed_markets} analyzed | "
        f"{report.actionable_markets} qualified | {report.blocked_markets} blocked | "
        f"{report.rejected_markets} rejected | {report.failed_markets} failed | "
        f"{report.duration_seconds:.1f}s"
    )
    for item in report.items:
        if item.signal is None:
            print(f"{item.rank:>2}. {item.candidate.symbol:<18} ERROR {item.error}")
            continue
        signal = item.signal
        if item.status == "blocked":
            print(f"{item.rank:>2}. {item.candidate.symbol:<18} BLOCKED [{item.error_code}]: " + "; ".join(item.blocked_reasons))
            continue
        print(
            f"{item.rank:>2}. {item.candidate.symbol:<18} "
            f"{signal.action.value.upper():<12} "
            f"{signal.regime.value:<16} alignment {signal.confidence:>5.1f}% "
            f"consensus {signal.consensus * 100:>3.0f}% score {signal.score:>6.1f}"
        )

        if item.contract_plan is not None:
            plan = item.contract_plan
            print(f"    {plan['contracts']:g} contracts | risk {plan['actual_risk_amount']:.2f} USDT | quote valid until {item.valid_until}")
    for rejection in report.rejections:
        print(f"  REJECT {rejection.symbol}: [{rejection.code}] {rejection.reason}")
    for error in report.errors:
        print(f"  ERROR [{error['code']}]: {error['message']}")


def _alert_sinks(value: str):
    sinks = []
    for name in _items(value.lower()):
        if name == "console":
            sinks.append(ConsoleAlertSink())
        elif name == "jsonl":
            sinks.append(JsonlAlertSink())
        elif name == "webhook":
            url = os.getenv("SIGNAL_ALERT_WEBHOOK_URL", "").strip()
            if not url:
                raise ValueError(
                    "SIGNAL_ALERT_WEBHOOK_URL is required for webhook alerts."
                )
            sinks.append(WebhookAlertSink(url))
        else:
            raise ValueError(f"Unknown alert sink: {name}")
    return tuple(sinks)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = _config(args.config)
        if args.command == "profiles":
            if any(value is not None for value in (args.profile_id, args.execution_timeframe, args.context_timeframes)):
                profile = resolve_profile(args.profile_id, args.execution_timeframe, args.context_timeframes)
                result = {"profile": profile, "plan": timeframe_plan(profile["execution_timeframe"], profile["context_timeframes"], config)}
            else:
                result = {"profiles": profile_catalog(config), "default_profile_id": DEFAULT_PROFILE_ID}
            _print_json({**result, "strategy": strategy_definition(config)})
            return 0
        store = SignalStore(args.db)

        if args.command in {"collect-funding", "reconcile-funding"}:
            destination = Path(args.output)
            if destination.exists():
                raise ValueError("Choose a new output filename to preserve existing funding evidence.")
            if args.command == "collect-funding":
                with market_access(store):
                    result = FundingEvidenceCollector(CCXTMarketDataClient(DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE)).collect(args.symbol, args.start, args.end)
                output = result
                success = result["collection_finished"]
            else:
                payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
                result = reconcile_funding_evidence(payload["rate_collection"], payload.get("marks"), payload.get("schedule"),
                                                      payload.get("contract_spec"), payload.get("contract_spec_source", ""),
                                                      payload.get("contract_spec_assumption", ""))
                output = result["futures_inputs"] if result["complete"] else result
                success = result["complete"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(output, indent=2, allow_nan=False))
                stream.flush()
                os.fsync(stream.fileno())
            _print_json({"output": str(destination), "status": result["status"], "complete": result["complete"],
                         "diagnostics": result.get("diagnostics", []), "rates": len(result.get("rates", []))})
            return 0 if success else 2

        if args.command in {"storage-status", "storage-maintain", "backup", "verify-backup"}:
            maintenance = StorageMaintenance(store)
            if args.command == "storage-status":
                result = maintenance.status()
            elif args.command == "storage-maintain":
                result = maintenance.run(max_batches=args.max_batches)
            elif args.command == "backup":
                result = maintenance.backup(reason=args.reason, destination=args.destination)
                result["restore_verification"] = maintenance.verify_isolated_restore(result["path"], verify_replays=args.verify_replays)
            else:
                result = maintenance.verify_backup(args.path, restore_to=args.restore_to, verify_replays=args.verify_replays)
            _print_json(result)
            return 0 if result.get("verified", result.get("restore_verification", {}).get("verified", True)) else 2
        if args.command in {"monitor-status", "monitor-stop"}:
            state = MonitorState(store)
            _print_json(state.request_stop() if args.command == "monitor-stop" else state.status())
            return 0
        if args.command == "monitor-readiness":
            result = MonitorState(store).readiness(minimum_days=args.minimum_days, minimum_markets=args.minimum_markets,
                                                   lookback_days=max(30, math.ceil(args.minimum_days)))
            _print_json(result)
            return 0 if result["ready"] else 2
        if args.command in {"paper-evaluate", "paper-resume", "paper-reconcile"}:
            tracker = PaperTracker.open_existing(store, account_id=args.account)
            if tracker is None:
                raise ValueError("Paper account has not started.")
            if args.command == "paper-evaluate":
                result = paper_evaluation(tracker, simulations=args.simulations)
            elif args.command == "paper-resume":
                result = tracker.resume_admissions(reason=args.reason)
            else:
                record = json.loads(Path(args.file).read_text(encoding="utf-8"))
                result = tracker.reconcile_position(record["position_id"], observations=record["observations"],
                                                     source=record["source"], reason=record["reason"])
            _print_json(result)
            return 0
        if args.command in {"campaign-freeze", "campaign-run", "campaign-status"}:
            campaigns = ResearchCampaigns(store)
            if args.command == "campaign-freeze":
                result = campaigns.freeze(json.loads(Path(args.spec).read_text(encoding="utf-8")), config=config)
            elif args.command == "campaign-run":
                result = campaigns.run(args.campaign_id)
            else:
                result = campaigns.get(args.campaign_id) if args.campaign_id else {"items": campaigns.recent()}
            _print_json(result)
            return 0

        if args.command == "metrics":
            _print_json(summarize_scans(store.recent_scans(limit=args.limit)))
            return 0
        if args.command == "snapshots":
            _print_json({"items": ReplayStore(store).recent(limit=args.limit)})
            return 0
        if args.command == "replay":
            if bool(args.file) == bool(args.snapshot_id):
                raise ValueError("Provide a snapshot ID or --file, but not both.")
            snapshot = json.loads(Path(args.file).read_text(encoding="utf-8")) if args.file else ReplayStore(store).get(args.snapshot_id)
            result = replay_snapshot(snapshot)
            if args.export:
                destination = Path(args.export)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(json.dumps(snapshot, indent=2, allow_nan=False), encoding="utf-8")
                result["exported_to"] = str(destination)
            _print_json(result)
            return 0 if result["passed"] else 2
        if args.command == "paper-status":
            tracker = PaperTracker.open_existing(store, account_id=args.account)
            _print_json({"status": "not_started", "account_id": args.account} if tracker is None else {
                "summary": tracker.summary(), "positions": tracker.positions(), "events": tracker.events(),
            })
            return 0

        if args.command == "dashboard":
            try:
                import uvicorn
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError(
                    'Install web support: python -m pip install -e ".[web]"'
                ) from exc
            uvicorn.run(
                create_app(config, store=store),
                host=args.host,
                port=args.port,
            )
            return 0

        history = HistoryService(store=store)
        if args.command == "download":
            with market_access(store):
                frames, results = history.download_bundle(
                exchange_id=args.exchange,
                market_type=args.market_type,
                symbol=args.symbol,
                timeframes=normalize_timeframes(args.timeframes),
                start=args.start,
                end=args.end,
                output_dir=args.output_dir,
                strict_gaps=args.strict_gaps,
                limit=KUCOIN_MAX_KLINE_LIMIT,
            )
            payload = {
                "datasets": {
                    timeframe: result.to_dict()
                    for timeframe, result in results.items()
                },
                "loaded_rows": {
                    timeframe: len(frame) for timeframe, frame in frames.items()
                },
            }
            if args.json:
                _print_json(payload)
            else:
                for timeframe, result in results.items():
                    print(
                        f"{args.symbol} {timeframe}: {result.rows} rows | "
                        f"{result.gaps} gaps | {result.path}"
                    )
            return 0

        if args.command in {"scan", "monitor", "benchmark"}:
            scanner = MarketScanner(RegimeSignalEngine(config), store=store)
            request = _scan_request(args)
            if args.command == "benchmark":
                if not 1 <= args.repetitions <= 10:
                    raise ValueError("repetitions must be between 1 and 10.")
                with market_access(store):
                    if request.auto_universe:
                        universe = scanner.discover_universe(request)
                        if not universe.candidates:
                            _print_json({"status": "empty", "rejections": [item.to_dict() for item in universe.rejections]})
                            return 0
                        request = replace(request, symbols=tuple(item.symbol for item in universe.candidates), auto_universe=False)
                    measurements = []
                    for cached in (False, True):
                        for _ in range(args.repetitions):
                            trial = replace(request, use_candle_cache=cached)
                            report = scanner.scan(trial)
                            measurements.append({"request": asdict(trial), "result": report.to_dict()})
                _print_json({"measurements": measurements, "summary": summarize_scans(measurements),
                             "note": "Public observations use evolving quotes. Use offline replay to assess exact decision parity."})
                return 2 if any(item["result"]["status"] in {"failed", "degraded"} for item in measurements) else 0
            if args.command == "scan":
                with market_access(store):
                    report = scanner.scan(request)
                _print_json(report.to_dict()) if args.json else _print_scan(report)
                return 2 if report.status in {"failed", "degraded"} else 0

            if not 1 <= args.interval_seconds <= 300:
                raise ValueError("interval-seconds must be between 1 and 300.")
            if args.iterations < 0:
                raise ValueError("iterations cannot be negative.")
            supplied = json.loads(Path(args.paper_policy_file).read_text(encoding="utf-8")) if args.paper_policy_file else None
            if supplied is not None and not isinstance(supplied, dict):
                raise ValueError("Paper policy overrides must be a JSON object.")
            existing = PaperTracker.open_existing(store, account_id=args.paper_account) if args.paper else None
            if supplied is None and existing is None:
                supplied = {"maximum_open_risk_percent": args.paper_risk_budget_percent,
                            "max_open_positions": args.paper_max_positions,
                            "maximum_gross_notional_multiple": request.maximum_notional_multiple or config.risk.maximum_notional_multiple}
            tracker = paper_account(store, config, account_id=args.paper_account, equity=request.equity,
                                    quote_age=request.maximum_quote_age_seconds, overrides=supplied) if args.paper else None
            outbox = AlertOutbox(store, policy=AlertPolicy(actions=(SignalAction.LONG, SignalAction.SHORT),
                                  minimum_confidence=args.minimum_alert_confidence,
                                  minimum_consensus=args.minimum_alert_consensus,
                                  cooldown_minutes=args.alert_cooldown_minutes), sinks=_alert_sinks(args.alert_sinks))
            maintenance = MaintenanceWorker(StorageMaintenance(store))
            managed = ManagedMonitor(scanner, request, store=store, tracker=tracker, outbox=outbox,
                                     policy=MonitorPolicy(scan_interval_seconds=args.interval_seconds,
                                                          quote_interval_seconds=args.quote_interval_seconds),
                                     on_scan=_print_scan,
                                     on_started=maintenance.start,
                                     observe_scan=lambda scanner, account, report: observe_paper_scan(
                                         scanner, account, report, request=request,
                                         allow_admissions=maintenance.last_error is None))
            try:
                result = managed.run(iterations=args.iterations)
                _print_json(result)
                return 2 if result.get("last_error") else 0
            finally:
                maintenance.stop()

        profile = resolve_profile(args.profile_id, args.execution_timeframe, args.context_timeframes)
        selection = {"profile": profile, "plan": timeframe_plan(profile["execution_timeframe"], profile["context_timeframes"], config)}
        futures_inputs = parse_futures_inputs(json.loads(Path(args.futures_inputs).read_text(encoding="utf-8"))) if args.futures_inputs else None
        with market_access(store):
            frames, datasets = _research_frames(history, args)
        research = ResearchService(config)
        if args.command == "backtest-live":
            result = research.backtest(
                symbol=args.symbol,
                frames=frames,
                execution_timeframe=profile["execution_timeframe"],
                starting_equity=args.equity,
                risk_percent=args.risk_percent,
                maximum_notional_multiple=args.maximum_notional_multiple,
                allow_short=True,
                futures_inputs=futures_inputs,
            )
            diagnostics = research.diagnostics(result)
            run_id = store.record_backtest(
                request={
                    "exchange_id": args.exchange,
                    "market_type": args.market_type,
                    "symbol": args.symbol,
                    "execution_timeframe": profile["execution_timeframe"],
                    "timeframe_profile": selection,
                    "start": args.start,
                    "end": args.end,
                },
                result=diagnostics,
            )
            payload = {
                "run_id": run_id,
                "datasets": {
                    timeframe: item.to_dict()
                    for timeframe, item in datasets.items()
                },
                "result": to_dict(result),
                "diagnostics": diagnostics,
                "timeframe_profile": selection,
            }
            if args.json:
                _print_json(payload)
            else:
                print(
                    f"{args.symbol} | {result.trades} trades | "
                    f"return {result.total_return_percent:.2f}% | "
                    f"expectancy {result.expectancy_r:.3f}R | "
                    f"max DD {result.max_drawdown_percent:.2f}%"
                )
                print(f"Research run: {run_id}")
            return 0

        validation = research.full_validation(
            symbol=args.symbol,
            frames=frames,
            execution_timeframe=profile["execution_timeframe"],
            starting_equity=args.equity,
            risk_percent=args.risk_percent,
            maximum_notional_multiple=args.maximum_notional_multiple,
            monte_carlo_simulations=args.monte_carlo,
            allow_short=True,
            futures_inputs=futures_inputs,
        )
        run_id = store.record_backtest(
            request={
                "exchange_id": args.exchange,
                "market_type": args.market_type,
                "symbol": args.symbol,
                "execution_timeframe": profile["execution_timeframe"],
                "timeframe_profile": selection,
                "start": args.start,
                "end": args.end,
                "mode": "full_validation",
            },
            result=validation,
        )
        if args.json:
            _print_json({"run_id": run_id, "validation": validation, "timeframe_profile": selection})
        else:
            gate = validation["gate"]
            base = validation["base"]["summary"]
            print(
                f"{args.symbol} validation: {gate['status']} | "
                f"{gate['passed']} passed, {gate['failed']} failed"
            )
            print(
                f"Base: {base['trades']} trades | "
                f"{base['expectancy_r']:.3f}R expectancy | "
                f"{base['max_drawdown_percent']:.2f}% max DD"
            )
            for check in gate["checks"]:
                marker = "PASS" if check["passed"] else "FAIL"
                print(
                    f"  {marker:<4} {check['name']}: {check['value']} "
                    f"(requires {check['requirement']})"
                )
            print(f"Research run: {run_id}")
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
