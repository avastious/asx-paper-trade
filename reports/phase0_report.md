# Phase 0 report: overnight fair price vs real ASX opens

Generated from `uv run python -m backtest.run` on cached Yahoo data downloaded 2026-12-20 (yfinance 1.9.0). The full outputs (CSVs, charts, `summary.md`) are in `reports/output/`, which git ignores.

## Verdict (short)

- **From 07:00 Sydney onwards, the overnight model clearly beats both baselines.** Over all days, MAE falls from 81.0 bps (dividend-adjusted previous close) to 68.4 bps at 07:00 and 67.6 bps at 09:59. Out-of-sample R² against "no move" is 0.29 to 0.32, and the direction hit rate is 64%. The improvement over the previous close is about 13 bps per stock-day (t ≈ -8.5, from day-level paired differences over 257 days). The improvement over the index-only baseline is about 8 bps (t ≈ -9).
- **At 22:00 the model is no better than the baselines** (80.2 vs 81.0 bps; t = -0.65). Most of the overnight information arrives during the US session, after 22:00 Sydney.
- **The gain is concentrated in a few stocks.** BHP (-57 bps MAE vs previous close) and RMD (-47) gain through their US listings, WDS (-28) through oil, and RIO (-24) and FMG (-11) through the commodity complex. For the four big banks, WES, WOW, CSL and TLS, the model is within about 0 to 4 bps of the previous close and does not beat the index-only baseline. TLS is slightly worse than the previous close.
- **The 80% bands are too narrow.** Coverage is 73 to 76%, not 80%, because they come from in-sample residuals and opening gaps have fat tails.
- **The dividend adjustment matters a lot on ex-dates.** There, the raw previous close misses by 213 bps MAE; the adjusted close misses by 101 bps.
- **Without SPI futures this is a lower bound** on what a proper overnight model could do. See the caveats.

## Method

**Universe.** The 15 stocks are CBA, NAB, WBC, ANZ, BHP, RIO, FMG, CSL, WDS, WES, WOW, MQG, GMG, TLS and RMD (`.AX`), plus `^AXJO`, which is reported separately. The data is 2 years of Yahoo daily bars (2024-12-18 to 2026-12-18; `auto_adjust=False`, with actions).

**Drivers (hourly, Yahoo).** ES=F, AUDUSD=X, HG=F, GC=F and CL=F, plus the US listings BHP and RMD. Every timestamp is converted to UTC on ingest.

**Trading calendar.** The ASX trading days are the days with a `^AXJO` daily bar. D is the target day, and prev(D) is the previous ASX trading day. A stock-day is kept only if the stock also traded on prev(D).

**Instants.** All instants are Sydney wall-clock times converted to UTC with `zoneinfo`, so daylight saving in both Sydney and New York is handled by the tz database.
- Anchor: 16:10 Sydney on prev(D), the official close.
- Snapshots: 22:00 Sydney on prev(D); 07:00, 08:00, 09:50 and 09:59 Sydney on D.

**Target.** `y_D = log(open_D / adj_prev_close_D)`, where `adj_prev_close_D = prev_close / split_ratio_D - dividend_D`. The dividend is Yahoo's cash amount on the ex-date; franking credits are ignored. Yahoo's OHLC history is already split-adjusted, so the pipeline does not apply splits a second time. No splits occurred in the universe over the window: the split logic is unit-tested but never exercised on real data.

**Driver feature.** `log(level(snapshot) / level(anchor))`. Here level(t) is the close of the last hourly bar whose close time (bar start + 1h) is at or before t. If no bar has closed since the anchor, the feature is exactly 0.
- For BHP.AX and RMD.AX, the US listing's move is expressed in AUD: `r_US - r_AUDUSD`.
- Feature sets: ES, AUDUSD, HG, GC and CL for every stock, plus the own US listing for BHP and RMD.

**Methods.** Each method is expressed as a predicted log return from the adjusted previous close.

| method | definition |
|---|---|
| `model` | Rolling ridge regression of y on the snapshot's driver features. Features are standardised with the training window's own mean and std, then fitted with `Ridge(alpha=10)`, which has an intercept. Alpha is fixed (no CV) and was not tuned on the test period. |
| `index_only` | Rolling OLS with intercept of y on the ES=F log return (USD terms), anchor to snapshot. |
| `prev_close_adj` | Predicted open = dividend-adjusted previous close, so the predicted return is 0. |
| `prev_close_raw` | Predicted open = unadjusted previous close. The predicted return is `log(prev_close/adj_prev_close)`, which is above 0 on ex-dates and 0 otherwise. |

**Rolling window.** For each prediction day D, every method is fitted on the last 250 usable stock-days strictly before D. "Usable" means complete features and target, and not flagged by the data-quality check. Predictions start only once 250 such days exist.

**80% band.** The prediction plus the 10th and 90th percentiles of that training window's in-sample residuals. For the previous-close baselines, the residuals are simply the window's actual returns, minus the offset in the raw case.

**No look-ahead.** A unit test perturbs every hourly bar that closes after the snapshot, and every daily price for D and later, for all 5 snapshots. It asserts that the prediction and band for D are unchanged. A control test confirms that perturbing a bar that closed before the snapshot does change the prediction.

**Metrics.** These are pooled over stock-days, with errors as log returns in bps.
- MAE and RMSE.
- **R² vs zero**: `1 - SSE(method) / SSE(predict 0 from the adjusted previous close)`. This is out-of-sample and not centred on the mean, so `prev_close_adj` scores 0 by definition.
- **Hit rate**: the share of days where sign(pred) = sign(actual). Days where the actual move is 0 (169 of 3,838 per snapshot) or the prediction is 0 are excluded. The previous-close baselines therefore have no hit rate, except `prev_close_raw` on ex-dates.
- **Coverage**: the share of actuals inside the 80% band.

**Day types.** Ex-div means D is an ex-date. Monday means D is a Monday. Post-holiday means at least one weekday lies between prev(D) and D, as on the Tuesday after Easter. Normal means none of these. A day can belong to more than one type.

## Evaluation sample

- Out-of-sample dates: **2025-12-16 to 2026-12-18**, which is 257 ASX trading days. The first 250 days, from 2024-12-19, are training only.
- Clean sample: **3,838 stock-days per snapshot per method**, across 15 stocks with about 256 each. Every method is scored on the same rows.
- Split sizes per snapshot: normal 3,015; ex-div 32; Monday 735; post-holiday 75.
- Including flagged days: 3,850.

## Headline results (15 stocks, flagged days excluded)

### All days: MAE (bps) and direction hit rate

| snapshot | model MAE | index-only MAE | prev close (adj) MAE | prev close (raw) MAE | model hit | index-only hit | model R² | index-only R² | model 80% cov. |
|---|---|---|---|---|---|---|---|---|---|
| 22:00 | 80.2 | 80.3 | 81.0 | 81.9 | 55.5% | 54.0% | 0.040 | 0.021 | 75.1% |
| 07:00 | 68.4 | 76.3 | 81.0 | 81.9 | 64.5% | 60.1% | 0.288 | 0.110 | 74.3% |
| 08:00 | 68.4 | 76.3 | 81.0 | 81.9 | 64.4% | 60.0% | 0.288 | 0.109 | 74.2% |
| 09:50 | 67.6 | 75.9 | 81.0 | 81.9 | 64.3% | 59.8% | 0.315 | 0.125 | 73.7% |
| 09:59 | 67.6 | 75.9 | 81.0 | 81.9 | 64.3% | 59.8% | 0.315 | 0.125 | 73.7% |

The RMSE for the model and the adjusted previous close is 118.1 / 120.5 bps at 22:00, 101.7 / 120.5 at 07:00 and 99.7 / 120.5 at 09:59.

The 09:50 and 09:59 results are identical by construction. Sydney's UTC offset is a whole number of hours, so no hourly bar (closing on :00 or :30 UTC) can close between 09:50 and 09:59 Sydney. Hourly data cannot use the last minutes before the open; that needs tick or minute data, or SPI. 07:00 and 08:00 are almost identical because little trades between them: the US cash session is closed, and ES is quiet or halted.

### Ex-dividend days (n = 32 per snapshot; small sample)

| snapshot | model | index-only | prev close (adj) | prev close (raw) | model hit | index-only hit | raw hit |
|---|---|---|---|---|---|---|---|
| 22:00 | 105.9 | 105.0 | 101.1 | 212.7 | 53.1% | 43.8% | 43.8% |
| 07:00 | 87.1 | 102.3 | 101.1 | 212.7 | 62.5% | 53.1% | 43.8% |
| 09:59 | 81.4 | 99.7 | 101.1 | 212.7 | 65.6% | 50.0% | 43.8% |

The dividend adjustment cuts the error on ex-dates by about 110 bps (MAE 213 to 101). On ex-dates, the raw previous close has the wrong sign 56% of the time. Ex-days have larger residual errors than normal days even after the adjustment (MAE 101 vs 82 bps for the adjusted close). Two likely reasons are that franking credits are ignored and that Yahoo's dividend amounts or dates may be off. With n = 32 these numbers are noisy.

### Mondays (n = 735 per snapshot)

| snapshot | model | index-only | prev close (adj) | prev close (raw) | model hit | index-only hit |
|---|---|---|---|---|---|---|
| 22:00 | 71.7 | 70.3 | 73.1 | 74.0 | 55.7% | 56.4% |
| 07:00 | 67.8 | 72.7 | 73.1 | 74.0 | 62.7% | 59.1% |
| 09:59 | 65.8 | 71.6 | 73.1 | 74.0 | 61.2% | 58.1% |

For Monday targets, the 22:00 snapshot is Friday evening, and the morning snapshots see Friday's US session. ES reopens on Sunday at 18:00 New York time. While Sydney is on AEDT, that is 09:00 or 10:00 Sydney, so the first new ES bar closes at 10:00 or 11:00, after the 09:59 snapshot. While Sydney is on AEST, the reopen is at 08:00 Sydney, so one or two ES bars have closed by 09:59. Weekend news is therefore barely captured.

### Normal and post-holiday days (MAE in bps)

| snapshot | normal: model | normal: index-only | normal: prev adj | post-hol.: model | post-hol.: index-only | post-hol.: prev adj |
|---|---|---|---|---|---|---|
| 22:00 | 81.4 | 82.1 | 82.4 | 100.1 | 89.5 | 85.6 |
| 07:00 | 68.3 | 77.0 | 82.4 | 67.7 | 68.8 | 85.6 |
| 09:59 | 67.7 | 76.6 | 82.4 | 72.2 | 72.5 | 85.6 |

Post-holiday days number only 75 stock-days, which is about 5 dates. On those days the model and index-only perform about equally at 07:00 and 09:59, and the model is worse than the previous close at 22:00.

### With flagged days included (all days)

The flagged rows make almost no difference. With them included, the MAE at 22:00, 07:00 and 09:59 is 80.0 / 68.3 / 67.4 bps for the model, against 80.7 for the adjusted previous close. Only 12 stock-days per snapshot in the evaluation period are flagged.

### Paired significance (day-level)

This test takes each day's average |error| difference across stocks, then a t-statistic over the 257 days. Averaging across stocks first is necessary because stocks on the same day share the same shock. Negative values mean the model is better.

| snapshot | model − prev close (adj), bps | t | model − index-only, bps | t |
|---|---|---|---|---|
| 22:00 | -0.7 | -0.65 | -0.1 | -0.18 |
| 07:00 | -12.6 | -8.53 | -7.9 | -9.06 |
| 08:00 | -12.6 | -8.47 | -7.9 | -8.95 |
| 09:50 | -13.4 | -8.61 | -8.3 | -9.36 |
| 09:59 | -13.4 | -8.61 | -8.3 | -9.36 |

### By stock at 09:59 (MAE in bps)

| stock | model | index-only | prev close (adj) | model gain vs prev adj |
|---|---|---|---|---|
| BHP | 79.5 | 120.1 | 136.9 | 57.4 |
| RMD | 71.0 | 115.9 | 117.5 | 46.5 |
| WDS | 76.9 | 107.5 | 104.6 | 27.7 |
| RIO | 89.3 | 100.5 | 113.3 | 24.0 |
| GMG | 84.9 | 84.7 | 98.9 | 14.0 |
| FMG | 75.2 | 75.6 | 86.2 | 11.0 |
| MQG | 64.9 | 64.0 | 73.3 | 8.4 |
| CBA | 57.5 | 57.6 | 61.5 | 4.0 |
| CSL | 80.1 | 79.0 | 82.8 | 2.7 |
| NAB | 64.0 | 63.8 | 66.2 | 2.2 |
| WES | 58.3 | 58.0 | 60.4 | 2.1 |
| WBC | 58.9 | 58.2 | 60.5 | 1.6 |
| ANZ | 58.2 | 57.8 | 59.1 | 0.9 |
| WOW | 56.6 | 57.5 | 56.9 | 0.3 |
| TLS | 38.1 | 37.7 | 36.7 | -1.4 |

### ^AXJO

The index is not usable as a target from Yahoo. In 232 of 244 clean days, Yahoo's ^AXJO "open" equals the previous close exactly. The index's first print is computed before most stocks have opened, and 13 of 508 index days are flagged as well. On this data, the previous close "wins" (MAE 2.8 bps) trivially. The ^AXJO results in `reports/output/metrics_axjo_clean.csv` should be ignored.

## Data caveats

1. **No SPI 200 futures.** Yahoo has no SPI data, so ES=F, AUD/USD and the US listings stand in as overnight index proxies. SPI trades overnight and in the pre-open, and it is the natural driver for the ASX open, so these results are probably a lower bound. A real SPI feed is a paid-data decision for you.
2. **Yahoo's open may not be the official auction price.** A day is flagged if any of these holds: the open is missing; the open is outside the day's low/high; volume is zero; or the open equals the previous close exactly while |log(close/prev close)| > 2%. That flagged 17 stock-days across the 15 stocks over 2 years (12 in the evaluation period) and 13 ^AXJO days. Flagged days are excluded from training and from the headline metrics, and the numbers including them are shown above. The check cannot catch an open that is plausible but wrong.
3. **Franking credits are ignored.** The ex-date adjustment subtracts only the cash dividend, which may contribute to the larger errors on ex-dates. Dividends come from Yahoo and were not checked against ASX announcements.
4. **About one year out of sample.** The daily history is 2 years and the window takes 250 days, so the evaluation covers 257 days (2025-12-16 to 2026-12-18), with only 32 ex-dividend and about 75 post-holiday stock-days. Yahoo's hourly data actually reached back further than the daily history, so the binding limit here was the 2-year daily download.
5. **Hourly granularity, with conservative bar close times.** A bar counts as closed at start + 1h. For US-listed stocks, the last bar of the day starts at 15:30 New York time and really ends at 16:00, but it is treated as closing at 16:30. This delays the final half hour of BHP/RMD trading by 30 minutes. In the southern summer, this means the 08:00 Sydney snapshot does not yet see the close. The 09:50 vs 09:59 difference cannot be measured with hourly bars.
6. **The bands are calibrated in-sample**, so they under-cover (73 to 76% vs the 80% target).
7. **Ridge alpha is fixed** at 10 on standardised features, which is light shrinkage with 250 rows. It was not tuned; tuning it on the evaluation period would be look-ahead.
8. The ASX open is staggered by ticker group (about 10:00 to 10:10). The target is the day's Yahoo open whatever its exact time.

## Reproduce

```
uv run pytest                      # 59 tests, no network
uv run python -m backtest.run      # uses data/ cache; add --refresh to re-download
```
