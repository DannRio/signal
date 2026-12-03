from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from signal_bot.runtime import RequestDeadline, RequestDeadlineExceeded


def pilot_module():
    spec = spec_from_file_location("production_public_bounds", Path(__file__).parents[1] / "scripts" / "check_production_public.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def adapter_class():
    return pilot_module()._BoundedHistoryClient


class Client:
    timeframes = {"15m", "1h", "4h"}

    def __init__(self):
        self.calls = []

    def load_markets(self):
        self.calls.append("markets")
        return {"BTC/USDT:USDT": {"active": True}}

    def fetch_ohlcv(self, symbol, timeframe, limit, since=None):
        self.calls.append((symbol, timeframe, limit, since))
        return [[since, 100, 101, 99, 100, 10]]


def test_public_history_adapter_preserves_since_limit_and_bounds_all_operations():
    client = Client()
    adapter = adapter_class()(client, deadline=RequestDeadline.from_timeout(30), maximum_operations=2)
    assert adapter.timeframes == client.timeframes
    adapter.load_markets()
    adapter.fetch_ohlcv("BTC/USDT:USDT", "15m", 1700000000000, 500)
    assert client.calls == ["markets", ("BTC/USDT:USDT", "15m", 500, 1700000000000)]
    with pytest.raises(RuntimeError, match="operation limit"):
        adapter.fetch_ohlcv("BTC/USDT:USDT", "1h", 1700000000000, 500)
    assert len(client.calls) == 2


def test_public_history_deadline_stops_before_another_metadata_or_candle_request():
    clock = [0.0]
    client = Client()
    adapter = adapter_class()(client, deadline=RequestDeadline.from_timeout(1, clock=lambda: clock[0]))
    clock[0] = 1.0
    with pytest.raises(RequestDeadlineExceeded):
        adapter.load_markets()
    with pytest.raises(RequestDeadlineExceeded):
        adapter.fetch_ohlcv("BTC/USDT:USDT", "15m", 1700000000000, 500)
    assert client.calls == []


def test_public_pilot_restores_a_real_copy_and_replays_its_pinned_scan(tmp_path):
    from test_replay_observability import capture

    from signal_bot.replay import ReplayStore
    from signal_bot.storage import SignalStore
    from signal_bot.storage_maintenance import StorageMaintenance, StoragePolicy

    module = pilot_module()
    store = SignalStore(tmp_path / "live.sqlite3")
    snapshot_id = capture(ReplayStore(store))
    runs = [{"run_id": "pilot-scan", "items": [{"status": "analyzed", "replay_id": snapshot_id}]}]
    pinned = module._pin_scan_replay(store, runs)
    assert pinned["snapshot_id"] == snapshot_id and pinned["run_id"] == "pilot-scan"
    maintenance = StorageMaintenance(store, policy=StoragePolicy(minimum_free_bytes=1))
    backup = maintenance.backup(reason="manual")
    result, checks = module._verify_pilot_restore(maintenance, backup, output_dir=tmp_path, snapshot_id=snapshot_id)
    assert all(checks.values())
    receipt = result["restore_verification"]
    restored = Path(receipt["restored_to"])
    assert restored.is_file() and restored not in (Path(backup["path"]), Path(store.path))
    assert receipt["replays"]["checked"] == 1
    assert receipt["replays"]["remaining_unchecked"] == 0
    assert receipt["replays"]["results"][0]["snapshot_id"] == snapshot_id
    with SignalStore(restored)._connection() as connection:
        assert connection.execute("SELECT snapshot_id FROM replay_pins WHERE owner_type='public_integration_pilot'").fetchone()[0] == snapshot_id


@pytest.mark.parametrize("defect", ["missing_path", "wrong_path", "missing_file", "unverified", "records_differ", "zero_replays", "unchecked_replays", "replay_failed", "wrong_snapshot"])
def test_public_pilot_rejects_vacuous_or_incomplete_restore_receipts(tmp_path, defect):
    module = pilot_module()
    backup = {"path": str(tmp_path / "backup.sqlite3")}

    class Maintenance:
        def verify_backup(self, path, *, restore_to, verify_replays):
            assert path == backup["path"] and verify_replays is True
            assert not restore_to.exists() and restore_to != Path(path)
            if defect != "missing_file":
                restore_to.parent.mkdir(parents=True)
                restore_to.write_bytes(b"fixture restored copy")
            receipt = {"path": path, "restored_to": str(restore_to), "verified": True, "protected_records_match": True,
                       "replays": {"requested": True, "pinned_snapshots": 1, "checked": 1, "remaining_unchecked": 0,
                                   "passed": True, "results": [{"snapshot_id": "actual-scan", "passed": True}]}}
            if defect == "missing_path":
                receipt["restored_to"] = None
            elif defect == "wrong_path":
                receipt["restored_to"] = path
            elif defect == "unverified":
                receipt["verified"] = False
            elif defect == "records_differ":
                receipt["protected_records_match"] = False
            elif defect == "zero_replays":
                receipt["replays"].update(pinned_snapshots=0, checked=0, results=[])
            elif defect == "unchecked_replays":
                receipt["replays"].update(pinned_snapshots=2, remaining_unchecked=1)
            elif defect == "replay_failed":
                receipt["replays"]["results"][0]["passed"] = False
            elif defect == "wrong_snapshot":
                receipt["replays"]["results"][0]["snapshot_id"] = "unrelated-snapshot"
            return receipt

    _, checks = module._verify_pilot_restore(Maintenance(), backup, output_dir=tmp_path, snapshot_id="actual-scan")
    assert not all(checks.values())
    assert checks["restored_scan_replay_verified"] is False


def test_public_pilot_requires_a_replay_from_its_actual_scan_items():
    from signal_bot.storage import SignalStore

    with pytest.raises(RuntimeError, match="no captured scan replay"):
        pilot_module()._pin_scan_replay(SignalStore(":memory:"), [{"run_id": "empty", "items": []}])
