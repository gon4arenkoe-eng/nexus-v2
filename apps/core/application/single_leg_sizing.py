"""Size a single-leg opening intent from an observed account and price."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal, localcontext
from fractions import Fraction

from apps.core.domain.intents import (
    TradeIntent,
    TradeIntentKind,
    TradeIntentShape,
)
from apps.core.domain.portfolio_risk import (
    PortfolioRiskRequest,
    RiskLegCandidate,
)
from apps.core.domain.strategy_portfolio import StrategyEvaluationContext
from apps.core.ports.venue_account import (
    VenueAccountObservationState,
    VenueAccountState,
)
from apps.intelligence.domain.market_context import (
    CandleObservation,
    DataQualityState,
)
from packages.contracts.market_structure import InstrumentDefinition
from packages.contracts.primitives import (
    require_non_negative_decimal,
    require_positive_decimal,
)


@dataclass(frozen=True, slots=True)
class SingleLegNotionalAllocation:
    """Allocate a configured fraction of available settlement balance."""

    user_id: int
    account: VenueAccountState
    instrument: InstrumentDefinition
    reference_candle: CandleObservation
    position_fraction: Decimal
    balance_max_age: timedelta

    def __post_init__(self) -> None:
        if (
            isinstance(self.user_id, bool)
            or not isinstance(self.user_id, int)
            or self.user_id <= 0
        ):
            raise ValueError("user_id must be a positive integer")
        if not isinstance(self.account, VenueAccountState):
            raise ValueError("account must be a VenueAccountState")
        if not isinstance(self.instrument, InstrumentDefinition):
            raise ValueError("instrument must be an InstrumentDefinition")
        if not isinstance(self.reference_candle, CandleObservation):
            raise ValueError("reference_candle must be a CandleObservation")
        instrument_id = self.instrument.instrument_id
        if instrument_id != self.reference_candle.instrument_id:
            raise ValueError("reference candle instrument mismatch")
        if self.account.account_id.venue_id != instrument_id.venue_id:
            raise ValueError("account and instrument venue mismatch")
        if self.instrument.contract_multiplier != Decimal("1"):
            raise ValueError("sizing requires quantity in base asset units")
        require_positive_decimal(
            self.reference_candle.close, field_name="reference close price"
        )
        fraction = require_non_negative_decimal(
            self.position_fraction, field_name="position_fraction"
        )
        if fraction > Decimal("1"):
            raise ValueError("position_fraction must be between zero and one")
        if not isinstance(self.balance_max_age, timedelta) or (
            self.balance_max_age <= timedelta(0)
        ):
            raise ValueError("balance_max_age must be a positive timedelta")

    def allocate(
        self, intent: TradeIntent, context: StrategyEvaluationContext
    ) -> TradeIntent | None:
        if intent.user_id != self.user_id or context.user_id != self.user_id:
            raise ValueError("allocation user mismatch")
        if (
            intent.kind is not TradeIntentKind.OPEN
            or intent.shape is not TradeIntentShape.SINGLE_LEG
        ):
            return None
        leg, = intent.legs
        if (
            leg.account_id != self.account.account_id
            or leg.instrument_id != self.instrument.instrument_id
        ):
            raise ValueError("allocation account or instrument mismatch")

        now = context.observed_at
        age = now - self.account.observed_at
        price = self.reference_candle
        price_quality = price.metadata.quality_at(now)
        if (
            intent.created_at > now
            or self.account.state is not VenueAccountObservationState.CURRENT
            or not timedelta(0) <= age <= self.balance_max_age
            or price.metadata.ingestion_time > now
            or price_quality.state is not DataQualityState.CURRENT
        ):
            return None

        balance = next(
            (
                item
                for item in self.account.balances
                if item.asset == self.instrument.settlement_currency
            ),
            None,
        )
        if balance is None or balance.available <= 0:
            return None

        # Floor the exact budget in whole size increments.
        increment = self.instrument.quantity_increment
        step = Fraction(increment)
        budget = Fraction(balance.available) * Fraction(self.position_fraction)
        count = budget // (Fraction(price.close) * step)
        if count == 0:
            return None
        if leg.quantity is not None:
            existing_count = Fraction(leg.quantity) / step
            if existing_count.denominator == 1 and existing_count <= count:
                return intent
            return None

        units = Decimal(count)
        precision = (
            len(units.as_tuple().digits) + len(increment.as_tuple().digits)
        )
        with localcontext(prec=precision):
            quantity = units * increment
        return replace(intent, legs=(replace(leg, quantity=quantity),))

    def build_risk_request(
        self,
        intent: TradeIntent,
        context: StrategyEvaluationContext,
        *,
        leverage: Decimal,
        available_liquidity_notional: Decimal,
        expected_slippage_bps: Decimal,
        correlation_cluster: str,
    ) -> PortfolioRiskRequest:
        """Carry the allocated quantity and reference price into risk."""

        leg = intent.legs[0]
        quantity = leg.quantity
        currency = self.instrument.settlement_currency
        if (
            quantity is None
            or currency is None
            or self.allocate(intent, context) is None
        ):
            raise ValueError("risk requires a valid allocated opening intent")
        return PortfolioRiskRequest(
            intent_id=intent.intent_id,
            user_id=intent.user_id,
            shape=intent.shape,
            strategy=intent.strategy,
            legs=(RiskLegCandidate(
                leg_id=leg.leg_id,
                account_id=leg.account_id,
                instrument_id=leg.instrument_id,
                side=leg.side,
                quantity=quantity,
                reduce_only=False,
                mark_price=self.reference_candle.close,
                settlement_currency=currency,
                correlation_cluster=correlation_cluster,
                available_liquidity_notional=available_liquidity_notional,
                expected_slippage_bps=expected_slippage_bps,
                leverage=leverage,
            ),),
        )
