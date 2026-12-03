from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pandas as pd
import pytest
from test_paper import NOW, SYMBOL, snapshot

from signal_bot.backtest import RegimeBacktester, _Position
from signal_bot.config import RegimeBotConfig
from signal_bot.engine import RegimeSignalEngine
from signal_bot.futures import ContractSpec
from signal_bot.futures_research import FundingSettlement
from signal_bot.models import PositionSide, SetupType
from signal_bot.paper import PaperPolicy, PaperTracker
from signal_bot.storage import SignalStore
from signal_bot.trade_policy import (
    TradePolicy,
    TradeState,
    advance_context,
    on_bar,
    on_quote,
)


def state(side="long"):
    long = side == "long"
    return TradeState(
        side,
        Decimal(100),
        Decimal(98 if long else 102),
        tuple(Decimal(value) for value in ((102, 104, 106) if long else (98, 96, 94))),
        Decimal(10),
        Decimal(10),
        Decimal(100),
        Decimal(100),
    )


def tracker(tmp_path, *, policy=None):
    now = [NOW]
    store = SignalStore(tmp_path / "shared-policy.db")
    paper = PaperTracker(
        store,
        policy=policy
        or PaperPolicy.from_config(RegimeBotConfig(), fee_bps=0, slippage_bps=0),
        now_factory=lambda: now[0],
    )
    return paper, now, store


def open_position(paper, *, side="long", contracts=10):
    report = snapshot(side=side, contracts=contracts)
    report["items"][0]["signal"].update(
        regime="bullish" if side == "long" else "bearish",
        score=50 if side == "long" else -50,
        confidence=80,
        setup_type="breakout",
    )
    result = paper.process_scan(report)
    assert result["opened"] == 1, result
    return paper.positions()[0]


@pytest.mark.parametrize("side", ["long", "short"])
def test_shared_quote_and_bar_policy_match_on_unambiguous_path(side):
    policy = TradePolicy()
    spec = ContractSpec(SYMBOL, "1", "1", "0.1")
    quoted, barred = state(side), state(side)
    levels = (102, 104, 102) if side == "long" else (98, 96, 98)
    previous = 100
    quoted_fills, bar_fills = [], []
    for count, price in enumerate(levels, start=1):
        high, low = max(previous, price), min(previous, price)
        a = on_quote(
            quoted, policy, price=price, elapsed_bars=count, fee_rate="0.001", spec=spec
        )
        b = on_bar(
            barred,
            policy,
            open=previous,
            high=high,
            low=low,
            close=price,
            atr=1,
            fee_rate="0.001",
            spec=spec,
        )
        quoted = a.state
        if quoted.remaining_quantity:
            quoted = advance_context(
                quoted, policy, high=high, low=low, atr=1, bars_held=count, spec=spec
            )
        barred = b.state
        quoted_fills.extend(a.fills)
        bar_fills.extend(b.fills)
        assert quoted == barred
        previous = price
    assert quoted.remaining_quantity == 0
    assert [
        (fill.quantity, fill.price, fill.fee, fill.reason) for fill in quoted_fills
    ] == [(fill.quantity, fill.price, fill.fee, fill.reason) for fill in bar_fills]
    assert [fill.contracts for fill in quoted_fills] == [
        Decimal(2),
        Decimal(3),
        Decimal(5),
    ]


def test_quote_jump_uses_observed_price_and_bar_uses_disclosed_target_levels():
    spec = ContractSpec(SYMBOL, "1", "1", "0.1")
    quoted = on_quote(state(), TradePolicy(), price=106, fee_rate="0.001", spec=spec)
    barred = on_bar(
        state(),
        TradePolicy(),
        open=100,
        high=106,
        low=99,
        close=106,
        atr=1,
        fee_rate="0.001",
        spec=spec,
    )
    assert [fill.price for fill in quoted.fills] == [Decimal(106)] * 3
    assert [fill.price for fill in barred.fills] == [
        Decimal(102),
        Decimal(104),
        Decimal(106),
    ]
    assert (
        sum(fill.quantity for fill in quoted.fills)
        == sum(fill.quantity for fill in barred.fills)
        == 10
    )


def test_shared_policy_skips_invalid_partial_without_break_even_or_fractional_lot():
    spec = ContractSpec(SYMBOL, "1", "1", "0.1", min_contracts="3")
    result = on_quote(state(), TradePolicy(), price=102, spec=spec)
    assert result.fills == ()
    assert result.state.stop == 98
    assert result.state.remaining_quantity == 10
    assert result.state.tp1_processed and not result.state.tp1_filled
    assert result.skipped[0]["requested_contracts"] == "2"
    next_step = on_quote(result.state, TradePolicy(), price=104, spec=spec)
    assert [fill.contracts for fill in next_step.fills] == [Decimal(3)]
    assert next_step.state.remaining_quantity == 7


@pytest.mark.parametrize("side", ["long", "short"])
def test_backtest_and_paper_share_partial_fills_stops_costs_and_remaining_contracts(
    tmp_path, side
):
    base = RegimeBotConfig()
    config = replace(base, risk=replace(base.risk, fee_bps=10, slippage_bps=5))
    paper, now, _ = tracker(
        tmp_path, policy=PaperPolicy.from_config(config, observation_mode="closed_bars")
    )
    original = open_position(paper, side=side)
    spec = ContractSpec(**original["contract_spec"])
    managed = TradeState.from_dict(original["management_state"])
    position = _Position(
        side=PositionSide(side),
        setup_type=SetupType.BREAKOUT,
        signal_time=NOW,
        entry_time=NOW,
        entry_price=float(managed.entry),
        initial_stop=float(managed.stop),
        stop=float(managed.stop),
        target1=float(managed.targets[0]),
        target2=float(managed.targets[1]),
        target3=float(managed.targets[2]),
        original_quantity=float(managed.original_quantity),
        remaining_quantity=float(managed.remaining_quantity),
        initial_risk=original["initial_risk_amount"],
        opening_fee=original["entry_fee"],
        accumulated_fees=original["entry_fee"],
        highest_high=float(managed.entry),
        lowest_low=float(managed.entry),
        contract_spec=spec,
        original_contracts=Decimal(str(original["contracts"])),
        remaining_contracts=Decimal(str(original["contracts"])),
        exit_policy=TradePolicy.from_config(config),
    )
    historical = RegimeBacktester(RegimeSignalEngine(config))
    equity = 10000 - original["entry_fee"]
    bars = (
        (
            (100, 102.2, 99, 102.1),
            (102.1, 104.3, 101.9, 104.2),
            (103, 103.5, 102.2, 102.7),
        )
        if side == "long"
        else ((100, 101, 97.8, 97.9), (97.9, 98.1, 95.7, 95.8), (97, 97.8, 96.5, 97.3))
    )
    completed = None
    for index, values in enumerate(bars):
        started = NOW + timedelta(minutes=15 * index)
        now[0] = started + timedelta(minutes=15)
        row = dict(zip(("open", "high", "low", "close"), values, strict=True))
        outcome = paper.observe_closed_bar(
            SYMBOL,
            timeframe="15m",
            open_time=started,
            **row,
            atr=1,
            regime="bullish" if side == "long" else "bearish",
            score=50 if side == "long" else -50,
        )[0]
        position, equity, completed = historical._manage_position(
            position=position,
            row=pd.Series({**row, "atr": 1}),
            timestamp=started,
            bar_close=now[0],
            equity=equity,
            fee_rate=0.001,
            slippage_rate=0.0005,
        )
        if position is not None:
            assert float(position.remaining_contracts) == outcome["remaining_contracts"]
            assert position.stop == outcome["stop_loss"]
    assert completed is not None
    closed = paper.positions()[0]
    assert closed["status"] == "closed"
    assert closed["original_contracts"] == 10
    assert closed["remaining_contracts"] == 0
    assert closed["entry_regime"] == ("bullish" if side == "long" else "bearish")
    assert closed["entry_score"] == (50 if side == "long" else -50)
    assert closed["initial_risk_amount"] == original["initial_risk_amount"]
    assert closed["reserved_risk"] == 0
    assert closed["pnl_before_funding"] == pytest.approx(completed.net_pnl)
    assert closed["entry_fee"] + closed["exit_fee"] == pytest.approx(completed.fees)
    assert paper.summary()["cash_equity_including_verified_funding"] == pytest.approx(
        equity
    )
    assert [fill["contracts"] for fill in closed["exit_fills"]] == [
        fill["contracts"] for fill in completed.exit_fills
    ]


def test_unified_paper_partial_state_and_policy_survive_restart(tmp_path):
    paper, now, store = tracker(tmp_path)
    original = open_position(paper)
    now[0] += timedelta(seconds=15)
    first = paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])[0]
    assert first["remaining_contracts"] == 8
    assert first["stop_loss"] == 100
    assert first["initial_reserved_risk"] == original["initial_reserved_risk"]
    assert first["reserved_risk"] == pytest.approx(
        original["initial_reserved_risk"] * 0.8
    )
    restored = PaperTracker.open_existing(
        SignalStore(store.path), now_factory=lambda: now[0]
    )
    assert restored.policy.exit_policy == "scale_out_v1"
    now[0] += timedelta(seconds=15)
    second = restored.observe_quote(SYMBOL, bid=104, ask=104, quote_timestamp=now[0])[0]
    assert second["remaining_contracts"] == 5
    assert [Decimal(fill["contracts"]) for fill in second["exit_fills"]] == [
        Decimal(2),
        Decimal(3),
    ]
    assert restored.summary()[
        "cash_equity_including_verified_funding"
    ] == pytest.approx(10000.16)


def test_old_serialized_account_and_open_position_keep_full_target_policy(tmp_path):
    paper, now, store = tracker(
        tmp_path, policy=PaperPolicy(fee_bps=0, slippage_bps=0, target=2)
    )
    original = open_position(paper)
    new_keys = {
        "exit_policy",
        "take_profit_1_fraction",
        "take_profit_2_fraction",
        "take_profit_1_r",
        "take_profit_2_r",
        "take_profit_3_r",
        "trailing_atr_multiple",
        "max_holding_bars",
        "bullish_score",
        "bearish_score",
        "maximum_daily_loss_percent",
        "maximum_drawdown_percent",
    }
    with store._connection() as connection:
        row = connection.execute("SELECT payload_json FROM paper_positions").fetchone()
        payload = json.loads(row["payload_json"])
        payload["policy"] = {
            key: value
            for key, value in payload["policy"].items()
            if key not in new_keys
        }
        payload.pop("management_state")
        payload.pop("exit_policy_version")
        connection.execute(
            "UPDATE paper_positions SET payload_json=?", (json.dumps(payload),)
        )
        connection.execute(
            "UPDATE paper_accounts SET policy_json=?", (json.dumps(payload["policy"]),)
        )
    restored = PaperTracker.open_existing(
        SignalStore(store.path), now_factory=lambda: now[0]
    )
    assert restored.policy.exit_policy == "full_target_v1"
    now[0] += timedelta(seconds=15)
    first = restored.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])[0]
    assert first["status"] == "open"
    assert first["remaining_contracts"] == original["contracts"]
    assert first["stop_loss"] == 98
    now[0] += timedelta(seconds=15)
    second = restored.observe_quote(SYMBOL, bid=104, ask=104, quote_timestamp=now[0])[0]
    assert second["status"] == "closed"
    assert len(second["exit_fills"]) == 1
    assert second["exit_policy_version"] == "full_target_v1"
    assert "exit_policy" not in second["policy"]


def test_legacy_entry_only_uses_its_selected_target_and_preserves_costs(tmp_path):
    policy = PaperPolicy(fee_bps=10, slippage_bps=5, target=2)
    paper, now, _ = tracker(tmp_path, policy=policy)
    report = snapshot()
    report["items"][0]["contract_plan"].update(
        take_profit_1=None, take_profit_3="unused"
    )
    assert paper.process_scan(report)["opened"] == 1
    position = paper.positions()[0]
    assert position["entry_price"] == 100.05
    assert position["target_price"] == 104
    now[0] += timedelta(seconds=15)
    closed = paper.observe_quote(SYMBOL, bid=104, ask=104, quote_timestamp=now[0])[0]
    # Same adverse sell rounding and one full exit as the original legacy path.
    assert closed["exit_price"] == 103.94
    expected = (103.94 - 100.05) * 0.1 - (103.94 + 100.05) * 0.1 * 0.001
    assert closed["pnl_before_funding"] == pytest.approx(expected)


def test_quote_context_updates_trailing_only_after_close_and_never_retroactively_fills(
    tmp_path,
):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(),
            fee_bps=0,
            slippage_bps=0,
            maximum_observation_gap_seconds=1200,
        ),
    )
    open_position(paper)
    now[0] += timedelta(seconds=15)
    paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])
    now[0] += timedelta(seconds=15)
    before = paper.observe_quote(SYMBOL, bid=104, ask=104, quote_timestamp=now[0])[0]
    assert before["stop_loss"] == 100
    now[0] = NOW + timedelta(minutes=15)
    contextual = paper.observe_context(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        high=104,
        low=99,
        close=103,
        atr=1,
        regime="bullish",
        score=50,
    )[0]
    assert contextual["status"] == "open"
    assert contextual["remaining_contracts"] == 5
    assert contextual["stop_loss"] == 102
    assert len(contextual["exit_fills"]) == 2
    assert (
        paper.observe_context(
            SYMBOL,
            timeframe="15m",
            open_time=NOW,
            high=104,
            low=99,
            close=103,
            atr=1,
            regime="bullish",
            score=50,
        )
        == []
    )
    now[0] += timedelta(seconds=1)
    closed = paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "trailing_or_break_even_stop"


def test_regime_context_and_holding_limit_exit_at_next_observed_executable_quote(
    tmp_path,
):
    policy = PaperPolicy.from_config(
        RegimeBotConfig(),
        fee_bps=0,
        slippage_bps=0,
        maximum_observation_gap_seconds=1200,
    )
    paper, now, _ = tracker(tmp_path, policy=policy)
    open_position(paper)
    now[0] = NOW + timedelta(minutes=15)
    paper.observe_context(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        high=101,
        low=99,
        close=100,
        atr=1,
        regime="bearish",
        score=-50,
    )
    assert paper.positions()[0]["status"] == "open"
    now[0] += timedelta(seconds=1)
    closed = paper.observe_quote(SYMBOL, bid=99.5, ask=99.6, quote_timestamp=now[0])[0]
    assert closed["exit_reason"] == "regime_flip"
    assert closed["exit_price"] == 99.5


def test_holding_limit_needs_no_fabricated_bar_fill(tmp_path):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(),
            fee_bps=0,
            slippage_bps=0,
            max_holding_bars=1,
            maximum_observation_gap_seconds=1200,
        ),
    )
    open_position(paper)
    now[0] = NOW + timedelta(minutes=15)
    paper.observe_context(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        high=101,
        low=99,
        close=100,
        atr=1,
        regime="bullish",
        score=50,
    )
    now[0] = NOW + timedelta(minutes=15, seconds=2)
    closed = paper.observe_quote(SYMBOL, bid=99.8, ask=99.9, quote_timestamp=now[0])[0]
    assert closed["exit_reason"] == "time_stop"
    assert closed["exit_price"] == 99.8
    assert closed["exit_at"] == now[0].isoformat()


def test_boundary_quotes_wait_for_context_then_use_only_a_new_executable_quote(
    tmp_path,
):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(),
            fee_bps=0,
            slippage_bps=0,
            maximum_observation_gap_seconds=1200,
        ),
    )
    original = open_position(paper)
    now[0] = NOW + timedelta(minutes=14, seconds=55)
    paper.observe_quote(SYMBOL, bid=100, ask=100, quote_timestamp=now[0])
    now[0] = NOW + timedelta(minutes=15, seconds=1)
    assert paper.quote_context_due(SYMBOL)
    assert not paper.quote_context_ready(SYMBOL)
    pending = paper.observe_quote(SYMBOL, bid=106, ask=106, quote_timestamp=now[0])[0]
    assert pending["status"] == "open"
    assert pending["awaiting_exit_context"] is True
    assert pending["exit_fills"] == []
    assert pending["remaining_contracts"] == original["contracts"]
    assert (
        pending["last_quote_timestamp"]
        == (NOW + timedelta(minutes=14, seconds=55)).isoformat()
    )
    now[0] += timedelta(seconds=3)
    paper.observe_context(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        high=101,
        low=99,
        close=100,
        atr=1,
        regime="bearish",
        score=-50,
    )
    assert not paper.quote_context_due(SYMBOL)
    assert paper.quote_context_ready(SYMBOL)
    assert (
        paper.observe_quote(
            SYMBOL, bid=106, ask=106, quote_timestamp=now[0] - timedelta(seconds=2)
        )
        == []
    )
    assert paper.positions()[0]["exit_fills"] == []
    now[0] += timedelta(seconds=1)
    closed = paper.observe_quote(SYMBOL, bid=99, ask=99, quote_timestamp=now[0])[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "regime_flip"
    assert closed["exit_price"] == 99
    assert len(closed["exit_fills"]) == 1
    evidence = paper.observations(original["position_id"])
    assert any(
        row["payload"].get("decision_deferred") == "awaiting_closed_management_context"
        for row in evidence
    )


def test_context_wait_does_not_extend_frozen_quote_coverage(tmp_path):
    paper, now, store = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(),
            fee_bps=0,
            slippage_bps=0,
            maximum_observation_gap_seconds=900,
        ),
    )
    original = open_position(paper)
    now[0] = NOW + timedelta(minutes=14, seconds=59)
    paper.observe_quote(SYMBOL, bid=100, ask=100, quote_timestamp=now[0])
    now[0] = NOW + timedelta(minutes=15, seconds=1)
    assert not paper.quote_context_ready(SYMBOL)
    assert paper.positions()[0]["status"] == "open"
    restored = PaperTracker.open_existing(
        SignalStore(store.path), now_factory=lambda: now[0]
    )
    assert restored.positions()[0]["awaiting_exit_context"] is True
    now[0] = NOW + timedelta(minutes=29, seconds=59)
    assert not restored.quote_context_ready(SYMBOL)
    assert restored.positions()[0]["status"] == "open"
    now[0] += timedelta(seconds=1)
    assert not restored.quote_context_ready(SYMBOL)
    unresolved = restored.positions()[0]
    assert unresolved["status"] == "unresolved"
    assert unresolved["unresolved_reason"] == "exit_context_lag_exceeded"
    assert unresolved["reserved_risk"] == original["reserved_risk"]
    assert unresolved["pnl_before_funding"] is None


def test_missing_regime_cannot_qualify_a_new_closed_context(tmp_path):
    paper, now, _ = tracker(tmp_path)
    original = open_position(paper)
    now[0] += timedelta(minutes=15)
    result = paper.observe_context(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        high=101,
        low=99,
        close=100,
        atr=1,
    )[0]
    assert result["status"] == "unresolved"
    assert result["unresolved_reason"] == "exit_policy_evidence_missing"
    assert result["last_policy_close"] == original["last_policy_close"]
    assert result["exit_fills"] == []


@pytest.mark.parametrize(
    "regime,score",
    [
        (None, None),
        ("unknown", 50),
        ("bullish", None),
        ("bullish", float("nan")),
        ("bullish", True),
    ],
)
def test_reconciliation_cannot_omit_or_fabricate_closed_regime_decisions(
    tmp_path, regime, score
):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(),
            fee_bps=0,
            slippage_bps=0,
            maximum_observation_gap_seconds=1200,
        ),
    )
    position = open_position(paper)
    now[0] += timedelta(minutes=15, seconds=2)
    paper.mark_monitoring_gap(reason="Missing closed management decision")
    before = paper.positions()[0]
    evidence_before = paper.observations(position["position_id"])
    with pytest.raises(ValueError, match="does not bridge"):
        paper.reconcile_position(
            position["position_id"],
            source="incomplete fixture",
            reason="Attempted recovery",
            observations=[
                {
                    "kind": "closed_context",
                    "open_time": NOW.isoformat(),
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "atr": 1,
                    "regime": regime,
                    "score": score,
                },
                {
                    "kind": "quote",
                    "quote_timestamp": (now[0] - timedelta(seconds=1)).isoformat(),
                    "bid": 106,
                    "ask": 106,
                },
            ],
        )
    assert paper.positions()[0] == before
    assert paper.observations(position["position_id"]) == evidence_before
    assert paper.summary()["closed_pnl_before_funding"] == 0


def test_funding_uses_actual_remaining_quantity_before_same_time_partial_orders(
    tmp_path,
):
    paper, now, _ = tracker(tmp_path)
    position = open_position(paper)
    now[0] = NOW + timedelta(seconds=15)
    paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])
    now[0] = NOW + timedelta(seconds=20)
    paper.observe_quote(SYMBOL, bid=102, ask=102, quote_timestamp=now[0])
    amounts = []
    for seconds in (10, 15, 16):
        settlement = FundingSettlement(
            NOW + timedelta(seconds=seconds),
            Decimal(".001"),
            Decimal(100),
            "historical test mark/rate",
        )
        amounts.append(
            paper.apply_funding(position["position_id"], settlement)["cashflow"]
        )
    assert amounts == pytest.approx([-0.01, -0.01, -0.008])
    assert paper.positions()[0]["verified_funding_cashflow"] == pytest.approx(-0.028)
    assert paper.summary()["funding_complete"] is False


@pytest.mark.parametrize(
    "limit_name,expected_reason",
    [
        ("maximum_daily_loss_percent", "daily_loss_limit"),
        ("maximum_drawdown_percent", "drawdown_limit"),
    ],
)
def test_loss_pause_survives_restart_and_manual_resume_is_audited(
    tmp_path, limit_name, expected_reason
):
    policy = PaperPolicy(
        assumed_equity=100,
        fee_bps=0,
        slippage_bps=0,
        maximum_open_risk_percent=10,
        **{limit_name: 1.0},
    )
    paper, now, store = tracker(tmp_path, policy=policy)
    open_position(paper, contracts=100)
    now[0] += timedelta(seconds=15)
    paper.observe_quote(SYMBOL, bid=98, ask=98, quote_timestamp=now[0])
    assert paper.controls()["paused"] is True
    assert paper.controls()["reason"] == expected_reason
    restored = PaperTracker.open_existing(
        SignalStore(store.path), now_factory=lambda: now[0]
    )
    assert restored.controls()["paused"] is True
    rejected = restored.process_scan(snapshot(symbol="ETH/USDT:USDT", now=now[0]))
    assert rejected["events"][0]["reason"] == "admission_paused"
    with pytest.raises(ValueError, match="reason"):
        restored.resume_admissions(reason="")
    resumed = restored.resume_admissions(
        reason="Reviewed loss and explicitly reset the guard reference"
    )
    assert resumed["paused"] is False
    assert resumed["manual_resumes"] == 1
    assert resumed["all_time_high_water_equity"] == "100.0"
    assert any(
        event["kind"] == "admissions_resumed" for event in restored.control_events()
    )
    assert restored.summary()["closed_pnl_before_funding"] == pytest.approx(-2)
    now[0] += timedelta(seconds=15)
    assert (
        restored.process_scan(snapshot(symbol="ETH/USDT:USDT", now=now[0]))["opened"]
        == 1
    )


@pytest.mark.parametrize(
    "version,expected_pnl", [("full_target_v1", 0.2), ("scale_out_v1", 0.16)]
)
def test_sourced_reconciliation_replays_missing_quotes_without_erasing_original_uncertainty(
    tmp_path, version, expected_pnl
):
    paper, now, _ = tracker(
        tmp_path, policy=PaperPolicy(exit_policy=version, fee_bps=0, slippage_bps=0)
    )
    position = open_position(paper)
    now[0] += timedelta(seconds=120)
    paper.mark_monitoring_gap(reason="process interruption")
    observations = [
        {
            "kind": "quote",
            "quote_timestamp": (NOW + timedelta(seconds=seconds)).isoformat(),
            "bid": price,
            "ask": price,
        }
        for seconds, price in ((30, 102), (60, 104), (90, 100))
    ]
    reconciled = paper.reconcile_position(
        position["position_id"],
        observations=observations,
        source="captured quote archive fixture",
        reason="Replay complete missing observation interval",
    )
    assert reconciled["status"] == "closed"
    assert reconciled["pnl_before_funding"] == pytest.approx(expected_pnl)
    assert reconciled["unresolved_reason"] == "process interruption"
    audit = next(
        item
        for item in paper.observations(position["position_id"])
        if item["kind"] == "reconciliation"
    )
    assert audit["payload"]["before"]["status"] == "unresolved"
    assert audit["payload"]["actual_exchange_fill_verified"] is False
    assert audit["payload"]["observations"] == observations
    assert paper.summary()["reserved_risk"] == 0


def test_incomplete_reconciliation_rolls_back_partial_fills_and_cannot_create_profit(
    tmp_path,
):
    paper, now, _ = tracker(tmp_path)
    position = open_position(paper)
    now[0] += timedelta(seconds=120)
    paper.mark_monitoring_gap(reason="missing observations")
    before = paper.positions()[0]
    evidence_before = paper.observations(position["position_id"])
    with pytest.raises(ValueError, match="does not bridge"):
        paper.reconcile_position(
            position["position_id"],
            observations=[
                {
                    "kind": "quote",
                    "quote_timestamp": (NOW + timedelta(seconds=30)).isoformat(),
                    "bid": 102,
                    "ask": 102,
                },
                {
                    "kind": "quote",
                    "quote_timestamp": (NOW + timedelta(seconds=100)).isoformat(),
                    "bid": 104,
                    "ask": 104,
                },
            ],
            source="incomplete fixture",
            reason="Attempted recovery",
        )
    assert paper.positions()[0] == before
    assert paper.observations(position["position_id"]) == evidence_before
    assert paper.summary()["closed_pnl_before_funding"] == 0


def test_conflicting_reconciliation_versions_cannot_select_the_favorable_quote(
    tmp_path,
):
    paper, now, _ = tracker(tmp_path)
    position = open_position(paper)
    now[0] += timedelta(seconds=120)
    paper.mark_monitoring_gap(reason="missing archive")
    before = paper.positions()[0]
    evidence_before = paper.observations(position["position_id"])
    stamp = (NOW + timedelta(seconds=30)).isoformat()
    with pytest.raises(ValueError, match="conflicting evidence"):
        paper.reconcile_position(
            position["position_id"],
            source="conflicting test tape",
            reason="Attempted recovery",
            observations=[
                {"kind": "quote", "quote_timestamp": stamp, "bid": 106, "ask": 106},
                {"kind": "quote", "quote_timestamp": stamp, "bid": 98, "ask": 98},
            ],
        )
    assert paper.positions()[0] == before
    assert paper.observations(position["position_id"]) == evidence_before


def test_administrative_exclusion_does_not_invent_close_pnl_or_release_unknown_risk(
    tmp_path,
):
    paper, now, _ = tracker(tmp_path)
    position = open_position(paper)
    now[0] += timedelta(seconds=120)
    paper.mark_monitoring_gap(reason="missing evidence")
    before = paper.summary()
    excluded = paper.exclude_unresolved(
        position["position_id"],
        source="operator review",
        reason="No recoverable quote history",
    )
    assert excluded["status"] == "excluded_unresolved"
    assert excluded["excluded_from_performance"] is True
    assert excluded["pnl_before_funding"] is None
    assert excluded["exit_price"] is None
    assert paper.summary()["reserved_risk"] == before["reserved_risk"]
    assert paper.summary()["administratively_excluded_positions"] == 1
    admission = paper.process_scan(snapshot(symbol="ETH/USDT:USDT", now=now[0]))
    assert admission["events"][0]["reason"] == "unresolved_portfolio_exposure"
    with pytest.raises(ValueError, match="Unresolved exposure"):
        paper.resume_admissions(reason="Cannot override missing ownership evidence")
    assert any(
        event["kind"] == "position_excluded_unresolved"
        for event in paper.control_events()
    )


def test_loss_pause_does_not_automatically_resume_on_next_utc_day(tmp_path):
    paper, now, store = tracker(
        tmp_path,
        policy=PaperPolicy(
            assumed_equity=100,
            fee_bps=0,
            slippage_bps=0,
            maximum_open_risk_percent=10,
            maximum_daily_loss_percent=1,
        ),
    )
    open_position(paper, contracts=100)
    now[0] += timedelta(seconds=15)
    paper.observe_quote(SYMBOL, bid=98, ask=98, quote_timestamp=now[0])
    now[0] += timedelta(days=1)
    restored = PaperTracker.open_existing(
        SignalStore(store.path), now_factory=lambda: now[0]
    )
    assert restored.controls()["paused"] is True
    assert (
        restored.process_scan(snapshot(symbol="ETH/USDT:USDT", now=now[0]))["events"][
            0
        ]["reason"]
        == "admission_paused"
    )


def test_closed_bar_reconciliation_rejects_missing_bars_and_accepts_complete_source(
    tmp_path,
):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(), fee_bps=0, slippage_bps=0, observation_mode="closed_bars"
        ),
    )
    position = open_position(paper)
    now[0] += timedelta(minutes=30)
    paper.mark_monitoring_gap(reason="bar archive temporarily unavailable")
    first = {
        "kind": "closed_bar",
        "open_time": NOW.isoformat(),
        "open": 100,
        "high": 102,
        "low": 99,
        "close": 102,
        "atr": 1,
        "regime": "bullish",
        "score": 50,
    }
    second = {
        **first,
        "open_time": (NOW + timedelta(minutes=15)).isoformat(),
        "open": 102,
        "high": 103,
        "low": 99,
        "close": 100,
    }
    with pytest.raises(ValueError, match="does not bridge"):
        paper.reconcile_position(
            position["position_id"],
            observations=[second],
            source="incomplete bars",
            reason="Recovery",
        )
    assert paper.positions()[0]["status"] == "unresolved"
    result = paper.reconcile_position(
        position["position_id"],
        observations=[first, second],
        source="complete verified bar fixture",
        reason="Recovery",
    )
    assert result["status"] == "closed"
    assert [Decimal(fill["contracts"]) for fill in result["exit_fills"]] == [
        Decimal(2),
        Decimal(8),
    ]
    assert result["exit_time_resolution"] == "bar_close; intrabar hit time unknown"


def test_funding_inside_a_partial_exit_bar_is_not_assigned_invented_ownership(tmp_path):
    paper, now, _ = tracker(
        tmp_path,
        policy=PaperPolicy.from_config(
            RegimeBotConfig(), fee_bps=0, slippage_bps=0, observation_mode="closed_bars"
        ),
    )
    position = open_position(paper)
    now[0] += timedelta(minutes=15)
    paper.observe_closed_bar(
        SYMBOL,
        timeframe="15m",
        open_time=NOW,
        open=100,
        high=102,
        low=99,
        close=102,
        atr=1,
        regime="bullish",
        score=50,
    )
    event = FundingSettlement(
        NOW + timedelta(minutes=10),
        Decimal(".001"),
        Decimal(100),
        "known rate, unknown intrabar partial timing",
    )
    with pytest.raises(ValueError, match="Intrabar exit timing"):
        paper.apply_funding(position["position_id"], event)
    assert paper.positions()[0]["verified_funding_cashflow"] == 0
