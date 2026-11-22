"""Do not publish a global match while reconciliation findings remain."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from infra.persistence.repositories.control_plane_read import (
    ControlPlaneReadRepository,
)


NOW = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)


class Rows:
    def __init__(self, values):
        self.values = values

    def scalars(self):
        return self

    def all(self):
        return self.values


def event(kind, payload, *, offset=0, symbol='BTCUSDT', venue='BINGX'):
    return SimpleNamespace(
        event_type=kind,
        payload=payload,
        occurred_at=NOW + timedelta(seconds=offset),
        native_symbol=symbol,
        venue_id=venue,
    )


def overview(events):
    async def scenario():
        session = AsyncSession()
        session.get = AsyncMock(return_value=SimpleNamespace(active=True))
        session.execute = AsyncMock(side_effect=[
            Rows([]), Rows([]), Rows([]), Rows(events), Rows([]),
        ])
        try:
            return await ControlPlaneReadRepository(session).overview(
                workspace_id='ws-a', user_id=7,
            )
        finally:
            await session.close()

    return asyncio.run(scenario())


def finding():
    return event(
        'RECONCILIATION_DISCREPANCY',
        {'discrepancy_id': 'btc-order', 'kind': 'ORDER_STATE_DRIFT',
         'subject': 'ORDER', 'local_value': 'NEW', 'venue_value': 'FILLED'},
    )


def terminal(state, *, offset=1, symbol='ETHUSDT', venue='BINANCE'):
    kind = 'RECONCILIATION_COMPLETED'
    if state in {'STALE', 'DEGRADED', 'UNAVAILABLE', 'UNKNOWN'}:
        kind = 'RECONCILIATION_DEGRADED'
    return event(kind, {'result_state': state}, offset=offset,
                 symbol=symbol, venue=venue)


def test_match_cannot_hide_known_open_discrepancy_from_another_scope():
    value = overview([finding(), terminal('MATCHED')])
    assert value.reconciliation_state == 'UNKNOWN'
    assert value.reconciliation_discrepancy_count == 1
    assert value.reconciliation_discrepancies[0].discrepancy_id == 'btc-order'
    assert value.reconciliation_discrepancies[0].symbol == 'BTCUSDT'
    assert value.reconciliation_last_sync == NOW + timedelta(seconds=1)


def test_unscoped_old_discrepancy_makes_global_match_unknown():
    legacy = event('RECONCILIATION_DISCREPANCY', {'kind': 'ORDER_STATE_DRIFT'})
    value = overview([legacy, terminal('MATCHED')])
    assert value.reconciliation_state == 'UNKNOWN'
    assert value.reconciliation_discrepancy_count is None
    assert value.reconciliation_discrepancies == ()


def test_new_match_remains_available_after_recorded_resolution():
    resolved = event('RECONCILIATION_RESOLVED',
                     {'discrepancy_id': 'btc-order'}, offset=1)
    value = overview([finding(), resolved, terminal('MATCHED', offset=2)])
    assert value.reconciliation_state == 'MATCHED'
    assert value.reconciliation_discrepancy_count == 0
    assert value.reconciliation_discrepancies == ()


@pytest.mark.parametrize('state', [
    'STALE', 'DEGRADED', 'UNAVAILABLE', 'UNKNOWN', 'DISCREPANCY',
])
def test_other_states_remain_visible_with_open_discrepancy(state):
    value = overview([finding(), terminal(state)])
    assert value.reconciliation_state == state
    assert value.reconciliation_discrepancy_count == 1


def test_no_terminal_remains_unknown_with_finding_visible():
    value = overview([finding()])
    assert value.reconciliation_state == 'UNKNOWN'
    assert value.reconciliation_discrepancy_count == 1
