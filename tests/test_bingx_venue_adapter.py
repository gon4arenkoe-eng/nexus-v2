"""BingX DEMO adapter normalization and safety tests."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from adapters.bingx.venue import (
    BINGX_VENUE_ID,
    BingXApiError,
    BingXDemoConfig,
    BingXVenueAdapter,
)
from apps.core.domain.orders import OrderSide, OrderType
from apps.core.ports.venue import (
    VenueCapability,
    VenueOrderRequest,
    VenueOrderState,
    VenuePositionSide,
)
from packages.contracts.identities import (
    AccountId,
    AssetClass,
    ClientOrderId,
    InstrumentId,
    InstrumentType,
    VenueId,
    VenueOrderId,
)


NOW = datetime(2026, 9, 12, 12, 0, tzinfo=UTC)
ACCOUNT = AccountId(venue_id=BINGX_VENUE_ID, value=7)
INSTRUMENT = InstrumentId(
    venue_id=BINGX_VENUE_ID,
    native_symbol="BTCUSDT",
    instrument_type=InstrumentType.PERPETUAL,
    asset_class=AssetClass.CRYPTO,
)


class ScriptedTransport:
    def __init__(self, *responses: Mapping[str, object]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, Mapping[str, str]]] = []

    async def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, str],
    ) -> Mapping[str, object]:
        self.calls.append((method, path, dict(params)))
        if not self.responses:
            raise AssertionError("transport response sequence exhausted")
        return self.responses.pop(0)


def _adapter(
    transport: ScriptedTransport,
    *,
    writes: bool = False,
) -> BingXVenueAdapter:
    return BingXVenueAdapter(
        transport=transport,
        config=BingXDemoConfig(allow_demo_writes=writes),
        clock=lambda: NOW,
    )


def _market_request(*, reduce_only: bool = False) -> VenueOrderRequest:
    return VenueOrderRequest(
        client_order_id=ClientOrderId("nexus-1"),
        account_id=ACCOUNT,
        instrument_id=INSTRUMENT,
        side=OrderSide.SELL if reduce_only else OrderSide.BUY,
        quantity=Decimal("0.01"),
        order_type=OrderType.MARKET,
        reduce_only=reduce_only,
    )


def test_capabilities_cover_shared_reconciliation_reads() -> None:
    adapter = _adapter(ScriptedTransport())
    for capability in (
        VenueCapability.ORDER_QUERY,
        VenueCapability.OPEN_ORDER_QUERY,
        VenueCapability.POSITION_QUERY,
        VenueCapability.ACCOUNT_QUERY,
        VenueCapability.FILL_QUERY,
        VenueCapability.HEDGE_MODE,
        VenueCapability.NATIVE_STOP_LOSS,
        VenueCapability.NATIVE_TAKE_PROFIT,
    ):
        assert adapter.capabilities.supports(capability)


def test_real_environment_is_rejected() -> None:
    with pytest.raises(ValueError, match="DEMO environment only"):
        BingXDemoConfig(environment="REAL")


def test_demo_writes_fail_closed_until_explicitly_enabled() -> None:
    async def scenario() -> None:
        adapter = _adapter(ScriptedTransport())
        with pytest.raises(PermissionError, match="explicit enablement"):
            await adapter.submit_order(_market_request())

    asyncio.run(scenario())


def test_submit_maps_canonical_market_order_to_bingx_hedge_order() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {"code": 0, "data": {"orderId": 123, "clientOrderId": "nexus-1"}}
        )
        result = await _adapter(transport, writes=True).submit_order(
            _market_request()
        )
        assert result.state is VenueOrderState.ACCEPTED
        assert result.venue_order_id == VenueOrderId("123")
        method, path, params = transport.calls[0]
        assert method == "POST"
        assert path == "/openApi/swap/v2/trade/order"
        assert params == {
            "symbol": "BTC-USDT",
            "side": "BUY",
            "positionSide": "LONG",
            "type": "MARKET",
            "quantity": "0.01",
            "clientOrderId": "nexus-1",
        }

    asyncio.run(scenario())


def test_reduce_only_sell_targets_long_position() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport({"code": 0, "data": {"orderId": 124}})
        await _adapter(transport, writes=True).submit_order(
            _market_request(reduce_only=True)
        )
        params = transport.calls[0][2]
        assert params["side"] == "SELL"
        assert params["positionSide"] == "LONG"
        assert params["reduceOnly"] == "true"

    asyncio.run(scenario())


def test_stop_market_maps_canonical_protection_to_bingx() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {"code": 0, "data": {"orderId": 125}}
        )

        request = VenueOrderRequest(
            client_order_id=ClientOrderId("nexus-stop-1"),
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            side=OrderSide.SELL,
            quantity=Decimal("0.01"),
            order_type=OrderType.STOP_MARKET,
            trigger_price=Decimal("59000"),
            position_side=VenuePositionSide.LONG,
        )

        await _adapter(
            transport,
            writes=True,
        ).submit_order(request)

        method, path, params = transport.calls[0]

        assert method == "POST"
        assert path == "/openApi/swap/v2/trade/order"
        assert params == {
            "symbol": "BTC-USDT",
            "side": "SELL",
            "positionSide": "LONG",
            "type": "STOP_MARKET",
            "quantity": "0.01",
            "clientOrderId": "nexus-stop-1",
            "stopPrice": "59000",
        }
        assert "closePosition" not in params
        assert "reduceOnly" not in params

    asyncio.run(scenario())


def test_take_profit_market_maps_canonical_protection_to_bingx() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {"code": 0, "data": {"orderId": 126}}
        )

        request = VenueOrderRequest(
            client_order_id=ClientOrderId("nexus-tp-1"),
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            side=OrderSide.SELL,
            quantity=Decimal("0.01"),
            order_type=OrderType.TAKE_PROFIT_MARKET,
            trigger_price=Decimal("65000"),
            position_side=VenuePositionSide.LONG,
        )

        await _adapter(
            transport,
            writes=True,
        ).submit_order(request)

        method, path, params = transport.calls[0]

        assert method == "POST"
        assert path == "/openApi/swap/v2/trade/order"
        assert params == {
            "symbol": "BTC-USDT",
            "side": "SELL",
            "positionSide": "LONG",
            "type": "TAKE_PROFIT_MARKET",
            "quantity": "0.01",
            "clientOrderId": "nexus-tp-1",
            "stopPrice": "65000",
        }
        assert "closePosition" not in params
        assert "reduceOnly" not in params

    asyncio.run(scenario())


def test_get_order_normalizes_filled_order() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "data": {
                    "orderId": 123,
                    "clientOrderId": "nexus-1",
                    "origQty": "0.01",
                    "executedQty": "0.01",
                    "avgPrice": "60000",
                    "status": "FILLED",
                },
            }
        )
        result = await _adapter(transport).get_order(
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            venue_order_id=VenueOrderId("123"),
        )
        assert result.state is VenueOrderState.FILLED
        assert result.filled_quantity == Decimal("0.01")
        assert result.average_fill_price == Decimal("60000")

    asyncio.run(scenario())


def test_unknown_order_status_remains_explicit_unknown() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "data": {
                    "orderId": 123,
                    "origQty": "1",
                    "executedQty": "0",
                    "status": "VENUE_NEW_STATE",
                },
            }
        )
        result = await _adapter(transport).get_order(
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            venue_order_id=VenueOrderId("123"),
        )
        assert result.state is VenueOrderState.UNKNOWN
        assert result.client_order_id == ClientOrderId("venue:123")

    asyncio.run(scenario())


def test_positions_preserve_hedge_side_identity() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "data": [
                    {
                        "symbol": "BTC-USDT",
                        "positionSide": "LONG",
                        "positionAmt": "0.4",
                        "avgPrice": "60000",
                        "markPrice": "62000",
                        "leverage": "10",
                    },
                    {
                        "symbol": "BTC-USDT",
                        "positionSide": "SHORT",
                        "positionAmt": "-0.2",
                        "avgPrice": "61000",
                        "markPrice": "60500",
                        "leverage": "5",
                    },
                ],
            }
        )
        positions = await _adapter(transport).get_positions(account_id=ACCOUNT)
        assert tuple(item.side for item in positions) == (
            VenuePositionSide.LONG,
            VenuePositionSide.SHORT,
        )
        assert tuple(item.quantity for item in positions) == (
            Decimal("0.4"),
            Decimal("0.2"),
        )
        assert tuple(item.mark_price for item in positions) == (
            Decimal("62000"),
            Decimal("60500"),
        )
        assert tuple(item.leverage for item in positions) == (
            Decimal("10"),
            Decimal("5"),
        )

    asyncio.run(scenario())


def test_demo_vst_balance_remains_vst_canonical_asset() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "data": {
                    "balance": {
                        "asset": "VST",
                        "balance": "100000",
                        "availableMargin": "90000",
                    }
                },
            }
        )
        state = await _adapter(transport).get_account_state(account_id=ACCOUNT)
        assert state.balances[0].currency == "VST"
        assert state.balances[0].total == Decimal("100000")
        assert state.balances[0].available == Decimal("90000")
        assert state.observed_at == NOW

    asyncio.run(scenario())


def test_v3_balance_array_normalizes_canonical_balance() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "msg": "",
                "data": [
                    {
                        "userId": "masked",
                        "asset": "VST",
                        "balance": "100000",
                        "equity": "100000",
                        "unrealizedProfit": "0",
                        "realisedProfit": "0",
                        "availableMargin": "99000",
                        "usedMargin": "1000",
                        "freezedMargin": "0",
                    }
                ],
            }
        )

        state = await _adapter(transport).get_account_state(
            account_id=ACCOUNT
        )

        assert len(state.balances) == 1
        assert state.balances[0].currency == "VST"
        assert state.balances[0].total == Decimal("100000")
        assert state.balances[0].available == Decimal("99000")

    asyncio.run(scenario())


def test_all_fill_orders_normalizes_documented_fill_contract() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {
                "code": 0,
                "msg": "",
                "data": [
                    {
                        "tradeId": "55",
                        "orderId": "123",
                        "symbol": "BTC-USDT",
                        "side": "BUY",
                        "price": "60000",
                        "quantity": "0.01",
                        "realizedPnl": "0",
                        "fee": "0",
                        "closeTime": 1789214400000,
                    }
                ],
            }
        )

        fills = await _adapter(transport).get_fills(
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            since=datetime(2026, 9, 12, 11, 0, tzinfo=UTC),
        )

        assert len(fills) == 1

        fill = fills[0]
        assert fill.venue_fill_id is not None
        assert fill.venue_fill_id.value == "55"
        assert fill.venue_order_id == VenueOrderId("123")
        assert fill.side is OrderSide.BUY
        assert fill.quantity == Decimal("0.01")
        assert fill.price == Decimal("60000")
        assert fill.fee == Decimal("0")
        assert fill.executed_at == datetime(
            2026,
            9,
            12,
            12,
            0,
            tzinfo=UTC,
        )

        method, path, params = transport.calls[0]

        assert method == "GET"
        assert path == "/openApi/swap/v2/trade/allFillOrders"
        assert params == {
            "tradingUnit": "COIN",
            "startTs": "1789210800000",
            "endTs": "1789214400000",
        }

    asyncio.run(scenario())


def test_vst_fill_history_reads_all_pages_and_preserves_trade_identity() -> None:
    def history_page(
        trade_id: str,
        filled_time: str,
    ) -> Mapping[str, object]:
        return {
            "code": 0,
            "data": {
                "total": 2,
                "fill_history_orders": [
                    {
                        "tradeId": trade_id,
                        "orderId": "2126940655235108864",
                        "clientOrderID": "nexus-vst-pilot",
                        "symbol": "BTC-USDT",
                        "side": "BUY",
                        "qty": "0.0001",
                        "price": "59520.4",
                        "commission": "-0.002976",
                        "commissionAsset": "VST",
                        "filledTime": filled_time,
                    }
                ],
            },
        }

    transport = ScriptedTransport(
        {"code": 0, "data": {"fill_orders": [{"symbol": "BTC-USDT", "volume": "0.0001"}]}},
        history_page("610010591", "2026-09-12T19:25:47.000+08:00"),
        history_page("610010573", "2026-09-12T19:25:44.000+08:00"),
    )
    since = datetime(2026, 9, 12, 11, 0, tzinfo=UTC)

    fills = asyncio.run(_adapter(transport).get_fills(
        account_id=ACCOUNT, instrument_id=INSTRUMENT, since=since,
    ))

    assert [fill.venue_fill_id.value for fill in fills if fill.venue_fill_id] == [
        "610010573", "610010591",
    ]
    assert fills[0].executed_at == datetime(2026, 9, 12, 11, 25, 44, tzinfo=UTC)
    for fill in fills:
        assert fill.venue_order_id == VenueOrderId("2126940655235108864")
        assert fill.client_order_id == ClientOrderId("nexus-vst-pilot")
        assert fill.side is OrderSide.BUY
        assert fill.quantity == Decimal("0.0001")
        assert fill.price == Decimal("59520.4")
        assert fill.fee == Decimal("0.002976")
        assert fill.fee_currency == "VST"

    first_page, second_page = transport.calls[1:]
    assert first_page[:2] == second_page[:2] == (
        "GET", "/openApi/swap/v2/trade/fillHistory",
    )
    assert first_page[2] == {
        "symbol": "BTC-USDT", "startTs": "1789210800000", "endTs": "1789214400000",
        "pageIndex": "1", "pageSize": "100",
    }
    assert second_page[2] == {**first_page[2], "pageIndex": "2"}


@pytest.mark.parametrize("total", [0, 2])
def test_vst_fill_history_distinguishes_empty_from_incomplete(total: int) -> None:
    transport = ScriptedTransport(
        {"code": 0, "data": {"fill_orders": []}},
        {"code": 0, "data": {"total": total, "fill_history_orders": []}},
    )

    get_fills = _adapter(transport).get_fills(account_id=ACCOUNT, instrument_id=INSTRUMENT)
    if total:
        with pytest.raises(ValueError, match="incomplete BingX fill history"):
            asyncio.run(get_fills)
    else:
        assert asyncio.run(get_fills) == ()
    assert len(transport.calls) == 2


def test_fill_side_recovers_from_matching_historical_order() -> None:
    class FillSideRecoveryTransport:
        def __init__(self) -> None:
            self.calls: list[
                tuple[str, str, Mapping[str, str]]
            ] = []

        async def request(
            self,
            method: str,
            path: str,
            params: Mapping[str, str],
        ) -> Mapping[str, object]:
            self.calls.append(
                (method, path, params)
            )

            if path.endswith("/trade/allFillOrders"):
                return {
                    "code": 0,
                    "msg": "",
                    "data": [
                        {
                            "tradeId": "fill-side-recovery",
                            "orderId": "777",
                            "symbol": "BTC-USDT",
                            "side": "",
                            "price": "60000",
                            "quantity": "0.01",
                            "fee": "0",
                            "closeTime": 1789214400000,
                        }
                    ],
                }

            if path.endswith("/trade/allOrders"):
                return {
                    "code": 0,
                    "msg": "",
                    "data": [
                        {
                            "orderId": "777",
                            "symbol": "BTC-USDT",
                            "side": "SELL",
                            "status": "FILLED",
                        }
                    ],
                }

            raise AssertionError(
                (method, path, params)
            )

    async def scenario() -> None:
        transport = FillSideRecoveryTransport()

        fills = await _adapter(
            transport
        ).get_fills(
            account_id=ACCOUNT,
            instrument_id=INSTRUMENT,
            since=datetime(
                2026,
                9,
                12,
                11,
                0,
                tzinfo=UTC,
            ),
        )

        assert len(fills) == 1
        assert fills[0].side is OrderSide.SELL

        assert [
            path
            for _, path, _ in transport.calls
        ] == [
            "/openApi/swap/v2/trade/allFillOrders",
            "/openApi/swap/v2/trade/allOrders",
        ]

    asyncio.run(scenario())


def test_fill_query_requires_instrument_fail_closed() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError, match="requires instrument_id"):
            await _adapter(ScriptedTransport()).get_fills(account_id=ACCOUNT)

    asyncio.run(scenario())


def test_rate_limit_error_is_classified_retryable() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport(
            {"code": 100410, "msg": "rate limit exceeded", "data": {}}
        )
        with pytest.raises(BingXApiError) as error:
            await _adapter(transport).get_positions(account_id=ACCOUNT)
        assert error.value.code == 100410
        assert error.value.retryable is True

    asyncio.run(scenario())


def test_wrong_venue_identity_fails_closed_before_transport() -> None:
    async def scenario() -> None:
        transport = ScriptedTransport()
        other = AccountId(venue_id=VenueId("OTHER"), value=1)
        with pytest.raises(ValueError, match="belong to BINGX"):
            await _adapter(transport).get_positions(account_id=other)
        assert transport.calls == []

    asyncio.run(scenario())
