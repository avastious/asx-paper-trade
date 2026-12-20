# Phase 1 notes: live fair price service

Phase 1 is a local service that publishes each stock's fair price and 80% band around the clock, plus morning charts of the overnight line against the real open. Everything runs on this machine from free Yahoo data, with no keys, accounts or hosting.

## How to run

| what | command |
|---|---|
| Run the service (Ctrl+C to stop) | `uv run python -m oracle.service` |
| One tick now, print a table | `uv run python -m oracle.service --once` |
| One tick at a past instant, cache only | `uv run python -m oracle.service --once --at 2026-12-15T08:01+11:00` |
| No network at all | add `--offline` |
| Replay cached history through the live path | `uv run python -m oracle.service --replay-from-cache 2026-12-04 2026-12-18` |
| Morning charts | `uv run python -m oracle.chart` (reads `data/replay`; use `--store data/live` for live history) |
| Staggered open | add `--schedule staggered` (default `single`, see `config/live.py`) |

**Outputs.** The live service writes to `data/live/` and replays write to `data/replay/`. Both folders are git-ignored.
- `latest.json`: one record per ticker.
- `history/YYYY-MM-DD.jsonl`: the append-only history, one file per Sydney date. A line is written every 5 minutes, at every live mark and on every state change.
- `models/models_D.json`: the models fitted for target session D.
- The same data is served at `http://127.0.0.1:8765/latest`, `/health` and `/history?date=YYYY-MM-DD`, on localhost only.
- Charts go to `reports/output/phase1_charts/index.html`, with one PNG per morning. A sample is committed as `reports/phase1_sample_morning_2026-12-15.png`.

**Fields of a record.**
- State, oracle source and oracle price.
- Fair price, band low and high, and the model label and alpha used.
- The anchor close and its time, the dividend-adjusted anchor, and whether the anchor is provisional.
- Dividend and its source.
- Each driver's as-of time (the close time of the last bar used) and a stale flag per driver.
- Flags, and `delayed` for daytime ASX prices.

**Halts.** Put `["BHP.AX"]` in `data/live/halted.json` to freeze a ticker at its last published value. Remove it to resume.

## What it does

**Session state.** `session/state.py` gives the state as a pure function of the UTC instant and the ticker. It uses the ASX calendar in `config/live.py`, which lists holidays and early closes for 2024 to 2027. The 2024 to 2026 entries are checked against the days `^AXJO` traded.

| state | Sydney time | oracle source |
|---|---|---|
| overnight / pre-open | 16:11 to 07:00 / 07:00 to 09:59 | `model`: fair price for the next open |
| opening auction | 09:59 to 10:00 (staggered: each group's window) | `hold_auction`: the fair price at the auction start |
| continuous | 10:00 to 16:00 | `asx_delayed`, the latest delayed quote. Before the open print shows up in the delayed feed it is `hold_awaiting_open_print`. In a cache replay it is `asx_open_print`. |
| closing auction | 16:00 to 16:11 (14:00 to 14:11 on early-close days) | `hold_last_price` |
| weekend / holiday | whole day | `model`. It stops moving once US markets close. |
| halted | manual flag | `halted_frozen` |

**Fair price.** `F = C_adj × exp(r_hat)`.
- `C_adj` is the previous official close, net of any dividend or split effective on the target session.
- `r_hat` comes from the Phase 0 ridge model for one snapshot, applied to driver log returns since the 16:10 anchor (14:10 after an early close).
- At instant t the service uses the model of the next live mark. The marks are 22:01 on the previous evening, then 07:01, 08:01, 09:50 and 09:59.
- 08:01 is the user's decision, so that the 16:00 New York close has printed. The same one-minute rule applies to 22:01 and 07:01, because an hourly bar also closes exactly at those hours (user decision 1).
- **Blend (user decision 3).** After each mark the outgoing model hands over to the incoming one linearly over 15 minutes (09:50 to 09:59: over the 9-minute gap): `r_hat = (1 - w) r_out(x_t) + w r_in(x_t)`, both on the drivers visible at t. At a mark instant w = 0, so the replay match below is unchanged. Records carry `model_weights`.
- Data counts only if its event time is strictly before t (the bar's close time, not its start).

**Refit.** The models for the next session are fitted once that session's final daily bars are in the cache, about 16:40 Sydney (anchor + 30 minutes). This works as in Phase 0:
- the last 250 usable stock-days before the target;
- walk-forward CV alpha on the Phase 1 grid, 0.01 to 10000 in half decades, fixed in `config/live.py`;
- out-of-sample residuals cached between refits.

**Band.**
- The 80% offsets for each snapshot are calibrated exactly as in Phase 0: split-conformal quantiles of the model's own out-of-sample residuals over the last 250 days, per stock, with group and then in-sample fallbacks.
- Over the night they are interpolated in time:
  - zero at the anchor;
  - square-root growth to the 22:00 values;
  - linear between marks;
  - held after 09:59.
- At every mark the band is therefore the calibrated band for the open (decision 2).

**Fetching.**
- Hourly driver bars: 30 seconds after each :00 and :30 boundary, and at least every 10 minutes. The 08:01 tick fetches first, then computes.
- Delayed ASX quotes: every 5 minutes from the open until the final daily bar is in.
- Only bars newer than the cache are fetched, with a small overlap so revisions are picked up. Bars still in progress are never written.
- If a fetch fails, the last good data is kept, staleness is flagged, and after 3 failed ticks in a row the service backs off for 15 minutes.

## Replay against Phase 0, and the grid change

**Replay.** The live path at the marks (`oracle/engine.py`) was compared with the Phase 0 backtest (`reports/output/predictions.csv`), using Phase 0's alpha grid.
- Sample: 16 sampled days, all 16 tickers, 1,260 stock-marks. It covers per-stock, group and in-sample band sources.
- Predictions match to 7e-14 bps and bands to 2e-12 bps.
- The exception is the two sessions after an early close (29 Dec 2025 and 2 Jan 2026), which differ by up to 19 bps. The live path anchors at the real 14:10 close, and Phase 0 used 16:10.
- `tests/test_live_engine.py` checks the match, and no look-ahead, on the cache.

**Phase 1 grid.** This is the full-year backtest with the 0.01 to 10000 grid, run as `uv run python -m backtest.run --offline --grid phase1 --out reports/output/phase1_grid`. Phase 0's grid and published results are unchanged.

| snapshot | MAE bps, Phase 0 grid → Phase 1 grid | 80% coverage |
|---|---|---|
| 22:00 (low confidence) | 79.21 → 79.35 | 80.2% → 80.3% |
| 07:00 | 68.63 → 68.63 | 80.2% → 80.2% |
| 08:00 | 68.60 → 68.62 | 80.6% → 80.5% |
| 09:59 | 67.88 → 67.89 | 80.4% → 80.5% |

RMSE, R² and hit rate move by at most 0.13 bps, 0.002 and 1 point. The model still beats the adjusted previous close by 12.3 bps at 08:00 (t = -9.0).

Fits still reach the grid edges:
- 25% of 22:00 fits pick 10000;
- 9 to 15% of morning fits pick 0.01.

These edges are the intercept-only and OLS limits, so a wider grid could change little.

**Backfill.** These are the replayed mornings in the charts: 7 to 18 Dec 2026, 10 mornings, 15 stocks, n = 150.
- MAE is 68.0 bps at 08:01 and 68.1 at 09:59, against 82.9 for the adjusted previous close.
- Band coverage is 76%. That is a small sample, and on 15 Dec most stocks opened below the line together, a market-wide move with no SPI to see it.

## Delayed or approximate

- **Daytime ASX prices are delayed about 20 minutes** (free Yahoo data) and are labelled `delayed`. Live, the handover to the real open therefore happens about 20 minutes after the open, and the fair price holds until then. Real-time prices would be a paid-data decision.
- **No SPI 200 futures** (see CLAUDE.md). The overnight index signal is ES=F plus AUD/USD and the US listings. Market-wide moves on the ASX open are partly missed.
- **Yahoo's open is approximate.** It is not guaranteed to be the auction price, so the chart's "real open" carries that caveat.
- **No intraday stock bars in the cache.** In a replay, the daytime oracle is the open print, not a moving price.
- **The `^AXJO` band is tiny.** Yahoo's index open is close to the previous close by construction, so the index row is not a useful oracle.

## Known issues

1. **Upcoming dividends live.** Yahoo does not reliably give a dividend's amount before its ex-date.
   - The live service reads `data/corporate_actions.csv` (columns `ticker,ex_date,dividend,split_ratio`), which you fill in by hand.
   - Without an entry, an ex-dividend morning is not adjusted (`dividend_source: none`), so the fair price will be about one dividend too high.
   - Replays use the cached ex-date amounts, which is allowed because they are announced in advance.
2. **Splits.** The cache was downloaded already split-adjusted. After a future split, the appended bars would be on a different scale, and that ticker's cache needs a one-off re-download. The anchor itself can be rescaled through `split_ratio` in the manual file.
3. **The model switches at marks** (resolved by the blend, user decision 3). Largest one-minute move per stock-mark from the mark to 16 minutes after it, 12 replayed target sessions, 720 stock-marks (`uv run python -m oracle.blend_stats`):

   | handover | unblended: median / p90 / max bps | blended: median / p90 / max bps |
   |---|---|---|
   | all | 0.79 / 8.20 / 79.61 | 0.05 / 0.55 / 5.31 |
   | 22:01 | 2.72 / 19.77 / 79.61 | 0.18 / 1.32 / 5.31 |
   | 07:01 | 1.51 / 7.47 / 68.79 | 0.10 / 0.50 / 4.59 |
   | 08:01 | 1.42 / 7.69 / 59.38 | 0.09 / 0.51 / 3.96 |
   | 09:50 | 0.00 / 0.00 / 0.00 | 0.00 / 0.00 / 0.00 |

   The 09:50 and 09:59 models see the same bars, so that handover never stepped. The minute before each mark, where the bar closing on the hour becomes visible, is a driver move and is not smoothed (up to 125 bps at 08:00 on a big US close). `tests/test_model_blend.py` caps every one-minute move at the drivers' own move plus the model gap divided by the blend length.
4. **The 08:01 mark depends on Yahoo publishing the 08:00 bar within about 30 seconds.** If it is late, that mark misses the close. The record's `drivers_asof` shows which bar was used.
5. **Early-close anchors.** After an early close, the live path anchors at 14:10, but its training rows (built by the Phase 0 code) still use 16:10 for those two days a year.
6. **Corrections are not refitted.** Yahoo corrections that arrive after the 16:40 final fetch are picked up by the next fetch, but the night's models are not refitted.
7. **US holidays and half days are not modelled in the staleness check.** On a US holiday, BHP and RMD may be flagged stale.
8. **The 2027 holidays follow the usual rules.** Check them against ASX's published 2027 calendar, Anzac Day especially. The calendar raises an error after 2027 rather than guessing.
9. **The service runs in the foreground.** Nothing starts it at login. Windows Task Scheduler would do that; the user left it for later (decision 5).

## Decisions made (2026-12-20)

1. 22:01 and 07:01 marks kept, same one-minute rule as 08:01.
2. Calibrated band shape kept.
3. Blend between models over about 15 minutes after each mark (done, see known issue 3).
4. Hand-kept `data/corporate_actions.csv` with the `dividend_source` flag kept. No paid dividend source.
5. Task Scheduler auto-start left for later.

Paid data and services are ruled out for good (CLAUDE.md), so item 5 of the original list below is closed: free proxies stay.

## Decisions needed (as asked at the end of Phase 1)

1. **22:01 and 07:01 marks.** I extended the 08:01 rule (one minute after the hour) to the 22:00 and 07:00 marks. Is that OK, or should they stay on the hour?
2. **Band shape.** Currently the band is zero at the close, grows to the calibrated 22:00 band, then follows the calibrated open-band per mark. The alternative is pure diffusion: grow monotonically to the morning band.
3. **Smoothing model switches** (known issue 3). Blend the snapshot models' coefficients in time, or leave the steps as they are.
4. **Dividends for live.** Maintain `data/corporate_actions.csv` by hand, or accept unadjusted ex-dividend mornings. A reliable automatic source of upcoming dividend amounts would probably be a paid feed.
5. **Real-time daytime prices and SPI futures** remain paid-data decisions. Nothing was added.
