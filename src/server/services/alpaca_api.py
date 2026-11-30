"""Server-side REST client for the self-hosted Alpaca account."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

import httpx

from src.config.env import EGRESS_RELAY_SECRET, HOST_MODE, LOCAL_DEV_USER_ID

ALPACA_VENDOR = "alpaca"
# Not a valid MCP catalog name, so a custom server cannot claim this identity.
ALPACA_PAPER = "alpaca-paper"
ALPACA_LIVE = "alpaca-live"
ALPACA_SERVERS = frozenset({ALPACA_PAPER, ALPACA_LIVE})
AlpacaMode = Literal["paper", "live"]
_BASE_URLS = {
    "paper": "https://paper-api.alpaca.markets/v2/",
    "live": "https://api.alpaca.markets/v2/",
}
PLACE = "place_limit_order"
SUBMIT = "place_order"
REPLACE = "replace_order"
EXERCISE = "exercise_option"
LIST_ORDERS = "list_orders"
POSITIONS = "list_positions"
CANCEL = "cancel_order"
LOOKUP = "get_order"
ACCOUNT = "get_account"
PORTFOLIO_HISTORY = "portfolio_history"
ACTIVITIES = "account_activities"
CLOCK = "market_clock"
CALENDAR = "market_calendar"
ASSET = "get_asset"
LIST_WATCHLISTS = "list_watchlists"
GET_WATCHLIST = "get_watchlist"
CREATE_WATCHLIST = "create_watchlist"
UPDATE_WATCHLIST = "update_watchlist"
ADD_WATCHLIST_SYMBOL = "add_watchlist_symbol"
REMOVE_WATCHLIST_SYMBOL = "remove_watchlist_symbol"
DELETE_WATCHLIST = "delete_watchlist"
MUTATIONS = frozenset({PLACE, SUBMIT, REPLACE, EXERCISE, CANCEL})


def operation_mode(tool: str) -> tuple[AlpacaMode, str]:
    if tool.startswith("live_"):
        return "live", tool.removeprefix("live_")
    return "paper", tool


@dataclass(frozen=True)
class AlpacaCredentials:
    key: str = field(repr=False)
    secret: str = field(repr=False)
    mode: AlpacaMode

    @property
    def server(self) -> str:
        return ALPACA_PAPER if self.mode == "paper" else ALPACA_LIVE

    @property
    def label(self) -> str:
        return f"Alpaca {self.mode.capitalize()}"

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=_BASE_URLS[self.mode],
            headers={"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret},
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
        )


def alpaca_credentials(
    user_id: str | None, *, server: str | None = None
) -> AlpacaCredentials | None:
    owner = os.getenv(
        "ALPACA_USER_ID", os.getenv("ALPACA_PAPER_USER_ID", LOCAL_DEV_USER_ID)
    ).strip()
    if HOST_MODE != "oss" or not owner or user_id != owner:
        return None
    match os.getenv("ALPACA_PAPER_TRADE", "").strip().lower():
        case "true" | "1":
            mode: AlpacaMode = "paper"
        case "false" | "0":
            mode = "live"
        case _:
            return None
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_SECRET_KEY", "").strip()
    credentials = AlpacaCredentials(key, secret, mode)
    if not key or not secret or (server is not None and credentials.server != server):
        return None
    return credentials


def alpaca_trading_credentials(user_id: str | None) -> AlpacaCredentials | None:
    return alpaca_credentials(user_id) if EGRESS_RELAY_SECRET else None


def alpaca_capability_keys(mode: AlpacaMode) -> tuple[str, ...]:
    """What an Alpaca account lets the agent do, in the brokerage vocabulary.

    The mode is the deployment's, not a grant the user makes at sign-in, so one
    order rung is in force and never both: paper's simulated account or the
    real one. Reading and watchlists are the same either way.
    """
    return (
        "account",
        "watchlists",
        "market_reference",
        "trading" if mode == "live" else "paper_trading",
    )


class AlpacaRequestError(Exception):
    def __init__(self, status_code: int, code: str | None = None):
        self.status_code = status_code
        self.code = code
        super().__init__(f"Alpaca returned HTTP {status_code}")


async def request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    listing: bool = False,
    empty_ok: bool = False,
    **kwargs: Any,
) -> Any:
    # Do not pass raw response or exception text to the model: it is outside
    # our control, and the request carries the account's credentials.
    try:
        response = await client.request(method, path, **kwargs)
    except httpx.HTTPError:
        raise RuntimeError("Alpaca did not return a response") from None
    if empty_ok and response.is_success and not response.content:
        return {}
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.is_success:
        code = body.get("code") if isinstance(body, dict) else None
        raise AlpacaRequestError(
            response.status_code, str(code) if isinstance(code, int) else None
        )
    if not isinstance(body, list if listing else dict):
        raise RuntimeError("Alpaca returned an unreadable response")
    return body


def order_path(order_id: str) -> str:
    return f"orders/{UUID(order_id)}"
