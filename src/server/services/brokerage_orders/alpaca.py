from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from src.server.services.alpaca_api import (
    ALPACA_VENDOR,
    CANCEL,
    EXERCISE,
    LOOKUP,
    PLACE,
    REPLACE,
    SUBMIT,
    operation_mode,
)
from src.server.services.alpaca_specs import OrderSpec, ReplaceSpec

from src.server.services.brokerage_orders.base import (
    MatchKey,
    OrderAdapter,
    ResultBody,
    StatusQuery,
    StatusReadError,
    VendorOrder,
    body_parts,
)
from src.server.services.brokerage_orders.models import (
    AttemptStatus,
    BrokerOrder,
    ComboRef,
    CryptoRef,
    EquityRef,
    Failure,
    Money,
    OptionRef,
    OrderMode,
    OrderOutcome,
)

_TIF = {"opg": "at_the_open", "cls": "at_the_close"}


def _option(symbol: str) -> OptionRef:
    raw_date = symbol[-15:-9]
    return OptionRef(
        underlying=symbol[:-15],
        vendor_instrument_id=symbol,
        multiplier=100,
        expiration=date(
            2000 + int(raw_date[:2]), int(raw_date[2:4]), int(raw_date[4:])
        ),
        right=symbol[-9],
        strike=Decimal(symbol[-8:]) / 1000,
    )


_STATUS = {
    "accepted": AttemptStatus.SUBMITTED,
    "pending_new": AttemptStatus.SUBMITTED,
    "new": AttemptStatus.WORKING,
    "accepted_for_bidding": AttemptStatus.WORKING,
    "pending_cancel": AttemptStatus.WORKING,
    "pending_replace": AttemptStatus.WORKING,
    "done_for_day": AttemptStatus.WORKING,
    "partially_filled": AttemptStatus.PARTIALLY_FILLED,
    "filled": AttemptStatus.FILLED,
    "canceled": AttemptStatus.CANCELLED,
    "replaced": AttemptStatus.CANCELLED,
    "expired": AttemptStatus.EXPIRED,
    "rejected": AttemptStatus.REJECTED_BY_VENDOR,
    "held": AttemptStatus.WORKING,
    "suspended": AttemptStatus.WORKING,
    "calculated": AttemptStatus.WORKING,
    "stopped": AttemptStatus.WORKING,
    "pending_review": AttemptStatus.WORKING,
}


def outcome(order: Mapping[str, Any]) -> OrderOutcome:
    status = order.get("status")
    return OrderOutcome(
        status=_STATUS.get(status, AttemptStatus.UNKNOWN),
        raw_status=status,
        vendor_order_id=order.get("id"),
        filled_qty=order.get("filled_qty"),
        avg_fill_price=order.get("filled_avg_price"),
        created_at=order.get("created_at"),
        updated_at=order.get("updated_at"),
        route={
            k: v
            for k in ("client_order_id", "replaces", "replaced_by", "group_id")
            if isinstance(v := order.get(k), str)
        },
        raw={
            k: order[k]
            for k in ("legs", "group_role", "position_intent", "order_class")
            if k in order
        },
    )


class AlpacaOrderAdapter(OrderAdapter):
    vendor = ALPACA_VENDOR

    def parse_request(self, tool: str, args: Mapping[str, Any]) -> BrokerOrder | None:
        mode, tool = operation_mode(tool)
        if tool == CANCEL:
            return BrokerOrder(
                vendor=self.vendor,
                mode=OrderMode(mode),
                target_ref=args.get("order_id"),
            )
        if tool == REPLACE:
            spec = ReplaceSpec.model_validate(args.get("changes"))
            return BrokerOrder(
                vendor=self.vendor,
                mode=OrderMode(mode),
                target_ref=args.get("order_id"),
                qty=spec.qty,
                limit_price=spec.limit_price,
                stop_price=spec.stop_price,
                time_in_force=_TIF.get(spec.time_in_force, spec.time_in_force),
                currency="USD",
                extras={"trail": spec.trail} if spec.trail else {},
            )
        if tool == EXERCISE:
            return BrokerOrder(
                vendor=self.vendor,
                mode=OrderMode(mode),
                asset_class="option",
                instrument=_option(args["symbol"]),
            )
        if tool == SUBMIT:
            spec = OrderSpec.model_validate(args.get("order"))
            symbol = spec.symbol or ""
            match spec.asset_class:
                case "option":
                    instrument = _option(symbol)
                case "option_combo":
                    instrument = ComboRef(
                        legs=[leg.model_dump(mode="json") for leg in spec.legs or ()]
                    )
                case "crypto":
                    instrument = CryptoRef(pair=symbol)
                case _:
                    instrument = EquityRef(symbol=symbol)
            return BrokerOrder(
                vendor=self.vendor,
                mode=OrderMode(mode),
                asset_class=spec.asset_class,
                instrument=instrument,
                side=spec.side,
                qty=spec.qty,
                notional=Money(amount=spec.notional, currency="USD")
                if spec.notional
                else None,
                order_type=spec.type,
                limit_price=spec.limit_price,
                stop_price=spec.stop_price,
                time_in_force=_TIF.get(spec.time_in_force, spec.time_in_force),
                session=("rth_plus_ext" if spec.extended_hours else "rth")
                if spec.asset_class == "equity"
                else None,
                currency="USD"
                if spec.asset_class != "crypto"
                else symbol.split("/")[-1],
                extras={
                    k: v
                    for k, v in spec.body().items()
                    if k
                    in {
                        "order_class",
                        "take_profit",
                        "stop_loss",
                        "trail_price",
                        "trail_percent",
                        "position_intent",
                    }
                },
            )
        if tool != PLACE:
            return None
        return BrokerOrder(
            vendor=self.vendor,
            mode=OrderMode(mode),
            asset_class="equity",
            instrument=EquityRef(symbol=args.get("symbol")),
            side=args.get("side"),
            qty=args.get("qty"),
            limit_price=args.get("limit_price"),
            order_type="limit",
            time_in_force="day",
            currency="USD",
        )

    def vendor_outcome(
        self,
        tool: str,
        envelope: dict[str, Any] | None,
        text: str,
        request: BrokerOrder | None,
    ) -> OrderOutcome:
        _, tool = operation_mode(tool)
        data = envelope or {}
        if status := data.get("rejected_http_status"):
            return OrderOutcome(
                status=AttemptStatus.REJECTED_BY_VENDOR,
                failure=Failure(
                    kind="vendor",
                    code=data.get("code"),
                    message=f"Alpaca returned HTTP {status}",
                ),
            )
        if tool == CANCEL and data.get("cancel_requested"):
            return OrderOutcome(
                status=AttemptStatus.SUBMITTED, vendor_order_id=data.get("id")
            )
        if tool == EXERCISE and data.get("exercise_requested"):
            return OrderOutcome(
                status=AttemptStatus.HANDED_OFF, raw_status="exercise_requested"
            )
        return outcome(data)

    def attempt_status_query(
        self, row: Mapping[str, Any], order: BrokerOrder | None
    ) -> StatusQuery | None:
        if (
            not row.get("vendor_order_id")
            and operation_mode(row.get("tool") or "")[1] in {PLACE, SUBMIT, REPLACE}
            and row.get("dispatched_at")
        ):
            return StatusQuery(LOOKUP, {"client_order_id": f"la-{row['attempt_id']}"})
        return super().attempt_status_query(row, order)

    def status_query(
        self,
        order: BrokerOrder | None,
        *,
        vendor_order_id: str | None = None,
        route: Mapping[str, str] | None = None,
    ) -> StatusQuery | None:
        target = vendor_order_id or (order.target_ref if order else None)
        return StatusQuery(LOOKUP, {"order_id": target}) if target else None

    def parse_status(self, query: StatusQuery, body: ResultBody) -> list[VendorOrder]:
        row, _ = body_parts(body)
        field = "client_order_id" if "client_order_id" in query.args else "id"
        query_id = query.args.get(
            "client_order_id" if field == "client_order_id" else "order_id"
        )
        if not row or not row.get("id") or row.get(field) != query_id:
            raise StatusReadError("Alpaca did not return the requested order")
        return [VendorOrder(row["id"], outcome(row))]

    def match_key(self, order: BrokerOrder | None) -> MatchKey | None:
        return None

    def vendor_error(
        self, envelope: Mapping[str, Any] | None, text: str
    ) -> Failure | None:
        return None
