"""Connect public scanner observations to the explicitly hypothetical account."""
from __future__ import annotations

from dataclasses import is_dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .paper import PaperTracker
from .runtime import RequestDeadline, operation_context
from .validation import timeframe_to_timedelta


def prepare_paper_contexts(scanner: Any, tracker: PaperTracker, *, request: Any = None,
                           report: Any = None, observed_at: datetime | None = None,
                           timeout_seconds: float = 10) -> dict[str, Any]:
    """Apply available closed management context before requesting a fresh quote.

    A just-closed candle can still be unpublished. The tracker owns the bounded
    pending period and its frozen gap policy. No earlier quote is reinterpreted
    using a trailing stop that became available later.
    """
    now = observed_at or (tracker._now() if hasattr(tracker, "_now") else datetime.now(UTC))
    positions = tracker.positions(status="open", limit=1000)
    managed = {position["symbol"]: position for position in positions
               if position.get("policy", {}).get("exit_policy") == "scale_out_v1"}
    errors, refreshed = [], set()
    payload = report.to_dict() if hasattr(report, "to_dict") else report or {}
    candidates = {item["candidate"]["symbol"]: item["management_context"] for item in payload.get("items", [])
                  if item.get("management_context")}

    def due(symbol: str) -> bool:
        if hasattr(tracker, "quote_context_due"):
            return tracker.quote_context_due(symbol, observed_at=now)
        position = managed[symbol]
        return bool(position.get("last_policy_close") and datetime.fromisoformat(position["last_policy_close"])
                    + timeframe_to_timedelta(position["execution_timeframe"]) <= now)

    def apply(symbol: str, context: Any) -> None:
        if not isinstance(context, dict) or context.get("timeframe") != managed[symbol]["execution_timeframe"]:
            return
        try:
            outcomes = tracker.observe_context(symbol, **context)
            if outcomes:
                refreshed.add(symbol)
            if any(row.get("status") == "unresolved" for row in outcomes):
                errors.append({"code": "paper_context_gap", "symbol": symbol,
                               "message": "Closed management context is incomplete; exposure remains unresolved."})
        except (ValueError, TypeError) as exc:
            tracker.mark_monitoring_gap(symbol=symbol, reason="exit_context_unavailable")
            errors.append({"code": "paper_context_gap", "symbol": symbol, "message": str(exc)})

    for symbol, context in candidates.items():
        if symbol in managed and due(symbol):
            apply(symbol, context)
    missing = {symbol for symbol in managed if due(symbol)}
    if missing and request is not None and hasattr(scanner, "paper_contexts"):
        by_timeframe: dict[str, list[str]] = {}
        for symbol in missing:
            by_timeframe.setdefault(managed[symbol]["execution_timeframe"], []).append(symbol)
        # This is a single bounded slice of the same venue budget. A slow
        # management refresh must leave time for other positions' quote polls.
        with operation_context(deadline=RequestDeadline.from_timeout(timeout_seconds)):
            for timeframe, symbols in by_timeframe.items():
                try:
                    context_request = request
                    if is_dataclass(request) and request.execution_timeframe != timeframe:
                        duration = timeframe_to_timedelta(timeframe)
                        context_request = replace(request, execution_timeframe=timeframe, profile_id="custom",
                                                  context_timeframes=tuple(value for value in request.context_timeframes
                                                                          if timeframe_to_timedelta(value) > duration))
                    contexts = scanner.paper_contexts(tuple(sorted(symbols)), context_request)
                    for symbol in symbols:
                        apply(symbol, contexts.get(symbol))
                except Exception as exc:
                    errors.append({"code": "paper_context_fetch_failed", "message": str(exc)})
    pending = set()
    for symbol in managed:
        if hasattr(tracker, "quote_context_ready"):
            ready = tracker.quote_context_ready(symbol)
        else:
            ready = not due(symbol)
        if not ready:
            pending.add(symbol)
    unresolved = {position["symbol"] for position in tracker.positions(status="unresolved", limit=1000)} if pending else set()
    for symbol in sorted(pending & unresolved):
        errors.append({"code": "paper_context_gap", "symbol": symbol,
                       "message": "Required management context exceeded the frozen observation gap; exposure remains unresolved."})
    return {"errors": errors, "pending_symbols": sorted(pending), "refreshed_symbols": sorted(refreshed)}


def observe_paper_scan(scanner: Any, tracker: PaperTracker, report: Any, *, request: Any = None,
                       allow_admissions: bool = True) -> dict[str, Any]:
    """Observe existing exposure before admitting additional opportunities."""
    payload = report.to_dict() if hasattr(report, "to_dict") else report
    context_result = prepare_paper_contexts(scanner, tracker, request=request, report=payload)
    pending = set(context_result["pending_symbols"])
    candidates = {item["candidate"]["symbol"]: item["candidate"] for item in payload.get("items", [])}
    positions = tracker.positions(status="open", limit=1000)
    open_symbols = {position["symbol"] for position in positions} - pending
    latest_quotes = {position["symbol"]: position.get("last_quote_timestamp") for position in positions}
    refresh = open_symbols.difference(candidates) | (set(context_result["refreshed_symbols"]) & open_symbols)
    errors = list(context_result["errors"])
    if refresh:
        # Any quote collected before context application is ineligible for the
        # resulting new trailing stop. Require a newly fetched executable BBO.
        for symbol in refresh:
            candidates.pop(symbol, None)
        try:
            extra = scanner.paper_quotes(tuple(sorted(refresh)))
            candidates.update({symbol: value.to_dict() if hasattr(value, "to_dict") else value for symbol, value in extra.items()})
        except Exception as exc:
            errors.append({"code": "paper_quote_fetch_failed", "message": str(exc)})
    for symbol in sorted(open_symbols):
        quote = candidates.get(symbol)
        try:
            if quote is None:
                raise ValueError("The open paper position has no verified quote in this observation.")
            stamp = quote.get("quote_timestamp")
            previous = latest_quotes.get(symbol)
            if previous and stamp and datetime.fromisoformat(str(stamp).replace("Z", "+00:00")) <= datetime.fromisoformat(str(previous).replace("Z", "+00:00")):
                # Priority polling may already have seen a newer quote during
                # the full scan. Duplicate snapshots cannot reverse observation time.
                continue
            outcomes = tracker.observe_quote(symbol, bid=quote.get("bid"), ask=quote.get("ask"), quote_timestamp=stamp)
            if any(row.get("status") == "unresolved" for row in outcomes):
                errors.append({"code": "paper_observation_gap", "symbol": symbol,
                               "message": "The quote observation uncovered a monitoring gap; exposure remains unresolved."})
        except (ValueError, TypeError) as exc:
            tracker.mark_monitoring_gap(symbol=symbol, reason="quote_observation_unavailable")
            errors.append({"code": "paper_observation_gap", "symbol": symbol, "message": str(exc)})
    if not allow_admissions:
        admissions = {"opened": 0, "blocked": "storage_maintenance_failure"}
        errors.append({"code": "storage_admission_pause", "message": "New paper admissions are paused until the storage maintenance failure is resolved."})
    elif pending:
        admissions = {"opened": 0, "blocked": "closed_context_pending"}
    else:
        admissions = tracker.process_scan(report)
    return {"admissions": admissions, "summary": tracker.summary(), "errors": errors,
            "pending_contexts": sorted(pending)}
