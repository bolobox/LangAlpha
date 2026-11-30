"""Alpaca account history and market reference, read over the account's API.

The shapes here are the paper account's: portfolio history speaks in epoch
seconds and the calendar with no window answers 1970, so the tools project and
default rather than passing the vendor's answer through.
"""

from datetime import date, timedelta

import httpx
import pytest
from langchain_core.tools import ToolException

from ptc_agent.agent.middleware.direct_mcp import direct_tool_meta
from src.server.services import alpaca_api
from src.server.services.orders import alpaca_tools

ASSET = {
    "id": "b0b6dd9d",
    "class": "us_equity",
    "exchange": "NASDAQ",
    "symbol": "AAPL",
    "name": "Apple Inc. Common Stock",
    "status": "active",
    "tradable": True,
    "marginable": True,
    "maintenance_margin_requirement": 30,
    "shortable": True,
    "easy_to_borrow": True,
    "borrow_status": "easy_to_borrow",
    "fractionable": True,
}
FILL = {
    "id": "20261130094038242::26a3",
    "activity_type": "FILL",
    "transaction_time": "2026-11-30T14:40:38.242532Z",
    "type": "fill",
    "price": "51.9",
    "qty": "1",
    "side": "buy",
    "symbol": "EQT",
    "leaves_qty": "0",
    "order_id": "1b2e720b",
    "cum_qty": "136",
    "order_status": "filled",
}
PORTFOLIO = {
    "timestamp": [1795568400, 1795654800],
    "equity": [118244.91, 118245.0],
    "profit_loss": [0.0, 0.09],
    "profit_loss_pct": [0.0, 0.0001],
    "base_value": 118244.91,
    "base_value_asof": "2026-11-23",
    "timeframe": "1D",
}
SESSIONS = [
    {
        "date": "2026-12-01",
        "open": "09:30",
        "close": "16:00",
        "session_open": "0400",
        "session_close": "2000",
        "settlement_date": "2026-12-02",
    }
]


class FakeMarket:
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v2/account/portfolio/history":
            return httpx.Response(200, json=PORTFOLIO)
        if path == "/v2/account/activities":
            return httpx.Response(200, json=[FILL])
        if path == "/v2/clock":
            return httpx.Response(
                200,
                json={
                    "is_open": True,
                    "timestamp": "2026-11-30T13:47:16-05:00",
                    "next_open": "2026-12-01T09:30:00-05:00",
                    "next_close": "2026-11-30T16:00:00-05:00",
                },
            )
        if path == "/v2/calendar":
            return httpx.Response(200, json=SESSIONS)
        if path == "/v2/assets/AAPL":
            return httpx.Response(200, json=ASSET)
        return httpx.Response(404, json={"code": 40410000})


@pytest.fixture
def market(monkeypatch):
    fake = FakeMarket()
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
async def test_portfolio_history_reads_dates_not_epoch_seconds(market):
    fake, tools = market
    history = await tools["alpaca_paper_portfolio_history"].ainvoke(
        {"period": "1W", "timeframe": "1D"}
    )
    assert history["timestamps"] == [
        "2026-11-25T01:00:00+00:00",
        "2026-11-26T01:00:00+00:00",
    ]
    assert history["equity"] == [118244.91, 118245.0]
    assert history["base_value_asof"] == "2026-11-23"
    assert fake.requests[0].url.params["period"] == "1W"
    assert fake.requests[0].url.params["timeframe"] == "1D"


@pytest.mark.asyncio
async def test_activities_join_the_types_and_keep_what_happened(market):
    fake, tools = market
    activities = await tools["alpaca_paper_account_activities"].ainvoke(
        {"activity_types": ["FILL", "DIV"], "limit": 5}
    )
    assert activities == [
        {
            "id": FILL["id"],
            "activity_type": "FILL",
            "type": "fill",
            "transaction_time": FILL["transaction_time"],
            "symbol": "EQT",
            "side": "buy",
            "qty": "1",
            "price": "51.9",
            "cum_qty": "136",
            "leaves_qty": "0",
            "order_id": "1b2e720b",
            "order_status": "filled",
        }
    ]
    params = fake.requests[0].url.params
    assert params["activity_types"] == "FILL,DIV"
    assert params["page_size"] == "5"


@pytest.mark.asyncio
async def test_clock_keeps_the_four_facts(market):
    _, tools = market
    clock = await tools["alpaca_paper_market_clock"].ainvoke({})
    assert clock == {
        "is_open": True,
        "timestamp": "2026-11-30T13:47:16-05:00",
        "next_open": "2026-12-01T09:30:00-05:00",
        "next_close": "2026-11-30T16:00:00-05:00",
    }


@pytest.mark.asyncio
async def test_calendar_defaults_to_the_next_week_and_drops_bookkeeping(market):
    fake, tools = market
    sessions = await tools["alpaca_paper_market_calendar"].ainvoke({})
    assert sessions == [
        {
            "date": "2026-12-01",
            "open": "09:30",
            "close": "16:00",
            "session_open": "0400",
            "session_close": "2000",
        }
    ]
    params = fake.requests[0].url.params
    start = date.fromisoformat(params["start"])
    assert date.fromisoformat(params["end"]) == start + timedelta(days=7)

    with pytest.raises(ToolException, match="end date is before"):
        await tools["alpaca_paper_market_calendar"].ainvoke(
            {"start": "2026-12-07", "end": "2026-12-01"}
        )
    with pytest.raises(ToolException, match="a year or less"):
        await tools["alpaca_paper_market_calendar"].ainvoke(
            {"start": "2026-01-01", "end": "2027-01-02"}
        )


@pytest.mark.asyncio
async def test_asset_lookup_keeps_terms_and_refuses_a_missing_symbol(market):
    fake, tools = market
    asset = await tools["alpaca_paper_get_asset"].ainvoke({"symbol": "AAPL"})
    assert asset == {
        "symbol": "AAPL",
        "name": "Apple Inc. Common Stock",
        "class": "us_equity",
        "exchange": "NASDAQ",
        "status": "active",
        "tradable": True,
        "marginable": True,
        "shortable": True,
        "easy_to_borrow": True,
        "fractionable": True,
    }
    assert "maintenance_margin_requirement" not in asset
    with pytest.raises(ToolException, match="no asset 'ZZZZ'"):
        await tools["alpaca_paper_get_asset"].ainvoke({"symbol": "ZZZZ"})
    # Crypto pairs keep their slash, URL-encoded, rather than a path segment.
    with pytest.raises(ToolException, match="no asset 'BTC/USD'"):
        await tools["alpaca_paper_get_asset"].ainvoke({"symbol": "BTC/USD"})
    assert fake.requests[-1].url.raw_path.endswith(b"/v2/assets/BTC%2FUSD")


def test_reads_travel_on_the_direct_path_without_approval(market):
    _, tools = market
    reads = [
        "alpaca_paper_portfolio_history",
        "alpaca_paper_account_activities",
        "alpaca_paper_market_clock",
        "alpaca_paper_market_calendar",
        "alpaca_paper_get_asset",
    ]
    for name in reads:
        stamp = direct_tool_meta(tools[name])
        assert stamp["server"] == "alpaca-paper"
        assert stamp["vendor"] == "alpaca"
        assert stamp["order"] is None
        assert stamp["approval"] is False


def test_the_brokerage_card_is_told_about_reference_data():
    assert "market_reference" in alpaca_api.alpaca_capability_keys("paper")
    assert "market_reference" in alpaca_api.alpaca_capability_keys("live")
