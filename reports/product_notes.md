# Product notes: markets page, simpler trade page, ASX 200 perp (workstream B, 2026-12-22)

## What a user sees

- **Markets** (`/` and `/markets`, `engine/static/markets.html`, data `GET /api/markets` from
  `engine/markets.py`). ASX 200 first, then the 50 stocks: code and name, the 24/7 price (perp
  mark), change since the last official ASX close, the **Indicated open** with its % vs that
  close, 24 h volume (perp traded value), and a status chip in plain words (Live ASX, ASX
  closing, Overnight, Pre-open, Opening, Weekend, Holiday, Halted). A line at the top says
  "ASX open, closes in 3h 05m" or "Market closed, ASX opens tomorrow 10:00". Search by code or
  name (Enter opens the first match); a row opens `/trade?ticker=...`. On a phone each market
  is a two-line card (price and change on the right, status and "Opens ≈" below).
- **Trade** (`/trade?ticker=CBA.AX`). Chart, book and trades, order entry and positions stay.
  The header now shows the mark, change since the ASX close, the indicated open (when there is
  one), 24 h volume and the session in plain words. Fair price, its source (in words), the
  20-minute-late ASX price, the 80% range, funding and max leverage moved into a **Price
  details** popover, which also links to the back-end view (`/chart`; no longer in the nav).
  Cross/isolated and reduce-only sit under **More options**. Phones (375 px): one column,
  chart, then order entry, book and positions.

When the indicated open shows: whenever the oracle is predicting the next open (source `model`
or `hold_auction`: overnight, pre-open, weekend/holiday and the opening auction). That is wider
than "before 10:00 on trading days": it also shows in the evening and at weekends, labelled
with the day it is for (e.g. "Indicated open (Mon)"). It disappears once the ASX is trading.

The last official close: the oracle's `anchor_close` while the model runs; in the day session
the oracle publishes no anchor, so the market service keeps the last one it saw
(`data/market/last_close.json`, power-safe) and, failing that, the cached daily close before
today. Change uses the raw close (as brokers show it), so an ex-dividend morning shows the drop.

## ASX 200 perp (XJO-PERP)

`^AXJO` is a perp-only market (`PERP_ONLY_TICKERS` in `config/market.py`): no spot book. Its
fair price is the oracle's `^AXJO` record as published (overnight model, delayed index by day).
One contract is A$0.01 per index point (about A$89), whole contracts (`engine/contracts.py`). Price step 0.1 point
(`TICK_OVERRIDES`; about 0.1 bps), so the book reads 8,889.6 / 8,890.7. Bots quote it at 8x
their stock sizes and inventory limits (`BOT_SIZE_SCALE`): on the live copy of the oracle
(overnight, 2026-12-22) the book was about 1 bp wide (0.9 to 1.1 points) with A$1m+ a side
within a few points. Leverage, funding and liquidations follow the stock rules.

## Screenshots (2026-12-22, about 19:15 Sydney, overnight; market service on a spare port
against a copy of the live oracle file and chart history)

- `reports/screenshots/markets_desktop.jpg`, `reports/screenshots/markets_phone.jpg`
- `reports/screenshots/trade_desktop.jpg`, `reports/screenshots/trade_details_desktop.jpg` (popover)
- `reports/screenshots/trade_phone.jpg`, `reports/screenshots/trade_phone_scrolled.jpg`

XJO has no chart history yet (the live service never charted it); it builds up from the first run.

## Open

- Index contract size: 1 contract = A$8,900 is coarse for small accounts; a fractional or
  smaller contract would need fractional quantities in the exchange.
- 24 h volume after a restart is reloaded from the day trade files (`data/market/perps/trades/`).
- The oracle could publish the previous official close in every state (a `prev_close` field)
  so the market service need not remember it; that is an oracle change for workstream A.

## Accounts and recovery (2026-12-22)

No email or password. An account is a random id and key made by the browser.

- **Automatic:** in public mode the gateway also keeps them in an HttpOnly, SameSite=Strict cookie
  for a year. If the page's own storage is wiped, `/account/restore` brings the account back.
- **Recovery code:** press the account at the top right to copy or download it, or to open another
  account with its code. A card asks the user to save it once they have traded.
- The page never swaps accounts on its own while the site is restarting, and accounts used before
  in a browser stay in its `trade.known` list.
- **Limit:** someone who clears all site data, cookies too, and never saved the code cannot get the
  account back. The server keeps only a hash of the key, so neither can we.

Order size can be typed in dollars (default) or shares/contracts.
