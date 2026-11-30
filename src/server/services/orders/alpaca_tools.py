from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal

import httpx
from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import BaseModel, Field

from ptc_agent.agent.middleware.direct_mcp import METADATA_KEY
from ptc_agent.agent.middleware.order_governance import execution_token
from ptc_agent.agent.provenance.types import hash_args
from src.config.env import EGRESS_RELAY_SECRET
from src.server.database.order_attempts import claim_dispatch, fetch_attempt_status
from src.server.services.alpaca_api import (
    ACCOUNT,
    ALPACA_VENDOR,
    CANCEL,
    EXERCISE,
    LIST_ORDERS,
    LOOKUP,
    PLACE,
    POSITIONS,
    REPLACE,
    SUBMIT,
    AlpacaRequestError,
    AlpacaCredentials,
    order_path,
    alpaca_credentials,
    request,
)
from src.server.services.alpaca_specs import OptionSymbol, OrderSpec, ReplaceSpec
from src.server.services.brokerage_capabilities import OrderAction, OrderMode
from src.server.services.brokerage_orders import AttemptStatus
from src.server.services.egress.execution_token import (
    ExecutionTokenError,
    parse_execution_token,
    verify_execution_token,
)

Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,14}$")]
Quantity = Annotated[int, Field(gt=0, strict=True)]
Price = Annotated[
    str, Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,4})?$", max_length=20)
]
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
OrderId = Annotated[str, Field(pattern=rf"^{_UUID}$")]
OrderRef = Annotated[str, Field(pattern=rf"^(?:la-)?{_UUID}$")]


# Publish JSON Schema without pre-coercing the arguments whose hash was signed.
# The function validates the raw dictionary before using it.
class PlaceArgs(BaseModel):
    order: OrderSpec


class ReplaceArgs(BaseModel):
    order_id: OrderId
    changes: ReplaceSpec


async def _dispatch(
    user_id: str, expected: AlpacaCredentials, name: str, args: Mapping[str, Any]
) -> str:
    token = execution_token.get() or ""
    reason = "Refused: Alpaca order has no unused execution grant for these arguments and account mode"
    try:
        attempt_id = parse_execution_token(token).attempt_id
        row = await fetch_attempt_status(attempt_id)
        sha = (hash_args(dict(args)) or {}).get("sha256") or ""
        if not row or (
            row["user_id"] != user_id
            or row["vendor"] != ALPACA_VENDOR
            or row["server"] != expected.server
            or row["mode"] != expected.mode
            or (expected.mode == "live" and not row["approval_required"])
            or row["status"] != AttemptStatus.SUBMITTING
            or row["args_sha256"] != sha
        ):
            raise ToolException(reason)
        verify_execution_token(
            EGRESS_RELAY_SECRET,
            token,
            tool_call_id=str(row["tool_call_id"]),
            tool=name,
            args_sha256=sha,
        )
    except ExecutionTokenError:
        raise ToolException(reason) from None
    return attempt_id


async def _claim(attempt_id: str) -> None:
    if await claim_dispatch(attempt_id) is None:
        raise ToolException("Refused: Alpaca order is no longer authorized for dispatch")


def _definite_rejection(error: AlpacaRequestError) -> bool:
    return error.status_code in (400, 401, 403, 404, 422)


def _rejection(error: AlpacaRequestError) -> dict[str, Any]:
    # A timeout, rate limit or server error is not evidence that no order ran.
    if not _definite_rejection(error):
        raise ToolException(str(error)) from None
    return {"rejected_http_status": error.status_code, "code": error.code}


async def _send_order(
    client: httpx.AsyncClient,
    attempt_id: str,
    body: dict[str, Any],
    *,
    order_id: str | None = None,
) -> dict[str, Any]:
    client_order_id = f"la-{attempt_id}"
    await _claim(attempt_id)
    try:
        return await request(
            client,
            "PATCH" if order_id else "POST",
            order_path(order_id) if order_id else "orders",
            json={**body, "client_order_id": client_order_id},
        )
    except AlpacaRequestError as error:
        if _definite_rejection(error):
            return _rejection(error)
    except RuntimeError:
        pass
    # If delivery is ambiguous the client ID, not a replay, identifies the order.
    try:
        return await request(
            client,
            "GET",
            "./orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )
    except (AlpacaRequestError, RuntimeError):
        raise ToolException(
            f"Alpaca submission unconfirmed. Check client order {client_order_id} before trying again."
        ) from None


async def _check_asset(client: httpx.AsyncClient, spec: OrderSpec) -> None:
    if spec.asset_class in {"option", "option_combo"}:
        return  # The Orders API looks up OCC symbols and checks approval level.
    assert spec.symbol is not None
    asset = await request(client, "GET", "assets/" + spec.symbol.replace("/", "%2F"))
    expected = "us_equity" if spec.asset_class == "equity" else "crypto"
    if asset.get("class") != expected or asset.get("tradable") is not True:
        raise ToolException(
            f"Refused: symbol is not tradable as {spec.asset_class} on Alpaca"
        )
    if spec.asset_class == "equity" and (
        spec.notional or (spec.qty and Decimal(spec.qty) % 1)
    ):
        if asset.get("fractionable") is not True:
            raise ToolException("Refused: equity is not fractionable on Alpaca")


def alpaca_tools(
    user_id: str, expected: AlpacaCredentials, *, approval: bool
) -> list[BaseTool]:
    mode = expected.mode
    prefix = f"alpaca_{mode}_"

    def credentials() -> AlpacaCredentials:
        if alpaca_credentials(user_id, server=expected.server) != expected:
            raise ToolException(
                "Refused: Alpaca account configuration changed; start a new turn"
            )
        return expected

    def operation(name: str) -> str:
        return f"live_{name}" if mode == "live" else name

    async def authorize(name: str, args: Mapping[str, Any]) -> str:
        return await _dispatch(user_id, credentials(), operation(name), args)

    @tool(prefix + "account")
    async def account() -> dict[str, Any]:
        """Read Alpaca balances, buying power and account status."""
        async with credentials().client() as client:
            data = await request(client, "GET", "account")
        return {
            k: data[k]
            for k in (
                "status",
                "buying_power",
                "cash",
                "equity",
                "currency",
                "trading_blocked",
            )
            if k in data
        }

    @tool(prefix + "get_order")
    async def get_order(order_ref: OrderRef) -> dict[str, Any]:
        """Read the latest status and fills of one Alpaca order.

        Args:
            order_ref: Alpaca's order UUID, or the la- client reference from an unconfirmed submission.
        """
        async with credentials().client() as client:
            if order_ref.startswith("la-"):
                return await request(
                    client,
                    "GET",
                    "./orders:by_client_order_id",
                    params={"client_order_id": order_ref},
                )
            return await request(
                client, "GET", order_path(order_ref), params={"nested": "true"}
            )

    @tool(prefix + "place_limit_order")
    async def place_limit_order(
        symbol: Symbol,
        side: Literal["buy", "sell"],
        qty: Quantity,
        limit_price: Price,
    ) -> dict[str, Any]:
        """Submit a day limit order for whole shares of a US equity or ETF.

        Args:
            symbol: Uppercase Alpaca stock symbol, such as AAPL.
            side: buy or sell.
            qty: Number of whole shares.
            limit_price: Positive USD price per share as a decimal string.

        Returns:
            Alpaca's order ID and initial status, not a guarantee of execution.
        """
        args = {"symbol": symbol, "side": side, "qty": qty, "limit_price": limit_price}
        if Decimal(limit_price) <= 0:
            raise ToolException("Refused: limit price must be positive")
        async with credentials().client() as client:
            attempt_id = await authorize(PLACE, args)
            asset = await request(client, "GET", f"assets/{symbol}")
            if asset.get("class") != "us_equity" or asset.get("tradable") is not True:
                raise ToolException(
                    "Refused: symbol is not a tradable US equity on Alpaca"
                )
            return await _send_order(
                client,
                attempt_id,
                {**args, "qty": str(qty), "type": "limit", "time_in_force": "day"},
            )

    @tool(prefix + "place_order", args_schema=PlaceArgs.model_json_schema())
    async def place_order(order: dict[str, Any]) -> dict[str, Any]:
        """Submit an Alpaca order for equities, crypto, or single/multi-leg options.

        Args:
            order: Specify asset_class, type and time_in_force. Use qty or notional as decimal strings. Use OCC symbols for options and BASE/QUOTE for crypto. For equity bracket, OTO or OCO give exit prices; for trailing stop choose exactly one trail. Use order_class=mleg and legs for spreads, with a signed net limit price for limit spreads.

        Returns:
            Order ID and initial status; acceptance does not imply a fill.
        """
        # Preserve the supplied JSON for the approval hash; validate before use.
        spec = OrderSpec.model_validate(order)
        async with credentials().client() as client:
            attempt_id = await authorize(SUBMIT, {"order": order})
            await _check_asset(client, spec)
            return await _send_order(client, attempt_id, spec.body())

    @tool(prefix + "replace_order", args_schema=ReplaceArgs.model_json_schema())
    async def replace_order(order_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Modify one open Alpaca order. Notional and OTO orders cannot be replaced.

        Args:
            order_id: UUID of the order to replace.
            changes: New quantity, time in force, limit/stop price or trailing offset. Send only fields to change.

        Returns:
            The replacement order, which may have a new UUID.
        """
        validated = ReplaceArgs.model_validate(
            {"order_id": order_id, "changes": changes}
        )
        spec = validated.changes
        async with credentials().client() as client:
            attempt_id = await authorize(
                REPLACE, {"order_id": order_id, "changes": changes}
            )
            original = await request(client, "GET", order_path(order_id))
            group = original.get("order_class")
            if group == "oto" or original.get("notional") is not None:
                raise ToolException(
                    "Refused: Alpaca does not replace OTO or notional orders"
                )
            if (
                spec.limit_price is not None
                and Decimal(spec.limit_price) <= 0
                and group != "mleg"
            ):
                raise ToolException(
                    "Refused: signed replacement prices are only for option spreads"
                )
            return await _send_order(
                client,
                attempt_id,
                spec.model_dump(exclude_none=True),
                order_id=order_id,
            )

    @tool(prefix + "exercise_option")
    async def exercise_option(symbol: OptionSymbol) -> dict[str, Any]:
        """Request immediate exercise of the entire held Alpaca option position.

        Args:
            symbol: OCC symbol for the option position to exercise, not its underlying.

        Returns:
            Acknowledgment of the exercise request, not a fill or settlement.
        """
        async with credentials().client() as client:
            attempt_id = await authorize(EXERCISE, {"symbol": symbol})
            await _claim(attempt_id)
            try:
                await request(
                    client, "POST", f"positions/{symbol}/exercise", empty_ok=True
                )
            except AlpacaRequestError as error:
                return _rejection(error)
        return {"exercise_requested": True, "symbol": symbol}

    @tool(prefix + "list_orders")
    async def list_orders(
        status: Literal["open", "closed", "all"] = "open",
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> list[dict[str, Any]]:
        """List recent Alpaca open, closed or all orders, newest first, with up to 50 orders per call."""
        async with credentials().client() as client:
            return await request(
                client,
                "GET",
                "orders",
                listing=True,
                params={"status": status, "limit": limit, "nested": "true"},
            )

    @tool(prefix + "list_positions")
    async def list_positions() -> list[dict[str, Any]]:
        """List current Alpaca positions and quantities before trading or exercising options."""
        async with credentials().client() as client:
            return await request(client, "GET", "positions", listing=True)

    @tool(prefix + "cancel_order")
    async def cancel_order(order_id: OrderId) -> dict[str, Any]:
        """Request cancellation of one Alpaca order.

        Args:
            order_id: Alpaca's UUID for the order.

        Returns:
            Whether Alpaca accepted the request; read the order to confirm cancellation.
        """
        async with credentials().client() as client:
            await _claim(await authorize(CANCEL, {"order_id": order_id}))
            try:
                await request(client, "DELETE", order_path(order_id), empty_ok=True)
            except AlpacaRequestError as error:
                return _rejection(error)
        return {"cancel_requested": True, "id": order_id}

    for bound, name, action in (
        (account, ACCOUNT, None),
        (get_order, LOOKUP, None),
        (list_orders, LIST_ORDERS, None),
        (list_positions, POSITIONS, None),
        (place_order, SUBMIT, OrderAction.PLACE),
        (place_limit_order, PLACE, OrderAction.PLACE),
        (replace_order, REPLACE, OrderAction.REPLACE),
        (cancel_order, CANCEL, OrderAction.CANCEL),
        (exercise_option, EXERCISE, OrderAction.EXERCISE),
    ):
        warning = (
            "Uses real money."
            if mode == "live" and action
            else f"{expected.label} account."
        )
        asks = action is not None and (mode == "live" or approval)
        approval_note = "Requires approval. " if asks else ""
        bound.description = f"{warning} {approval_note}{bound.description}"
        bound.metadata = {
            METADATA_KEY: {
                "server": expected.server,
                "tool": operation(name),
                "vendor": ALPACA_VENDOR,
                "order": {"action": action.value, "mode": OrderMode(mode).value}
                if action
                else None,
                "approval": asks,
            }
        }
    return [
        account,
        list_positions,
        list_orders,
        get_order,
        place_order,
        replace_order,
        cancel_order,
        exercise_option,
        place_limit_order,
    ]
