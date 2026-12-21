# Daytime nowcast: the fair price "now" in the ASX session (2026-12-21)

Request: during ASX hours the fair price should be the immediate price, not the free price
that is about 20 minutes late. Free sources only.

## 1. Is there a free real-time ASX price?

No. Checked 2026-12-21 at 13:15 Sydney:

| source | delay |
|---|---|
| Yahoo (`BHP.AX` 1-minute bars, `fast_info`) | 20 minutes |
| asx.com.au's JSON endpoint (`/companies/bhp/header`, last, bid, ask) | 20 minutes (same last, bid and ask as Yahoo) |
| Yahoo `^AXJO`, `^AORD`, ASX-listed ETFs (STW, IOZ) | 20 minutes |
| Yahoo `ES=F`, `HG=F`, `GC=F`, `CL=F` | 10 minutes |
| Yahoo `AUDUSD=X` | live |
| Hyperliquid trade.xyz perps (free, keyless): S&P 500, Nikkei 225, KOSPI 200, copper, gold, oil | live, 24/7 |

No free source lists an Australian index or ASX stock in real time (Hyperliquid has none
either). Real-time ASX data is licensed (paid), which the standing rule excludes.

## 2. The workaround: carry the delayed price forward

`fairvalue/nowcast.py`, `oracle/nowcast.py`. In the continuous session the oracle takes the
delayed price and adds the predicted move over the gap:

`price now = delayed price x exp(model(features))`

Features, all visible at the moment of prediction: ES=F's move over the part of the gap it
covers (10 minutes late), the live Nikkei 225, KOSPI 200 and copper perps from Hyperliquid,
live AUD/USD, and the stock's own last delayed 20-minute move. Per stock, ridge regression
(alpha by walk-forward CV, Phase 1 grid) on the previous 5 sessions of 5-minute bars,
refitted every Sydney day. The 80% band comes from that fit's residuals. Oracle source
`asx_nowcast`; the delayed price stays in the record as `delayed_price`. If anything is
missing (no model, no live driver samples), the oracle falls back to the delayed price, as
before. Hyperliquid's S&P 500 perp only has history from 3 Dec 2026, so the US input is ES=F
until enough xyz:SP500 history is cached (`data/hl5m_*.csv` grows while the service runs).

## 3. Backtest: how close to the real price now?

`uv run python -m backtest.nowcast`: 50 stocks, every 5 minutes of the continuous session,
11 test days (7 to 21 Dec 2026; free 5-minute history is short), each predicted with a model
fitted on earlier days only. Target: the real price at that instant (known 20 minutes later).

| method | MAE | RMSE | R² vs delayed | direction right | 80% band coverage | band width |
|---|---|---|---|---|---|---|
| delayed price (before) | 19.7 bps | 29.6 bps | 0 | - | 81% | 58 bps |
| nowcast, Yahoo inputs only | 19.9 bps | 29.4 bps | 0.014 | 54% | 81% | 58 bps |
| **nowcast, live inputs (now running)** | **19.7 bps** | **29.1 bps** | **0.032** | **55%** | 80% | 56 bps |

An earlier run over 31 days with Yahoo inputs only (fitted on 20 sessions) had MAE 20.5 bps against
20.6 bps for the delayed price.

**Plainly: the estimate is only slightly better than the delayed price.** A typical stock
moves about 20 bps in 20 minutes, mostly on its own news and order flow, which no free
market-wide signal can see. The live Asian indices help most from 12:00 to 14:00 Sydney, when
Tokyo and Seoul are both trading (R² 0.09 to 0.11, typical error down about 0.5 bps), and on
miners and gold stocks (EVN +3.6 bps, BHP +2.4, S32 +2.3, NEM +2.3, RIO +1.9). It is slightly
worse for some insurers and SIG (-0.9 to -1.4 bps). What it reliably adds is an honest band
around "now": the price 20 minutes ago plus the uncertainty since.

## 4. Known issues and next steps

- The band is one width all day, but the morning is more volatile: 80% coverage is 66% at
  10:00 and 90% after 15:00. A band scaled by time of day would fix this; not done yet.
- 5 sessions of training is short (free history). Results will firm up as the 5-minute caches
  grow; the backtest can be rerun any time.
- Running state: `/latest` shows `nowcast` (fitted day, models, last driver sample, errors).
  `--no-nowcast` turns it off.
