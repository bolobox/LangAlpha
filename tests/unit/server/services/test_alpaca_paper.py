import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool

from ptc_agent.agent.middleware.direct_mcp import direct_tool_meta
from ptc_agent.agent.middleware.order_governance import execution_token
from ptc_agent.agent.provenance.types import hash_args
from src.server.services import alpaca_api
from src.server.services.brokerage_orders import AttemptStatus, adapter_for
from src.server.services.egress.direct_tools import DirectMCPBinding, PolicyGate
from src.server.services.egress.execution_token import mint_execution_token
from src.server.services.orders import alpaca_tools


def test_credentials_are_available_only_to_the_configured_oss_owner(monkeypatch):
    monkeypatch.setattr(alpaca_api, "HOST_MODE", "oss")
    monkeypatch.setattr(alpaca_api, "LOCAL_DEV_USER_ID", "alice")
    monkeypatch.delenv("ALPACA_USER_ID", raising=False)
    monkeypatch.delenv("ALPACA_PAPER_USER_ID", raising=False)
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    monkeypatch.delenv("ALPACA_PAPER_TRADE", raising=False)
    assert alpaca_api.alpaca_credentials("alice") is None
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "invalid")
    assert alpaca_api.alpaca_credentials("alice") is None
    for value, mode, host in [
        ("True", "paper", "paper-api.alpaca.markets"),
        ("False", "live", "api.alpaca.markets"),
    ]:
        monkeypatch.setenv("ALPACA_PAPER_TRADE", value)
        credentials = alpaca_api.alpaca_credentials("alice")
        assert credentials.mode == mode
        assert credentials.client().base_url.host == host
        other = "alpaca-paper" if mode == "live" else "alpaca-live"
        assert alpaca_api.alpaca_credentials("alice", server=other) is None
    assert alpaca_api.alpaca_credentials("bob") is None
    monkeypatch.setattr(alpaca_api, "HOST_MODE", "platform")
    assert alpaca_api.alpaca_credentials("alice") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_lost", [False, True])
@pytest.mark.parametrize("name", ["place_limit_order", "place_order"])
@pytest.mark.parametrize("mode,approval", [("paper", True), ("paper", False), ("live", True)])
async def test_order_dispatches_once_and_only_with_authorized_arguments_and_mode(
    monkeypatch, answer_lost, name, mode, approval
):
    attempt_id, order_id = str(uuid4()), str(uuid4())
    wire = {
        "symbol": "AAPL",
        "side": "buy",
        "qty": "1",
        "limit_price": "3.50",
        "type": "limit",
        "time_in_force": "day",
    }
    if name == "place_order":
        args = {"order": {**wire, "asset_class": "equity"}}
        edited = {"order": {**args["order"], "qty": "2"}}
    else:
        args = {"symbol": "AAPL", "side": "buy", "qty": 1, "limit_price": "3.50"}
        edited = {**args, "qty": 2}
    signature = hash_args(args)["sha256"]
    sent = []

    def handle(req):
        assert req.url.host == host
        if req.method == "GET" and req.url.path == "/v2/assets/AAPL":
            return httpx.Response(200, json={"tradable": True, "class": "us_equity"})
        if req.method == "GET":
            assert answer_lost and req.url.path == "/v2/orders:by_client_order_id"
            assert req.url.params["client_order_id"] == f"la-{attempt_id}"
        else:
            assert req.method == "POST" and req.url.path == "/v2/orders"
            sent.append(json.loads(req.content))
            if answer_lost:
                raise httpx.ReadTimeout("response lost", request=req)
        return httpx.Response(200, json={"id": order_id, "status": "accepted"})

    credentials = alpaca_api.AlpacaCredentials("id", "secret", mode)
    host = "api.alpaca.markets" if mode == "live" else "paper-api.alpaca.markets"
    base_url = credentials.client().base_url
    monkeypatch.setattr(
        alpaca_api.AlpacaCredentials,
        "client",
        lambda self: httpx.AsyncClient(
            base_url=base_url,
            transport=httpx.MockTransport(handle),
        ),
    )
    monkeypatch.setattr(
        alpaca_tools, "alpaca_credentials", lambda *_, **__: credentials
    )
    monkeypatch.setattr(alpaca_tools, "EGRESS_RELAY_SECRET", "test-signing-secret")
    monkeypatch.setattr(
        alpaca_tools,
        "fetch_attempt_status",
        AsyncMock(
            return_value={
                "user_id": "alice",
                "vendor": "alpaca",
                "server": credentials.server,
                "mode": mode,
                "approval_required": approval,
                "status": "submitting",
                "args_sha256": signature,
                "tool_call_id": "call-1",
            }
        ),
    )
    monkeypatch.setattr(
        alpaca_tools, "claim_dispatch", AsyncMock(side_effect=[attempt_id, None])
    )

    place = next(
        t
        for t in alpaca_tools.alpaca_tools("alice", credentials, approval=approval)
        if t.name == f"alpaca_{mode}_{name}"
    )
    stamp = direct_tool_meta(place)
    assert stamp["approval"] is approval
    assert ("Requires approval." in place.description) is approval
    assert stamp["order"]["mode"] == mode
    assert adapter_for("alpaca").parse_request(stamp["tool"], args).mode == mode
    if name == "place_order":
        schema = convert_to_openai_tool(place)["function"]["parameters"]
        assert "asset_class" in schema["properties"]["order"]["properties"]
    with pytest.raises(ToolException, match="unused execution grant"):
        await place.ainvoke(args)
    grant = mint_execution_token(
        "test-signing-secret",
        attempt_id=attempt_id,
        tool_call_id="call-1",
        tool=stamp["tool"],
        args_sha256=signature,
    )
    context = execution_token.set(grant)
    try:
        with pytest.raises(ToolException, match="unused execution grant"):
            await place.ainvoke(edited)
        row = alpaca_tools.fetch_attempt_status.return_value
        row["mode"] = "paper" if mode == "live" else "live"
        with pytest.raises(ToolException, match="account mode"):
            await place.ainvoke(args)
        row["mode"] = mode
        if mode == "live":
            row["approval_required"] = False
            with pytest.raises(ToolException, match="unused execution grant"):
                await place.ainvoke(args)
            row["approval_required"] = True
        assert await place.ainvoke(args) == {"id": order_id, "status": "accepted"}
        with pytest.raises(ToolException, match="no longer authorized"):
            await place.ainvoke(args)
    finally:
        execution_token.reset(context)
    assert sent == [{**wire, "client_order_id": f"la-{attempt_id}"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,row,approval",
    [
        ("paper", None, True),
        ("paper", {"level": "autonomous", "agreement_version": 1}, False),
        ("paper", {"level": "autonomous", "agreement_version": 0}, True),
        ("paper", {"level": "plan_first", "agreement_version": 1}, True),
        ("live", {"level": "autonomous", "agreement_version": 1}, True),
    ],
)
async def test_native_binding_stamps_current_permission(monkeypatch, mode, row, approval):
    from src.server.database import trading_permission

    credentials = alpaca_api.AlpacaCredentials("id", "secret", mode)
    monkeypatch.setattr(alpaca_api, "alpaca_trading_credentials", lambda _: credentials)
    monkeypatch.setattr(
        trading_permission, "get_trading_permission_row", AsyncMock(return_value=row)
    )
    binding = DirectMCPBinding(user_id="alice")
    await binding.bind_native_alpaca()
    place = next(t for t in binding.tools if t.name == f"alpaca_{mode}_place_order")
    assert direct_tool_meta(place)["approval"] is approval


@pytest.mark.asyncio
async def test_live_policy_blocks_mutations_without_restricting_reads(monkeypatch):
    from src.server.database import trading_permission

    live = alpaca_api.AlpacaCredentials("id", "secret", "live")
    monkeypatch.setattr(alpaca_api, "alpaca_credentials", lambda *_, **__: live)
    monkeypatch.setattr(PolicyGate, "suspended", AsyncMock(return_value=False))
    withheld = AsyncMock(return_value=None)
    monkeypatch.setattr(PolicyGate, "native_live_order", withheld)
    permission = AsyncMock(return_value={"level": "no_trading"})
    monkeypatch.setattr(trading_permission, "get_trading_permission_row", permission)

    bound = DirectMCPBinding(user_id="alice")
    assert await bound.check(live.server, "live_get_account") is None
    assert "approval" in await bound.check(live.server, "live_place_order")
    withheld.return_value = "Organization policy blocks trading"
    assert (
        await bound.check(live.server, "live_place_order", approval=True)
        == withheld.return_value
    )
    withheld.return_value = None
    assert "trading settings" in await bound.check(
        live.server, "live_place_order", approval=True
    )
    permission.return_value = {"level": "approve_each"}
    assert await bound.check(live.server, "live_place_order", approval=True) is None


def test_cancel_acceptance_is_not_reported_as_cancelled():
    adapter = adapter_for("alpaca")
    order_id = str(uuid4())
    ack = adapter.parse_result(
        "cancel_order",
        {"id": order_id, "cancel_requested": True},
        tool_status="success",
    )
    assert ack.status == AttemptStatus.SUBMITTED
    rows = adapter.parse_status(
        adapter.status_query(None, vendor_order_id=order_id),
        {"id": order_id, "status": "canceled"},
    )
    assert rows[0].outcome.status == AttemptStatus.CANCELLED
