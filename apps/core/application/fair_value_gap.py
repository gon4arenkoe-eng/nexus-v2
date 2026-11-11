"""Research-only market-structure signal for the archived FVG scenario."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from apps.core.domain.intents import (
    TradeIntent,
    TradeIntentKind,
    TradeIntentShape,
    TradeLegIntent,
    TradeSide,
)
from apps.core.domain.strategy_portfolio import StrategyEvaluationContext
from apps.intelligence.domain.market_context import (
    CandleObservation,
    DataQualityState,
)
from packages.contracts.identities import AccountId, InstrumentId


_MIN_CANDLES = 10
_UPPER_BAND = Decimal("1.01")
_LOWER_BAND = Decimal("0.99")


@dataclass(frozen=True, slots=True)
class FairValueGapContext(StrategyEvaluationContext):
    """Closed candles in ascending order with event time at candle close."""

    candles: tuple[CandleObservation, ...]
    candle_interval: timedelta

    def __post_init__(self) -> None:
        StrategyEvaluationContext.__post_init__(self)
        if not isinstance(self.candles, tuple) or not all(
            isinstance(candle, CandleObservation) for candle in self.candles
        ):
            raise ValueError("candles must be a tuple of CandleObservation")
        if not isinstance(self.candle_interval, timedelta) or (
            self.candle_interval <= timedelta(0)
        ):
            raise ValueError("candle_interval must be positive")


class FairValueGapResearchStrategy:
    """Turn a confirmed three-candle gap into an unallocated intent."""

    strategy_id = "family:liquidity_microstructure"
    version = "0.2.0-research"

    def __init__(
        self,
        *,
        user_id: int,
        account_id: AccountId,
        instrument_id: InstrumentId,
    ) -> None:
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
        ):
            raise ValueError("user_id must be a positive integer")
        if not isinstance(account_id, AccountId) or not isinstance(
            instrument_id, InstrumentId
        ):
            raise ValueError("canonical account and instrument IDs required")
        if account_id.venue_id != instrument_id.venue_id:
            raise ValueError("account venue must match instrument venue")
        self._user_id = user_id
        self._account_id = account_id
        self._instrument_id = instrument_id

    def evaluate(
        self, context: StrategyEvaluationContext
    ) -> TradeIntent | None:
        if context.user_id != self._user_id:
            raise ValueError("strategy context user mismatch")
        if not isinstance(context, FairValueGapContext):
            raise ValueError("fair value gap requires closed candles")

        window = context.candles[-_MIN_CANDLES:]
        if any(
            candle.instrument_id != self._instrument_id for candle in window
        ):
            raise ValueError("candle and strategy instruments must match")
        if len(window) < _MIN_CANDLES:
            return None
        first, _, last = window[-3:]
        close_time = last.metadata.event_time
        available_at = max(candle.metadata.ingestion_time for candle in window)
        latest_quality = last.metadata.quality_at(context.observed_at)
        if (
            available_at > context.observed_at
            or context.observed_at - close_time >= context.candle_interval
            or latest_quality.state is not DataQualityState.CURRENT
        ):
            return None
        if any(
            later.metadata.event_time - earlier.metadata.event_time
            != context.candle_interval
            for earlier, later in zip(window[:-1], window[1:], strict=True)
        ):
            return None
        if any(
            candle.metadata.quality_at(candle.metadata.ingestion_time).state
            is not DataQualityState.CURRENT
            or not all(
                value.is_finite()
                for value in (
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume,
                )
            )
            for candle in window
        ):
            return None

        if first.high < last.low and last.close <= first.high * _UPPER_BAND:
            side = TradeSide.BUY
            stop_loss = last.low * _LOWER_BAND
            take_profit = first.high * Decimal("1.02")
            confidence = "0.77"
        elif first.low > last.high and last.close >= first.low * _LOWER_BAND:
            side = TradeSide.SELL
            stop_loss = last.high * _UPPER_BAND
            take_profit = first.low * Decimal("0.98")
            confidence = "0.75"
        else:
            return None

        intent_key = json.dumps((
            self.strategy_id,
            self.version,
            self._user_id,
            self._account_id.venue_id.value,
            self._account_id.value,
            self._instrument_id.native_symbol,
            self._instrument_id.instrument_type.value,
            self._instrument_id.asset_class.value,
            str(context.candle_interval),
            close_time.isoformat(),
        ))
        return TradeIntent(
            intent_id=str(uuid5(NAMESPACE_URL, intent_key)),
            user_id=self._user_id,
            strategy=self.strategy_id,
            strategy_version=self.version,
            source="strategy-research",
            kind=TradeIntentKind.OPEN,
            shape=TradeIntentShape.SINGLE_LEG,
            legs=(TradeLegIntent(
                leg_id="entry",
                instrument_id=self._instrument_id,
                account_id=self._account_id,
                side=side,
            ),),
            created_at=available_at,
            metadata={
                "scenario": "fair_value_gap",
                "candle_closed_at": close_time.isoformat(),
                "entry_price": format(last.close.normalize(), "f"),
                "stop_loss": format(stop_loss.normalize(), "f"),
                "take_profit": format(take_profit.normalize(), "f"),
                "confidence": confidence,
            },
        )
