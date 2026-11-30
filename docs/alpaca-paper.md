# Native Alpaca broker

LangAlpha calls the Alpaca Trading REST API from the backend. No MCP connector or sandbox receives the keys. This integration is opt-in on self-hosted deployments and binds only for the configured user's private turns. Set `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` and `EGRESS_RELAY_SECRET` in the backend's `.env`. `ALPACA_USER_ID` defaults to `AUTH_USER_ID`; the old `ALPACA_PAPER_USER_ID` override still works.

- `ALPACA_PAPER_TRADE=True` uses `https://paper-api.alpaca.markets/v2/` and Paper keys.
- `ALPACA_PAPER_TRADE=False` uses `https://api.alpaca.markets/v2/` and Live keys. Approved orders use real money.
- An unset or invalid mode disables the integration. There is no endpoint or credential fallback. Recreate the backend after a change. A Paper approval cannot authorize a Live order, and readback for the inactive mode pauses until that mode is reconfigured.

## Order coverage

| Asset | Order types and special features |
| --- | --- |
| US equities and ETFs | Market, limit, stop, stop-limit and trailing stop; bracket, OCO and OTO; extended-hours limit orders; eligible fractional and notional day orders. |
| Crypto | Market, limit and stop-limit, with `gtc` or `ioc`; fractional quantities or notional sizing. |
| Options | Single-leg market, limit, stop and stop-limit; multi-leg market and limit (2–4 OCC legs); exercise of the whole held contract position. |

Alpaca still checks instrument and account eligibility, available funds, trading session, options level, and combinations of order type and time in force. Agent tools can read balances, positions, recent orders and individual order status; and submit, replace or cancel one order or request an option exercise. Notional and OTO orders cannot be replaced. The former day-limit tool stays available for existing turns.

## How it fits the LangAlpha order contract

- **Action and approval:** submit, replace, cancel and exercise use the order ledger. Native Paper has no per-connection switch: it asks by default and skips the order confirmation only under Full Autonomy with a current agreement. A change back to asking revokes unsent Paper attempts that were approved automatically. Native Live still requires explicit approval and is blocked by No Trading or the account’s trading policy. In both modes a signed grant binds the exact arguments to one dispatch. Exercise acknowledgment is a hand-off, not settlement.
- **Normalized record:** `BrokerOrder` carries instrument, sizing, side, order type, prices, time in force and session. Alpaca-specific extras preserve trails, linked exits and order class; spread legs are recorded as a combo. The approval card opens the supplied arguments so these details are visible before approval.
- **Execution and readback:** the adapter maps Alpaca states and fills into `OrderOutcome`. A cancel acknowledgment is not a confirmed cancellation. A replace is tracked by its new order ID when available. The reconciler can recover an uncertain submit or replace by its uniquely assigned `client_order_id`; it never resends a mutation. A missing read is not proof that a timed-out order never ran.
- **Boundaries:** One account mode is active at a time. There is no settings-card enrollment. LangAlpha submits directly to Alpaca once its policy authorizes the order; the broker does not expose separate draft/stage, preview or broker-confirm actions. LangAlpha does not send bulk cancel or close orders, DNE instructions, or IPO/crypto-perpetual orders through this integration. Bracket and OCO leg details are readable from Alpaca; LangAlpha tracks the submitted parent as one ledger attempt, not every child as an independently approved order. Option exercise is acknowledged but not tracked to clearing or assignment.
