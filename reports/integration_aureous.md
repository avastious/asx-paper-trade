# Integration phase (proposal): ASX 24/7 perps on the Aureous site

Status: **proposal only, nothing built.** Written 2026-12-21 after reading
`avastious/papertrading-perps` (main, commit 56f225b) read-only. Constraints carried over:
free plans only (Cloudflare Workers Free, Firebase Spark), paper trading only, 24/7 with no
auctions, no paid data.

## 1. What Aureous is, in the parts that matter here

| Part | Where | What it does |
|---|---|---|
| Site | `aureous/web/` (static, Cloudflare Pages from `gh-pages`) | Exchange UI with TradingView Lightweight Charts, markets dropdown, order book, trades, positions |
| Trading maths | `aureous/web/engine.js` (shared by browser and worker; Python twin in `aureous/api.py`) | `HyperliquidClient` reads Hyperliquid's public `info` API; `PaperExchange` does cross margin, per-coin leverage, market orders that sweep the live L2 book (max 5% from mark), limits, TP/SL, fees (taker 4.5 bps, maker 1.5 bps), hourly funding from real funding history, liquidation at maintenance = 1 / (2 x max leverage) |
| Server | `worker/` (Cloudflare Worker `aureous-api`, one Durable Object `Exchange` on SQLite, cron every minute) | Checks Firebase sign-in tokens, runs every order through `engine.js`, stores all accounts, fills stops/limits/liquidations and settles funding each minute. `SharedClient` caches Hyperliquid responses (meta 2.5 s, books 1 s, funding 1 h) for all accounts |
| Markets | `EXTRA_MARKETS` in `engine.js` | Hyperliquid main dex plus builder dexes named `<dex>:<ticker>` (`xyz:*`, `io:ANTH`) |

The useful fact: **`PaperExchange` only needs five Hyperliquid `info` calls**
(`metaAndAssetCtxs`, `l2Book`, `recentTrades`, `fundingHistory`, `candleSnapshot`), and
already handles extra market groups as `<dex>:<ticker>`. The fees are the same as ours, and
its maintenance rule (half the initial margin at max leverage) is the Hyperliquid model our
Phase 3 margin stands in for.

## 2. Two ways to plug in

**A. Data plug (recommended first).** The ASX engine publishes its perp markets in
Hyperliquid's `info` format as a new group `asx`; Aureous lists `asx:BHP`, `asx:CBA`, ... next
to its other markets and trades them with its own accounts and margin. Small changes on both
sides, no change to how Aureous stores accounts.

**B. Execution plug (later, optional).** Aureous forwards ASX orders to this engine's perp
API (one engine account per Aureous user); the engine is the source of truth for ASX
positions, margin, liquidations and ADL. Real book impact and our full Phase 3 rules, but it
needs the engine reachable from Cloudflare all the time and a second source of truth for
balances, which breaks Aureous's "balances only change on the server" leaderboard rule.
Not recommended until A has run for a while.

The rest of this note is option A.

## 3. Option A in detail

### 3.1 Engine side (this repo)

Add `POST /info` to `engine.service` answering the five calls for dex `asx`, from the perp
exchange (`engine/perps.py`):

| Hyperliquid call | Filled from |
|---|---|
| `metaAndAssetCtxs` (`dex: "asx"`) | universe: `asx:<CODE>`, `szDecimals` 0 (whole shares), `maxLeverage` = the stock's current target leverage (session state, open-print rule, announcement cap). ctx: `markPx` = perp mark, `midPx` = perp book mid, `oraclePx` = oracle price, `funding` = current hourly estimate, `openInterest`, `dayNtlVlm`, `prevDayPx` = last official ASX close. Extra fields Aureous would read: `mmr` (phased maintenance rate), `halted`, `stale`, `sessionState`, `announcement` |
| `l2Book` | perp book depth (bots' quotes) |
| `recentTrades` | perp trades |
| `fundingHistory` | our hourly funding log (`perps.funding_log`), same sign as Hyperliquid (positive: longs pay) |
| `candleSnapshot` | built from trades and chart samples (`engine/chartfeed.py`), falling back to mark |

Tests: replay a cached day through `/info` and check every field against the engine.

### 3.2 Getting the data to Cloudflare (free)

The worker runs on Cloudflare; the engine runs on this PC. Options, best first:

1. **Push snapshots (recommended).** A small local job (`engine.push`) posts the whole `asx`
   snapshot (meta + ctxs + top 20 book levels + last trades + funding since the last push)
   every 15 s to a new worker route `POST /api/asx/snapshot`, signed with a shared secret.
   The worker keeps the latest snapshot in the Durable Object; `SharedClient` answers `asx:*`
   calls from it. No inbound port on the PC, no tunnel. Cost: 5,760 requests a day, inside the
   Workers Free daily limit (100,000, shared with site traffic). The secret is created by
   Billy in Cloudflare (aureous-api, Settings, Variables and Secrets) and a local file that
   git ignores; it is never committed.
2. Cloudflare Tunnel (free) to port 8766. Works, but exposes this PC to the internet; not
   recommended.
3. Hosting the Python engine in the cloud: no reliable free 24/7 host, so ruled out (no paid
   services).

**Staleness:** if the newest snapshot is older than 90 s (our `ORACLE_STALE_SECONDS`), the
worker treats every `asx:*` market as stale: no new orders, no liquidations, funding paused,
positions shown at the last mark with a "prices paused" note. This mirrors the engine's own
stale-oracle rule. The PC has to stay on for the markets to trade.

### 3.3 Aureous side (`avastious/papertrading-perps`)

1. `engine.js`: a per-group source, e.g. `EXTRA_SOURCES = {asx: "snapshot"}`, so `asx:*` calls
   go to the snapshot instead of Hyperliquid; `EXTRA_MARKETS.asx = "*"`. Same change in the
   Python twin, with shared test cases (`tests/engine.test.mjs`, `tests/test_engine.py`).
2. `Market.mmr`: use the ctx `mmr` when present. This keeps **Phase 3 decision 1 (phased
   leverage drops)**: at 16:11 a 10x to 5x drop caps new risk at once but raises maintenance
   over 30 minutes, instead of liquidating everyone at 16:11.
3. `maxLeverage`: no "overCap" for `asx:*` (the site allows up to 1000x on other markets;
   ASX markets keep the session table: 10x day, 5x overnight and until the open print, 3x
   weekends, holidays, halts and major announcements).
4. Orders on a `halted` or `stale` market: reduce-only, with a plain-English message.
5. UI: an "ASX 24/7" section in the markets dropdown, the session state and any announcement
   flag beside the price, and the 80% fair-price band as a shaded area on the chart
   (Lightweight Charts already in the site).
6. House bots (`worker/bots.js`) stay off ASX markets at first.

### 3.4 Currency

Aureous balances are in USDC; ASX prices are in AUD. Recommended: **quanto** contracts, where
one AUD of price move pays one USDC, as many crypto venues do for non-USD markets. Simple,
no FX in the margin maths, stated on the market's info panel. The alternative (USD prices =
AUD price x AUDUSD) mixes FX moves into stock PnL and changes tick sizes through the day.

### 3.5 What changes for the trader compared with our engine

- Aureous fills sweep the book without consuming it (paper fills do not move our bots'
  quotes), so the bots' inventory and our ADL never see Aureous trades. Fine for paper;
  noted on the info panel. Option B removes this.
- Liquidations follow Aureous's engine on our mark, with our maintenance rate (3.3 step 2);
  the insurance fund and ADL of Phase 3 do not apply.

## 4. Things to settle before building

1. **Data rights on a public site.** Today everything runs on one PC for one person. Aureous
   is public. Yahoo's terms do not allow redistributing its data, and delayed ASX prices
   and ASX announcement text on a public site may need a licence from ASX. A free way to stay
   safe: show only our model's fair price, mark and book (derived numbers), never raw Yahoo
   or ASX prices or announcement headlines; announcement flags show as "price-sensitive
   announcement" without the text. Billy's call; worth checking before going public.
2. Whether ASX markets count for the leaderboard and seasons, or sit in a separate board.
3. Quanto (recommended) or USD-converted prices.

## 5. Milestones (each tested, then committed)

| # | Repo | Work | Done when |
|---|---|---|---|
| I1 | asx-perps | `/info` endpoint for dex `asx` | replay tests match the engine field by field |
| I2 | asx-perps | `engine.push` snapshot job + signature | posts to a local `wrangler dev` worker |
| I3 | papertrading-perps | snapshot route, `SharedClient` source for `asx:*`, staleness rule | worker tests with a fake snapshot |
| I4 | papertrading-perps | `engine.js` + Python twin: per-group source, `mmr` override, no overCap, halted/stale reduce-only | shared engine tests pass in both languages |
| I5 | papertrading-perps | UI: ASX section, state and flag badges, band on chart | browser tests (Playwright) |
| I6 | both | end-to-end on `scripts/dev.sh` with the engine pushing live | a paper round trip at 16:11 shows the phased drop, a weekend shows 3x |

Nothing here needs a paid service. Pushing `main` of papertrading-perps deploys the live
trading server, so I3 to I5 go to a branch and are deployed only on Billy's say-so.
