"""Deterministic FVG signal, sizing, execution and ledger replay."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from adapters.bingx.venue import BingXDemoConfig, BingXVenueAdapter
from apps.core.application.execution_coordinator import (
    SingleLegExecutionCoordinator,
)
from apps.core.application.fair_value_gap import (
    FairValueGapContext,
    FairValueGapResearchStrategy,
)
from apps.core.application.legacy_reference_replay import ReplayScenario
from apps.core.application.reconciliation_orchestrator import (
    ReconciliationPassOrchestrator,
)
from apps.core.application.single_leg_sizing import SingleLegNotionalAllocation
from apps.core.application.startup_reconciliation import (
    StartupReconciliationActivationGate,
    StartupReconciliationInput,
)
from apps.core.application.strategy_portfolio import (
    RESEARCH_STRATEGY_CATALOG,
    StrategyRuntime,
    StrategySemanticParity,
)
from apps.core.domain.execution import ExecutionLegPlan, ExecutionPlan
from apps.core.domain.execution_orders import (
    ExecutionOrder,
    ExecutionOrderStatus,
)
from apps.core.domain.intents import TradeIntent
from apps.core.domain.orders import OrderSide, OrderType
from apps.core.domain.portfolio_risk import (
    PortfolioRiskDecisionState,
    PortfolioRiskRequest,
    PortfolioRiskSnapshot,
    PortfolioRiskState,
    RiskObservationState,
)
from apps.core.domain.positions import PositionLegStatus
from apps.core.domain.reconciliation import (
    ReconciliationResultState,
    ReconciliationSourceState,
)
from apps.core.domain.strategy_portfolio import (
    StrategyActivationState,
    StrategyRuntimeMode,
)
from apps.core.ports.venue import (
    VenueOrderRequest,
    VenueOrderState,
    VenuePositionSide,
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
from infra.persistence.application.core_execution import (
    CoreExecutionPersistenceService,
)
from infra.persistence.application.execution_coordinator import (
    SqlAlchemyExecutionCoordinatorStateStore,
)
from infra.persistence.application.filled_entry import (
    FilledEntryPersistenceService,
)
from infra.persistence.application.reconciliation_snapshot import (
    SqlAlchemyLocalReconciliationSnapshotProvider,
)
from infra.persistence.application.replay import ExecutionLedgerReplayService
from infra.persistence.repositories.ledger import ExecutionLedgerRepository
from infra.persistence.session import (
    create_persistence_engine,
    create_session_factory,
)
from packages.contracts.identities import (
    AccountId,
    AssetClass,
    ClientOrderId,
    InstrumentId,
    InstrumentType,
    OrderId,
    VenueId,
    VenueOrderId,
)
from packages.contracts.market_structure import InstrumentDefinition
from scripts import phase14_postgres_candidate as candidate
from scripts.phase14_replay_transport import BingXReplayTransport


MARKET_SHA = "6a85fc3ef8389f59b64e9a09f21a7e515eaeff58adcacd3a197b55d8afb564ec"
RISK_SHA = "d4ff24faa5b36d20b5ea91008237c663e7daf831e3531950b117c0dda1f3cb35"
_SCHEMA = "f5a7c9e1b304"
_FIXTURE_DIR = Path(__file__).with_name("phase14_fvg_fixture")
_LEVERAGE = Decimal("5")


class _VenueScope(TypedDict):
    account_id: AccountId
    instrument_id: InstrumentId


class _Scope(_VenueScope):
    user_id: int


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _fixture(filename: str, expected_sha: str) -> dict[str, Any]:
    payload = (_FIXTURE_DIR / filename).read_bytes().replace(b"\r\n", b"\n")
    _require(
        sha256(payload).hexdigest() == expected_sha,
        f"fixture hash mismatch: {filename}",
    )
    result: dict[str, Any] = json.loads(payload)
    _require(
        result["kind"] == "SIMULATED", f"fixture must be simulated: {filename}"
    )
    return result


def _prepare() -> tuple[
    TradeIntent, PortfolioRiskRequest, datetime, dict[str, Any]
]:
    market = _fixture("market.json", MARKET_SHA)
    risk = _fixture("risk.json", RISK_SHA)
    _require(
        risk["market_input_sha256"] == MARKET_SHA, "fixture linkage mismatch"
    )
    _require(
        market["interval"] == "5m" and len(market["ohlcv"]) == 80,
        "unexpected market fixture",
    )
    as_of = datetime.fromisoformat(market["as_of"])
    interval = timedelta(minutes=5)
    instrument = InstrumentId(
        VenueId("BINGX"),
        market["native_symbol"],
        InstrumentType.PERPETUAL,
        AssetClass.CRYPTO,
    )
    account_id = AccountId(instrument.venue_id, risk["account_value"])
    candles = []
    for timestamp, open_, high, low, close, volume in market["ohlcv"]:
        closed_at = (
            datetime.fromtimestamp(timestamp / 1000, as_of.tzinfo) + interval
        )
        candles.append(
            CandleObservation(
                instrument_id=instrument,
                open=Decimal(open_),
                high=Decimal(high),
                low=Decimal(low),
                close=Decimal(close),
                volume=Decimal(volume),
                metadata=ObservationMetadata(
                    source="phase14-synthetic-fixture",
                    schema_version="v1",
                    event_time=closed_at,
                    ingestion_time=closed_at,
                    freshness_limit=interval,
                    provenance="simulated:" + MARKET_SHA,
                ),
            )
        )
    user_id = risk["user_id"]
    context = FairValueGapContext(
        user_id=user_id,
        observed_at=as_of,
        features={},
        candles=tuple(candles),
        candle_interval=interval,
    )
    available = Decimal(risk["equity_usdt"])
    allocation = SingleLegNotionalAllocation(
        user_id=user_id,
        account=VenueAccountState(
            account_id=account_id,
            state=VenueAccountObservationState.CURRENT,
            observed_at=as_of,
            balances=(VenueBalance("USDT", available, available),),
        ),
        instrument=InstrumentDefinition(
            instrument_id=instrument,
            price_increment=Decimal("0.01"),
            quantity_increment=Decimal("0.001"),
            settlement_currency="USDT",
        ),
        reference_candle=candles[-1],
        position_fraction=Decimal(risk["position_notional_pct"])
        / Decimal("100"),
        balance_max_age=interval,
    )
    runtime = StrategyRuntime(
        catalog=RESEARCH_STRATEGY_CATALOG, allocation=allocation
    )
    backtest, shadow = StrategySemanticParity(runtime).assert_equivalent(
        plugin=FairValueGapResearchStrategy(
            user_id=user_id,
            account_id=account_id,
            instrument_id=instrument,
        ),
        context=context,
        left_mode=StrategyRuntimeMode.BACKTEST,
        right_mode=StrategyRuntimeMode.SHADOW,
    )
    intent = backtest.intent
    if (
        intent is None
        or intent != shadow.intent
        or backtest.manifest.activation_state
        is not StrategyActivationState.RESEARCH_ONLY
    ):
        raise RuntimeError("expected a matching research intent")
    request = allocation.build_risk_request(
        intent,
        context,
        leverage=_LEVERAGE,
        available_liquidity_notional=Decimal(
            risk["available_liquidity_notional_usdt"]
        ),
        expected_slippage_bps=Decimal(risk["expected_slippage_bps"]),
        correlation_cluster="CRYPTO-MAJOR",
    )
    return intent, request, as_of, risk


def _coordinator(
    factory: async_sessionmaker[AsyncSession],
    intent: TradeIntent,
    venue: BingXVenueAdapter,
) -> SingleLegExecutionCoordinator:
    return SingleLegExecutionCoordinator(
        user_id=intent.user_id,
        venue=venue,
        state_store=SqlAlchemyExecutionCoordinatorStateStore(factory),
    )


async def _seed_protections(
    *,
    factory: async_sessionmaker[AsyncSession],
    order: ExecutionOrder,
    user_id: int,
    venue: BingXVenueAdapter,
    transport: BingXReplayTransport,
    stop_price: Decimal,
    take_price: Decimal,
) -> VenueOrderId:
    acknowledgements = await transport.replay.set_stop_loss_take_profit(
        "BTC-USDT",
        "SHORT",
        float(order.requested_quantity),
        stop_loss=float(stop_price),
        take_profit=float(take_price),
    )
    kinds = {
        "STOP_LOSS": (OrderType.STOP_MARKET, stop_price),
        "TAKE_PROFIT": (OrderType.TAKE_PROFIT_MARKET, take_price),
    }
    recorder = FilledEntryPersistenceService(factory)
    stop_id = None
    for item in acknowledgements:
        order_type, trigger = kinds[item["type"]]
        venue_id = VenueOrderId(str(item["result"]["data"]["orderId"]))
        protection = VenueOrderRequest(
            client_order_id=ClientOrderId(
                f"{order.client_order_id}-{item['type']}"
            ),
            account_id=order.account_id,
            instrument_id=order.instrument_id,
            side=OrderSide.BUY,
            quantity=order.requested_quantity,
            order_type=order_type,
            trigger_price=trigger,
            position_side=VenuePositionSide.SHORT,
            reduce_only=False,
        )
        transport.client_order_ids[str(venue_id)] = str(
            protection.client_order_id
        )
        accepted = await venue.get_order(
            account_id=order.account_id,
            instrument_id=order.instrument_id,
            venue_order_id=venue_id,
        )
        if accepted is None or accepted.state is not VenueOrderState.ACCEPTED:
            raise RuntimeError("missing simulated protection acknowledgement")
        await recorder.record_protection(
            user_id=user_id,
            entry_order_id=order.order_id,
            request=protection,
            accepted=accepted,
            observed_at=order.created_at,
        )
        if order_type is OrderType.STOP_MARKET:
            stop_id = venue_id
    if stop_id is None:
        raise RuntimeError("missing simulated stop")
    return stop_id


async def run_replay(database_url: str) -> dict[str, Any]:
    intent, request, now, inputs = _prepare()
    (proposal,) = request.legs
    equity = Decimal(inputs["equity_usdt"])
    risk = candidate._risk_engine().evaluate(
        request=request,
        snapshot=PortfolioRiskSnapshot(
            user_id=intent.user_id,
            observation_state=RiskObservationState.CURRENT,
            trading_state=PortfolioRiskState.ACTIVE,
            equity=equity,
            daily_start_equity=equity,
            rolling_peak_equity=equity,
            exposures=(),
            observed_at=now,
        ),
    )
    _require(
        risk.state is PortfolioRiskDecisionState.APPROVED,
        "portfolio risk blocked replay",
    )
    _require(
        proposal.side.value == "SELL" and proposal.quantity == 10,
        "unexpected sized proposal",
    )
    _require(
        risk.projected_gross_exposure == 1000, "unexpected proposed notional"
    )
    prefix = f"fvg-{intent.intent_id}"
    plan, group, positions, order = candidate.opening_root(
        ExecutionPlan(
            plan_id=f"{prefix}-plan",
            intent_id=intent.intent_id,
            user_id=intent.user_id,
            shape=intent.shape,
            strategy=intent.strategy,
            strategy_version=intent.strategy_version,
            source=intent.source,
            created_at=intent.created_at,
            legs=(
                ExecutionLegPlan(
                    leg_id=proposal.leg_id,
                    order_id=OrderId(f"{prefix}-order"),
                    client_order_id=ClientOrderId(f"{prefix}-client"),
                    account_id=proposal.account_id,
                    instrument_id=proposal.instrument_id,
                    side=proposal.side,
                    quantity=proposal.quantity,
                    order_type=OrderType.MARKET,
                    reduce_only=False,
                ),
            ),
        ),
        group_id=f"{prefix}-group",
    )
    venue_scope: _VenueScope = {
        "account_id": proposal.account_id,
        "instrument_id": proposal.instrument_id,
    }
    scope: _Scope = {"user_id": intent.user_id, **venue_scope}
    transport = BingXReplayTransport(
        ReplayScenario(
            as_of=now,
            contracts=(
                {
                    "symbol": "BTC-USDT",
                    "pricePrecision": 1,
                    "quantityPrecision": 3,
                },
            ),
            market_tickers_24h=(),
            tickers={"BTC-USDT": {"last_price": 100, "bid_price": 99.9}},
            klines={},
            balance={"USDT": float(equity)},
            commission_rate=0.0005,
        ),
        approved_opening_leverage=proposal.leverage,
    )
    venue = BingXVenueAdapter(
        transport=transport,
        config=BingXDemoConfig(allow_demo_writes=True),
        clock=lambda: transport.replay.clock.now(),
    )
    reconciliation = ReconciliationPassOrchestrator(
        candidate.RecordingEvidencePort()
    )
    engine = create_persistence_engine(database_url)
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            schema = await session.scalar(
                text("SELECT version_num FROM alembic_version")
            )
        _require(schema == _SCHEMA, "unexpected replay schema")
        initial = await SqlAlchemyLocalReconciliationSnapshotProvider(
            factory
        ).load(**scope)
        _require(
            not (initial.orders or initial.fills or initial.positions),
            "replay database is not empty",
        )
        startup = await StartupReconciliationActivationGate(
            reconciliation
        ).evaluate(
            (
                StartupReconciliationInput(
                    **scope,
                    source_state=ReconciliationSourceState.CURRENT,
                    observed_at=now,
                    local_orders=initial.orders,
                    local_fills=initial.fills,
                    local_positions=initial.positions,
                    venue_orders=await venue.get_open_orders(**venue_scope),
                    venue_fills=await venue.get_fills(**venue_scope),
                    venue_positions=await venue.get_positions(
                        account_id=proposal.account_id
                    ),
                ),
            )
        )
        _require(
            startup.strategy_execution_allowed,
            "startup reconciliation blocked replay",
        )
        transport.prepare_opening_leverage(
            proposal.instrument_id.native_symbol, VenuePositionSide.SHORT.value
        )
        await CoreExecutionPersistenceService(factory).persist_root(
            plan=plan,
            group=group,
            position_legs=positions,
            order=order,
            recorded_at=now,
        )
        submitted = await _coordinator(factory, intent, venue).execute(
            order, now=now
        )
        _require(
            submitted.order.status is ExecutionOrderStatus.ACCEPTED,
            "expected accepted order",
        )
        _require(
            len(transport.replay.write_events) == 1,
            "unexpected opening submission count",
        )
    finally:
        await engine.dispose()

    engine = create_persistence_engine(database_url)
    try:
        factory = create_session_factory(engine)
        provider = SqlAlchemyLocalReconciliationSnapshotProvider(factory)
        recovered = await _coordinator(factory, intent, venue).execute(
            order, now=now
        )
        _require(
            recovered.order.status is ExecutionOrderStatus.FILLED,
            "opening recovery failed",
        )
        opening, fills = await candidate.record_completed_opening(
            factory,
            user_id=intent.user_id,
            order=order,
            venue=venue,
            recorded_at=now,
        )
        opened = await provider.load(**scope)
        venue_positions = await venue.get_positions(account_id=proposal.account_id)
        _require(
            len(venue_positions) == 1
            and venue_positions[0].leverage == proposal.leverage,
            "simulated position leverage differs from risk approval",
        )
        open_reconciliation = await reconciliation.run(
            **scope,
            source_state=ReconciliationSourceState.CURRENT,
            observed_at=now,
            local_orders=opened.orders,
            venue_orders=(opening,),
            local_fills=opened.fills,
            venue_fills=fills,
            local_positions=opened.positions,
            venue_positions=venue_positions,
        )
        _require(
            open_reconciliation.state is ReconciliationResultState.MATCHED,
            "opening did not reconcile",
        )
        (opened_order,) = opened.orders
        (opened_fill,) = opened.fills
        (opened_position,) = opened.positions
        _require(
            opened_order.status is ExecutionOrderStatus.FILLED
            and opened_order.average_fill_price == Decimal("99.9")
            and opened_fill.fee == Decimal("0.4995")
            and opened_position.status is PositionLegStatus.OPEN
            and opened_position.current_quantity == proposal.quantity
            and len(transport.replay.write_events) == 1,
            "opening projection mismatch",
        )

        # Protection levels come from the archived formulaic replay fixture.
        stop_price = proposal.mark_price * (
            1 + Decimal(inputs["legacy_stop_loss_pct"]) / 100
        )
        take_price = proposal.mark_price * (
            1 - Decimal(inputs["legacy_take_profit_pct"]) / 100
        )
        stop_id = await _seed_protections(
            factory=factory,
            order=order,
            user_id=intent.user_id,
            venue=venue,
            transport=transport,
            stop_price=stop_price,
            take_price=take_price,
        )
        protected = await provider.load(**scope)
        protections = tuple(
            item for item in protected.orders if item.reduce_only
        )
        _require(len(protections) == 2, "expected two recorded protections")
        close_at = now + timedelta(seconds=30)
        filled = await transport.replay.simulate_protection_fill(
            str(stop_id),
            market_price=stop_price,
            at=close_at,
        )
        _require(filled["status"] == "FILLED", "simulated stop did not fill")

        async def recover_close() -> dict[str, object]:
            return await candidate._recover_protective_close(
                factory,
                user_id=intent.user_id,
                entry=opened_order,
                protections=protections,
                entry_fills=opened.fills,
                venue=venue,
                now=close_at,
            )

        closed = await recover_close()
        repeated = await recover_close()
        final = await provider.load(**scope)
        (position,) = final.positions
        _require(
            closed["execution_state"] == "CLOSED"
            and closed["post_execution_reconciliation"] == "MATCHED"
            and closed["idempotent"] is False
            and repeated["idempotent"] is True
            and closed["shadow_evidence"] == repeated["shadow_evidence"]
            and len(final.orders) == 3
            and len(final.fills) == 2
            and position.status is PositionLegStatus.CLOSED
            and position.current_quantity == 0,
            "closing projection or replay mismatch",
        )
        operations = [
            event.operation for event in transport.replay.write_events
        ]
        _require(
            operations
            == [
                "place_order",
                "set_protection",
                "set_protection",
                "simulate_protection_fill",
                "cancel_order",
            ],
            "unexpected simulated venue operations",
        )
        async with factory() as session:
            ledger = await ExecutionLedgerReplayService(
                ExecutionLedgerRepository(session)
            ).replay_plan(
                user_id=intent.user_id,
                plan_id=plan.plan_id,
            )
        evidence = closed["shadow_evidence"]
        if not isinstance(evidence, dict) or not isinstance(
            evidence.get("pnl_attribution"), dict
        ):
            raise RuntimeError("missing replay PnL evidence")
        pnl = evidence["pnl_attribution"]
        _require(
            ledger.event_count == 9
            and Decimal(pnl["entry_fees"]) == Decimal("0.4995")
            and Decimal(pnl["exit_fees"]) == Decimal("0.51")
            and Decimal(pnl["pnl_after_fees"]) == Decimal("-22.0095"),
            "ledger result mismatch",
        )
        return {
            "kind": "SIMULATED",
            "activation_state": "RESEARCH_ONLY",
            "market_input_sha256": MARKET_SHA,
            "risk_input_sha256": RISK_SHA,
            "intent_id": intent.intent_id,
            "side": proposal.side.value,
            "quantity": str(proposal.quantity),
            "notional": str(risk.projected_gross_exposure),
            "portfolio_risk": risk.state.value,
            "approved_leverage": str(proposal.leverage),
            "simulated_leverage": str(venue_positions[0].leverage),
            "opening": {
                "state": "FILLED",
                "price": str(opened_order.average_fill_price),
                "reconciliation": open_reconciliation.state.value,
            },
            "closing": closed["protective_close"],
            "closing_reconciliation": "MATCHED",
            "idempotent_recovery": repeated["idempotent"],
            "pnl": pnl,
            "schema": schema,
            "ledger_events": ledger.event_count,
            "real_exchange_writes": 0,
            "production_authority": False,
        }
    finally:
        await engine.dispose()
