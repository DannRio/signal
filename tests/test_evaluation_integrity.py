from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import repeat
from types import SimpleNamespace

import pytest

import signal_bot.evaluation as evaluation
from signal_bot.config import RegimeBotConfig
from signal_bot.evaluation import (
    block_expectancy,
    calendar_expectancy,
    outcome_groups,
    paper_evaluation,
)
from signal_bot.paper import PaperPolicy
from signal_bot.storage import SignalStore

START = datetime(2024, 1, 1, tzinfo=UTC)


def outcome(index=0, **changes):
    entered = START + timedelta(days=index)
    row = {
        "position_id": str(index),
        "symbol": "BTC/USDT:USDT",
        "status": "closed",
        "side": "long",
        "setup_type": "breakout",
        "entry_regime": "bullish",
        "opened_at": entered.isoformat(),
        "exit_at": (entered + timedelta(hours=1)).isoformat(),
        "initial_risk_amount": "10",
        "reserved_risk": "0",
        "pnl_before_funding": "5",
        "verified_funding_cashflow": "0",
        "exit_policy_version": "scale_out_v1",
        "policy": asdict(PaperPolicy.from_config(RegimeBotConfig())),
        "entry_snapshot": {"provenance": {"config_sha256": "a" * 64}},
    }
    row.update(changes)
    return row


def stored_tracker(tmp_path, rows, **summary):
    store = SignalStore(tmp_path / "evaluation.db")
    with store._connection() as connection:
        connection.execute(
            "CREATE TABLE paper_positions (position_id TEXT PRIMARY KEY, account_id TEXT, updated_at TEXT, payload_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO paper_positions VALUES (?,?,?,?)",
            [
                (row["position_id"], "test", START.isoformat(), json.dumps(row))
                for row in rows
            ],
        )
    return SimpleNamespace(
        store=store,
        account_id="test",
        summary=lambda: {
            "unresolved_positions": 0,
            "overdue_observations": 0,
            **summary,
        },
    )


def test_empty_calendar_years_do_not_create_independent_outcome_evidence():
    rows = [
        {"entry_time": START.isoformat(), "r_multiple": 1},
        {"entry_time": (START + timedelta(days=2000)).isoformat(), "r_multiple": 1},
    ]
    result = calendar_expectancy(rows, simulations=100)
    assert result["observed_units"] == 2001
    assert result["nonempty_units"] == result["outcome_count"] == 2
    assert result["status"] == "INSUFFICIENT_EVIDENCE"
    assert all(
        row["available_blocks"] <= 2 and not row["sufficient_blocks"]
        for row in result["results"]
    )
    assert result["results"][0]["calendar_or_sequence_blocks"] == 2001


def test_simultaneous_trades_are_one_informative_calendar_cluster():
    result = calendar_expectancy(
        [{"entry_time": START.isoformat(), "r_multiple": 1}] * 500,
        simulations=100,
    )
    assert result["outcome_count"] == 500
    assert result["nonempty_units"] == 1
    assert result["results"][0]["available_blocks"] == 1
    assert result["status"] == "INSUFFICIENT_EVIDENCE"


@pytest.mark.parametrize("change", ["fee_bps", "strategy_hash"])
def test_same_version_different_frozen_configuration_never_gets_pooled_inference(
    tmp_path, change
):
    first, second = outcome(0), outcome(1)
    if change == "fee_bps":
        second["policy"]["fee_bps"] += 1
    else:
        second["entry_snapshot"]["provenance"]["config_sha256"] = "b" * 64
    result = paper_evaluation(
        stored_tracker(tmp_path, [first, second]), simulations=100
    )
    assert result["policies"] == ["scale_out_v1"]
    assert len(result["policy_configurations"]) == 2
    assert result["mixed_policy_results"] is True
    assert result["dependence"]["status"] == "INCOMPARABLE_POLICY_COHORTS"
    assert result["dependence"]["expectancy_r"] is None
    assert result["dependence"]["results"] == []
    assert len(result["dependence_by_policy_configuration"]) == 2


@pytest.mark.parametrize("flag", ["excluded_from_performance", "evaluation_excluded"])
def test_excluded_closed_records_never_enter_performance_statistics(tmp_path, flag):
    rows = [
        outcome(0, pnl_before_funding="100000", **{flag: True}),
        outcome(1, pnl_before_funding="-10"),
    ]
    result = paper_evaluation(stored_tracker(tmp_path, rows), simulations=100)
    assert result["closed_outcomes"] == 1
    assert result["excluded_records"] == result["excluded_closed_outcomes"] == 1
    assert result["by_symbol"]["BTC/USDT:USDT"]["net_pnl"] == -10
    assert result["dependence"]["expectancy_r"] == -1
    assert "administratively_excluded_records" in result["readiness_blockers"]


def test_positive_observed_bounds_remain_descriptive_before_funding(tmp_path):
    result = paper_evaluation(
        stored_tracker(tmp_path, [outcome(index) for index in range(150)]),
        simulations=100,
    )
    assert (
        result["dependence"]["statistical_status"] == "POSITIVE_OBSERVED_LOWER_BOUNDS"
    )
    assert result["dependence"]["status"] == "DESCRIPTIVE_BEFORE_FUNDING"
    assert result["readiness_evidence_eligible"] is False
    assert result["dependence"]["readiness_evidence_eligible"] is False
    assert result["funding_complete"] is result["live_ready"] is False
    assert result["promotion_status"] == "EVIDENCE_INCOMPLETE"


def test_invalid_outcome_evidence_and_unresolved_exposure_block_readiness(tmp_path):
    rows = [
        outcome(0),
        outcome(1, initial_risk_amount="nan"),
        outcome(2, pnl_before_funding="nan"),
        outcome(3, exit_at=START.isoformat()),
    ]
    result = paper_evaluation(
        stored_tracker(tmp_path, rows, unresolved_positions=1), simulations=100
    )
    assert result["closed_outcomes"] == 1
    assert result["missing_initial_risk"] == 1
    assert result["invalid_outcomes"] == 2
    assert "invalid_or_missing_outcome_evidence" in result["readiness_blockers"]
    assert "unresolved_or_overdue_observations" in result["readiness_blockers"]
    assert result["readiness_evidence_eligible"] is False


def test_original_risk_and_true_exit_at_are_used_without_partial_funding_optimism(
    tmp_path,
):
    row = outcome(0, verified_funding_cashflow="1000", closed_at="bad legacy field")
    result = paper_evaluation(stored_tracker(tmp_path, [row]), simulations=100)
    assert result["missing_initial_risk"] == result["invalid_outcomes"] == 0
    assert result["dependence"]["expectancy_r"] == 0.5
    assert result["by_symbol"]["BTC/USDT:USDT"]["net_pnl"] == 5
    assert result["funding_complete"] is False


def test_timezone_offsets_group_same_utc_entry_day_together(tmp_path):
    first = outcome(
        0, opened_at="2024-01-02T00:30:00+02:00", exit_at="2024-01-02T01:00:00+02:00"
    )
    second = outcome(
        1, opened_at="2024-01-01T18:00:00-05:00", exit_at="2024-01-01T19:00:00-05:00"
    )
    result = paper_evaluation(
        stored_tracker(tmp_path, [first, second]), simulations=100
    )
    assert result["dependence"]["observed_units"] == 1
    assert result["dependence"]["outcome_count"] == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"seed": True},
        {"seed": -1},
        {"seed": 2**32},
        {"confidence": True},
        {"confidence": "bad"},
    ],
)
def test_invalid_seed_and_confidence_fail_explicitly(kwargs):
    with pytest.raises(ValueError):
        block_expectancy([1, 2], simulations=100, **kwargs)


def test_evaluation_bounds_infinite_input_and_total_bootstrap_work(monkeypatch):
    monkeypatch.setattr(evaluation, "MAX_OUTCOME_UNITS", 3)
    with pytest.raises(ValueError, match="limited"):
        block_expectancy(repeat(1), simulations=100)
    monkeypatch.setattr(evaluation, "MAX_OUTCOME_UNITS", 1000)
    monkeypatch.setattr(evaluation, "MAX_BOOTSTRAP_ELEMENTS", 100)
    with pytest.raises(ValueError, match="budget"):
        block_expectancy([1] * 10, simulations=100)


def test_calendar_span_and_overflow_are_explicit_errors(monkeypatch):
    monkeypatch.setattr(evaluation, "MAX_CALENDAR_DAYS", 2)
    with pytest.raises(ValueError, match="date span"):
        calendar_expectancy(
            [
                {"entry_time": START.isoformat(), "r_multiple": 1},
                {
                    "entry_time": (START + timedelta(days=3)).isoformat(),
                    "r_multiple": 1,
                },
            ],
            simulations=100,
        )
    with pytest.raises(ValueError, match="overflow"):
        block_expectancy([1e308, 1e308], simulations=100)
    with pytest.raises(ValueError, match="overflow"):
        calendar_expectancy(
            [
                {"entry_time": START.isoformat(), "r_multiple": 1e308},
                {"entry_time": START.isoformat(), "r_multiple": 1e308},
            ],
            simulations=100,
        )


def test_cohort_work_is_bounded_across_the_whole_report(tmp_path, monkeypatch):
    rows = [outcome(0), outcome(1), outcome(10), outcome(11)]
    for row in rows[2:]:
        row["policy"] = deepcopy(row["policy"])
        row["policy"]["fee_bps"] += 1
    monkeypatch.setattr(evaluation, "MAX_BOOTSTRAP_ELEMENTS", 300)
    with pytest.raises(ValueError, match="Combined cohort"):
        paper_evaluation(stored_tracker(tmp_path, rows), simulations=100)


def test_all_flat_outcomes_have_zero_profit_factor():
    result = outcome_groups([{"side": "long", "net_pnl": 0, "r_multiple": 0}], "side")
    assert result["long"]["profit_factor"] == 0
