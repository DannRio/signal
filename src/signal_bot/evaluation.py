"""Dependence-aware, descriptive evaluation of frozen research and paper records.

These statistics do not promote a strategy to live trading. Resampling preserves
observed local dependence; it cannot reconstruct missing observations or new tails.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from hashlib import sha256
from itertools import islice
from typing import Any

import numpy as np

from .research_runtime import research_checkpoint

MAX_OUTCOME_UNITS = 100_000
MAX_CALENDAR_DAYS = 36_600
MAX_BOOTSTRAP_ELEMENTS = 100_000_000
MAX_PAPER_RECORD_BYTES = 256 * 1024 * 1024
MAX_POLICY_COHORTS = 100


def _number(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("Outcome values must be finite numbers.")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Outcome values must be finite numbers.") from exc
    if not math.isfinite(result):
        raise ValueError("Outcome values must be finite numbers.")
    return result


def block_expectancy(
    values: Iterable[float],
    *,
    block_lengths: tuple[int, ...] = (5, 10, 20),
    simulations: int = 2000,
    confidence: float = 0.95,
    minimum_blocks: int = 20,
    seed: int = 42,
    counts: Iterable[int] | None = None,
    unit: str = "chronological_trade",
    scope: str = "provided_outcomes",
) -> dict[str, Any]:
    """Circular moving-block bootstrap, with optional counts for calendar clusters.

    With counts, each value is a cluster's sum of R and its count is the number of
    outcomes. Resampling clusters together preserves simultaneous observations;
    the statistic is sum(R)/sum(count), rather than an unweighted mean of days.
    Block lengths and thresholds must be chosen before inspecting the result.
    """
    supplied = list(islice(iter(values), MAX_OUTCOME_UNITS + 1))
    if len(supplied) > MAX_OUTCOME_UNITS:
        raise ValueError(
            f"Evaluation is limited to {MAX_OUTCOME_UNITS} chronological units per request; use declared aggregation."
        )
    data = np.asarray([_number(v) for v in supplied], dtype=float)
    if (
        isinstance(simulations, bool)
        or not isinstance(simulations, int)
        or not 100 <= simulations <= 10000
    ):
        raise ValueError("simulations must be an integer from 100 through 10000.")
    confidence = _number(confidence)
    if not 0.5 < confidence < 1:
        raise ValueError("confidence must be between .5 and 1.")
    if (
        isinstance(minimum_blocks, bool)
        or not isinstance(minimum_blocks, int)
        or minimum_blocks < 2
    ):
        raise ValueError("minimum_blocks must be an integer of at least two.")
    if not block_lengths or any(
        isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in block_lengths
    ):
        raise ValueError("block_lengths must contain positive integers.")
    if len(set(block_lengths)) != len(block_lengths):
        raise ValueError("block_lengths must be distinct.")
    if len(block_lengths) > 20:
        raise ValueError("At most 20 declared block lengths are supported per request.")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**32:
        raise ValueError("seed must be an integer from zero through 2**32-1.")
    raw_weights = (
        [1] * len(data) if counts is None else list(islice(iter(counts), len(data) + 1))
    )
    if len(raw_weights) != len(data) or any(
        isinstance(n, (bool, np.bool_))
        or not isinstance(n, (int, np.integer))
        or not 0 <= n <= 2**31 - 1
        for n in raw_weights
    ):
        raise ValueError("counts must be nonnegative integers matching the values.")
    weights = np.asarray(raw_weights, dtype=np.int64)
    if np.any((weights == 0) & (data != 0)):
        raise ValueError("An empty cluster cannot contain outcome R.")
    n = len(data)
    total = int(weights.sum())
    try:
        estimate = _number(math.fsum(data.tolist()) / total) if total else None
    except OverflowError as exc:
        raise ValueError(
            "Outcome magnitudes overflow the supported statistics."
        ) from exc
    if (
        n * simulations * sum(length <= n for length in block_lengths)
        > MAX_BOOTSTRAP_ELEMENTS
    ):
        raise ValueError(
            "Requested bootstrap work exceeds the bounded evaluation budget; reduce simulations or use declared aggregation."
        )
    rows = []
    for block_length in block_lengths:
        research_checkpoint()
        available = n >= block_length and total > 0
        disjoint = n // block_length
        # Empty calendar days preserve spacing but contain no independent
        # outcomes. Two winning days separated by years are still two clusters.
        effective = sum(
            bool(weights[index * block_length : (index + 1) * block_length].sum())
            for index in range(disjoint)
        )
        row: dict[str, Any] = {
            "block_length": block_length,
            "available_blocks": effective,
            "calendar_or_sequence_blocks": disjoint,
            "sufficient_blocks": effective >= minimum_blocks,
            "lower_r": None,
            "median_r": None,
            "upper_r": None,
            "probability_nonpositive": None,
            "positive_lower_bound": False,
        }
        if available:
            rng = np.random.default_rng(seed + block_length)
            draws: list[float] = []
            blocks_per_sample = math.ceil(n / block_length)
            # Bound temporary allocation even for long histories.
            batch = max(1, min(64, 100000 // n))
            for offset in range(0, simulations, batch):
                research_checkpoint()
                size = min(batch, simulations - offset)
                starts = rng.integers(0, n, size=(size, blocks_per_sample, 1))
                indices = ((starts + np.arange(block_length)) % n).reshape(size, -1)[
                    :, :n
                ]
                try:
                    with np.errstate(over="raise", invalid="raise", divide="raise"):
                        numerator, denominator = (
                            data[indices].sum(axis=1),
                            weights[indices].sum(axis=1),
                        )
                        draws.extend(
                            (
                                numerator[denominator > 0]
                                / denominator[denominator > 0]
                            ).tolist()
                        )
                except FloatingPointError as exc:
                    raise ValueError(
                        "Outcome magnitudes overflow bootstrap arithmetic."
                    ) from exc
            if draws:
                alpha = (1 - confidence) / 2
                try:
                    with np.errstate(over="raise", invalid="raise"):
                        lower, median, upper = np.quantile(
                            draws, [alpha, 0.5, 1 - alpha]
                        ).tolist()
                except FloatingPointError as exc:
                    raise ValueError(
                        "Outcome magnitudes overflow bootstrap quantiles."
                    ) from exc
                row.update(
                    lower_r=lower,
                    median_r=median,
                    upper_r=upper,
                    probability_nonpositive=float(np.mean(np.asarray(draws) <= 0)),
                    positive_lower_bound=lower > 0,
                    valid_simulations=len(draws),
                )
        rows.append(row)
    sufficient = bool(rows) and all(
        r["sufficient_blocks"] and r["lower_r"] is not None for r in rows
    )
    return {
        "method": "circular_moving_block_bootstrap",
        "scope": scope,
        "unit": unit,
        "observed_units": n,
        "nonempty_units": int(np.count_nonzero(weights)),
        "outcome_count": total,
        "expectancy_r": estimate,
        "confidence": confidence,
        "simulations": simulations,
        "seed": seed,
        "minimum_blocks": minimum_blocks,
        "block_lengths": list(block_lengths),
        "results": rows,
        "status": "INSUFFICIENT_EVIDENCE"
        if not sufficient
        else "POSITIVE_OBSERVED_LOWER_BOUNDS"
        if all(r["positive_lower_bound"] for r in rows)
        else "POSITIVE_EXPECTANCY_NOT_ESTABLISHED",
        "live_ready": False,
        "limitations": [
            "Block sizes and decision thresholds must be declared before inspecting outcomes.",
            "Blocks preserve observed local dependence, not unseen regimes or tail losses.",
            "An interval conditional on observed data is not a guarantee of future returns.",
        ],
    }


def calendar_expectancy(
    outcomes: list[dict[str, Any]],
    *,
    simulations: int = 2000,
    block_days: tuple[int, ...] = (1, 3, 7),
) -> dict[str, Any]:
    """Group contemporaneous entries together, including empty intervening days."""
    by_day: dict[int, list[float]] = defaultdict(list)
    if len(outcomes) > MAX_OUTCOME_UNITS:
        raise ValueError("Too many outcomes for one calendar evaluation.")
    for row in outcomes:
        stamp = datetime.fromisoformat(str(row["entry_time"]).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Outcome entry times must include a timezone.")
        day = stamp.astimezone(UTC).date().toordinal()
        by_day[day].append(_number(row["r_multiple"]))
    if by_day and max(by_day) - min(by_day) + 1 > MAX_CALENDAR_DAYS:
        raise ValueError("Calendar evaluation exceeds the supported date span.")
    days = list(range(min(by_day), max(by_day) + 1)) if by_day else []
    try:
        totals = [math.fsum(by_day.get(day, [])) for day in days]
    except OverflowError as exc:
        raise ValueError("Outcome magnitudes overflow calendar aggregation.") from exc
    return block_expectancy(
        totals,
        counts=[len(by_day.get(day, [])) for day in days],
        block_lengths=block_days,
        simulations=simulations,
        unit="UTC_entry_day",
        scope="closed_paper_positions",
    )


def outcome_groups(outcomes: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in outcomes:
        groups[str(row.get(key) or "unknown")].append(row)
    result = {}
    for label, rows in sorted(groups.items()):
        pnl = [_number(row["net_pnl"]) for row in rows]
        try:
            profits, losses = (
                math.fsum(x for x in pnl if x > 0),
                -math.fsum(x for x in pnl if x < 0),
            )
            total = _number(math.fsum(pnl))
            expectancy = _number(
                math.fsum(_number(row["r_multiple"]) for row in rows) / len(rows)
            )
            factor = (
                _number(profits / losses) if losses else None if profits > 0 else 0.0
            )
        except OverflowError as exc:
            raise ValueError("Outcome magnitudes overflow grouped statistics.") from exc
        result[label] = {
            "trades": len(rows),
            "net_pnl": total,
            "expectancy_r": expectancy,
            "win_rate_percent": 100 * sum(x > 0 for x in pnl) / len(rows),
            "profit_factor": factor,
            "no_losing_outcomes": losses == 0,
        }
    return result


def paper_evaluation(tracker: Any, *, simulations: int = 2000) -> dict[str, Any]:
    """Evaluate actual admitted shared-account positions, without truncating history.

    Closed-position results remain explicitly before funding. Unresolved exposure
    prevents a favorable readiness conclusion, even if observed winners look good.
    """
    if (
        isinstance(simulations, bool)
        or not isinstance(simulations, int)
        or not 100 <= simulations <= 10000
    ):
        raise ValueError("simulations must be an integer from 100 through 10000.")
    with tracker.store._connection() as connection:
        count, size = connection.execute(
            "SELECT COUNT(*),COALESCE(SUM(length(payload_json)),0) FROM paper_positions WHERE account_id=?",
            (tracker.account_id,),
        ).fetchone()
        if count > MAX_OUTCOME_UNITS or size > MAX_PAPER_RECORD_BYTES:
            raise ValueError(
                "Paper history exceeds the bounded evaluation budget; export it for a declared aggregated analysis."
            )
        records = [
            json.loads(row[0])
            for row in connection.execute(
                "SELECT payload_json FROM paper_positions WHERE account_id=? ORDER BY updated_at,position_id",
                (tracker.account_id,),
            )
        ]
    outcomes, missing_risk, excluded, excluded_closed = [], 0, 0, 0
    invalid: list[dict[str, str]] = []
    configurations: dict[str, dict[str, Any]] = {}
    configuration_unknown = 0
    for row in records:
        if row.get("excluded_from_performance", False) or row.get(
            "evaluation_excluded", False
        ):
            excluded += 1
            excluded_closed += row.get("status") == "closed"
            continue
        if row.get("status") != "closed":
            continue
        risk = row.get(
            "initial_risk_amount",
            row.get("initial_reserved_risk", row.get("reserved_risk")),
        )
        try:
            risk = _number(risk)
            if risk <= 0:
                raise ValueError("Original risk must be positive.")
        except ValueError:
            missing_risk += 1
            continue
        try:
            pnl = _number(row["pnl_before_funding"])
            r_multiple = _number(pnl / risk)
            entry = _timestamp(row.get("opened_at", row.get("entry_time")))
            exit_time = _timestamp(
                row.get("exit_at", row.get("closed_at", row.get("exit_time")))
            )
            if exit_time < entry:
                raise ValueError("Exit timestamp precedes the entry.")
            policy = row.get("policy", {})
            if not isinstance(policy, dict):
                raise ValueError("Frozen policy must be an object.")
            version = row.get(
                "exit_policy_version", policy.get("exit_policy", "full_target_v1")
            )
            provenance = row.get("entry_snapshot", {}).get("provenance", {})
            config_hash = provenance.get("config_sha256")
            configuration = {
                "exit_policy_version": version,
                "frozen_policy": policy,
                "strategy_config_sha256": config_hash or "unknown",
            }
            encoded = json.dumps(
                configuration, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            cohort = sha256(encoded.encode()).hexdigest()
            outcome = {
                "position_id": str(row["position_id"]),
                "symbol": row["symbol"],
                "side": row.get("side"),
                "setup_type": row.get("setup_type", "unknown"),
                "entry_regime": row.get("entry_regime", "unknown"),
                "policy_version": version,
                "policy_configuration": cohort,
                "entry_time": entry.isoformat(),
                "exit_time": exit_time.isoformat(),
                "initial_risk_amount": risk,
                "net_pnl": pnl,
                "r_multiple": r_multiple,
                "verified_funding_cashflow": _number(
                    row.get("verified_funding_cashflow", 0)
                ),
            }
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            invalid.append(
                {
                    "position_id": str(row.get("position_id", "unknown")),
                    "reason": str(exc),
                }
            )
            continue
        outcomes.append(outcome)
        configurations[cohort] = configuration
        configuration_unknown += not bool(policy and config_hash)
    outcomes.sort(key=lambda row: (row["entry_time"], row["position_id"]))
    summary = tracker.summary()
    blockers = ["historical_funding_coverage_incomplete"]
    if summary.get("unresolved_positions", 0) or summary.get("overdue_observations", 0):
        blockers.append("unresolved_or_overdue_observations")
    if excluded:
        blockers.append("administratively_excluded_records")
    if missing_risk or invalid:
        blockers.append("invalid_or_missing_outcome_evidence")
    if configuration_unknown:
        blockers.append("unknown_frozen_strategy_or_policy_configuration")
    mixed = len(configurations) > 1
    if mixed:
        blockers.append("mixed_frozen_policy_or_strategy_configurations")
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for outcome in outcomes:
        groups[outcome["policy_configuration"]].append(outcome)
    if len(groups) > MAX_POLICY_COHORTS:
        raise ValueError(
            "Too many frozen configurations for one evaluation; evaluate separately declared experiments."
        )
    work = 0
    for rows in groups.values():
        days = [_timestamp(row["entry_time"]).date().toordinal() for row in rows]
        span = max(days) - min(days) + 1
        work += span * sum(length <= span for length in (1, 3, 7)) * simulations
    if work > MAX_BOOTSTRAP_ELEMENTS:
        raise ValueError(
            "Combined cohort bootstrap work exceeds the bounded evaluation budget; reduce simulations or separate experiments."
        )
    dependence_by_policy = {}
    for cohort, rows in sorted(groups.items()):
        inference = calendar_expectancy(rows, simulations=simulations)
        inference["statistical_status"] = inference["status"]
        inference["readiness_evidence_eligible"] = False
        inference["readiness_blockers"] = blockers
        if inference["status"] == "POSITIVE_OBSERVED_LOWER_BOUNDS":
            inference["status"] = "DESCRIPTIVE_BEFORE_FUNDING"
        dependence_by_policy[cohort] = inference
    if mixed:
        inference = {
            "method": "separate_frozen_configuration_cohorts",
            "scope": "closed_paper_positions",
            "status": "INCOMPARABLE_POLICY_COHORTS",
            "outcome_count": len(outcomes),
            "expectancy_r": None,
            "results": [],
            "live_ready": False,
            "readiness_evidence_eligible": False,
            "readiness_blockers": blockers,
            "limitations": [
                "A pooled confidence interval would combine different experiments; inspect each frozen configuration separately."
            ],
        }
    elif dependence_by_policy:
        inference = next(iter(dependence_by_policy.values()))
    else:
        inference = calendar_expectancy([], simulations=simulations)
        inference.update(
            statistical_status=inference["status"],
            readiness_evidence_eligible=False,
            readiness_blockers=blockers,
        )
    profits = sorted(
        (row["net_pnl"] for row in outcomes if row["net_pnl"] > 0), reverse=True
    )
    try:
        gross_profit = math.fsum(profits)
    except OverflowError as exc:
        raise ValueError(
            "Outcome magnitudes overflow profit concentration statistics."
        ) from exc
    policies = sorted({row["policy_version"] for row in outcomes})
    return {
        "account_id": tracker.account_id,
        "summary": summary,
        "scope": "actual_shared_paper_account_admissions",
        "pnl_basis": "before_funding",
        "closed_outcomes": len(outcomes),
        "missing_initial_risk": missing_risk,
        "records_examined": len(records),
        "excluded_records": excluded,
        "excluded_closed_outcomes": excluded_closed,
        "invalid_outcomes": len(invalid),
        "invalid_outcome_examples": invalid[:100],
        "unresolved_exposure": summary["unresolved_positions"],
        "policies": policies,
        "policy_configurations": configurations,
        "unknown_configured_outcomes": configuration_unknown,
        "mixed_policy_results": mixed,
        "by_symbol": outcome_groups(outcomes, "symbol"),
        "by_side": outcome_groups(outcomes, "side"),
        "by_setup": outcome_groups(outcomes, "setup_type"),
        "by_entry_regime": outcome_groups(outcomes, "entry_regime"),
        "by_policy": outcome_groups(outcomes, "policy_version"),
        "by_policy_configuration": outcome_groups(outcomes, "policy_configuration"),
        "largest_five_winners_share_of_gross_profit": math.fsum(profits[:5])
        / gross_profit
        if gross_profit
        else None,
        "dependence": inference,
        "funding_complete": False,
        "live_ready": False,
        "dependence_by_policy_configuration": dependence_by_policy,
        "readiness_evidence_eligible": False,
        "readiness_blockers": blockers,
        "promotion_status": "EVIDENCE_INCOMPLETE",
        "limitations": [
            "Results exclude unobserved outcomes; unresolved exposure may bias the observed subset.",
            "P&L is before funding; verified individual payments do not prove complete coverage.",
            "Configurations include the full frozen paper policy and strategy fingerprint, not just the exit-policy name.",
            "UTC entry-day blocks preserve contemporaneous entries; long overlapping holdings can remain dependent across declared block boundaries.",
            "Sampled quotes do not establish exchange fills or continuous price paths.",
        ],
    }


def _timestamp(value: Any) -> datetime:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("Outcome timestamps must include a timezone.")
        return stamp.astimezone(UTC)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(
            "Outcome timestamps must be valid timezone-aware ISO timestamps."
        ) from exc
