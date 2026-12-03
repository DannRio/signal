from __future__ import annotations

import os
import subprocess
import sys
import threading
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_data_runtime import Clock, Transport, client_for

from signal_bot.monitoring import (
    ManagedMonitor,
    MonitorAlreadyRunning,
    MonitorLease,
    MonitorLeaseLost,
    MonitorPolicy,
    MonitorState,
    venue_resource,
)
from signal_bot.runtime import (
    MonitorInterrupted,
    RequestDeadline,
    current_operation,
    operation_context,
    priority_checkpoint,
    priority_context,
)
from signal_bot.storage import SignalStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def start_state(store, clock, *, monitor_id="default"):
    policy = MonitorPolicy()
    state = MonitorState(store, monitor_id, now_factory=lambda: clock[0])
    lease = MonitorLease(store, venue_resource("kucoinfutures", "swap"), now_factory=lambda: clock[0])
    lease.acquire()
    state._start(lease, {"policy": asdict(policy)})
    return state, lease


def test_reading_status_does_not_create_or_claim_a_monitor():
    state = MonitorState(SignalStore(":memory:"), now_factory=lambda: NOW)
    assert state.status()["exists"] is False
    assert state.venue_owner("kucoinfutures", "swap") is None
    assert state.request_stop()["state"] == "stopped"


def test_lease_expiry_restart_fences_stale_owner_and_its_release(tmp_path):
    path = tmp_path / "monitor.db"
    clock = [NOW]
    state, old = start_state(SignalStore(path), clock)
    other = MonitorLease(SignalStore(path), old.resource, now_factory=lambda: clock[0])
    with pytest.raises(MonitorAlreadyRunning):
        other.acquire()
    clock[0] += timedelta(seconds=31)
    assert state.status()["state"] == "stale"
    assert state.status()["lease_active"] is True
    clock[0] += timedelta(seconds=15)
    assert state.status()["lease_active"] is False
    assert other.acquire() == old.fence + 1
    with pytest.raises(MonitorLeaseLost):
        old.renew()
    with pytest.raises(MonitorLeaseLost):
        state._update(old, state="running")
    old.release()
    other.assert_current()
    assert state.status()["state"] == "stale"


def test_cross_process_claim_is_exclusive_even_for_different_monitor_id(tmp_path):
    path = tmp_path / "exclusive.db"
    store = SignalStore(path)
    lease = MonitorLease(store, venue_resource("kucoinfutures", "swap"))
    lease.acquire()
    code = """import sys
from signal_bot.storage import SignalStore
from signal_bot.monitoring import MonitorLease, MonitorAlreadyRunning
try:
    MonitorLease(SignalStore(sys.argv[1]), 'venue:kucoinfutures:swap').acquire()
except MonitorAlreadyRunning:
    print('blocked')
else:
    raise SystemExit(3)
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run([sys.executable, "-c", code, str(path)], env=env, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "blocked"
    lease.release()


def test_stop_control_is_persisted_and_renew_cannot_revive_expired_lease():
    clock = [NOW]
    store = SignalStore(":memory:")
    state, lease = start_state(store, clock)
    assert state.venue_owner("kucoinfutures", "swap")["fence"] == lease.fence
    assert state.request_stop()["desired_state"] == "stopped"
    clock[0] += timedelta(seconds=46)
    with pytest.raises(MonitorLeaseLost):
        lease.renew()
    assert state.venue_owner("kucoinfutures", "swap") is None


def test_live_heartbeat_does_not_fabricate_fresh_quote_health():
    clock = [NOW]
    state, lease = start_state(SignalStore(":memory:"), clock)
    state._update(lease, state="running", open_positions=1, last_quote_at=NOW.isoformat())
    clock[0] += timedelta(seconds=31)
    lease.renew()
    state._update(lease, heartbeat_at=clock[0].isoformat())
    status = state.status()
    assert status["state"] == "degraded"
    assert status["heartbeat_age_seconds"] == 0
    assert status["last_quote_at"] == NOW.isoformat()


def test_restart_without_paper_cannot_borrow_old_exposure_or_success():
    clock = [NOW]
    store = SignalStore(":memory:")
    state, old = start_state(store, clock)
    state._update(old, state="running", open_positions=3, last_quote_at=NOW.isoformat(),
                  last_success_at=NOW.isoformat(), last_scan_started_at=NOW.isoformat(),
                  last_scan_finished_at=NOW.isoformat(), scan_count=8, quote_count=12)
    old.release()
    clock[0] += timedelta(minutes=2)
    new = MonitorLease(store, old.resource, now_factory=lambda: clock[0])
    new.acquire()
    state._start(new, {"policy": asdict(MonitorPolicy()), "paper_account": None, "request": {}})
    current = state.status()
    assert current["state"] == "warming"
    assert current["open_positions"] == 0
    assert current["last_quote_at"] is None
    assert current["last_success_at"] is None
    assert current["last_scan_started_at"] is None
    assert current["last_scan_finished_at"] is None
    assert current["scan_count"] == 8 and current["quote_count"] == 12
    assert current["run_id"] == f"{new.owner}:{new.fence}"
    assert "monitor_lifetime" in current["counters_scope"]


def test_priority_has_independent_deadline_without_recursive_callbacks():
    clock = Clock()
    deadline = RequestDeadline.from_timeout(2, clock=clock)
    calls = []

    def callback():
        calls.append(current_operation())
        priority_checkpoint()

    with operation_context(deadline=deadline), priority_context(callback):
        clock.advance(3)
        priority_checkpoint()
        assert current_operation()[0] is deadline
    assert calls == [(None, None)]


def test_management_context_uses_validated_timestamp_column_not_range_index():
    from test_regime_bot import make_trend

    from signal_bot.engine import RegimeSignalEngine
    from signal_bot.scanner import MarketScanner

    frame = make_trend("15min", bars=300)
    signal = RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames={"15m": frame}, execution_timeframe="15m")
    analysis = SimpleNamespace(frames={"15m": frame}, signal=signal)
    context = MarketScanner._management_context(analysis, "15m")
    assert context["open_time"] == frame.iloc[-1]["timestamp"].isoformat()
    assert context["high"] == frame.iloc[-1]["high"]
    assert context["atr"] == signal.timeframe_states[0].atr
    assert context["regime"] == signal.timeframe_states[0].regime.value


def test_management_context_uses_aggregate_exit_decision_with_execution_atr():
    from dataclasses import replace

    from test_regime_bot import make_trend

    from signal_bot.engine import RegimeSignalEngine
    from signal_bot.models import MarketRegime
    from signal_bot.scanner import MarketScanner

    frame = make_trend("15min", bars=300)
    signal = RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames={"15m": frame}, execution_timeframe="15m")
    execution = replace(signal.timeframe_states[0], regime=MarketRegime.STRONG_BULLISH, score=90)
    aggregate = replace(signal, regime=MarketRegime.STRONG_BEARISH, score=10, timeframe_states=(execution,))
    context = MarketScanner._management_context(SimpleNamespace(frames={"15m": frame}, signal=aggregate), "15m")
    assert context["regime"] == MarketRegime.STRONG_BEARISH.value
    assert context["score"] == 10
    assert context["atr"] == execution.atr
    assert context["open_time"] == frame.iloc[-1]["timestamp"].isoformat()


def test_real_scanner_only_yields_owned_lock_to_priority_quotes():
    from test_scanner import NOW as SCAN_NOW
    from test_scanner import FakeService, FakeUniverse

    from signal_bot.scanner import MarketScanner, ScanInProgressError, ScanRequest

    quote_calls = []

    class Provider(FakeUniverse):
        def quote_snapshot(self, symbols):
            quote_calls.append(symbols)
            return {}

    class Service(FakeService):
        def analyze_live(self, *args, **kwargs):
            priority_checkpoint()
            return super().analyze_live(*args, **kwargs)

    scanner = MarketScanner(universe_provider=Provider(), service_factory=lambda _: Service(), now_factory=lambda: SCAN_NOW)
    req = ScanRequest(exchange_id="kucoinfutures", symbols=("AAA/USDT",))

    def priority():
        scanner.paper_quotes(("OUTSIDE/USDT:USDT",))
        with pytest.raises(ScanInProgressError):
            scanner.scan(req)

    with priority_context(priority):
        report = scanner.scan(req)
    assert report.analyzed_markets > 0
    assert quote_calls


def test_live_heartbeat_cannot_hide_a_scan_stuck_past_its_budget():
    clock = [NOW]
    state, lease = start_state(SignalStore(":memory:"), clock)
    state._update(lease, state="running", last_scan_started_at=NOW.isoformat())
    for _ in range(8):
        clock[0] += timedelta(seconds=30)
        lease.renew()
        state._update(lease, heartbeat_at=clock[0].isoformat())
    assert state.status()["state"] == "degraded"
    assert state.status()["health_reasons"] == ["scan_exceeded_request_budget"]


class Tracker:
    account_id = "test"
    policy = SimpleNamespace(maximum_observation_gap_seconds=60)

    def __init__(self):
        self.seen = []
        self.gaps = []
        self.admissions = 0

    def positions(self, **kwargs):
        return [{"symbol": "OUTSIDE/USDT:USDT"}]

    def observe_quote(self, symbol, **kwargs):
        self.seen.append((symbol, kwargs))
        return [{"status": "open"}]

    def mark_monitoring_gap(self, **kwargs):
        self.gaps.append(kwargs)

    def process_scan(self, report):
        self.admissions += 1
        return {}


class SerialScanner:
    def __init__(self, client, clock):
        self.client, self.clock = client, clock
        self.order = []

    def paper_quotes(self, symbols):
        assert symbols == ("OUTSIDE/USDT:USDT",)

        def quote():
            self.order.append("quote")
            return {symbols[0]: {"bid": 99, "ask": 100, "quote_timestamp": (NOW + timedelta(seconds=self.clock())).isoformat()}}

        return self.client.call_with_retries(quote)

    def scan(self, request):
        for index in range(4):
            self.client.call_with_retries(lambda index=index: self.order.append(f"scan{index}"))
            self.clock.advance(6)
        return {"status": "complete", "items": []}


def request():
    return SimpleNamespace(exchange_id="kucoinfutures", market_type="swap", maximum_quote_age_seconds=30)


def test_open_position_quotes_interrupt_full_scan_on_same_client(monkeypatch):
    clock = Clock()
    client = client_for(monkeypatch, Transport(clock))
    scanner, tracker = SerialScanner(client, clock), Tracker()
    store = SignalStore(":memory:")
    monitor = ManagedMonitor(scanner, request(), store=store, tracker=tracker,
                              now_factory=lambda: NOW + timedelta(seconds=clock()), monotonic_factory=clock)
    status = monitor.run(iterations=1)
    assert scanner.order == ["quote", "scan0", "scan1", "scan2", "quote", "scan3"]
    assert len(tracker.seen) == 2
    assert tracker.admissions == 1
    assert not tracker.gaps
    assert status["state"] == "stopped"
    assert status["last_quote_at"] == (NOW + timedelta(seconds=18)).isoformat()
    assert status["last_success_at"] == (NOW + timedelta(seconds=24)).isoformat()
    assert status["lease_active"] is False


def test_slow_delivery_worker_cannot_block_quote_checkpoints(monkeypatch):
    clock = Clock()
    entered, release = threading.Event(), threading.Event()

    class BlockingOutbox:
        def drain(self, **kwargs):
            kwargs["before_send"]()
            entered.set()
            assert release.wait(3)
            return []

        def enqueue_report(self, report):
            return []

    class Scanner(SerialScanner):
        def scan(self, req):
            assert entered.wait(2)
            try:
                value = super().scan(req)
                assert self.order.count("quote") == 2
                return value
            finally:
                release.set()

    tracker = Tracker()
    scanner = Scanner(client_for(monkeypatch, Transport(clock)), clock)
    monitor = ManagedMonitor(scanner, request(), store=SignalStore(":memory:"), tracker=tracker, outbox=BlockingOutbox(),
                              now_factory=lambda: NOW + timedelta(seconds=clock()), monotonic_factory=clock)
    assert monitor.run(iterations=1)["last_error"] is None


def test_stale_quote_is_explicit_gap_not_a_successful_heartbeat(monkeypatch):
    clock = Clock()
    scanner = SerialScanner(client_for(monkeypatch, Transport(clock)), clock)
    scanner.paper_quotes = lambda symbols: {symbols[0]: {"bid": 99, "ask": 100, "quote_timestamp": (NOW - timedelta(seconds=31)).isoformat()}}
    tracker = Tracker()
    monitor = ManagedMonitor(scanner, request(), store=SignalStore(":memory:"), tracker=tracker,
                              now_factory=lambda: NOW + timedelta(seconds=clock()), monotonic_factory=clock)
    status = monitor.run(iterations=1)
    assert not tracker.seen
    assert len(tracker.gaps) == 2
    assert "stale" in status["quote_error"]
    assert status["last_quote_at"] is None


def test_observer_failure_is_persistent_and_does_not_claim_success():
    scanner = SimpleNamespace(scan=lambda request: {"status": "complete", "items": []})
    tracker = Tracker()
    tracker.positions = lambda **kwargs: []

    def broken(*args):
        raise RuntimeError("Evidence transaction failed")

    monitor = ManagedMonitor(scanner, request(), store=SignalStore(":memory:"), tracker=tracker, observe_scan=broken)
    status = monitor.run(iterations=1)
    assert "Evidence transaction failed" in status["last_error"]
    assert status["last_success_at"] is None
    assert status["state"] == "stopped"
    assert status["lease_active"] is False


def test_persisted_stop_unwinds_scanner_before_publication():
    store = SignalStore(":memory:")
    admitted = []

    class Scanner:
        def scan(self, request):
            MonitorState(store).request_stop()
            priority_checkpoint()
            admitted.append("must not run")

    monitor = ManagedMonitor(Scanner(), request(), store=store)
    assert monitor.run(iterations=1)["state"] == "stopped"
    assert not admitted


def test_lease_loss_interrupt_is_not_swallowed_as_a_market_failure(monkeypatch):
    clock = Clock()
    store = SignalStore(":memory:")

    class Scanner:
        def scan(self, request):
            clock.advance(46)
            with pytest.raises(MonitorInterrupted):
                priority_checkpoint()
            priority_checkpoint()

    monitor = ManagedMonitor(Scanner(), request(), store=store,
                              now_factory=lambda: NOW + timedelta(seconds=clock()), monotonic_factory=clock)
    status = monitor.run(iterations=1)
    assert status["state"] == "stale"
    assert status["last_success_at"] is None


@pytest.mark.parametrize("changes", [{"scan_interval_seconds": 0}, {"lease_seconds": 5},
                                      {"stale_after_seconds": 1}, {"quote_interval_seconds": float("nan")}])
def test_invalid_monitor_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        ManagedMonitor(None, request(), store=SignalStore(":memory:"), policy=MonitorPolicy(**changes))
