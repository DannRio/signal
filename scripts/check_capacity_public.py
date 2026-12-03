"""Check safe public benchmark behavior without certifying deployment capacity.

The scanner CLI remains fail closed. This separate CI check tolerates only the
observed, explicit candle-gap rejection; it never changes scanner results or
turns unavailable markets into analyzed markets. No orders or alerts are sent.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

EXPECTED_MARKETS = 20
REPETITIONS = 2
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
DATA_REJECTION_CODES = frozenset({"candle_gap"})
QUALIFICATION_CODES = frozenset(
    {
        "wide_spread",
        "stale_quote",
        "signal_expired",
        "outside_entry_zone",
        "below_minimum_contracts",
        "below_minimum_notional",
        "nonpositive_net_reward",
    }
)
_QUALIFICATION_REASONS = (
    re.compile(r"Spread \d+(?:\.\d+)? bps exceeds \d+(?:\.\d+)? bps\."),
    re.compile(r"Decision candle has expired; a new closed-candle scan is required\."),
    re.compile(
        r"Current executable quote is outside the planned entry zone; do not chase the candle signal\."
    ),
    re.compile(r"Risk/notional budget cannot fund the minimum contract lot\."),
    re.compile(r"Rounded quantity is below the minimum order value\."),
    re.compile(
        r"The first target does not cover estimated trading costs after contract rounding\."
    ),
)
_STALE_QUOTE_REASON = re.compile(
    r"Quote age (?P<age>\d+\.\d)s exceeds (?P<maximum>\d+\.\d)s\."
)


def _number(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError("Expected a finite numeric measurement.")
    return float(value)


def _stamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Missing observation timestamp.")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Observation timestamp must include a timezone.")
    return result.astimezone(UTC)


def _count(value: Any, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _stale_quote_reason(reason: Any, request: dict[str, Any]) -> bool:
    """Check explicit rejection evidence using the source's one-decimal format.

    A displayed 30.0s can represent a true 30.04s observation. Its rounding
    interval must admit an age strictly beyond the frozen limit; this does not
    reconstruct the exact age of an excluded quote whose timestamp is absent.
    """
    match = _STALE_QUOTE_REASON.fullmatch(reason) if isinstance(reason, str) else None
    if match is None:
        return False
    try:
        maximum = _number(request.get("maximum_quote_age_seconds"))
        _number(float(match["age"]))
    except ValueError:
        return False
    return (
        0 < maximum <= 300
        and match["maximum"] == f"{maximum:.1f}"
        and Decimal(match["age"]) + Decimal("0.05") > Decimal(str(maximum))
    )


def _qualification_reason(reason: Any, request: dict[str, Any]) -> bool:
    return isinstance(reason, str) and (
        any(pattern.fullmatch(reason) for pattern in _QUALIFICATION_REASONS)
        or _stale_quote_reason(reason, request)
    )


def evaluate_benchmark(payload: Any, *, cli_exit_code: int) -> dict[str, Any]:
    """Validate four complete measurement envelopes; preserve rejection evidence."""
    result: dict[str, Any] = {
        "technical_pipeline_passed": False,
        "capacity_accepted": False,
        "complete_coverage": False,
        "complete_analysis_coverage": False,
        "cli_exit_code": cli_exit_code,
        "expected_measurements": 2 * REPETITIONS,
        "expected_markets": EXPECTED_MARKETS,
        "frozen_symbols": [],
        "allowed_data_rejection_codes": sorted(DATA_REJECTION_CODES),
        "data_rejections": [],
        "qualification_rejections": [],
        "measurement_checks": [],
        "failures": [],
        "strategy_profitability_demonstrated": False,
        "operational_soak_completed": False,
        "execution_enabled": False,
        "external_alerts_enabled": False,
        "scope": "public_benchmark_safe_handling_only",
        "capacity_note": "Four public scans do not establish deployment capacity, continuous quote coverage, or an operational soak.",
        "coverage_note": "Complete coverage requires every frozen market to produce an unblocked analyzed result in every trial; complete_analysis_coverage also counts safely blocked signal results.",
        "stale_quote_note": "Stale-quote reasons round age and limit to one decimal place. The explicit rejection and rounding interval must be compatible with the frozen limit; excluded quotes do not provide exact-age proof.",
    }

    def fail(code, message, measurement=None, symbol=None):
        result["failures"].append(
            {
                "code": code,
                "message": message,
                "measurement": measurement,
                "symbol": symbol,
            }
        )

    if not isinstance(payload, dict) or not isinstance(
        payload.get("measurements"), list
    ):
        fail("missing_measurements", "CLI output is not a complete benchmark object.")
        return result
    measurements = payload["measurements"]
    if len(measurements) != 2 * REPETITIONS:
        fail(
            "measurement_count",
            "Exactly two uncached and two cached reports are required.",
        )
    summary = payload.get("summary")
    if not isinstance(summary, dict) or not _count(
        summary.get("sampled_runs"), len(measurements)
    ):
        fail(
            "missing_summary",
            "The original benchmark summary must cover every measurement.",
        )
    baseline = None
    all_analysis, all_qualified = True, True
    statuses = []
    for index, measurement in enumerate(measurements):
        try:
            if not isinstance(measurement, dict):
                raise ValueError("Measurement must contain its request and result.")
            request, report = measurement.get("request"), measurement.get("result")
            if not isinstance(request, dict) or not isinstance(report, dict):
                raise ValueError("Measurement request/result is missing.")
            symbols = request.get("symbols")
            if (
                not isinstance(symbols, list)
                or len(symbols) != EXPECTED_MARKETS
                or any(
                    not isinstance(symbol, str) or not symbol.endswith("/USDT:USDT")
                    for symbol in symbols
                )
                or len(set(symbols)) != EXPECTED_MARKETS
            ):
                raise ValueError(
                    "Every trial must use the same 20 unique frozen USDT perpetual symbols."
                )
            if (
                request.get("auto_universe") is not False
                or request.get("max_markets") != EXPECTED_MARKETS
                or request.get("exchange_id") != "kucoinfutures"
                or request.get("market_type") != "swap"
            ):
                raise ValueError(
                    "The measurement request is not the frozen KuCoin perpetual workload."
                )
            cached = request.get("use_candle_cache")
            if cached is not (index >= REPETITIONS):
                raise ValueError(
                    "Trials must contain two uncached runs followed by two cached runs."
                )
            settings = {
                key: value
                for key, value in request.items()
                if key != "use_candle_cache"
            }
            if baseline is None:
                baseline = settings
                result["frozen_symbols"] = list(symbols)
            elif settings != baseline:
                raise ValueError(
                    "Frozen symbols or request settings changed between trials."
                )
            if (
                report.get("exchange_id") != request["exchange_id"]
                or report.get("market_type") != request["market_type"]
                or report.get("execution_timeframe")
                != request.get("execution_timeframe")
            ):
                raise ValueError("Report identity does not match its request.")
            started, completed = (
                _stamp(report.get("started_at")),
                _stamp(report.get("generated_at")),
            )
            if completed < started or not 0 <= _number(
                report.get("duration_seconds")
            ) <= _number(request.get("scan_timeout_seconds")):
                raise ValueError(
                    "Measurement timestamps or duration violate the requested deadline."
                )
            if report.get("errors") != []:
                fail(
                    "execution_errors",
                    "Scan-level errors are never accepted as data rejections.",
                    index,
                )
            items, rejected = report.get("items"), report.get("rejections")
            if not isinstance(items, list) or not isinstance(rejected, list):
                raise ValueError("Per-market results or rejections are missing.")
            metrics = report.get("metrics")
            if (
                not isinstance(metrics, dict)
                or not _count(metrics.get("analysis_workers"), 1)
                or metrics.get("cache_enabled") is not cached
            ):
                raise ValueError(
                    "Original serial-worker/cache metrics are missing or inconsistent."
                )
            for field in ("counters", "timings_seconds"):
                values = metrics.get(field)
                if (
                    not isinstance(values, dict)
                    or not values
                    or any(_number(value) < 0 for value in values.values())
                ):
                    raise ValueError(
                        "Original request counters and timing metrics must be present and finite."
                    )
            seen, failed, analyzed, blocked, actionable = [], 0, 0, 0, 0
            for item in items:
                if not isinstance(item, dict) or not isinstance(
                    item.get("candidate"), dict
                ):
                    raise ValueError("Per-market result lacks its candidate identity.")
                symbol = item["candidate"].get("symbol")
                seen.append(symbol)
                status, code = item.get("status"), item.get("error_code")
                if not isinstance(item.get("actionable"), bool):
                    raise ValueError(
                        "Every item must explicitly state whether it is actionable."
                    )
                actionable += item["actionable"]
                if status == "failed":
                    failed += 1
                    pattern = rf"(?:{re.escape(str(request['execution_timeframe']))}|{'|'.join(re.escape(str(tf)) for tf in request.get('context_timeframes', []))}) window has [1-9][0-9]* timestamp gap\(s\); missing candles are not synthesized\."
                    if (
                        code not in DATA_REJECTION_CODES
                        or not isinstance(item.get("error"), str)
                        or re.fullmatch(pattern, item["error"]) is None
                    ):
                        fail(
                            "unexpected_market_failure",
                            f"Unexpected market error code: {code!r}.",
                            index,
                            symbol,
                        )
                    if (
                        item.get("signal") is not None
                        or item.get("contract_plan") is not None
                        or item["actionable"]
                    ):
                        fail(
                            "actionable_rejected_data",
                            "Rejected historical data must never retain a signal, plan, or actionable flag.",
                            index,
                            symbol,
                        )
                    result["data_rejections"].append(
                        {
                            "measurement": index,
                            "symbol": symbol,
                            "code": code,
                            "message": item.get("error"),
                        }
                    )
                elif status in {"analyzed", "blocked"}:
                    signal = item.get("signal")
                    if (
                        not isinstance(signal, dict)
                        or signal.get("symbol") != symbol
                        or item.get("error") is not None
                    ):
                        raise ValueError(
                            "Analyzed results require a matching signal and no execution exception."
                        )
                    analyzed += 1
                    if status == "blocked":
                        blocked += 1
                        reasons = item.get("blocked_reasons")
                        if (
                            code not in QUALIFICATION_CODES
                            or not isinstance(reasons, list)
                            or not reasons
                            or any(
                                not _qualification_reason(reason, request)
                                for reason in reasons
                            )
                            or (
                                code == "stale_quote"
                                and not any(
                                    _stale_quote_reason(reason, request)
                                    for reason in reasons
                                )
                            )
                        ):
                            fail(
                                "unexpected_qualification_failure",
                                f"Unexpected qualification error code/reason: {code!r}.",
                                index,
                                symbol,
                            )
                        result["qualification_rejections"].append(
                            {
                                "measurement": index,
                                "symbol": symbol,
                                "code": code,
                                "reasons": reasons,
                            }
                        )
                    elif code is not None or item.get("blocked_reasons") != []:
                        fail(
                            "inconsistent_analyzed_status",
                            "An analyzed result contains a rejection.",
                            index,
                            symbol,
                        )
                    if item["actionable"]:
                        if (
                            status != "analyzed"
                            or code is not None
                            or item.get("blocked_reasons")
                            or signal.get("action") not in {"long", "short"}
                            or not isinstance(item.get("contract_plan"), dict)
                            or _stamp(item.get("valid_until")) <= completed
                        ):
                            fail(
                                "actionable_rejected_item",
                                "A rejected, expired, or unplanned item was published as actionable.",
                                index,
                                symbol,
                            )
                        else:
                            plan = item["contract_plan"]
                            if (
                                _number(plan.get("contracts")) <= 0
                                or _number(plan.get("base_quantity")) <= 0
                            ):
                                fail(
                                    "invalid_actionable_quantity",
                                    "Actionable quantity must be positive and finite.",
                                    index,
                                    symbol,
                                )
                else:
                    raise ValueError(f"Unsupported item status: {status!r}.")
            for rejection in rejected:
                if not isinstance(rejection, dict):
                    raise ValueError(
                        "Universe rejection must be an explicit per-symbol record."
                    )
                symbol = rejection.get("symbol")
                seen.append(symbol)
                reason, code = rejection.get("reason"), rejection.get("code")
                allowed_reason = (
                    code == "wide_spread"
                    and isinstance(reason, str)
                    and _QUALIFICATION_REASONS[0].fullmatch(reason) is not None
                ) or (code == "stale_quote" and _stale_quote_reason(reason, request))
                if (
                    not allowed_reason
                    or rejection.get("actionable", False) is not False
                ):
                    fail(
                        "unexpected_universe_rejection",
                        "Only a recorded, nonactionable spread or threshold-consistent stale-quote rejection is accepted for a frozen symbol.",
                        index,
                        symbol,
                    )
                result["qualification_rejections"].append(
                    {"measurement": index, **rejection}
                )
            if (
                len(seen) != EXPECTED_MARKETS
                or len(set(seen)) != EXPECTED_MARKETS
                or set(seen) != set(symbols)
            ):
                raise ValueError(
                    "Frozen symbols are missing, duplicated, or replaced in the reported outcomes."
                )
            for key, expected in {
                "requested_markets": len(items),
                "considered_markets": EXPECTED_MARKETS,
                "analyzed_markets": analyzed,
                "failed_markets": failed,
                "blocked_markets": blocked,
                "actionable_markets": actionable,
                "rejected_markets": len(rejected),
                "excluded_by_limit": 0,
            }.items():
                if not _count(report.get(key), expected):
                    raise ValueError(f"Inconsistent original report counter: {key}.")
            expected_status = (
                ("degraded" if analyzed else "failed")
                if failed
                else "complete"
                if items
                else "empty"
            )
            if report.get("status") != expected_status:
                raise ValueError(
                    "Report status does not agree with its per-market outcomes."
                )
            statuses.append(report["status"])
            all_analysis &= analyzed == EXPECTED_MARKETS
            all_qualified &= analyzed == EXPECTED_MARKETS and blocked == 0
            result["measurement_checks"].append(
                {
                    "measurement": index,
                    "original_status": report["status"],
                    "cache_enabled": cached,
                    "frozen_markets": EXPECTED_MARKETS,
                    "analyzed_markets": analyzed,
                    "failed_markets": failed,
                    "blocked_markets": blocked,
                    "universe_rejections": len(rejected),
                    "analysis_coverage_of_frozen_universe_percent": 100
                    * analyzed
                    / EXPECTED_MARKETS,
                    "duration_seconds": report["duration_seconds"],
                }
            )
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            fail("invalid_measurement", str(exc), index)
    expected_exit = (
        2 if any(status in {"failed", "degraded"} for status in statuses) else 0
    )
    if (
        isinstance(cli_exit_code, bool)
        or not isinstance(cli_exit_code, int)
        or cli_exit_code not in {0, 2}
        or cli_exit_code != expected_exit
    ):
        fail(
            "unexpected_cli_exit",
            f"Original CLI exit {cli_exit_code!r} does not match completed report statuses ({expected_exit}).",
        )
    result["technical_pipeline_passed"] = not result["failures"]
    result["complete_analysis_coverage"] = (
        result["technical_pipeline_passed"] and all_analysis
    )
    result["complete_coverage"] = result["technical_pipeline_passed"] and all_qualified
    return result


def _invalid_json_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}.")


def _file_hash(path):
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="artifacts/public-capacity.json")
    parser.add_argument("--db", default="artifacts/capacity.db")
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--check-existing", type=Path)
    parser.add_argument("--cli-exit-code", type=int)
    args = parser.parse_args(argv)
    if not 1 <= args.timeout_seconds <= 1800:
        parser.error("timeout-seconds must be from 1 through 1800.")
    if (args.check_existing is None) != (args.cli_exit_code is None):
        parser.error(
            "--check-existing and its observed --cli-exit-code must be supplied together."
        )
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stdout_path = destination.with_suffix(".stdout.txt")
    stderr_path = destination.with_suffix(".stderr.txt")
    command = [
        sys.executable,
        "-m",
        "signal_bot.launcher",
        "--db",
        args.db,
        "benchmark",
        "--auto-universe",
        "--max-markets",
        str(EXPECTED_MARKETS),
        "--repetitions",
        str(REPETITIONS),
    ]
    payload, invocation_error, exit_code = None, None, args.cli_exit_code
    started = datetime.now(UTC).isoformat()
    try:
        if args.check_existing is not None:
            shutil.copyfile(args.check_existing, stdout_path)
            stderr_path.write_bytes(b"")
        else:
            Path(args.db).parent.mkdir(parents=True, exist_ok=True)
            with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
                completed = subprocess.run(
                    command,
                    stdout=stdout,
                    stderr=stderr,
                    timeout=args.timeout_seconds,
                    check=False,
                )
            exit_code = completed.returncode
        with stdout_path.open("rb") as stream:
            original = stream.read(MAX_OUTPUT_BYTES + 1)
        if len(original) > MAX_OUTPUT_BYTES:
            raise ValueError(
                "Benchmark output exceeds the bounded 32 MiB validation limit; raw output is retained."
            )
        payload = json.loads(original, parse_constant=_invalid_json_constant)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        invocation_error = f"{type(exc).__name__}: {exc}"
    assessment = evaluate_benchmark(payload, cli_exit_code=exit_code)
    if invocation_error:
        assessment["technical_pipeline_passed"] = False
        assessment["failures"].append(
            {"code": "benchmark_invocation_failed", "message": invocation_error}
        )
    artifact = {
        **assessment,
        "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(),
        "command": command if args.check_existing is None else None,
        "source_artifact": str(args.check_existing) if args.check_existing else None,
        "stdout_artifact": str(stdout_path),
        "stderr_artifact": str(stderr_path),
        "original_stdout_sha256": _file_hash(stdout_path)
        if stdout_path.exists()
        else None,
        "benchmark": payload,
    }
    destination.write_text(
        json.dumps(artifact, indent=2, allow_nan=False), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                key: artifact[key]
                for key in (
                    "technical_pipeline_passed",
                    "capacity_accepted",
                    "complete_coverage",
                    "complete_analysis_coverage",
                    "cli_exit_code",
                    "data_rejections",
                    "qualification_rejections",
                    "failures",
                )
            },
            indent=2,
            allow_nan=False,
        )
    )
    return 0 if assessment["technical_pipeline_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
