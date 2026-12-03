from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from signal_bot.futures_evidence import (
    FUNDING_ENDPOINT,
    FundingCollectionPolicy,
    FundingEvidenceCollector,
    evidence_sha256,
    reconcile_funding_evidence,
)
from signal_bot.futures_research import FuturesResearchInputs

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=2)
NOW = START + timedelta(days=3)
SYMBOL = "BTC/USDT:USDT"
RAW = "XBTUSDTM"
TIMES = (START + timedelta(hours=8), START + timedelta(hours=24), START + timedelta(hours=25))


def millis(value):
    return int(value.timestamp() * 1000)


class Client:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else [{"symbol": RAW, "timepoint": millis(timestamp), "fundingRate": rate}
                                                   for timestamp, rate in zip(TIMES, ("0.0001", "0", "-0.0002"), strict=True)]
        self.requests = []
        self.exchange = SimpleNamespace(id="kucoinfutures", futuresPublicGetContractFundingRates=self.funding)

    def load_markets(self):
        return {SYMBOL: {"id": RAW, "swap": True, "linear": True, "settle": "USDT"}}

    def call_with_retries(self, method, params, **kwargs):
        assert kwargs["deadline"].remaining() > 0
        self.requests.append(deepcopy(params))
        return method(params)

    def funding(self, params):
        response = {"code": "200000", "data": [row for row in reversed(self.rows) if params["from"] <= row["timepoint"] <= params["to"]]}
        self.exchange.last_http_response = json.dumps(response, indent=2)
        return response


def collect(client=None, **policy):
    return FundingEvidenceCollector(client or Client(), FundingCollectionPolicy(window_seconds=86400, **policy),
                                    now_factory=lambda: NOW).collect(SYMBOL, START, END)


def evidence():
    marks = {"symbol": SYMBOL, "coverage_start": START.isoformat(), "coverage_end": END.isoformat(),
             "source": "exchange historical settlement marks export sha256:fixture",
             "events": [{"timestamp": value.isoformat(), "mark_price": str(100 + index)} for index, value in enumerate(TIMES)]}
    schedule = {"symbol": SYMBOL, "coverage_start": START.isoformat(), "coverage_end": END.isoformat(),
                "source": "archived exchange settlement schedule and interval-change announcements",
                "independent_of_rates": True, "expected_settlement_timestamps": [value.isoformat() for value in TIMES]}
    spec = {"symbol": SYMBOL, "contract_size": "0.001", "lot_size": "1", "tick_size": "0.1"}
    return marks, schedule, spec


def reconcile(collection=None, marks=None, schedule=None, spec=None, **kwargs):
    default_marks, default_schedule, default_spec = evidence()
    return reconcile_funding_evidence(collection or collect(), default_marks if marks is None else marks,
                                       default_schedule if schedule is None else schedule,
                                       default_spec if spec is None else spec,
                                       kwargs.get("source", "archived instrument specification"),
                                       kwargs.get("assumption", "fixed_over_backtest_window"))


def codes(result):
    return {item["code"] for item in result["diagnostics"]}


def resign(collection):
    collection["sha256"] = evidence_sha256({key: value for key, value in collection.items() if key != "sha256"})
    return collection


def test_collector_uses_shared_retry_adapter_and_preserves_raw_boundary_overlap():
    client = Client()
    result = collect(client)
    assert len(client.requests) == 2
    assert client.requests[0] == {"symbol": RAW, "from": millis(START), "to": millis(START + timedelta(days=1))}
    assert client.requests[1]["from"] == client.requests[0]["to"]
    assert len(result["rates"]) == 3
    assert result["rates"][1]["rate"] == "0"
    assert result["collection_finished"] is True
    assert result["complete"] is False
    assert result["rate_coverage_verified"] is False
    assert result["status"] == "rates_collected"
    assert result["pages"][0]["raw_encoding"] == "canonical_parsed_json"
    assert json.loads(result["pages"][0]["wire_response"]) == result["pages"][0]["raw_response"]
    assert evidence_sha256({key: value for key, value in result.items() if key != "sha256"}) == result["sha256"]


def test_independent_schedule_with_changed_interval_and_exact_marks_reconciles():
    result = reconcile()
    assert result["complete"] is True
    inputs = FuturesResearchInputs.from_dict(result["futures_inputs"])
    assert len(inputs.funding.events) == 3
    assert inputs.funding.events[1].rate == 0
    assert inputs.funding.events[2].timestamp - inputs.funding.events[1].timestamp == timedelta(hours=1)
    assert inputs.funding.events[0].cashflow("long", "1") < 0
    assert result["provenance"]["marks_sha256"]
    assert result["provenance"]["schedule_sha256"]
    assert result["provenance"]["futures_inputs_sha256"] == evidence_sha256(result["futures_inputs"])


def test_collection_alone_never_becomes_complete_funding_evidence():
    result = reconcile_funding_evidence(collect(), None, None, None)
    assert not result["complete"]
    assert result["futures_inputs"] is None
    assert {"historical_marks_required", "historical_schedule_required", "contract_spec_required"} <= codes(result)


def test_truncated_successful_rate_response_is_caught_by_independent_schedule():
    client = Client()
    client.rows = [client.rows[0], client.rows[2]]
    collection = collect(client)
    assert collection["collection_finished"]
    result = reconcile(collection)
    assert not result["complete"]
    assert "missing_funding_rates" in codes(result)
    missing = next(item for item in result["diagnostics"] if item["code"] == "missing_funding_rates")
    assert missing["timestamps"] == [TIMES[1].isoformat()]


@pytest.mark.parametrize("mutation,expected", [
    (lambda marks: marks["events"].pop(), "missing_settlement_marks"),
    (lambda marks: marks["events"][0].update(timestamp=(TIMES[0] + timedelta(seconds=1)).isoformat()), "missing_settlement_marks"),
    (lambda marks: marks["events"].append({**marks["events"][0], "mark_price": "999"}), "conflicting_marks"),
    (lambda marks: marks["events"].append(dict(marks["events"][0])), "duplicate_marks"),
    (lambda marks: marks.update(coverage_end=TIMES[-1].isoformat()), "marks_coverage_gap"),
    (lambda marks: marks.update(symbol="ETH/USDT:USDT"), "marks_symbol_mismatch"),
    (lambda marks: marks["events"][0].update(mark_price="NaN"), "invalid_marks"),
])
def test_missing_mismatched_or_conflicting_marks_fail_closed(mutation, expected):
    marks, _, _ = evidence()
    mutation(marks)
    result = reconcile(marks=marks)
    assert not result["complete"]
    assert expected in codes(result)


@pytest.mark.parametrize("mutation,expected", [
    (lambda schedule: schedule.update(independent_of_rates=False), "schedule_not_independent"),
    (lambda schedule: schedule.update(source=FUNDING_ENDPOINT), "schedule_not_independent"),
    (lambda schedule: schedule["expected_settlement_timestamps"].pop(), "unexpected_funding_rates"),
    (lambda schedule: schedule["expected_settlement_timestamps"].append(TIMES[0].isoformat()), "duplicate_schedule_event"),
    (lambda schedule: schedule["expected_settlement_timestamps"].append((END + timedelta(hours=1)).isoformat()), "schedule_extra_event"),
    (lambda schedule: schedule.update(coverage_start=TIMES[0].isoformat()), "schedule_coverage_gap"),
])
def test_schedule_cannot_be_inferred_incomplete_or_conflicting(mutation, expected):
    _, schedule, _ = evidence()
    mutation(schedule)
    result = reconcile(schedule=schedule)
    assert not result["complete"]
    assert expected in codes(result)


def test_current_mark_substitution_requires_original_exact_time_snapshot():
    marks, _, _ = evidence()
    marks["source"] = "https://api-futures.kucoin.com/api/v1/mark-price/XBTUSDTM/current"
    result = reconcile(marks=marks)
    assert not result["complete"]
    assert "current_mark_not_historical" in codes(result)
    for event in marks["events"]:
        event["raw_snapshot"] = {"symbol": RAW, "timePoint": millis(datetime.fromisoformat(event["timestamp"])), "value": event["mark_price"]}
    assert reconcile(marks=marks)["complete"]
    marks["events"][0]["raw_snapshot"]["timePoint"] = millis(NOW)
    assert not reconcile(marks=marks)["complete"]


@pytest.mark.parametrize("bound", [{"max_requests": 1}, {"max_records": 1}, {"maximum_response_bytes": 10}])
def test_collection_bounds_keep_partial_evidence_explicit(bound):
    result = collect(**bound)
    assert not result["collection_finished"]
    assert not result["complete"]
    assert "funding_collection_incomplete" in codes(result)
    assert not reconcile(result)["complete"]


def test_response_conflicts_or_wrong_symbols_never_silently_pass():
    conflict = Client()
    conflict.rows.append({**conflict.rows[0], "fundingRate": "0.2"})
    result = collect(conflict)
    assert not result["collection_finished"]
    assert "conflicting" in result["diagnostics"][0]["message"]
    wrong = Client()
    wrong.rows[0]["symbol"] = "ETHUSDTM"
    result = collect(wrong)
    assert not result["collection_finished"]
    assert "wrong contract" in result["diagnostics"][0]["message"]


def test_checksum_and_normalized_raw_consistency_are_both_verified():
    changed = collect()
    changed["rates"][0]["rate"] = "0.9"
    assert "rate_collection_checksum_mismatch" in codes(reconcile(changed))
    resign(changed)
    assert "normalized_rates_mismatch" in codes(reconcile(changed))
    changed = collect()
    changed["pages"][0]["raw_response"]["data"][0]["fundingRate"] = "0.9"
    resign(changed)
    assert "rate_page_checksum_mismatch" in codes(reconcile(changed))
    assert "wire_checksum_mismatch" in codes(reconcile(changed))


def test_page_request_hole_is_rejected_even_when_rates_match_schedule():
    changed = collect()
    changed["pages"][1]["request"]["from"] += 1
    resign(changed)
    assert "rate_window_gap" in codes(reconcile(changed))
    assert not reconcile(changed)["complete"]


def test_contract_rules_require_matching_symbol_source_and_explicit_assumption():
    _, _, spec = evidence()
    spec["symbol"] = "ETH/USDT:USDT"
    assert "contract_spec_symbol_mismatch" in codes(reconcile(spec=spec))
    assert "invalid_contract_spec" in codes(reconcile(source=""))
    assert "contract_assumption_required" in codes(reconcile(assumption=""))


def test_explicit_independent_empty_schedule_can_establish_no_settlements():
    marks, schedule, _ = evidence()
    marks["events"] = []
    schedule["expected_settlement_timestamps"] = []
    result = reconcile(collect(Client(rows=[])), marks=marks, schedule=schedule)
    assert result["complete"]
    assert result["futures_inputs"]["funding"]["events"] == []


def test_invalid_time_window_and_raw_symbol_are_rejected_before_network():
    client = Client()
    collector = FundingEvidenceCollector(client, now_factory=lambda: NOW)
    for start, end in ((END, START), (START, NOW + timedelta(seconds=1)), (START - timedelta(days=400), END)):
        with pytest.raises(ValueError):
            collector.collect(SYMBOL, start, end)
    with pytest.raises(ValueError, match="raw"):
        collector.collect(RAW, START, END)
    assert not client.requests
