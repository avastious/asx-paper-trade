# ASX 24/7 paper market (asx-perps)

A paper-trading service, separate from the Aureous platform (which runs on Hyperliquid markets), where individual ASX stocks trade 24/7 as perpetuals. Full build plan: "ASX 24/7 paper market: after-hours fair price build plan", https://claude.ai/artifact/XGxDMe6mvHkeFRh5pKh56S

## Primary goal (2026-12-22, from the user)

A working **24/7 price indicator for ASX stocks and the ASX 200: Hyperliquid for the ASX.** Market-making bots run a paper market that reflects overnight and weekend prices fairly accurately and shows where each stock should open before the real open. It runs **in the cloud** so the site stays up with the PC off. Inspiration: Aureous (aureous.trade, repo `avastious/papertrading-perps`). Aim: a paper-trading website where Australian traders trade perps 24/7, possibly a real-money system like Hyperliquid later. Every change must serve this: good for users, prices accurate at any time of day, a clean and simple look for consumers (not complicated). Change course when that makes a better product. Plan and progress: `reports/goal_plan.md`.

Approval needed first: deletes, secrets, new accounts or sign-ins (a cloud host sign-up included) and any real-money step. Cloud hosting must fit a free tier (see the no-paid-services rule).

## How it works

- **Fair price.** Each stock's fair price is anchored at the official ASX close (closing auction, ~16:10 Sydney). Overnight it moves with SPI 200 futures, S&P 500 futures (ES=F), AUD/USD, copper/gold/oil, and US listings where they exist (BHP, RMD). At the real ASX opening auction (~9:59 Sydney, staggered by ticker group) it hands over to the real price.
- **Bots.** Avellaneda-Stoikov-style market-maker bots quote around the fair price.
- **Perps.** A Hyperliquid-style mark price and hourly funding tie the perp to the fair price. Margin and liquidations follow the Aureous model.
- **Session state machine.** The states are continuous, closing auction, overnight, pre-open, opening auction, weekend/holiday and halted. The state decides the oracle source, bot spreads and maximum leverage.

## Phases

0. **Backtest** on free data: predicted vs real ASX opens, compared with a previous-close baseline and an index-only baseline. *(done)*
1. Live fair price service. *(done)*
2. Order book and bots. *(done)*
3. Perps: margin, mark price, funding, liquidations. *(done)*
4. Refinements, free parts only: a wider universe toward the ASX 200 and rule-based announcement handling (no Claude API, no paid feed, no pre-open auction blend). *(done: live universe top 50, announcement rules; notes in `reports/phase4_notes.md`)*

5. *(superseded 2026-12-22 by the primary goal: a standalone site in the Aureous style, not a plug-in to the Aureous repo)* Integration proposal: `reports/integration_aureous.md`.
6. **Cloud ASX 24/7** (the primary goal, started 2026-12-22): plan in `reports/goal_plan.md`.

Do not start a phase beyond the plan in `reports/goal_plan.md` until the user asks for it.

### Phase 0 spec

- Universe: CBA, NAB, WBC, ANZ, BHP, RIO, FMG, CSL, WDS, WES, WOW, MQG, GMG, TLS, RMD (`.AX`) plus `^AXJO`. 2 years of daily OHLC and corporate actions.
- Hourly drivers: ES=F, AUDUSD=X, HG=F, GC=F, CL=F, and the US listings BHP and RMD.
- Snapshots at 22:00, 07:00, 08:00, 09:50 and 09:59 Sydney.
- Model: rolling 250-day ridge regression of close-to-open returns, using ex-dividend-adjusted closes.
- Report: MAE and RMSE in bps, R-squared, direction hit rate and 80% band coverage, split into normal days, ex-dividend days and Mondays. Compare against both baselines.
- Write the tests for time zone and dividend logic **first**, then the code.

## Decisions (2026-12-20, after the Phase 0 cleanup)

- **08:00 snapshot in the southern summer.** From November to early March, 16:00 New York is exactly 08:00 Sydney. The backtest counts a bar that closes at the snapshot instant as visible. The live service takes its 08:00 mark at **08:01 Sydney**, so the official New York close has printed.
- **Ridge alpha** is chosen by walk-forward CV inside each training window. Do not go back to a fixed alpha.
- **Alpha grid.** Phase 0 keeps 0.1 to 1000. Its edge-hitting is a known issue recorded in the report, and widening it there would be tuning on test results. From Phase 1 on the grid is **0.01 to 10000**, fixed in advance.

## Decisions (2026-12-20, after Phase 1)

1. **Live marks** are 22:01, 07:01 and 08:01 (one minute after the hour, so the bar closing on the hour has printed), then 09:50 and 09:59.
2. **Band shape** stays as calibrated: zero at the close, square-root growth to the 22:00 band, linear between marks, held after 09:59.
3. **Model blend.** After each mark the outgoing snapshot model hands over to the incoming one linearly over 15 minutes (09:50 to 09:59: over the 9-minute gap). Both are applied to the same drivers at t, so no look-ahead; at a mark instant the value is still the Phase 0 prediction.
4. **Dividends** for live come from the hand-kept `data/corporate_actions.csv`; without an entry the record is flagged `dividend_source: none`. No paid dividend source.
5. **Auto-start** (2026-12-22): Windows Task Scheduler task "ASX Paper Market" (`scripts/install_autostart.ps1`, remove with `scripts/uninstall_autostart.ps1`) starts `engine.launch` with the windowless `pythonw.exe` at logon and checks every 5 minutes; the launcher restarts a service that stops. Log: `data/live/logs/launch.log`. A stopgap until the cloud host.

## Decisions (2026-12-20, after Phase 2)

1. **Bots stay pegged** (`LEARNING_WEIGHT = 0`).
2. **γ for `mm_deep` and `mm_wide`** is 60 and 120 (was 15 and 10): the same γ/κ as `mm_core`, so their inventory skew as a share of their half-spread matches `mm_core`'s at every limit use and σ. Before/after in `reports/phase2_notes.md`.
3. **Daytime spread** stays at about 24 bps.
4. **Price band** stays at 3σ with a 25 bps floor.
5. **Auctions: decided, none (2026-12-20).** The paper book trades continuously 24/7, with no opening or closing auctions of its own. The session states named after ASX's real auctions still set the oracle source, bot spreads and leverage.

## Decisions (2026-12-20, after Phase 3)

1. **Leverage drops are phased in.** When a stock's max leverage drops (16:11 10x to 5x, Saturday or holiday 00:00 5x to 3x, a halt to 3x, an announcement cut), new risk is capped at the new max at once and the maintenance rate moves linearly from the old rate to the new one over 30 minutes after the change. Rises are instant.
2. **5x holds after the open** until the oracle has switched to the delayed real ASX price for that stock (source no longer `model`, `hold_auction` or `hold_awaiting_open_print`); then 10x applies at once.
3. **Parameters kept:** the leverage table, the funding cap (0.1% per hour) and divisor (8), and fees (taker 4.5 bps, maker 1.5 bps).
4. **House bots** pay no fees and are not ADL counterparties. What only bots hold the other side of goes to the insurance fund at the bankruptcy price.
5. **Margin model:** keep the Hyperliquid stand-in.

## Decisions (2026-12-21, Phase 4)

1. **Live universe is `top50`** (`config/universe.py`, override with `ASX_UNIVERSE`). `asx200` is backtested but not the live default.
2. **Daytime nowcast.** No free source has real-time ASX prices (all 20 minutes late). In the continuous session the oracle carries the delayed price forward to now (`asx_nowcast`, `oracle/nowcast.py`) with live drivers: Hyperliquid's free trade.xyz perps (Nikkei 225, KOSPI 200, copper), Yahoo AUD/USD (live) and ES=F (10 minutes late). Backtest: only slightly better than the delayed price (RMSE 29.1 vs 29.6 bps); notes in `reports/nowcast_notes.md`.
3. **State files are power-safe** (`ingest/durable.py`: fsync, `.prev` copy). An unreadable market state is moved aside as `*.corrupt-<time>`, never deleted.
4. **Announcements** come from the free, keyless JSON endpoint behind asx.com.au (5 latest per stock, no history). Rules in `config/announcements.py` (halt, resume, major, results, other); multipliers are judgement until the log (`data/live/announcements/log.jsonl`) allows calibration.
5. **Oracle cadence (2026-12-21).** The fair price publishes every 5 s (`SERVICE_TICK_SECONDS`), so the perp mark and the trader page's candles move smoothly. Delayed ASX prices are fetched every minute, spread at 5 stocks a tick; Yahoo nowcast inputs at most once a minute, Hyperliquid mids every tick; announcements 2 stocks a tick. Each live mark is labelled once, on its first tick. After a restart, until the nowcast models are refitted and each stock's delayed price is in, the oracle holds the last published nowcast (source `hold_nowcast_fitting`, at most 30 minutes old) instead of jumping to the raw delayed price.
6. **Live liquidity look (2026-12-21).** The live market (not the simulations or backtests) adds a tight, deep bot `mm_tight` (`LIVE_EXTRA_BOTS` in `config/market.py`: 12 levels, half-spread 0.4 bps + 0.035 sigma, about 5 to 6 bps wide overnight on CBA) and a heavier paper background flow (`DEMO_RATE_PER_MIN`, about 12 to 14 orders a minute per stock, 70% on perps, half of them passive limit orders within a few bps of the fair price that expire after 3 minutes). Trader-page candles are perp trade prices, as on Hyperliquid; each opens at the previous close, and a minute with no trades follows the mark.

## Decisions (2026-12-22, site and cloud)

1. **Site.** `/` (`/markets`) lists the markets from `/api/markets` (`engine/markets.py`); `/trade?ticker=` is the trade page; `/chart` is back-end only. The ASX 200 (`^AXJO`) is a perp-only market, XJO-PERP (`PERP_ONLY_TICKERS`). Notes: `reports/product_notes.md`.
2. **Cloud.** Settings come from environment variables (`config/runtime.py`); with none set, local behaviour is unchanged. `engine/gateway.py` is the only public port. In public mode each account needs its own browser-made key and other traders' ids are hidden. Guides in `deploy/`, host comparison in `reports/cloud_hosting.md`. No host is signed up; that waits for the user.
3. **Accuracy.** Overnight and at weekends the returns of ES=F, HG=F, GC=F and CL=F come from Hyperliquid's 24/7 xyz perps (`XYZ_OVERNIGHT_DRIVERS`, `config/live.py`), falling back to Yahoo when a perp is over 90 minutes old. The ASX 200's open target is rebuilt from its members (`fairvalue/index.py`), because Yahoo's index open is the previous close. Backtest: `uv run python -m backtest.xyz --universe top50`; numbers in `reports/accuracy_xyz.md`. Re-run it as xyz history builds up (from 28 May 2026).
4. **Contract sizes.** `CONTRACT_DIVISORS` (`config/market.py`, maths in `engine/contracts.py`): one XJO contract is A$0.01 a point (about A$89). Use `Trade.value` or `notional()`, never price x qty. A changed divisor rescales saved state once on load; older code must not load that state.
5. **Account recovery.** Cookie backup in the gateway plus a recovery code on the trade page (`reports/product_notes.md`).
6. **Open model.** Live training window is up to 500 days (min 250) and each ticker gets extra US-listed drivers (`us_extras`, `config/universe.py`: EWA, sector funds, Rio and Woodside listings). Chosen on Jul 2025 to Apr 2026, confirmed on Apr to Dec 2026: `backtest.open_drivers`, `reports/accuracy_open.md`. Phase 0 checks use `MarketData.phase0()` and `train_window=250`.
7. **Logs.** Trade and chart day logs over 7 days old are gzipped, checked byte for byte (`engine/logs.py`). Nothing is deleted.

## Hard rules

- **Time.** Do all time maths in UTC. Store timestamps as tz-aware UTC and convert only at the edges, using `zoneinfo` (`Australia/Sydney`, `America/New_York`). Never use naive datetimes, fixed UTC offsets or `pytz`. Sydney and New York change daylight saving on different dates, so the gap between them is not constant; get session times from the zone, never hard-code them as UTC. `tzdata` is a dependency because Windows has no system tz database.
- **No look-ahead in backtests.** A prediction for a snapshot time may use only data timestamped strictly before that snapshot. Use the bar's *close* time, not its open time; Yahoo labels hourly bars by their start time. Rolling-model fits use only days before the prediction day. Dividends are known in advance (announced ex-dates), but prices are not.
- **No paid services, ever (standing rule, 2026-12-20).** The user will not pay for anything: no paid data feeds (SPI, minute data, IRESS, Refinitiv, ASX data, Databento, etc.), paid APIs, hosting or subscriptions, now or in later phases. Never sign up for, buy or add one. If a step seems to need one, find a free workaround (free sources such as yfinance, proxies, coarser data, hand-maintained files, simulation), use it, and note the trade-off in the report.
- Paper trading only. No real-money order routing.

## Known data facts (checked 2026-12-20, yfinance 1.9.0)

- Yahoo has **no SPI 200 futures** (no daily or hourly data for AP=F, YAP=F, SPI200=F, etc.; symbol search finds nothing). Phase 0 uses ES=F, AUD/USD and the US listings as overnight index proxies. A paid SPI feed is ruled out; keep using free proxies.
- ASX daily bars come back tz-aware in Australia/Sydney and include dividends; `^AXJO` also has hourly bars, during ASX hours only.
- Yahoo serves hourly bars for only about the last 730 days. Futures (ES/HG/GC/CL) come back in America/New_York and AUDUSD=X in Europe/London. Convert everything to UTC as soon as it is ingested.
- Yahoo's opening price for ASX stocks is not guaranteed to be the auction price. Treat it as approximate and flag days where it looks wrong.

## Layout

`ingest/` data fetch and caching · `fairvalue/` fair-price models · `session/` session state machine, trading calendar and per-state policy (`session/policy.py`) · `oracle/` live fair-price engine, publisher service (`oracle.service`) and morning charts (`oracle.chart`) · `engine/` paper exchange (order book, accounts, oracle reference), market service (`engine.service`) and simulation (`engine.sim`); perps: margin maths (`engine/margin.py`), mark price (`engine/mark.py`), funding (`engine/funding.py`), perp exchange with liquidations, insurance fund and ADL (`engine/perps.py`) and perp simulation (`engine.perp_sim`); phased leverage drops (`engine/margin.LeverageRamp`); Phase 1 fetch status as the market judges it (`engine/feed.py`) · `bots/` Avellaneda-Stoikov market makers · `backtest/` Phase 0 harness and reports · `config/` tickers, session times, parameters · `tests/` pytest. Cached raw data goes in `data/`, which git ignores; the live service writes to `data/live/` and cache replays to `data/replay/`. Phase 1 settings (calendar, session times, open schedule, live marks, alpha grid) are in `config/live.py`; notes in `reports/phase1_notes.md`. Phase 2 settings (price steps, band, bots, per-state parameters, simulation) are in `config/market.py`; the market service writes to `data/market/` and the simulation to `data/sim/`; notes in `reports/phase2_notes.md`. The per-state table (oracle source, bot spreads, max leverage, liquidations) is `SESSION_POLICY` in `config/market.py`; Phase 3 settings (margin, fees, mark, funding, liquidations, perp simulation) are in `config/perps.py`; perps persist to `data/market/perps/`; trader page `engine/static/trade.html` at `/trade` (Aureous look, mark candles from `/trade/candles`, TradingView Lightweight Charts v5.2.1 vendored in `engine/static/vendor/` with its Apache-2.0 licence, copied from the Aureous repo); back-end chart page `engine/static/chart.html` with data from `engine/chartfeed.py` (samples in `data/market/chart/`), launcher `engine/launch.py`; notes in `reports/phase3_notes.md`. Phase 4: universes and constituents in `config/universe.py` and `config/universe_asx200.py`, one-off download `ingest/universe.py`, universe comparison `backtest/universe_report.py`; announcement rules `config/announcements.py`, watcher `ingest/announcements.py` (state in `data/live/announcements/`); notes in `reports/phase4_notes.md`.

## Commands

- Install or update: `uv sync`
- Tests: `uv run pytest`
- Run a module: `uv run python -m backtest.<module>`
- Fair-price service: `uv run python -m oracle.service` (live, http://127.0.0.1:8765/latest); `--once`, `--offline`, `--replay-from-cache START END`, `--no-announcements`, `--no-nowcast`
- Daytime nowcast backtest: `uv run python -m backtest.nowcast` (`--offline`)
- Backtest a wider universe: `uv run python -m backtest.run --universe top50 --grid phase1 --jobs 4 --out reports/output/phase4_backtest_top50`, then `uv run python -m backtest.universe_report reports/output/phase4_backtest_top50`
- Morning charts: `uv run python -m oracle.chart`
- Paper market, perps and bots: `uv run python -m engine.service` (reads `data/live/latest.json`, http://127.0.0.1:8766/health, perps under `/perp/`); `--once`
- Everything for the live chart (oracle + market with perps, bots and a paper demo trader): `uv run python -m engine.launch`, then open http://127.0.0.1:8766/trade (trader page) or http://127.0.0.1:8766/chart (back-end view) (`--no-demo-flow`, `--offline`)
- Market simulation from the cache: `uv run python -m engine.sim --from 2026-12-07 --to 2026-12-18`
- Perp simulation from the cache: `uv run python -m engine.perp_sim --from 2026-12-07 --to 2026-12-18`

Python 3.12 (pinned in `.python-version`). Dependencies are pinned in `pyproject.toml` and `uv.lock`; `requirements.txt` is exported from the lock for pip users.

## Git

Remote: `origin` = https://github.com/avastious/asx-paper-trade (branch `main`). The git identity is set globally by the user's choice; don't change it. If a commit or push fails, tell the user.
