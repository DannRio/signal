"""Explicit timeframe selections and metadata derived from the active rules.

A profile selects candles, not different trading thresholds. Experimental
selections need their own evidence; their labels never imply a profitable edge.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .config import RegimeBotConfig
from .validation import normalize_timeframe, timeframe_to_timedelta


@dataclass(frozen=True)
class _Profile:
    id: str
    label: str
    execution: str
    contexts: tuple[str, ...]
    experimental: bool = True


_PROFILES = (
    _Profile("intraday_15m", "15m intraday baseline", "15m", ("1h", "4h"), False),
    _Profile("intraday_30m", "30m intraday", "30m", ("1h", "4h")),
    _Profile("intraday_15m_daily", "15m with daily context", "15m", ("1h", "4h", "1d")),
    _Profile("intraday_15m_weekly", "15m with weekly context", "15m", ("1h", "4h", "1w")),
)
_BY_ID = {profile.id: profile for profile in _PROFILES}
DEFAULT_PROFILE_ID = "intraday_15m"


def normalize_timeframes(values: str | Iterable[str]) -> tuple[str, ...]:
    """Keep every distinct selection; reject duplicate/equivalent durations."""
    if isinstance(values, str):
        if not values.strip():
            return ()
        raw_values = values.split(",")
    else:
        try:
            raw_values = list(values)
        except TypeError as exc:
            raise ValueError("Timeframes must be a comma-separated string or a sequence.") from exc
    normalized: list[str] = []
    durations: set[int] = set()
    for raw in raw_values:
        value = normalize_timeframe(raw)
        duration = timeframe_to_timedelta(value).value
        if duration in durations:
            raise ValueError(f"Duplicate or equivalent timeframe selection: {raw!r}.")
        normalized.append(value)
        durations.add(duration)
    return tuple(normalized)


def _selection(execution_timeframe: str, context_timeframes: str | Iterable[str]) -> tuple[str, tuple[str, ...]]:
    execution = normalize_timeframe(execution_timeframe)
    contexts = normalize_timeframes(context_timeframes)
    execution_duration = timeframe_to_timedelta(execution)
    for context in contexts:
        if timeframe_to_timedelta(context) <= execution_duration:
            raise ValueError(
                "Context timeframes must be strictly higher than the execution timeframe; "
                f"{context!r} is not higher than {execution!r}."
            )
    return execution, tuple(sorted(contexts, key=timeframe_to_timedelta))


def resolve_profile(
    profile_id: str | None = None,
    execution_timeframe: str | None = None,
    context_timeframes: str | Iterable[str] | None = None,
) -> dict[str, Any]:
    """Resolve omissions while refusing contradictions with a named profile.

    Omitted selection fields choose the existing baseline. Explicit timeframe
    inputs without a profile are custom, including an explicit empty context
    list. Callers must preserve omitted fields as ``None`` until this boundary.
    """
    if profile_id is None:
        identity = DEFAULT_PROFILE_ID if execution_timeframe is None and context_timeframes is None else "custom"
    elif not isinstance(profile_id, str) or not profile_id.strip():
        raise ValueError("profile_id must be a nonempty profile identifier.")
    else:
        identity = profile_id.strip().lower()
    if identity not in _BY_ID and identity != "custom":
        raise ValueError(f"Unknown timeframe profile {profile_id!r}; choose a catalog profile or 'custom'.")

    definition = _BY_ID.get(identity)
    default_execution = definition.execution if definition else "15m"
    default_contexts = definition.contexts if definition else ("1h", "4h")
    execution, contexts = _selection(
        execution_timeframe if execution_timeframe is not None else default_execution,
        context_timeframes if context_timeframes is not None else default_contexts,
    )
    if definition is not None and (execution != definition.execution or contexts != definition.contexts):
        raise ValueError(
            f"Timeframe profile {identity!r} requires execution {definition.execution!r} "
            f"and contexts {','.join(definition.contexts)!r}; explicit timeframes conflict. "
            "Choose profile 'custom' to use a different selection."
        )
    return {
        "id": identity,
        "label": definition.label if definition else "Custom timeframes",
        "experimental": definition.experimental if definition else True,
        "execution_timeframe": execution,
        "context_timeframes": list(contexts),
        "timeframes": [execution, *contexts],
    }


def timeframe_weights(timeframes: Iterable[str]) -> dict[str, float]:
    """Share the unchanged rank weights between the engine and its preview."""
    ordered = sorted(normalize_timeframes(timeframes), key=timeframe_to_timedelta)
    if not ordered:
        raise ValueError("At least one timeframe is required.")
    denominator = len(ordered) * (len(ordered) + 1) / 2
    return {timeframe: rank / denominator for rank, timeframe in enumerate(ordered, start=1)}


def timeframe_plan(
    execution_timeframe: str,
    context_timeframes: str | Iterable[str],
    config: RegimeBotConfig,
) -> dict[str, Any]:
    """Describe the actual active configuration, including history costs."""
    config.validate()
    execution, contexts = _selection(execution_timeframe, context_timeframes)
    weights = timeframe_weights((execution, *contexts))
    frames = []
    warnings = []
    for timeframe, weight in weights.items():
        seconds = int(timeframe_to_timedelta(timeframe).total_seconds())
        history_seconds = seconds * config.minimum_bars
        frames.append({
            "timeframe": timeframe, "role": "execution" if timeframe == execution else "context",
            "weight": weight, "candle_seconds": seconds, "minimum_bars": config.minimum_bars,
            "minimum_history_seconds": history_seconds, "minimum_history_days": history_seconds / 86400,
        })
        if seconds >= 7 * 86400:
            warnings.append(
                f"{timeframe} requires {config.minimum_bars} closed candles "
                f"(about {history_seconds / (86400 * 365.25):.1f} years) for every market. "
                "Markets with shorter contract history cannot satisfy this profile; required contexts are not dropped."
            )
        elif seconds >= 86400:
            warnings.append(
                f"{timeframe} requires {config.minimum_bars} closed candles "
                f"({history_seconds / 86400:g} days) for every market; its unfinished candle is excluded."
            )
    if (execution, contexts) != ("15m", ("1h", "4h")):
        warnings.append(
            "Changing the timeframe selection changes the normalized weights and may change the highest-context veto. "
            "Validate this selection separately from the 15m baseline."
        )
    if execution != "15m":
        warnings.append(
            f"The maximum holding rule remains {config.risk.max_holding_bars} execution candles; "
            "changing the execution timeframe changes its elapsed duration."
        )
    warnings.append("Every requested timeframe must have valid closed candles and complete indicator warm-up.")
    holding_seconds = int(timeframe_to_timedelta(execution).total_seconds()) * config.risk.max_holding_bars
    highest = next(reversed(weights))
    threshold = config.signals.range_score_band
    return {
        "execution_timeframe": execution,
        "context_timeframes": list(contexts),
        "timeframes": frames,
        "highest_timeframe": highest,
        "highest_timeframe_veto": {
            "enabled": bool(contexts), "execution_timeframe": execution,
            "context_timeframe": highest, "score_threshold": threshold,
            "description": (
                f"Opposite execution and highest-context scores block entry when both absolute scores exceed {threshold:g}. "
                "The highest-context score also cannot oppose the aggregate trade direction; "
                "the execution score cannot strongly oppose that direction."
                if contexts else "No separate context timeframe is selected; the execution frame is the only vote."
            ),
        },
        "holding": {
            "maximum_bars": config.risk.max_holding_bars, "timeframe": execution,
            "maximum_seconds": holding_seconds, "maximum_hours": holding_seconds / 3600,
            "maximum_days": holding_seconds / 86400,
        },
        "minimum_consensus": config.signals.minimum_consensus,
        "score_note": "Alignment and confidence are rule-based scores, not calibrated probabilities of profit.",
        "warnings": warnings,
    }


def profile_catalog(config: RegimeBotConfig) -> list[dict[str, Any]]:
    result = []
    for definition in _PROFILES:
        resolved = resolve_profile(definition.id)
        result.append({**resolved, "plan": timeframe_plan(
            resolved["execution_timeframe"], resolved["context_timeframes"], config,
        )})
    return result
