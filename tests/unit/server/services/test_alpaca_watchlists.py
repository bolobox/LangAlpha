"""Alpaca watchlists, over the account's own REST API.

The traps these lock are the ones the real paper account showed: the list
carries no assets, ``by_name`` is only reachable with a ``./`` path (without it
httpx reads the colon as a scheme), and update replaces the whole object, so a
rename that did not read first would empty the list.
"""

import json
from uuid import uuid4

import httpx
import pytest
from langchain_core.tools import ToolException

from ptc_agent.agent.middleware.direct_mcp import direct_tool_meta
from src.server.services import alpaca_api
from src.server.services.orders import alpaca_tools

CORE = str(uuid4())
TRADES = str(uuid4())
AAPL = {
    "id": str(uuid4()),
    "symbol": "AAPL",
    "name": "Apple Inc.",
    "class": "us_equity",
}
MSFT = {
    "id": str(uuid4()),
    "symbol": "MSFT",
    "name": "Microsoft",
    "class": "us_equity",
}
KNOWN = {asset["symbol"]: asset for asset in (AAPL, MSFT)}


class FakeAccount:
    """Just enough of Alpaca's watchlist routes to exercise every tool."""

    def __init__(self):
        self.watchlists = {
            CORE: {"id": CORE, "name": "core", "assets": [AAPL]},
            TRADES: {"id": TRADES, "name": "trades", "assets": [MSFT]},
        }
        self.calls: list[tuple[str, str]] = []

    def by_name(self, name: str):
        return next((w for w in self.watchlists.values() if w["name"] == name), None)

    def view(self, watchlist, *, assets: bool = True):
        out = {
            key: watchlist[key]
            for key in ("id", "name")
            if key in watchlist
        }
        out["created_at"] = "2026-09-18T02:23:36.367665Z"
        out["updated_at"] = "2026-09-18T02:23:36.367665Z"
        if assets:
            out["assets"] = list(watchlist["assets"])
        return out

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/v2/watchlists":
            if request.method == "GET":
                listed = [self.view(w, assets=False) for w in self.watchlists.values()]
                return httpx.Response(200, json=listed)
            body = json.loads(request.content)
            if self.by_name(body["name"]) is not None:
                return httpx.Response(422, json={"code": 42210000})
            watchlist = {
                "id": str(uuid4()),
                "name": body["name"],
                "assets": [KNOWN[s] for s in body.get("symbols", [])],
            }
            self.watchlists[watchlist["id"]] = watchlist
            return httpx.Response(200, json=self.view(watchlist))
        if path == "/v2/watchlists:by_name":
            watchlist = self.by_name(request.url.params["name"])
            if watchlist is None:
                return httpx.Response(404, json={"code": 40410000})
            return httpx.Response(200, json=self.view(watchlist))
        rest = path.removeprefix("/v2/watchlists/")
        watchlist = self.watchlists.get(rest.split("/")[0])
        if watchlist is None:
            return httpx.Response(404, json={"code": 40410000})
        if request.method == "DELETE" and "/" in rest:
            symbol = rest.split("/")[1]
            if symbol not in {a["symbol"] for a in watchlist["assets"]}:
                return httpx.Response(422, json={"code": 42210000})
            watchlist["assets"] = [
                a for a in watchlist["assets"] if a["symbol"] != symbol
            ]
            return httpx.Response(200, json=self.view(watchlist))
        if request.method == "DELETE":
            del self.watchlists[watchlist["id"]]
            return httpx.Response(204)
        body = json.loads(request.content)
        if request.method == "PUT":
            watchlist["name"] = body["name"]
            watchlist["assets"] = [KNOWN[s] for s in body["symbols"]]
        else:
            symbol = body["symbol"]
            if symbol not in KNOWN:
                return httpx.Response(422, json={"code": 42210000})
            watchlist["assets"] = [*watchlist["assets"], KNOWN[symbol]]
        return httpx.Response(200, json=self.view(watchlist))


@pytest.fixture
def account(monkeypatch):
    fake = FakeAccount()
    credentials = alpaca_api.AlpacaCredentials("id", "secret", "paper")
    monkeypatch.setattr(
        alpaca_api.AlpacaCredentials,
        "client",
        lambda self: httpx.AsyncClient(
            base_url="https://paper-api.alpaca.markets/v2/",
            transport=httpx.MockTransport(fake.handle),
        ),
    )
    monkeypatch.setattr(
        alpaca_tools, "alpaca_credentials", lambda *_, **__: credentials
    )
    tools = {
        t.name: t
        for t in alpaca_tools.alpaca_tools("alice", credentials, approval=True)
    }
    return fake, tools


@pytest.mark.asyncio
async def test_list_is_names_and_ids_and_get_carries_the_assets(account):
    fake, tools = account
    listed = await tools["alpaca_paper_list_watchlists"].ainvoke({})
    assert [w["name"] for w in listed] == ["core", "trades"]
    assert all("assets" not in w and "account_id" not in w for w in listed)

    read = await tools["alpaca_paper_get_watchlist"].ainvoke({"watchlist": "core"})
    assert read["id"] == CORE
    assert [a["symbol"] for a in read["assets"]] == ["AAPL"]
    # The asset keeps what the agent trades on, not the broker's margin fields.
    assert set(read["assets"][0]) == {"symbol", "name", "class"}
    assert ("GET", "/v2/watchlists:by_name") in fake.calls


@pytest.mark.asyncio
async def test_rename_keeps_the_symbols_and_replacing_says_so(account):
    fake, tools = account
    renamed = await tools["alpaca_paper_update_watchlist"].ainvoke(
        {"watchlist": "core", "name": "core-renamed"}
    )
    assert renamed["name"] == "core-renamed"
    assert [a["symbol"] for a in renamed["assets"]] == ["AAPL"]

    replaced = await tools["alpaca_paper_update_watchlist"].ainvoke(
        {"watchlist": "core-renamed", "symbols": ["MSFT"]}
    )
    assert [a["symbol"] for a in replaced["assets"]] == ["MSFT"]
    assert ("PUT", f"/v2/watchlists/{CORE}") in fake.calls

    with pytest.raises(ToolException, match="send a new name"):
        await tools["alpaca_paper_update_watchlist"].ainvoke(
            {"watchlist": "core-renamed"}
        )


@pytest.mark.asyncio
async def test_one_symbol_add_and_remove_without_replacing_the_list(account):
    fake, tools = account
    added = await tools["alpaca_paper_add_watchlist_symbol"].ainvoke(
        {"watchlist": "core", "symbol": "MSFT"}
    )
    assert [a["symbol"] for a in added["assets"]] == ["AAPL", "MSFT"]
    removed = await tools["alpaca_paper_remove_watchlist_symbol"].ainvoke(
        {"watchlist": "core", "symbol": "AAPL"}
    )
    assert [a["symbol"] for a in removed["assets"]] == ["MSFT"]
    assert ("DELETE", f"/v2/watchlists/{CORE}/AAPL") in fake.calls


@pytest.mark.asyncio
async def test_create_and_delete_address_the_account_by_name(account):
    fake, tools = account
    created = await tools["alpaca_paper_create_watchlist"].ainvoke(
        {"name": "ideas", "symbols": ["AAPL"]}
    )
    assert created["name"] == "ideas"
    assert [a["symbol"] for a in created["assets"]] == ["AAPL"]

    deleted = await tools["alpaca_paper_delete_watchlist"].ainvoke(
        {"watchlist": "ideas"}
    )
    assert deleted["name"] == "ideas"
    assert deleted["id"] not in fake.watchlists


@pytest.mark.asyncio
async def test_a_refusal_names_the_watchlist_rather_than_the_vendor(account):
    _, tools = account
    with pytest.raises(ToolException, match="no watchlist named or numbered 'gone'"):
        await tools["alpaca_paper_get_watchlist"].ainvoke({"watchlist": "gone"})
    with pytest.raises(ToolException, match="rejected watchlist 'core'"):
        await tools["alpaca_paper_create_watchlist"].ainvoke({"name": "core"})
    with pytest.raises(ToolException, match="rejected adding 'ZZZZ'"):
        await tools["alpaca_paper_add_watchlist_symbol"].ainvoke(
            {"watchlist": "core", "symbol": "ZZZZ"}
        )


def test_watchlist_tools_travel_on_the_direct_path_without_approval(account):
    _, tools = account
    watchlist_tools = [t for name, t in tools.items() if "watchlist" in name]
    assert len(watchlist_tools) == 7
    for tool in watchlist_tools:
        stamp = direct_tool_meta(tool)
        assert stamp["server"] == "alpaca-paper"
        assert stamp["vendor"] == "alpaca"
        assert stamp["order"] is None
        assert stamp["approval"] is False


def test_the_brokerage_card_is_told_the_account_has_watchlists():
    assert "watchlists" in alpaca_api.alpaca_capability_keys("paper")
    assert "watchlists" in alpaca_api.alpaca_capability_keys("live")
