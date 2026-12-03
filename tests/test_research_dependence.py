from __future__ import annotations

import json
from copy import deepcopy

import pytest
from test_research import sample_result
from test_research_integrity import check_by_name, evidence, frame

from signal_bot.evaluation import block_expectancy
from signal_bot.research import ResearchService, _compact_result


def complete_evidence(values):
    inputs = evidence()
    result = _compact_result(sample_result(trades=len(values)))
    inputs["base_result"] = sample_result(trades=max(1000, len(values)))
    inputs["oos"] = {
        "validation": {"result": deepcopy(result)},
        "test": {"result": deepcopy(result)},
    }
    inputs["cost_stress"] = [
        {"scope": "test", "cost_multiplier": 3, "result": deepcopy(result)}
    ]
    inputs["monte_carlo"]["trades_per_path"] = len(values)
    inputs["dependence"] = block_expectancy(
        values,
        simulations=1000,
        scope="untouched_test_if_not_used_for_selection",
    )
    return inputs


def test_legacy_primitive_gate_explicitly_discloses_omitted_dependence():
    gate = ResearchService().validation_gate(**evidence())
    assert gate["status"] == "PASS_FOR_PAPER_VALIDATION"
    assert gate["dependence_evaluated"] is False
    assert gate["screening_scope"] == "legacy_without_dependence"
    assert gate["live_ready"] is False


def test_iid_positive_interval_cannot_hide_a_nonpositive_serial_block_bound():
    values = ([2.0] * 40 + [-1.0] * 40) * 5
    iid = block_expectancy(values, block_lengths=(1,), simulations=1000)
    assert iid["status"] == "POSITIVE_OBSERVED_LOWER_BOUNDS"
    inputs = complete_evidence(values)
    assert inputs["dependence"]["results"][-1]["lower_r"] < 0
    gate = ResearchService().validation_gate(**inputs)
    assert check_by_name(gate, "monte_carlo_loss_probability")["passed"]
    assert check_by_name(gate, "dependence_20_minimum_blocks")["passed"]
    assert not check_by_name(gate, "dependence_20_positive_lower_bound")["passed"]
    assert gate["status"] == "FAIL"
    assert gate["dependence_evaluated"] is True
    assert gate["screening_scope"] == "held_out_with_dependence"
    assert gate["live_ready"] is False


def test_small_positive_sample_is_insufficient_despite_positive_numerical_intervals():
    gate = ResearchService().validation_gate(**complete_evidence([1.0] * 60))
    assert check_by_name(gate, "dependence_20_positive_lower_bound")["passed"]
    assert not check_by_name(gate, "dependence_20_minimum_blocks")["passed"]
    assert gate["status"] == "INSUFFICIENT_EVIDENCE"
    assert "dependence_20_minimum_blocks" in gate["insufficient_evidence"]


def test_complete_favorable_block_evidence_only_permits_further_paper_validation():
    inputs = complete_evidence([1.0, -0.2] * 200)
    first = ResearchService().validation_gate(**inputs)
    assert first["status"] == "PASS_FOR_PAPER_VALIDATION"
    assert first["dependence_evaluated"] is True
    assert first["live_ready"] is False
    inputs["dependence"]["results"].reverse()
    assert ResearchService().validation_gate(**inputs) == first


@pytest.mark.parametrize(
    "change",
    [
        "missing_result",
        "duplicate_result",
        "wrong_confidence",
        "wrong_scope",
        "wrong_method",
        "wrong_blocks",
        "omitted_trades",
        "inflated_blocks",
        "nonfinite_interval",
        "reversed_interval",
        "missing_simulations",
        "nonfinite_declaration",
    ],
)
def test_malformed_or_incomplete_dependence_evidence_cannot_pass(change):
    inputs = complete_evidence([1.0, -0.2] * 200)
    report = inputs["dependence"]
    if change == "missing_result":
        report["results"].pop()
    elif change == "duplicate_result":
        report["results"][-1] = deepcopy(report["results"][0])
    elif change == "wrong_confidence":
        report["confidence"] = 0.8
    elif change == "wrong_scope":
        report["scope"] = "in_sample"
    elif change == "wrong_method":
        report["method"] = "iid"
    elif change == "wrong_blocks":
        report["block_lengths"] = [1, 2, 3]
    elif change == "omitted_trades":
        report["outcome_count"] -= 1
    elif change == "inflated_blocks":
        report["results"][-1]["available_blocks"] += 1
    elif change == "nonfinite_interval":
        report["results"][-1]["lower_r"] = float("nan")
    elif change == "reversed_interval":
        report["results"][-1]["lower_r"] = 100
    elif change == "missing_simulations":
        report["results"][-1]["valid_simulations"] = 50
    else:
        report["block_lengths"] = [5, 10, float("nan")]
    gate = ResearchService().validation_gate(**inputs)
    assert not gate["status"].startswith("PASS")
    assert gate["dependence_evaluated"] is True
    json.dumps(gate, allow_nan=False)


def test_full_validation_passes_dependence_into_its_gate(monkeypatch):
    service = ResearchService()
    monkeypatch.setattr(service, "backtest", lambda **kwargs: sample_result(trades=60))
    report = service.full_validation(
        symbol="TEST/USDT",
        frames={"15m": frame()},
        execution_timeframe="15m",
        monte_carlo_simulations=100,
    )
    assert report["gate"]["dependence_evaluated"] is True
    assert report["gate"]["screening_scope"] == "held_out_with_dependence"
    assert not report["gate"]["status"].startswith("PASS")
    assert "dependence_20_minimum_blocks" in report["gate"]["insufficient_evidence"]
    assert (
        report["dependence"]["outcome_count"]
        == report["oos"]["test"]["result"]["trades"]
    )
