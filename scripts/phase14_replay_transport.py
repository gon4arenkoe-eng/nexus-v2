"""BingX adapter transport for the deterministic in-memory replay."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from apps.core.application.legacy_reference_replay import (
    ReplayBingXClient,
    ReplaySafetyError,
    ReplayScenario,
)


class BingXReplayTransport:
    """Translate replay observations through the existing BingX adapter."""

    def __init__(
        self,
        scenario: ReplayScenario,
        *,
        approved_opening_leverage: Decimal | None = None,
    ) -> None:
        if approved_opening_leverage is not None and (
            not approved_opening_leverage.is_finite()
            or approved_opening_leverage < 1
            or approved_opening_leverage != approved_opening_leverage.to_integral_value()
        ):
            raise ValueError("approved replay leverage must be a positive integer")
        self.replay = ReplayBingXClient(scenario)
        self.client_order_ids: dict[str, str] = {}
        self._approved_opening_leverage = (
            int(approved_opening_leverage)
            if approved_opening_leverage is not None
            else None
        )

    def prepare_opening_leverage(self, symbol: str, position_side: str) -> None:
        approved = self._approved_opening_leverage
        if approved is None:
            raise ReplaySafetyError("missing approved replay opening leverage")
        self.replay.configure_position_leverage(symbol, position_side, approved)
        self._confirmed_opening_leverage(symbol, position_side)

    def _confirmed_opening_leverage(self, symbol: str, position_side: str) -> int:
        observed = self.replay.configured_position_leverage(symbol, position_side)
        if observed is None or observed != self._approved_opening_leverage:
            raise ReplaySafetyError(
                f"unconfirmed replay opening leverage for {symbol} {position_side}"
                f" (approved {self._approved_opening_leverage}, observed {observed})"
            )
        return observed

    async def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, str],
    ) -> Mapping[str, object]:
        route = (method, path)
        if route == ("POST", "/openApi/swap/v2/trade/order"):
            if params["type"] in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
                trigger = float(params["stopPrice"])
                side = "BUY" if params["positionSide"] == "SHORT" else "SELL"
                if params["side"] != side:
                    raise ValueError(
                        "replay protection must reduce its position"
                    )
                protection = await self.replay.set_stop_loss_take_profit(
                    params["symbol"],
                    params["positionSide"],
                    float(params["quantity"]),
                    stop_loss=trigger
                    if params["type"] == "STOP_MARKET"
                    else None,
                    take_profit=trigger
                    if params["type"] == "TAKE_PROFIT_MARKET"
                    else None,
                )
                order_id = str(protection[0]["result"]["data"]["orderId"])
            else:
                leverage = None
                if self._approved_opening_leverage is not None:
                    leverage = self._confirmed_opening_leverage(
                        params["symbol"], params["positionSide"]
                    )
                result = await self.replay.place_order(
                    symbol=params["symbol"],
                    side=params["side"],
                    size=float(params["quantity"]),
                    order_type=params["type"],
                    position_side=params["positionSide"],
                    leverage=leverage if leverage is not None else 1,
                    configure_leverage=leverage is None,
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
                for row in await self.replay.get_open_orders(
                    params.get("symbol")
                )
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
                    "time": int(
                        datetime.fromisoformat(row["filled_at"]).timestamp()
                        * 1000
                    ),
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
                    "leverage": row.get("leverage"),
                }
                for row in await self.replay.get_positions()
            ]
        else:
            raise AssertionError(f"unexpected offline replay request {route}")
        return {"code": 0, "data": data}
