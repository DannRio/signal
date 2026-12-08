from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest
from test_regime_bot import make_trend

from signal_bot import cli
from signal_bot.backtest import RegimeBacktester
from signal_bot.candle_cache import CandleKey
from signal_bot.config import RegimeBotConfig
from signal_bot.history import HistoryRequest, HistoryService
from signal_bot.models import to_dict
from signal_bot.observability import next_monitor_delay
from signal_bot.research import (
    ResearchService,
    _chronological_windows,
    _prepare_research_frames,
    _ResearchEngine,
)
from signal_bot.service import RegimeBotService


def history_request(timeframe, tmp_path):
    return HistoryRequest(
        exchange_id="fake", market_type="swap", symbol="BTC/USDT:USDT",
        timeframe=timeframe, start="2025-01-06T00:00:00Z",
        end="2025-01-20T00:00:00Z", output_dir=tmp_path,
    )


def test_history_weekly_alias_uses_one_dataset_and_exchange_identity(tmp_path):
    calls = []

    class Client:
        timeframes = {"1w"}

        def load_markets(self):
            return {"BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"}}

        def fetch_ohlcv(self, symbol, timeframe, since, limit):
            calls.append(timeframe)
            rows = [
                [int(pd.Timestamp(stamp).timestamp() * 1000), 100, 102, 99, 101, 1000]
                for stamp in ("2025-01-06T00:00:00Z", "2025-01-13T00:00:00Z")
            ]
            return [row for row in rows if row[0] >= since][:limit]

    service = HistoryService(client_factory=lambda *_: Client())
    frames, results = service.download_bundle(
        exchange_id="fake", market_type="swap", symbol="BTC/USDT:USDT",
        timeframes=("7D",), start="2025-01-06T00:00:00Z", end="2025-01-20T00:00:00Z",
        output_dir=tmp_path,
    )
    assert set(frames) == set(results) == {"1w"}
    assert len(frames["1w"]) == 2
    assert calls and set(calls) == {"1w"}
    assert results["1w"].path.endswith("1w.csv")
    assert history_request("7D", tmp_path).normalized().timeframe == "1w"


@pytest.mark.parametrize("timeframes", [("1M",), ("1w", "7D"), ("1h", "60m")])
def test_history_invalid_or_ambiguous_timeframes_fail_before_creating_client(tmp_path, timeframes):
    def forbidden_client(*_):
        pytest.fail("Invalid timeframe input must not create an exchange client.")

    with pytest.raises(ValueError, match="Monthly|Duplicate or equivalent"):
        HistoryService(client_factory=forbidden_client).download_bundle(
            exchange_id="fake", market_type="swap", symbol="BTC/USDT:USDT",
            timeframes=timeframes, start="2025-01-06", end="2025-01-20", output_dir=tmp_path,
        )
    with pytest.raises(ValueError, match="Monthly"):
        history_request("1M", tmp_path).normalized()


def test_legacy_live_cli_normalizes_weekly_but_rejects_months_and_execution_context_overlap():
    parser = cli.build_parser()
    args = parser.parse_args(["analyze", "--symbol", "BTC/USDT:USDT", "--context-timeframes", "1h,4h,7D"])
    assert cli._live_request(args).context_timeframes == ("1h", "4h", "1w")
    args.execution_timeframe = "1M"
    with pytest.raises(ValueError, match="Monthly"):
        cli._live_request(args)
    args.execution_timeframe, args.context_timeframes = "15m", "15m,1h"
    with pytest.raises(ValueError, match="strictly higher"):
        cli._live_request(args)


@pytest.mark.parametrize("values", [
    ["1M=missing.csv"], ["1w=missing.csv", "7D=other.csv"], ["1h=missing.csv", "60m=other.csv"],
])
def test_legacy_context_csv_rejects_invalid_selections_before_reading_any_file(monkeypatch, values):
    def forbidden_read(_):
        pytest.fail("Invalid timeframe selection must be checked before opening CSV files.")

    monkeypatch.setattr(cli, "_read_csv", forbidden_read)
    with pytest.raises(ValueError, match="Monthly|Duplicate or equivalent"):
        cli._parse_context_csv(values)


def test_legacy_backtest_cli_cannot_replace_execution_csv_with_context(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_read_csv", lambda _: make_trend("1h", bars=224))
    assert cli.main([
        "backtest", "--symbol", "BTC/USDT:USDT", "--execution-timeframe", "1h",
        "--execution-csv", "execution.csv", "--context-csv", "60m=context.csv",
    ]) == 2
    assert "Duplicate or equivalent" in capsys.readouterr().err


def test_weekly_backtest_alias_is_identical_to_canonical_weekly_run():
    frame = make_trend("W-MON", bars=224)
    tester = RegimeBacktester()
    canonical = tester.run(symbol="BTC/USDT:USDT", frames={"1w": frame}, execution_timeframe="1w")
    alias = tester.run(symbol="BTC/USDT:USDT", frames={"7D": frame}, execution_timeframe="7D")
    assert alias.execution_timeframe == "1w"
    assert to_dict(alias) == to_dict(canonical)
    with pytest.raises(ValueError, match="Monthly"):
        tester.run(symbol="BTC/USDT:USDT", frames={"1m": frame}, execution_timeframe="1M")


def test_research_preparation_and_splits_keep_canonical_weekly_frames():
    frame = make_trend("W-MON", bars=30)
    prepared, integrity = _prepare_research_frames({"7D": frame}, minimum_bars=5)
    assert set(prepared) == set(integrity["frames"]) == {"1w"}
    alias = _chronological_windows({"7D": frame}, "7D", 2, .6, .2)
    canonical = _chronological_windows({"1w": frame}, "1w", 2, .6, .2)
    assert [(window.start, window.end, window.bars) for window in alias] == [
        (window.start, window.end, window.bars) for window in canonical
    ]
    assert all(set(window.frames) == {"1w"} for window in alias)


@pytest.mark.parametrize("frames", [{"1M": None}, {"1w": None, "7D": None}, {"1h": None, "60m": None}])
def test_research_invalid_frame_names_cannot_be_repaired_or_overwritten(frames):
    with pytest.raises(ValueError, match="Monthly|Duplicate"):
        _prepare_research_frames(frames, minimum_bars=5)
    with pytest.raises(ValueError, match="Monthly|Duplicate"):
        _chronological_windows(frames, "1w", 2, .6, .2)
    with pytest.raises(ValueError, match="Monthly|Duplicate"):
        ResearchService().walk_forward(
            symbol="BTC/USDT:USDT", frames=frames, execution_timeframe="1w", window_bars=222, step_bars=222,
        )


def test_weekly_walk_forward_and_warmup_engine_accept_aliases():
    frame = make_trend("W-MON", bars=224)
    result = ResearchService().walk_forward(
        symbol="BTC/USDT:USDT", frames={"7D": frame}, execution_timeframe="7D", window_bars=222, step_bars=222,
    )
    assert result["valid_windows"] == 1
    assert result["windows"][0]["result"]["execution_timeframe"] == "1w"
    engine = _ResearchEngine(RegimeBotConfig(), allow_short=True, evaluation_start=frame.timestamp.iloc[-1] + pd.Timedelta(weeks=2))
    signal = engine.analyze_prepared(symbol="BTC/USDT:USDT", feature_frames={"7D": frame}, execution_timeframe="7D")
    assert signal.execution_timeframe == "1w"
    assert "warm-up only" in signal.warnings[0]
    with pytest.raises(ValueError, match="Monthly"):
        engine.analyze_prepared(symbol="BTC/USDT:USDT", feature_frames={"1m": frame}, execution_timeframe="1M")


def test_weekly_scheduler_and_cache_share_canonical_identity():
    now = datetime(2026, 1, 4, 23, 59, 59, tzinfo=UTC)
    assert next_monitor_delay(now=now, timeframes=("7D",), heartbeat_seconds=15) == 3
    assert CandleKey("kucoinfutures", "swap", "BTC/USDT:USDT", "7D") == CandleKey(
        "kucoinfutures", "swap", "BTC/USDT:USDT", "1w",
    )
    with pytest.raises(ValueError, match="Monthly"):
        CandleKey("kucoinfutures", "swap", "BTC/USDT:USDT", "1M")


def test_direct_recent_history_pagination_uses_weekly_exchange_grid():
    calls = []

    class Client:
        def fetch_ohlcv(self, *, symbol, timeframe, since, limit):
            calls.append((timeframe, pd.Timestamp(since, unit="ms", tz="UTC")))
            return []

    RegimeBotService()._fetch_recent_ohlcv(
        client=Client(), symbol="BTC/USDT:USDT", timeframe="7D", limit=220,
        now=pd.Timestamp("2026-12-08T12:00:00Z"), include_extra_open_candle=True,
    )
    assert calls and all(timeframe == "1w" and start.dayofweek == 0 for timeframe, start in calls)
