# Accuracy: Hyperliquid trade.xyz perps as overnight and weekend drivers (2026-12-22)

Workstream A. Backtest `uv run python -m backtest.xyz --universe top50` (and `original15`);
outputs in `reports/output/xyz/` (git-ignored). All free data: Yahoo (cached) and Hyperliquid's
keyless `candleSnapshot` / `allMids` (dex `xyz`).

## The data

- Hyperliquid serves the latest 5,000 candles per interval. Hourly xyz history therefore starts
  **28 May 2026** (about seven months, continuous, weekends included); 2h/4h candles go back to
  March 2026 (SP500) or October 2025 (XYZ100). `xyz:DXY` has no candles. Cached in
  `data/hl1h_<coin>.csv`, merged on every fetch so the history grows from now on.
- Bars are keyed by UTC start time, close time = start + 1 h; an unclosed candle is dropped.
- Seven months is far short of the model's 250-day training window, so the xyz perps cannot
  have their own fitted coefficients yet. They are tested as **stand-ins** for the Yahoo
  futures they track (ES=F -> xyz:SP500, HG=F -> xyz:COPPER, GC=F -> xyz:GOLD, CL=F -> xyz:CL)
  inside the existing Yahoo-trained ridge. AUD/USD and the US listings stay on Yahoo.

## Do xyz weekend moves carry information?

Over 31 weekends, the xyz perp's move from Yahoo's Friday close to the Sunday-evening futures
reopen against the futures' own reopen gap:

| pair | correlation | mean abs gap if "no move" | if "gap = xyz move" |
|---|---|---|---|
| ES=F vs xyz:SP500 | 0.74 | 27.9 bps | 17.9 bps |
| GC=F vs xyz:GOLD | 0.70 | 43.1 bps | 33.5 bps |
| CL=F vs xyz:CL | 0.92 | 163.8 bps | 72.5 bps |
| HG=F vs xyz:COPPER | 0.80 | 51.1 bps | 35.0 bps |

So yes: the weekend xyz prices anticipate where the futures reopen.

## Backtest (out of sample, no look-ahead)

Targets 29 May to 22 Dec 2026 (147 sessions, 30 after a weekend or holiday). Features use bars
closed at or before each snapshot; fits use only earlier days; 80% bands use residuals realised
before the day. "sun20" is 20:00 Sydney the evening before a session that follows a weekend or
holiday, scored with the 07:00 model (what the live engine uses then): Yahoo has been shut since
Saturday morning, the xyz perps have not.

Methods: `model` = current live model (Yahoo drivers); `xyz_sub` = same fit, the four futures'
returns since the anchor taken from the xyz perps; `xyz_ext` = Yahoo return extended by the xyz
move only after Yahoo's last bar; baselines as in Phase 0.

**Top 50 + ASX 200, MAE / RMSE in bps** (7,428 stock-days per snapshot; 1,519 after weekends/holidays)

| snapshot | model | xyz_sub | xyz_ext | index only | prev close |
|---|---|---|---|---|---|
| 22:00 | 83.9 / 126.6 | **83.7 / 126.5** | 84.0 / 126.7 | 84.9 / 128.1 | 85.7 / 130.7 |
| 07:00 | 74.2 / 109.9 | **73.8 / 109.3** | 74.1 / 109.6 | 82.4 / 122.8 | 85.7 / 130.7 |
| 08:00 | 74.1 / 109.8 | **73.8 / 109.3** | 74.0 / 109.6 | 82.6 / 123.3 | 85.7 / 130.7 |
| 09:59 | 74.1 / 109.6 | **73.9 / 109.3** | 74.2 / 109.7 | 82.6 / 122.9 | 85.7 / 130.7 |
| after weekend, sun20 | 70.6 / 104.1 | 69.7 / **102.4** | **69.6** / 102.5 | 77.7 / 119.5 | 76.7 / 123.1 |
| after weekend, 07:00 | 70.7 / 104.7 | **70.1 / 102.9** | 70.2 / 103.2 | 77.8 / 119.5 | 76.7 / 123.1 |
| after weekend, 08:00 | 70.8 / 105.0 | **69.8 / 102.4** | 69.9 / 102.8 | 77.7 / 119.2 | 76.7 / 123.1 |
| after weekend, 09:59 | 69.5 / 102.7 | **69.4 / 102.4** | 69.8 / 102.8 | 77.1 / 117.3 | 76.7 / 123.1 |

Original 15 + index: the same picture (07:00: 61.6 -> 61.0 MAE, 87.0 -> 86.4 RMSE; Sunday 20:00:
59.9 -> 58.4 MAE, 86.5 -> 84.9 RMSE).

- `xyz_sub` has a lower MAE and RMSE than the current model at **every snapshot, in every subset,
  in both universes**. 80% band coverage is unchanged (0.85 overall, 0.86 after weekends).
  Direction hit rate is flat overall (0.634 both at 07:00) and a little lower on Monday
  mornings (0.633 -> 0.624).
- The gains are small: about 0.3 bps MAE overnight and 1 bp MAE / 2 bps RMSE on Monday
  mornings. Paired by day (stocks averaged first), t-statistics are -0.2 to -1.9: consistent in
  sign, not individually significant. Seven months of overlap is all the free data allows.
- Why it helps on ordinary weeknights too: Yahoo's continuous futures jump at contract rolls
  (ES=F about 85 bps on the June and December rolls, CL=F up to 600 bps monthly); the perps do
  not. Why on weekends: the perps move, Yahoo does not.

## The ASX 200 (^AXJO): a fix found on the way

Yahoo's daily ^AXJO "open" equals the previous close on almost every day (the index is computed
at 10:00:00, before its stocks open). The index model was therefore trained to predict no
overnight move, with an 80% band of a few bps. It is now trained on an open rebuilt from its
members: the cap-weighted mean of the live top-50 members' close-to-open returns (76% of the
index's cap; their close-to-close return tracks ^AXJO with correlation 0.98), with member
dividends carried as index points (`fairvalue/index.py`). Against that open (133 sessions):

| ^AXJO | model | xyz_sub | index only | prev close |
|---|---|---|---|---|
| 22:00 MAE / RMSE | 38.4 / 50.1 | 38.1 / 49.7 | 38.1 / 50.2 | 40.4 / 52.7 |
| 07:00 | 31.9 / 39.0 | 31.1 / 38.3 | 34.8 / 43.2 | 40.4 / 52.7 |
| 08:00 | 32.0 / 39.3 | 31.3 / 38.7 | 34.5 / 43.4 | 40.4 / 52.7 |
| 09:59 | 32.4 / 39.9 | 32.0 / 39.1 | 34.8 / 43.2 | 40.4 / 52.7 |

R-squared at 07:00 is 0.47 with xyz (0.45 without); 80% band coverage 0.84 to 0.87. On a Sunday
evening (sample above) the live index band is about +/-0.6%.

## Decision and what changed (live)

Adopted, because `xyz_sub` beats the current model out of sample overall and after weekends,
in both universes, and its failure mode is the current model:

- **Overnight and weekend drivers** (`config.live.XYZ_OVERNIGHT_DRIVERS`): in the live model the
  returns of ES=F, HG=F, GC=F and CL=F since the close come from the xyz perps (anchor: hourly
  bar closed by the close; now: the latest live mid, read every 5 s tick in one `allMids` request
  shared with the daytime nowcast, or the latest hourly bar). A perp with no data or older than
  90 minutes falls back to its Yahoo return. Coefficients are still fitted on Yahoo history, as
  backtested. Weekend fair prices now move with the perps; `drivers_asof` names the source used
  (e.g. `xyz:SP500`). xyz fetch errors are shown in `latest.json` under `xyz_drivers`, not in
  `feed.failures`, so they do not degrade the market.
- **^AXJO open target** from its members (`config.live.INDEX_OPEN_FROM_MEMBERS`), and members'
  dividends going ex take index points off its adjusted close.

## Open points

- Refit with xyz-trained coefficients once a full year of hourly xyz history has been cached
  (about May 2027 at the current 5,000-candle limit); then test xyz drivers Yahoo lacks
  (XYZ100, JP225, KR200, BRENTOIL) as extra features.
- Index weights are a fixed April 2026 cap snapshot over the live top 50; a wider live universe
  would track the index more closely (ASX 200 members: correlation 0.987).
- Small sample: 30 weekends/holidays. Re-run `backtest.xyz` as history accumulates.
