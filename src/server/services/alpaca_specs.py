from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Positive = Annotated[
    str, Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,9})?$", max_length=24)
]
Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,24}(?:/[A-Z0-9]{2,8})?$")]
OptionSymbol = Annotated[
    str, Field(pattern=r"^[A-Z][A-Z0-9]{0,5}[0-9]{6}[CP][0-9]{8}$")
]
Side = Literal["buy", "sell"]
Tif = Literal["day", "gtc", "opg", "cls", "ioc", "fok"]
Kind = Literal["market", "limit", "stop", "stop_limit", "trailing_stop"]
Intent = Literal["buy_to_open", "buy_to_close", "sell_to_open", "sell_to_close"]


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @property
    def signed_limit_price(self) -> bool:
        return False

    @model_validator(mode="after")
    def positive_decimals(self):
        for name, value in self:
            if name in {
                "qty",
                "notional",
                "limit_price",
                "stop_price",
                "trail_price",
                "trail_percent",
                "trail",
            }:
                if name == "limit_price" and self.signed_limit_price:
                    continue
                if value is not None and Decimal(value) <= 0:
                    raise ValueError(f"{name} must be positive")
        return self


class TakeProfit(Spec):
    limit_price: Positive


class StopLoss(Spec):
    stop_price: Positive
    limit_price: Positive | None = None


class Leg(Spec):
    symbol: OptionSymbol
    ratio_qty: Annotated[int, Field(gt=0)]
    side: Side
    position_intent: Intent

    @model_validator(mode="after")
    def check_side(self):
        if not self.position_intent.startswith(self.side + "_"):
            raise ValueError("leg side and position_intent disagree")
        return self


class OrderSpec(Spec):
    asset_class: Literal["equity", "crypto", "option", "option_combo"]
    type: Kind
    time_in_force: Tif
    symbol: Symbol | None = None
    side: Side | None = None
    qty: Positive | None = None
    notional: Positive | None = None
    # Alpaca uses signed net limit prices for multileg orders.
    limit_price: (
        Annotated[
            str, Field(pattern=r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,9})?$", max_length=24)
        ]
        | None
    ) = None
    stop_price: Positive | None = None
    trail_price: Positive | None = None
    trail_percent: Positive | None = None
    extended_hours: bool = False
    order_class: Literal["simple", "bracket", "oco", "oto", "mleg"] = "simple"
    take_profit: TakeProfit | None = None
    stop_loss: StopLoss | None = None
    legs: Annotated[list[Leg], Field(min_length=2, max_length=4)] | None = None
    position_intent: Intent | None = None

    @property
    def signed_limit_price(self) -> bool:
        return self.asset_class == "option_combo"

    @model_validator(mode="after")
    def check_combination(self):
        asset, kind, tif, group = (
            self.asset_class,
            self.type,
            self.time_in_force,
            self.order_class,
        )
        combo = asset == "option_combo"
        if (self.qty is None) == (self.notional is None):
            raise ValueError("provide exactly one of qty and notional")
        if combo:
            if (
                group != "mleg"
                or not self.legs
                or self.symbol
                or self.side
                or self.position_intent
            ):
                raise ValueError(
                    "mleg requires legs and no top-level symbol, side or position_intent"
                )
            if len({leg.symbol for leg in self.legs}) != len(self.legs):
                raise ValueError("mleg symbols must be distinct")
        elif not self.symbol or not self.side or self.legs or group == "mleg":
            raise ValueError("single-symbol orders require symbol and side, not legs")
        if (self.limit_price is not None) != (
            kind in {"limit", "stop_limit"} and group != "oco"
        ):
            raise ValueError(
                "limit_price is required only for limit and stop-limit (OCO uses take_profit)"
            )
        if (self.stop_price is not None) != (kind in {"stop", "stop_limit"}):
            raise ValueError("stop_price is required only for stop and stop-limit")
        trails = sum(
            value is not None for value in (self.trail_price, self.trail_percent)
        )
        if trails != int(kind == "trailing_stop"):
            raise ValueError(
                "trailing stop requires exactly one of trail_price and trail_percent"
            )
        if self.position_intent and (
            asset != "option" or not self.position_intent.startswith(f"{self.side}_")
        ):
            raise ValueError(
                "position_intent is for single options and must agree with side"
            )
        fractional = self.qty is not None and Decimal(self.qty) % 1 != 0
        if asset in {"option", "option_combo"}:
            kinds = (
                {"market", "limit"}
                if combo
                else {"market", "limit", "stop", "stop_limit"}
            )
            if (
                kind not in kinds
                or tif not in {"day", "gtc"}
                or fractional
                or self.notional
            ):
                raise ValueError(
                    "options require whole contracts and a supported type with day or gtc"
                )
            if not combo and (
                not self.symbol
                or not _is_option_symbol(self.symbol)
                or group != "simple"
            ):
                raise ValueError(
                    "single options require an OCC symbol and simple order class"
                )
        elif asset == "crypto":
            if (
                not self.symbol
                or "/" not in self.symbol
                or kind not in {"market", "limit", "stop_limit"}
                or tif not in {"gtc", "ioc"}
                or group != "simple"
            ):
                raise ValueError(
                    "crypto requires a pair like BTC/USD and market, limit or stop_limit with gtc or ioc"
                )
        else:
            if self.symbol and "/" in self.symbol:
                raise ValueError("equities must use a stock symbol")
            if kind in {"stop", "stop_limit", "trailing_stop"} and tif not in {
                "day",
                "gtc",
            }:
                raise ValueError("equity stops and trailing stops require day or gtc")
            if (fractional or self.notional) and (
                tif != "day" or kind == "trailing_stop" or group != "simple"
            ):
                raise ValueError(
                    "fractional or notional equities require a simple day order without trailing stop"
                )
        if self.notional is not None and (
            asset == "equity" or (self.symbol or "").endswith("/USD")
        ):
            if Decimal(self.notional) % Decimal("0.01"):
                raise ValueError("USD notional must be in whole cents")
        if self.extended_hours and not (
            asset == "equity"
            and kind == "limit"
            and tif in {"day", "gtc"}
            and group == "simple"
        ):
            raise ValueError(
                "extended hours requires a simple equity limit with day or gtc"
            )
        legs = sum(value is not None for value in (self.take_profit, self.stop_loss))
        if group in {"bracket", "oco", "oto"}:
            if (
                asset != "equity"
                or tif not in {"day", "gtc"}
                or kind not in {"market", "limit"}
            ):
                raise ValueError(
                    "bracket, OCO and OTO require equity market/limit with day or gtc"
                )
            if legs != (1 if group == "oto" else 2) or (
                group == "oco" and kind != "limit"
            ):
                raise ValueError(
                    "bracket/OCO require both exits (OCO is limit); OTO requires one exit"
                )
            if self.take_profit and self.stop_loss:
                profit = Decimal(self.take_profit.limit_price)
                stop = Decimal(self.stop_loss.stop_price)
                is_long = self.side == ("sell" if group == "oco" else "buy")
                if profit == stop or (profit > stop) != is_long:
                    raise ValueError(
                        "take-profit and stop-loss prices must match the position direction"
                    )
        elif legs:
            raise ValueError("exit legs require bracket, OCO or OTO")
        return self

    def body(self) -> dict:
        return self.model_dump(
            mode="json",
            exclude_none=True,
            exclude_defaults=True,
            exclude={"asset_class"},
        )


class ReplaceSpec(Spec):
    qty: Positive | None = None
    time_in_force: Tif | None = None
    limit_price: (
        Annotated[
            str, Field(pattern=r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,9})?$", max_length=24)
        ]
        | None
    ) = None
    stop_price: Positive | None = None
    trail: Positive | None = None

    @property
    def signed_limit_price(self) -> bool:
        return True

    @model_validator(mode="after")
    def require_change(self):
        if not any(value is not None for _, value in self):
            raise ValueError("provide at least one replacement field")
        return self


def _is_option_symbol(symbol: str) -> bool:
    from pydantic import TypeAdapter, ValidationError

    try:
        TypeAdapter(OptionSymbol).validate_python(symbol)
    except ValidationError:
        return False
    return True
