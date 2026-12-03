from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from signal_bot.history import HistoryRequest, HistoryService
from signal_bot.validation import DataValidationError


class FakeHistoryClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    @property
    def timeframes(self):
        return {"1h"}

    def load_markets(self):
        return {"BTC/USDT": {"symbol": "BTC/USDT"}}

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self.calls += 1
        matching = [row for row in self.rows if row[0] >= since]
        return matching[:limit]


def make_rows(count=250, *, gap_index=None):
    start = datetime(2025, 1, 1, tzinfo=UTC)
    rows = []
    for index in range(count):
        offset = index + (1 if gap_index is not None and index >= gap_index else 0)
        timestamp = int((start + timedelta(hours=offset)).timestamp() * 1000)
        price = 100.0 + index * 0.1
        rows.append([timestamp, price, price + 1, price - 1, price + 0.2, 1000])
    return rows


def test_paginated_download_is_atomic_and_resumable(tmp_path) -> None:
    client = FakeHistoryClient(make_rows())
    service = HistoryService(client_factory=lambda *_: client)
    request = HistoryRequest(
        exchange_id="fake",
        market_type="spot",
        symbol="BTC/USDT",
        timeframe="1h",
        start="2025-01-01",
        end="2025-01-11T10:00:00Z",
        limit=60,
        output_dir=tmp_path,
    )
    frame, result = service.download(request)
    assert len(frame) == 250
    assert result.rows == 250
    assert result.requests >= 4
    assert result.gaps == 0
    assert (tmp_path / "fake" / "spot" / "BTC_USDT" / "1h.csv").exists()

    calls_before = client.calls
    frame_again, resumed = service.download(request)
    assert len(frame_again) == 250
    assert resumed.resumed_rows == 250
    assert client.calls == calls_before


def test_strict_gap_mode_rejects_missing_candles(tmp_path) -> None:
    client = FakeHistoryClient(make_rows(240, gap_index=100))
    service = HistoryService(client_factory=lambda *_: client)
    with pytest.raises(DataValidationError, match="timestamp gap"):
        service.download(
            HistoryRequest(
                exchange_id="fake",
                market_type="spot",
                symbol="BTC/USDT",
                timeframe="1h",
                start="2025-01-01",
                end="2025-01-12",
                limit=100,
                output_dir=tmp_path,
                strict_gaps=True,
            )
        )


class PageHistoryClient(FakeHistoryClient):
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = 0

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self.calls += 1
        return self.pages.pop(0) if self.pages else []


def history_request(tmp_path, *, hours=3):
    return HistoryRequest(
        exchange_id="fake", market_type="spot", symbol="BTC/USDT", timeframe="1h",
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(hours=hours),
        output_dir=tmp_path, strict_gaps=True,
    )


def changed_candle(row):
    return [row[0], *(value + 10 for value in row[1:5]), row[5]]


@pytest.mark.parametrize("within_page", [True, False])
def test_history_rejects_closed_conflicts_before_deduplication(tmp_path, within_page):
    rows = make_rows(3)
    revised = changed_candle(rows[1])
    pages = [[rows[0], rows[1], revised, rows[2]]] if within_page else [rows[:2], [revised, rows[2]]]
    client = PageHistoryClient(pages)
    with pytest.raises(DataValidationError, match="conflicting duplicate closed") as raised:
        HistoryService().download(history_request(tmp_path), client=client)
    assert raised.value.code == "conflicting_candle"
    assert not list(tmp_path.rglob("*.csv"))


@pytest.mark.parametrize("conflict_in_saved_csv", [True, False])
def test_history_conflict_preserves_saved_source_and_metadata(tmp_path, conflict_in_saved_csv):
    service = HistoryService()
    rows = make_rows(3)
    request = history_request(tmp_path, hours=2)
    _, saved = service.download(request, client=PageHistoryClient([rows[:2]]))
    from pathlib import Path

    csv_path, metadata_path = Path(saved.path), Path(saved.metadata_path)
    if conflict_in_saved_csv:
        saved_frame = pd.read_csv(csv_path, float_precision="round_trip")
        revision = saved_frame.iloc[[1]].copy()
        revision[["open", "high", "low", "close"]] += 10
        pd.concat([saved_frame, revision], ignore_index=True).to_csv(csv_path, index=False)
    original_csv, original_metadata = csv_path.read_bytes(), metadata_path.read_bytes()
    with pytest.raises(DataValidationError, match="new output directory") as raised:
        service.download(
            replace(request, end=request.end + timedelta(hours=1)),
            client=PageHistoryClient([[changed_candle(rows[1]), rows[2]]]),
        )
    assert raised.value.code == "conflicting_candle"
    assert csv_path.read_bytes() == original_csv
    assert metadata_path.read_bytes() == original_metadata


def test_history_allows_identical_page_and_saved_overlaps(tmp_path):
    rows = make_rows(3)
    service = HistoryService()
    request = history_request(tmp_path, hours=2)
    frame, _ = service.download(request, client=PageHistoryClient([[rows[0], rows[0], rows[1]]]))
    assert len(frame) == 2
    extended, _ = service.download(
        replace(request, end=request.end + timedelta(hours=1)),
        client=PageHistoryClient([[rows[1], rows[2]]]),
    )
    assert extended["close"].tolist() == [row[4] for row in rows]


def test_history_excludes_open_candle_revisions_from_conflict_check(tmp_path, monkeypatch):
    class FrozenDatetime:
        @staticmethod
        def now(tz):
            return datetime(2025, 1, 1, 2, 30, tzinfo=UTC)

    monkeypatch.setattr("signal_bot.history.datetime", FrozenDatetime)
    rows = make_rows(3)
    frame, _ = HistoryService().download(
        history_request(tmp_path),
        client=PageHistoryClient([[*rows, changed_candle(rows[2])]]),
    )
    assert frame["close"].tolist() == [row[4] for row in rows[:2]]
