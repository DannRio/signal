from __future__ import annotations

import copy
import gzip
import json
import shutil
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from test_futures_research import evidence
from test_regime_backtest import make_repeated_breakouts

from signal_bot.campaigns import ResearchCampaigns
from signal_bot.config import RegimeBotConfig
from signal_bot.monitoring import MonitorLeaseLost
from signal_bot.profile_research import (
    PROFILE_COMPARISON_MODE,
    _exploratory_gate,
    calendar_windows,
    comparison_plan,
)
from signal_bot.research import ResearchService
from signal_bot.storage import SignalStore
from signal_bot.storage_maintenance import StorageMaintenance
from signal_bot.validation import timeframe_to_timedelta

SYMBOL = "BTC/USDT:USDT"
PROFILES = ["intraday_15m", "intraday_30m", "intraday_15m_daily"]


def spec_for(paths=None, *, profiles=None):
    return {
        "name": "Frozen profile comparison",
        "mode": PROFILE_COMPARISON_MODE,
        "comparison_purpose": "exploratory",
        "baseline_profile": "intraday_15m",
        "profiles": profiles or PROFILES,
        "calendar": {
            "train": {"start": "2025-01-06T00:00:00Z", "end": "2025-01-07T00:00:00Z"},
            "validation": {"start": "2025-01-07T00:00:00Z", "end": "2025-01-08T00:00:00Z"},
            "test": {"start": "2025-01-08T00:00:00Z", "end": "2025-01-09T00:00:00Z"},
        },
        "datasets": {SYMBOL: paths or {}},
        "monte_carlo_simulations": 100,
        "prior_inspection": "previously_inspected",
        "prior_trials": {"count": 4, "notes": "Four earlier exploratory studies; these dates are not untouched."},
    }


def frames_for(spec, *, future_bars=0):
    plan = comparison_plan(spec, RegimeBotConfig())
    start = pd.Timestamp(plan["calendar"]["train"]["start"])
    end = pd.Timestamp(plan["calendar"]["test"]["end"])
    frames = {}
    for timeframe in plan["required_timeframes"]:
        duration = timeframe_to_timedelta(timeframe)
        count = 225 + int((end - start) // duration) + future_bars
        frame = make_repeated_breakouts(cycles=(count - 225) // 61 + 2).iloc[:count].copy()
        frame["timestamp"] = pd.date_range(start - 225 * duration, periods=count, freq=duration)
        frames[timeframe] = frame
    return frames


def write_frames(directory, frames):
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for timeframe, frame in frames.items():
        path = directory / (timeframe + ".csv")
        frame.to_csv(path, index=False)
        paths[timeframe] = str(path)
    return paths


@pytest.fixture
def inputs(tmp_path):
    spec = spec_for()
    frames = frames_for(spec, future_bars=2)
    spec["datasets"][SYMBOL] = write_frames(tmp_path / "inputs", frames)
    service = ResearchCampaigns(SignalStore(tmp_path / "research.db"))
    return service, spec, frames


def test_plan_freezes_rules_calendar_costs_and_discloses_changed_duration(inputs):
    service, spec, _ = inputs
    config = RegimeBotConfig()
    config = replace(config, risk=replace(config.risk, fee_bps=12, slippage_bps=7),
                     signals=replace(config.signals, minimum_volume_ratio=1.1))
    result = service.freeze(spec, config=config)
    manifest = result["manifest"]
    assert manifest["schema_version"] == 2
    assert manifest["mode"] == PROFILE_COMPARISON_MODE
    assert manifest["strategy"] == asdict(config)
    assert "execution_timeframe" not in manifest["options"]
    assert "rolling" not in manifest
    plan = manifest["comparison"]
    assert plan["rules_changed_between_profiles"] is False
    assert [profile["holding_limit_bars"] for profile in plan["profiles"]] == [96, 96, 96]
    assert [profile["holding_limit_hours"] for profile in plan["profiles"]] == [24, 48, 24]
    assert plan["selection_control"]["independent_unseen_test_verified"] is False
    assert plan["prior_trials"]["count"] == 4
    assert service.recent()[0]["mode"] == PROFILE_COMPARISON_MODE
    assert service.recent()[0]["profiles"] == PROFILES


@pytest.mark.parametrize("updates", [
    {"baseline_profile": "intraday_30m"},
    {"profiles": ["intraday_30m", "intraday_15m_daily"]},
    {"profiles": ["intraday_15m", "intraday_15m"]},
    {"profiles": ["intraday_15m", "custom"]},
    {"profiles": ["intraday_15m", {}]},
    {"comparison_purpose": "select_best"},
    {"execution_timeframe": "30m"},
    {"window_bars": 500},
    {"profile_costs": {"intraday_30m": {"fee_bps": 0}}},
    {"prior_trials": {"count": True}},
    {"mode": "optimization"},
])
def test_no_winner_optimization_or_profile_specific_overrides(inputs, updates):
    service, spec, _ = inputs
    spec.update(updates)
    with pytest.raises(ValueError):
        service.freeze(spec)
    assert service.recent() == []


def test_nonstandard_holding_limit_cannot_silently_change_comparison(inputs):
    service, spec, _ = inputs
    config = RegimeBotConfig()
    with pytest.raises(ValueError, match="96-bar"):
        service.freeze(spec, config=replace(config, risk=replace(config.risk, max_holding_bars=48)))


@pytest.mark.parametrize("section,key,value", [
    ("train", "start", "2025-01-06"),
    ("train", "start", "2025-01-06T00:15:00Z"),
    ("validation", "start", "2025-01-07T00:30:00Z"),
    ("validation", "start", "2025-01-06T00:00:00Z"),
    ("test", "end", "2025-01-08T00:00:00Z"),
    ("test", "end", "2025-01-08T00:30:00Z"),
    ("test", "end", 1736409600),
])
def test_calendar_never_shifts_or_uses_per_profile_fractions(inputs, section, key, value):
    service, spec, _ = inputs
    spec["calendar"][section][key] = value
    with pytest.raises(ValueError):
        service.freeze(spec)
    assert service.recent() == []


@pytest.mark.parametrize("timeframe,profile", [("1d", "intraday_15m_daily"), ("1w", "intraday_15m_weekly")])
def test_late_context_history_rejects_all_profiles_even_with_enough_total_rows(tmp_path, timeframe, profile):
    spec = spec_for(profiles=["intraday_15m", profile])
    frames = frames_for(spec, future_bars=3)
    frames[timeframe] = frames[timeframe].iloc[6:].reset_index(drop=True)
    assert len(frames[timeframe]) >= 220
    spec["datasets"][SYMBOL] = write_frames(tmp_path / "data", frames)
    service = ResearchCampaigns(SignalStore(tmp_path / "research.db"))
    with pytest.raises(ValueError, match="219 closed prehistory") as exc:
        service.freeze(spec)
    assert exc.value.code == "insufficient_comparison_prehistory"
    assert service.recent() == []


def test_one_market_missing_daily_history_rejects_whole_experiment(inputs, tmp_path):
    service, spec, frames = inputs
    spec["datasets"]["ETH/USDT:USDT"] = write_frames(tmp_path / "other", {key: value for key, value in frames.items() if key != "1d"})
    with pytest.raises(ValueError, match="ETH/USDT:USDT.*missing=.*1d"):
        service.freeze(spec)
    assert service.recent() == []
    with service.store._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM research_campaign_files").fetchone()[0] == 0


@pytest.mark.parametrize("timeframe", ["30m", "1d"])
def test_data_must_cover_same_calendar_end_without_shortening(inputs, timeframe):
    service, spec, frames = inputs
    frames[timeframe] = frames[timeframe].iloc[:-3]
    frames[timeframe].to_csv(spec["datasets"][SYMBOL][timeframe], index=False)
    with pytest.raises(ValueError, match="required common-calendar close") as exc:
        service.freeze(spec)
    assert exc.value.code == "incomplete_comparison_calendar"


@pytest.mark.parametrize("defect", ["gap", "conflict"])
def test_profile_comparison_preserves_strict_candle_integrity(inputs, defect):
    service, spec, frames = inputs
    frame = frames["30m"]
    if defect == "gap":
        frame = frame.drop(index=230)
    else:
        duplicate = frame.iloc[230:231].copy()
        duplicate["close"] += 0.01
        frame = pd.concat([frame, duplicate], ignore_index=True)
    frame.to_csv(spec["datasets"][SYMBOL]["30m"], index=False)
    with pytest.raises(ValueError) as exc:
        service.freeze(spec)
    assert exc.value.code == ("candle_gap" if defect == "gap" else "conflicting_candle")


def test_weekly_history_uses_monday_closed_candles_and_no_open_week_in_any_split():
    spec = spec_for(profiles=["intraday_15m", "intraday_15m_weekly"])
    frames = frames_for(spec, future_bars=2)
    plan = comparison_plan(spec, RegimeBotConfig())
    windows = calendar_windows(frames, plan["profiles"][1], plan["calendar"])
    for window in windows:
        assert all((window.frames["1w"]["timestamp"] + pd.Timedelta(weeks=1)) <= window.end)
        assert window.frames["1w"]["timestamp"].iloc[-1] == pd.Timestamp("2024-12-30T00:00:00Z")
        assert len(window.frames["1w"]) == 225


def test_campaign_normalizes_weekly_alias_without_losing_required_context(tmp_path):
    spec = spec_for(profiles=["intraday_15m", "intraday_15m_weekly"])
    frames = frames_for(spec, future_bars=2)
    paths = write_frames(tmp_path / "data", frames)
    paths[" 7D "] = paths.pop("1w")
    spec["datasets"][SYMBOL] = paths
    service = ResearchCampaigns(SignalStore(tmp_path / "state.db"))
    manifest = service.freeze(spec)["manifest"]
    assert "1w" in manifest["assets"][SYMBOL]["datasets"]
    assert manifest["comparison"]["profiles"][1]["context_timeframes"] == ["1h", "4h", "1w"]


@pytest.mark.parametrize("bad_key", ["1M", "15M", " 15m ", "900s"])
def test_ambiguous_or_duplicate_dataset_keys_are_rejected(inputs, bad_key):
    service, spec, _ = inputs
    spec["datasets"][SYMBOL][bad_key] = spec["datasets"][SYMBOL]["15m"]
    with pytest.raises(ValueError):
        service.freeze(spec)


@pytest.mark.parametrize("defect", ["short_prehistory", "inside_30m", "missing_event"])
def test_funding_must_cover_all_execution_grids_before_freeze(inputs, tmp_path, defect):
    service, spec, frames = inputs
    event_time = pd.Timestamp("2025-01-06T00:15:00Z" if defect == "inside_30m" else "2025-01-06T00:30:00Z")
    payload = evidence(frames["15m"], events=[(event_time, "0.0001", "112")])
    if defect != "short_prehistory":
        payload["funding"]["coverage_start"] = frames["30m"]["timestamp"].iloc[0].isoformat()
    if defect == "missing_event":
        payload["funding"]["events"] = []
    path = tmp_path / "futures.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    spec["futures_inputs"] = {SYMBOL: str(path)}
    with pytest.raises(ValueError) as exc:
        service.freeze(spec)
    assert exc.value.code == ("unaligned_funding_settlement" if defect == "inside_30m" else "incomplete_funding_coverage")
    assert service.recent() == []


def test_complete_funding_and_fixed_contract_evidence_is_frozen_for_all_profiles(inputs, tmp_path):
    service, spec, frames = inputs
    payload = evidence(frames["15m"], events=[(pd.Timestamp("2025-01-06T00:30:00Z"), "0.0001", "112")])
    payload["funding"]["coverage_start"] = frames["30m"]["timestamp"].iloc[0].isoformat()
    path = tmp_path / "futures.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    spec["futures_inputs"] = {SYMBOL: str(path)}
    record = service.freeze(spec)
    campaign = service.get(record["campaign_id"])
    asset = record["manifest"]["assets"][SYMBOL]
    with gzip.open(Path(campaign["directory"]) / asset["file"], "rb") as handle:
        frozen = json.load(handle)
    assert asset["funding_evidence_supplied"] is True
    assert frozen["futures_inputs"]["contract_spec_assumption"] == "fixed_over_backtest_window"
    for profile in record["manifest"]["comparison"]["profiles"]:
        window = calendar_windows(frames, profile, record["manifest"]["comparison"]["calendar"])[0]
        result = ResearchService().backtest(
            symbol=SYMBOL, frames=window.frames, execution_timeframe=profile["execution_timeframe"],
            evaluation_start=window.start, futures_inputs=frozen["futures_inputs"],
        )
        assert result.simulation_metadata["funding_modeled"] is True
        assert result.simulation_metadata["contract_rounding_modeled"] is True
        assert result.simulation_metadata["contract_spec_assumption"] == "fixed_over_backtest_window"


def test_real_backtester_same_calendar_no_lookahead_and_no_preperiod_trades(monkeypatch):
    from signal_bot.engine import RegimeSignalEngine

    original_analyze = RegimeSignalEngine.analyze_prepared
    seen = []

    def checked_analysis(self, **kwargs):
        execution = kwargs["execution_timeframe"]
        decision = kwargs["feature_frames"][execution]["timestamp"].iloc[-1] + timeframe_to_timedelta(execution)
        for timeframe, frame in kwargs["feature_frames"].items():
            assert (frame["timestamp"] + timeframe_to_timedelta(timeframe) <= decision).all()
        seen.append((execution, decision))
        return original_analyze(self, **kwargs)

    monkeypatch.setattr(RegimeSignalEngine, "analyze_prepared", checked_analysis)
    spec = spec_for()
    frames = frames_for(spec, future_bars=2)
    plan = comparison_plan(spec, RegimeBotConfig())
    research = ResearchService()
    outcomes = []
    for profile in plan["profiles"]:
        windows = calendar_windows(frames, profile, plan["calendar"])
        assert [(window.start.isoformat(), window.end.isoformat()) for window in windows] == [
            (plan["calendar"][label]["start"], plan["calendar"][label]["end"]) for label in ("train", "validation", "test")
        ]
        for window in windows:
            for timeframe, frame in window.frames.items():
                assert (frame["timestamp"] + timeframe_to_timedelta(timeframe) <= window.end).all()
                assert (frame["timestamp"] + timeframe_to_timedelta(timeframe) <= window.start).sum() >= 220
        train = windows[0]
        result = research.backtest(symbol=SYMBOL, frames=train.frames, execution_timeframe=profile["execution_timeframe"], evaluation_start=train.start)
        outcomes.append(result.trades)
        assert all(train.start <= trade.signal_time <= trade.entry_time < train.end for trade in result.trades_detail)
        assert all(trade.exit_time <= train.end for trade in result.trades_detail)
        # Mutating all future candle values cannot affect the earlier window.
        poisoned = {key: value.copy() for key, value in frames.items()}
        for timeframe, frame in poisoned.items():
            future = frame["timestamp"] + timeframe_to_timedelta(timeframe) > train.end
            frame.loc[future, ["open", "high", "low", "close"]] *= 100
        repeated = calendar_windows(poisoned, profile, plan["calendar"])[0]
        second = research.backtest(symbol=SYMBOL, frames=repeated.frames, execution_timeframe=profile["execution_timeframe"], evaluation_start=repeated.start)
        assert result == second
    assert sum(outcomes) > 0  # Exercise real fills and costs, not just empty reports.
    assert {execution for execution, _ in seen} == {"15m", "30m"}


def test_numerical_pass_is_exploratory_even_when_declared_unseen():
    spec = spec_for()
    spec["prior_inspection"] = "declared_unseen"
    plan = comparison_plan(spec, RegimeBotConfig())
    gate = _exploratory_gate({"status": "PASS_FOR_PAPER_VALIDATION", "live_ready": False}, plan)
    assert gate["status"] == "EXPLORATORY_SCREEN_ONLY"
    assert gate["raw_screening_status"] == "PASS_FOR_PAPER_VALIDATION"
    assert gate["readiness_passed"] is False
    assert gate["selection_control"]["independent_unseen_test_verified"] is False


def test_real_campaign_full_profile_results_fixed_costs_deltas_and_restore(inputs, tmp_path):
    service, spec, _ = inputs
    record = service.freeze(spec)
    campaign_id = record["campaign_id"]
    backup = StorageMaintenance(service.store).backup(reason="manual")
    destination = tmp_path / "restored" / "state.db"
    assert StorageMaintenance(service.store).verify_backup(backup["path"], restore_to=destination)["verified"]
    # The restored database must supply the original protected inputs even
    # after both the working copies and user-supplied CSVs are gone.
    shutil.rmtree(service.directory)
    shutil.rmtree(tmp_path / "inputs")
    restored = ResearchCampaigns(SignalStore(destination))
    assert restored.get(campaign_id)["manifest"] == record["manifest"]
    result = restored.run(campaign_id)
    assert restored.run(campaign_id) == result
    assert result["mode"] == PROFILE_COMPARISON_MODE
    assert result["winner_selected"] is result["automatic_promotion"] is result["live_ready"] is False
    assert result["multiple_trials"] is True
    assert result["declared_profile_trials"] == result["asset_profile_studies"] == 3
    assert len(result["comparisons"]) == 3
    assert result["prior_inspection"] == "previously_inspected"
    baseline = result["comparisons"][0]
    assert baseline["profile_id"] == "intraday_15m"
    assert baseline["baseline_delta"]["net_pnl"] == 0
    for row in result["comparisons"]:
        assert row["costs"]["fee_bps"] == 10
        assert row["costs"]["slippage_bps"] == 5
        assert row["costs"]["funding_accounted"] is False
        assert row["heldout"]["funding_pnl"] is None
        assert row["gate"]["readiness_passed"] is False
        assert row["baseline_delta"]["net_pnl"] == pytest.approx(row["heldout"]["net_pnl"] - baseline["heldout"]["net_pnl"])
        profile = result["assets"][SYMBOL]["profiles"][row["profile_id"]]
        assert profile["provenance"]["strategy_sha256"] == record["manifest"]["comparison"]["strategy_sha256"]
        for label in ("train", "validation", "test"):
            window = profile["validation"]["oos"][label]
            assert window["start"] == result["calendar"][label]["start"]
            assert window["end"] == result["calendar"][label]["end"]
            assert window["starts_flat"] is True
        assert [row["cost_multiplier"] for row in profile["validation"]["cost_stress"]] == [1, 1.5, 2, 3]
        assert all(row["scope"] == "test" for row in profile["validation"]["cost_stress"])
    saved = restored.get(campaign_id)
    Path(saved["directory"], "result.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="result integrity"):
        restored.get(campaign_id)


def test_tampered_comparison_input_never_reaches_backtester(inputs, monkeypatch):
    service, spec, _ = inputs
    record = service.freeze(spec)
    campaign = service.get(record["campaign_id"])
    asset = record["manifest"]["assets"][SYMBOL]
    with gzip.open(Path(campaign["directory"]) / asset["file"], "wb") as handle:
        handle.write(b"{}")

    def forbidden(*args, **kwargs):
        raise AssertionError("Tampered input reached a backtest")

    monkeypatch.setattr(ResearchService, "backtest", forbidden)
    with pytest.raises(ValueError, match="dataset integrity"):
        service.run(record["campaign_id"])
    assert service.get(record["campaign_id"])["status"] == "failed"


def test_lost_comparison_lease_cannot_publish_or_clear_replacement_ownership(inputs, monkeypatch):
    service, spec, _ = inputs
    record = service.freeze(spec)
    campaign_id = record["campaign_id"]

    def lose_ownership(**kwargs):
        with service.store._connection() as connection:
            connection.execute("UPDATE monitor_leases SET owner='replacement',fence=fence+1,expires_at=? WHERE resource=?",
                               ((datetime.now(UTC) + timedelta(minutes=1)).isoformat(), "research:" + campaign_id))
        return {}

    monkeypatch.setattr("signal_bot.campaigns.compare_asset", lose_ownership)
    with pytest.raises(MonitorLeaseLost):
        service.run(campaign_id)
    with service.store._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM research_campaign_files WHERE file_name='result.json'").fetchone()[0] == 0
        assert connection.execute("SELECT owner FROM monitor_leases WHERE resource=?", ("research:" + campaign_id,)).fetchone()[0] == "replacement"


def test_example_is_a_valid_explicit_exploratory_plan():
    path = Path(__file__).parents[1] / "examples" / "profile-comparison.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    plan = comparison_plan(copy.deepcopy(spec), RegimeBotConfig())
    assert plan["baseline_profile"] == "intraday_15m"
    assert len(spec["datasets"]) == 2
    assert plan["minimum_closed_prehistory_bars"] == 220
