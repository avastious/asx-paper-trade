# ASX 24/7 paper market (asx-perps)

A paper-trading service, separate from the Aureous platform (which runs on Hyperliquid markets), where individual ASX stocks trade 24/7 as perpetuals. Full build plan: "ASX 24/7 paper market: after-hours fair price build plan", https://claude.ai/artifact/XGxDMe6mvHkeFRh5pKh56S

## How it works

- **Fair price.** Each stock's fair price is anchored at the official ASX close (closing auction, ~16:10 Sydney). Overnight it moves with SPI 200 futures, S&P 500 futures (ES=F), AUD/USD, copper/gold/oil, and US listings where they exist (BHP, RMD). At the real ASX opening auction (~9:59 Sydney, staggered by ticker group) it hands over to the real price.
- **Bots.** Avellaneda-Stoikov-style market-maker bots quote around the fair price.
- **Perps.** A Hyperliquid-style mark price and hourly funding tie the perp to the fair price. Margin and liquidations follow the Aureous model.
- **Session state machine.** The states are continuous, closing auction, overnight, pre-open, opening auction, weekend/holiday and halted. The state decides the oracle source, bot spreads and maximum leverage.

## Phases

0. **Backtest** on free data: predicted vs real ASX opens, compared with a previous-close baseline and an index-only baseline. *(current phase)*
1. Live fair price service.
2. Order book and bots.
3. Perps: margin, mark price, funding, liquidations.
4. Refinements.

Do not start a later phase until the user asks for it.

### Phase 0 spec

- Universe: CBA, NAB, WBC, ANZ, BHP, RIO, FMG, CSL, WDS, WES, WOW, MQG, GMG, TLS, RMD (`.AX`) plus `^AXJO`. 2 years of daily OHLC and corporate actions.
- Hourly drivers: ES=F, AUDUSD=X, HG=F, GC=F, CL=F, and the US listings BHP and RMD.
- Snapshots at 22:00, 07:00, 08:00, 09:50 and 09:59 Sydney.
- Model: rolling 250-day ridge regression of close-to-open returns, using ex-dividend-adjusted closes.
- Report: MAE and RMSE in bps, R-squared, direction hit rate and 80% band coverage, split into normal days, ex-dividend days and Mondays. Compare against both baselines.
- Write the tests for time zone and dividend logic **first**, then the code.

## Hard rules

- **Time.** Do all time maths in UTC. Store timestamps as tz-aware UTC and convert only at the edges, using `zoneinfo` (`Australia/Sydney`, `America/New_York`). Never use naive datetimes, fixed UTC offsets or `pytz`. Sydney and New York change daylight saving on different dates, so the gap between them is not constant; get session times from the zone, never hard-code them as UTC. `tzdata` is a dependency because Windows has no system tz database.
- **No look-ahead in backtests.** A prediction for a snapshot time may use only data timestamped strictly before that snapshot. Use the bar's *close* time, not its open time; Yahoo labels hourly bars by their start time. Rolling-model fits use only days before the prediction day. Dividends are known in advance (announced ex-dates), but prices are not.
- **Paid data feeds are the user's decision.** Use free sources (yfinance) by default. Never sign up for, buy or add a paid feed (IRESS, Refinitiv, ASX data, Databento, etc.). If something needs one, say so and stop.
- Paper trading only. No real-money order routing.

## Known data facts (checked 2026-12-20, yfinance 1.9.0)

- Yahoo has **no SPI 200 futures** (no daily or hourly data for AP=F, YAP=F, SPI200=F, etc.; symbol search finds nothing). Phase 0 uses ES=F, AUD/USD and the US listings as overnight index proxies. A real SPI feed is a paid-data decision for the user.
- ASX daily bars come back tz-aware in Australia/Sydney and include dividends; `^AXJO` also has hourly bars, during ASX hours only.
- Yahoo serves hourly bars for only about the last 730 days. Futures (ES/HG/GC/CL) come back in America/New_York and AUDUSD=X in Europe/London. Convert everything to UTC as soon as it is ingested.
- Yahoo's opening price for ASX stocks is not guaranteed to be the auction price. Treat it as approximate and flag days where it looks wrong.

## Layout

`ingest/` data fetch and caching · `fairvalue/` fair-price models · `session/` session state machine and trading calendar · `oracle/` oracle/index price · `engine/` order book, margin, funding, liquidations · `bots/` market makers · `backtest/` Phase 0 harness and reports · `config/` tickers, session times, parameters · `tests/` pytest. Cached raw data goes in `data/`, which git ignores.

## Commands

- Install or update: `uv sync`
- Tests: `uv run pytest`
- Run a module: `uv run python -m backtest.<module>`

Python 3.12 (pinned in `.python-version`). Dependencies are pinned in `pyproject.toml` and `uv.lock`; `requirements.txt` is exported from the lock for pip users.

## Git

Remote: `origin` = https://github.com/avastious/asx-paper-trade (branch `main`). The git identity is set globally by the user's choice; don't change it. If a commit or push fails, tell the user.
