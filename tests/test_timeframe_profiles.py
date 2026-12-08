from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256

import numpy as np
import pandas as pd
import pytest
from test_regime_bot import make_trend
from test_replay_observability import capture

from signal_bot.config import RegimeBotConfig
from signal_bot.engine import RegimeSignalEngine
from signal_bot.models import SignalAction, to_dict
from signal_bot.profiles import profile_catalog, resolve_profile, timeframe_plan
from signal_bot.replay import ReplayStore, canonical_json, replay_snapshot
from signal_bot.scanner import MarketScanner, ScanRequest
from signal_bot.service import (
    LiveMarketRequest,
    RegimeBotService,
    _expected_open_ms,
    parse_timeframes,
)
from signal_bot.storage import SignalStore
from signal_bot.validation import normalize_timeframe, timeframe_to_timedelta


def test_default_scanner_preserves_the_original_three_timeframes_and_engine_result():
    request = ScanRequest("kucoinfutures")
    assert request.profile_id == "intraday_15m"
    assert request.execution_timeframe == "15m"
    assert request.context_timeframes == ("1h", "4h")
    frames = {"15m": make_trend("15min"), "1h": make_trend("1h"), "4h": make_trend("4h")}

    class OriginalWeights(RegimeSignalEngine):
        def _timeframe_weights(self, timeframes):
            weights = np.arange(1, len(timeframes) + 1, dtype=float)
            weights /= weights.sum()
            return dict(zip(timeframes, weights, strict=True))

    original = OriginalWeights().analyze(symbol="BTC/USDT:USDT", frames=frames, execution_timeframe="15m")
    current = RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames=frames, execution_timeframe="15m")
    assert to_dict(current) == to_dict(original)
    plan = timeframe_plan("15m", ("1h", "4h"), RegimeBotConfig())
    assert [row["weight"] for row in plan["timeframes"]] == [1 / 6, 2 / 6, 3 / 6]
    assert plan["holding"]["maximum_hours"] == 24


@pytest.mark.parametrize("alias", ["7d", "7D", " 7D ", "1W", "1w"])
def test_weekly_alias_has_one_request_identity_and_monday_utc_boundary(alias):
    selected = resolve_profile("intraday_15m_weekly", "15m", ("1h", "4h", alias))
    assert selected["context_timeframes"] == ["1h", "4h", "1w"]
    request = ScanRequest("kucoinfutures", context_timeframes=("1h", "4h", alias))
    assert request.context_timeframes == ("1h", "4h", "1w")
    now = pd.Timestamp("2026-12-08T12:00:00Z")
    assert _expected_open_ms(alias, now, closed=True) == int(pd.Timestamp("2026-11-30T00:00:00Z").timestamp() * 1000)


@pytest.mark.parametrize("monthly", ["1M", "2M", " 1M "])
def test_monthly_tokens_cannot_silently_turn_into_minutes(monthly):
    for action in (
        lambda: normalize_timeframe(monthly),
        lambda: timeframe_to_timedelta(monthly),
        lambda: parse_timeframes(monthly),
        lambda: ScanRequest("kucoinfutures", execution_timeframe=monthly, context_timeframes=()),
        lambda: LiveMarketRequest("kucoinfutures", "swap", "BTC/USDT:USDT", monthly),
    ):
        with pytest.raises(ValueError, match="Monthly"):
            action()
    assert normalize_timeframe("1m") == "1m"


@pytest.mark.parametrize("contexts", [("1h", "1H"), ("1h", "60m"), ("1w", "7D"), ("4h", "240m")])
def test_duplicate_or_equivalent_contexts_cannot_gain_an_extra_vote(contexts):
    with pytest.raises(ValueError, match="Duplicate or equivalent"):
        resolve_profile("custom", "15m", contexts)
    with pytest.raises(ValueError, match="Duplicate or equivalent"):
        parse_timeframes(contexts)


@pytest.mark.parametrize("contexts", [("15m",), ("5m",), ("60m",)])
def test_execution_cannot_be_repeated_or_exceeded_by_a_lower_context(contexts):
    with pytest.raises(ValueError, match="strictly higher"):
        resolve_profile("custom", "1h", contexts)


@pytest.mark.parametrize("kwargs", [
    {"execution_timeframe": "30m"},
    {"context_timeframes": ("1h", "4h", "1d")},
    {"context_timeframes": ()},
])
def test_named_profile_never_silently_overwrites_explicit_selections(kwargs):
    with pytest.raises(ValueError, match="conflict"):
        resolve_profile("intraday_15m", **kwargs)
    with pytest.raises(ValueError, match="conflict"):
        ScanRequest("kucoinfutures", profile_id="intraday_15m", **kwargs)


def test_profile_omissions_and_explicit_custom_single_timeframe_remain_distinct():
    selected = ScanRequest("kucoinfutures", profile_id="intraday_30m")
    assert selected.execution_timeframe == "30m"
    assert selected.context_timeframes == ("1h", "4h")
    legacy_live = LiveMarketRequest("kucoinfutures", "swap", "BTC/USDT:USDT", "15m")
    assert legacy_live.context_timeframes == ()
    assert legacy_live.profile_id == "custom"
    named_live = LiveMarketRequest("kucoinfutures", "swap", "BTC/USDT:USDT", profile_id="intraday_15m")
    assert named_live.context_timeframes == ("1h", "4h")
    assert resolve_profile()["id"] == "intraday_15m"
    assert resolve_profile("custom", "15m", ())["context_timeframes"] == []


def test_profile_metadata_uses_active_config_and_does_not_change_trading_rules():
    original = RegimeBotConfig()
    config = replace(original, minimum_bars=300,
                     risk=replace(original.risk, max_holding_bars=48),
                     signals=replace(original.signals, minimum_consensus=.75, range_score_band=19))
    before = asdict(config)
    catalog = {profile["id"]: profile for profile in profile_catalog(config)}
    weekly = catalog["intraday_15m_weekly"]
    frame = next(row for row in weekly["plan"]["timeframes"] if row["timeframe"] == "1w")
    assert frame["minimum_bars"] == 300
    assert frame["minimum_history_days"] == 2100
    assert weekly["plan"]["minimum_consensus"] == .75
    assert weekly["plan"]["highest_timeframe_veto"]["score_threshold"] == 19
    assert catalog["intraday_30m"]["plan"]["holding"]["maximum_hours"] == 24
    assert not catalog["intraday_15m"]["experimental"]
    assert all(value["experimental"] for key, value in catalog.items() if key != "intraday_15m")
    assert asdict(config) == before
    json.dumps(list(catalog.values()), allow_nan=False)


def test_weekly_preview_states_required_history_and_does_not_drop_short_context():
    config = RegimeBotConfig()
    plan = timeframe_plan("15m", ("1h", "4h", "1w"), config)
    weekly = next(row for row in plan["timeframes"] if row["timeframe"] == "1w")
    assert weekly["minimum_bars"] == 220
    assert weekly["minimum_history_days"] == 1540
    assert [row["weight"] for row in plan["timeframes"]] == [.1, .2, .3, .4]
    assert any("4.2 years" in text and "not dropped" in text for text in plan["warnings"])
    signal = RegimeSignalEngine().analyze(symbol="TEST/USDT:USDT", execution_timeframe="15m", frames={
        "15m": make_trend("15min"), "1h": make_trend("1h"), "4h": make_trend("4h"),
        "1w": make_trend("W-MON", bars=219),
    })
    assert signal.action is SignalAction.NO_TRADE
    assert any("every requested context" in warning for warning in signal.warnings)


def test_weekly_alias_reaches_exchange_as_1w_without_resampling():
    calls = []
    class WeeklyClient:
        timeframes = {"1w"}

        def load_markets(self):
            return {"BTC/USDT:USDT": {"active": True}}

        def fetch_ohlcv(self, symbol, timeframe, limit, since=None):
            calls.append(timeframe)
            times = pd.date_range(end="2026-11-30", periods=220, freq="W-MON", tz="UTC")
            return [[int(value.timestamp() * 1000), 100, 102, 99, 101, 1000] for value in times]

    service = RegimeBotService(client_factory=lambda *_: WeeklyClient(),
                               now_factory=lambda: pd.Timestamp("2026-12-08T00:00:00Z"))
    request = LiveMarketRequest("kucoinfutures", "swap", "BTC/USDT:USDT", "7D", (), limit=220)
    frames = service.fetch_frames(request)
    assert calls == ["1w"]
    assert set(frames) == {"1w"}
    assert len(frames["1w"]) == 220


def test_profile_provenance_records_actual_plan_and_old_snapshots_still_replay():
    scanner = MarketScanner()
    request = ScanRequest("kucoinfutures", profile_id="intraday_15m_daily")
    provenance = scanner._provenance(request)
    assert provenance["profile_id"] == "intraday_15m_daily"
    assert provenance["timeframe_profile"]["plan"]["highest_timeframe"] == "1d"
    assert asdict(request)["profile_id"] == "intraday_15m_daily"
    archive = ReplayStore(SignalStore(":memory:"))
    snapshot = deepcopy(archive.get(capture(archive)))
    snapshot["request"].pop("profile_id")  # The v2.3 archive shape.
    payload = {key: value for key, value in snapshot.items() if key not in {"snapshot_id", "frame_data"}}
    snapshot["snapshot_id"] = sha256(canonical_json(payload).encode()).hexdigest()
    result = replay_snapshot(snapshot)
    assert result["passed"]
    assert result["signal_matches"] and result["qualification_matches"]


def test_engine_rejects_equivalent_feature_frames_instead_of_double_counting():
    frames = {"15m": make_trend("15min"), "1h": make_trend("1h"), "60m": make_trend("1h")}
    with pytest.raises(ValueError, match="Duplicate or equivalent"):
        RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames=frames, execution_timeframe="15m")
