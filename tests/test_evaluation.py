from datetime import timedelta

import pytest
from test_paper import NOW, opened, quote, tracker

from signal_bot.evaluation import (
    block_expectancy,
    calendar_expectancy,
    paper_evaluation,
)


def test_dependent_runs_have_wider_intervals_than_independent_resampling():
    values = ([2.] * 20 + [-1.] * 20) * 10
    report = block_expectancy(values, block_lengths=(1, 20), simulations=1000)
    iid, blocked = report["results"]
    assert blocked["upper_r"] - blocked["lower_r"] > 2 * (iid["upper_r"] - iid["lower_r"])
    assert report == block_expectancy(values, block_lengths=(1, 20), simulations=1000)
    assert report["live_ready"] is False


def test_few_observed_blocks_cannot_establish_positive_expectancy():
    report = block_expectancy([1.] * 30, simulations=100)
    assert report["status"] == "INSUFFICIENT_EVIDENCE"
    assert report["results"][0]["positive_lower_bound"]
    assert block_expectancy([], simulations=100)["expectancy_r"] is None


def test_calendar_clusters_keep_contemporaneous_positions_and_empty_days():
    rows = [{"entry_time": NOW.isoformat(), "r_multiple": 2.},
            {"entry_time": NOW.isoformat(), "r_multiple": -1.},
            {"entry_time": (NOW + timedelta(days=2)).isoformat(), "r_multiple": 2.}]
    report = calendar_expectancy(rows, simulations=100, block_days=(1,))
    assert report["observed_units"] == 3
    assert report["outcome_count"] == 3
    assert report["expectancy_r"] == 1
    assert report["unit"] == "UTC_entry_day"


@pytest.mark.parametrize("values,kwargs", [([float("nan")], {}), ([True], {}), ([1], {"counts": [0]}),
                                           ([1], {"counts": [1.5]}), ([1], {"block_lengths": (True,)}),
                                           ([1], {"simulations": 0})])
def test_invalid_inference_inputs_fail_explicitly(values, kwargs):
    with pytest.raises(ValueError):
        block_expectancy(values, **kwargs)


def test_actual_shared_account_outcome_stays_before_funding(tmp_path):
    paper = tracker(tmp_path)
    opened(paper)
    quote(paper, 102)
    result = paper_evaluation(paper, simulations=100)
    assert result["closed_outcomes"] == 1
    assert result["by_symbol"]["BTC/USDT:USDT"]["net_pnl"] == pytest.approx(.2)
    assert result["dependence"]["expectancy_r"] == pytest.approx(1)
    assert result["funding_complete"] is False
    assert result["scope"] == "actual_shared_paper_account_admissions"
    assert result["promotion_status"] == "EVIDENCE_INCOMPLETE"
