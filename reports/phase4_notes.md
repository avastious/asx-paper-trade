# Phase 4 notes: top 50 universe and rule-based announcements

Free parts only: Yahoo data, a hand-kept constituent list and the free ASX announcements
endpoint. No Claude API, no paid feed, no pre-open auction blend. The book still trades 24/7
with no auctions of its own.

## 1. Wider universe

- **Constituents:** `config/universe_asx200.py`, the S&P/ASX 200 table from Wikipedia ("as
  of 5 April 2026", fetched 2026-12-20). S&P's official list is licensed and is not used.
  Survivorship bias: today's members are applied to a two-year backtest, so results for the
  wider universe are somewhat optimistic.
- **Stages** (`config/universe.py`): `original15` (Phase 0), `top50` (the 50 largest; all of
  the original 15 are in it) and `asx200` (184 usable members; 16 left out in
  `UNIVERSE_EXCLUDED`, with no usable Yahoo history or barely trading ASX lines).
- **Live default is now `top50`** (`LIVE_UNIVERSE_DEFAULT`). Override for one run with the
  `ASX_UNIVERSE` environment variable, e.g. `ASX_UNIVERSE=original15`.
- **New US listings** used as drivers: AMC (AMCR), NEM, NWS, XYZ, all 1:1 CDIs. Gaps where
  the ratio or listing is not confirmed (JHX, 360, AAI, ...) are listed in the config.
- **Band groups:** new members pool by GICS sector (`sec_<sector>`); the original 15 keep
  their Phase 0 groups.
- **Scale:** Yahoo per-ticker fetches are spread over ticks (at most 25 per minute,
  `DAILY_FETCH_MAX_PER_TICK`), so one tick never blocks for minutes and the market's 90 s
  staleness limit keeps its headroom. The market service now adds books and bot limits for
  new stocks when it restarts on a wider universe than its saved state.
- **Download:** `uv run python -m ingest.universe --stage top50` (or `asx200`) fetches only
  what is not cached, throttled, with one wait-and-retry on rate limits.

### Backtest (out of sample, clean days, `uv run python -m backtest.run --universe top50 --grid phase1`)

| group | stocks | 07:00 model MAE | 07:00 prev-close MAE | 09:59 model MAE | 09:59 R² | 80% band coverage |
|---|---|---|---|---|---|---|
| original 15 | 15 | 68.6 bps | 81.0 bps | 67.9 bps | 0.305 | 0.805 |
| new in top 50 | 35 | 88.6 bps | 101.8 bps | 87.5 bps | 0.271 | 0.816 |
| new in ASX 200 | 169 | 94.4 bps | 111.1 bps | 92.7 bps | 0.277 | 0.810 |

The model beats both baselines for the new names by about as much as for the original 15
(about 13 bps over previous close, 9 bps over index-only); errors are larger because the
names are more volatile. Bands stay calibrated (80-82%). Full tables:
`reports/output/phase4_backtest_top50/universe.md` and `.../phase4_backtest_asx200/`.
Weakest names at 09:59 (model gain under 0): SIG, CPU, APA, MPL, ORG, by 1-2 bps. Thin name
in the top 50: AIA (median traded value under A$10m). Most open-price flags: PLS (4.3% of
days), SIG (3.7%).

### Perp simulation, top 50 (`engine.perp_sim`, cache 2026-12-07 to 2026-12-18)

50 stocks, 2,880 steps, 102k trades. Cash and positions conserve; 3 partial liquidations
(no deficits), no ADL, funding never capped; the insurance fund grew from fees. Output:
`reports/output/phase4_perp_sim_top50/`.

## 2. Rule-based announcement handling

- **Source (free):** the JSON endpoint behind asx.com.au's announcement pages
  (`asx.api.markitdigital.com/.../companies/{code}/announcements`), keyless. It gives each
  stock's **5 latest** announcements with headline, type, UTC release time and ASX's own
  price-sensitive marker. It has **no history**, so the rules could not be backtested.
  Trade-off: the multipliers below are judgement, not calibration. Every announcement seen
  is logged to `data/live/announcements/log.jsonl` so they can be calibrated later. It is an
  unofficial endpoint: if ASX changes it, the watcher records errors and the market runs
  without flags (no halts, no widening), as before Phase 4.
- **Polling:** 10 stocks a minute, a full round every 5 minutes (top 50: every stock every
  5 minutes, about 10 requests a minute).
- **Rules** (`config/announcements.py`, first match wins):

| rule | match | effect while open |
|---|---|---|
| halt | "trading halt", "suspension", "pause in trading" | stock HALTED (oracle frozen, halt policy) until a resume, at most 72 h |
| resume | "reinstatement", "resumption of trading" | ends the halt; then sigma x3, perp leverage cap 3x |
| major | price sensitive + deal, raise, guidance or impairment words | sigma x3, cap 3x |
| results | price sensitive + results, report, dividend, update words | sigma x2, cap 5x |
| other | any other price-sensitive announcement | sigma x1.5, cap 5x |

  Not price sensitive and not halt/resume: ignored. Window: released during continuous
  trading, 2 hours; otherwise until 1 hour after the stock's next continuous open (the whole
  night or weekend, when the model cannot know the news).
- **Effects:** the oracle publishes an `announcement` object on the stock's record (and the
  rule in history) and adds announced halts to the `halted.json` ones. The market multiplies
  the stock's sigma (so the price band and every bot's spread widen) and sets the perp
  leverage cap, which is phased in like any leverage drop (Phase 3 decision 1); it is
  removed when the window ends.
- **Sanity check** (250 live announcements, top 50, 2026-12-21): the next open's gap,
  as a multiple of the stock's median gap, had median 2.4 for `major` (4 items), 1.3 for
  `other` (13) and 1.2 for unflagged items (205). Too few to calibrate, but in the expected
  order.

## Open items (not started)

- Calibrating the multipliers once the log has a few months of announcements.
- `asx200` live: works in tests, but a 184-stock round of Yahoo quotes takes 8 minutes; the
  live default stays `top50`.
