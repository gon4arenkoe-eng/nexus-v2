"""One archived short opening through the canonical V2 execution path."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import BigInteger, DateTime, Integer, Numeric, event, select
from sqlalchemy.types import TypeDecorator

from adapters.bingx.venue import BingXDemoConfig, BingXVenueAdapter
from apps.core.application.execution_coordinator import SingleLegExecutionCoordinator
from apps.core.application.legacy_reference_replay import ReplayBingXClient, ReplayScenario
from apps.core.application.reconciliation_orchestrator import ReconciliationPassOrchestrator
from apps.core.domain.execution_orders import ExecutionOrderStatus
from apps.core.domain.intents import TradeSide
from apps.core.domain.orders import OrderSide, OrderType
from apps.core.domain.positions import PositionLegStatus
from apps.core.domain.reconciliation import (
    ReconciliationResultState,
    ReconciliationSourceState,
)
from apps.core.ports.venue import VenueOrderRequest, VenueOrderState, VenuePositionSide
from infra.persistence.application.core_execution import CoreExecutionPersistenceService
from infra.persistence.application.execution_coordinator import (
    SqlAlchemyExecutionCoordinatorStateStore,
)
from infra.persistence.application.filled_entry import FilledEntryPersistenceService
from infra.persistence.application.reconciliation_snapshot import (
    SqlAlchemyLocalReconciliationSnapshotProvider,
)
from infra.persistence.application.replay import ExecutionLedgerReplayService
from infra.persistence.models import (
    ExecutionFillModel,
    ExecutionLedgerEventModel,
    ExecutionOrderModel,
    ExecutionPlanLegModel,
    ExecutionPlanModel,
    PositionGroupModel,
    PositionLegModel,
)
from infra.persistence.models.execution_coordinator import ExecutionCoordinatorStateModel
from infra.persistence.repositories.ledger import ExecutionLedgerRepository
from infra.persistence.session import create_persistence_engine, create_session_factory
from packages.contracts.identities import (
    AccountId, ClientOrderId, InstrumentId, VenueId, VenueOrderId,
)
from scripts import phase14_postgres_candidate as candidate
from scripts.phase14_postgres_candidate import (
    INSTRUMENT,
    USER_ID,
    RecordingEvidencePort,
    _graph,
    record_completed_opening,
)


NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)
VENUE = VenueId("BINGX")
ACCOUNT = AccountId(VENUE, 1)
SYMBOL = InstrumentId(VENUE, "BTCUSDT", INSTRUMENT.instrument_type, INSTRUMENT.asset_class)
VENUE_SYMBOL = "BTC-USDT"
QUANTITY = Decimal("10")
LEGACY_ENTRY_PRICE = Decimal("99.9")
FEE_RATE = Decimal("0.0005")


class ReplayTransport:
    """Bridge only the in-memory replay client to BingX response shapes."""

    def __init__(self) -> None:
        self.replay = ReplayBingXClient(ReplayScenario(
            as_of=NOW,
            contracts=({"symbol": VENUE_SYMBOL, "pricePrecision": 1, "quantityPrecision": 3},),
            market_tickers_24h=(),
            tickers={VENUE_SYMBOL: {"last_price": 100, "bid_price": 99.9}},
            klines={},
            balance={"USDT": 10000},
            commission_rate=float(FEE_RATE),
        ))
        self.client_order_ids: dict[str, str] = {}

    async def request(
        self, method: str, path: str, params: Mapping[str, str],
    ) -> Mapping[str, object]:
        route = (method, path)
        if route == ("POST", "/openApi/swap/v2/trade/order"):
            if params["type"] in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
                trigger = float(params["stopPrice"])
                assert params["side"] == ("BUY" if params["positionSide"] == "SHORT" else "SELL")
                protection = await self.replay.set_stop_loss_take_profit(
                    params["symbol"], params["positionSide"], float(params["quantity"]),
                    stop_loss=trigger if params["type"] == "STOP_MARKET" else None,
                    take_profit=trigger if params["type"] == "TAKE_PROFIT_MARKET" else None,
                )
                order_id = str(protection[0]["result"]["data"]["orderId"])
            else:
                result = await self.replay.place_order(
                    symbol=params["symbol"],
                    side=params["side"],
                    size=float(params["quantity"]),
                    order_type=params["type"],
                    position_side=params["positionSide"],
                )
                order_id = str(result["order_id"])
            self.client_order_ids[order_id] = params["clientOrderId"]
            data: object = {"orderId": order_id}
        elif route == ("GET", "/openApi/swap/v2/trade/order"):
            order_id = params["orderId"]
            row = await self.replay.get_order(params["symbol"], order_id)
            data = {**row, "clientOrderId": self.client_order_ids[order_id]}
        elif route == ("GET", "/openApi/swap/v2/trade/openOrders"):
            data = [
                {**row, "clientOrderId": self.client_order_ids[row["orderId"]]}
                for row in await self.replay.get_open_orders(params.get("symbol"))
            ]
        elif route == ("GET", "/openApi/swap/v2/trade/allFillOrders"):
            data = [
                {
                    "orderId": row["order_id"],
                    "tradeId": f"simulated-trade-{index}",
                    "symbol": row["symbol"],
                    "side": row["side"],
                    "quantity": row["size"],
                    "price": row["price"],
                    "commission": row["commission"],
                    "commissionAsset": "USDT",
                    "time": int(datetime.fromisoformat(row["filled_at"]).timestamp() * 1000),
                }
                for index, row in enumerate(self.replay.fills, start=1)
            ]
        elif route == ("GET", "/openApi/swap/v2/user/positions"):
            data = [
                {
                    "symbol": row["symbol"],
                    "positionSide": row["positionSide"],
                    "positionAmt": row["size"],
                    "entryPrice": row["entry_price"],
                }
                for row in await self.replay.get_positions()
            ]
        else:
            raise AssertionError(f"unexpected offline replay request {route}")
        return {"code": 0, "data": data}


class SQLiteUTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        return None if value is None else value.replace(tzinfo=UTC)


@pytest.fixture
def local_schema(monkeypatch):
    tables = [
        model.__table__ for model in (
            ExecutionPlanModel, ExecutionPlanLegModel, PositionGroupModel,
            PositionLegModel, ExecutionOrderModel, ExecutionFillModel,
            ExecutionLedgerEventModel, ExecutionCoordinatorStateModel,
        )
    ]
    for table in tables:
        for column in table.columns:
            if column.primary_key and isinstance(column.type, BigInteger):
                monkeypatch.setattr(column, "type", column.type.with_variant(Integer(), "sqlite"))
            if isinstance(column.type, Numeric):
                # SQLite's NUMERIC affinity uses binary floats. Read the
                # replay's short decimals without exposing that conversion.
                monkeypatch.setattr(
                    column, "type", column.type.with_variant(Numeric(38, 10), "sqlite"),
                )
            if isinstance(column.type, DateTime):
                monkeypatch.setattr(
                    column, "type", column.type.with_variant(SQLiteUTCDateTime(), "sqlite"),
                )
    return tables


def _archived_entry_graph():
    # The archived execution records SELL, size 10, FILLED at 99.9.
    # Historical AI risk output is unavailable.
    plan, group, (leg,), order = _graph("phase14-archived-entry")
    entry = replace(
        plan.legs[0], side=TradeSide.SELL, quantity=QUANTITY,
        order_type=OrderType.MARKET, limit_price=None,
        account_id=ACCOUNT, instrument_id=SYMBOL,
    )
    return (
        replace(plan, legs=(entry,), created_at=NOW),
        replace(group, created_at=NOW, updated_at=NOW),
        replace(
            leg, side=TradeSide.SELL, target_quantity=QUANTITY,
            account_id=ACCOUNT, instrument_id=SYMBOL, created_at=NOW, updated_at=NOW,
        ),
        replace(
            order, side=OrderSide.SELL, requested_quantity=QUANTITY,
            order_type=OrderType.MARKET, limit_price=None,
            account_id=ACCOUNT, instrument_id=SYMBOL, created_at=NOW, updated_at=NOW,
        ),
    )


def test_archived_short_opening_is_reconciled_and_replay_is_idempotent(
    tmp_path, local_schema, monkeypatch,
) -> None:
    async def scenario() -> None:
        url = f"sqlite+aiosqlite:///{tmp_path / 'phase14.sqlite'}"
        engine = create_persistence_engine(url)
        event.listen(engine.sync_engine, "connect", _foreign_keys)
        metadata = ExecutionPlanModel.metadata
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all, tables=local_schema)
        factory = create_session_factory(engine)

        plan, group, leg, order = _archived_entry_graph()
        transport = ReplayTransport()
        venue = BingXVenueAdapter(
            transport=transport,
            config=BingXDemoConfig(allow_demo_writes=True),
            clock=lambda: NOW,
        )
        await CoreExecutionPersistenceService(factory).persist_root(
            plan=plan, group=group, position_legs=(leg,), order=order, recorded_at=NOW,
        )
        coordinator = SingleLegExecutionCoordinator(
            user_id=USER_ID, venue=venue,
            state_store=SqlAlchemyExecutionCoordinatorStateStore(factory),
        )
        submission = await coordinator.execute(order, now=NOW)
        assert submission.order.status is ExecutionOrderStatus.ACCEPTED
        assert submission.order.venue_order_id == VenueOrderId("replay-order-000001")
        await engine.dispose()

        engine = create_persistence_engine(url)
        event.listen(engine.sync_engine, "connect", _foreign_keys)
        try:
            factory = create_session_factory(engine)
            restarted = SingleLegExecutionCoordinator(
                user_id=USER_ID, venue=venue,
                state_store=SqlAlchemyExecutionCoordinatorStateStore(factory),
            )
            outcome = await restarted.execute(order, now=NOW)
            assert outcome.order.status is ExecutionOrderStatus.FILLED
            assert outcome.venue_result is not None
            assert outcome.venue_result.average_fill_price == LEGACY_ENTRY_PRICE
            assert len(transport.replay.write_events) == 1
            fills = await venue.get_fills(account_id=ACCOUNT, instrument_id=SYMBOL)

            recorder = FilledEntryPersistenceService(factory)
            record = {
                "user_id": USER_ID, "order_id": order.order_id,
                "venue_order": outcome.venue_result, "fills": fills, "recorded_at": NOW,
            }
            with pytest.raises(ValueError, match="user scope"):
                await recorder.record(**{**record, "user_id": USER_ID + 1})
            with pytest.raises(ValueError, match="ownership"):
                await recorder.record(**{
                    **record, "fills": (replace(fills[0], account_id=AccountId(VENUE, 2)),),
                })
            with pytest.raises(ValueError, match="quantity and price"):
                await recorder.record(**{
                    **record, "fills": (replace(fills[0], quantity=Decimal("9")),),
                })
            with pytest.raises(ValueError, match="ownership"):
                await recorder.record(**{
                    **record, "fills": (replace(fills[0], venue_fill_id=None),),
                })
            with pytest.raises(ValueError, match="precision"):
                await recorder.record(**{
                    **record, "fills": (replace(fills[0], fee=Decimal("1e-19")),),
                })

            async def fail_ledger(_self, _event):
                raise RuntimeError("simulated Ledger write failure")

            with monkeypatch.context() as patch:
                patch.setattr(ExecutionLedgerRepository, "add", fail_ledger)
                with pytest.raises(RuntimeError, match="Ledger write failure"):
                    await record_completed_opening(
                        factory, user_id=USER_ID, order=order, venue=venue, recorded_at=NOW,
                    )
            provider = SqlAlchemyLocalReconciliationSnapshotProvider(factory)
            scope = {"user_id": USER_ID, "account_id": ACCOUNT, "instrument_id": SYMBOL}
            rolled_back = await provider.load(**scope)
            assert rolled_back.fills == ()
            assert rolled_back.orders[0].status is ExecutionOrderStatus.PENDING
            assert rolled_back.positions[0].status is PositionLegStatus.PENDING

            with monkeypatch.context() as patch:
                patch.setenv("NEXUS_V2_DATABASE_URL", url)
                patch.setattr(candidate, "NOW", NOW)
                patch.setattr(candidate, "ACCOUNT", ACCOUNT)
                patch.setattr(candidate, "INSTRUMENT", SYMBOL)
                patch.setattr(candidate, "_graph", lambda _run_id: (plan, group, (leg,), order))
                patch.setattr(candidate, "Phase14PersistentSimulatedVenue", lambda **_: venue)
                patch.setattr(venue, "submitted", [], raising=False)
                resumed = await candidate.run()
            assert resumed["order_status"] == "FILLED"
            assert resumed["post_execution_reconciliation"] == "MATCHED"
            assert resumed["venue_writes"] == 0
            assert resumed["production_authority"] is False
            assert len(transport.replay.write_events) == 1
            evidence = resumed["shadow_evidence"]
            assert evidence["fills_reconciliation"]["fill_count"] == 1
            assert evidence["pnl_attribution"]["attribution_state"] == "ENTRY_FEES_ONLY"
            snapshot = await provider.load(**scope)
            assert snapshot.orders[0].status is ExecutionOrderStatus.FILLED
            assert snapshot.orders[0].average_fill_price == LEGACY_ENTRY_PRICE
            assert len(snapshot.fills) == 1
            assert snapshot.fills[0].fee == QUANTITY * LEGACY_ENTRY_PRICE * FEE_RATE
            assert snapshot.positions[0].status is PositionLegStatus.OPEN
            assert snapshot.positions[0].side is TradeSide.SELL
            assert snapshot.positions[0].current_quantity == QUANTITY
            assert snapshot.positions[0].average_entry_price == LEGACY_ENTRY_PRICE
            result = await ReconciliationPassOrchestrator(RecordingEvidencePort()).run(
                **scope,
                source_state=ReconciliationSourceState.CURRENT,
                observed_at=NOW,
                local_orders=snapshot.orders,
                venue_orders=(outcome.venue_result,),
                local_fills=snapshot.fills,
                venue_fills=fills,
                local_positions=snapshot.positions,
                venue_positions=await venue.get_positions(account_id=ACCOUNT),
            )
            assert result.state is ReconciliationResultState.MATCHED
            assert not result.discrepancies

            async with factory() as session:
                first = await ExecutionLedgerReplayService(
                    ExecutionLedgerRepository(session),
                ).replay_plan(user_id=USER_ID, plan_id=plan.plan_id)
            assert first.event_count == 3
            later = NOW + timedelta(seconds=30)
            assert not await recorder.record(**{
                **record, "recorded_at": later,
                "fills": (replace(fills[0], observed_at=later),),
            })
            with pytest.raises(ValueError, match="persisted fills conflict"):
                await recorder.record(**{
                    **record, "fills": (replace(fills[0], fee=Decimal("0.01")),),
                })
            async with factory() as session:
                second = await ExecutionLedgerReplayService(
                    ExecutionLedgerRepository(session),
                ).replay_plan(user_id=USER_ID, plan_id=plan.plan_id)
                persisted_group = await session.scalar(select(PositionGroupModel))
                assert persisted_group is not None and persisted_group.status == "OPEN"
            assert second == first
            assert await provider.load(**scope) == snapshot
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "trigger", "reason", "gross", "exit_fee", "after_fees", "paired"),
    [
        pytest.param(
            OrderType.TAKE_PROFIT_MARKET, "96", "TAKE_PROFIT", "39", "0.48", "38.0205", False,
            id="take-profit",
        ),
        pytest.param(
            OrderType.STOP_MARKET, "102", "STOP_LOSS", "-21", "0.51", "-22.0095", False,
            id="stop-loss",
        ),
        pytest.param(
            OrderType.TAKE_PROFIT_MARKET, "96", "TAKE_PROFIT", "39", "0.48", "38.0205", True,
            id="pair-take-profit",
        ),
        pytest.param(
            OrderType.STOP_MARKET, "102", "STOP_LOSS", "-21", "0.51", "-22.0095", True,
            id="pair-stop-loss",
        ),
    ],
)
def test_archived_short_closes_by_protection_and_accounts_for_fees(
    tmp_path, local_schema, monkeypatch, kind, trigger, reason, gross, exit_fee, after_fees, paired,
) -> None:
    async def scenario() -> None:
        url = f"sqlite+aiosqlite:///{tmp_path / 'phase14.sqlite'}"
        engine = create_persistence_engine(url)
        event.listen(engine.sync_engine, "connect", _foreign_keys)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    ExecutionPlanModel.metadata.create_all, tables=local_schema,
                )
            factory = create_session_factory(engine)
            plan, group, leg, entry = _archived_entry_graph()
            await CoreExecutionPersistenceService(factory).persist_root(
                plan=plan, group=group, position_legs=(leg,), order=entry, recorded_at=NOW,
            )
            transport = ReplayTransport()
            venue = BingXVenueAdapter(
                transport=transport, config=BingXDemoConfig(allow_demo_writes=True),
                clock=lambda: transport.replay.clock.now(),
            )
            coordinator = SingleLegExecutionCoordinator(
                user_id=USER_ID, venue=venue,
                state_store=SqlAlchemyExecutionCoordinatorStateStore(factory),
            )
            await coordinator.execute(entry, now=NOW)
            await coordinator.execute(entry, now=NOW)
            await record_completed_opening(
                factory, user_id=USER_ID, order=entry, venue=venue, recorded_at=NOW,
            )

            request = VenueOrderRequest(
                client_order_id=ClientOrderId("phase14-native-protection"),
                account_id=ACCOUNT, instrument_id=SYMBOL, side=OrderSide.BUY,
                quantity=QUANTITY, order_type=kind, trigger_price=Decimal(trigger),
                position_side=VenuePositionSide.SHORT, reduce_only=False,
            )
            peer_request = None
            peer_accepted = None
            if paired:
                peer_request = replace(
                    request, client_order_id=ClientOrderId("phase14-peer-protection"),
                    order_type=(OrderType.TAKE_PROFIT_MARKET if kind is OrderType.STOP_MARKET
                                else OrderType.STOP_MARKET),
                    trigger_price=Decimal("96" if kind is OrderType.STOP_MARKET else "102"),
                )
                acknowledgements = {}
                for item in await transport.replay.set_stop_loss_take_profit(
                    VENUE_SYMBOL, "SHORT", float(QUANTITY), stop_loss=102, take_profit=96,
                ):
                    accepted_request = request if item["type"] == reason else peer_request
                    venue_id = VenueOrderId(str(item["result"]["data"]["orderId"]))
                    client_id = str(accepted_request.client_order_id)
                    transport.client_order_ids[str(venue_id)] = client_id
                    acknowledgements[item["type"]] = await venue.get_order(
                        account_id=ACCOUNT, instrument_id=SYMBOL, venue_order_id=venue_id,
                    )
                accepted = acknowledgements.pop(reason)
                (peer_accepted,) = acknowledgements.values()
                assert peer_accepted.state is VenueOrderState.ACCEPTED
            else:
                accepted = await venue.submit_order(request)
            assert accepted.venue_order_id is not None
            open_orders = await venue.get_open_orders(account_id=ACCOUNT, instrument_id=SYMBOL)
            assert set(open_orders) == ({accepted, peer_accepted} if paired else {accepted})
            recorder = FilledEntryPersistenceService(factory)
            protection = {
                "entry_order_id": entry.order_id, "request": request,
                "accepted": accepted, "observed_at": NOW,
            }
            with pytest.raises(ValueError, match="ownership"):
                await recorder.record_protection(
                    user_id=USER_ID, **{
                        **protection, "request": replace(request, account_id=AccountId(VENUE, 2)),
                    },
                )
            exit_id = await recorder.record_protection(user_id=USER_ID, **protection)
            assert await recorder.record_protection(user_id=USER_ID, **protection) == exit_id
            peer_id = None
            if peer_accepted is not None:
                peer_binding = {
                    **protection, "request": peer_request, "accepted": peer_accepted,
                }
                peer_id = await recorder.record_protection(user_id=USER_ID, **peer_binding)
                assert await recorder.record_protection(user_id=USER_ID, **peer_binding) == peer_id
                duplicate_client = ClientOrderId("phase14-duplicate-protection")
                with pytest.raises(ValueError, match="different protective order"):
                    await recorder.record_protection(
                        user_id=USER_ID, **{
                            **protection,
                            "request": replace(request, client_order_id=duplicate_client),
                            "accepted": replace(accepted, client_order_id=duplicate_client),
                        },
                    )
            scope = {"user_id": USER_ID, "account_id": ACCOUNT, "instrument_id": SYMBOL}
            provider = SqlAlchemyLocalReconciliationSnapshotProvider(factory)
            before = await provider.load(**scope)
            assert len(before.orders) == (3 if paired else 2) and len(before.fills) == 1
            assert before.positions[0].current_quantity == QUANTITY

            close_at = NOW + timedelta(seconds=30)
            monkeypatch.setenv("NEXUS_V2_DATABASE_URL", url)
            monkeypatch.setattr(candidate, "NOW", close_at)
            monkeypatch.setattr(candidate, "ACCOUNT", ACCOUNT)
            monkeypatch.setattr(candidate, "INSTRUMENT", SYMBOL)
            monkeypatch.setattr(candidate, "_graph", lambda _run_id: (plan, group, (leg,), entry))
            monkeypatch.setattr(candidate, "Phase14PersistentSimulatedVenue", lambda **_: venue)
            pending = await transport.replay.simulate_protection_fill(
                str(accepted.venue_order_id), market_price=Decimal("100"), at=close_at,
            )
            assert pending["status"] == "NEW"
            with pytest.raises(RuntimeError, match="protective order observation"):
                await candidate.run()
            assert await provider.load(**scope) == before
            await transport.replay.simulate_protection_fill(
                str(accepted.venue_order_id), market_price=Decimal(trigger), at=close_at,
            )
            confirmed = await venue.get_order(
                account_id=ACCOUNT, instrument_id=SYMBOL, venue_order_id=accepted.venue_order_id,
            )
            assert confirmed.state is VenueOrderState.FILLED
            fills = await venue.get_fills(account_id=ACCOUNT, instrument_id=SYMBOL)
            (exit_fill,) = tuple(
                row for row in fills if row.venue_order_id == accepted.venue_order_id
            )
            closing = {
                "user_id": USER_ID, "order_id": exit_id, "venue_order": confirmed,
                "recorded_at": close_at,
            }
            if peer_accepted is not None:
                peer = await venue.get_order(
                    account_id=ACCOUNT, instrument_id=SYMBOL,
                    venue_order_id=peer_accepted.venue_order_id,
                )
                assert peer.state is VenueOrderState.CANCELLED and peer.filled_quantity == 0
                assert await venue.get_open_orders(account_id=ACCOUNT, instrument_id=SYMBOL) == ()
                with pytest.raises(ValueError, match="confirmed peer cancellation"):
                    await recorder.record_protective_exit(**closing, fills=(exit_fill,))
                closing["cancelled_protection"] = peer

                # A flat venue snapshot alone never proves the second order is terminal.
                get_order = venue.get_order
                for conflict, message in (
                    (peer_accepted, "peer protection must be confirmed cancelled"),
                    (replace(peer, state=VenueOrderState.FILLED, filled_quantity=QUANTITY,
                             average_fill_price=Decimal(trigger)), "exactly one complete exit"),
                    (replace(peer, filled_quantity=Decimal("1"),
                             average_fill_price=Decimal(trigger)), "cancelled without fills"),
                ):
                    async def conflicting_order(**identity):
                        if identity["venue_order_id"] == peer.venue_order_id:
                            return conflict
                        return await get_order(**identity)

                    with monkeypatch.context() as patch:
                        patch.setattr(venue, "get_order", conflicting_order)
                        with pytest.raises(RuntimeError, match=message):
                            await candidate.run()
                    assert await provider.load(**scope) == before

                async def fills_with_cancelled_peer(**_):
                    return (*fills, replace(exit_fill, venue_order_id=peer.venue_order_id))

                with monkeypatch.context() as patch:
                    patch.setattr(venue, "get_fills", fills_with_cancelled_peer)
                    with pytest.raises(RuntimeError, match="fills outside the opening"):
                        await candidate.run()
                assert await provider.load(**scope) == before
            with pytest.raises(ValueError, match="quantity and price"):
                await recorder.record_protective_exit(
                    **closing, fills=(replace(exit_fill, quantity=Decimal("9")),),
                )
            with pytest.raises(ValueError, match="settlement currency"):
                await recorder.record_protective_exit(
                    **closing, fills=(replace(exit_fill, fee_currency="BTC"),),
                )

            add_event = ExecutionLedgerRepository.add

            async def fail_terminal_event(repo, item):
                if item.event_type == "GROUP_STATE_CHANGED":
                    raise RuntimeError("simulated terminal Ledger failure")
                return await add_event(repo, item)

            with monkeypatch.context() as patch:
                patch.setattr(ExecutionLedgerRepository, "add", fail_terminal_event)
                with pytest.raises(RuntimeError, match="terminal Ledger failure"):
                    await candidate.run()
            assert await provider.load(**scope) == before
            await engine.dispose()

            recovered = await candidate.run()
            monkeypatch.setattr(candidate, "NOW", close_at + timedelta(seconds=1))
            repeated = await candidate.run()
            assert recovered["execution_state"] == "CLOSED"
            assert recovered["post_execution_reconciliation"] == "MATCHED"
            assert recovered["production_authority"] is False
            assert recovered["strategy_execution_allowed"] is False
            assert recovered["venue_writes"] == repeated["venue_writes"] == 0
            assert recovered["idempotent"] is False and repeated["idempotent"] is True
            assert repeated["shadow_evidence"] == recovered["shadow_evidence"]
            close = recovered["protective_close"]
            assert repeated["protective_close"] == close
            assert close["case"]["id"] == str(group.group_id)
            assert close["case"]["symbol"] == "BTCUSDT"
            assert close["case"]["close_reason"] == reason
            assert Decimal(close["case"]["exit_quantity"]) == QUANTITY
            assert Decimal(close["case"]["exit_price"]) == Decimal(trigger)
            assert close["exit_fee"]["currency"] == "USDT"
            assert Decimal(close["exit_fee"]["booked"]) == Decimal(exit_fee)
            assert Decimal(close["exit_fee"]["observed"]) == Decimal(exit_fee)
            if paired:
                assert close["peer_order"]["state"] == "CANCELLED"
                assert Decimal(close["peer_order"]["filled_quantity"]) == 0
            else:
                assert close["peer_order"] is None
            evidence = recovered["shadow_evidence"]
            assert evidence["order_intent"]["close_reason"] == reason
            assert evidence["fills_reconciliation"]["fill_count"] == 2
            assert evidence["pnl_attribution"] == {
                "currency": "USDT", "gross_pnl": gross, "entry_fees": "0.4995",
                "exit_fees": exit_fee, "pnl_after_fees": after_fees,
                "funding_state": "UNOBSERVED",
            }
            settled = await provider.load(**scope)
            assert settled.positions[0].status is PositionLegStatus.CLOSED
            assert settled.positions[0].current_quantity == 0
            assert settled.positions[0].average_entry_price == LEGACY_ENTRY_PRICE
            assert settled.positions[0].average_exit_price == Decimal(trigger)
            assert len(settled.fills) == 2
            assert await venue.get_positions(account_id=ACCOUNT) == ()
            expected_writes = ["place_order", "set_protection"]
            if paired:
                expected_writes.append("set_protection")
            expected_writes.append("simulate_protection_fill")
            if paired:
                expected_writes.append("cancel_order")
            assert [row.operation for row in transport.replay.write_events] == expected_writes
            venue_income = await transport.replay.get_income(symbol=VENUE_SYMBOL)
            assert sum(Decimal(str(row["income"])) for row in venue_income) == Decimal(after_fees)
            async with factory() as session:
                repo = ExecutionLedgerRepository(session)
                ledger = await ExecutionLedgerReplayService(repo).replay_plan(
                    user_id=USER_ID, plan_id=plan.plan_id,
                )
                events = await repo.list_for_order(user_id=USER_ID, order_id=str(exit_id))
                if peer_id is not None:
                    cancelled = next(item for item in settled.orders if item.order_id == peer_id)
                    assert cancelled.status is ExecutionOrderStatus.CANCELLED
                    assert cancelled.cancelled_at == close_at and cancelled.filled_quantity == 0
                    peer_events = await repo.list_for_order(user_id=USER_ID, order_id=str(peer_id))
                    assert [item.event_type for item in peer_events] == [
                        "ORDER_ACCEPTED", "ORDER_CANCELLED",
                    ]
                    assert peer_events[-1].payload["executed_protection_order_id"] == str(exit_id)
            assert ledger.event_count == (9 if paired else 7)
            assert sum("realized_result" in item.payload for item in events) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def _foreign_keys(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.close()
