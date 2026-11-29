"""Use open local orders for open venue order comparison."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from apps.core.application.reconciliation_acquisition import (
    ReconciliationAcquisitionScope,
    StartupReconciliationAcquisition,
)
from apps.core.application.reconciliation_detector import detect_reconciliation
from apps.core.domain.execution_orders import (
    ExecutionFill,
    ExecutionOrder,
    ExecutionOrderStatus,
)
from apps.core.domain.orders import OrderSide, OrderType
from apps.core.domain.reconciliation import ReconciliationDiscrepancyKind
from apps.core.ports.reconciliation_snapshot import LocalReconciliationSnapshot
from apps.core.ports.venue import VenueFill, VenueOrderResult, VenueOrderState
from apps.core.ports.venue_account import (
    VenueAccountObservationState,
    VenueAccountState,
)
from packages.contracts.identities import (
    AccountId,
    AssetClass,
    ClientOrderId,
    FillId,
    InstrumentId,
    InstrumentType,
    OrderId,
    VenueFillId,
    VenueId,
    VenueOrderId,
)

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
VENUE = VenueId('BINGX')
ACCOUNT = AccountId(venue_id=VENUE, value=1)
INSTRUMENT = InstrumentId(venue_id=VENUE, native_symbol='BTCUSDT',
                          instrument_type=InstrumentType.PERPETUAL,
                          asset_class=AssetClass.CRYPTO)
SCOPE = ReconciliationAcquisitionScope(
    user_id=70001, account_id=ACCOUNT, instrument_id=INSTRUMENT,
)


def order(name: str, status: ExecutionOrderStatus) -> ExecutionOrder:
    quantity = Decimal('0')
    if status is ExecutionOrderStatus.PARTIALLY_FILLED:
        quantity = Decimal('0.5')
    elif status is ExecutionOrderStatus.FILLED:
        quantity = Decimal('1')
    pending = status is ExecutionOrderStatus.PENDING
    return ExecutionOrder(
        order_id=OrderId(name), plan_id='plan', group_id='group', leg_id='leg',
        account_id=ACCOUNT, instrument_id=INSTRUMENT,
        client_order_id=ClientOrderId('client-' + name),
        venue_order_id=VenueOrderId('venue-' + name),
        side=OrderSide.BUY, order_type=OrderType.MARKET,
        requested_quantity=Decimal('1'), filled_quantity=quantity,
        average_fill_price=Decimal('50000') if quantity else None,
        limit_price=None, reduce_only=False, status=status,
        rejection_reason='rejected' if status is ExecutionOrderStatus.REJECTED
        else None,
        submitted_at=None if pending else NOW,
        accepted_at=None if pending else NOW,
        filled_at=NOW if status is ExecutionOrderStatus.FILLED else None,
        cancelled_at=NOW if status is ExecutionOrderStatus.CANCELLED else None,
        created_at=NOW, updated_at=NOW,
    )


def fill(name: str) -> ExecutionFill:
    return ExecutionFill(
        fill_id=FillId('local-' + name), order_id=OrderId(name),
        venue_fill_id=VenueFillId('fill-' + name), quantity=Decimal('1'),
        price=Decimal('50000'), fee=Decimal('1'), fee_currency='USDT',
        executed_at=NOW, created_at=NOW,
    )


def venue_fill(name: str) -> VenueFill:
    return VenueFill(
        account_id=ACCOUNT, instrument_id=INSTRUMENT,
        venue_fill_id=VenueFillId('fill-' + name),
        venue_order_id=VenueOrderId('venue-' + name),
        client_order_id=ClientOrderId('client-' + name), side=OrderSide.BUY,
        quantity=Decimal('1'), price=Decimal('50000'), fee=Decimal('1'),
        fee_currency='USDT', executed_at=NOW, observed_at=NOW,
    )


class Local:
    def __init__(self, orders, fills=()):
        self.snapshot = LocalReconciliationSnapshot(
            user_id=SCOPE.user_id, account_id=ACCOUNT,
            instrument_id=INSTRUMENT, orders=orders, fills=fills, positions=(),
        )

    async def load(self, *, user_id, account_id, instrument_id):
        assert (user_id, account_id, instrument_id) == (
            SCOPE.user_id, ACCOUNT, INSTRUMENT,
        )
        return self.snapshot


class Venue:
    def __init__(self, fills=(), orders=()):
        self.fills = fills
        self.orders = orders

    async def get_account_state(self, *, account_id):
        return VenueAccountState(
            account_id=account_id, state=VenueAccountObservationState.CURRENT,
            observed_at=NOW, balances=(),
        )

    async def get_open_orders(self, *, account_id, instrument_id):
        return self.orders

    async def get_positions(self, *, account_id):
        return ()

    async def get_fills(self, *, account_id, instrument_id):
        return self.fills

    async def submit_order(self, request):
        raise AssertionError('venue write attempted')

    async def cancel_order(self, **kwargs):
        raise AssertionError('venue write attempted')


def acquire(orders, fills=(), observed_fills=(), observed_orders=()):
    runtime = StartupReconciliationAcquisition(
        local=Local(orders, fills),
        venue=Venue(observed_fills, observed_orders),
    )
    return asyncio.run(runtime.acquire(SCOPE))


def detect(result):
    return detect_reconciliation(
        user_id=result.user_id, account_id=result.account_id,
        instrument_id=result.instrument_id, source_state=result.source_state,
        observed_at=result.observed_at, local_orders=result.local_orders,
        order_comparison_local_orders=result.order_comparison_local_orders,
        venue_orders=result.venue_orders, local_fills=result.local_fills,
        venue_fills=result.venue_fills, local_positions=result.local_positions,
        venue_positions=result.venue_positions,
    )


@pytest.mark.parametrize('status', list(ExecutionOrderStatus))
def test_only_terminal_orders_are_excluded_from_open_comparison(status):
    item = order(status.value.lower(), status)
    result = acquire((item,))
    terminal = {
        ExecutionOrderStatus.FILLED,
        ExecutionOrderStatus.CANCELLED,
        ExecutionOrderStatus.REJECTED,
    }
    assert result.local_orders == (item,)
    assert result.order_comparison_local_orders == (
        () if status in terminal else (item,)
    )


def test_closed_order_does_not_hide_missing_active_order():
    closed = order('closed', ExecutionOrderStatus.FILLED)
    active = order('active', ExecutionOrderStatus.ACCEPTED)
    result = detect(acquire((closed, active)))
    missing = [d for d in result.discrepancies if d.kind is (
        ReconciliationDiscrepancyKind.LOCAL_ORDER_MISSING_ON_VENUE
    )]
    assert len(missing) == 1
    assert missing[0].local_reference == 'active'


def test_closed_order_still_owns_fills_in_reconciliation():
    closed = order('closed', ExecutionOrderStatus.FILLED)
    result = detect(acquire(
        (closed,), (fill('closed'),), (venue_fill('closed'),),
    ))
    assert result.discrepancies == ()


def test_venue_open_order_is_not_hidden_by_local_terminal_order():
    closed = order('closed', ExecutionOrderStatus.FILLED)
    venue_open = VenueOrderResult(
        client_order_id=ClientOrderId('client-closed'),
        venue_order_id=VenueOrderId('venue-closed'),
        state=VenueOrderState.ACCEPTED, requested_quantity=Decimal('1'),
        filled_quantity=Decimal('0'), average_fill_price=None,
    )
    result = detect(acquire((closed,), observed_orders=(venue_open,)))
    assert any(d.kind is (
        ReconciliationDiscrepancyKind.VENUE_ORDER_UNKNOWN_LOCALLY
    ) for d in result.discrepancies)


def test_open_order_query_failure_remains_fail_closed():
    class BrokenVenue(Venue):
        async def get_open_orders(self, *, account_id, instrument_id):
            raise RuntimeError('venue unavailable')

    acquisition = StartupReconciliationAcquisition(
        local=Local(()), venue=BrokenVenue(),
    )
    with pytest.raises(RuntimeError, match='venue unavailable'):
        asyncio.run(acquisition.acquire(SCOPE))
