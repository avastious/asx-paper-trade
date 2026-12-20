# Phase 2 notes: paper order book and market-maker bots

Phase 2 adds a paper spot market for the 15 stocks, with its own matching engine and four Avellaneda-Stoikov market-maker bots that quote around the Phase 1 fair price. Everything runs locally from free data. There are no keys, accounts or hosting, and no real money. Leverage, margin, mark price, funding and liquidations are Phase 3 and are not built.

The plan allowed using Aureous's matching engine if it has one. That would need access we do not have, so this is a standalone engine. Moving to Aureous's engine stays an option for later.

## How to run

| what | command |
|---|---|
| Paper market and bots (Ctrl+C to stop) | `uv run python -m engine.service` (needs the Phase 1 service running: it reads `data/live/latest.json`) |
| One tick, print the top of each book | `uv run python -m engine.service --once` |
| Simulation from the cache (no network) | `uv run python -m engine.sim --from 2026-12-07 --to 2026-12-18` |
| Simulation with the learning weight on | add `--learning-weight 0.5` (and `--out` to keep the default results) |
| Reproduce the model-blend step stats (Phase 1, decision 3) | `uv run python -m oracle.blend_stats` |

**Local API**, at `http://127.0.0.1:8766`. It listens on localhost only, uses the standard library, and sits next to the Phase 1 service on 8765.
- `GET /health`, `/reference`, `/book?ticker=BHP.AX&depth=10`, `/trades?ticker=BHP.AX&limit=100` and `/account?id=alice`.
- `POST /accounts {"id": "alice", "cash": 100000}` opens a paper account. The default cash is A$100,000.
- `POST /orders {"account", "ticker", "side": "buy"|"sell", "type": "limit"|"market", "price", "qty"}` places an order.
- `POST /cancel {"account", "order_id"}` cancels one.
- Bot accounts cannot be traded through the API.

**Outputs.**
- The service writes `data/market/state.json` (accounts, open orders and references, every 10 s and on exit) and `data/market/trades/YYYY-MM-DD.jsonl`. These are kept across restarts. After a restart the bots cancel their old quotes and re-quote.
- The simulation caches the replayed fair-price path in `data/sim/fair_<from>_<to>_60s.csv.gz`. Building it took about 25 minutes for 12 days; later runs take about 3 minutes.
- Simulation results go to `reports/output/phase2_sim/`: `summary.json`, `by_state.csv`, `bots.csv`, `pnl_by_state.csv`, `bot_paths.csv` and `pnl_inventory.png`. A copy of the chart is committed as `reports/phase2_sample_pnl_inventory.png`.

## What it does

**Matching engine** (`engine/exchange.py`). Each stock has its own price-time priority limit order book.
- **Order types.** Limit orders rest. Market orders are immediate-or-cancel. Partial fills keep the remainder working. Trades print at the resting price.
- **Cancels and the trade log.** Orders can be cancelled, and every trade goes to a trade log.
- **Self-trade prevention.** If an order would match the same account's resting order, the resting order is cancelled. This applies to every account, so a bot's own bid and ask never trade with each other.
- **Price band.** Orders priced outside `oracle × exp(±max(3σ, 25 bps))` are rejected. Market orders do not fill outside the band, and resting orders left outside it when the oracle moves are cancelled. With no fresh oracle, a stock does not trade.
- **Paper accounts.**
  - Users have cash and shares, with no margin and no shorting.
  - A buy needs free cash: cash minus open buys at their limit price. A market buy is checked against the cost of sweeping the book.
  - A sell needs free shares.
  - Bots have no cash check and may go short, but they have a hard position limit per stock. That limit counts open orders, so it can never be exceeded.
- **Exact arithmetic.** Prices and cash are integer units of $0.001, so cash and shares are conserved exactly. A test checks this over 3,000 random orders.

**ASX price steps** (`config/market.py`).

| price | step |
|---|---|
| up to and including $0.10 | 0.1 cent |
| above $0.10, up to and including $2.00 | 0.5 cent |
| above $2.00 | 1 cent |

- This is the ASX equity price-step table as I know it from the published ASX Trade procedures. I did not check it online.
- All 15 stocks trade above $2, so only the 1-cent step is used.
- Bids round down and asks round up.

**Uncertainty σ_i(t)** (`engine/reference.py`). This is a one-sigma relative uncertainty that depends on the session state.

| state | where σ comes from |
|---|---|
| overnight, pre-open, opening auction, weekend | the Phase 1 80% band: `(ln hi − ln lo) / (2 × 1.2816)` |
| continuous and closing auction | No band exists, because the oracle is Yahoo's price delayed about 20 minutes. σ is the trailing 60-day daily vol (closes strictly before today) × √(20 min / 360 min), about 37 bps. |
| halted | 3 × the daytime σ |

σ has a floor of 5 bps.

**Bots** (`bots/avellaneda.py`, `bots/marketmaker.py`, parameters in `config/market.py`).
- **Centre.** The centre is the fair price, not the book. It is `p_res = F − q·γ·σ²·τ`, applied in relative units: prices relative to F, q relative to the bot's limit Q, and τ = 1. This makes γ comparable across stocks.
- **Spread.**
  - The half-spread is `δ = (δ_min + κ·σ) × spread_mult(state)`.
  - Level k sits at `centre × (1 ∓ δ(1 + k·spacing))`.
  - Size per level is `notional / F × growth^k × size_mult(state) × min(1, σ_ref/σ)`, so size shrinks as uncertainty grows.
- **Inventory limits.** Total bids are capped at Q − q and total asks at Q + q. The exchange enforces the same limit. Levels that fall beyond the band are pulled in to its edge, so the very wide states still quote.
- **The four bots.**

  | bot | style | γ | δ_min | κ | levels | Q per stock |
  |---|---|---|---|---|---|---|
  | `mm_core` | tight | 30 | 3 bps | 0.25 | 3 | A$0.4m |
  | `mm_deep` | deep | 60 (was 15) | 6 bps | 0.5 | 5 | A$1m |
  | `mm_skew` | strongly inventory-averse | 80 | 4 bps | 0.3 | 3 | A$0.15m |
  | `mm_wide` | wide | 120 (was 10) | 12 bps | 1.0 | 4 | A$2m |

- **Refresh.** A bot refreshes every second, or sooner if the fair price moves more than one price step. On a refresh it keeps resting orders that already match its ladder, so they keep their time priority, and replaces only the rest.
- **Per-state multipliers:**

  | state | spread_mult | size_mult |
  |---|---|---|
  | continuous | 1.0 | 1.0 |
  | closing auction | 1.5 | 0.6 |
  | overnight | 1.0 | 0.8 |
  | pre-open | 1.25, narrowing linearly from 09:40 to the auction start | 0.8 |
  | opening auction | 1.1 | 0.8 |
  | weekend and holiday | 2.0 | 0.3 |
  | halted | 4.0 | 0.15 |

  Overnight spreads grow through σ itself.
- **Learning from users.** The centre moves by `w · σ · tanh(net user flow / A$250k) · F`. Net user flow is the signed notional of user fills, with a 30-minute half-life. The default is **w = 0 (pegged)**; see decision 1.

## Simulation results

**Set-up.**
- **Period.** 7 to 18 Dec 2026 (Sydney): 12 days, including a weekend. 17,280 one-minute steps, 15 stocks.
- **Fair prices.** Phase 1 fair prices were replayed from the cache through the live engine, with the model blend.
- **Halt.** One synthetic halt: BHP, 10 Dec, 11:00 to 13:00.
- **Each step, in order:**
  1. the oracle updates and the band moves;
  2. arbitrage users pick off bot quotes that are stale against the new oracle by more than 2 bps, with probability 0.5;
  3. the bots re-quote;
  4. the book is sampled;
  5. 40 noise users send market orders (35%) and limit orders (scattered by σ around the oracle, cancelled after 30 minutes). They arrive at state-dependent rates: 1.5 orders per minute per stock in continuous trading, down to 0.08 at weekends. Order sizes are lognormal with a median of A$8k.
- **Seed** 7, deterministic. All flow is synthetic, and its size is arbitrary.

**Spreads and tracking by session state.** Spread is the best bid to best ask of the whole book (bots plus resting user orders). Tracking error is log(book mid / oracle).

| state | stock-minutes | σ median, bps | spread median, bps | spread p90, bps | mid − oracle, mean bps | \|mid − oracle\| median / p90, bps |
|---|---|---|---|---|---|---|
| continuous | 53,880 | 37 | 23.6 | 32.8 | −0.1 | 2.7 / 9.0 |
| closing auction | 1,650 | 37 | 30.3 | 44.1 | +0.1 | 4.0 / 11.0 |
| overnight | 133,350 | 76 | 43.6 | 66.6 | −0.8 | 5.6 / 15.9 |
| pre-open | 26,850 | 78 | 54.4 | 73.3 | −1.0 | 6.5 / 15.5 |
| opening auction | 150 | 76 | 48.4 | 68.0 | −1.4 | 5.9 / 14.0 |
| weekend / holiday | 43,200 | 85 | 92.5 | 138.0 | −1.8 | 7.4 / 19.8 |
| halted (BHP, 2 h) | 120 | 148 | 193.8 | 320.2 | +32.4 | 35.4 / 74.6 |

- The book was two-sided 100% of the time.
- Quotes are tightest in continuous trading (about 24 bps) and wide at 3 a.m. (about 44 bps overnight), wider at weekends (93 bps) and widest in a halt, as the plan intends.
- Over all states, the book mid sits a median 5.1 bps from the oracle.
- The pre-open median is wider than the overnight median because of the 1.25 multiplier. It narrows from 09:40.

**Bots** (PnL is marked to the oracle; the bots start flat). This table and the PnL-by-state table are from the first run, with the original γ. The re-run with the new γ is under "Decisions (after Phase 2)" below.

| bot | final PnL, A$ | max drawdown, A$ | volume, A$m | PnL / volume, bps | fill rate of posted qty | mean / max limit use | stock-time ≥ 90% of limit |
|---|---|---|---|---|---|---|---|
| mm_core | 1,232,030 | 16,462 | 592.1 | 20.8 | 7.8% | 34% / 100% | 3.8% |
| mm_deep | 61,227 | 76,207 | 52.8 | 11.6 | 0.37% | 35% / 100% | 4.5% |
| mm_skew | 367,831 | 3,944 | 146.8 | 25.1 | 4.4% | 16% / 100% | 0.1% |
| mm_wide | −174 | 37,721 | 7.4 | −0.2 | 0.02% | 4% / 31% | 0% |

- **PnL by state, all bots, A$:**

  | state | PnL |
  |---|---|
  | continuous | +659k |
  | overnight | +761k |
  | pre-open | +250k |
  | weekend | +161k |
  | closing auction | +14k |
  | the 16:11 handover step (held day price to model) | **−197k** |

  Every other handover step is within ±5k. Per bot this is in `reports/output/phase2_sim/pnl_by_state.csv`.
- **Inventory paths.** These are in the chart (`reports/phase2_sample_pnl_inventory.png`).
  - `mm_skew` stays within about A$±0.4m net.
  - `mm_core` swings between −1.4m and +1.5m.
  - `mm_deep` (γ = 15) and `mm_wide` (γ = 10) drift long and stay there: up to +3.1m and +1.8m. Their skew is too weak to pull them back.
  - No bot order was ever rejected. The inventory caps held.
- **Users.**
  - Market orders filled 99.8% of the requested quantity.
  - Limit orders filled 63.8% of their quantity before cancellation.
  - No user orders were rejected.
- **Other counts.**
  - 147,598 trades.
  - 11,142 resting orders were cancelled by band moves.
  - 7,513 arbitrage pick-offs, with A$8.7m of arbitrage-against-bot volume.
- **Learning weight 0.5, for comparison** (`reports/output/phase2_sim_learning/`).
  - Spreads are unchanged.
  - Mid tracking is worse in continuous trading: 4.5 bps median against 2.7 bps.
  - Bot PnL is about the same.
  - This is because synthetic user flow carries no information, so following it can only pull the mid away from the oracle. Real users might differ.

**How to read the PnL.** The synthetic users are uninformed, so the bots earn most of the spread they quote. The only adverse selection is the oracle jumps that the arbitrage users take. The A$1.6m total is therefore an upper bound on spread capture, not a forecast. The real risk shows up at the jumps: the 16:11 handover, where the replay jumps from the open print to the model (see below), and to a smaller degree the bar prints on the hour.

## Free-data trade-offs (no paid services)

- **The daytime oracle is Yahoo's price delayed about 20 minutes.** Daytime σ is sized for that delay, so daytime spreads (about 24 bps) are much wider than real ASX spreads for these stocks (1 to 3 bps). A real-time feed would be a paid service, which is ruled out.
- **The replay has no intraday stock bars.** In the simulation the daytime oracle is the open print, flat all day. The whole day's move therefore lands in one step at 16:11, when the model takes over from the official close. That step is the −A$197k handover above. It exaggerates the risk at that handover and understates daytime risk. Live, the oracle follows the delayed quote every 5 minutes, so the jumps are smaller but about 20 minutes late.
- **The open handover.** At 10:01 in the replay, the oracle jumps from the held fair price to the open print, and the Phase 1 prediction error (about 68 bps MAE) becomes a jump. In the PnL table it falls inside the continuous state. Live it comes about 20 minutes after the open, when the delayed feed first shows a price.

## Known issues

1. **Bot parameters are first guesses** (δ_min, κ, sizes and limits in `config/market.py`). γ for `mm_deep` and `mm_wide` was raised by a fixed rule (decision 2 below); `mm_wide` still almost never trades.
2. **Simulation flow is synthetic and uninformed**, and its volume and arrival rates are arbitrary. Bot PnL, fill rates and spreads depend on these choices.
3. **The arbitrage model is one step late.** Bots refresh every second live, but in the one-minute simulation they re-quote once per step, after arbitrage. Pick-off risk is therefore overstated relative to live, although live the oracle also only moves every minute.
4. **No auctions in the paper market.** Continuous matching runs 24/7, and the session state only changes how the bots quote and how σ is sourced. There is no uncrossing at 10:00 or 16:10.
5. **The tick table was not checked online.** It is written from the published ASX table as I know it.
6. **Live run against Phase 1**: done, see "End-to-end run" below. Like Phase 1, the market service runs in the foreground with no auto-start.
7. **Restarts.** Cash, positions and user limit orders (with their time priority) persist, and the bots re-quote. The decayed user-flow signal is not saved and restarts from zero, which has no effect at the default learning weight of 0.
8. **^AXJO is not traded.** It is an index, so it stays an oracle row only.

## Decisions needed

*Answered after Phase 2: 1 to 4 and 6 (see "Decisions (after Phase 2)" below; auctions stay undecided and unbuilt). 5 stays open.*

1. **Pegged or learning bots.** The learning weight is a config value, `LEARNING_WEIGHT` in `config/market.py`, and is **0 (pegged)** by default. With 0.5, the simulated mid tracks the oracle less closely (see above).
2. **Bot parameters and the number of bots.** Keep the four first-guess bots, or raise γ for `mm_deep` and `mm_wide` so their inventory mean-reverts?
3. **Daytime spreads.** Spreads in continuous trading are about 24 bps, set by the uncertainty of a 20-minute-delayed price. Keep that, which is the honest uncertainty, or quote tighter in the day and accept more pick-off risk when the delayed price catches up?
4. **Price band** of 3σ with a 25 bps minimum: keep it, or change it?
5. **Aureous matching engine.** Use this standalone engine, or move to Aureous's later if access becomes available?
6. **Auctions.** Add real opening and closing uncrossing auctions to the paper market, or keep continuous matching 24/7? This would be a scope change, so it is not done.

## Decisions (after Phase 2)

1. **Bots stay pegged**: `LEARNING_WEIGHT = 0`.
2. **γ raised for `mm_deep` and `mm_wide`** so they do not sit on large long inventory: 15 → **60** and 10 → **120**.
   - **How chosen.** `mm_core`, `mm_deep` and `mm_wide` all have δ_min / κ = 12 bps, so each half-spread is κ (12 bps + σ). The skew at limit use u is u γ σ², so skew / half-spread = u (γ / κ) σ² / (12 bps + σ). Giving `mm_deep` and `mm_wide` the same γ / κ as `mm_core` (30 / 0.25 = 120) makes their skew, as a share of their own half-spread, equal to `mm_core`'s at every limit use and every σ. It was fixed by this rule before the re-run, not by searching on simulated PnL. A test pins it (`tests/test_bots.py::test_deep_and_wide_skew_like_core`).
   - **Re-run** of the default simulation (same seed, path and flow), before → after. |inventory| is per stock, marked to the oracle; "% of limit" is |position| / limit.

     | bot | peak \|inv\|, A$ | peak, % of limit | mean \|inv\|, A$ | mean, % of limit | stock-time ≥ 90% of limit | final PnL, A$ | max drawdown, A$ |
     |---|---|---|---|---|---|---|---|
     | `mm_core` | 408k → 406k | 100% → 100% | 130k → 128k | 34% → 33% | 3.8% → 2.2% | 1,232k → 1,177k | 16k → 16k |
     | **`mm_deep`** | **946k → 774k** | **100% → 79%** | **328k → 141k** | **35% → 15%** | **4.5% → 0%** | **61k → 155k** | **76k → 44k** |
     | `mm_skew` | 150k → 150k | 100% → 100% | 24k → 23k | 16% → 16% | 0.1% → 0.5% | 368k → 368k | 4k → 4k |
     | **`mm_wide`** | **533k → 337k** | **31% → 19%** | **77k → 75k** | **4.0% → 3.9%** | **0% → 0%** | **−0.2k → +21k** | **38k → 20k** |

   - Net inventory across all stocks now peaks at A$2.1m for `mm_deep` (was 3.1m) and A$1.4m for `mm_wide` (was 1.8m). Both still lean long, because the synthetic flow and the 16:11 handover jumps are not symmetric over these 12 days, but they no longer sit at the limit. The other bots change only through the shared book.
   - Spreads and tracking by state are unchanged to within 1 bps (continuous median spread 23.4 bps). Results: `reports/output/phase2_sim/` (after) and `reports/output/phase2_sim_gamma_before/` (before); the committed chart `reports/phase2_sample_pnl_inventory.png` is the new run.
3. **Daytime spread stays at about 24 bps** (the honest uncertainty of a 20-minute-delayed price).
4. **Price band stays at 3σ with a 25 bps floor.**
5. **Auctions: decided, none (2026-12-20).** The book trades continuously 24/7, with no opening or closing auctions.

## End-to-end run (2026-12-20, live, against the running Phase 1 service)

**Set-up.** `oracle.service` (live, port 8765, writing `data/live/latest.json`) and `engine.service` (port 8766) ran together from 21:46 to 22:02 Sydney on Sunday 20 Dec, so every stock was in the weekend state. Phase 1 fetched only new hourly driver bars, as it always does; no history was downloaded. Both were stopped by their own process IDs.

**What worked.**
- **Fresh oracle.** The market picked up each Phase 1 publish within a second. `oracle_generated_at` advanced every minute (10:47, 10:48, ... UTC) and all 15 stocks were live, with ^AXJO correctly left out.
- **Session state.** Every stock read `weekend_holiday`. σ came from the Phase 1 band (47 to 123 bps), so the price band was ±142 to ±370 bps.
- **Books.** All 15 books were two-sided, every price was on the 1-cent step, every bot price sat inside the band and the best bid and ask straddled the oracle. Weekend spreads were 78 to 136 bps (BHP 57.36 / 58.05, 120 bps). TLS ($5.15) showed only 6 levels a side, because at 1-cent steps its ±142 bps band holds only about 7 price steps; the extra levels collapse onto the band edge as designed.
- **Paper orders through the API.** Account opened (`e2e_alice`, A$100k; a second open returned 409). A resting limit buy, then a cancel. A market buy of 20 BHP filled at the best ask (58.05, from `mm_core`). A crossing limit sell of 10 filled at the best bid. Rejections came back as expected: off-tick price, out-of-band price, short sale (no position), and a bot account traded through the API (403). `/account` showed cash 99,412.60 and 10 BHP; `/trades` showed both trades, which also went to `data/market/trades/2026-12-20.jsonl`.
- **Halt.** Writing `["BHP.AX"]` to `data/live/halted.json` froze BHP at the next publish: state `halted`, σ 153 bps (3 × daytime), band ±460 bps, bots quoting 56.75 / 58.66. Removing the file put it back on the weekend model.
- **Phase 1 stopped mid-run (10:50:43 UTC).** The market kept the last values until the file was 180 s old (`ORACLE_STALE_SECONDS`). At 10:53:08 the oracle went stale: the bots pulled all 357 quotes, the books emptied, `tickers_live` went to 0 and a market order was refused with `no_reference_price`. When Phase 1 was restarted, the market was live again within one publish (about 5 s after start-up) and the bots re-quoted the same 357 orders.
- **Market restart.** Killing and restarting `engine.service` kept the paper account and its position, and the bots re-quoted.

**What broke, and the fix.**
1. **Bug: a restart with Phase 1 down traded on old references.** `state.json` saves the last references, and the restarted service loaded them. The stale branch cleared references only on a fresh-to-stale change, and a restarted service starts as stale, so they were never cleared. A user limit order was accepted against a price that could be hours old, and could match another user. Fixed in `engine/service.py`: saved references are dropped at start-up, and every stale tick clears any that remain. Test: `tests/test_market_service.py::test_restart_with_a_stale_oracle_does_not_trade_on_saved_references`. Checked live: restarted with `latest.json` 3.5 minutes old, the same order was refused with `no_reference_price` and `/health` showed 0 live stocks.

**Looked wrong or worth knowing (not changed).**
- **Quotes stay up for up to 3 minutes on a dead oracle.** Between the last publish and the 180 s staleness limit the bots keep quoting the last value; they do not widen first. This is the Phase 2 design (pull, not widen). At weekends nothing moves, so it does not matter; during the day a 3-minute-old delayed price is about 23 minutes old.
- **Phase 1 feed failures do not reach the market.** If Yahoo fails, Phase 1 keeps publishing on time with `stale` driver flags, so the file is fresh and the market keeps trading at normal width on a model that is no longer moving. The market checks only the file's age, not the drivers' flags.
- **`/reference` `as_of` is the market's tick time**, not the oracle's. The oracle time is in `/health` (`oracle_generated_at`).
- The run left the test account `e2e_alice` (10 BHP) in `data/market/state.json`, which git ignores.
