"""Frozen, exploratory comparisons of a small declared timeframe family.

Calendar boundaries and source candles are shared across every profile and
market. This module runs the existing strategy; it never searches parameters,
selects a winner, or promotes a profile into the scanner.
"""
from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any

import pandas as pd

from .config import RegimeBotConfig
from .evaluation import block_expectancy
from .futures_research import FuturesResearchInputs, parse_futures_inputs
from .models import BacktestResult, to_dict
from .profiles import resolve_profile, timeframe_weights
from .replay import canonical_json
from .research import ResearchService, _EvaluationWindow
from .validation import DataValidationError, timeframe_to_timedelta

PROFILE_COMPARISON_MODE = "timeframe_profile_comparison"
BASELINE_PROFILE = "intraday_15m"
PROFILE_ORDER = (
    BASELINE_PROFILE,
    "intraday_30m",
    "intraday_15m_daily",
    "intraday_15m_weekly",
)
MAX_COMPARISON_STUDIES = 100
_LABELS = ("train", "validation", "test")
_LIMITATIONS = [
    "Comparing multiple profiles on the same test period is exploratory. These results cannot select an independently confirmed winner.",
    "Frozen declarations do not prove that the researcher never inspected a period or tried other strategies. Confirmation needs a new, uninspected period and a separately frozen plan.",
    "The same 96-bar holding rule lasts 24 hours at 15m and 48 hours at 30m. Bar-based indicators, entry timing and stop management also change with the execution timeframe; this is not an isolated context-filter experiment.",
    "Adding a higher context also changes normalized timeframe voting weights and the highest-context veto. The shared aggregation rules are unchanged, but their inputs differ.",
    "Every split starts flat with separate capital and closes remaining positions at its end. Split results and individual-market returns must not be summed as a shared portfolio.",
    "OHLC next-open simulation does not establish executable fills, order-book capacity, margin or liquidation behavior.",
    "Funding and contract-lot constraints are accounted for only when complete supplied futures evidence is accepted. Missing evidence is not assumed to be zero funding.",
    "A fixed or currently available watchlist does not establish a historical point-in-time universe or remove survivorship bias.",
    "Per-profile confidence intervals are descriptive and not adjusted into a family-wide winner-selection test. No profile is automatically selected or promoted.",
]


def _timestamp(value: Any, label: str) -> pd.Timestamp:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO timestamp with an explicit UTC offset.")
    try:
        timestamp = pd.Timestamp(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{label} must be a valid ISO timestamp.") from exc
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError(f"{label} must include an explicit UTC offset.")
    return timestamp.tz_convert("UTC")


def _latest_grid_close(cutoff: pd.Timestamp, timeframe: str) -> pd.Timestamp:
    duration = timeframe_to_timedelta(timeframe)
    origin = pd.Timestamp("1970-01-05T00:00:00Z") if timeframe.endswith("w") else pd.Timestamp(0, tz="UTC")
    return origin + ((cutoff - origin) // duration) * duration


def comparison_plan(spec: Mapping[str, Any], config: RegimeBotConfig) -> dict[str, Any]:
    """Validate the experiment before reading its datasets or producing results."""
    if spec.get("comparison_purpose") != "exploratory":
        raise ValueError("Profile comparisons require comparison_purpose='exploratory'; they cannot certify a winner.")
    if any(key in spec for key in ("execution_timeframe", "window_bars")):
        raise ValueError("Profile comparisons use named profiles and calendar boundaries, not execution_timeframe or window_bars overrides.")
    baseline = spec.get("baseline_profile", BASELINE_PROFILE)
    if baseline != BASELINE_PROFILE:
        raise ValueError("The frozen comparison baseline must be intraday_15m.")
    selected = spec.get("profiles")
    if (not isinstance(selected, list) or not 2 <= len(selected) <= len(PROFILE_ORDER)
            or any(not isinstance(value, str) or value not in PROFILE_ORDER for value in selected)
            or len(set(selected)) != len(selected) or baseline not in selected):
        raise ValueError("Choose two to four unique supported profiles including intraday_15m.")
    if config.risk.max_holding_bars != 96:
        raise ValueError("Controlled timeframe comparisons preserve the 96-bar holding limit; freeze the existing strategy rules.")
    profiles = []
    for profile_id in PROFILE_ORDER:
        if profile_id in selected:
            profile = resolve_profile(profile_id)
            profiles.append({
                **profile,
                "timeframe_weights": timeframe_weights(profile["timeframes"]),
                "highest_context_timeframe": profile["context_timeframes"][-1],
                "holding_limit_bars": config.risk.max_holding_bars,
                "holding_limit_hours": config.risk.max_holding_bars * timeframe_to_timedelta(profile["execution_timeframe"]).total_seconds() / 3600,
            })
    required = sorted({timeframe for profile in profiles for timeframe in profile["timeframes"]}, key=timeframe_to_timedelta)
    calendar = spec.get("calendar")
    if not isinstance(calendar, dict) or set(calendar) != set(_LABELS):
        raise ValueError("calendar must declare exactly train, validation and test windows.")
    normalized = {}
    previous_end = None
    executions = {profile["execution_timeframe"] for profile in profiles}
    for label in _LABELS:
        section = calendar[label]
        if not isinstance(section, dict) or set(section) != {"start", "end"}:
            raise ValueError(f"calendar.{label} must contain exactly start and end.")
        start, end = (_timestamp(section[key], f"calendar.{label}.{key}") for key in ("start", "end"))
        if end <= start or previous_end is not None and start != previous_end:
            raise ValueError("Calendar windows must be increasing, contiguous, non-overlapping train/validation/test intervals.")
        for execution in executions:
            duration = timeframe_to_timedelta(execution)
            if any(_latest_grid_close(boundary, execution) != boundary for boundary in (start, end)):
                raise ValueError("All calendar boundaries must align to every selected execution timeframe.")
            if end - start < 2 * duration:
                raise ValueError("Every calendar window needs at least two execution candles for every profile; statistical gates still require adequate trades.")
        normalized[label] = {"start": start.isoformat(), "end": end.isoformat()}
        previous_end = end
    prior = spec.get("prior_trials", {"count": None, "notes": ""})
    if not isinstance(prior, dict) or set(prior) - {"count", "notes"}:
        raise ValueError("prior_trials must contain only count and notes.")
    count, notes = prior.get("count"), prior.get("notes", "")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 1_000_000):
        raise ValueError("prior_trials.count must be null (unknown) or an integer from 0 to 1000000.")
    if not isinstance(notes, str) or len(notes) > 4000:
        raise ValueError("prior_trials.notes must be text of at most 4000 characters.")
    return {
        "baseline_profile": baseline,
        "profiles": profiles,
        "required_timeframes": required,
        "calendar": normalized,
        "calendar_interval": "inclusive_start_exclusive_end",
        "comparison_purpose": "exploratory",
        "prior_trials": {"count": count, "notes": notes},
        "selection_control": {
            "prior_inspection": spec.get("prior_inspection", "unknown"),
            "independent_unseen_test_verified": False,
            "test_used_for_multiple_profiles": True,
            "future_confirmation_required": True,
            "winner_selection_permitted": False,
        },
        "strategy_sha256": hashlib.sha256(canonical_json(asdict(config)).encode()).hexdigest(),
        "rules_changed_between_profiles": False,
        "minimum_closed_prehistory_bars": config.minimum_bars,
        "split_policy": "same_calendar_dates_separate_flat_accounts_no_pre_window_trades",
        "cost_stress_multipliers": [1.0, 1.5, 2.0, 3.0],
    }


def calendar_windows(
    frames: Mapping[str, pd.DataFrame], profile: Mapping[str, Any], calendar: Mapping[str, Any],
) -> list[_EvaluationWindow]:
    """Pass only bars already closed by each common split's terminal cutoff."""
    windows = []
    execution = profile["execution_timeframe"]
    for label in _LABELS:
        start, end = (pd.Timestamp(calendar[label][key]) for key in ("start", "end"))
        selected = {
            timeframe: frames[timeframe].loc[
                frames[timeframe]["timestamp"] + timeframe_to_timedelta(timeframe) <= end
            ].reset_index(drop=True)
            for timeframe in profile["timeframes"]
        }
        bars = int(((selected[execution]["timestamp"] >= start) & (selected[execution]["timestamp"] < end)).sum())
        windows.append(_EvaluationWindow(label, start, end, bars, selected))
    return windows


def validate_comparison_asset(
    frames: Mapping[str, pd.DataFrame], *, symbol: str, plan: Mapping[str, Any],
    config: RegimeBotConfig, futures_inputs: FuturesResearchInputs | None,
) -> dict[str, Any]:
    """Reject the entire experiment when any required market/profile is short.

    Input frames have already passed strict duplicate/gap/alignment validation.
    This adds coverage against fixed dates instead of each file's own last row.
    """
    required = set(plan["required_timeframes"])
    if set(frames) != required:
        raise DataValidationError(
            f"{symbol} comparison datasets must match all selected timeframes; missing={sorted(required - set(frames))}, extra={sorted(set(frames) - required)}. No market or profile is omitted.",
            code="comparison_timeframes",
        )
    start = pd.Timestamp(plan["calendar"]["train"]["start"])
    end = pd.Timestamp(plan["calendar"]["test"]["end"])
    coverage = {}
    for timeframe in plan["required_timeframes"]:
        frame = frames[timeframe]
        closes = frame["timestamp"] + timeframe_to_timedelta(timeframe)
        warmup = int((closes <= start).sum())
        if warmup < config.minimum_bars:
            raise DataValidationError(
                f"{symbol} {timeframe} has {warmup} closed prehistory candles before common train start {start.isoformat()}; all profiles require at least {config.minimum_bars}. Supply earlier history; dates and profiles are not shifted.",
                code="insufficient_comparison_prehistory",
            )
        expected_close = _latest_grid_close(end, timeframe)
        if closes.iloc[-1] < expected_close:
            raise DataValidationError(
                f"{symbol} {timeframe} history ends at {closes.iloc[-1].isoformat()}, before the required common-calendar close {expected_close.isoformat()}. No shorter comparison is substituted.",
                code="incomplete_comparison_calendar",
            )
        coverage[timeframe] = {
            "closed_prehistory_bars": warmup,
            "first_open": frame["timestamp"].iloc[0].isoformat(),
            "latest_required_close": expected_close.isoformat(),
            "excluded_after_test_end": int((closes > end).sum()),
        }
    # Funding must support the same supplied executions. In particular a
    # settlement inside a 30m candle is not silently assigned an invented fill.
    if futures_inputs is not None:
        for execution in sorted({profile["execution_timeframe"] for profile in plan["profiles"]}, key=timeframe_to_timedelta):
            frame = frames[execution]
            selected = frame.loc[frame["timestamp"] + timeframe_to_timedelta(execution) <= end]
            futures_inputs.funding.events_for_window(
                selected["timestamp"].iloc[0].to_pydatetime(), end.to_pydatetime(),
                [value.to_pydatetime() for value in selected["timestamp"]],
            )
    return {"status": "passed", "same_calendar_coverage": True,
            "minimum_closed_prehistory_bars": config.minimum_bars, "timeframes": coverage}


def _heldout(result: BacktestResult) -> dict[str, Any]:
    return {
        "trades": result.trades,
        "profit_factor": result.profit_factor,
        "profit_factor_status": "finite" if result.profit_factor is not None else "unbounded_no_losses" if result.wins else "undefined_no_wins",
        "net_pnl": result.net_pnl,
        "total_return_percent": result.total_return_percent,
        "average_r_multiple": result.average_r,
        "expectancy_r": result.expectancy_r,
        "max_drawdown_percent": result.max_drawdown_percent,
        "fees_paid": sum(trade.fees for trade in result.trades_detail),
        "funding_pnl": result.funding_pnl,
    }


def _exploratory_gate(gate: Mapping[str, Any], plan: Mapping[str, Any]) -> dict[str, Any]:
    """Do not turn conditional single-strategy screening into winner evidence."""
    return {
        **gate,
        "raw_screening_status": gate["status"],
        "status": "EXPLORATORY_SCREEN_ONLY" if gate["status"].startswith("PASS") else gate["status"],
        "screening_scope": "exploratory_multiple_profile_comparison",
        "readiness_passed": False,
        "live_ready": False,
        "selection_control": plan["selection_control"],
        "important": "These are conditional numerical screening checks on an exploratory test comparison. They do not adjust for multiple trials, verify an unseen test, select a winner, or authorize promotion. A new uninspected confirmation period is required.",
    }


def compare_asset(
    *, symbol: str, frames: Mapping[str, pd.DataFrame], futures_inputs: Any,
    manifest: Mapping[str, Any], research: ResearchService,
    assert_owned: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run each frozen profile through the actual historical strategy engine."""
    plan = manifest["comparison"]
    futures = parse_futures_inputs(futures_inputs)
    coverage = validate_comparison_asset(frames, symbol=symbol, plan=plan, config=research.config, futures_inputs=futures)
    results = {}
    for profile in plan["profiles"]:
        if assert_owned is not None:
            assert_owned()
        windows = calendar_windows(frames, profile, plan["calendar"])
        options = {**manifest["options"], "symbol": symbol,
                   "execution_timeframe": profile["execution_timeframe"], "futures_inputs": futures}
        base = research.backtest(frames=windows[-1].frames, evaluation_start=windows[0].start, **options)
        oos, raw_results = research._evaluate_windows(windows, **options)
        test = raw_results["test"]
        stress = research.cost_stress(
            frames=windows[-1].frames, evaluation_start=windows[-1].start,
            evidence_scope="test", multipliers=tuple(plan["cost_stress_multipliers"]), **options,
        )
        monte = research.monte_carlo(
            test, starting_equity=options["starting_equity"], risk_percent=options["risk_percent"],
            simulations=manifest["monte_carlo_simulations"], evidence_scope="test", seed=manifest["seed"],
        )
        dependence = block_expectancy(
            [trade.r_multiple for trade in test.trades_detail],
            simulations=manifest["monte_carlo_simulations"], seed=manifest["seed"],
            scope="untouched_test_if_not_used_for_selection",
        )
        gate = _exploratory_gate(research.validation_gate(
            base_result=base, oos=oos, cost_stress=stress, monte_carlo=monte, dependence=dependence,
        ), plan)
        # Retain the existing gate's explicit conditional method name and
        # disclose that comparison cannot establish that condition in practice.
        dependence["selection_condition_verified"] = False
        dependence["interpretation"] = "Descriptive within-profile interval; not independent winner-selection evidence or a family-wide confidence guarantee."
        results[profile["id"]] = {
            "profile": profile,
            "heldout": _heldout(test),
            "costs": {
                "fee_bps": research.config.risk.fee_bps,
                "slippage_bps": research.config.risk.slippage_bps,
                "charged_on_each_fill": True,
                "funding_accounted": test.simulation_metadata.get("funding_modeled", False),
                "contract_rules_accounted": test.simulation_metadata.get("contract_rounding_modeled", False),
                "funding_assumed_zero": False,
            },
            "gate": gate,
            "validation": {
                "base": research.diagnostics(base), "oos": oos, "cost_stress": stress,
                "monte_carlo": monte, "dependence": dependence, "gate": gate,
                "heldout_trades": [to_dict(trade) for trade in test.trades_detail],
            },
            "provenance": {
                "strategy_sha256": plan["strategy_sha256"],
                "calendar": plan["calendar"],
                "input_sha256": manifest["assets"][symbol]["sha256"],
                "profile": profile,
                "prehistory_policy": "all_supplied_prior_closed_candles_indicators_only_no_earlier_trades",
                "boundary_policy": "first_signal_bar_opens_in_window_next_open_entry_terminal_candle_close",
            },
        }
    return {"coverage": coverage, "profiles": results}


def comparison_report(manifest: Mapping[str, Any], assets: Mapping[str, Any]) -> dict[str, Any]:
    plan = manifest["comparison"]
    rows = []
    metrics = ("trades", "profit_factor", "net_pnl", "total_return_percent", "average_r_multiple", "max_drawdown_percent")
    for symbol in sorted(assets):
        baseline = assets[symbol]["profiles"][plan["baseline_profile"]]["heldout"]
        for profile in plan["profiles"]:
            result = assets[symbol]["profiles"][profile["id"]]
            deltas = {}
            for metric in metrics:
                current, reference = result["heldout"][metric], baseline[metric]
                deltas[metric] = current - reference if all(
                    isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                    for value in (current, reference)
                ) else None
            rows.append({
                "profile_id": profile["id"], "symbol": symbol,
                "is_baseline": profile["id"] == plan["baseline_profile"],
                "heldout": result["heldout"], "costs": result["costs"], "gate": result["gate"],
                "baseline_delta": deltas, "holding_limit_hours": profile["holding_limit_hours"],
            })
    return {
        "mode": PROFILE_COMPARISON_MODE,
        "scope": "exploratory_same_calendar_fixed_market_profile_comparison",
        "baseline_profile": plan["baseline_profile"], "profiles": plan["profiles"],
        "calendar": plan["calendar"], "calendar_interval": plan["calendar_interval"],
        "comparison_purpose": "exploratory", "exploratory": True, "multiple_trials": True,
        "declared_profile_trials": len(plan["profiles"]), "asset_profile_studies": len(rows),
        "prior_trials": plan["prior_trials"], "selection_control": plan["selection_control"],
        "winner_selected": False, "automatic_promotion": False, "readiness_passed": False, "live_ready": False,
        "shared_portfolio_simulated": False, "point_in_time_universe_verified": False,
        "prior_inspection": manifest["prior_inspection"], "comparisons": rows, "assets": assets,
        "delta_convention": "profile_minus_baseline; returns and drawdown are percentage-point differences; non-finite or undefined profit-factor differences are null",
        "limitations": list(_LIMITATIONS),
    }
