from __future__ import annotations

import json
import subprocess
from copy import deepcopy
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def check():
    spec = spec_from_file_location(
        "capacity_public_check",
        Path(__file__).parents[1] / "scripts" / "check_capacity_public.py",
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def benchmark():
    symbols = [f"COIN{index}/USDT:USDT" for index in range(20)]
    symbols[-1] = "FIGHT/USDT:USDT"
    measurements = []
    for cached in (False, False, True, True):
        request = {
            "symbols": list(symbols),
            "auto_universe": False,
            "max_markets": 20,
            "exchange_id": "kucoinfutures",
            "market_type": "swap",
            "execution_timeframe": "15m",
            "context_timeframes": ["1h", "4h"],
            "scan_timeout_seconds": 180,
            "maximum_quote_age_seconds": 30.0,
            "use_candle_cache": cached,
        }
        items = [
            {
                "candidate": {"symbol": symbol},
                "signal": {"symbol": symbol, "action": "watch_long"},
                "status": "analyzed",
                "actionable": False,
                "error": None,
                "error_code": None,
                "blocked_reasons": [],
                "contract_plan": None,
                "valid_until": "2026-12-03T00:01:40+00:00",
            }
            for symbol in symbols
        ]
        report = {
            "exchange_id": "kucoinfutures",
            "market_type": "swap",
            "execution_timeframe": "15m",
            "started_at": "2026-12-03T00:01:00+00:00",
            "generated_at": "2026-12-03T00:01:10+00:00",
            "duration_seconds": 10,
            "status": "complete",
            "errors": [],
            "items": items,
            "rejections": [],
            "requested_markets": 20,
            "considered_markets": 20,
            "analyzed_markets": 20,
            "failed_markets": 0,
            "blocked_markets": 0,
            "actionable_markets": 0,
            "rejected_markets": 0,
            "excluded_by_limit": 0,
            "metrics": {
                "analysis_workers": 1,
                "cache_enabled": cached,
                "counters": {"http_requests": 20},
                "timings_seconds": {"network": 8},
            },
        }
        measurements.append({"request": request, "result": report})
    return {
        "measurements": measurements,
        "summary": {"sampled_runs": 4},
        "note": "Original CLI note",
    }


def gap(payload, *, measurement=0, item=0, code="candle_gap"):
    report = payload["measurements"][measurement]["result"]
    report["items"][item].update(
        status="failed",
        signal=None,
        contract_plan=None,
        actionable=False,
        error_code=code,
        error="1h window has 28 timestamp gap(s); missing candles are not synthesized.",
    )
    report.update(status="degraded", failed_markets=1, analyzed_markets=19)
    return report


def test_healthy_measurements_pass_only_the_technical_check(check):
    payload = benchmark()
    item = payload["measurements"][0]["result"]["items"][0]
    item.update(
        actionable=True,
        signal={**item["signal"], "action": "long"},
        contract_plan={"contracts": 10, "base_quantity": 0.1},
    )
    payload["measurements"][0]["result"]["actionable_markets"] = 1
    result = check.evaluate_benchmark(payload, cli_exit_code=0)
    assert result["technical_pipeline_passed"]
    assert result["complete_coverage"] and result["complete_analysis_coverage"]
    assert result["capacity_accepted"] is False
    assert result["strategy_profitability_demonstrated"] is False
    assert len(result["measurement_checks"]) == 4


def test_explicit_gap_is_preserved_as_unavailable_not_capacity_success(check):
    payload = benchmark()
    gap(payload)
    before = deepcopy(payload)
    result = check.evaluate_benchmark(payload, cli_exit_code=2)
    assert result["technical_pipeline_passed"]
    assert not result["complete_coverage"] and not result["complete_analysis_coverage"]
    assert not result["capacity_accepted"]
    assert result["data_rejections"][0]["code"] == "candle_gap"
    assert result["measurement_checks"][0]["original_status"] == "degraded"
    assert payload == before


def test_spread_rejections_and_expired_boundary_results_remain_nonactionable(check):
    payload = benchmark()
    report = gap(payload)
    rejected = report["items"].pop()
    report["rejections"] = [
        {
            "symbol": rejected["candidate"]["symbol"],
            "code": "wide_spread",
            "reason": "Spread 43.55 bps exceeds 25.00 bps.",
        }
    ]
    report.update(
        requested_markets=19, analyzed_markets=18, rejected_markets=1, blocked_markets=1
    )
    report["items"][1].update(
        status="blocked",
        error_code="signal_expired",
        blocked_reasons=[
            "Decision candle has expired; a new closed-candle scan is required."
        ],
    )
    result = check.evaluate_benchmark(payload, cli_exit_code=2)
    assert result["technical_pipeline_passed"]
    assert len(result["qualification_rejections"]) == 2
    assert not result["complete_coverage"]


@pytest.mark.parametrize(
    "code",
    [
        "network_error",
        "request_deadline_exceeded",
        "conflicting_candles",
        "analysis_failed",
        "insufficient_candles",
    ],
)
def test_only_the_observed_gap_code_is_accepted_as_a_failed_item(check, code):
    payload = benchmark()
    gap(payload, code=code)
    result = check.evaluate_benchmark(payload, cli_exit_code=2)
    assert not result["technical_pipeline_passed"]
    assert any(row["code"] == "unexpected_market_failure" for row in result["failures"])


@pytest.mark.parametrize(
    "defect",
    [
        "scan_error",
        "missing_report",
        "missing_item",
        "changed_universe",
        "missing_metrics",
        "timeout",
        "wrong_cache_order",
        "bad_exit",
        "missing_summary",
    ],
)
def test_execution_faults_or_partial_measurements_fail(check, defect):
    payload = benchmark()
    report = payload["measurements"][0]["result"]
    exit_code = 0
    if defect == "scan_error":
        report["errors"] = [
            {"code": "quote_refresh_failed", "message": "Transport timeout"}
        ]
    elif defect == "missing_report":
        payload["measurements"].pop()
        payload["summary"]["sampled_runs"] = 3
    elif defect == "missing_item":
        report["items"].pop()
        report.update(requested_markets=19, analyzed_markets=19)
    elif defect == "changed_universe":
        payload["measurements"][1]["request"]["symbols"][0] = "REPLACEMENT/USDT:USDT"
    elif defect == "missing_metrics":
        report.pop("metrics")
    elif defect == "timeout":
        report["duration_seconds"] = 181
    elif defect == "wrong_cache_order":
        payload["measurements"][1]["request"]["use_candle_cache"] = True
    elif defect == "bad_exit":
        exit_code = 1
    else:
        payload.pop("summary")
    assert not check.evaluate_benchmark(payload, cli_exit_code=exit_code)[
        "technical_pipeline_passed"
    ]


@pytest.mark.parametrize("kind", ["failed", "blocked", "expired", "missing_plan"])
def test_rejected_or_unqualified_items_cannot_be_actionable(check, kind):
    payload = benchmark()
    report = gap(payload) if kind == "failed" else payload["measurements"][0]["result"]
    item = report["items"][0]
    item["actionable"] = True
    report["actionable_markets"] = 1
    if kind == "blocked":
        item.update(
            status="blocked",
            error_code="wide_spread",
            blocked_reasons=["Spread 43.55 bps exceeds 25.00 bps."],
        )
        report["blocked_markets"] = 1
    elif kind != "failed":
        item["signal"]["action"] = "long"
        if kind == "expired":
            item["contract_plan"] = {"contracts": 10, "base_quantity": 0.1}
            item["valid_until"] = report["generated_at"]
    result = check.evaluate_benchmark(
        payload, cli_exit_code=2 if kind == "failed" else 0
    )
    assert not result["technical_pipeline_passed"]


def test_data_gap_cannot_hide_a_different_exception_or_success_exit(check):
    payload = benchmark()
    report = gap(payload)
    assert not check.evaluate_benchmark(payload, cli_exit_code=0)[
        "technical_pipeline_passed"
    ]
    report["items"][0]["error"] = "Conflicting candle values or network timeout"
    assert not check.evaluate_benchmark(payload, cli_exit_code=2)[
        "technical_pipeline_passed"
    ]


def stale_quote(payload, location, reason="Quote age 36.3s exceeds 30.0s."):
    report = payload["measurements"][2]["result"]
    if location == "item":
        rejected = report["items"][-1]
        rejected.update(
            status="blocked", error_code="stale_quote", blocked_reasons=[reason]
        )
        report["blocked_markets"] = 1
    else:
        item = report["items"].pop()
        rejected = {
            "symbol": item["candidate"]["symbol"],
            "code": "stale_quote",
            "reason": reason,
        }
        report["rejections"].append(rejected)
        report.update(requested_markets=19, analyzed_markets=19, rejected_markets=1)
    return rejected


@pytest.mark.parametrize("location", ["universe", "item"])
def test_exact_public_stale_quote_case_is_a_safe_qualification_rejection(
    check, location
):
    payload = benchmark()
    stale_quote(payload, location)
    before = deepcopy(payload)
    result = check.evaluate_benchmark(payload, cli_exit_code=0)
    assert result["technical_pipeline_passed"]
    assert result["capacity_accepted"] is result["complete_coverage"] is False
    assert result["qualification_rejections"][-1]["symbol"] == "FIGHT/USDT:USDT"
    assert result["qualification_rejections"][-1]["code"] == "stale_quote"
    assert payload == before


@pytest.mark.parametrize("location", ["universe", "item"])
@pytest.mark.parametrize(
    "reason",
    [
        "Quote age 29.9s exceeds 30.0s.",
        "Quote age 36.3s exceeds 25.0s.",
        "Quote age 36.3s exceeds 45.0s.",
        "Quote age NaNs exceeds 30.0s.",
        "Quote age 36.3s exceeds 30s.",
        "Quote age -1.0s exceeds 30.0s.",
        "Spread 43.55 bps exceeds 25.00 bps.",
        None,
    ],
)
def test_stale_quote_code_cannot_hide_fresh_age_wrong_threshold_or_malformed_reason(
    check, location, reason
):
    payload = benchmark()
    stale_quote(payload, location, reason)
    assert not check.evaluate_benchmark(payload, cli_exit_code=0)[
        "technical_pipeline_passed"
    ]


@pytest.mark.parametrize("location", ["universe", "item"])
@pytest.mark.parametrize(
    "maximum,reason,accepted",
    [
        (30.0, "Quote age 30.0s exceeds 30.0s.", True),
        (30.04, "Quote age 30.0s exceeds 30.0s.", True),
        (30.06, "Quote age 30.0s exceeds 30.1s.", False),
        (30.06, "Quote age 30.1s exceeds 30.0s.", False),
    ],
)
def test_stale_reason_respects_source_rounding_without_claiming_exact_age(
    check, location, maximum, reason, accepted
):
    payload = benchmark()
    for measurement in payload["measurements"]:
        measurement["request"]["maximum_quote_age_seconds"] = maximum
    stale_quote(payload, location, reason)
    result = check.evaluate_benchmark(payload, cli_exit_code=0)
    assert result["technical_pipeline_passed"] is accepted
    assert result["capacity_accepted"] is result["complete_coverage"] is False
    assert "do not provide exact-age proof" in result["stale_quote_note"]


@pytest.mark.parametrize("location", ["universe", "item"])
def test_stale_quote_rejection_can_never_remain_actionable(check, location):
    payload = benchmark()
    rejected = stale_quote(payload, location)
    rejected["actionable"] = True
    if location == "item":
        payload["measurements"][2]["result"]["actionable_markets"] = 1
    result = check.evaluate_benchmark(payload, cli_exit_code=0)
    assert not result["technical_pipeline_passed"]
    assert result["capacity_accepted"] is result["complete_coverage"] is False


def test_wrapper_runs_existing_cli_and_retains_exact_output_and_diagnostics(
    check, tmp_path, monkeypatch
):
    payload = benchmark()
    gap(payload)
    raw = (json.dumps(payload, indent=2) + "\n").encode()
    commands = []

    def run(command, *, stdout, stderr, timeout, check):
        commands.append(command)
        stdout.write(raw)
        stderr.write(b"original diagnostic\n")
        assert timeout == 900 and check is False
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(check.subprocess, "run", run)
    destination = tmp_path / "public-capacity.json"
    assert (
        check.main(
            ["--output", str(destination), "--db", str(tmp_path / "capacity.db")]
        )
        == 0
    )
    saved = json.loads(destination.read_text())
    assert saved["benchmark"] == payload
    assert saved["cli_exit_code"] == 2
    assert destination.with_suffix(".stdout.txt").read_bytes() == raw
    assert (
        destination.with_suffix(".stderr.txt").read_bytes() == b"original diagnostic\n"
    )
    assert saved["original_stdout_sha256"] == sha256(raw).hexdigest()
    assert commands[0][-6:] == [
        "benchmark",
        "--auto-universe",
        "--max-markets",
        "20",
        "--repetitions",
        "2",
    ]


def test_existing_artifact_mode_never_launches_a_scan(check, tmp_path, monkeypatch):
    payload = benchmark()
    gap(payload)
    original = tmp_path / "downloaded.json"
    original.write_text(json.dumps(payload))
    monkeypatch.setattr(
        check.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail(
            "Existing artifact validation must stay offline"
        ),
    )
    destination = tmp_path / "checked.json"
    assert (
        check.main(
            [
                "--check-existing",
                str(original),
                "--cli-exit-code",
                "2",
                "--output",
                str(destination),
            ]
        )
        == 0
    )
    assert json.loads(destination.read_text())["benchmark"] == payload
    assert original.read_bytes() == destination.with_suffix(".stdout.txt").read_bytes()


@pytest.mark.parametrize(
    "failure", ["timeout", "partial_json", "nonfinite_json", "process_error"]
)
def test_invocation_failure_is_preserved_and_fails_the_public_check(
    check, tmp_path, monkeypatch, failure
):
    def run(command, *, stdout, stderr, **kwargs):
        raw = (
            b'{"measurements": ['
            if failure in {"timeout", "partial_json"}
            else b'{"value": NaN}'
            if failure == "nonfinite_json"
            else json.dumps(benchmark()).encode()
        )
        stdout.write(raw)
        stderr.write(b"process evidence\n")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 900)
        return SimpleNamespace(returncode=1 if failure == "process_error" else 0)

    monkeypatch.setattr(check.subprocess, "run", run)
    destination = tmp_path / "public-capacity.json"
    assert (
        check.main(
            ["--output", str(destination), "--db", str(tmp_path / "capacity.db")]
        )
        == 1
    )
    saved = json.loads(destination.read_text())
    assert saved["technical_pipeline_passed"] is saved["capacity_accepted"] is False
    assert saved["failures"]
    assert destination.with_suffix(".stdout.txt").read_bytes()
    assert destination.with_suffix(".stderr.txt").read_bytes() == b"process evidence\n"
