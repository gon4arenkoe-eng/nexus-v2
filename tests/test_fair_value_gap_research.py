from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from apps.core.application.fair_value_gap import (
    FairValueGapContext,
    FairValueGapResearchStrategy,
)
from apps.core.application.single_leg_sizing import SingleLegNotionalAllocation
from apps.core.application.strategy_portfolio import (
    RESEARCH_STRATEGY_CATALOG,
    StrategyRuntime,
    StrategySemanticParity,
)
from apps.core.domain.intents import TradeIntent, TradeIntentKind, TradeSide
from apps.core.domain.portfolio_risk import (
    PortfolioRiskDecisionState,
    PortfolioRiskReason,
    PortfolioRiskSnapshot,
    PortfolioRiskState,
    RiskObservationState,
)
from apps.core.domain.strategy_portfolio import (
    StrategyActivationState,
    StrategyEvaluationContext,
    StrategyRuntimeMode,
)
from apps.core.ports.venue_account import (
    VenueAccountObservationState,
    VenueAccountState,
    VenueBalance,
)
from apps.intelligence.domain.market_context import (
    CandleObservation,
    ObservationMetadata,
)
from packages.contracts.identities import (
    AccountId,
    AssetClass,
    InstrumentId,
    InstrumentType,
    VenueId,
)
from packages.contracts.market_structure import InstrumentDefinition
from scripts.phase14_postgres_candidate import _risk_engine


AS_OF = datetime(2026, 11, 10, 12, tzinfo=UTC)
INTERVAL = timedelta(minutes=5)
INSTRUMENT = InstrumentId(
    venue_id=VenueId("BINGX"),
    native_symbol="BTCUSDT",
    instrument_type=InstrumentType.PERPETUAL,
    asset_class=AssetClass.CRYPTO,
)
ACCOUNT = AccountId(venue_id=INSTRUMENT.venue_id, value=1)
STRATEGY = FairValueGapResearchStrategy(
    user_id=7, account_id=ACCOUNT, instrument_id=INSTRUMENT
)


class ResearchAllocation:
    def allocate(
        self, intent: TradeIntent, context: StrategyEvaluationContext
    ) -> TradeIntent:
        return intent


RUNTIME = StrategyRuntime(
    catalog=RESEARCH_STRATEGY_CATALOG, allocation=ResearchAllocation()
)


def _context(closes: tuple[Decimal, ...]) -> FairValueGapContext:
    candles = []
    for index, close in enumerate(closes):
        close_time = AS_OF - (len(closes) - index - 1) * INTERVAL
        candles.append(CandleObservation(
            instrument_id=INSTRUMENT,
            open=close + Decimal("0.2"),
            high=close + Decimal("0.5"),
            low=close - Decimal("0.5"),
            close=close,
            volume=Decimal("1000"),
            metadata=ObservationMetadata(
                source="phase14-synthetic-fixture",
                schema_version="v1",
                event_time=close_time,
                ingestion_time=close_time,
                freshness_limit=INTERVAL,
                provenance="simulated",
            ),
        ))
    return FairValueGapContext(
        user_id=7,
        observed_at=AS_OF,
        features={},
        candles=tuple(candles),
        candle_interval=INTERVAL,
    )


@pytest.fixture
def downtrend() -> FairValueGapContext:
    # The 80-candle input from the Phase 14 legacy signal comparison.
    return _context(tuple(
        (Decimal(140) - Decimal(40) * index / 79).quantize(
            Decimal("0.000001")
        )
        for index in range(80)
    ))


def _intent(context: StrategyEvaluationContext) -> TradeIntent | None:
    return RUNTIME.evaluate(
        plugin=STRATEGY, context=context, mode=StrategyRuntimeMode.BACKTEST
    ).intent


def test_shared_legacy_input_matches_direction_and_levels(
    downtrend: FairValueGapContext,
) -> None:
    backtest, shadow = StrategySemanticParity(RUNTIME).assert_equivalent(
        plugin=STRATEGY,
        context=downtrend,
        left_mode=StrategyRuntimeMode.BACKTEST,
        right_mode=StrategyRuntimeMode.SHADOW,
    )
    intent = backtest.intent
    assert intent is not None and intent == shadow.intent
    assert backtest.manifest.activation_state is (
        StrategyActivationState.RESEARCH_ONLY
    )
    module = (
        Path(__file__).resolve().parents[1]
        / "apps/core/application/fair_value_gap.py"
    )
    source = module.read_bytes().replace(b"\r\n", b"\n")
    assert backtest.manifest.artifact_hash == (
        "sha256:" + sha256(source).hexdigest()
    )
    assert intent.kind is TradeIntentKind.OPEN
    assert intent.user_id == downtrend.user_id
    leg, = intent.legs
    assert leg.account_id == ACCOUNT and leg.instrument_id == INSTRUMENT
    assert leg.side is TradeSide.SELL and leg.quantity is None
    assert intent.metadata["entry_price"] == "100"
    assert intent.metadata["stop_loss"] == "101.505"
    assert intent.metadata["take_profit"] == "98.50240484"
    assert intent.metadata["confidence"] == "0.75"


def test_bullish_gap_emits_buy_with_matching_protection() -> None:
    context = _context(tuple(
        Decimal("100") + Decimal("0.51") * index for index in range(10)
    ))
    intent = _intent(context)
    assert intent is not None
    assert intent.legs[0].side is TradeSide.BUY
    assert intent.metadata["entry_price"] == "104.59"
    assert intent.metadata["stop_loss"] == "103.0491"
    assert intent.metadata["take_profit"] == "106.1514"


@pytest.mark.parametrize("step", ["0", "-2"])
def test_no_eligible_gap_emits_no_intent(step: str) -> None:
    context = _context(tuple(
        Decimal("140") + Decimal(step) * index for index in range(10)
    ))
    assert _intent(context) is None


def test_waits_for_candle_availability(
    downtrend: FairValueGapContext,
) -> None:
    observed_at = AS_OF - timedelta(seconds=1)
    assert _intent(replace(downtrend, observed_at=observed_at)) is None

    last = downtrend.candles[-1]
    late_candle = replace(last, metadata=replace(
        last.metadata, ingestion_time=AS_OF + timedelta(seconds=1)
    ))
    context = replace(
        downtrend, candles=downtrend.candles[:-1] + (late_candle,)
    )
    assert _intent(context) is None


def test_requires_contiguous_current_history(
    downtrend: FairValueGapContext,
) -> None:
    candles = downtrend.candles
    assert _intent(replace(downtrend, candles=candles[-9:])) is None
    assert _intent(replace(
        downtrend, candles=candles[:-2] + candles[-1:]
    )) is None
    assert _intent(replace(
        downtrend, candles=candles[:-2] + candles[-1:] * 2
    )) is None
    assert _intent(replace(
        downtrend, observed_at=AS_OF + INTERVAL
    )) is None
    previous = candles[-3]
    suspect = replace(previous, metadata=replace(
        previous.metadata, outlier_count=1
    ))
    assert _intent(replace(
        downtrend, candles=candles[:-3] + (suspect,) + candles[-2:]
    )) is None


def test_intent_is_repeatable_and_scoped(
    downtrend: FairValueGapContext,
) -> None:
    intent = _intent(downtrend)
    assert intent is not None
    retry = replace(downtrend, observed_at=AS_OF + timedelta(seconds=1))
    assert _intent(retry) == intent

    another_account = replace(ACCOUNT, value=2)
    other = RUNTIME.evaluate(
        plugin=FairValueGapResearchStrategy(
            user_id=downtrend.user_id,
            account_id=another_account,
            instrument_id=INSTRUMENT,
        ),
        context=downtrend,
        mode=StrategyRuntimeMode.BACKTEST,
    ).intent
    assert other is not None and other.intent_id != intent.intent_id

    with pytest.raises(ValueError, match="user mismatch"):
        _intent(replace(downtrend, user_id=8))

    wrong_instrument = replace(INSTRUMENT, native_symbol="ETHUSDT")
    wrong_candle = replace(
        downtrend.candles[-2], instrument_id=wrong_instrument
    )
    with pytest.raises(ValueError, match="instruments must match"):
        _intent(replace(
            downtrend,
            candles=downtrend.candles[:-2]
            + (wrong_candle, downtrend.candles[-1]),
        ))


@pytest.fixture
def allocation(downtrend: FairValueGapContext) -> SingleLegNotionalAllocation:
    return SingleLegNotionalAllocation(
        user_id=downtrend.user_id,
        account=VenueAccountState(
            account_id=ACCOUNT,
            state=VenueAccountObservationState.CURRENT,
            observed_at=AS_OF,
            balances=(VenueBalance(
                asset="USDT",
                total=Decimal("10000"),
                available=Decimal("10000"),
            ),),
        ),
        instrument=InstrumentDefinition(
            instrument_id=INSTRUMENT,
            price_increment=Decimal("0.01"),
            quantity_increment=Decimal("0.001"),
            settlement_currency="USDT",
        ),
        reference_candle=downtrend.candles[-1],
        position_fraction=Decimal("0.10"),
        balance_max_age=INTERVAL,
    )


@pytest.mark.parametrize("leverage", [5, 10])
def test_shared_signal_is_sized_before_portfolio_risk(
    downtrend: FairValueGapContext,
    allocation: SingleLegNotionalAllocation,
    leverage: int,
) -> None:
    runtime = StrategyRuntime(
        catalog=RESEARCH_STRATEGY_CATALOG, allocation=allocation
    )
    result = runtime.evaluate(
        plugin=STRATEGY,
        context=downtrend,
        mode=StrategyRuntimeMode.SHADOW,
    )
    assert result.intent is not None
    assert result.manifest.activation_state is (
        StrategyActivationState.RESEARCH_ONLY
    )
    request = allocation.build_risk_request(
        result.intent,
        downtrend,
        leverage=Decimal(leverage),
        available_liquidity_notional=Decimal("100000"),
        expected_slippage_bps=Decimal("1"),
        correlation_cluster="CRYPTO-MAJOR",
    )
    leg, = request.legs
    assert request.intent_id == result.intent.intent_id
    assert request.user_id == downtrend.user_id
    assert leg.account_id == ACCOUNT and leg.instrument_id == INSTRUMENT
    assert leg.side is TradeSide.SELL and leg.quantity == Decimal("10")
    assert leg.mark_price == Decimal("100")
    assert leg.leverage == Decimal(leverage)
    decision = _risk_engine().evaluate(
        request=request,
        snapshot=PortfolioRiskSnapshot(
            user_id=request.user_id,
            observation_state=RiskObservationState.CURRENT,
            trading_state=PortfolioRiskState.ACTIVE,
            equity=Decimal("10000"),
            daily_start_equity=Decimal("10000"),
            rolling_peak_equity=Decimal("10000"),
            exposures=(),
            observed_at=AS_OF,
        ),
    )
    assert decision.projected_gross_exposure == Decimal("1000")
    if leverage == 5:
        assert decision.state is PortfolioRiskDecisionState.APPROVED
    else:
        assert decision.state is PortfolioRiskDecisionState.BLOCKED
        assert decision.reasons == (PortfolioRiskReason.LEVERAGE,)


def test_quantity_uses_available_balance_and_rounds_down_exactly(
    downtrend: FairValueGapContext,
    allocation: SingleLegNotionalAllocation,
) -> None:
    intent = _intent(downtrend)
    assert intent is not None
    account = replace(allocation.account, balances=(VenueBalance(
        asset="USDT",
        total=Decimal("10000"),
        available=Decimal("99.999999999999999"),
    ),))
    policy = replace(
        allocation,
        account=account,
        instrument=replace(
            allocation.instrument, quantity_increment=Decimal("0.01")
        ),
    )
    with localcontext(prec=6):
        sized = policy.allocate(intent, downtrend)
    assert sized is not None and sized.legs[0].quantity == Decimal("0.09")
    assert policy.allocate(sized, downtrend) == sized
    too_large = replace(sized, legs=(replace(
        sized.legs[0], quantity=Decimal("0.1")
    ),))
    assert policy.allocate(too_large, downtrend) is None


@pytest.mark.parametrize(
    ("state", "observed_at"),
    [
        (VenueAccountObservationState.STALE, AS_OF),
        (VenueAccountObservationState.CURRENT, AS_OF - 2 * INTERVAL),
        (VenueAccountObservationState.CURRENT, AS_OF + INTERVAL),
    ],
)
def test_sizing_requires_current_account_data(
    downtrend: FairValueGapContext,
    allocation: SingleLegNotionalAllocation,
    state: VenueAccountObservationState,
    observed_at: datetime,
) -> None:
    intent = _intent(downtrend)
    assert intent is not None
    policy = replace(
        allocation,
        account=replace(
            allocation.account, state=state, observed_at=observed_at
        ),
    )
    assert policy.allocate(intent, downtrend) is None


def test_sizing_rejects_missing_balance_and_foreign_account(
    downtrend: FairValueGapContext,
    allocation: SingleLegNotionalAllocation,
) -> None:
    intent = _intent(downtrend)
    assert intent is not None
    no_balance = replace(
        allocation, account=replace(allocation.account, balances=())
    )
    assert no_balance.allocate(intent, downtrend) is None
    foreign = replace(intent, legs=(replace(
        intent.legs[0], account_id=replace(ACCOUNT, value=2)
    ),))
    with pytest.raises(ValueError, match="account or instrument mismatch"):
        allocation.allocate(foreign, downtrend)


def test_risk_request_revalidates_the_reference_price(
    downtrend: FairValueGapContext,
    allocation: SingleLegNotionalAllocation,
) -> None:
    intent = _intent(downtrend)
    assert intent is not None
    sized = allocation.allocate(intent, downtrend)
    assert sized is not None
    price = allocation.reference_candle
    unavailable = replace(price, metadata=replace(
        price.metadata, ingestion_time=AS_OF + timedelta(seconds=1)
    ))
    policy = replace(allocation, reference_candle=unavailable)
    with pytest.raises(ValueError, match="valid allocated opening intent"):
        policy.build_risk_request(
            sized,
            downtrend,
            leverage=Decimal("5"),
            available_liquidity_notional=Decimal("100000"),
            expected_slippage_bps=Decimal("1"),
            correlation_cluster="CRYPTO-MAJOR",
        )
