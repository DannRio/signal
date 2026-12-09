"""Research ownership under controlled elapsed time, without long sleeps."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pandas as pd
import pytest

from signal_bot import backtest, campaigns
from signal_bot.campaigns import ResearchCampaigns
from signal_bot.monitoring import MonitorLease, MonitorLeaseLost
from signal_bot.research_runtime import ResearchOwnership, research_checkpoint
from signal_bot.storage import SignalStore

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@dataclass
class StudyClock:
    seconds: float = 0.0

    def utc(self):
        return NOW + timedelta(seconds=self.seconds)

    def monotonic(self):
        return self.seconds

    def advance(self, seconds):
        self.seconds += seconds


@pytest.fixture
def frozen_study(tmp_path):
    source = tmp_path / "flat.csv"
    pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2025-01-01", periods=1500, freq="15min", tz="UTC"
            ),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 1000.0,
        }
    ).to_csv(source, index=False)
    service = ResearchCampaigns(SignalStore(tmp_path / "study.db"))
    frozen = service.freeze(
        {
            "name": "Controlled ownership regression",
            "datasets": {"BTC/USDT:USDT": {"15m": str(source)}},
            "monte_carlo_simulations": 100,
            "window_bars": 500,
        }
    )
    return service, frozen["campaign_id"]


def controlled_ownership(monkeypatch, clock):
    """Pause only background scheduling; retain real DB fencing and renewal."""
    leases = []
    renewals = []

    def lease_factory(store, resource, **kwargs):
        lease = MonitorLease(store, resource, now_factory=clock.utc, **kwargs)
        original = lease.renew

        def counted_renewal():
            original()
            renewals.append(clock.seconds)

        lease.renew = counted_renewal
        leases.append(lease)
        return lease

    def ownership_factory(lease, **kwargs):
        return ResearchOwnership(lease, clock=clock.monotonic, **kwargs)

    monkeypatch.setattr(campaigns, "MonitorLease", lease_factory)
    monkeypatch.setattr(campaigns, "ResearchOwnership", ownership_factory)
    monkeypatch.setattr(ResearchOwnership, "_start_heartbeat", lambda self: None)
    return leases, renewals


def test_real_campaign_survives_many_lease_periods_with_paused_background_heartbeat(
    frozen_study, monkeypatch
):
    service, campaign_id = frozen_study
    clock = StudyClock()
    leases, renewals = controlled_ownership(monkeypatch, clock)
    original_checkpoint = backtest.research_checkpoint

    def slow_candle_checkpoint():
        # Model a slower machine while using the actual backtester and full
        # validation. Wall-clock test duration stays short and deterministic.
        clock.advance(0.1)
        original_checkpoint()

    monkeypatch.setattr(backtest, "research_checkpoint", slow_candle_checkpoint)
    result = service.run(campaign_id)
    assert clock.seconds > 2 * leases[0].lease_seconds
    assert len(renewals) > 2
    intervals = [
        later - earlier for earlier, later in pairwise([0.0, *renewals, clock.seconds])
    ]
    assert max(intervals) < leases[0].lease_seconds
    assert service.get(campaign_id)["status"] == "completed"
    assert service.get(campaign_id)["result"] == result
    validation = result["assets"]["BTC/USDT:USDT"]["validation"]
    assert validation["base"]["summary"]["trades"] == 0
    assert validation["gate"]["live_ready"] is False


class NeverPublishResearch:
    def __init__(self, *args, **kwargs):
        pass

    def walk_forward(self, **kwargs):
        pytest.fail("An ownership failure must stop before rolling evaluation.")


@pytest.mark.parametrize("loss", ["expired", "replaced"])
def test_lost_research_ownership_stops_without_publishing(
    frozen_study, monkeypatch, loss
):
    service, campaign_id = frozen_study
    clock = StudyClock()
    leases, _ = controlled_ownership(monkeypatch, clock)

    class InterruptedStudy(NeverPublishResearch):
        def full_validation(self, **kwargs):
            if loss == "expired":
                clock.advance(61)
            else:
                with service.store._connection() as connection:
                    connection.execute(
                        "UPDATE monitor_leases SET owner='replacement',fence=fence+1,expires_at=? WHERE resource=?",
                        (
                            (clock.utc() + timedelta(minutes=2)).isoformat(),
                            "research:" + campaign_id,
                        ),
                    )
                clock.advance(6)
            research_checkpoint()
            pytest.fail("Expired or replaced research ownership was accepted.")

    monkeypatch.setattr(campaigns, "ResearchService", InterruptedStudy)
    with pytest.raises(MonitorLeaseLost):
        service.run(campaign_id)
    record = service.get(campaign_id)
    assert record["status"] != "completed"
    assert not Path(record["directory"], "result.json").exists()
    with service.store._connection() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM research_campaign_files WHERE campaign_id=? AND file_name='result.json'",
                (campaign_id,),
            ).fetchone()[0]
            == 0
        )
        lease_row = connection.execute(
            "SELECT owner,fence FROM monitor_leases WHERE resource=?",
            ("research:" + campaign_id,),
        ).fetchone()
    if loss == "replaced":
        assert lease_row["owner"] == "replacement"
        assert lease_row["fence"] == leases[0].fence + 1


@pytest.mark.parametrize("loss", ["expired", "replaced"])
def test_original_study_error_survives_cleanup_after_ownership_loss(
    frozen_study, monkeypatch, loss
):
    service, campaign_id = frozen_study
    clock = StudyClock()
    controlled_ownership(monkeypatch, clock)
    original_error = ValueError("Distinct original research failure")

    class FailedStudy(NeverPublishResearch):
        def full_validation(self, **kwargs):
            if loss == "expired":
                clock.advance(61)
            else:
                with service.store._connection() as connection:
                    connection.execute(
                        "UPDATE monitor_leases SET owner='replacement',fence=fence+1,expires_at=? WHERE resource=?",
                        (
                            (clock.utc() + timedelta(minutes=2)).isoformat(),
                            "research:" + campaign_id,
                        ),
                    )
                    connection.execute(
                        "UPDATE research_campaigns SET error='new owner state' WHERE campaign_id=?",
                        (campaign_id,),
                    )
            raise original_error

    monkeypatch.setattr(campaigns, "ResearchService", FailedStudy)
    with pytest.raises(
        ValueError, match="Distinct original research failure"
    ) as raised:
        service.run(campaign_id)
    assert raised.value is original_error
    record = service.get(campaign_id)
    assert record["status"] != "completed"
    if loss == "replaced":
        assert record["error"] == "new owner state"


@contextmanager
def elapsed_connection(original, clock, seconds, stage):
    """Simulate elapsed lock waiting without delaying the test process."""
    with original() as connection:
        if stage == "connection":
            clock.advance(seconds)
            yield connection
            return

        class DelayedBegin:
            def __getattr__(self, name):
                return getattr(connection, name)

            def execute(self, statement, *args, **kwargs):
                result = connection.execute(statement, *args, **kwargs)
                if statement == "BEGIN IMMEDIATE":
                    clock.advance(seconds)
                return result

        yield DelayedBegin()


@pytest.mark.parametrize("stage", ["connection", "begin"])
def test_monitor_renewal_cannot_revive_expiry_during_database_wait(monkeypatch, stage):
    clock = StudyClock()
    store = SignalStore(":memory:")
    lease = MonitorLease(
        store, "research:wait", lease_seconds=60, now_factory=clock.utc
    )
    lease.acquire()
    original_connection = store._connection
    with original_connection() as connection:
        previous = dict(
            connection.execute(
                "SELECT * FROM monitor_leases WHERE resource=?", (lease.resource,)
            ).fetchone()
        )
    with monkeypatch.context() as local:
        local.setattr(
            store,
            "_connection",
            lambda: elapsed_connection(original_connection, clock, 61, stage),
        )
        with pytest.raises(MonitorLeaseLost):
            lease.renew()
    with original_connection() as connection:
        current = dict(
            connection.execute(
                "SELECT * FROM monitor_leases WHERE resource=?", (lease.resource,)
            ).fetchone()
        )
    assert current == previous


@pytest.mark.parametrize("stage", ["connection", "begin"])
def test_monitor_acquisition_starts_expiry_after_database_wait(monkeypatch, stage):
    clock = StudyClock()
    store = SignalStore(":memory:")
    lease = MonitorLease(
        store, "research:acquire-wait", lease_seconds=60, now_factory=clock.utc
    )
    original_connection = store._connection
    with monkeypatch.context() as local:
        local.setattr(
            store,
            "_connection",
            lambda: elapsed_connection(original_connection, clock, 61, stage),
        )
        lease.acquire()
    lease.assert_current()
    with original_connection() as connection:
        value = connection.execute(
            "SELECT expires_at FROM monitor_leases WHERE resource=?", (lease.resource,)
        ).fetchone()[0]
    assert datetime.fromisoformat(value) == clock.utc() + timedelta(seconds=60)


def test_original_study_failure_survives_a_release_error(monkeypatch):
    clock = StudyClock()
    store = SignalStore(":memory:")
    lease = MonitorLease(store, "research:release", now_factory=clock.utc)
    original_error = ValueError("Original study failure")

    def failed_release():
        raise sqlite3.OperationalError("release database unavailable")

    monkeypatch.setattr(ResearchOwnership, "_start_heartbeat", lambda self: None)
    monkeypatch.setattr(lease, "release", failed_release)
    with pytest.raises(ValueError, match="Original study failure") as raised:
        with ResearchOwnership(lease, clock=clock.monotonic):
            raise original_error
    assert raised.value is original_error
    assert any(
        "release database unavailable" in note for note in raised.value.__notes__
    )


def test_background_renewal_failure_keeps_its_original_cause(monkeypatch):
    clock = StudyClock()
    store = SignalStore(":memory:")
    lease = MonitorLease(store, "research:heartbeat", now_factory=clock.utc)
    original_error = sqlite3.OperationalError("database is locked")
    renew_calls = []

    def failed_renewal():
        renew_calls.append(clock.seconds)
        raise original_error

    monkeypatch.setattr(ResearchOwnership, "_start_heartbeat", lambda self: None)
    monkeypatch.setattr(lease, "renew", failed_renewal)
    with ResearchOwnership(lease, clock=clock.monotonic) as ownership:

        def immediate_heartbeat_tick(seconds):
            clock.advance(seconds)
            return False

        monkeypatch.setattr(ownership._stopped, "wait", immediate_heartbeat_tick)
        ownership._heartbeat()
        with pytest.raises(
            MonitorLeaseLost, match="OperationalError: database is locked"
        ) as raised:
            ownership.assert_current()
        assert raised.value.__cause__ is original_error
        assert len(renew_calls) == 1
