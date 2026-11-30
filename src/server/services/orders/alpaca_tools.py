from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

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
    ACTIVITIES,
    ADD_WATCHLIST_SYMBOL,
    ALPACA_VENDOR,
    ASSET,
    CALENDAR,
    CANCEL,
    CLOCK,
    CREATE_WATCHLIST,
    DELETE_WATCHLIST,
    EXERCISE,
    GET_WATCHLIST,
    LIST_ORDERS,
    LIST_WATCHLISTS,
    LOOKUP,
    PLACE,
    PORTFOLIO_HISTORY,
    POSITIONS,
    REMOVE_WATCHLIST_SYMBOL,
    REPLACE,
    SUBMIT,
    UPDATE_WATCHLIST,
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
# Watchlists hold any tradable asset, crypto pairs included (BASE/QUOTE).
WatchlistSymbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-/]{0,24}$")]
WatchlistName = Annotated[str, Field(min_length=1, max_length=64)]
# A watchlist is addressed by id or by its name, which is unique per account.
WatchlistRef = Annotated[str, Field(min_length=1, max_length=64)]
SymbolList = Annotated[list[WatchlistSymbol], Field(max_length=100)]
DateOnly = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Period = Literal["1D", "1W", "1M", "3M", "6M", "1A", "all"]
Timeframe = Literal["1Min", "5Min", "15Min", "30Min", "1H", "1D"]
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


# What a watchlist read keeps: the account id and every margin and borrow field
# are the broker's own bookkeeping, and the model needs the symbols and whether
# they can be traded, not a second copy of the asset registry.
_WATCHLIST_FIELDS = ("id", "name", "created_at", "updated_at")
_ASSET_FIELDS = ("symbol", "name", "class", "exchange", "tradable", "fractionable")


def _watchlist(data: dict[str, Any], *, assets: bool = True) -> dict[str, Any]:
    out = {key: data[key] for key in _WATCHLIST_FIELDS if key in data}
    if assets:
        out["assets"] = [
            {key: asset[key] for key in _ASSET_FIELDS if key in asset}
            for asset in data.get("assets") or []
        ]
    return out


async def _watchlist_data(
    client: httpx.AsyncClient, ref: str
) -> dict[str, Any]:
    """One watchlist, addressed by id or by the account-unique name."""
    try:
        UUID(ref)
        path = f"watchlists/{ref}"
        params: dict[str, Any] = {}
    except ValueError:
        # The ``./`` is load-bearing: without it httpx reads the colon as a
        # scheme and asks for /v2/by_name, which Alpaca answers 404.
        path = "./watchlists:by_name"
        params = {"name": ref}
    try:
        return await request(client, "GET", path, params=params)
    except AlpacaRequestError as error:
        if error.status_code == 404:
            raise ToolException(
                f"Refused: Alpaca has no watchlist named or numbered {ref!r}"
            ) from None
        raise


def _refusal(
    error: AlpacaRequestError, what: str, hint: str = "check the request"
) -> ToolException:
    """A refusal the model can act on, never the vendor's own text."""
    if error.status_code == 404:
        return ToolException(f"Refused: Alpaca has no {what}")
    if error.status_code == 422:
        return ToolException(
            f"Refused: Alpaca rejected {what} (HTTP 422); {hint}"
        )
    return ToolException(str(error))


def _watchlist_error(error: AlpacaRequestError, what: str) -> ToolException:
    return _refusal(
        error, what, "the name may be taken or a symbol may not be tradable"
    )


def _watchlist_unchanged(data: dict[str, Any]) -> dict[str, Any]:
    """The PUT body Alpaca needs to keep a watchlist as it is.

    Update replaces the whole object: a name sent without symbols empties the
    list. Reading first is what makes a rename keep what the list held.
    """
    return {
        "name": data["name"],
        "symbols": [asset["symbol"] for asset in data.get("assets") or []],
    }


# What an activity keeps. Alpaca's own records vary by type and carry the
# account and the broker's bookkeeping beside the fact; the model reads what
# happened, to which symbol, for how much.
_ACTIVITY_FIELDS = (
    "id",
    "activity_type",
    "type",
    "transaction_time",
    "date",
    "symbol",
    "side",
    "qty",
    "price",
    "cum_qty",
    "leaves_qty",
    "order_id",
    "order_status",
    "net_amount",
    "description",
    "status",
)
_PORTFOLIO_FIELDS = (
    "equity",
    "profit_loss",
    "profit_loss_pct",
    "base_value",
    "base_value_asof",
    "timeframe",
)
_ASSET_DETAIL_FIELDS = (
    "symbol",
    "name",
    "class",
    "exchange",
    "status",
    "tradable",
    "marginable",
    "shortable",
    "easy_to_borrow",
    "fractionable",
)
_CALENDAR_FIELDS = ("date", "open", "close", "session_open", "session_close")


def _activities(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: activity[key] for key in _ACTIVITY_FIELDS if key in activity}
        for activity in data
    ]


def _portfolio(data: dict[str, Any]) -> dict[str, Any]:
    """The equity curve, with epoch seconds read back as UTC timestamps.

    The arrays are index-aligned, and the model reasons about dates far more
    reliably than about seconds since 1970.
    """
    out = {key: data[key] for key in _PORTFOLIO_FIELDS if key in data}
    out["timestamps"] = [
        datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()
        for stamp in data.get("timestamp") or []
    ]
    return out


def _calendar_window(start: str | None, end: str | None) -> tuple[date, date]:
    first = date.fromisoformat(start) if start else datetime.now(timezone.utc).date()
    last = date.fromisoformat(end) if end else first + timedelta(days=7)
    if last < first:
        raise ToolException("Refused: the end date is before the start date")
    if (last - first).days > 365:
        raise ToolException("Refused: ask for a range of a year or less")
    return first, last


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

    @tool(prefix + "portfolio_history")
    async def portfolio_history(
        period: Period = "1M", timeframe: Timeframe = "1D"
    ) -> dict[str, Any]:
        """Read this account's equity curve and profit/loss over a period.

        Args:
            period: 1D, 1W, 1M, 3M, 6M, 1A, or all since inception.
            timeframe: 1Min, 5Min, 15Min, 30Min, 1H or 1D; intraday needs a short period.

        Returns:
            Index-aligned equity, profit/loss and percentage arrays with UTC timestamps and the base value they are measured from.
        """
        async with credentials().client() as client:
            try:
                data = await request(
                    client,
                    "GET",
                    "account/portfolio/history",
                    params={"period": period, "timeframe": timeframe},
                )
            except AlpacaRequestError as error:
                raise _refusal(
                    error,
                    f"portfolio history {period}/{timeframe}",
                    "use a period and timeframe Alpaca supports",
                ) from None
        return _portfolio(data)

    @tool(prefix + "account_activities")
    async def account_activities(
        activity_types: Annotated[list[str], Field(max_length=20)] | None = None,
        date: DateOnly | None = None,
        after: Annotated[str, Field(max_length=40)] | None = None,
        before: Annotated[str, Field(max_length=40)] | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> list[dict[str, Any]]:
        """Read fills, dividends, fees and other account activities, newest first.

        Args:
            activity_types: e.g. ["FILL"] or ["DIV", "FEE"]; omit for every type.
            date: One day as YYYY-MM-DD, instead of a window.
            after: ISO 8601 timestamp, exclusive lower bound.
            before: ISO 8601 timestamp, exclusive upper bound.
            limit: Rows to return, 1 to 100.
        """
        params: dict[str, Any] = {"page_size": limit}
        if activity_types:
            params["activity_types"] = ",".join(activity_types)
        if date:
            params["date"] = date
        if after:
            params["after"] = after
        if before:
            params["before"] = before
        async with credentials().client() as client:
            try:
                data = await request(
                    client, "GET", "account/activities", params=params, listing=True
                )
            except AlpacaRequestError as error:
                raise _refusal(
                    error,
                    "account activities",
                    "use activity types such as FILL, DIV or FEE, and ISO 8601 timestamps",
                ) from None
        return _activities(data)

    @tool(prefix + "market_clock")
    async def market_clock() -> dict[str, Any]:
        """Read whether the US market is open now, and its next open and close."""
        async with credentials().client() as client:
            data = await request(client, "GET", "clock")
        return {
            key: data[key]
            for key in ("is_open", "timestamp", "next_open", "next_close")
            if key in data
        }

    @tool(prefix + "market_calendar")
    async def market_calendar(
        start: DateOnly | None = None, end: DateOnly | None = None
    ) -> list[dict[str, Any]]:
        """List US market sessions between two dates, with regular and extended hours.

        Args:
            start: YYYY-MM-DD; defaults to today.
            end: YYYY-MM-DD; defaults to seven days after the start.
        """
        first, last = _calendar_window(start, end)
        async with credentials().client() as client:
            try:
                data = await request(
                    client,
                    "GET",
                    "calendar",
                    params={"start": first.isoformat(), "end": last.isoformat()},
                    listing=True,
                )
            except AlpacaRequestError as error:
                raise _refusal(
                    error,
                    f"market calendar {first}..{last}",
                    "ask for a range of a year or less",
                ) from None
        return [
            {key: session[key] for key in _CALENDAR_FIELDS if key in session}
            for session in data
        ]

    @tool(prefix + "get_asset")
    async def get_asset(symbol: WatchlistSymbol) -> dict[str, Any]:
        """Read one Alpaca asset: its class, exchange, tradability and fractionability.

        Args:
            symbol: Uppercase symbol; crypto pairs are written BASE/QUOTE.
        """
        async with credentials().client() as client:
            try:
                data = await request(
                    client, "GET", "assets/" + symbol.replace("/", "%2F")
                )
            except AlpacaRequestError as error:
                raise _refusal(error, f"asset {symbol!r}") from None
        return {key: data[key] for key in _ASSET_DETAIL_FIELDS if key in data}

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

    @tool(prefix + "list_watchlists")
    async def list_watchlists() -> list[dict[str, Any]]:
        """List this Alpaca account's watchlists, by name and id.

        Only the names: call get_watchlist with one of them to read its symbols.
        """
        async with credentials().client() as client:
            data = await request(client, "GET", "watchlists", listing=True)
        return [_watchlist(item, assets=False) for item in data]

    @tool(prefix + "get_watchlist")
    async def get_watchlist(watchlist: WatchlistRef) -> dict[str, Any]:
        """Read one Alpaca watchlist's symbols, by name or id.

        Args:
            watchlist: The watchlist's name, or its UUID from list_watchlists.
        """
        async with credentials().client() as client:
            return _watchlist(await _watchlist_data(client, watchlist))

    @tool(prefix + "create_watchlist")
    async def create_watchlist(
        name: WatchlistName, symbols: SymbolList | None = None
    ) -> dict[str, Any]:
        """Create an Alpaca watchlist, optionally seeded with symbols.

        Args:
            name: The watchlist's name, unique in this account.
            symbols: Uppercase symbols to start with; omit for an empty list.
        """
        body: dict[str, Any] = {"name": name}
        if symbols is not None:
            body["symbols"] = list(symbols)
        async with credentials().client() as client:
            try:
                data = await request(client, "POST", "watchlists", json=body)
            except AlpacaRequestError as error:
                raise _watchlist_error(error, f"watchlist {name!r}") from None
        return _watchlist(data)

    @tool(prefix + "update_watchlist")
    async def update_watchlist(
        watchlist: WatchlistRef,
        name: WatchlistName | None = None,
        symbols: SymbolList | None = None,
    ) -> dict[str, Any]:
        """Rename an Alpaca watchlist or replace its whole symbol list.

        A field left out is kept. ``symbols`` replaces every symbol, so use
        add_watchlist_symbol or remove_watchlist_symbol to change one.

        Args:
            watchlist: The watchlist's name, or its UUID from list_watchlists.
            name: The new name, if it is being renamed.
            symbols: The complete new symbol list, if it is being replaced.
        """
        if name is None and symbols is None:
            raise ToolException("Refused: send a new name, a new symbol list, or both")
        async with credentials().client() as client:
            current = await _watchlist_data(client, watchlist)
            body = _watchlist_unchanged(current)
            if name is not None:
                body["name"] = name
            if symbols is not None:
                body["symbols"] = list(symbols)
            try:
                data = await request(
                    client, "PUT", f"watchlists/{current['id']}", json=body
                )
            except AlpacaRequestError as error:
                raise _watchlist_error(error, f"watchlist {watchlist!r}") from None
        return _watchlist(data)

    @tool(prefix + "add_watchlist_symbol")
    async def add_watchlist_symbol(
        watchlist: WatchlistRef, symbol: WatchlistSymbol
    ) -> dict[str, Any]:
        """Add one symbol to an Alpaca watchlist and return the updated list.

        Args:
            watchlist: The watchlist's name, or its UUID from list_watchlists.
            symbol: Uppercase symbol; crypto pairs are written BASE/QUOTE.
        """
        async with credentials().client() as client:
            current = await _watchlist_data(client, watchlist)
            try:
                data = await request(
                    client,
                    "POST",
                    f"watchlists/{current['id']}",
                    json={"symbol": symbol},
                )
            except AlpacaRequestError as error:
                raise _watchlist_error(
                    error, f"adding {symbol!r} to watchlist {watchlist!r}"
                ) from None
        return _watchlist(data)

    @tool(prefix + "remove_watchlist_symbol")
    async def remove_watchlist_symbol(
        watchlist: WatchlistRef, symbol: WatchlistSymbol
    ) -> dict[str, Any]:
        """Remove one symbol from an Alpaca watchlist and return what remains.

        Args:
            watchlist: The watchlist's name, or its UUID from list_watchlists.
            symbol: The symbol to take out, exactly as the watchlist spells it.
        """
        async with credentials().client() as client:
            current = await _watchlist_data(client, watchlist)
            try:
                data = await request(
                    client,
                    "DELETE",
                    f"watchlists/{current['id']}/{symbol.replace('/', '%2F')}",
                )
            except AlpacaRequestError as error:
                raise _watchlist_error(
                    error, f"{symbol!r} in watchlist {watchlist!r}"
                ) from None
        return _watchlist(data)

    @tool(prefix + "delete_watchlist")
    async def delete_watchlist(watchlist: WatchlistRef) -> dict[str, Any]:
        """Delete an Alpaca watchlist. The symbols in it are not touched.

        Args:
            watchlist: The watchlist's name, or its UUID from list_watchlists.
        """
        async with credentials().client() as client:
            current = await _watchlist_data(client, watchlist)
            try:
                await request(
                    client, "DELETE", f"watchlists/{current['id']}", empty_ok=True
                )
            except AlpacaRequestError as error:
                raise _watchlist_error(error, f"watchlist {watchlist!r}") from None
        return {"deleted": True, "id": current["id"], "name": current["name"]}

    for bound, name, action in (
        (account, ACCOUNT, None),
        (get_order, LOOKUP, None),
        (list_orders, LIST_ORDERS, None),
        (list_positions, POSITIONS, None),
        (portfolio_history, PORTFOLIO_HISTORY, None),
        (account_activities, ACTIVITIES, None),
        (market_clock, CLOCK, None),
        (market_calendar, CALENDAR, None),
        (get_asset, ASSET, None),
        (place_order, SUBMIT, OrderAction.PLACE),
        (place_limit_order, PLACE, OrderAction.PLACE),
        (replace_order, REPLACE, OrderAction.REPLACE),
        (cancel_order, CANCEL, OrderAction.CANCEL),
        (exercise_option, EXERCISE, OrderAction.EXERCISE),
        (list_watchlists, LIST_WATCHLISTS, None),
        (get_watchlist, GET_WATCHLIST, None),
        (create_watchlist, CREATE_WATCHLIST, None),
        (update_watchlist, UPDATE_WATCHLIST, None),
        (add_watchlist_symbol, ADD_WATCHLIST_SYMBOL, None),
        (remove_watchlist_symbol, REMOVE_WATCHLIST_SYMBOL, None),
        (delete_watchlist, DELETE_WATCHLIST, None),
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
        portfolio_history,
        account_activities,
        market_clock,
        market_calendar,
        get_asset,
        list_orders,
        get_order,
        place_order,
        replace_order,
        cancel_order,
        exercise_option,
        place_limit_order,
        list_watchlists,
        get_watchlist,
        create_watchlist,
        update_watchlist,
        add_watchlist_symbol,
        remove_watchlist_symbol,
        delete_watchlist,
    ]
