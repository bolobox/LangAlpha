from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.server.services.alpaca_api import EXERCISE, REPLACE, SUBMIT
from src.server.services.alpaca_specs import OrderSpec
from src.server.services.brokerage_orders import AttemptStatus, adapter_for

EQUITY = {
    "asset_class": "equity",
    "type": "market",
    "time_in_force": "day",
    "symbol": "AAPL",
    "side": "buy",
    "qty": "1",
}
COMBO = {
    "asset_class": "option_combo",
    "order_class": "mleg",
    "type": "limit",
    "time_in_force": "day",
    "qty": "1",
    "limit_price": "-0.50",
    "legs": [
        {
            "symbol": "AAPL270115C00150000",
            "ratio_qty": 1,
            "side": "sell",
            "position_intent": "sell_to_open",
        },
        {
            "symbol": "AAPL270115C00160000",
            "ratio_qty": 1,
            "side": "buy",
            "position_intent": "buy_to_open",
        },
    ],
}


@pytest.mark.parametrize(
    "body",
    [
        EQUITY,
        {
            **EQUITY,
            "qty": "0.25",
            "type": "limit",
            "limit_price": "120",
            "extended_hours": True,
        },
        {**EQUITY, "type": "stop", "stop_price": "120"},
        {**EQUITY, "type": "stop_limit", "stop_price": "120", "limit_price": "121"},
        {**EQUITY, "type": "trailing_stop", "trail_percent": "3"},
        {
            **EQUITY,
            "order_class": "bracket",
            "take_profit": {"limit_price": "140"},
            "stop_loss": {"stop_price": "115"},
        },
        {
            **EQUITY,
            "order_class": "oco",
            "type": "limit",
            "side": "sell",
            "take_profit": {"limit_price": "140"},
            "stop_loss": {"stop_price": "115"},
        },
        {**EQUITY, "order_class": "oto", "stop_loss": {"stop_price": "115"}},
        {
            **EQUITY,
            "asset_class": "crypto",
            "symbol": "BTC/USD",
            "qty": None,
            "notional": "40",
            "time_in_force": "ioc",
        },
        {
            **EQUITY,
            "asset_class": "option",
            "symbol": "AAPL270115C00150000",
            "time_in_force": "gtc",
        },
        COMBO,
    ],
)
def test_api_body_and_normalized_order_use_the_same_spec(body):
    wire = OrderSpec.model_validate(body).body()
    order = adapter_for("alpaca").parse_request(SUBMIT, {"order": body})
    assert "asset_class" not in wire and "client_order_id" not in wire
    assert wire["type"] == order.order_type
    assert order.asset_class == body["asset_class"]
    assert order.mode == "paper"
    if body is COMBO:
        assert order.limit_price == Decimal("-0.50")
        assert len(order.instrument.legs) == 2


@pytest.mark.parametrize(
    "diff",
    [
        {"qty": "0"},
        {"qty": 1},
        {"notional": "500"},
        {"extended_hours": True},
        {"type": "trailing_stop", "trail_price": "1", "trail_percent": "1"},
        {"order_class": "bracket", "stop_loss": {"stop_price": "1"}},
        {"limit_price": "-1", "type": "limit"},
        {"client_order_id": "manual"},
        {"type": "stop", "stop_price": "10", "time_in_force": "opg"},
    ],
)
def test_invalid_equity_combinations_fail_before_dispatch(diff):
    with pytest.raises(ValidationError):
        OrderSpec.model_validate({**EQUITY, **diff})


def test_lost_replacement_uses_attempt_client_id_not_the_original_order_id():
    adapter = adapter_for("alpaca")
    attempt_id, original, replacement = (str(uuid4()) for _ in range(3))
    order = adapter.parse_request(
        REPLACE, {"order_id": original, "changes": {"qty": "2"}}
    )
    query = adapter.attempt_status_query(
        {"attempt_id": attempt_id, "tool": REPLACE, "dispatched_at": "now"}, order
    )
    assert query.args == {"client_order_id": f"la-{attempt_id}"}
    rows = adapter.parse_status(
        query,
        {
            "id": replacement,
            "client_order_id": f"la-{attempt_id}",
            "status": "new",
            "replaces": original,
        },
    )
    assert rows[0].outcome.route == {
        "client_order_id": f"la-{attempt_id}",
        "replaces": original,
    }
    assert rows[0].vendor_order_id == replacement
    assert rows[0].outcome.status == AttemptStatus.WORKING


def test_exercise_acknowledgement_is_not_a_fill():
    adapter = adapter_for("alpaca")
    result = adapter.parse_result(
        EXERCISE, {"exercise_requested": True}, tool_status="success"
    )
    assert result.status == AttemptStatus.HANDED_OFF
    assert result.filled_qty is None
