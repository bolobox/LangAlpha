# Alpaca

LangAlpha calls the Alpaca Trading REST API from the backend. No MCP connector or sandbox receives the keys. This integration is opt-in on self-hosted deployments and binds only for the configured user's private turns. Set `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` and `EGRESS_RELAY_SECRET` in the backend's `.env`. `ALPACA_USER_ID` defaults to `AUTH_USER_ID`; the old `ALPACA_PAPER_USER_ID` override still works.

`ALPACA_PAPER_TRADE` selects the trading mode for the same broker:

| Value | Mode | Base URL | Credentials |
| --- | --- | --- | --- |
| `True` | Paper (simulated trades) | `https://paper-api.alpaca.markets/v2/` | Paper account keys |
| `False` | Live (real-money trades) | `https://api.alpaca.markets/v2/` | Live account keys |

`False` does not disable Alpaca. To disable the integration, leave `ALPACA_PAPER_TRADE` unset; invalid values also leave it disabled. There is no endpoint or credential fallback. Recreate the backend after changing the mode or keys. Paper approvals cannot authorize Live orders, which always require explicit approval. Status checks for orders in the inactive mode pause until that mode is configured again.

## Order coverage

| Asset | Order types and special features |
| --- | --- |
| US equities and ETFs | Market, limit, stop, stop-limit and trailing stop; bracket, OCO and OTO; extended-hours limit orders; eligible fractional and notional day orders. |
| Crypto | Market, limit and stop-limit, with `gtc` or `ioc`; fractional quantities or notional sizing. |
| Options | Single-leg market, limit, stop and stop-limit; multi-leg market and limit (2–4 OCC legs); exercise of the whole held contract position. |

Alpaca still checks instrument and account eligibility, available funds, trading session, options level, and combinations of order type and time in force. Agent tools can read balances, positions, recent orders, individual order status, the equity curve, account activities, the market clock and calendar, and one asset's terms; and submit, replace or cancel one order or request an option exercise. Notional and OTO orders cannot be replaced. The former day-limit tool stays available for existing turns.

## Account history and market reference

- **Portfolio history**: the account's equity curve, profit/loss and percentage over `1D`, `1W`, `1M`, `3M`, `6M`, `1A` or `all`, at `1Min` to `1D` resolution. The arrays are index-aligned and the timestamps come back as UTC ISO strings; `base_value` and `base_value_asof` say what the profit is measured from.
- **Account activities**: fills, dividends, fees, transfers and the rest, newest first, narrowed by activity type, one day, or an ISO 8601 window, up to 100 rows per call. Only the fields that describe what happened are returned, never the account id or the broker's bookkeeping.
- **Market clock and calendar**: whether the US market is open now, the next open and close, and each session's regular and extended hours. The calendar defaults to the next seven days and refuses a range longer than a year.
- **Asset lookup**: one symbol's class, exchange, status, and whether it is tradable, marginable, shortable and fractionable. There is no free-text asset search: Alpaca's catalog is about 14k rows and its API has no query filter, so a company name is resolved with the market-data tools and confirmed here.

## Watchlists

Agent tools list, read, create, rename, fill, empty and delete the account's watchlists. A watchlist is addressed by its name or its UUID, so the agent can act on one it just listed without another lookup. Reading returns each asset's symbol, name, class, exchange and whether it is tradable or fractionable, never the account id or the broker's margin bookkeeping.

Alpaca replaces the whole watchlist on update: a rename that sent no symbols would empty the list, so the rename tool reads the list first and sends it back. The replace tool is separate and says plainly that it replaces every symbol; adding or removing one symbol has its own tool. The account's watchlists are per account and per mode, so the paper and live accounts hold different lists. None of these tools places, changes or cancels an order, and none spends money.

## How it fits the LangAlpha order contract

- **Action and approval:** submit, replace, cancel and exercise use the order ledger. In Paper mode, Alpaca asks by default and skips order confirmation only under Full Autonomy with a current agreement. There is no per-connection approval switch. A change back to asking revokes unsent Paper attempts that were approved automatically. In Live mode, Alpaca requires explicit approval and is blocked by No Trading or the account’s trading policy. In both modes a signed grant binds the exact arguments to one dispatch. Exercise acknowledgment is a hand-off, not settlement.
- **Normalized record:** `BrokerOrder` carries instrument, sizing, side, order type, prices, time in force and session. The Orders detail shows trails, linked exits, order structure and option legs when recorded. The approval card opens the supplied arguments so these details are visible before approval.
- **Execution and readback:** the adapter maps Alpaca states and fills into `OrderOutcome`. A cancel acknowledgment is not a confirmed cancellation. A replace is tracked by its new order ID when available. The reconciler can recover an uncertain submit or replace by its uniquely assigned `client_order_id`; it never resends a mutation. A missing read is not proof that a timed-out order never ran.
- **Boundaries:** One account mode is active at a time. Plugins → Brokerages shows the configured Alpaca account as one card beside the shipped brokers: its mode, the account it reads, its watchlists, its account history and market reference, and the order rung that mode carries (paper trading or live orders), with a link to its order history. Credentials and mode are managed only on the deployment; there is no sign-in or connection switch in the UI. LangAlpha submits directly to Alpaca once its policy authorizes the order; the broker does not expose separate draft/stage, preview or broker-confirm actions. LangAlpha does not send bulk cancel or close orders, DNE instructions, or IPO/crypto-perpetual orders through this integration. Bracket and OCO leg details are readable from Alpaca; LangAlpha tracks the submitted parent as one ledger attempt, not every child as an independently approved order. Option exercise is acknowledged but not tracked to clearing or assignment.
