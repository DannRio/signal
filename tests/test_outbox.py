from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_alert_delivery import FlakySink
from test_alerts_v2 import CaptureSink, confirmed_signal

from signal_bot.alerts import AlertDispatcher, AlertPolicy
from signal_bot.outbox import AlertOutbox, OutboxFullError, OutboxPolicy
from signal_bot.storage import SignalStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def queue(box, signal=None, **context):
    return box.enqueue(signal or confirmed_signal(), exchange_id="kucoinfutures", market_type="swap",
                       context={"valid_until": (NOW + timedelta(minutes=10)).isoformat(), **context})


def test_enqueue_is_durable_without_sending_and_retries_original_event(tmp_path):
    clock = [NOW]
    sink = FlakySink()
    path = tmp_path / "outbox.db"
    box = AlertOutbox(SignalStore(path), sinks=(sink,), now_factory=lambda: clock[0])
    event = queue(box, scan_run_id="original", contract_plan={"contracts": 3})
    assert event["queued"] == 1
    assert sink.calls == 0
    assert box.drain()[0]["status"] == "retry"
    assert box.drain() == []
    clock[0] += timedelta(seconds=2)
    restarted = AlertOutbox(SignalStore(path), sinks=(sink,), now_factory=lambda: clock[0])
    assert queue(restarted, scan_run_id="changed", contract_plan={"contracts": 99})["reason"] == "already_queued"
    result = restarted.drain()[0]
    assert result["status"] == "delivered"
    assert result["event_id"] == event["event_id"]
    assert sink.payloads[0]["context"]["scan_run_id"] == "original"
    assert sink.payloads[0]["context"]["contract_plan"] == {"contracts": 3}
    assert restarted.status()["counts"] == {"delivered": 1}
    assert queue(restarted)["queued"] == 0


def test_partial_success_and_legacy_receipts_do_not_repeat_successes():
    store = SignalStore(":memory:")
    good, bad = CaptureSink(), FlakySink()
    clock = [NOW]
    old = AlertDispatcher(store, sinks=(good,), now_factory=lambda: clock[0])
    old.dispatch(confirmed_signal(), exchange_id="kucoinfutures", market_type="swap",
                 context={"valid_until": (NOW + timedelta(minutes=2)).isoformat(), "original": True})
    box = AlertOutbox(store, sinks=(good, bad), now_factory=lambda: clock[0])
    queue(box)
    assert box.status()["counts"] == {"delivered": 1, "pending": 1}
    assert box.drain()[0]["status"] == "retry"
    clock[0] += timedelta(seconds=2)
    assert box.drain()[0]["status"] == "delivered"
    assert len(good.payloads) == 1
    assert bad.payloads[0]["context"]["original"] is True


def test_expiry_is_not_extended_after_restart_or_failed_attempt():
    clock = [NOW]
    sink = FlakySink(failures=10)
    box = AlertOutbox(SignalStore(":memory:"), sinks=(sink,), now_factory=lambda: clock[0])
    event = queue(box, valid_until=(NOW + timedelta(seconds=3)).isoformat())
    assert box.drain()[0]["status"] == "retry"
    clock[0] += timedelta(seconds=2)
    # Backoff would start the next attempt after expiry, so this becomes terminal.
    assert box.drain()[0]["status"] == "expired"
    clock[0] += timedelta(seconds=5)
    assert queue(box, valid_until=(NOW + timedelta(hours=1)).isoformat())["event_id"] == event["event_id"]
    assert box.drain() == []
    assert sink.calls == 2


def test_event_expiring_between_claim_and_send_never_reaches_sink():
    clock = [NOW]
    sink = CaptureSink()
    box = AlertOutbox(SignalStore(":memory:"), sinks=(sink,), now_factory=lambda: clock[0])
    queue(box)
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == 2:
            clock[0] += timedelta(minutes=11)

    assert box.drain(before_send=guard)[0]["status"] == "expired"
    assert not sink.payloads


def test_attempt_bound_survives_process_crash_and_fences_old_receipt(tmp_path):
    clock = [NOW]
    sink = CaptureSink()
    path = tmp_path / "claims.db"
    policy = OutboxPolicy(max_attempts=2, claim_seconds=2)
    first = AlertOutbox(SignalStore(path), sinks=(sink,), outbox_policy=policy, now_factory=lambda: clock[0])
    queue(first)
    old = first._claim()
    assert old is not None
    second = AlertOutbox(SignalStore(path), sinks=(sink,), outbox_policy=policy, now_factory=lambda: clock[0])
    assert second.drain() == []
    clock[0] += timedelta(seconds=2)
    new = second._claim()
    assert new["fence"] > old["fence"]
    assert first._finish(old, None)["status"] == "claim_lost"
    clock[0] += timedelta(seconds=2)
    assert second.drain() == []
    assert second.events()[0]["status"] == "failed"
    assert second.events()[0]["attempts"] == 2
    assert "unknown" in second.events()[0]["last_error"]


def test_independent_store_instances_claim_one_delivery(tmp_path):
    path = tmp_path / "concurrent.db"
    sink = CaptureSink()
    boxes = [AlertOutbox(SignalStore(path), sinks=(sink,), now_factory=lambda: NOW) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        queued = list(pool.map(queue, boxes))
    assert sum(item["queued"] for item in queued) == 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda box: box.drain(), boxes))
    assert sum(len(value) for value in outcomes) == 1
    assert len(sink.payloads) == 1


def test_network_send_does_not_hold_a_database_transaction(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class BlockingSink(CaptureSink):
        def send(self, payload):
            entered.set()
            assert release.wait(3)
            super().send(payload)

    path = tmp_path / "separate.db"
    box = AlertOutbox(SignalStore(path), sinks=(BlockingSink(),), now_factory=lambda: NOW)
    queue(box)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(box.drain)
        assert entered.wait(2)
        other = AlertOutbox(SignalStore(path), now_factory=lambda: NOW)
        assert other.status()["counts"] == {"inflight": 1}
        release.set()
        assert result.result(timeout=2)[0]["status"] == "delivered"


def test_capacity_and_payload_are_bounded_without_erasing_live_queue():
    box = AlertOutbox(SignalStore(":memory:"), sinks=(CaptureSink(),), policy=AlertPolicy(cooldown_minutes=0),
                      outbox_policy=OutboxPolicy(max_pending=1), now_factory=lambda: NOW)
    queue(box)
    with pytest.raises(OutboxFullError):
        queue(box, replace(confirmed_signal(), fingerprint="different", symbol="ETH/USDT"))
    assert box.status()["pending"] == 1
    with pytest.raises(ValueError, match="size bound"):
        queue(box, long="x" * 140000)


def test_cooldown_reserves_pending_opportunity_and_begins_on_delivery():
    clock = [NOW]
    box = AlertOutbox(SignalStore(":memory:"), sinks=(CaptureSink(),), now_factory=lambda: clock[0])
    queue(box)
    next_signal = replace(confirmed_signal(), fingerprint="next")
    assert queue(box, next_signal)["reason"] == "cooldown_active"
    box.drain()
    assert queue(box, next_signal)["reason"] == "cooldown_active"


def test_future_signal_and_nonfinite_payload_cannot_partially_queue():
    box = AlertOutbox(SignalStore(":memory:"), sinks=(CaptureSink(),), now_factory=lambda: NOW)
    with pytest.raises(ValueError, match="future"):
        queue(box, replace(confirmed_signal(), generated_at=NOW + timedelta(seconds=1)))
    with pytest.raises(ValueError):
        queue(box, cost=float("nan"))
    assert box.events() == []


def test_only_actionable_unexpired_report_items_are_enqueued():
    from signal_bot.models import to_dict
    signal = to_dict(confirmed_signal())
    box = AlertOutbox(SignalStore(":memory:"), sinks=(CaptureSink(),), now_factory=lambda: NOW)
    report = {"exchange_id": "kucoinfutures", "market_type": "swap", "items": [
        {"signal": signal, "actionable": False},
        {"signal": signal, "actionable": True, "valid_until": NOW.isoformat()},
        {"signal": signal, "actionable": True, "valid_until": (NOW + timedelta(seconds=10)).isoformat()},
    ]}
    assert len(box.enqueue_report(report)) == 1
    assert box.status()["pending"] == 1


@pytest.mark.parametrize("changes", [{"max_pending": 0}, {"max_attempts": True}, {"claim_seconds": float("nan")},
                                      {"initial_retry_seconds": 61, "maximum_retry_seconds": 60}])
def test_invalid_queue_policy_is_rejected(changes):
    with pytest.raises(ValueError):
        AlertOutbox(SignalStore(":memory:"), outbox_policy=OutboxPolicy(**changes))
