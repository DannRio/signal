from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest
from fastapi.testclient import TestClient
from test_regime_bot import make_breakout_frame, make_trend

from signal_bot import machine_cli
from signal_bot.api import _download_frames, _live_request, _scan_payload, create_app
from signal_bot.config import RegimeBotConfig
from signal_bot.decision_explanations import explain_decision, explain_scan_report
from signal_bot.engine import RegimeSignalEngine
from signal_bot.models import to_dict
from signal_bot.storage import SignalStore


def breakout():
    return RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames={"15m": make_breakout_frame().iloc[:261]}, execution_timeframe="15m")


def stages(explanation):
    return {row["id"]: row for row in explanation["stages"]}


def test_catalog_is_authenticated_and_does_not_need_market_access(monkeypatch):
    monkeypatch.setenv("SIGNAL_API_KEY", "profile-test-key")
    client = TestClient(create_app(store=SignalStore(":memory:")))
    assert client.get("/v1/strategy/profiles").status_code == 401
    result = client.get("/v1/strategy/profiles", headers={"X-API-Key": "profile-test-key"})
    assert result.status_code == 200
    profiles = {row["id"]: row for row in result.json()["profiles"]}
    assert profiles["intraday_30m"]["plan"]["holding"]["maximum_hours"] == 48
    assert profiles["intraday_15m_weekly"]["plan"]["timeframes"][-1]["minimum_history_days"] == 1540
    assert result.json()["strategy"]["execution_enabled"] is False


@pytest.mark.parametrize("route", ["/v1/strategy/preview", "/v1/scan", "/v1/market-snapshot", "/v1/backtest/live"])
@pytest.mark.parametrize("selection", [
    {"execution_timeframe": "1M"},
    {"context_timeframes": "1h,60m"},
    {"context_timeframes": "1h,4h,1w,7D"},
    {"profile_id": "intraday_30m", "execution_timeframe": "15m"},
])
def test_invalid_selection_rejected_before_fetch(route, selection):
    class NoHistory:
        def download_bundle(self, **kwargs):
            pytest.fail("Invalid selection reached history network boundary")

    client = TestClient(create_app(store=SignalStore(":memory:"), history_service=NoHistory()))
    result = client.post(route, json={"symbol": "BTC/USDT", "symbols": ["BTC/USDT"], **selection})
    assert result.status_code == 422
    assert any(word in result.json()["detail"].lower() for word in ("monthly", "duplicate", "conflict"))


def test_preview_scan_live_and_history_resolve_the_same_weekly_identity():
    payload = {"symbol": "BTC/USDT", "execution_timeframe": "15m", "context_timeframes": "1h,4h,7D", "start": "2020-01-01", "end": "2025-01-01"}
    assert _scan_payload(payload).context_timeframes == ("1h", "4h", "1w")
    assert _live_request(payload).context_timeframes == ("1h", "4h", "1w")

    class Capture:
        def download_bundle(self, **kwargs):
            return kwargs

    assert _download_frames(Capture(), payload)["timeframes"] == ("15m", "1h", "4h", "1w")
    request = _scan_payload({"profile_id": "intraday_30m"})
    assert request.execution_timeframe == "30m"
    assert request.context_timeframes == ("1h", "4h")


def test_cli_profile_preview_is_offline_and_does_not_create_database(tmp_path, capsys):
    database = tmp_path / "unused.db"
    assert machine_cli.main(["--db", str(database), "profiles", "--profile", "intraday_30m"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["profile"]["execution_timeframe"] == "30m"
    assert result["plan"]["holding"]["maximum_hours"] == 48
    assert not database.exists()
    args = machine_cli.build_parser().parse_args(["scan", "--profile", "intraday_30m", "--symbols", "BTC/USDT"])
    assert machine_cli._scan_request(args).execution_timeframe == "30m"


def test_candle_only_long_is_not_mislabeled_as_actionable():
    signal = to_dict(breakout())
    assert signal["action"] == "long"
    before = json.dumps(signal, sort_keys=True)
    result = explain_decision(signal, RegimeBotConfig(), ("15m",))
    assert result["outcome"] == "signal_only"
    assert stages(result)["execution"]["status"] == "not_checked"
    assert stages(result)["setup"]["status"] == "passed"
    assert result["rule_alignment_is_probability"] is False
    assert json.dumps(signal, sort_keys=True) == before


def test_failed_context_stops_explanation_before_setup():
    signal = RegimeSignalEngine().analyze(symbol="BTC/USDT:USDT", frames={"15m": make_breakout_frame().iloc[:261], "1d": make_trend("1D", bars=20)}, execution_timeframe="15m")
    result = explain_decision(to_dict(signal), RegimeBotConfig(), ("15m", "1d"))
    assert result["outcome"] == "no_trade"
    assert stages(result)["data"]["status"] == "blocked"
    assert stages(result)["setup"]["status"] == "not_evaluated"


def test_explanation_preserves_quote_block_and_historical_expiry():
    signal = to_dict(breakout())
    qualification = {"status": "blocked", "actionable": False, "blocked_reasons": ["Quote expired"], "valid_until": "2024-01-01T00:00:00+00:00"}
    result = explain_decision(signal, RegimeBotConfig(), ("15m",), qualification)
    assert result["outcome"] == "blocked"
    assert stages(result)["execution"]["detail"] == "Quote expired"
    assert result["valid_until"] == qualification["valid_until"]
    assert signal["action"] == "long"


def test_risk_rejection_keeps_confirmed_setup_separate():
    signal = breakout()
    signal = replace(signal, action="watch_long", entry_plan=None, warnings=("Entry plan rejected: stop is too wide",))
    result = explain_decision(to_dict(signal), RegimeBotConfig(), ("15m",))
    assert stages(result)["setup"]["status"] == "passed"
    assert stages(result)["risk"]["status"] == "blocked"
    assert result["outcome"] == "watch_long"


def test_failed_qualification_cannot_be_promoted_by_stale_actionable_flag():
    result = explain_decision(to_dict(breakout()), RegimeBotConfig(), ("15m",),
                              {"status": "failed", "actionable": True, "contract_plan": {"contracts": 1},
                               "valid_until": "2099-01-01T00:00:00Z", "error": "Qualification interrupted"})
    assert result["outcome"] == "failed"
    assert stages(result)["execution"]["status"] == "failed"


@pytest.mark.parametrize("qualification", [None, {"status": "analyzed", "actionable": True, "contract_plan": {"contracts": 1}, "valid_until": "2099-01-01T00:00:00Z"}])
def test_incomplete_contexts_cannot_be_promoted_by_confirmed_action(qualification):
    result = explain_decision(to_dict(breakout()), RegimeBotConfig(), ("15m", "1h", "4h"), qualification)
    assert result["outcome"] == "blocked"
    assert stages(result)["data"]["status"] == "blocked"
    assert stages(result)["risk"]["status"] == "not_evaluated"


def test_confirmed_action_without_plan_does_not_claim_risk_passed():
    signal = to_dict(replace(breakout(), entry_plan=None))
    result = explain_decision(signal, RegimeBotConfig(), ("15m",))
    assert result["outcome"] == "blocked"
    assert stages(result)["risk"]["status"] == "blocked"


def test_scan_explanation_uses_recorded_config_and_never_promotes_old_decision():
    config = RegimeBotConfig()
    recorded = replace(config, signals=replace(config.signals, minimum_consensus=.77))
    signal = to_dict(breakout())
    report = {"provenance": {"engine_config": asdict(recorded)}, "items": [
        {"signal": signal, "status": "analyzed", "actionable": True, "contract_plan": {"contracts": 1}, "valid_until": "2024-01-01T00:00:00+00:00"}
    ]}
    result = explain_scan_report(report)
    explanation = result["items"][0]["decision_explanation"]
    assert "77%" in stages(explanation)["alignment"]["detail"]
    assert explanation["valid_until"] == report["items"][0]["valid_until"]
    assert "observation time" in stages(explanation)["execution"]["detail"]
    assert "decision_explanation" not in report["items"][0]
    legacy = explain_scan_report({"items": report["items"]})["items"][0]["decision_explanation"]
    assert legacy["timeframes"][0]["weight"] is None
    assert any("configuration is unavailable" in line for line in legacy["limits"])


def test_analyze_monthly_key_is_rejected_without_lowercase_collision():
    client = TestClient(create_app(store=SignalStore(":memory:")))
    response = client.post("/v1/analyze", json={"symbol": "BTC/USDT", "execution_timeframe": "1m", "frames": {"1m": [], "1M": []}})
    assert response.status_code == 422
    assert "monthly" in response.json()["detail"].lower()


@pytest.mark.parametrize("alias", [" 15m ", "15M", "15m "])
def test_analyze_does_not_overwrite_frames_before_validation(alias):
    frame = make_breakout_frame().iloc[:261].copy()
    frame["timestamp"] = frame["timestamp"].astype(str)
    candles = frame.to_dict("records")
    client = TestClient(create_app(store=SignalStore(":memory:")))
    response = client.post("/v1/analyze", json={"symbol": "BTC/USDT", "execution_timeframe": "15m", "frames": {"15m": candles[:5], alias: candles}})
    assert response.status_code == 422
