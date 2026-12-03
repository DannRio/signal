"""Collect public funding rates and reconcile independently supplied evidence.

KuCoin's public history endpoint supplies rates and settlement timepoints, not
historical mark valuations or a complete historical schedule. A successful
download therefore remains incomplete funding evidence. Reconciliation never
interpolates marks, supplies zero rates, or assumes an eight-hour schedule.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .futures_research import FuturesResearchInputs, decimal_value, utc_timestamp
from .runtime import RequestDeadline, operation_context, priority_checkpoint
from .venue import normalize_symbol

FUNDING_ENDPOINT = "https://api-futures.kucoin.com/api/v1/contract/funding-rates"
FUNDING_DOCUMENTATION = "https://www.kucoin.com/docs-new/rest/futures-trading/funding-fees/get-public-funding-history"
MARK_DOCUMENTATION = "https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-mark-price"
FUNDING_MECHANICS = "https://www.kucoin.com/support/26686295987353"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def evidence_sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _milliseconds(value: datetime) -> int:
    difference = value - datetime(1970, 1, 1, tzinfo=UTC)
    return difference.days * 86_400_000 + difference.seconds * 1000 + difference.microseconds // 1000


def _timepoint(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("timepoint must be an integer Unix timestamp in milliseconds.")
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value)


def _source(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must identify an evidence source.")
    return value.strip()


@dataclass(frozen=True)
class FundingCollectionPolicy:
    window_seconds: int = 7 * 86400
    max_requests: int = 120
    max_records: int = 10000
    maximum_span_days: int = 366
    timeout_seconds: float = 180.0
    maximum_response_bytes: int = 2_000_000

    def validate(self) -> None:
        for name in ("window_seconds", "max_requests", "max_records", "maximum_span_days", "maximum_response_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer.")
        if isinstance(self.timeout_seconds, bool) or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite.")


class FundingEvidenceCollector:
    def __init__(self, client: Any, policy: FundingCollectionPolicy | None = None,
                 *, now_factory: Callable[[], datetime] | None = None) -> None:
        self.client = client
        self.policy = policy or FundingCollectionPolicy()
        self.policy.validate()
        self.now_factory = now_factory or (lambda: datetime.now(UTC))

    def collect(self, symbol: str, start: datetime | str, end: datetime | str) -> dict[str, Any]:
        normalized = normalize_symbol(symbol)
        first, last = utc_timestamp(start, "start"), utc_timestamp(end, "end")
        observed = utc_timestamp(self.now_factory(), "collection time")
        if first >= last:
            raise ValueError("Funding collection end must follow start.")
        if last > observed:
            raise ValueError("Funding collection cannot extend into the future.")
        if first.microsecond % 1000 or last.microsecond % 1000:
            raise ValueError("Funding query boundaries must align to whole milliseconds.")
        if last - first > timedelta(days=self.policy.maximum_span_days):
            raise ValueError("Funding request exceeds the configured maximum time span.")
        result: dict[str, Any] = {
            "schema_version": 1, "kind": "kucoin_public_funding_rates", "exchange_id": "kucoinfutures",
            "market_type": "swap", "symbol": normalized, "raw_symbol": None,
            "coverage_start": first.isoformat(), "coverage_end": last.isoformat(),
            "collection_started_at": observed.isoformat(), "collection_finished": False,
            "complete": False, "rate_coverage_verified": False, "status": "partial_rates",
            "source": FUNDING_ENDPOINT, "documentation": [FUNDING_DOCUMENTATION, MARK_DOCUMENTATION, FUNDING_MECHANICS],
            "policy": asdict(self.policy), "pages": [], "rates": [], "diagnostics": [],
            "limitations": ["Public funding history does not supply historical settlement mark prices.",
                            "A successful rate download does not establish an independent historical settlement schedule.",
                            "Current contract metadata is used only to resolve the raw contract id."],
        }
        records: dict[datetime, dict[str, Any]] = {}
        cursor = first
        deadline = RequestDeadline.from_timeout(self.policy.timeout_seconds)
        try:
            with operation_context(deadline=deadline):
                priority_checkpoint()
                exchange = self.client.exchange
                if getattr(exchange, "id", "kucoinfutures") != "kucoinfutures":
                    raise ValueError("Funding collector requires the shared KuCoin Futures client.")
                markets = self.client.load_markets()
                market = markets.get(normalized) if isinstance(markets, Mapping) else None
                if not market or market.get("swap") is not True or market.get("linear") is not True or market.get("settle") != "USDT":
                    raise ValueError("The requested symbol has no verified linear USDT perpetual mapping.")
                raw_symbol = _source(market.get("id"), "raw KuCoin contract id")
                result["raw_symbol"] = raw_symbol
                operation = getattr(exchange, "futuresPublicGetContractFundingRates", None)
                if not callable(operation):
                    raise ValueError("This CCXT adapter does not expose the documented public funding-history endpoint.")
                while cursor < last:
                    priority_checkpoint()
                    deadline.check("funding collection")
                    if len(result["pages"]) >= self.policy.max_requests:
                        raise ValueError("Funding collection request bound reached before all windows were fetched.")
                    stop = min(last, cursor + timedelta(seconds=self.policy.window_seconds))
                    params = {"symbol": raw_symbol, "from": _milliseconds(cursor), "to": _milliseconds(stop)}
                    response = self.client.call_with_retries(operation, params, deadline=deadline)
                    raw_json = _canonical(response)
                    if len(raw_json.encode("utf-8")) > self.policy.maximum_response_bytes:
                        raise ValueError("Funding response exceeds the configured size bound.")
                    page = {"request": params, "source": FUNDING_ENDPOINT, "raw_response": response,
                            "raw_sha256": evidence_sha256(response), "raw_encoding": "canonical_parsed_json",
                            "observed_at": utc_timestamp(self.now_factory(), "response observation").isoformat()}
                    wire_json = getattr(exchange, "last_http_response", None)
                    if isinstance(wire_json, str) and len(wire_json.encode("utf-8")) <= self.policy.maximum_response_bytes:
                        try:
                            if json.loads(wire_json) == response:
                                page["wire_response"] = wire_json
                                page["wire_sha256"] = hashlib.sha256(wire_json.encode("utf-8")).hexdigest()
                        except (TypeError, ValueError):
                            pass
                    result["pages"].append(page)
                    if not isinstance(response, Mapping) or str(response.get("code")) != "200000" or not isinstance(response.get("data"), list):
                        raise ValueError("Funding endpoint returned an unsuccessful or malformed response.")
                    for row in response["data"]:
                        if not isinstance(row, Mapping) or row.get("symbol") != raw_symbol:
                            raise ValueError("Funding response contains the wrong contract symbol.")
                        timestamp = _timepoint(row.get("timepoint"))
                        if not cursor <= timestamp <= stop:
                            raise ValueError("Funding settlement lies outside its requested time window.")
                        rate = decimal_value(row.get("fundingRate"), "funding rate")
                        previous = records.get(timestamp)
                        if previous is not None and decimal_value(previous["rate"], "earlier funding rate") != rate:
                            raise ValueError("Funding history contains conflicting rates at the same settlement timestamp.")
                        if previous is None:
                            if len(records) >= self.policy.max_records:
                                raise ValueError("Funding record bound reached before the response was exhausted.")
                            records[timestamp] = {"symbol": normalized, "raw_symbol": raw_symbol,
                                                  "timestamp": timestamp.isoformat(), "rate": str(rate),
                                                  "source": FUNDING_ENDPOINT, "page_sha256": page["raw_sha256"]}
                    # Inclusive overlap intentionally preserves exact boundary
                    # events; identical duplicates are reconciled, never counted twice.
                    cursor = stop
                result["collection_finished"] = True
                result["status"] = "rates_collected"
        except Exception as exc:
            result["diagnostics"].append({"code": getattr(exc, "code", "funding_collection_incomplete"), "message": str(exc),
                                           "window_start": cursor.isoformat()})
        result["rates"] = [records[key] for key in sorted(records)]
        result["collection_finished_at"] = utc_timestamp(self.now_factory(), "collection finish").isoformat()
        result["diagnostics"].extend([
            {"code": "historical_marks_required", "message": "Supply independently sourced marks at every settlement timestamp."},
            {"code": "historical_schedule_required", "message": "Supply an independently sourced full settlement schedule for the requested coverage."},
        ])
        result["sha256"] = evidence_sha256(result)
        return result


def reconcile_funding_evidence(rate_collection: Mapping[str, Any], marks: Mapping[str, Any] | None,
                               schedule: Mapping[str, Any] | None, contract_spec: Mapping[str, Any] | None,
                               contract_spec_source: str = "", contract_spec_assumption: str = "") -> dict[str, Any]:
    """Validate supplied historical evidence, retaining its exact provenance.

    ``marks`` contains symbol/coverage_start/coverage_end/source and an ``events``
    array of timestamp/mark_price entries. ``schedule`` additionally requires
    ``independent_of_rates=True`` and ``expected_settlement_timestamps``. That
    flag is a supplier attestation, not an automatic proof of authenticity.
    """
    diagnostics: list[dict[str, Any]] = []

    def issue(code: str, message: str, **details: Any) -> None:
        diagnostics.append({"code": code, "message": message, **details})

    provenance = {"rate_collection_sha256": rate_collection.get("sha256") if isinstance(rate_collection, Mapping) else None,
                  "marks_sha256": None, "schedule_sha256": None, "contract_spec_sha256": None}
    result: dict[str, Any] = {"complete": False, "status": "incomplete", "diagnostics": diagnostics,
                              "futures_inputs": None, "provenance": provenance}
    try:
        if not isinstance(rate_collection, Mapping):
            raise ValueError("Rate collection must be a JSON object.")
        unsigned = {key: value for key, value in rate_collection.items() if key != "sha256"}
        if rate_collection.get("sha256") != evidence_sha256(unsigned):
            issue("rate_collection_checksum_mismatch", "The rate collection checksum is missing or does not match its contents.")
        if isinstance(rate_collection.get("schema_version"), bool) or rate_collection.get("schema_version") != 1 or rate_collection.get("kind") != "kucoin_public_funding_rates":
            issue("unsupported_rate_collection", "Use a version 1 public funding-rate collection.")
        if rate_collection.get("source") != FUNDING_ENDPOINT or rate_collection.get("exchange_id") != "kucoinfutures" or rate_collection.get("market_type") != "swap":
            issue("rate_venue_mismatch", "Rate provenance does not identify the supported public KuCoin Futures endpoint.")
        if rate_collection.get("collection_finished") is not True:
            issue("rate_collection_incomplete", "At least one requested funding-rate window was not collected and validated.")
        symbol = normalize_symbol(rate_collection["symbol"])
        raw_symbol = _source(rate_collection.get("raw_symbol"), "raw contract id")
        first = utc_timestamp(rate_collection["coverage_start"], "coverage_start")
        last = utc_timestamp(rate_collection["coverage_end"], "coverage_end")
        if first >= last:
            raise ValueError("Funding coverage end must follow start.")
        raw_rates: dict[datetime, Any] = {}
        pages = rate_collection.get("pages")
        if not isinstance(pages, list) or not pages:
            issue("rate_pages_missing", "Raw response pages are required to validate downloaded rates.")
            pages = []
        cursor_ms = _milliseconds(first)
        for page in pages:
            params = page["request"]
            if page.get("source") != FUNDING_ENDPOINT or params.get("symbol") != raw_symbol:
                issue("rate_page_source_mismatch", "A raw funding page identifies a different source or contract.")
            if params.get("from") != cursor_ms or not isinstance(params.get("to"), int) or params["to"] <= cursor_ms:
                issue("rate_window_gap", "Funding request pages do not form contiguous bounded windows.")
            cursor_ms = params["to"]
            response = page["raw_response"]
            if evidence_sha256(response) != page.get("raw_sha256"):
                issue("rate_page_checksum_mismatch", "A raw funding page checksum does not match its payload.")
            if "wire_response" in page:
                wire = page["wire_response"]
                if hashlib.sha256(wire.encode("utf-8")).hexdigest() != page.get("wire_sha256") or json.loads(wire) != response:
                    issue("wire_checksum_mismatch", "The saved wire response does not match its checksum and parsed page.")
            if str(response.get("code")) != "200000" or not isinstance(response.get("data"), list):
                issue("rate_page_invalid", "A raw funding page is not a successful public response.")
                continue
            for row in response["data"]:
                timestamp = _timepoint(row.get("timepoint"))
                if row.get("symbol") != raw_symbol:
                    issue("rate_symbol_mismatch", "A raw funding event belongs to another contract.")
                if not params["from"] <= row["timepoint"] <= params["to"] or not first <= timestamp <= last:
                    issue("rate_outside_window", "A raw funding event lies outside its request or declared coverage.")
                rate = decimal_value(row.get("fundingRate"), "funding rate")
                if timestamp in raw_rates and raw_rates[timestamp] != rate:
                    issue("conflicting_funding_rates", "Conflicting rates exist for one settlement timestamp.", timestamp=timestamp.isoformat())
                raw_rates[timestamp] = rate
        if cursor_ms != _milliseconds(last):
            issue("rate_window_gap", "Raw funding pages do not cover the requested terminal timestamp.")
        supplied_rates: dict[datetime, Any] = {}
        for row in rate_collection.get("rates", []):
            timestamp = utc_timestamp(row["timestamp"], "rate timestamp")
            if row.get("symbol") != symbol or row.get("raw_symbol") != raw_symbol:
                issue("rate_symbol_mismatch", "A normalized funding event belongs to another contract.")
            if timestamp in supplied_rates:
                issue("duplicate_funding_rates", "Normalized funding events contain duplicate timestamps.")
            supplied_rates[timestamp] = decimal_value(row["rate"], "funding rate")
        if raw_rates != supplied_rates:
            issue("normalized_rates_mismatch", "Normalized funding rates do not exactly match retained raw responses.")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        issue("invalid_rate_collection", str(exc))
        return result

    expected: set[datetime] = set()
    mark_values: dict[datetime, tuple[Any, str]] = {}
    for name, evidence in (("schedule", schedule), ("marks", marks)):
        if not isinstance(evidence, Mapping):
            issue(f"historical_{name}_required", f"Supply independently sourced historical {name} evidence.")
            continue
        try:
            provenance[f"{name}_sha256"] = evidence_sha256(evidence)
            if normalize_symbol(evidence.get("symbol", "")) != symbol:
                issue(f"{name}_symbol_mismatch", f"Historical {name} belong to another contract.")
            evidence_start = utc_timestamp(evidence["coverage_start"], f"{name} coverage_start")
            evidence_end = utc_timestamp(evidence["coverage_end"], f"{name} coverage_end")
            if evidence_start > first or evidence_end < last:
                issue(f"{name}_coverage_gap", f"Historical {name} must cover the entire requested interval.")
            source = _source(evidence.get("source"), f"historical {name} source")
            provenance[f"{name}_source"] = source
            if name == "schedule":
                if evidence.get("independent_of_rates") is not True or "contract/funding-rates" in source.lower() or source == rate_collection.get("source"):
                    issue("schedule_not_independent", "A list inferred from downloaded rate timestamps cannot establish missing settlements.")
                timestamps = evidence.get("expected_settlement_timestamps")
                if not isinstance(timestamps, Sequence) or isinstance(timestamps, (str, bytes)):
                    raise ValueError("Schedule requires an explicit expected_settlement_timestamps array.")
                for value in timestamps:
                    timestamp = utc_timestamp(value, "expected settlement timestamp")
                    if timestamp in expected:
                        issue("duplicate_schedule_event", "Historical schedule contains a duplicate settlement timestamp.")
                    if not first <= timestamp <= last:
                        issue("schedule_extra_event", "Schedule contains a timestamp outside the exact requested window.", timestamp=timestamp.isoformat())
                    expected.add(timestamp)
            else:
                events = evidence.get("events")
                if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
                    raise ValueError("Historical marks require an explicit events array.")
                for event in events:
                    if event.get("symbol") is not None and normalize_symbol(event["symbol"]) != symbol:
                        issue("mark_symbol_mismatch", "A historical mark event belongs to another contract.")
                    timestamp = utc_timestamp(event["timestamp"], "historical mark timestamp")
                    mark = decimal_value(event.get("mark_price"), "historical settlement mark", positive=True)
                    event_source = _source(event.get("source", source), "mark event source")
                    if "/current" in event_source.lower() or "/current" in source.lower():
                        # A retained public mark snapshot can qualify only when
                        # its exchange timestamp and original value prove the
                        # exact settlement observation. Today's mark cannot be
                        # relabeled as an older funding valuation.
                        snapshot = event.get("raw_snapshot")
                        if (not isinstance(snapshot, Mapping) or snapshot.get("symbol") != raw_symbol
                                or _timepoint(snapshot.get("timePoint")) != timestamp
                                or decimal_value(snapshot.get("value"), "archived mark snapshot", positive=True) != mark):
                            issue("current_mark_not_historical", "A current mark endpoint requires its retained exact-time raw snapshot; current prices cannot fill historical marks.", timestamp=timestamp.isoformat())
                    if timestamp in mark_values:
                        issue("conflicting_marks" if mark_values[timestamp][0] != mark else "duplicate_marks",
                              "Historical marks must contain exactly one valuation per settlement.", timestamp=timestamp.isoformat())
                    mark_values[timestamp] = (mark, event_source)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            issue(f"invalid_{name}", str(exc))

    for code, difference, message in (
        ("missing_funding_rates", expected - set(supplied_rates), "Some expected settlements have no downloaded rate; zero cannot be assumed."),
        ("unexpected_funding_rates", set(supplied_rates) - expected, "Downloaded settlements are absent from the independent schedule."),
        ("missing_settlement_marks", expected - set(mark_values), "Some settlements lack an exact historical mark valuation."),
        ("unexpected_settlement_marks", set(mark_values) - expected, "Mark evidence contains non-settlement or out-of-window timestamps."),
    ):
        if difference:
            issue(code, message, timestamps=[timestamp.isoformat() for timestamp in sorted(difference)])
    if not isinstance(contract_spec, Mapping):
        issue("contract_spec_required", "Supply a contract specification with its source and fixed-history assumption.")
    else:
        try:
            provenance["contract_spec_sha256"] = evidence_sha256(contract_spec)
            if normalize_symbol(contract_spec.get("symbol", "")) != symbol:
                issue("contract_spec_symbol_mismatch", "The contract specification belongs to another symbol.")
            _source(contract_spec_source, "contract_spec_source")
            if contract_spec_assumption != "fixed_over_backtest_window":
                issue("contract_assumption_required", "Explicitly acknowledge fixed_over_backtest_window; historical instrument-rule changes are not reconstructed.")
        except (ValueError, TypeError) as exc:
            issue("invalid_contract_spec", str(exc))
    if diagnostics:
        return result
    try:
        inputs = FuturesResearchInputs.from_dict({
            "schema_version": 1, "contract_spec": dict(contract_spec), "contract_spec_source": contract_spec_source,
            "contract_spec_assumption": contract_spec_assumption,
            "funding": {"coverage_start": first.isoformat(), "coverage_end": last.isoformat(),
                        "expected_settlement_timestamps": [timestamp.isoformat() for timestamp in sorted(expected)],
                        "events": [{"timestamp": timestamp.isoformat(), "rate": str(supplied_rates[timestamp]),
                                    "mark_price": str(mark_values[timestamp][0]),
                                    "source": f"rate={FUNDING_ENDPOINT};mark={mark_values[timestamp][1]}"} for timestamp in sorted(expected)],
                        "source": f"reconciled-rate-collection:{rate_collection['sha256']}",
                        "schedule_source": str(schedule["source"])},
        })
        result.update(complete=True, status="complete", futures_inputs=inputs.to_dict())
        provenance["futures_inputs_sha256"] = evidence_sha256(result["futures_inputs"])
    except (ValueError, TypeError, KeyError) as exc:
        issue(getattr(exc, "code", "invalid_futures_inputs"), str(exc))
    return result
