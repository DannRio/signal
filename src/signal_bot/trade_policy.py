"""Versioned position management shared by historical and paper adapters.

The policy decides what to close and how stops change. Adapters supply the
observations and own persistence/funding. OHLC stops win ambiguous bars; quoted
exits use the observed executable price. Neither mode reconstructs an unknown
path or promises an exchange fill.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import Any

from .futures import ContractSpec
from .futures_research import (
    FuturesResearchError,
    closing_chunks,
    contract_bounds,
    decimal_value,
    round_step,
    rounded_fill,
)
from .models import PositionSide


@dataclass(frozen=True)
class TradePolicy:
    version: str = "scale_out_v1"
    target: int = 1
    take_profit_1_fraction: float = 0.25
    take_profit_2_fraction: float = 0.35
    trailing_atr_multiple: float = 2.0
    max_holding_bars: int = 96
    bullish_score: float = 35.0
    bearish_score: float = -35.0

    def __post_init__(self) -> None:
        if self.version not in {"full_target_v1", "scale_out_v1"}:
            raise ValueError("Unknown trade policy version.")
        if (
            isinstance(self.target, bool)
            or not isinstance(self.target, int)
            or self.target not in (1, 2, 3)
        ):
            raise ValueError("target must be 1, 2 or 3.")
        first = decimal_value(
            self.take_profit_1_fraction, "take_profit_1_fraction", positive=True
        )
        second = decimal_value(
            self.take_profit_2_fraction, "take_profit_2_fraction", positive=True
        )
        if first + second >= 1:
            raise ValueError("Partial take-profit fractions must sum to less than one.")
        decimal_value(
            self.trailing_atr_multiple, "trailing_atr_multiple", positive=True
        )
        if (
            isinstance(self.max_holding_bars, bool)
            or not isinstance(self.max_holding_bars, int)
            or self.max_holding_bars < 1
        ):
            raise ValueError("max_holding_bars must be a positive integer.")
        if not (
            math.isfinite(self.bearish_score)
            and math.isfinite(self.bullish_score)
            and self.bearish_score < self.bullish_score
        ):
            raise ValueError("Regime score thresholds must be finite and ordered.")

    @classmethod
    def from_config(cls, config: Any) -> TradePolicy:
        risk, signals = config.risk, config.signals
        return cls(
            take_profit_1_fraction=risk.take_profit_1_fraction,
            take_profit_2_fraction=risk.take_profit_2_fraction,
            trailing_atr_multiple=risk.trailing_atr_multiple,
            max_holding_bars=risk.max_holding_bars,
            bullish_score=signals.bullish_score,
            bearish_score=signals.bearish_score,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> TradePolicy:
        if not isinstance(payload, Mapping):
            raise ValueError("trade policy must be an object.")
        return cls(**dict(payload))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TradeState:
    side: str
    entry: Decimal
    stop: Decimal
    targets: tuple[Decimal, Decimal, Decimal]
    original_quantity: Decimal
    remaining_quantity: Decimal
    highest_high: Decimal
    lowest_low: Decimal
    bars_held: int = 0
    tp1_filled: bool = False
    tp2_filled: bool = False
    tp1_processed: bool = False
    tp2_processed: bool = False
    pending_regime_exit: bool = False
    pending_time_exit: bool = False

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> TradeState:
        values = dict(payload)
        for name in (
            "entry",
            "stop",
            "original_quantity",
            "remaining_quantity",
            "highest_high",
            "lowest_low",
        ):
            values[name] = decimal_value(
                values[name], name, positive=name != "remaining_quantity"
            )
        values["targets"] = tuple(
            decimal_value(value, "target", positive=True) for value in values["targets"]
        )
        return cls(**values)

    def __post_init__(self) -> None:
        PositionSide(self.side)
        if (
            len(self.targets) != 3
            or self.remaining_quantity < 0
            or self.remaining_quantity > self.original_quantity
        ):
            raise ValueError("Invalid trade-state quantities or target count.")
        if (
            isinstance(self.bars_held, bool)
            or not isinstance(self.bars_held, int)
            or self.bars_held < 0
        ):
            raise ValueError("bars_held must be a nonnegative integer.")

    def to_dict(self) -> dict[str, Any]:
        return {
            key: str(value)
            if isinstance(value, Decimal)
            else [str(item) for item in value]
            if key == "targets"
            else value
            for key, value in asdict(self).items()
        }


@dataclass(frozen=True)
class ExitFill:
    quantity: Decimal
    price: Decimal
    gross_pnl: Decimal
    fee: Decimal
    reason: str
    at_close: bool = False
    contracts: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            name: str(value) if isinstance(value, Decimal) else value
            for name, value in asdict(self).items()
        }


@dataclass(frozen=True)
class PolicyStep:
    state: TradeState
    fills: tuple[ExitFill, ...] = ()
    skipped: tuple[dict[str, Any], ...] = ()
    limitations: tuple[str, ...] = ()


def fill_accounting(
    side: str | PositionSide, entry: Any, price: Any, quantity: Any, fee_rate: Any
) -> tuple[Decimal, Decimal]:
    quantity = decimal_value(quantity, "fill quantity", positive=True)
    entry, price = (
        decimal_value(entry, "entry", positive=True),
        decimal_value(price, "fill price", positive=True),
    )
    fee = decimal_value(fee_rate, "fee rate")
    if fee < 0:
        raise ValueError("fee_rate cannot be negative.")
    gross = (
        (price - entry)
        * quantity
        * (1 if PositionSide(side) == PositionSide.LONG else -1)
    )
    return gross, price * quantity * fee


def targets_from_entry(
    side: str | PositionSide,
    entry: Any,
    stop: Any,
    ratios: tuple[Any, Any, Any],
    spec: ContractSpec | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    entry, stop = (
        decimal_value(entry, "entry", positive=True),
        decimal_value(stop, "stop", positive=True),
    )
    long = PositionSide(side) == PositionSide.LONG
    distance = entry - stop if long else stop - entry
    if distance <= 0:
        raise ValueError("Stop must be beyond the entry in the loss direction.")
    targets = tuple(
        entry
        + (1 if long else -1)
        * decimal_value(ratio, "target R", positive=True)
        * distance
        for ratio in ratios
    )
    if spec is not None:
        targets = tuple(
            round_step(value, spec.tick_size, up=not long) for value in targets
        )
    if min(targets) <= 0 or not (
        entry < targets[0] < targets[1] < targets[2]
        if long
        else targets[2] < targets[1] < targets[0] < entry
    ):
        raise ValueError(
            "Targets collapse or are not valid positive prices after rounding."
        )
    return targets


def is_opposite_regime(
    side: str | PositionSide, regime: Any, score: Any, policy: TradePolicy
) -> bool:
    if policy.version == "full_target_v1":
        return False
    if score is None or not math.isfinite(float(score)):
        raise ValueError("A regime decision requires a finite score.")
    if PositionSide(side) == PositionSide.LONG:
        return (
            str(regime) in {"bearish", "strong_bearish"}
            or float(score) <= policy.bearish_score
        )
    return (
        str(regime) in {"bullish", "strong_bullish"}
        or float(score) >= policy.bullish_score
    )


def execution_price(
    raw: Any,
    side: str,
    *,
    fee_rate: Any = 0,
    slippage_rate: Any = 0,
    spec: ContractSpec | None = None,
) -> Decimal:
    del fee_rate
    price = decimal_value(raw, "raw exit price", positive=True)
    slip = decimal_value(slippage_rate, "slippage rate")
    if not 0 <= slip < 1:
        raise ValueError("slippage_rate must be in [0, 1).")
    if spec is not None:
        return rounded_fill(
            price, PositionSide(side), is_entry=False, slippage_rate=slip, spec=spec
        )
    return price * (Decimal(1) - slip if side == "long" else Decimal(1) + slip)


def _exit(
    state: TradeState,
    raw: Decimal,
    quantity: Decimal,
    reason: str,
    *,
    fee_rate: Any,
    slippage_rate: Any,
    spec: ContractSpec | None,
    at_close: bool = False,
) -> tuple[TradeState, tuple[ExitFill, ...]]:
    price = execution_price(raw, state.side, slippage_rate=slippage_rate, spec=spec)
    quantity = min(quantity, state.remaining_quantity)
    counts = (
        closing_chunks(spec, quantity / spec.contract_size, price)
        if spec is not None
        else (quantity,)
    )
    fills = []
    for count in counts:
        base = count * spec.contract_size if spec is not None else count
        gross, fee = fill_accounting(state.side, state.entry, price, base, fee_rate)
        fills.append(
            ExitFill(
                base,
                price,
                gross,
                fee,
                reason,
                at_close,
                count if spec is not None else None,
            )
        )
    return replace(
        state, remaining_quantity=state.remaining_quantity - quantity
    ), tuple(fills)


def _partial(
    state: TradeState,
    raw: Decimal,
    fraction: float,
    reason: str,
    *,
    fee_rate: Any,
    slippage_rate: Any,
    spec: ContractSpec | None,
) -> tuple[TradeState, tuple[ExitFill, ...], dict[str, Any] | None]:
    quantity = min(
        state.original_quantity * Decimal(str(fraction)), state.remaining_quantity
    )
    if spec is not None:
        count = min(
            state.remaining_quantity / spec.contract_size,
            round_step(quantity / spec.contract_size, spec.lot_size, up=False),
        )
        quantity = count * spec.contract_size
        price = execution_price(raw, state.side, slippage_rate=slippage_rate, spec=spec)
        remaining = (state.remaining_quantity - quantity) / spec.contract_size
        minimum, _ = contract_bounds(spec, price)
        try:
            closing_chunks(spec, count, price)
            if remaining and remaining < minimum:
                raise FuturesResearchError(
                    "unplaceable_contract_exit",
                    "Partial would leave a below-minimum remainder.",
                )
        except FuturesResearchError as exc:
            return (
                state,
                (),
                {
                    "reason": reason,
                    "code": exc.code,
                    "requested_contracts": str(count),
                    "remaining_contracts": str(
                        state.remaining_quantity / spec.contract_size
                    ),
                },
            )
    changed, fills = _exit(
        state,
        raw,
        quantity,
        reason,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        spec=spec,
    )
    return changed, fills, None


def _levels(
    state: TradeState,
    policy: TradePolicy,
    *,
    open: Decimal,
    high: Decimal,
    low: Decimal,
    quote: bool,
    fee_rate: Any,
    slippage_rate: Any,
    spec: ContractSpec | None,
) -> PolicyStep:
    long = state.side == "long"
    cost = {"fee_rate": fee_rate, "slippage_rate": slippage_rate, "spec": spec}
    if state.pending_time_exit or state.pending_regime_exit:
        reason = "time_stop" if state.pending_time_exit else "regime_flip"
        state, fills = _exit(state, open, state.remaining_quantity, reason, **cost)
        return PolicyStep(state, fills)
    stop_hit = low <= state.stop if long else high >= state.stop
    if stop_hit:
        raw = (
            open if quote else min(open, state.stop) if long else max(open, state.stop)
        )
        reason = "stop_loss" if not state.tp1_filled else "trailing_or_break_even_stop"
        state, fills = _exit(state, raw, state.remaining_quantity, reason, **cost)
        return PolicyStep(state, fills)
    if policy.version == "full_target_v1":
        target = state.targets[policy.target - 1]
        if high >= target if long else low <= target:
            state, fills = _exit(
                state,
                open if quote else target,
                state.remaining_quantity,
                f"take_profit_{policy.target}",
                **cost,
            )
            return PolicyStep(state, fills)
        return PolicyStep(state)
    fills, skipped = [], []
    for index, fraction in (
        (0, policy.take_profit_1_fraction),
        (1, policy.take_profit_2_fraction),
    ):
        target = state.targets[index]
        processed = state.tp1_processed if index == 0 else state.tp2_processed
        hit = high >= target if long else low <= target
        if not hit or processed or state.remaining_quantity <= 0:
            continue
        state, partials, skip = _partial(
            state,
            open if quote else target,
            fraction,
            f"take_profit_{index + 1}",
            **cost,
        )
        fills.extend(partials)
        if skip:
            skipped.append(skip)
        if index == 0:
            state = replace(
                state,
                tp1_processed=True,
                tp1_filled=bool(partials),
                stop=state.entry if partials else state.stop,
            )
        else:
            state = replace(state, tp2_processed=True, tp2_filled=bool(partials))
    if state.remaining_quantity > 0 and (
        high >= state.targets[2] if long else low <= state.targets[2]
    ):
        state, final = _exit(
            state,
            open if quote else state.targets[2],
            state.remaining_quantity,
            "take_profit_3",
            **cost,
        )
        fills.extend(final)
    return PolicyStep(state, tuple(fills), tuple(skipped))


def advance_context(
    state: TradeState,
    policy: TradePolicy,
    *,
    high: Any,
    low: Any,
    atr: Any = None,
    regime: Any = None,
    score: Any = None,
    bars_held: int | None = None,
    spec: ContractSpec | None = None,
) -> TradeState:
    """Apply known closed-bar context; any new stop affects later observations."""
    count = state.bars_held + 1 if bars_held is None else bars_held
    if count < state.bars_held:
        raise ValueError("Closed-bar management cannot move backwards.")
    state = replace(
        state,
        highest_high=max(
            state.highest_high, decimal_value(high, "high", positive=True)
        ),
        lowest_low=min(state.lowest_low, decimal_value(low, "low", positive=True)),
        bars_held=count,
    )
    if policy.version == "full_target_v1" or state.remaining_quantity <= 0:
        return state
    if count >= policy.max_holding_bars:
        return replace(state, pending_time_exit=True)
    if state.tp2_filled:
        value = decimal_value(atr, "closed-bar ATR", positive=True)
        stop = (
            max(
                state.stop,
                state.highest_high - Decimal(str(policy.trailing_atr_multiple)) * value,
            )
            if state.side == "long"
            else min(
                state.stop,
                state.lowest_low + Decimal(str(policy.trailing_atr_multiple)) * value,
            )
        )
        if spec is not None:
            stop = round_step(stop, spec.tick_size, up=state.side == "short")
        state = replace(state, stop=stop)
    if regime is not None or score is not None:
        state = replace(
            state,
            pending_regime_exit=is_opposite_regime(state.side, regime, score, policy),
        )
    return state


def on_bar(
    state: TradeState,
    policy: TradePolicy,
    *,
    open: Any,
    high: Any,
    low: Any,
    close: Any,
    atr: Any = None,
    regime: Any = None,
    score: Any = None,
    fee_rate: Any = 0,
    slippage_rate: Any = 0,
    spec: ContractSpec | None = None,
) -> PolicyStep:
    values = {
        name: decimal_value(value, name, positive=True)
        for name, value in (
            ("open", open),
            ("high", high),
            ("low", low),
            ("close", close),
        )
    }
    if values["high"] < max(values.values()) or values["low"] > min(values.values()):
        raise ValueError("Invalid management OHLC bounds.")
    if state.remaining_quantity <= 0:
        return PolicyStep(state)
    pending = state.pending_regime_exit or state.pending_time_exit
    observed = (
        state
        if pending
        else replace(
            state,
            highest_high=max(state.highest_high, values["high"]),
            lowest_low=min(state.lowest_low, values["low"]),
            bars_held=state.bars_held + 1,
        )
    )
    step = _levels(
        observed,
        policy,
        open=values["open"],
        high=values["high"],
        low=values["low"],
        quote=False,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        spec=spec,
    )
    if step.state.remaining_quantity <= 0:
        return step
    if (
        policy.version == "scale_out_v1"
        and step.state.bars_held >= policy.max_holding_bars
    ):
        changed, fills = _exit(
            step.state,
            values["close"],
            step.state.remaining_quantity,
            "time_stop",
            fee_rate=fee_rate,
            slippage_rate=slippage_rate,
            spec=spec,
            at_close=True,
        )
        return PolicyStep(changed, (*step.fills, *fills), step.skipped)
    changed = advance_context(
        step.state,
        policy,
        high=values["high"],
        low=values["low"],
        atr=atr,
        regime=regime,
        score=score,
        bars_held=step.state.bars_held,
        spec=spec,
    )
    return replace(step, state=changed)


def on_quote(
    state: TradeState,
    policy: TradePolicy,
    *,
    price: Any,
    fee_rate: Any = 0,
    slippage_rate: Any = 0,
    spec: ContractSpec | None = None,
    elapsed_bars: int | None = None,
) -> PolicyStep:
    price = decimal_value(price, "executable quote", positive=True)
    if state.remaining_quantity <= 0:
        return PolicyStep(state)
    if elapsed_bars is not None:
        if (
            isinstance(elapsed_bars, bool)
            or not isinstance(elapsed_bars, int)
            or elapsed_bars < 0
        ):
            raise ValueError("elapsed_bars must be a nonnegative integer.")
        state = replace(
            state,
            bars_held=max(state.bars_held, elapsed_bars),
            pending_time_exit=state.pending_time_exit
            or (
                policy.version == "scale_out_v1"
                and elapsed_bars >= policy.max_holding_bars
            ),
        )
    state = replace(
        state,
        highest_high=max(state.highest_high, price),
        lowest_low=min(state.lowest_low, price),
    )
    return _levels(
        state,
        policy,
        open=price,
        high=price,
        low=price,
        quote=True,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        spec=spec,
    )
