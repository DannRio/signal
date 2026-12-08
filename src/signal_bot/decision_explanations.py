"""Read-only explanations of recorded decisions, never a new qualification.

No prices are fetched and no signal is changed here. The original engine
reasons remain the authority for gates which did not record individual checks.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from .config import RegimeBotConfig
from .profiles import normalize_timeframes, timeframe_weights


def strategy_definition(config: RegimeBotConfig) -> dict[str, Any]:
    """Describe configured rules without implying evidence of a trading edge."""
    config.validate()
    i, s, r = config.indicators, config.signals, config.risk
    return {
        "id": "regime_breakout_pullback_v1",
        "label": "Directional regime with breakout or pullback entry",
        "configuration": asdict(config),
        "rule_alignment_is_probability": False,
        "execution_enabled": False,
        "indicators": [
            f"EMA {i.ema_fast}/{i.ema_mid}/{i.ema_slow}; middle/slow EMA slopes over {i.slope_lookback} bars",
            f"ADX {i.adx_period}, RSI {i.rsi_period}, ATR {i.atr_period}",
            f"MACD {i.macd_fast}/{i.macd_slow}/{i.macd_signal}",
            f"Prior {i.donchian_period}-bar Donchian range; {i.volume_period}-bar relative volume",
        ],
        "aggregation": "Timeframes sorted by duration receive weights 1 through N, normalized to sum to one.",
        "minimum_consensus": s.minimum_consensus,
        "setups": [
            {"id": "breakout", "label": "Directional breakout", "description": (
                f"A close crosses the prior {i.donchian_period}-bar high/low in the regime direction, "
                f"with relative volume at least {s.minimum_volume_ratio:g} and body at most "
                f"{s.maximum_breakout_body_atr:g} ATR. Checked before the pullback setup."
            )},
            {"id": "pullback", "label": "Trend pullback reclaim or rejection", "description": (
                f"Ordered EMAs, a test of the fast EMA with {s.pullback_touch_atr:g} ATR tolerance, depth within "
                f"{s.pullback_depth_atr:g} ATR beyond the middle EMA, and a directional close reclaiming "
                f"the fast EMA and previous candle extreme. RSI {s.pullback_long_rsi_min:g}–"
                f"{s.pullback_long_rsi_max:g} for longs, {s.pullback_short_rsi_min:g}–"
                f"{s.pullback_short_rsi_max:g} for shorts. The breakout volume/body filters do not apply to this setup."
            )},
        ],
        "risk": {
            "default_risk_percent": r.risk_percent,
            "maximum_risk_percent": r.maximum_risk_percent,
            "maximum_holding_bars": r.max_holding_bars,
            "fee_bps_per_side": r.fee_bps,
            "slippage_bps_per_side": r.slippage_bps,
            "description": "ATR/structure stop, equity and notional limits, three R targets and scale-out management. Scanner qualification also checks executable quotes and contract rounding.",
        },
        "limits": [
            "A functioning signal system does not establish positive expectancy.",
            "Live Signal is candle analysis; Market Scanner adds venue, quote and contract qualification.",
            "Scanner risk estimates do not model order-book depth, actual fills, funding, liquidation or combined portfolio exposure.",
        ],
    }


def explain_decision(
    signal: dict[str, Any] | None,
    config: RegimeBotConfig | None,
    expected_timeframes: list[str] | tuple[str, ...] | None = None,
    qualification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize recorded outcomes without reconstructing unrecorded checks."""
    source = signal or {}
    observed = qualification or {}
    reasons = list(source.get("reasons") or [])
    warnings = list(source.get("warnings") or [])
    blocks = list(observed.get("blocked_reasons") or [])
    states = list(source.get("timeframe_states") or [])
    labels = (("data", "Candle data"), ("regime", "Market regime"),
              ("alignment", "Timeframe agreement"), ("setup", "Entry setup"),
              ("risk", "Risk plan"), ("execution", "Quote and contract qualification"))
    stages = {identity: {"id": identity, "label": label, "status": "not_evaluated",
                         "detail": "No completed check is recorded for this stage."}
              for identity, label in labels}

    def stage(identity: str, status: str, detail: str) -> None:
        stages[identity].update(status=status, detail=detail)

    action = source.get("action", "no_trade")
    outcome = action if action in {"watch_long", "watch_short", "no_trade"} else "signal_only"
    directional = action in {"long", "short", "watch_long", "watch_short"}
    expected = normalize_timeframes(expected_timeframes) if expected_timeframes else ()
    present = {row["timeframe"] for row in states}
    complete = bool(states) and (not expected or set(expected) == present)
    if signal is None or observed.get("status") == "failed":
        outcome = "failed"
        stage("data", "failed", str(observed.get("error") or "No analyzed candle decision was recorded."))
    elif not complete:
        if directional:
            outcome = "blocked"
        stage("data", "blocked", "Requested timeframe states or complete indicator features are unavailable. " + " ".join(warnings))
    else:
        stage("data", "passed", "All requested timeframe states were produced at evaluation time. Original data diagnostics remain part of the recorded scan.")
        regime = str(source.get("regime", "unknown"))
        stable = regime in {"bullish", "strong_bullish", "bearish", "strong_bearish"}
        stage("regime", "passed" if stable else "blocked", f"Recorded aggregate regime: {regime}; score {source.get('score')}.")
        conflict = [reason for reason in reasons if "not sufficiently aligned" in reason]
        if conflict:
            stage("alignment", "blocked", " ".join(conflict))
        elif directional:
            threshold = f" Required consensus: {config.signals.minimum_consensus:.0%}." if config else " Recorded configuration is unavailable."
            stage("alignment", "passed", f"Recorded directional consensus: {float(source.get('consensus', 0)):.1%}.{threshold} Execution/highest-context vetoes allowed the recorded direction.")
        if directional:
            setup = source.get("setup_type", "none")
            if setup in {"breakout", "pullback"}:
                stage("setup", "passed", f"Recorded {setup} setup was confirmed. Individual candle-condition results were not separately recorded.")
            else:
                stage("setup", "waiting", "Directional regime found; a breakout or pullback trigger was not confirmed.")
            risk_blocks = [warning for warning in warnings if warning.startswith(("Entry blocked:", "Entry plan rejected:"))]
            if risk_blocks:
                stage("risk", "blocked", " ".join(risk_blocks))
            elif source.get("entry_plan"):
                stage("risk", "passed", "An ATR/structure entry, stop, targets and position-size plan was recorded. Venue rounding and executable quotes are separate checks.")
            elif setup == "none":
                stage("risk", "not_evaluated", "Position sizing waits for a confirmed entry setup.")
            elif action in {"long", "short"}:
                outcome = "blocked"
                stage("risk", "blocked", "A confirmed action was recorded without its required entry plan.")

    if outcome == "failed":
        stage("execution", "failed" if signal is not None else "not_evaluated",
              "The scan did not complete successfully; no actionable qualification is available.")
    elif qualification is None:
        stage("execution", "not_checked", "This response contains candle analysis only. Run Market Scanner for quote age, spread, entry-zone and contract-size checks.")
    elif not complete:
        stage("execution", "blocked", "Required candle-state evidence is incomplete; an actionable flag cannot establish that all checks passed.")
    elif blocks or observed.get("status") == "blocked":
        if outcome != "failed":
            outcome = "blocked"
        stage("execution", "blocked", " ".join(blocks) or "The recorded scanner qualification blocked this candidate.")
    elif (complete and observed.get("status") == "analyzed" and action in {"long", "short"}
          and observed.get("actionable") is True and source.get("entry_plan")
          and observed.get("contract_plan") and observed.get("valid_until")):
        outcome = "actionable"
        stage("execution", "passed", "Quote and contract qualification passed at the recorded observation time. This does not revalidate the quote now.")
    elif action in {"long", "short"}:
        outcome = "blocked"
        stage("execution", "not_checked", "A candle signal exists, but complete actionable quote/contract qualification was not recorded.")
    elif outcome != "failed":
        stage("execution", "not_evaluated", "There is no confirmed entry plan to qualify for execution.")

    weights = timeframe_weights(expected or tuple(row["timeframe"] for row in states)) if states and config else {}
    highest = next(reversed(weights), None)
    score = float(source.get("score") or 0)
    rows = []
    for row in states:
        name, value = row["timeframe"], float(row["score"])
        weight = weights.get(name)
        rows.append({
            "timeframe": name, "weight": weight, "score": value,
            "weighted_score": None if weight is None else round(weight * value, 6),
            "rule_alignment": row.get("confidence"), "regime": row.get("regime"),
            "adx": row.get("adx"), "rsi": row.get("rsi"), "volume_ratio": row.get("volume_ratio"),
            "atr": row.get("atr"), "candle_time": row.get("candle_time"),
            "highest_context": name == highest and name != source.get("execution_timeframe"),
            "agrees_with_direction": value * score > 0 if score else None,
        })
    summaries = {
        "actionable": "All required scanner checks passed when this decision was recorded; its validity window still applies.",
        "signal_only": "A directional candle setup and risk plan exist; executable market qualification has not been performed here.",
        "blocked": "The candidate did not pass all required scanner checks. Review the recorded blocking reasons.",
        "watch_long": "Bullish context is present, but the entry trigger or risk plan is not confirmed.",
        "watch_short": "Bearish context is present, but the entry trigger or risk plan is not confirmed.",
        "no_trade": "The recorded candle decision does not permit an entry.",
        "failed": "Data retrieval or evaluation did not complete successfully.",
    }
    limits = [
        "These are recorded checks, not a new scan or an order recommendation.",
        "Rule-alignment scores are not probabilities of profit.",
        "Funding, liquidation, order-book depth and combined portfolio exposure are outside scanner qualification.",
    ]
    if config is None:
        limits.append("The original configuration is unavailable; current thresholds and weights have not been substituted.")
    return {"schema_version": 1, "outcome": outcome, "summary": summaries[outcome],
            "recorded_checks": True, "rule_alignment_is_probability": False,
            "stages": list(stages.values()), "timeframes": rows,
            "reasons": reasons + blocks, "warnings": warnings, "limits": limits,
            "valid_until": observed.get("valid_until")}


def explain_scan_report(report: dict[str, Any]) -> dict[str, Any]:
    """Decorate a copy using the scan's configuration, not today's defaults."""
    result = dict(report)
    provenance = report.get("provenance") or {}
    recorded = provenance.get("engine_config")
    config = RegimeBotConfig.from_dict(recorded) if isinstance(recorded, dict) else None
    profile = provenance.get("timeframe_profile")
    expected = (profile or {}).get("profile", {}).get("timeframes")
    if profile:
        result["timeframe_profile"] = profile
    result["items"] = [
        {**item, "decision_explanation": explain_decision(item.get("signal"), config, expected, item)}
        for item in report.get("items", [])
    ]
    return result
