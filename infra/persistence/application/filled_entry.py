"""Commit a confirmed single-leg opening and its protective order lifecycle."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.core.application.reconciliation_detector import position_side_for_leg
from apps.core.domain.execution_orders import ExecutionOrder, ExecutionOrderStatus
from apps.core.domain.intents import TradeIntentShape, TradeSide
from apps.core.domain.ledger import ExecutionLedgerEventType
from apps.core.domain.orders import OrderSide, OrderType
from apps.core.domain.positions import PositionGroupStatus, PositionLegStatus
from apps.core.ports.venue import VenueFill, VenueOrderRequest, VenueOrderResult, VenueOrderState
from infra.persistence.application.ledger import (
    ExecutionLedgerPersistenceService,
    LedgerPersistDisposition,
)
from infra.persistence.models.execution import ExecutionPlanLegModel, ExecutionPlanModel
from infra.persistence.models.execution_orders import (
    ExecutionFillModel,
    ExecutionOrderModel,
)
from infra.persistence.models.ledger import ExecutionLedgerEventModel
from infra.persistence.models.positions import PositionGroupModel, PositionLegModel
from infra.persistence.repositories.core_execution import CoreExecutionPersistenceRepository
from infra.persistence.repositories.ledger import ExecutionLedgerRepository
from packages.contracts.identities import (
    AccountId, AssetClass, InstrumentId, InstrumentType, OrderId,
)
from packages.contracts.primitives import normalize_utc_datetime


def _stored_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _fits_storage(value: Decimal) -> bool:
    with localcontext() as context:
        context.prec = 40
        return value < Decimal("1e20") and value == value.quantize(Decimal("1e-18"))


async def _require_existing_event(_session: AsyncSession) -> None:
    raise ValueError("persisted execution is missing its Ledger evidence")


async def _projection_already_recorded(_session: AsyncSession) -> None:
    pass


def _scope(row: ExecutionOrderModel | PositionLegModel) -> tuple[object, ...]:
    return (
        row.venue_id,
        row.account_value,
        row.instrument_venue_id,
        row.native_symbol,
        row.instrument_type,
        row.asset_class,
    )


def _venue_scope(account: AccountId, instrument: InstrumentId) -> tuple[object, ...]:
    return (
        str(account.venue_id), account.value,
        str(instrument.venue_id), instrument.native_symbol,
        instrument.instrument_type.value, instrument.asset_class.value,
    )


def _closing_side(side: str) -> OrderSide:
    return OrderSide.SELL if TradeSide(side) is TradeSide.BUY else OrderSide.BUY


_PROTECTIVE_TYPES = frozenset({OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET})
_PROTECTIVE_VALUES = frozenset(kind.value for kind in _PROTECTIVE_TYPES)
_PROTECTION_SOURCE = "VENUE_PROTECTION_OBSERVATION"


def _supported_protection_scope(order: ExecutionOrderModel) -> bool:
    return (
        order.venue_id == "BINGX"
        and order.native_symbol == "BTCUSDT"
        and order.instrument_type == InstrumentType.PERPETUAL.value
        and order.asset_class == AssetClass.CRYPTO.value
    )


async def _locked_root(
    session: AsyncSession, user_id: int, order_id: OrderId,
) -> tuple[ExecutionOrderModel, PositionLegModel, PositionGroupModel, str]:
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("user_id must be a positive integer")
    if not isinstance(order_id, OrderId):
        raise ValueError("order_id must be an OrderId")
    statement = (
        select(ExecutionOrderModel, PositionLegModel, PositionGroupModel,
               ExecutionPlanLegModel.order_id)
        .join(
            PositionLegModel,
            (PositionLegModel.group_id == ExecutionOrderModel.group_id)
            & (PositionLegModel.leg_id == ExecutionOrderModel.leg_id),
        )
        .join(PositionGroupModel, PositionGroupModel.group_id == ExecutionOrderModel.group_id)
        .join(
            ExecutionPlanLegModel,
            (ExecutionPlanLegModel.plan_id == ExecutionOrderModel.plan_id)
            & (ExecutionPlanLegModel.leg_id == ExecutionOrderModel.leg_id),
        )
        .join(ExecutionPlanModel, ExecutionPlanModel.plan_id == ExecutionOrderModel.plan_id)
        .where(
            ExecutionOrderModel.order_id == str(order_id),
            ExecutionOrderModel.user_id == user_id,
            PositionGroupModel.user_id == user_id,
            PositionGroupModel.plan_id == ExecutionOrderModel.plan_id,
            PositionGroupModel.shape == TradeIntentShape.SINGLE_LEG.value,
            ExecutionPlanModel.user_id == user_id,
            ExecutionPlanModel.shape == TradeIntentShape.SINGLE_LEG.value,
        )
        .with_for_update(of=(ExecutionOrderModel, PositionLegModel, PositionGroupModel))
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        raise ValueError("single-leg order not found in user scope")
    order, leg, group, entry_id = row
    return order, leg, group, entry_id


async def _stored_fills(
    session: AsyncSession, order_id: str,
) -> tuple[ExecutionFillModel, ...]:
    return tuple(await session.scalars(
        select(ExecutionFillModel)
        .where(ExecutionFillModel.order_id == order_id)
        .order_by(ExecutionFillModel.executed_at, ExecutionFillModel.fill_id)
    ))


async def _bound_protections(
    session: AsyncSession, entry: ExecutionOrderModel, leg: PositionLegModel,
) -> tuple[ExecutionOrderModel, ...]:
    orders = tuple(await session.scalars(select(ExecutionOrderModel).where(
        ExecutionOrderModel.group_id == entry.group_id,
        ExecutionOrderModel.reduce_only.is_(True),
    )))
    side = _closing_side(leg.side).value
    ownership = (entry.user_id, entry.plan_id, entry.leg_id)
    if (
        len({row.order_type for row in orders}) != len(orders)
        or len({row.venue_order_id for row in orders}) != len(orders)
        or len({row.client_order_id for row in orders}) != len(orders)
        or any(
            row.order_type not in _PROTECTIVE_VALUES
            or (row.user_id, row.plan_id, row.leg_id) != ownership
            or _scope(row) != _scope(entry)
            or row.side != side or row.requested_quantity != leg.filled_quantity
            or row.venue_order_id in (None, entry.venue_order_id)
            or row.client_order_id == entry.client_order_id
            for row in orders
        )
    ):
        raise ValueError("protective orders conflict with opening ownership or identity")
    return orders


def _fill_content(row: ExecutionFillModel) -> tuple[object, ...]:
    return (
        row.order_id, row.user_id, row.venue_id, row.account_value,
        row.venue_fill_id, row.quantity, row.price, row.fee,
        row.fee_currency, _stored_utc(row.executed_at),
    )


class FilledEntryPersistenceService:
    """Record complete executions on one persisted single-leg ownership root.

    The coordinator's order must already have a persisted ownership root.
    A missing trade ID, incomplete fill history, or conflicting replay leaves
    that root unchanged. The service owns no venue operations.
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def record(
        self,
        *,
        user_id: int,
        order_id: OrderId,
        venue_order: VenueOrderResult,
        fills: tuple[VenueFill, ...],
        recorded_at: datetime,
    ) -> bool:
        """Return True for a committed opening, False for an exact replay."""
        return await self._record(
            user_id=user_id, order_id=order_id, venue_order=venue_order,
            fills=fills, recorded_at=recorded_at, closing=False,
        )

    async def record_protective_exit(
        self,
        *,
        user_id: int,
        order_id: OrderId,
        venue_order: VenueOrderResult,
        fills: tuple[VenueFill, ...],
        recorded_at: datetime,
        cancelled_protection: VenueOrderResult | None = None,
    ) -> bool:
        """Record one full close and the confirmed cancellation of its peer, if present."""
        return await self._record(
            user_id=user_id, order_id=order_id, venue_order=venue_order,
            fills=fills, recorded_at=recorded_at, closing=True,
            cancelled_protection=cancelled_protection,
        )

    async def record_protection(
        self,
        *,
        user_id: int,
        entry_order_id: OrderId,
        request: VenueOrderRequest,
        accepted: VenueOrderResult,
        observed_at: datetime,
    ) -> OrderId:
        """Bind one acknowledged stop or target to a fully filled opening."""
        now = normalize_utc_datetime(observed_at, field_name="observed_at")
        trigger = request.trigger_price
        if (
            request.order_type not in _PROTECTIVE_TYPES
            or trigger is None
            or accepted.state is not VenueOrderState.ACCEPTED
            or accepted.venue_order_id is None
            or accepted.client_order_id != request.client_order_id
            or accepted.requested_quantity != request.quantity
            or accepted.filled_quantity != 0
        ):
            raise ValueError("acknowledged protective order is required")
        identity = json.dumps([user_id, str(entry_order_id), str(request.client_order_id)])
        close_id = OrderId("protection:" + sha256(identity.encode("utf-8")).hexdigest())
        async with self._factory.begin() as session:
            entry, leg, group, planned_id = await _locked_root(session, user_id, entry_order_id)
            if (
                entry.order_id != planned_id
                or entry.reduce_only
                or not _supported_protection_scope(entry)
                or _scope(entry) != _scope(leg)
                or _scope(entry) != _venue_scope(request.account_id, request.instrument_id)
                or entry.local_status != ExecutionOrderStatus.FILLED.value
                or entry.venue_order_id == str(accepted.venue_order_id)
                or entry.client_order_id == str(request.client_order_id)
                or entry.side != leg.side
                or leg.average_entry_price is None
                or leg.opened_at is None
                or now < _stored_utc(leg.opened_at)
                or request.quantity != leg.filled_quantity
                or request.side is not _closing_side(leg.side)
                or request.position_side is not position_side_for_leg(TradeSide(leg.side))
            ):
                raise ValueError("protection conflicts with opening ownership or exposure")
            below_entry = (leg.side == TradeSide.BUY.value) == (
                request.order_type is OrderType.STOP_MARKET
            )
            if trigger == leg.average_entry_price or (
                (trigger < leg.average_entry_price) != below_entry
            ):
                raise ValueError("protection trigger is on the wrong side of the entry")

            protections = await _bound_protections(session, entry, leg)
            existing = next(
                (row for row in protections if row.order_type == request.order_type.value), None,
            )
            if existing is None:
                if (
                    group.status != PositionGroupStatus.OPEN.value
                    or leg.status != PositionLegStatus.OPEN.value
                    or leg.current_quantity != request.quantity
                ):
                    raise ValueError("protection requires the complete open position")
                if any(
                    row.venue_order_id == str(accepted.venue_order_id)
                    or row.client_order_id == str(request.client_order_id)
                    for row in protections
                ):
                    raise ValueError("protective orders must have distinct identities")
                child = ExecutionOrder(
                    order_id=close_id, plan_id=entry.plan_id, group_id=entry.group_id,
                    leg_id=entry.leg_id, account_id=request.account_id,
                    instrument_id=request.instrument_id, client_order_id=request.client_order_id,
                    venue_order_id=accepted.venue_order_id, side=request.side,
                    order_type=request.order_type, requested_quantity=request.quantity,
                    filled_quantity=Decimal("0"), average_fill_price=None, limit_price=None,
                    reduce_only=True, status=ExecutionOrderStatus.ACCEPTED, rejection_reason=None,
                    submitted_at=None, accepted_at=now, filled_at=None, cancelled_at=None,
                    created_at=now, updated_at=now,
                )
                order = await CoreExecutionPersistenceRepository(session).persist_order(
                    user_id=user_id, order=child,
                )
            else:
                if (
                    existing.order_id != str(close_id)
                    or existing.client_order_id != str(request.client_order_id)
                    or existing.venue_order_id != str(accepted.venue_order_id)
                ):
                    raise ValueError("opening already has a different protective order")
                order = existing
            await ExecutionLedgerPersistenceService(session).persist(
                event=self._protection_event(order, entry.order_id, leg.side, trigger),
                mutate_projection=(
                    _projection_already_recorded if existing is None else _require_existing_event
                ),
            )
        return close_id

    async def _record(
        self,
        *,
        user_id: int,
        order_id: OrderId,
        venue_order: VenueOrderResult,
        fills: tuple[VenueFill, ...],
        recorded_at: datetime,
        closing: bool,
        cancelled_protection: VenueOrderResult | None = None,
    ) -> bool:
        recorded_at = normalize_utc_datetime(recorded_at, field_name="recorded_at")
        if venue_order.state is not VenueOrderState.FILLED or not fills:
            raise ValueError("complete filled order evidence is required")

        async with self._factory.begin() as session:
            order, leg, group, entry_id = await _locked_root(session, user_id, order_id)
            expected_side = _closing_side(leg.side).value if closing else leg.side
            if (
                order.reduce_only != closing
                or (order.order_id != entry_id) != closing
                or _scope(order) != _scope(leg)
                or order.side != expected_side
                or order.requested_quantity != leg.target_quantity
                or venue_order.venue_order_id is None
                or order.venue_order_id not in (None, str(venue_order.venue_order_id))
                or order.client_order_id != str(venue_order.client_order_id)
                or order.requested_quantity != venue_order.requested_quantity
            ):
                raise ValueError("order identity conflicts with venue evidence")

            rows = self._build_fills(order, venue_order, fills, recorded_at)
            with localcontext() as context:
                context.prec = 80
                quantity = sum((row.quantity for row in rows), Decimal("0"))
                average = sum(row.price * row.quantity for row in rows) / quantity
            if (
                quantity != order.requested_quantity
                or average != venue_order.average_fill_price
                or not _fits_storage(average)
            ):
                raise ValueError("fills do not match confirmed order quantity and price")

            stored = await _stored_fills(session, order.order_id)
            if stored and {row.fill_id: _fill_content(row) for row in stored} != {
                row.fill_id: _fill_content(row) for row in rows
            }:
                raise ValueError("persisted fills conflict with confirmed order")
            if stored and (
                order.local_status != ExecutionOrderStatus.FILLED.value
                or order.filled_quantity != quantity
                or order.average_fill_price != average
                or leg.filled_quantity != quantity
                or leg.status == PositionLegStatus.PENDING.value
                or group.status == PositionGroupStatus.PENDING.value
            ):
                raise ValueError("persisted entry projection conflicts with its fills")

            ledger = ExecutionLedgerPersistenceService(session)
            transition: dict[str, object] = {
                "previous_status": "PENDING",
                "target_status": "OPEN",
                "reason": "FILL_INGESTION",
            }
            if closing:
                transition = await self._close_projection(
                    session, order, leg, group, entry_id, rows, average, bool(stored),
                    cancelled_protection,
                )
            elif not stored:
                self._project_opening(order, leg, group, venue_order, rows, average)
            for row in stored or rows:
                event = self._fill_event(order, row)

                async def append_fill(
                    current: AsyncSession, fill: ExecutionFillModel = row,
                ) -> None:
                    current.add(fill)
                    await current.flush()

                result = await ledger.persist(
                    event=event,
                    mutate_projection=_require_existing_event if stored else append_fill,
                )
                if not stored and result.disposition is LedgerPersistDisposition.DUPLICATE:
                    raise ValueError("Ledger fill event exists without its fill")

            for event_type in (
                ExecutionLedgerEventType.LEG_STATE_CHANGED,
                ExecutionLedgerEventType.GROUP_STATE_CHANGED,
            ):
                payload = transition
                if closing and event_type is ExecutionLedgerEventType.LEG_STATE_CHANGED:
                    payload = {key: value for key, value in transition.items()
                               if key != "realized_result"}
                event = self._event(
                    order, (stored or rows)[-1], event_type, payload,
                )
                await ledger.persist(
                    event=event,
                    mutate_projection=(
                        _require_existing_event if stored else _projection_already_recorded
                    ),
                )
            return not stored

    async def _close_projection(
        self,
        session: AsyncSession,
        order: ExecutionOrderModel,
        leg: PositionLegModel,
        group: PositionGroupModel,
        entry_id: str,
        rows: tuple[ExecutionFillModel, ...],
        average: Decimal,
        replay: bool,
        cancelled_protection: VenueOrderResult | None,
    ) -> dict[str, object]:
        if (
            not _supported_protection_scope(order)
            or order.order_type not in _PROTECTIVE_VALUES
            or order.venue_order_id is None
            or leg.average_entry_price is None
            or leg.opened_at is None
        ):
            raise ValueError("unsupported protective exit or missing entry")
        entry = await session.scalar(select(ExecutionOrderModel).where(
            ExecutionOrderModel.order_id == entry_id,
            ExecutionOrderModel.user_id == order.user_id,
            ExecutionOrderModel.group_id == order.group_id,
            ExecutionOrderModel.leg_id == order.leg_id,
        ))
        if (
            entry is None
            or entry.reduce_only
            or _scope(entry) != _scope(order)
            or entry.side != leg.side
            or entry.local_status != ExecutionOrderStatus.FILLED.value
            or entry.filled_quantity != leg.filled_quantity
            or entry.average_fill_price != leg.average_entry_price
        ):
            raise ValueError("protective exit has no complete owned entry")
        await self._require_protection_ack(session, order, entry_id, leg.side)
        peer = next(
            (row for row in await _bound_protections(session, entry, leg)
             if row.order_id != order.order_id),
            None,
        )

        entry_rows = await _stored_fills(session, entry_id)
        if not entry_rows or _stored_utc(entry_rows[-1].executed_at) > rows[0].executed_at:
            raise ValueError("protective exit requires complete prior entry fills")
        ledger = ExecutionLedgerPersistenceService(session)
        for row in entry_rows:
            if (row.user_id, row.venue_id, row.account_value) != (
                entry.user_id, entry.venue_id, entry.account_value,
            ):
                raise ValueError("persisted entry fill ownership conflicts")
            await ledger.persist(
                event=self._fill_event(entry, row),
                mutate_projection=_require_existing_event,
            )
        with localcontext() as context:
            context.prec = 80
            quantity = sum((row.quantity for row in entry_rows), Decimal("0"))
            entry_cost = sum((row.price * row.quantity for row in entry_rows), Decimal("0"))
            if (
                quantity != order.requested_quantity
                or entry_cost != leg.average_entry_price * quantity
            ):
                raise ValueError("entry fills conflict with protective exit quantity or cost")
            if any(row.fee and row.fee_currency != "USDT" for row in (*entry_rows, *rows)):
                raise ValueError("protective close requires fees in settlement currency")
            exit_cost = sum((row.price * row.quantity for row in rows), Decimal("0"))
            gross = entry_cost - exit_cost
            if leg.side == TradeSide.BUY.value:
                gross = -gross
            entry_fees = sum((row.fee for row in entry_rows), Decimal("0"))
            exit_fees = sum((row.fee for row in rows), Decimal("0"))
            realized = {
                "currency": "USDT",
                "gross_pnl": _decimal_text(gross),
                "entry_fees": _decimal_text(entry_fees),
                "exit_fees": _decimal_text(exit_fees),
                "pnl_after_fees": _decimal_text(gross - entry_fees - exit_fees),
                "funding_state": "UNOBSERVED",
            }
        closed_at = rows[-1].executed_at
        if (peer is None) != (cancelled_protection is None):
            raise ValueError("paired protection requires confirmed peer cancellation")
        if peer is not None and cancelled_protection is not None:
            await self._record_peer_cancellation(
                session, entry, leg, order, peer, cancelled_protection, rows[-1].created_at, replay,
            )
        if replay:
            if (
                leg.status != PositionLegStatus.CLOSED.value
                or group.status != PositionGroupStatus.CLOSED.value
                or leg.current_quantity != 0
                or leg.average_exit_price != average
                or leg.closed_at is None or _stored_utc(leg.closed_at) != closed_at
                or group.closed_at is None or _stored_utc(group.closed_at) != closed_at
            ):
                raise ValueError("persisted closure conflicts with its fills")
        else:
            if (
                leg.status != PositionLegStatus.OPEN.value
                or group.status != PositionGroupStatus.OPEN.value
                or leg.current_quantity != quantity
                or order.local_status != ExecutionOrderStatus.ACCEPTED.value
            ):
                raise ValueError("protective exit requires the complete open position")
            self._project_filled_order(order, order.venue_order_id, rows, average)
            leg.current_quantity = Decimal("0")
            leg.average_exit_price = average
            leg.status = PositionLegStatus.CLOSED.value
            leg.closed_at = closed_at
            leg.updated_at = max(_stored_utc(leg.updated_at), rows[-1].created_at)
            group.status = PositionGroupStatus.CLOSED.value
            group.closed_at = closed_at
            group.updated_at = max(_stored_utc(group.updated_at), rows[-1].created_at)
        return {
            "previous_status": "OPEN",
            "target_status": "CLOSED",
            "reason": (
                "STOP_LOSS" if order.order_type == OrderType.STOP_MARKET.value else "TAKE_PROFIT"
            ),
            "realized_result": realized,
        }

    async def _require_protection_ack(
        self, session: AsyncSession, order: ExecutionOrderModel, entry_id: str, leg_side: str,
    ) -> None:
        ack = await ExecutionLedgerRepository(session).get_by_event_id(
            user_id=order.user_id,
            event_id=f"{order.order_id}:{ExecutionLedgerEventType.ORDER_ACCEPTED.value}",
        )
        trigger = ack.payload.get("trigger_price") if ack is not None else None
        if not isinstance(trigger, str):
            raise ValueError("protective order has no acknowledged trigger evidence")
        await ExecutionLedgerPersistenceService(session).persist(
            event=self._protection_event(order, entry_id, leg_side, Decimal(trigger)),
            mutate_projection=_require_existing_event,
        )

    async def _record_peer_cancellation(
        self,
        session: AsyncSession,
        entry: ExecutionOrderModel,
        leg: PositionLegModel,
        executed: ExecutionOrderModel,
        peer: ExecutionOrderModel,
        observed: VenueOrderResult,
        recorded_at: datetime,
        replay: bool,
    ) -> None:
        expected = ExecutionOrderStatus.CANCELLED if replay else ExecutionOrderStatus.ACCEPTED
        if (
            observed.state is not VenueOrderState.CANCELLED
            or observed.venue_order_id is None
            or str(observed.venue_order_id) != peer.venue_order_id
            or str(observed.client_order_id) != peer.client_order_id
            or observed.requested_quantity != peer.requested_quantity
            or observed.filled_quantity != 0 or observed.average_fill_price is not None
            or peer.local_status != expected.value
            or peer.filled_quantity != 0 or peer.average_fill_price is not None
            or peer.filled_at is not None or await _stored_fills(session, peer.order_id)
            or peer.accepted_at is None or _stored_utc(peer.accepted_at) > recorded_at
            or (peer.cancelled_at is not None) != replay
        ):
            raise ValueError("peer protection cancellation conflicts with order or fill evidence")
        await self._require_protection_ack(session, peer, entry.order_id, leg.side)
        cancelled_at = recorded_at if peer.cancelled_at is None else _stored_utc(peer.cancelled_at)
        if not _stored_utc(peer.accepted_at) <= cancelled_at <= recorded_at:
            raise ValueError("peer cancellation observation time conflicts with its projection")
        if replay and (
            peer.last_venue_status != VenueOrderState.CANCELLED.value
            or peer.last_venue_observed_at is None
            or _stored_utc(peer.last_venue_observed_at) != cancelled_at
            or peer.venue_observation_source != _PROTECTION_SOURCE
        ):
            raise ValueError("persisted peer is missing its cancellation observation")
        event = self._event(
            peer, None, ExecutionLedgerEventType.ORDER_CANCELLED,
            {
                "entry_order_id": entry.order_id,
                "executed_protection_order_id": executed.order_id,
                "venue_order_id": peer.venue_order_id,
                "client_order_id": peer.client_order_id,
            },
            cancelled_at=cancelled_at,
        )

        async def cancel_projection(current: AsyncSession) -> None:
            peer.local_status = ExecutionOrderStatus.CANCELLED.value
            peer.cancelled_at = cancelled_at
            peer.last_venue_status = VenueOrderState.CANCELLED.value
            peer.last_venue_observed_at = cancelled_at
            peer.venue_observation_source = _PROTECTION_SOURCE
            peer.updated_at = max(_stored_utc(peer.updated_at), cancelled_at)
            await current.flush()

        result = await ExecutionLedgerPersistenceService(session).persist(
            event=event,
            mutate_projection=_require_existing_event if replay else cancel_projection,
        )
        if not replay and result.disposition is LedgerPersistDisposition.DUPLICATE:
            raise ValueError("peer cancellation event exists without its projection")

    @staticmethod
    def _build_fills(
        order: ExecutionOrderModel,
        venue_order: VenueOrderResult,
        fills: tuple[VenueFill, ...],
        recorded_at: datetime,
    ) -> tuple[ExecutionFillModel, ...]:
        rows: dict[str, ExecutionFillModel] = {}
        for fill in fills:
            if (
                _scope(order) != _venue_scope(fill.account_id, fill.instrument_id)
                or fill.venue_order_id != venue_order.venue_order_id
                or fill.client_order_id not in (None, venue_order.client_order_id)
                or fill.side.value != order.side
                or fill.venue_fill_id is None
                or not _stored_utc(order.created_at) <= fill.executed_at <= fill.observed_at
                or fill.observed_at > recorded_at
            ):
                raise ValueError("fill conflicts with entry ownership or observation time")
            if not all(_fits_storage(value) for value in (fill.quantity, fill.price, fill.fee)):
                raise ValueError("fill precision exceeds canonical storage")
            venue_fill_id = str(fill.venue_fill_id)
            key = json.dumps([order.venue_id, order.account_value, venue_fill_id])
            fill_id = "venue-fill:" + sha256(key.encode("utf-8")).hexdigest()
            if fill_id in rows:
                raise ValueError("duplicate venue fill in opening evidence")
            rows[fill_id] = ExecutionFillModel(
                fill_id=fill_id,
                order_id=order.order_id,
                user_id=order.user_id,
                venue_id=order.venue_id,
                account_value=order.account_value,
                venue_fill_id=venue_fill_id,
                quantity=fill.quantity,
                price=fill.price,
                fee=fill.fee,
                fee_currency=fill.fee_currency,
                executed_at=fill.executed_at,
                received_at=fill.observed_at,
                created_at=recorded_at,
                source="VENUE_FILL_OBSERVATION",
            )
        return tuple(sorted(rows.values(), key=lambda row: (row.executed_at, row.fill_id)))

    @staticmethod
    def _project_opening(
        order: ExecutionOrderModel,
        leg: PositionLegModel,
        group: PositionGroupModel,
        venue_order: VenueOrderResult,
        rows: tuple[ExecutionFillModel, ...],
        average: Decimal,
    ) -> None:
        if (
            leg.status != PositionLegStatus.PENDING.value
            or leg.filled_quantity != 0
            or leg.current_quantity != 0
            or group.status != PositionGroupStatus.PENDING.value
            or order.local_status in (
                ExecutionOrderStatus.REJECTED.value,
                ExecutionOrderStatus.CANCELLED.value,
            )
        ):
            raise ValueError("entry cannot overwrite an existing position lifecycle")
        if rows[0].executed_at < max(_stored_utc(leg.created_at), _stored_utc(group.created_at)):
            raise ValueError("execution time precedes the position ownership root")
        if order.local_status == ExecutionOrderStatus.FILLED.value and (
            order.filled_quantity != order.requested_quantity
            or order.average_fill_price != average
        ):
            raise ValueError("confirmed fills conflict with the existing filled order")
        FilledEntryPersistenceService._project_filled_order(
            order, str(venue_order.venue_order_id), rows, average,
        )
        leg.filled_quantity = order.requested_quantity
        leg.current_quantity = order.requested_quantity
        leg.average_entry_price = average
        leg.status = PositionLegStatus.OPEN.value
        leg.opened_at = rows[0].executed_at
        leg.updated_at = max(_stored_utc(leg.updated_at), rows[-1].created_at)
        group.status = PositionGroupStatus.OPEN.value
        group.opened_at = leg.opened_at
        group.updated_at = max(_stored_utc(group.updated_at), rows[-1].created_at)

    @staticmethod
    def _project_filled_order(
        order: ExecutionOrderModel,
        venue_order_id: str,
        rows: tuple[ExecutionFillModel, ...],
        average: Decimal,
    ) -> None:
        if order.accepted_at and _stored_utc(order.accepted_at) > rows[-1].executed_at:
            raise ValueError("execution time precedes recorded order acceptance")
        order.venue_order_id = venue_order_id
        order.filled_quantity = order.requested_quantity
        order.average_fill_price = average
        order.local_status = ExecutionOrderStatus.FILLED.value
        order.filled_at = rows[-1].executed_at
        order.updated_at = max(_stored_utc(order.updated_at), rows[-1].created_at)

    @classmethod
    def _fill_event(
        cls, order: ExecutionOrderModel, fill: ExecutionFillModel,
    ) -> ExecutionLedgerEventModel:
        return cls._event(
            order, fill, ExecutionLedgerEventType.FILL_RECORDED,
            {
                "venue_fill_id": fill.venue_fill_id,
                "quantity": _decimal_text(fill.quantity),
                "price": _decimal_text(fill.price),
                "fee": _decimal_text(fill.fee),
                "fee_currency": fill.fee_currency,
            },
        )

    @classmethod
    def _protection_event(
        cls, order: ExecutionOrderModel, entry_id: str, leg_side: str, trigger: Decimal,
    ) -> ExecutionLedgerEventModel:
        if not trigger.is_finite() or trigger <= 0:
            raise ValueError("invalid protective trigger")
        return cls._event(
            order, None, ExecutionLedgerEventType.ORDER_ACCEPTED,
            {
                "entry_order_id": entry_id,
                "venue_order_id": order.venue_order_id,
                "client_order_id": order.client_order_id,
                "order_type": order.order_type,
                "quantity": _decimal_text(order.requested_quantity),
                "side": order.side,
                "position_side": position_side_for_leg(TradeSide(leg_side)).value,
                "trigger_price": _decimal_text(trigger),
            },
        )

    @staticmethod
    def _event(
        order: ExecutionOrderModel,
        fill: ExecutionFillModel | None,
        event_type: ExecutionLedgerEventType,
        payload: dict[str, object],
        *,
        cancelled_at: datetime | None = None,
    ) -> ExecutionLedgerEventModel:
        occurred_at = (cancelled_at or order.accepted_at) if fill is None else fill.executed_at
        if occurred_at is None:
            raise ValueError("protective order acceptance timestamp is missing")
        source = _PROTECTION_SOURCE if fill is None else fill.source
        identity = order.order_id if fill is None else fill.fill_id
        return ExecutionLedgerEventModel(
            event_id=f"{identity}:{event_type.value}",
            event_type=event_type.value,
            event_version=1,
            user_id=order.user_id,
            plan_id=order.plan_id,
            group_id=order.group_id,
            leg_id=order.leg_id,
            order_id=order.order_id,
            fill_id=None if fill is None else fill.fill_id,
            venue_id=order.venue_id,
            account_value=order.account_value,
            instrument_venue_id=order.instrument_venue_id,
            native_symbol=order.native_symbol,
            instrument_type=order.instrument_type,
            asset_class=order.asset_class,
            occurred_at=occurred_at,
            recorded_at=(cancelled_at or order.created_at) if fill is None else fill.created_at,
            source=source,
            evidence_source=source,
            evidence_quality="CANONICAL",
            schema_version=1,
            payload=payload,
        )
