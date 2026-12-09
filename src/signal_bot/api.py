from __future__ import annotations

import argparse
import math
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from hmac import compare_digest
from importlib.resources import files
from pathlib import Path
from typing import Any

import pandas as pd

from .alerts import JsonlAlertSink
from .campaigns import ResearchCampaigns
from .candle_cache import CandleCache
from .config import RegimeBotConfig
from .decision_explanations import (
    explain_decision,
    explain_scan_report,
    strategy_definition,
)
from .engine import RegimeSignalEngine
from .evaluation import paper_evaluation
from .futures_evidence import FundingEvidenceCollector, reconcile_funding_evidence
from .futures_research import parse_futures_inputs
from .history import HistoryRequest, HistoryService
from .models import SignalAction, to_dict
from .monitoring import (
    ManagedMonitor,
    MonitorAlreadyRunning,
    MonitorPolicy,
    MonitorState,
)
from .observability import summarize_scans
from .operations import MaintenanceWorker, market_access, paper_account
from .outbox import AlertOutbox
from .paper import PaperTracker
from .paper_monitor import observe_paper_scan
from .profiles import (
    DEFAULT_PROFILE_ID,
    profile_catalog,
    resolve_profile,
    timeframe_plan,
)
from .replay import ReplayStore
from .research import ResearchService
from .scanner import MarketScanner, ScanInProgressError, ScanRequest
from .service import (
    CCXTMarketDataClient,
    LiveMarketRequest,
    RegimeBotService,
)
from .storage import SignalStore
from .storage_maintenance import StorageMaintenance
from .validation import normalize_timeframe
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


def create_app(
    config: RegimeBotConfig | None = None,
    *,
    db_path: str | Path | None = None,
    store: SignalStore | None = None,
    service: RegimeBotService | None = None,
    history_service: HistoryService | None = None,
    scanner: MarketScanner | None = None,
):
    try:
        from fastapi import (
            APIRouter,
            Depends,
            FastAPI,
            Header,
            HTTPException,
            Query,
        )
        from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
    except ImportError as exc:  # pragma: no cover - packaging boundary.
        raise RuntimeError(
            'Install the web extra: python -m pip install -e ".[web]"'
        ) from exc

    active_config = config or RegimeBotConfig()
    active_config.validate()
    engine = RegimeSignalEngine(active_config)
    active_store = store or SignalStore(
        db_path or os.getenv("SIGNAL_DB_PATH", "data/signal_machine.db")
    )
    active_service = service or RegimeBotService(engine, cache=CandleCache(active_store))
    active_history = history_service or HistoryService(store=active_store)
    active_scanner = scanner or MarketScanner(engine, store=active_store)
    research = ResearchService(active_config)
    replays = ReplayStore(active_store)
    maintenance = StorageMaintenance(active_store)
    maintenance_worker = MaintenanceWorker(maintenance)
    monitor_state = MonitorState(active_store)
    outbox_reader = AlertOutbox(active_store)
    campaigns = ResearchCampaigns(active_store)
    sessions: dict[str, Any] = {}
    session_lock = threading.Lock()
    configured_api_key = os.getenv("SIGNAL_API_KEY", "").strip()

    @asynccontextmanager
    async def lifespan(_app):
        yield
        monitor = sessions.get("monitor")
        if monitor is not None:
            monitor.stop()
        worker = sessions.get("thread")
        if worker is not None:
            worker.join(timeout=2)
        maintenance_worker.stop()

    app = FastAPI(
        title="KuCoin Futures Signal Machine",
        version="2.4.1",
        lifespan=lifespan,
        description=(
            "KuCoin USDT-perpetual, signal-only market-regime analysis, "
            "scanning, historical research, and validation platform. Confidence is a "
            "rule-alignment score, not a probability of profit."
        ),
    )

    def require_api_key(
        x_api_key: str | None = Header(default=None),
    ) -> None:
        if configured_api_key and not (
            x_api_key is not None
            and compare_digest(x_api_key, configured_api_key)
        ):
            raise HTTPException(status_code=401, detail="Invalid API key.")

    router = APIRouter(
        prefix="/v1",
        dependencies=[Depends(require_api_key)],
    )

    async def require_market_access():
        try:
            with market_access(active_store):
                yield
        except MonitorAlreadyRunning as exc:
            raise HTTPException(status_code=409, detail="The monitor or another public-data operation owns this venue. Use its saved results, or stop it before starting a separate market-data request.") from exc

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> str:
        return _asset("index.html")

    @app.get(
        "/assets/styles.css",
        response_class=PlainTextResponse,
        include_in_schema=False,
    )
    def dashboard_styles() -> PlainTextResponse:
        return PlainTextResponse(
            _asset("styles.css"), media_type="text/css; charset=utf-8"
        )

    @app.get(
        "/assets/app.js",
        response_class=PlainTextResponse,
        include_in_schema=False,
    )
    def dashboard_script() -> PlainTextResponse:
        return PlainTextResponse(
            _asset("app.js"),
            media_type="application/javascript; charset=utf-8",
        )

    @app.get("/health")
    def health():
        try:
            monitor = monitor_state.status()
            storage_health = maintenance.status()
            worker_health = maintenance_worker.status()
        except Exception as exc:
            return JSONResponse(status_code=503, content={"status": "degraded", "web_status": "online",
                                "monitor_state": "unknown", "monitor_running": None,
                                "code": "operational_state_unavailable", "message": f"{type(exc).__name__}: {exc}"})
        worker_failed = bool(worker_health.get("local_error") or worker_health.get("read_error") or (worker_health.get("last_record") or {}).get("error"))
        return {
            "status": "degraded" if storage_health["status"] == "degraded" or worker_failed or monitor["state"] in {"degraded", "stale"} else "ok",
            "web_status": "online",
            "monitor_state": monitor["state"], "monitor_running": monitor["running"],
            "storage_warnings": storage_health["warnings"],
            "maintenance": worker_health,
            "engine": "signal_bot",
            "version": "2.4.1",
            "minimum_bars": engine.config.minimum_bars,
            "database": active_store.path,
            "api_key_required": bool(configured_api_key),
            "execution_enabled": False,
            "exchange_id": DEFAULT_EXCHANGE_ID,
            "market_type": DEFAULT_MARKET_TYPE,
            "settlement_currency": "USDT",
        }

    @router.get("/strategy/profiles")
    def strategy_profiles() -> dict[str, Any]:
        return {"profiles": profile_catalog(active_config), "default_profile_id": DEFAULT_PROFILE_ID,
                "strategy": strategy_definition(active_config)}

    @router.post("/strategy/preview")
    def strategy_preview(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return {**_profile_metadata(payload, active_config), "strategy": strategy_definition(active_config)}
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/live-signal", dependencies=[Depends(require_market_access)])
    def live_signal(
        symbol: str = Query(...),
        exchange: str = Query(DEFAULT_EXCHANGE_ID),
        market_type: str = Query(DEFAULT_MARKET_TYPE),
        execution_timeframe: str | None = Query(None),
        context_timeframes: str | None = Query(None),
        profile_id: str | None = Query(None),
        limit: int = Query(KUCOIN_MAX_KLINE_LIMIT, ge=1, le=KUCOIN_MAX_KLINE_LIMIT),
        maximum_staleness_bars: int = Query(3, ge=0, le=100),
        equity: float = Query(10_000.0, gt=0),
        risk_percent: float | None = Query(None, gt=0),
        maximum_notional_multiple: float | None = Query(None, gt=0, le=5.0),
        include_open_candle: bool = Query(False),
    ) -> dict[str, Any]:
        try:
            request = _live_request(
                {
                    "exchange_id": exchange,
                    "market_type": market_type,
                    "symbol": symbol,
                    "execution_timeframe": execution_timeframe,
                    "context_timeframes": context_timeframes,
                    "profile_id": profile_id,
                    "limit": limit,
                    "maximum_staleness_bars": maximum_staleness_bars,
                    "include_open_candle": include_open_candle,
                }
            )
            signal = active_service.analyze_live(
                request,
                equity=equity,
                risk_percent=risk_percent,
                maximum_notional_multiple=maximum_notional_multiple,
            )
            active_store.record_signal(
                signal,
                exchange_id=request.exchange_id,
                market_type=request.market_type,
            )
            value = to_dict(signal)
            selection = _profile_metadata(vars(request), active_config)
            return {**value, "timeframe_profile": selection,
                    "decision_explanation": explain_decision(value, active_config, selection["profile"]["timeframes"])}
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/market-snapshot", dependencies=[Depends(require_market_access)])
    def market_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            request = _live_request(payload)
            frames = active_service.fetch_frames(request)
            signal = engine.analyze(
                symbol=request.symbol,
                frames=frames,
                execution_timeframe=request.execution_timeframe,
                equity=float(payload.get("equity", 10_000.0)),
                risk_percent=_optional_float(payload, "risk_percent"),
                maximum_notional_multiple=validate_notional_multiple(
                    payload.get("maximum_notional_multiple")
                ),
            )
            if request.market_type.lower() == "spot" and signal.action in {
                SignalAction.SHORT,
                SignalAction.WATCH_SHORT,
            }:
                signal = replace(
                    signal,
                    warnings=signal.warnings
                    + (
                        "Short signals are informational on spot markets; "
                        "confirm venue eligibility before any execution.",
                    ),
                )
            active_store.record_signal(
                signal,
                exchange_id=request.exchange_id,
                market_type=request.market_type,
            )
            prepared = engine.prepare_feature_frames(
                frames,
                execution_timeframe=request.execution_timeframe,
            )[request.execution_timeframe]
            chart_bars = int(payload.get("chart_bars", 240))
            chart_bars = max(50, min(chart_bars, KUCOIN_MAX_KLINE_LIMIT))
            return {
                "signal": to_dict(signal),
                "candles": _frame_records(prepared.tail(chart_bars)),
                "exchange_id": request.exchange_id,
                "market_type": request.market_type,
                "timeframe_profile": _profile_metadata(vars(request), active_config),
                "decision_explanation": explain_decision(to_dict(signal), active_config,
                                                         [request.execution_timeframe, *request.context_timeframes]),
            }
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/analyze")
    def analyze(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            symbol = normalize_symbol(str(payload["symbol"]))
            execution_timeframe = str(payload["execution_timeframe"])
            raw_frames = payload["frames"]
            if not isinstance(raw_frames, dict) or not raw_frames:
                raise ValueError(
                    "frames must be a non-empty timeframe-to-candles object."
                )
            frames = {
                str(timeframe): pd.DataFrame(candles)
                for timeframe, candles in raw_frames.items()
            }
            signal = engine.analyze(
                symbol=symbol,
                frames=frames,
                execution_timeframe=execution_timeframe,
                equity=float(payload.get("equity", 10_000.0)),
                risk_percent=_optional_float(payload, "risk_percent"),
                maximum_notional_multiple=validate_notional_multiple(
                    payload.get("maximum_notional_multiple")
                ),
            )
            normalized_execution = normalize_timeframe(execution_timeframe)
            profile = _profile_metadata({"profile_id": payload.get("profile_id", "custom"),
                                         "execution_timeframe": normalized_execution,
                                         "context_timeframes": [name for name in frames
                                                                if normalize_timeframe(name) != normalized_execution]}, active_config)
            value = to_dict(signal)
            return {**value, "timeframe_profile": profile,
                    "decision_explanation": explain_decision(value, active_config, profile["profile"]["timeframes"])}
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/scan", dependencies=[Depends(require_market_access)])
    def scan(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            request = _scan_payload(payload)
            tracker = None
            if payload.get("track_paper") is True:
                supplied_policy = payload.get("paper_policy")
                if supplied_policy is not None and not isinstance(supplied_policy, dict):
                    raise ValueError("paper_policy must be an object.")
                tracker = paper_account(active_store, active_config,
                                        account_id=str(payload.get("paper_account", "default")),
                                        equity=request.equity, quote_age=request.maximum_quote_age_seconds,
                                        overrides=supplied_policy)
            report = active_scanner.scan(request)
            response = report.to_dict()
            if tracker is not None:
                response["paper"] = observe_paper_scan(active_scanner, tracker, report, request=request)
            return response
        except ScanInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/history/download", dependencies=[Depends(require_market_access)])
    def download_history(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            exchange_id, market_type = enforce_venue(
                str(payload.get("exchange_id", DEFAULT_EXCHANGE_ID)),
                str(payload.get("market_type", DEFAULT_MARKET_TYPE)),
            )
            timeframe = normalize_timeframe(payload["timeframe"])
            _, result = active_history.download(
                HistoryRequest(
                    exchange_id=exchange_id,
                    market_type=market_type,
                    symbol=normalize_symbol(str(payload["symbol"])),
                    timeframe=timeframe,
                    start=payload["start"],
                    end=payload["end"],
                    limit=validate_kline_limit(
                        payload.get("limit", KUCOIN_MAX_KLINE_LIMIT)
                    ),
                    output_dir=str(
                        payload.get("output_dir", "data/history")
                    ),
                    resume=bool(payload.get("resume", True)),
                    strict_gaps=bool(payload.get("strict_gaps", False)),
                )
            )
            return result.to_dict()
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/backtest/live", dependencies=[Depends(require_market_access)])
    def backtest_live(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            futures_inputs = parse_futures_inputs(payload.get("futures_inputs"))
            frames, datasets = _download_frames(active_history, payload)
            selection = _profile_metadata(payload, active_config)
            execution = selection["profile"]["execution_timeframe"]
            result = research.backtest(
                symbol=normalize_symbol(str(payload["symbol"])),
                frames=frames,
                execution_timeframe=execution,
                starting_equity=float(payload.get("equity", 10_000.0)),
                risk_percent=_optional_float(payload, "risk_percent"),
                maximum_notional_multiple=validate_notional_multiple(
                    payload.get("maximum_notional_multiple")
                ),
                allow_short=True,
                futures_inputs=futures_inputs,
            )
            diagnostics = research.diagnostics(result)
            request_payload = {
                **payload,
                "execution_timeframe": execution,
                "exchange_id": DEFAULT_EXCHANGE_ID,
                "market_type": DEFAULT_MARKET_TYPE,
                "symbol": normalize_symbol(str(payload["symbol"])),
                "timeframe_profile": selection,
            }
            run_id = active_store.record_backtest(
                request=request_payload,
                result=diagnostics,
            )
            return {
                "run_id": run_id,
                "datasets": {
                    timeframe: item.to_dict()
                    for timeframe, item in datasets.items()
                },
                "result": to_dict(result),
                "diagnostics": diagnostics,
                "timeframe_profile": selection,
            }
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/research/validate", dependencies=[Depends(require_market_access)])
    def validate_strategy(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            futures_inputs = parse_futures_inputs(payload.get("futures_inputs"))
            frames, datasets = _download_frames(active_history, payload)
            selection = _profile_metadata(payload, active_config)
            execution = selection["profile"]["execution_timeframe"]
            validation = research.full_validation(
                symbol=normalize_symbol(str(payload["symbol"])),
                frames=frames,
                execution_timeframe=execution,
                starting_equity=float(payload.get("equity", 10_000.0)),
                risk_percent=_optional_float(payload, "risk_percent"),
                maximum_notional_multiple=validate_notional_multiple(
                    payload.get("maximum_notional_multiple")
                ),
                monte_carlo_simulations=int(
                    payload.get("monte_carlo_simulations", 2000)
                ),
                allow_short=True,
                futures_inputs=futures_inputs,
            )
            request_payload = {
                **payload,
                "execution_timeframe": execution,
                "exchange_id": DEFAULT_EXCHANGE_ID,
                "market_type": DEFAULT_MARKET_TYPE,
                "symbol": normalize_symbol(str(payload["symbol"])),
                "timeframe_profile": selection,
            }
            run_id = active_store.record_backtest(
                request=request_payload,
                result=validation,
            )
            return {
                "run_id": run_id,
                "datasets": {
                    timeframe: item.to_dict()
                    for timeframe, item in datasets.items()
                },
                "validation": validation,
                "timeframe_profile": selection,
            }
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/operations/status")
    def operations_status():
        try:
            monitor, storage, worker = monitor_state.status(), maintenance.status(), maintenance_worker.status()
            degraded = (monitor["state"] in {"degraded", "stale"} or storage["status"] == "degraded"
                        or worker.get("local_error") or worker.get("read_error") or (worker.get("last_record") or {}).get("error"))
            return {"status": "degraded" if degraded else "healthy", "monitor": monitor, "storage": storage,
                    "maintenance": worker, "alerts": outbox_reader.status(), "execution_enabled": False}
        except Exception as exc:
            return JSONResponse(status_code=503, content={"status": "degraded", "code": "operational_state_unavailable",
                                "message": f"{type(exc).__name__}: {exc}", "execution_enabled": False,
                                "monitor": {"state": "unknown", "running": None},
                                "storage": {"status": "degraded", "database": {}, "scans": {},
                                            "warnings": ["Operational state could not be read."]},
                                "maintenance": {"local_error": "Operational state unavailable."}, "alerts": {}})

    @router.get("/monitor/status")
    def monitor_status() -> dict[str, Any]:
        try:
            return {**monitor_state.status(), "startup_error": sessions.get("error")}
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Monitor state unavailable: {type(exc).__name__}: {exc}") from exc

    @router.get("/monitor/readiness")
    def monitor_readiness(minimum_days: float = Query(7, gt=0, le=90), minimum_markets: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
        try:
            return monitor_state.readiness(minimum_days=minimum_days, minimum_markets=minimum_markets,
                                            lookback_days=max(30, math.ceil(minimum_days)))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Monitor readiness unavailable: {type(exc).__name__}: {exc}") from exc

    @router.post("/monitor/start")
    def monitor_start(payload: dict[str, Any]) -> dict[str, Any]:
        with session_lock:
            if (sessions.get("thread") and sessions["thread"].is_alive()) or monitor_state.venue_owner(DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE):
                raise HTTPException(status_code=409, detail="A monitor or market-data operation is already running.")
            try:
                request = _scan_payload(payload)
                request.validate()
                if request.limit < active_config.minimum_bars:
                    raise ValueError("Candle limit is below the configured warm-up requirement.")
                tracker = paper_account(active_store, active_config, account_id=str(payload.get("paper_account", "default")),
                                        equity=request.equity, quote_age=request.maximum_quote_age_seconds,
                                        overrides=payload.get("paper_policy")) if payload.get("track_paper", True) else None
                policy = MonitorPolicy(scan_interval_seconds=float(payload.get("interval_seconds", 15)),
                                       quote_interval_seconds=float(payload.get("quote_interval_seconds", 15)))
                policy.validate()
                if not 1 <= policy.scan_interval_seconds <= 300 or not 1 <= policy.quote_interval_seconds <= 300:
                    raise ValueError("Monitor scan and quote intervals must be from 1 through 300 seconds.")
                sinks = (JsonlAlertSink(Path(active_store.path).parent / "alerts" / "signals.jsonl"),)
                monitor = ManagedMonitor(active_scanner, request, store=active_store, tracker=tracker,
                                         outbox=AlertOutbox(active_store, sinks=sinks), policy=policy,
                                         on_started=maintenance_worker.start,
                                         observe_scan=lambda scanner, account, report: observe_paper_scan(
                                             scanner, account, report, request=request,
                                             allow_admissions=maintenance_worker.last_error is None))
                sessions.update(monitor=monitor, error=None, error_code=None)

                def run_monitor() -> None:
                    try:
                        monitor.run()
                    except Exception as exc:
                        sessions["error"] = f"{type(exc).__name__}: {exc}"
                        sessions["error_code"] = getattr(exc, "code", None)
                    finally:
                        maintenance_worker.stop()

                worker = threading.Thread(target=run_monitor, name="dashboard-managed-monitor", daemon=True)
                sessions["thread"] = worker
                worker.start()
                # Return the recorded startup state, never an invented healthy state.
                for _ in range(40):
                    current = monitor_state.status()
                    if current.get("owner") == monitor.lease.owner or sessions.get("error"):
                        break
                    time.sleep(.025)
                if sessions.get("error"):
                    if sessions.get("error_code") == "monitor_already_running":
                        raise HTTPException(status_code=409, detail=sessions["error"])
                    raise ValueError(sessions["error"])
                return {"accepted": True, "monitor": monitor_state.status(), "alerts": "local JSONL journal", "execution_enabled": False}
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/monitor/stop")
    def monitor_stop() -> dict[str, Any]:
        return monitor_state.request_stop()

    @router.get("/alerts/outbox")
    def alert_outbox(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        return {"status": outbox_reader.status(), "items": outbox_reader.events(limit=limit)}

    @router.get("/storage/status")
    def storage_status() -> dict[str, Any]:
        return maintenance.status()

    @router.post("/storage/maintain")
    def storage_maintain(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return maintenance.run(max_batches=payload.get("max_batches", 4))
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/storage/backup")
    def storage_backup(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            result = maintenance.backup(reason=str(payload.get("reason", "manual")))
            return {**result, "restore_verification": maintenance.verify_isolated_restore(result["path"], verify_replays=True)}
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/research/funding/collect", dependencies=[Depends(require_market_access)])
    def collect_funding(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return FundingEvidenceCollector(CCXTMarketDataClient(DEFAULT_EXCHANGE_ID, DEFAULT_MARKET_TYPE)).collect(
                str(payload["symbol"]), payload["start"], payload["end"])
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/research/funding/reconcile")
    def reconcile_funding(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return reconcile_funding_evidence(payload["rate_collection"], payload.get("marks"), payload.get("schedule"),
                                               payload.get("contract_spec"), payload.get("contract_spec_source", ""),
                                               payload.get("contract_spec_assumption", ""))
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/research/campaigns")
    def research_campaigns(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": campaigns.recent(limit=limit)}

    @router.post("/research/campaigns/freeze")
    def freeze_campaign(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return campaigns.freeze(payload, config=active_config)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/research/campaigns/{campaign_id}")
    def campaign_detail(campaign_id: str) -> dict[str, Any]:
        try:
            return campaigns.get(campaign_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/research/campaigns/{campaign_id}/run")
    def run_campaign(campaign_id: str) -> dict[str, Any]:
        try:
            return campaigns.run(campaign_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MonitorAlreadyRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def existing_paper(account_id: str):
        tracker = PaperTracker.open_existing(active_store, account_id=account_id)
        if tracker is None:
            raise HTTPException(status_code=404, detail="Paper account has not started.")
        return tracker

    @router.get("/paper/evaluation")
    def evaluate_paper(account_id: str = "default", simulations: int = Query(2000, ge=100, le=10000)) -> dict[str, Any]:
        return paper_evaluation(existing_paper(account_id), simulations=simulations)

    @router.get("/paper/controls")
    def paper_controls(account_id: str = "default") -> dict[str, Any]:
        tracker = existing_paper(account_id)
        return {"controls": tracker.controls(), "events": tracker.control_events()}

    @router.post("/paper/resume")
    def resume_paper(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return existing_paper(str(payload.get("account_id", "default"))).resume_admissions(reason=payload.get("reason", ""))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/paper/reconcile")
    def reconcile_paper(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return existing_paper(str(payload.get("account_id", "default"))).reconcile_position(
                str(payload["position_id"]), observations=payload["observations"], source=payload["source"], reason=payload["reason"])
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/paper/status")
    def paper_status(account_id: str = "default") -> dict[str, Any]:
        tracker = PaperTracker.open_existing(active_store, account_id=account_id)
        return {"status": "not_started", "account_id": account_id, "order_execution": False} if tracker is None else {
            "status": "observed", **tracker.summary(),
        }

    @router.get("/paper/positions")
    def paper_positions(account_id: str = "default", limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        tracker = PaperTracker.open_existing(active_store, account_id=account_id)
        return {"items": tracker.positions(limit=limit) if tracker else []}

    @router.get("/paper/events")
    def paper_events(account_id: str = "default", limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        tracker = PaperTracker.open_existing(active_store, account_id=account_id)
        return {"items": tracker.events(limit=limit) if tracker else []}

    @router.get("/scanner/metrics")
    def scanner_metrics(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        return summarize_scans(active_store.recent_scans(limit=limit))

    @router.get("/scanner/replays")
    def replay_list(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": replays.recent(limit=limit), "retention_limit": replays.max_snapshots}

    @router.get("/scanner/replays/{snapshot_id}")
    def replay_inputs(snapshot_id: str) -> dict[str, Any]:
        try:
            return replays.get(snapshot_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/scanner/replays/{snapshot_id}/verify")
    def verify_replay(snapshot_id: str) -> dict[str, Any]:
        try:
            return replays.replay(snapshot_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/scanner/status")
    def scanner_status() -> dict[str, Any]:
        rows = active_store.recent_scans(limit=1)
        progress = active_scanner.progress() if hasattr(active_scanner, "progress") else {"running": False}
        if not rows:
            return {"status": "running" if progress["running"] else "idle", "last_scan": None, "progress": progress}
        latest = rows[0]
        result = latest["result"]
        return {
            "status": "running" if progress["running"] else result.get("status", "unknown"),
            "progress": progress,
            "last_scan": {
                "run_id": latest["run_id"],
                "generated_at": result.get("generated_at"),
                "duration_seconds": result.get("duration_seconds"),
                "analyzed_markets": result.get("analyzed_markets"),
                "failed_markets": result.get("failed_markets"),
                "blocked_markets": result.get("blocked_markets"),
                "actionable_at_scan_time": result.get("actionable_markets"),
                "errors": result.get("errors", []),
            },
        }

    @router.get("/journal/signals")
    def journal_signals(
        limit: int = Query(100, ge=1, le=5000),
        symbol: str | None = Query(None),
    ) -> dict[str, Any]:
        return {
            "items": active_store.recent_signals(limit=limit, symbol=symbol)
        }

    @router.get("/journal/backtests")
    def journal_backtests(
        limit: int = Query(50, ge=1, le=1000),
        symbol: str | None = Query(None),
    ) -> dict[str, Any]:
        return {
            "items": active_store.recent_backtests(
                limit=limit, symbol=symbol
            )
        }

    @router.get("/journal/scans")
    def journal_scans(
        limit: int = Query(20, ge=1, le=500),
    ) -> dict[str, Any]:
        return {"items": [{**row, "result": explain_scan_report(row["result"])}
                          for row in active_store.recent_scans(limit=limit)]}

    @router.get("/datasets")
    def datasets(limit: int = Query(500, ge=1, le=5000)) -> dict[str, Any]:
        return {"items": active_store.list_datasets(limit=limit)}

    app.include_router(router)
    return app


def _asset(name: str) -> str:
    resource = files("signal_bot").joinpath("web", name)
    return resource.read_text(encoding="utf-8")


def _profile_metadata(payload: dict[str, Any], config: RegimeBotConfig) -> dict[str, Any]:
    profile = resolve_profile(payload.get("profile_id"), payload.get("execution_timeframe"),
                              payload.get("context_timeframes"))
    return {"profile": profile, "plan": timeframe_plan(profile["execution_timeframe"],
                                                      profile["context_timeframes"], config)}


def _scan_payload(payload: dict[str, Any]) -> ScanRequest:
    exchange, market = enforce_venue(str(payload.get("exchange_id", DEFAULT_EXCHANGE_ID)),
                                     str(payload.get("market_type", DEFAULT_MARKET_TYPE)))
    symbols = normalize_symbols(_string_tuple(payload.get("symbols")))
    profile = resolve_profile(payload.get("profile_id"), payload.get("execution_timeframe"), payload.get("context_timeframes"))
    return ScanRequest(exchange_id=exchange, market_type=market,
                       symbols=symbols, auto_universe=bool(payload.get("auto_universe", not symbols)),
                       execution_timeframe=profile["execution_timeframe"], profile_id=profile["id"],
                       context_timeframes=tuple(profile["context_timeframes"]),
                       quote_currencies=normalize_quote_currencies(_string_tuple(payload.get("quote_currencies", DEFAULT_QUOTE_CURRENCIES))),
                       max_markets=int(payload.get("max_markets", 20)), minimum_quote_volume=float(payload.get("minimum_quote_volume", 1000000)),
                       maximum_spread_bps=_optional_float(payload, "maximum_spread_bps", default=25),
                       maximum_quote_age_seconds=float(payload.get("maximum_quote_age_seconds", 30)),
                       maximum_staleness_bars=int(payload.get("maximum_staleness_bars", 1)),
                       scan_timeout_seconds=float(payload.get("scan_timeout_seconds", 180)),
                       use_candle_cache=payload.get("use_candle_cache", True), capture_replay=payload.get("capture_replay", True),
                       limit=validate_kline_limit(payload.get("limit", KUCOIN_MAX_KLINE_LIMIT)),
                       equity=float(payload.get("equity", 10000)), risk_percent=_optional_float(payload, "risk_percent"),
                       maximum_notional_multiple=validate_notional_multiple(payload.get("maximum_notional_multiple")))


def _live_request(payload: dict[str, Any]) -> LiveMarketRequest:
    exchange_id, market_type = enforce_venue(
        str(payload.get("exchange_id", DEFAULT_EXCHANGE_ID)),
        str(payload.get("market_type", DEFAULT_MARKET_TYPE)),
    )
    profile = resolve_profile(payload.get("profile_id"), payload.get("execution_timeframe"), payload.get("context_timeframes"))
    return LiveMarketRequest(
        exchange_id=exchange_id,
        market_type=market_type,
        symbol=normalize_symbol(str(payload["symbol"])),
        execution_timeframe=profile["execution_timeframe"],
        context_timeframes=tuple(profile["context_timeframes"]),
        profile_id=profile["id"],
        limit=validate_kline_limit(
            payload.get("limit", KUCOIN_MAX_KLINE_LIMIT)
        ),
        closed_candles_only=not bool(payload.get("include_open_candle", False)),
        maximum_staleness_bars=int(
            payload.get("maximum_staleness_bars", 3)
        ),
    )


def _download_frames(
    history: HistoryService,
    payload: dict[str, Any],
):
    exchange_id, market_type = enforce_venue(
        str(payload.get("exchange_id", DEFAULT_EXCHANGE_ID)),
        str(payload.get("market_type", DEFAULT_MARKET_TYPE)),
    )
    profile = resolve_profile(payload.get("profile_id"), payload.get("execution_timeframe"), payload.get("context_timeframes"))
    timeframes = tuple(profile["timeframes"])
    return history.download_bundle(
        exchange_id=exchange_id,
        market_type=market_type,
        symbol=normalize_symbol(str(payload["symbol"])),
        timeframes=timeframes,
        start=payload["start"],
        end=payload["end"],
        limit=validate_kline_limit(
            payload.get("download_limit", KUCOIN_MAX_KLINE_LIMIT)
        ),
        output_dir=str(payload.get("output_dir", "data/history")),
        resume=bool(payload.get("resume", True)),
        strict_gaps=bool(payload.get("strict_gaps", False)),
    )


def _frame_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    columns = [
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "ema_fast",
        "ema_mid",
        "ema_slow",
    ]
    available = [column for column in columns if column in frame.columns]
    records: list[dict[str, Any]] = []
    for _, row in frame[available].iterrows():
        record: dict[str, Any] = {}
        for column in available:
            value = row[column]
            if column == "timestamp":
                record[column] = pd.Timestamp(value).isoformat()
            elif pd.isna(value):
                record[column] = None
            else:
                record[column] = float(value)
        records.append(record)
    return records


def _string_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        raise ValueError("Expected a comma-separated string or list.")
    return tuple(
        dict.fromkeys(
            str(item).strip()
            for item in values
            if str(item).strip()
        )
    )


def _optional_float(
    payload: dict[str, Any],
    key: str,
    *,
    default: float | None = None,
) -> float | None:
    value = payload.get(key, default)
    if value is None or value == "":
        return None
    return float(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="signal-api")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--config", default="")
    parser.add_argument("--db", default="")
    args = parser.parse_args(argv)

    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - packaging boundary.
        raise RuntimeError(
            'Install the web extra: python -m pip install -e ".[web]"'
        ) from exc

    config = (
        RegimeBotConfig.from_json(args.config)
        if args.config
        else RegimeBotConfig()
    )
    uvicorn.run(
        create_app(config, db_path=args.db or None),
        host=args.host,
        port=args.port,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
