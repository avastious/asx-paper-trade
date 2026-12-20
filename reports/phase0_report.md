# Phase 0 report: overnight fair price vs real ASX opens

Generated from `uv run python -m backtest.run --offline` on cached Yahoo data downloaded 2026-12-20 (yfinance 1.9.0). Nothing was re-downloaded for this revision. The full outputs (CSVs, charts, `summary.md`) are in `reports/output/`, which git ignores.

**Revision 2 (cleanup pass).** This version makes three changes to the method and one to the report. Every table shows **before → after**, where "before" is the first Phase 0 run (commit 180dbcd).
1. **US-listing close timing.** The last hourly bar of a NYSE day now closes at 16:00 New York, not 16:30, so the 08:00 Sydney snapshot can see the BHP and RMD close.
2. **Ridge alpha by walk-forward CV.** Alpha is now chosen inside each 250-day training window, replacing the fixed value of 10.
3. **80% bands calibrated on out-of-sample residuals.** They used to come from in-sample residuals.
4. **22:00 labelled low confidence.**

## Verdict (short)

- **The bands now cover 80%.** Before, coverage was 73.7 to 75.1%. Calibrating on past out-of-sample residuals brings the model to 80.2 to 80.6% at every snapshot, and the baselines to 79.4 to 81.0%. This was the main defect of the first run, and it is fixed.
- **From 07:00 onwards the model still clearly beats both baselines, and point accuracy is essentially unchanged.** The model's MAE is 68.6 bps at 07:00 and 08:00 (it was 68.4) and 67.9 at 09:59 (it was 67.6). The adjusted previous close is at 81.0 bps and the index-only baseline at 76.3 to 75.9. The model's gain is 12.3 to 13.1 bps per stock-day over the previous close (t ≈ -9) and 7.7 to 8.0 bps over index-only (t ≈ -8.8).
- **The US-close fix is correct but changes the totals very little.** It changes only BHP and RMD. In the southern summer (AEDT with New York on EST), their 08:00 MAE falls from 77.2 to 76.3 bps. In the mismatched-DST weeks, their 07:00 MAE falls from 70.4 to 68.2. Across all 15 stocks the effect is -0.05 bps (t ≈ -0.8). The last half hour of US trading carries little extra information beyond what the 15:30 New York level already shows.
- **CV alpha helps at 22:00 and costs a little in the morning.** At 22:00, CV picks heavy shrinkage (alpha ≥ 100 in 89% of fits). The 22:00 model now beats the previous close by 1.8 bps (t = -2.4, before t = -0.65) and index-only by 1.2 bps (t = -2.1). From 07:00, CV costs about 0.3 bps of MAE against a fixed alpha of 10 (t ≈ 1.0 to 1.6, not significant). On the 32 ex-dividend stock-days it costs about 6 bps (see below).
- **22:00 is low confidence.** 22:00 Sydney is 06:00 to 08:00 New York, before the 09:30 US cash open. Only futures and FX have moved, and the US listings have not traded at all. The 22:00 model is only 1.8 bps better than the previous close (79.2 vs 81.0 MAE, R² 0.05).
- **The gain is still concentrated** in BHP, RMD, WDS, RIO, GMG and FMG. For the big four banks, WES, WOW, CSL and TLS, the model is within 0 to 3 bps of the previous close.
- **Without SPI futures this is a lower bound.** See the caveats.

## Method

**Universe.** The 15 stocks are CBA, NAB, WBC, ANZ, BHP, RIO, FMG, CSL, WDS, WES, WOW, MQG, GMG, TLS and RMD (`.AX`), plus `^AXJO`, which is reported separately. The data is 2 years of Yahoo daily bars (2024-12-18 to 2026-12-18; `auto_adjust=False`, with actions).

**Drivers (hourly, Yahoo).** ES=F, AUDUSD=X, HG=F, GC=F and CL=F, plus the US listings BHP and RMD. Every timestamp is converted to UTC on ingest.

**Trading calendar.** The ASX trading days are the days with a `^AXJO` daily bar. D is the target day, and prev(D) is the previous ASX trading day. A stock-day is kept only if the stock also traded on prev(D).

**Instants.** All instants are wall-clock times converted to UTC with `zoneinfo`, so the different daylight-saving dates of Sydney and New York come from the tz database.
- Anchor: 16:10 Sydney on prev(D), the official close.
- Snapshots: 22:00 Sydney on prev(D), which is **low confidence**; 07:00, 08:00, 09:50 and 09:59 Sydney on D.

**Target.** `y_D = log(open_D / adj_prev_close_D)`, where `adj_prev_close_D = prev_close / split_ratio_D - dividend_D`. The dividend is Yahoo's cash amount on the ex-date; franking credits are ignored. Yahoo's OHLC history is already split-adjusted, so splits are not applied a second time. No splits occurred in the window.

**Driver feature.** `log(level(snapshot) / level(anchor))`. Here level(t) is the close of the last hourly bar whose close time is at or before t. If no bar has closed since the anchor, the feature is exactly 0.
- *Bar close time.* Yahoo labels a bar by its start time, so the close time is start + 1h. **New:** for the US listings it is capped at the 16:00 America/New_York session close, which the code gets through zoneinfo. The last NYSE bar starts at 15:30 and ends at 16:00, not 16:30. On the cached data, exactly the 723 bars that start at 15:30 are affected. Half-day sessions (13:00 close, 8 days) keep the conservative start + 1h.
- *What this means for the 08:00 snapshot.* There are three DST regimes:
  - AEDT with EST (November to early March): 16:00 New York is exactly 08:00 Sydney.
  - AEDT with EDT (mid March to early April, and October): it is 07:00 Sydney.
  - AEST with EDT (April to October): it is 06:00 Sydney.
  - AEST with EST never happens.
- Before the fix, the 08:00 snapshot missed the close in the first regime, and 07:00 missed it in the second. In the first regime there is zero slack: the close is visible at 08:00 only because a bar that closes exactly at the snapshot instant counts as visible. That convention is unchanged from revision 1; see the caveats.
- For BHP.AX and RMD.AX, the US listing's move is expressed in AUD: `r_US - r_AUDUSD`.
- Feature sets: ES, AUDUSD, HG, GC and CL for every stock, plus the own US listing for BHP and RMD.

**Methods.** Each method is expressed as a predicted log return from the adjusted previous close.

| method | definition |
|---|---|
| `model` | Rolling ridge regression of y on the snapshot's driver features. Features are standardised with the training window's own mean and std, with an unpenalised intercept. **New:** alpha is chosen by walk-forward CV *inside each training window* (details below). Before, it was fixed at 10. |
| `index_only` | Rolling OLS with intercept of y on the ES=F log return (USD terms), anchor to snapshot. |
| `prev_close_adj` | Predicted open = dividend-adjusted previous close, so the predicted return is 0. |
| `prev_close_raw` | Predicted open = unadjusted previous close. The predicted return is `log(prev_close/adj_prev_close)`, which is above 0 on ex-dates and 0 otherwise. |

**Rolling window.** For each prediction day D, every method is fitted on the last 250 usable stock-days strictly before D. "Usable" means complete features and target, and not flagged by the data-quality check.

**Ridge alpha (new).**
- The grid is 0.1, 0.316, 1, 3.16, 10, 31.6, 100, 316 and 1000 (log-spaced).
- The 250 training rows, in time order, are split into 5 expanding walk-forward folds with the sklearn `TimeSeriesSplit` layout. Each validation block of 41 days lies strictly after its training rows, and the first fold trains on 45 days. Every fold standardises with its own training mean and std.
- The chosen alpha minimises the pooled squared validation error, and the model is then refitted on all 250 rows with it. Exact ties go to the larger alpha.
- The selection is redone for every prediction day. It uses a closed-form SVD solution (tested equal to sklearn `Ridge`), so there is no need to refit only every N days.
- Nothing from D or later can enter. A unit test perturbs targets and features from D onwards and checks that the chosen alpha, prediction and band for D are unchanged. Another test checks that rows before the window have no effect.

**80% band (new).**
- The band for day D is the prediction plus offsets taken from the method's own out-of-sample residuals (actual − prediction) at the same snapshot. Only residuals realised on days strictly before D count, within the last 250 trading days, and flagged days are excluded. A residual for day d < D is known at d's open, which is before every snapshot for D.
- The offsets are empirical 10%/90% quantiles with the split-conformal rank correction. The lower edge is the ⌊0.1(n+1)⌋-th smallest residual and the upper edge the ⌈0.9(n+1)⌉-th.
- The pool is the stock's own residuals once it has at least 60. Before that, it is its group's residuals (banks/financials: CBA, NAB, WBC, ANZ, MQG; resources: BHP, RIO, FMG, WDS; other: CSL, WES, WOW, GMG, TLS, RMD) once the group has 60. Before that, the in-sample band is kept.
- Per stock was chosen in advance, because residual scale differs about 2× across stocks (TLS against BHP or GMG). A group-only variant gives the same pooled coverage but a wider spread across stocks (72 to 95% at 08:00, against 76 to 88%).
- The same calibration is applied to every method, baselines included.

**No look-ahead.** Unit tests check that the prediction and band for D are unchanged under each of these perturbations, for all 5 snapshots:
- every hourly bar that closes after the snapshot;
- every daily price for D and later;
- every later target, for the alpha choice;
- every residual from D onwards, for band calibration.

Control tests confirm that perturbing earlier data does change the result. The US-close tests check, in all three DST regimes and on both US transition days, that the 16:00 close is visible at 08:00 Sydney, is not visible one minute before 16:00 New York, and is not visible to the 22:00 snapshot of the previous evening.

**Metrics.** These are pooled over stock-days, with errors as log returns in bps.
- MAE and RMSE.
- **R² vs zero**: `1 - SSE(method) / SSE(predict 0)`. This is out-of-sample and not centred on the mean.
- **Hit rate**: the share of days where sign(pred) = sign(actual). Days where either is 0 are excluded.
- **Coverage**: the share of actuals inside the 80% band.

**Day types.** Ex-div means D is an ex-date. Monday means D is a Monday. Post-holiday means at least one weekday lies between prev(D) and D. Normal means none of these. A day can belong to more than one type.

## Evaluation sample

The sample is the same as before.
- Out-of-sample dates: **2025-12-16 to 2026-12-18**, which is 257 ASX trading days.
- Clean sample: **3,838 stock-days per snapshot per method**, across 15 stocks. Every method is scored on the same rows.
- Split sizes per snapshot: normal 3,015; ex-div 32; Monday 735; post-holiday 75. Including flagged days: 3,850.
- Band sources per snapshot (model): 2,938 per-stock, 710 group-pooled and 190 in-sample. The in-sample rows are roughly the first 13 evaluation days, and the group-pooled rows the next ~50.

## Headline results (15 stocks, flagged days excluded)

### All days: model, before → after

| snapshot | model MAE | model RMSE | model R² | model hit | model 80% cov. |
|---|---|---|---|---|---|
| 22:00 (low confidence) | 80.2 → 79.2 | 118.1 → 117.3 | 0.040 → 0.052 | 55.5% → 55.2% | 75.1% → 80.2% |
| 07:00 | 68.4 → 68.6 | 101.7 → 102.4 | 0.288 → 0.277 | 64.5% → 64.2% | 74.3% → 80.2% |
| 08:00 | 68.4 → 68.6 | 101.6 → 102.4 | 0.288 → 0.277 | 64.4% → 63.6% | 74.2% → 80.6% |
| 09:50 | 67.6 → 67.9 | 99.7 → 100.4 | 0.315 → 0.305 | 64.3% → 63.6% | 73.7% → 80.4% |
| 09:59 | 67.6 → 67.9 | 99.7 → 100.4 | 0.315 → 0.305 | 64.3% → 63.6% | 73.7% → 80.4% |

### All days: baselines (point metrics unchanged; coverage before → after)

| snapshot | index-only MAE | index-only RMSE | index-only R² | index-only hit | index-only cov. | prev adj MAE / RMSE | prev adj cov. | prev raw MAE | prev raw cov. |
|---|---|---|---|---|---|---|---|---|---|
| 22:00 (low confidence) | 80.3 | 119.2 | 0.021 | 54.0% | 75.7% → 81.0% | 81.0 / 120.5 | 75.9% → 79.8% | 81.9 | 76.0% → 79.4% |
| 07:00 | 76.3 | 113.6 | 0.110 | 60.1% | 73.8% → 80.0% | 81.0 / 120.5 | 75.9% → 79.8% | 81.9 | 76.0% → 79.4% |
| 08:00 | 76.3 | 113.7 | 0.109 | 60.0% | 73.8% → 80.0% | 81.0 / 120.5 | 75.9% → 79.8% | 81.9 | 76.0% → 79.4% |
| 09:50 | 75.9 | 112.7 | 0.125 | 59.8% | 73.6% → 79.7% | 81.0 / 120.5 | 75.9% → 79.8% | 81.9 | 76.0% → 79.4% |
| 09:59 | 75.9 | 112.7 | 0.125 | 59.8% | 73.6% → 79.7% | 81.0 / 120.5 | 75.9% → 79.8% | 81.9 | 76.0% → 79.4% |

The baselines' point predictions do not depend on the US listings or on ridge alpha, so only their coverage changes.

The 09:50 and 09:59 results are identical by construction. Sydney's UTC offset is a whole number of hours, so no hourly bar can close between 09:50 and 09:59 Sydney. 07:00 and 08:00 differ only through the bars that close in that hour. After the fix, in the southern summer, that hour includes the NYSE close.

### Attribution of the model changes (all days, MAE in bps)

| snapshot | before | timing fix only (alpha fixed at 10) | after (timing fix + CV alpha) |
|---|---|---|---|
| 22:00 (low confidence) | 80.2 | 80.2 | 79.2 |
| 07:00 | 68.4 | 68.3 | 68.6 |
| 08:00 | 68.4 | 68.3 | 68.6 |
| 09:59 | 67.6 | 67.6 | 67.9 |

Day-level paired differences, after against timing-fix-only (negative means CV helps): 22:00 -1.05 bps (t = -2.07); 07:00 +0.30 (t = 1.14); 08:00 +0.26 (t = 1.01); 09:59 +0.32 (t = 1.63).

**US-close fix, BHP and RMD only** (model MAE, alpha fixed at 10 to isolate the fix):

| snapshot | DST regime (Sydney/NY) | before | after fix |
|---|---|---|---|
| 07:00 | AEDT/EDT (Mar, Oct) | 70.4 | 68.2 |
| 08:00 | AEDT/EST (Nov to Mar) | 77.2 | 76.3 |
| 08:00 | AEDT/EDT | 68.5 | 68.3 |
| 08:00 | AEST/EDT (Apr to Oct) | 76.4 | 76.4 |

The regimes cover about 179, 78 and 254 BHP/RMD stock-days respectively. In the southern summer, BHP/RMD's 08:00 MAE now equals its 09:59 MAE (76.3), which was the point of the fix.

**Chosen alpha** (share of model fits, all stocks):

| snapshot | 0.1 | 0.32 | 1 | 3.2 | 10 | 32 | 100 | 316 | 1000 |
|---|---|---|---|---|---|---|---|---|---|
| 22:00 | 0.5% | 0.1% | 0.2% | 0.3% | 1.5% | 8.5% | 25.5% | 21.5% | 41.8% |
| 07:00 | 9.6% | 0.7% | 2.2% | 7.0% | 22.0% | 22.3% | 15.5% | 9.3% | 11.3% |
| 08:00 | 10.7% | 0.8% | 2.6% | 6.8% | 20.8% | 22.2% | 15.2% | 9.1% | 11.7% |
| 09:59 | 15.2% | 1.0% | 2.9% | 9.6% | 22.7% | 19.6% | 11.9% | 6.3% | 10.8% |

The median alpha at 08:00 differs by stock:
- 1000 for TLS;
- 316 for CSL and WOW;
- 32 for ANZ, CBA, WBC, RIO, FMG, WDS and WES;
- 10 for NAB, BHP, RMD and GMG;
- 3.2 for MQG.

42% of 22:00 fits sit at the top of the grid (1000), which suggests that at 22:00 almost no shrinkage is too much. 10 to 15% of morning fits sit at the bottom (0.1). The grid was fixed in advance and was not widened after seeing these results.

**Band coverage by source** (model, 08:00): per-stock 82.8% (n = 2,938); group-pooled 71.8% (n = 710); in-sample fallback 78.9% (n = 190). The group-pooled rows fall between 5 January and 18 March 2026, a more volatile stretch. The model's mean absolute error was 82 bps there, against 66 later, and even the in-sample band covered only 66% on those rows (76% later). So the shortfall looks like a period effect: the trailing residuals lagged a rise in volatility. It does not look like a pooling effect. Per-stock coverage at 08:00 ranges from 76% (CSL) to 83% (CBA, FMG, WDS). With in-sample bands the range was 72 to 78%.

### Ex-dividend days (n = 32 per snapshot; small sample)

| snapshot | model | index-only | prev close (adj) | prev close (raw) | model hit | index-only hit | raw hit | model cov. |
|---|---|---|---|---|---|---|---|---|
| 22:00 (low confidence) | 105.9 → 105.1 | 105.0 | 101.1 | 212.7 | 53.1% → 46.9% | 43.8% | 43.8% | 59.4% → 71.9% |
| 07:00 | 87.1 → 94.0 | 102.3 | 101.1 | 212.7 | 62.5% → 59.4% | 53.1% | 43.8% | 65.6% → 71.9% |
| 08:00 | 85.1 → 89.2 | 100.8 | 101.1 | 212.7 | 56.2% → 56.2% | 50.0% | 43.8% | 65.6% → 71.9% |
| 09:59 | 81.4 → 87.3 | 99.7 | 101.1 | 212.7 | 65.6% → 59.4% | 50.0% | 43.8% | 65.6% → 71.9% |

- **The two changes push ex-day errors in opposite directions.** The timing fix alone takes the 08:00 ex-day MAE from 85.1 to 82.1. CV alpha then adds about 6 bps at 07:00 to 09:59. With n = 32, this is within noise (one large miss moves the MAE by about 3 bps), but it is worth watching.
- **The model still beats both baselines on ex-days from 07:00.**
- **Bands under-cover on ex-days (72%).** The calibration pools all days, and ex-days have larger residuals, probably from franking and from Yahoo's dividend data.
- **The dividend adjustment itself is unchanged.** It cuts the error on ex-dates from 213 to 101 bps.

### Mondays (n = 735 per snapshot)

| snapshot | model | index-only | prev close (adj) | prev close (raw) | model hit | index-only hit | model cov. |
|---|---|---|---|---|---|---|---|
| 22:00 (low confidence) | 71.7 → 72.0 | 70.3 | 73.1 | 74.0 | 55.7% → 54.9% | 56.4% | 81.2% → 84.9% |
| 07:00 | 67.8 → 67.5 | 72.7 | 73.1 | 74.0 | 62.7% → 60.9% | 59.1% | 76.9% → 81.4% |
| 08:00 | 67.8 → 67.5 | 72.6 | 73.1 | 74.0 | 62.1% → 60.2% | 59.2% | 76.5% → 82.0% |
| 09:59 | 65.8 → 65.7 | 71.6 | 73.1 | 74.0 | 61.2% → 60.2% | 58.1% | 76.7% → 82.7% |

Model RMSE on Mondays is 115.8 → 117.8 at 22:00, 106.0 → 107.3 at 07:00 and 102.0 → 103.0 at 09:59. Mondays slightly over-cover, because Monday gaps are a little smaller than the all-day residuals the bands are calibrated on. For Monday targets, the 22:00 snapshot is Friday evening and the morning snapshots see Friday's US session. ES reopens on Sunday at 18:00 New York time, so weekend news is barely captured (see revision 1 for the DST detail).

### Normal and post-holiday days (MAE in bps)

| snapshot | normal: model | normal: index-only | normal: prev adj | normal: model cov. | post-hol.: model | post-hol.: index-only | post-hol.: prev adj |
|---|---|---|---|---|---|---|---|
| 22:00 (low confidence) | 81.4 → 80.2 | 82.1 | 82.4 | 74.2% → 79.6% | 100.1 → 92.8 | 89.5 | 85.6 |
| 07:00 | 68.3 → 68.6 | 77.0 | 82.4 | 73.8% → 79.9% | 67.7 → 68.7 | 68.8 | 85.6 |
| 08:00 | 68.3 → 68.6 | 77.0 | 82.4 | 73.7% → 80.2% | 68.1 → 69.6 | 69.8 | 85.6 |
| 09:59 | 67.7 → 68.1 | 76.6 | 82.4 | 73.3% → 79.9% | 72.2 → 71.8 | 72.5 | 85.6 |

On normal days, model RMSE is 117.5 → 116.3 at 22:00, 100.6 → 101.1 at 07:00 and 99.0 → 99.7 at 09:59; R² is 0.040 → 0.060, 0.296 → 0.289 and 0.319 → 0.309; and the hit rate is 56.0% → 55.8%, 64.8% → 64.8% and 64.8% → 64.2%. Post-holiday days number only 75 stock-days, about 5 dates.

### With flagged days included (all days)

The flagged rows make almost no difference. With them included, the model's MAE at 22:00, 07:00 and 09:59 is 80.0 → 79.0, 68.3 → 68.5 and 67.4 → 67.8 bps, against 80.7 for the adjusted previous close.

### Paired significance (day-level)

Each day's average |error| difference across stocks, then a t-statistic over the 257 days. Negative values mean the model is better.

| snapshot | model − prev close (adj), bps | t | model − index-only, bps | t |
|---|---|---|---|---|
| 22:00 (low confidence) | -0.7 → -1.8 | -0.65 → -2.40 | -0.1 → -1.2 | -0.18 → -2.10 |
| 07:00 | -12.6 → -12.3 | -8.53 → -9.06 | -7.9 → -7.7 | -9.06 → -8.76 |
| 08:00 | -12.6 → -12.3 | -8.47 → -9.01 | -7.9 → -7.7 | -8.95 → -8.79 |
| 09:50 | -13.4 → -13.1 | -8.61 → -8.77 | -8.3 → -8.0 | -9.36 → -8.88 |
| 09:59 | -13.4 → -13.1 | -8.61 → -8.77 | -8.3 → -8.0 | -9.36 → -8.88 |

### By stock at 09:59 (MAE in bps)

| stock | model (before → after) | index-only | prev close (adj) | model gain vs prev adj (after) |
|---|---|---|---|---|
| BHP | 79.5 → 79.5 | 120.1 | 136.9 | 57.4 |
| RMD | 71.0 → 71.1 | 115.9 | 117.5 | 46.4 |
| WDS | 76.9 → 78.1 | 107.5 | 104.6 | 26.5 |
| RIO | 89.3 → 90.1 | 100.5 | 113.3 | 23.2 |
| GMG | 84.9 → 85.9 | 84.7 | 98.9 | 13.0 |
| FMG | 75.2 → 75.2 | 75.6 | 86.2 | 11.0 |
| MQG | 64.9 → 65.1 | 64.0 | 73.3 | 8.2 |
| CSL | 80.1 → 80.2 | 79.0 | 82.8 | 2.6 |
| CBA | 57.5 → 59.1 | 57.6 | 61.5 | 2.4 |
| WES | 58.3 → 58.2 | 58.0 | 60.4 | 2.2 |
| NAB | 64.0 → 64.2 | 63.8 | 66.2 | 2.0 |
| WBC | 58.9 → 59.1 | 58.2 | 60.5 | 1.4 |
| ANZ | 58.2 → 58.6 | 57.8 | 59.1 | 0.5 |
| WOW | 56.6 → 56.5 | 57.5 | 56.9 | 0.4 |
| TLS | 38.1 → 37.5 | 37.7 | 36.7 | -0.8 |

### ^AXJO

This is unchanged. The index is not usable as a target from Yahoo: in 232 of 244 clean days, Yahoo's ^AXJO "open" equals the previous close exactly. Ignore `reports/output/metrics_axjo_clean.csv`.

## Data caveats

1. **No SPI 200 futures.** Yahoo has no SPI data, so ES=F, AUD/USD and the US listings stand in as overnight index proxies. These results are probably a lower bound. A real SPI feed is a paid-data decision for you.
2. **Yahoo's open may not be the official auction price.** 17 stock-days across the 15 stocks over 2 years were flagged (12 in the evaluation period), plus 13 ^AXJO days. They are excluded from training, from band calibration and from the headline metrics. The check cannot catch an open that is plausible but wrong.
3. **Franking credits are ignored**, and dividends were not checked against ASX announcements. Ex-days have larger errors and their bands under-cover (72%).
4. **About one year out of sample** (257 days), with only 32 ex-dividend and about 75 post-holiday stock-days. The calibrated bands also need a burn-in. The first ~13 evaluation days use the in-sample band, and the next ~50 use group-pooled residuals.
5. **Hourly granularity, and the 08:00 summer edge case.** The last NYSE bar now closes at 16:00 New York. From November to early March, 16:00 New York is exactly 08:00:00 Sydney, so the close counts as visible to the 08:00 snapshot only because a bar that closes at the snapshot instant counts. In a live service, the official closing print arrives seconds after 16:00, so an 08:00:00 sample would just miss it. **Decision (2026-12-20):** the backtest keeps the bar-at-instant rule; the live service takes its 08:00 mark at 08:01 Sydney, after the official New York close has printed. Half-day US sessions keep the conservative start + 1h. The 09:50 vs 09:59 difference cannot be measured with hourly bars.
6. **Bands are calibrated on pooled residuals** and are not conditioned on day type or volatility. They cover 80% overall but about 72% on ex-days and 82 to 85% on Mondays.
7. **Ridge alpha by CV is noisy with 250 rows.** It helps at 22:00 and is neutral to slightly negative from 07:00. A fixed alpha of 10 would score about 0.3 bps better in the morning, but choosing it from these results would be look-ahead. **Decision (2026-12-20):** keep CV alpha.
   - **Known issue: the alpha grid edge.** The Phase 0 grid (0.1 to 1000) is too narrow. At 22:00, 42% of fits pick the top (1000), and from 07:00, 10 to 15% pick the bottom (0.1). Phase 0 leaves the grid unchanged, because widening it after seeing these results would be tuning on the test period. From Phase 1 on, the grid is 0.01 to 10000, fixed in advance.
8. The ASX open is staggered by ticker group (about 10:00 to 10:10). The target is the day's Yahoo open, whatever its exact time.

## Reproduce

```
uv run pytest                                  # 123 tests, no network
uv run python -m backtest.run --offline        # uses the data/ cache only; --refresh re-downloads
uv run python -m backtest.run --offline --fixed-alpha 10 --out <dir>   # ablation with alpha fixed at 10
```
