from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from signal_bot.runtime import RequestDeadline, RequestDeadlineExceeded


def adapter_class():
    spec = spec_from_file_location("production_public_bounds", Path(__file__).parents[1] / "scripts" / "check_production_public.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._BoundedHistoryClient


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
