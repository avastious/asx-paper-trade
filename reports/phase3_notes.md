# Phase 3 notes: perps (margin, mark price, funding, liquidations)

Phase 3 adds paper perpetuals for the 15 stocks. They have margin and leverage that depend on the session state, a Hyperliquid-style mark price, hourly funding against the Phase 1 fair price, and liquidations backed by an insurance fund and auto-deleveraging (ADL).

Everything runs locally from free data. There are no keys, accounts or hosting, and no real money.

The perps run **next to** the Phase 2 spot paper market; they do not replace it. Each has its own books, bot inventories and accounts, on the same oracle.

**The margin model is a stand-in.** There is no Aureous margin or liquidation spec in this repo or on this machine, and none was fetched. Aureous runs on Hyperliquid markets, so the model follows Hyperliquid's public margin model as I know it from their documentation, which I did not re-check online. See decision 1.

## How to run

| what | command |
|---|---|
| Paper market, perps and bots (Ctrl+C to stop) | `uv run python -m engine.service` (needs the Phase 1 service running) |
| Perp simulation from the cache (no network) | `uv run python -m engine.perp_sim --from 2026-12-07 --to 2026-12-18` (about 4 minutes) |
| Stress run (empty fund, aggressive traders) | add `--insurance-seed 0 --leverage-choices 8 10 --margin-use 0.8 1.0 --out reports/output/phase3_sim_stress` |

**Perp API.** The perp API is at `http://127.0.0.1:8766/perp/...`. It listens on localhost only and uses the standard library. The spot endpoints are unchanged.

- **Read endpoints:**
  - `GET /perp/reference`: oracle and its source, mark, band, state, max leverage, maintenance rate, whether liquidations are paused or in the open handover, the funding estimate and the next funding time.
  - `GET /perp/book?ticker=BHP.AX` and `/perp/trades?ticker=BHP.AX`.
  - `GET /perp/account?id=alice`: value, maintenance and initial margin, free margin, and positions (entry, mark, unrealised PnL, leverage setting, effective leverage, liquidation price), plus the isolated positions.
  - `GET /perp/funding?ticker=BHP.AX&limit=100`, `/perp/liquidations?limit=100` (events and ADL fills) and `/perp/insurance`.
- **Write endpoints:**
  - `POST /perp/accounts {"id", "cash"}` opens an account. The default cash is A$100,000.
  - `POST /perp/leverage {"account", "ticker", "leverage"}` takes a setting from 1 to 10; the state's max caps it in use.
  - `POST /perp/orders {"account", "ticker", "side", "type", "price", "qty", "leverage", "margin_mode": "cross"|"isolated", "reduce_only"}` places an order.
  - `POST /perp/cancel {"account", "order_id"}` cancels one.
  - `POST /perp/margin {"account", "ticker", "amount"}` adds isolated margin, or withdraws it with a negative amount.
- **Reserved accounts.** Bot and insurance accounts cannot be opened or traded through the API.

**Outputs.**
- **Live state.** Perp state, including funding, liquidation and ADL history, is saved to `data/market/perps/state.json`. Perp trades go to `data/market/perps/trades/`.
- **Simulation results** go to `reports/output/phase3_sim/` (and `phase3_sim_stress/`): `summary.json`, `mark_by_state.csv`, `funding_by_state.csv`, `liquidations*.csv`, `adl.csv`, `funding.csv`, `insurance.csv`, `open_handovers.csv`, `close_1611.csv` and `insurance_liquidations.png`.
- **Committed chart.** The stress chart is committed as `reports/phase3_sample_stress_insurance_liquidations.png`.

## What it does

**One table per session state.** `SESSION_POLICY` in `config/market.py`, read through `session/policy.py`, gives for each state:
- the oracle source Phase 1 publishes;
- the bot spread and size multipliers (Phase 2, unchanged);
- the max leverage;
- whether liquidations run.

A test checks that every (state, oracle source) pair in the 12-day replay is in the table.

| state | oracle | max leverage | maintenance (½ initial at max) | liquidations |
|---|---|---|---|---|
| continuous | delayed ASX price (open print in replay) | 10x | 5% | yes |
| closing auction | last price held | 10x | 5% | yes |
| overnight | model | 5x | 10% | yes |
| pre-open | model | 5x | 10% | yes |
| opening auction | fair price held | 5x | 10% | **no** |
| weekend / holiday | model | 3x | 16.7% | yes |
| halted | frozen | 3x | 16.7% | yes |

**Margin** (`engine/margin.py`, `engine/perps.py`).
- **Values.**
  - Value = cash + Σ position × mark.
  - Initial margin = notional / min(leverage setting, state max), counting the worst case of open orders.
  - Maintenance = notional × 0.5 / state max.
- **Cross and isolated.** Cross margin is the default: one balance backs every position. An isolated position lives in a sub-account `alice~BHP.AX`, which gets enough margin moved over from the cross balance when the order is placed and sweeps it back when the position is closed.
- **New risk and reductions.** New risk must meet the initial margin. An order that only reduces a position is always accepted.
- **Shorts** are allowed.
- **Fees.** Taker 4.5 bps and maker 1.5 bps (Hyperliquid's base tier as the stand-in), paid to the insurance fund.
- **Liquidation price.** Shown per position, holding the other cross positions at their marks.
- **Leverage drop at a state change (e.g. 16:11, 10x to 5x).** Maintenance follows the current state, and positions are **not grandfathered**.
  - Nothing is closed by the change itself.
  - New risk above the new max is refused.
  - An account left below the new maintenance is **partially** liquidated back to 1.25 × maintenance.
  - This is decision 2: the simpler rule (one stateless function of the current state) and the safer one for solvency (no 10x risk carried into a 5x session).

**Mark price** (`engine/mark.py`).
- **Formula.** Mark = median of three:
  - the oracle;
  - oracle + the 150-second EMA of (book mid − oracle);
  - median(best bid, best ask, last trade).
- **Missing pieces.** A missing component (no two-sided book, no trades) counts as the oracle.
- **Speed cap.** The mark may move at most 1 bps per second.
- **Band.** It is then kept inside the oracle band, max(3σ, 25 bps). The **band wins** over the speed cap: after a jump, the mark goes straight to the edge of the new band and catches up from there.
- **Margin, liquidations and funding use the mark, never the last trade.** A test prints a trade far down the book that would liquidate an account if valued at the last trade, and checks that nothing happens until the mark itself falls.

**Open handover.**
- **Trigger.** When a stock's oracle source switches from the model or a held model value (`model`, `hold_auction`, `hold_awaiting_open_print`) to a real ASX price, the oracle switches at once.
- **Slide.** The mark slides linearly to the new mark over `HANDOVER_SECONDS` (90 s, configurable from 60 to 120), and that stock's liquidations pause meanwhile.
- **No open.** A halted stock, or one with no open print, never makes the switch, so it stays on the model.

**Funding** (`engine/funding.py`).
- **Sampling.** The premium (mark − oracle) / oracle is sampled every 5 s live (every step in the simulation).
- **Rate.** On each UTC hour the rate is mean premium / 8, capped at ±0.1% per hour. There is no interest-rate component.
- **Payment.** Longs pay shorts position × oracle × rate, in integer cash units. The rounding residue goes to the insurance fund.
- **When it runs.** In every state, so overnight and at weekends it is paid against the model fair price.
- **Stale oracle.** While the oracle is stale there are no samples. An hour with no samples has rate 0.

**Liquidation engine** (`engine/perps.py`). It runs every tick (every second live), on value at the mark.
1. **Trigger and pauses.** An account (or isolated position) is liquidated when value < maintenance. Liquidations pause in the opening auction, during an open handover, and while the oracle is stale, for any account that holds an affected stock.
2. **Partial close.** First the account's orders are cancelled. Then market orders close, largest position first, just enough to bring value back to 1.25 × maintenance, through the book and inside the band.
3. **Thin book.** If the book cannot take all of it and value is still above ⅔ of maintenance, the **insurance fund takes over only the unfilled part at the mark** (`partial_backstop`). This rule was added after the first simulation run; see the results.
4. **Backstop.** At or below ⅔ of maintenance, the fund takes over every position at the mark. It keeps any margin left and pays any deficit, so the account ends at exactly zero.
5. **ADL.** If the fund cannot pay the deficit, the positions are closed against the opposite side at the **bankruptcy price**, where the account's value is exactly zero. Counterparties are ranked by unrealised PnL % × leverage, with house bots counted as 1x. The deficit is shared across positions by notional.
6. **The fund's own positions.** The fund unwinds what it takes over through the book, up to A$250k per stock per tick. If its own value goes negative, its positions are ADL'd the same way.

**Conservation.** Trades, fees, funding, takeovers and ADL fills all move integer cash units between accounts, and every long has a short.
- **The check.** The sum of cash over all accounts (users, isolated sub-accounts, bots and the fund) equals the sum of deposits exactly, and positions net to zero per stock.
- **Where it is tested:** random trading, a rough random path with funding, liquidations and ADL, the API, and both 12-day simulations.

## Simulation results

**Set-up.**
- **Period.** The same 12-day replay as Phase 2: 7 to 18 Dec 2026, 17,280 one-minute steps, 15 stocks, Phase 1 fair prices from the cache, and the synthetic BHP halt.
- **Bots.** The four Phase 2 bots (with the new γ) quote the perp books.
- **Other users.** 40 noise users and the arbitrage user trade on margin with deep pockets.
- **Leveraged traders.** 60 traders with A$50k each.
  - An idle trader opens a position about every 4 hours: a random stock and side, leverage 2, 3, 5, 8 or 10x capped by the state, using 30 to 90% of its free margin, and isolated 25% of the time.
  - It holds for 2 to 48 hours (log-uniform), then closes with a reduce-only market order.
- **Stress run.** Insurance fund seeded at A$0, leverage 8 or 10x (capped by state), 80 to 100% of free margin.
- **Seed** 7, deterministic. All flow is synthetic.

**Headline.**

| | default | stress |
|---|---|---|
| liquidation events: partial / partial backstop / full backstop / ADL | 9 / 2 / 0 / 0 | 54 / 4 / 2 / 0 |
| liquidated notional | A$0.63m | A$4.42m |
| events at the 16:11 step / at Saturday 00:00 / other times | 6 / 3 / 2 | 36 / 14 / 10 |
| deficits paid by the fund | 0 | 0 |
| ADL events | 0 | 0 |
| insurance fund, start → end (min) | A$1.00m → 1.77m (1.00m) | A$0.0001m → 0.88m (0.0001m) |
| fees collected | A$0.77m | A$0.83m |
| traders who lost a whole position to liquidation (top-ups after going broke) | 0 (0) | 2 (5) |
| conservation (cash = deposits, positions net zero) | exact | exact |

**Mark against oracle, by state** (default run; log(mark / oracle), bps).

| state | stock-minutes | mean | \|·\| median | \|·\| p90 | \|·\| max | at band edge | per-minute mark move, p99 |
|---|---|---|---|---|---|---|---|
| continuous | 53,880 | 0.0 | 0.9 | 6.6 | 321 | 0% | 10.8 |
| closing auction | 1,650 | −0.2 | 1.7 | 9.6 | 28 | 0% | 12.7 |
| overnight | 133,350 | −0.4 | 1.4 | 14.2 | 95 | 0.05% | 21.5 |
| pre-open | 26,850 | −0.8 | 2.1 | 14.7 | 66 | 0% | 20.4 |
| opening auction | 150 | −0.3 | 2.5 | 12.2 | 28 | 0% | 21.8 |
| weekend / holiday | 43,200 | −1.2 | 2.2 | 20.0 | 129 | 0% | 26.3 |
| halted (BHP, 2 h) | 120 | −15.4 | 3.4 | 73.1 | 166 | 0% | 60.0 |

- The mark sits within about 1 to 2 bps of the oracle (median) in every normal state.
- The continuous maximum (321 bps) is an open handover slide.
- In the halt the oracle is frozen while the book is wide and skewed, so the mark leans below it.

**Funding, by state** (default run; per stock-hour, in bps per hour).

| state | stock-hours | mean | \|·\| median | \|·\| p90 | capped | paid by longs |
|---|---|---|---|---|---|---|
| continuous | 898 | −0.02 | 0.16 | 0.50 | 0% | −A$3.2k |
| closing auction | 150 | −0.02 | 0.14 | 0.37 | 0% | −A$0.8k |
| overnight | 2,085 | −0.04 | 0.36 | 1.20 | 0% | −A$37.3k |
| pre-open | 450 | −0.09 | 0.41 | 1.02 | 0% | −A$11.2k |
| weekend / holiday | 720 | −0.15 | 0.46 | 1.61 | 0% | −A$28.3k |
| halted | 2 | −0.24 | 0.44 | 0.63 | 0% | −A$0.1k |

- Funding is small and never hit the cap.
- It is largest at weekends and overnight, where the bots quote widest and the mark drifts most.
- It is slightly negative on average because the bots' books sat a fraction of a bp below the oracle. Shorts paid longs A$81k net in all; the gross was A$0.69m.

**The 16:11 leverage drop (10x → 5x).** Per day, the median oracle move across stocks at the 16:11 step was 22 to 124 bps (max 464). The mark moved almost as much (median 25 to 107, max 439). Two things combine:
1. **Replay artefact.** The replay holds the open print all day, so the whole day's move lands at 16:11.
2. **The band wins.** Just after the anchor the band sits at its 25 bps floor, and the band wins over the 1 bps/s cap, so the mark goes to the new band's edge.

Results:
- **Default run.** 6 of 10 trading days had one partial liquidation at exactly 16:11 (A$18k to 51k each). Nobody was fully closed, and every account stayed above maintenance afterwards.
- **Stress run.** 36 of its 60 liquidations happened at 16:11.
- **Saturday 00:00 (5x → 3x, maintenance 10% → 16.7%).** This drop does the same: 3 events in the default run and 14 in the stress run, all at one instant on a thin weekend book.

**Open handover** (150 opens: 15 stocks × 10 days).
- **The gap.** The oracle jumped from the held fair price to the open print by a mean of 68 bps (median 54, max 341), which is the Phase 1 prediction error. The mark started the same distance away and slid in.
- **Time to close the gap.** The mark was within 5 bps of the new oracle after a median of 2 minutes (the 90 s slide at one-minute steps; max 12).
- **Liquidations.** No liquidation happened in the 30 minutes after any open.
- **The pause.** In neither run was any account below maintenance while its liquidations were paused, so the pause never had to hold one back here. The unit tests cover it.

**The fix the simulation found.** In the first default run, two traders were each **fully** taken over by the fund at Saturday 00:00, while they still had A$37k and A$42k of equity (79% of maintenance, above the ⅔ backstop line). The partial close could not fill on the thin weekend book, and the old rule then handed everything to the fund, which kept the margin.
- **The fix.** While value is above ⅔ of maintenance, the fund now takes over only what the book could not fill, at the mark (`partial_backstop`).
- **Result.** Re-run, the same two traders kept A$35k and A$41k.
- **Test:** `tests/test_liquidations.py::test_thin_book_backstop_takes_only_the_unfilled_part`.

**ADL.** ADL did not trigger in either run, not even with the fund seeded at zero. Two things kept deficits away:
- maintenance at 5x and 3x is conservative, so positions are trimmed early;
- the fund fills from fees within minutes, mostly the bots' maker fees and the synthetic flow.

ADL is exercised only by the unit tests: ranking, bankruptcy price, deleveraging the fund itself, and conservation.

## Free-data trade-offs (no paid services)

- **The daytime oracle is the free, roughly 20-minute-delayed Yahoo price**, as in Phase 2.
  - Live, the open handover therefore starts when the delayed feed first shows the open print, about 20 minutes after the real open.
  - Until then the state is continuous (10x) while the oracle still holds the model value (`hold_awaiting_open_print`). See known issue 3.
- **No intraday stock bars in the replay.** The day oracle is flat at the open print and the day's move lands at 16:11, which exaggerates the 16:11 liquidations and understates daytime ones.
- **No SPI feed.** The overnight oracle is the Phase 1 model on free proxies, so funding overnight is paid against a model fair price with roughly 68 bps error at the open.

## Known issues

1. **Margin model is a stand-in**: Hyperliquid's public model from memory, not Aureous's, and not checked online.
2. **Liquidations cluster at leverage drops** (16:11 and Saturday 00:00), because maintenance follows the state at once. Most stress-run liquidations happen at those two instants. See decision 2.
3. **The live open handover is about 20 minutes late.** Between 10:00 and the delayed open print, max leverage is already 10x and liquidations run while the oracle is still the held model value.
4. **The 16:11 mark jump is large**, because the band wins over the speed cap and the band is at its 25 bps floor just after the anchor.
5. **ADL is untested on realistic paths** (it never triggered). The fund's growth comes mostly from house-bot fees, which is circular.
6. **House bots have no margin** and are never liquidated. They pay maker fees to the fund and count as 1x ADL counterparties. Spot and perp bots use the same parameters but separate inventories.
7. **Thin weekend books.** A user market order walks the book up to the band. In a smoke test against a real Phase 1 output, a A$58k weekend market buy filled about 2% above the mark. There is no slippage limit other than the band.
8. **Funding** has no interest-rate component. Several missed hours (service down) settle once, at the next hour, from whatever samples exist.
9. **API gaps.** No perp deposit or withdrawal endpoint (only the opening cash). No auth (localhost paper only). The service's `--once` prints only the spot books.
10. **Not run live for a long period.** The perps have been run against a real Phase 1 output (offline publish) through the service, and in tests and the simulations, but not for a long period against the running Phase 1 service.
11. **Simulated flow is synthetic** (users, traders, arbitrage). Liquidation counts and fund growth depend on those arbitrary choices.

## Decisions made (please confirm)

1. **Margin stand-in.** Hyperliquid's public margin model stands in for the Aureous model:
   - initial margin = notional / leverage;
   - maintenance = half the initial margin at max leverage;
   - cross by default, isolated optional;
   - liquidation below maintenance;
   - plus Hyperliquid's base-tier fees (taker 4.5 / maker 1.5 bps) to the insurance fund.
2. **Leverage drop at a state change.** Maintenance follows the current state; existing positions are not grandfathered; new risk above the new max is refused; reducing is always allowed; an account below the new maintenance is partially liquidated back to 1.25 × maintenance.
3. **Thin-book backstop.** The fund takes over only the unfilled part at the mark while value is above ⅔ of maintenance (added after the first simulation run).
4. **Perps run alongside spot**, with separate books, accounts and bot inventories on the same oracle.
5. **Parameters (paper, tune later).**
   - Funding: cap 0.1% per hour, no interest.
   - Mark: speed cap 1 bps/s, band wins.
   - Handover: 90 s.
   - Insurance fund: seed A$1m; unwinds A$250k per stock per tick.
   - ADL: ranked by PnL % × leverage, bots as 1x.
6. **Stale oracle.** Liquidations and mark updates pause while the oracle is stale.

## Decisions needed (answered 2026-12-20; see the next section)

1. **The state-change rule.** Keep it, or soften it? The simulation shows the cost: liquidation clusters at 16:11 and Saturday 00:00. Softer options:
   - grandfather open positions until they are reduced;
   - phase maintenance in over the 30 minutes before the change;
   - warn only.
2. **Leverage before the live open print (known issue 3).** Keep 10x from 10:00, or hold 5x (and the model's maintenance) until the oracle has actually switched to a real ASX price?
3. **The max leverage table, funding cap and fee levels.** These are paper first guesses.
4. **House bots and the fund.** Should house bots pay fees into the fund, and should they be ADL counterparties?
5. **Aureous's real margin spec.** If it becomes available, replace the stand-in.

## After Phase 3: user decisions and fixes (milestone D, 2026-12-20)

Results tables above are from the original Phase 3 run. This section records what changed after the user's answers, and the re-run.

### Decisions (also in CLAUDE.md)

1. **Leverage drops are phased in** (`engine/margin.LeverageRamp`, `LEVERAGE_DROP_PHASE_SECONDS` in `config/perps.py`).
   - **New risk** is capped at the new max at once (an order that would need more than 5x after 16:11 is refused).
   - **Maintenance** moves linearly *in the rate* from the old rate to the new one over the 30 minutes after the change: 5% → 10% from 16:11 to 16:41; 10% → 16.7% from Saturday 00:00 to 00:30.
   - **Where else it applies:** every drop in a stock's max leverage, whatever the cause: weekday holidays at 00:00 (5x → 3x), a halt (10x or 5x → 3x), the early-close days (14:11), and the Phase 4 announcement cuts. A further drop during a ramp starts from the rate in force at that moment.
   - **Rises are instant** (Monday 00:00 3x → 5x, the open 5x → 10x, a halt lifted). A rise adds no risk.
   - **Why after the change, not before.** Unscheduled drops (halts, announcements) cannot be anticipated, so one rule covers every case; and the first 30 minutes after the close are when the overnight band is narrowest.
   - The phase state is saved with the perps (`ramps` in `data/market/perps/state.json`) and shown in `/perp/reference` and `/perp/account` (`leverage_phase`, `maintenance_rate`, `maintenance_leverage`).
2. **5x holds after the open** until the oracle has switched to a real ASX price for that stock. `session/policy.max_leverage_for(state, source)` caps max leverage at `MODEL_ORACLE_MAX_LEVERAGE` (5) while the source is `model`, `hold_auction` or `hold_awaiting_open_print`. The step up to 10x is **instant** when the delayed open print arrives (the 90 s open-handover pause on liquidations still applies). This closes known issue 3.
3. **Parameters kept:** the leverage table, funding cap 0.1%/h and divisor 8, fees 4.5 / 1.5 bps. A test pins them.
4. **House bots** pay no fees (`HOUSE_BOTS_PAY_FEES = False`) and are not ADL counterparties (`HOUSE_BOTS_IN_ADL = False`).
   - ADL ranks only users. What no user can take (only bots hold the other side) goes to the insurance fund at the bankruptcy price, so the house absorbs it. The fund's own positions are deleveraged against users only; the rest stays with the fund and is unwound through the book. No empty ADL events are logged.
   - Conservation still holds exactly (tests: `tests/test_phase3_decisions.py`, the random path in `tests/test_liquidations.py`, both simulations).
5. **Margin model:** the Hyperliquid stand-in stays.

### Fixes

- **Stale feed.** `ORACLE_STALE_SECONDS` is now **90 s** (was 180). Phase 1 publishes every 60 s, so this is one missed publish plus 30 s; the bots' quotes are pulled within about 30 s of a missed publish.
  - **One threshold.** At 90 s the bots pull their quotes **and** new orders are refused, and perp marks, funding samples and liquidations pause. A separate, later order-refusal threshold would leave a window where users trade on a stale band with no house liquidity, so there is one threshold, not two.
  - **Headroom.** A Phase 1 tick takes 0.06 s of compute at 15 stocks (measured offline), plus up to about 15 s when Yahoo fetches are due, so the normal age of the file stays under about 75 s. The daily refit takes about 13 s at 15 stocks. The wider universe in Phase 4 has to keep this headroom (see `reports/phase4_notes.md`).
  - `/health` shows `oracle_stale_reason`: `oracle_file_old`, `feed_failing` or `no_oracle_yet`.
- **Phase 1 fetch failures reach the market.**
  - **Phase 1** (`oracle/service.py`) now writes `feed.failures` into `latest.json` (and its `/health`): every driver (`"kind": "driver"`) or ticker (`"kind": "daily"`) whose latest fetch failed, with `since` (when its run of failures began), `last_error_at` and the error. Each entry is cleared when that name's next fetch succeeds.
  - **The market** judges it with one rule (`engine/feed.py`), in live mode only:
    - **feed `ok`:** nothing is failing.
    - **feed `degraded`:** something is failing, but some fetch succeeded less than 30 minutes ago (`FEED_FAILING_AFTER_MINUTES`).
    - **feed `failing`:** nothing has been fetched successfully for 30 minutes. **Every stock is treated as stale**, as for an old file.
    - **Per stock:** `failing` if the feed is failing or the stock's own fetch has failed for 30 minutes (that stock alone is pulled); `degraded` if its own fetch is failing, or a driver is failing while its oracle is the model; otherwise `ok`.
    - **Degraded** multiplies the stock's sigma by `FEED_DEGRADED_SIGMA_MULT` (1.5), so its price band and the bots' spreads widen.
  - **Where it shows:** `/health` (`feed` with status, reason, last_ok age and the failures, and `tickers_by_feed_status`), and `feed_status` per stock on `/reference` and `/perp/reference`.
  - Offline and replay output, and output with no `feed` block, are not judged.
- **Test account.** `e2e_alice` was removed from `data/market/state.json` (local only; `data/` is git-ignored). It held 10 BHP.AX and A$99,412.60 after two trades with `mm_core`. Both trades were reversed on `mm_core` (back to flat, cash 0) and the two lines removed from `data/market/trades/2026-12-20.jsonl`, which then held nothing else, so the file was deleted. It had no open orders, and there was no perp state. A backup is outside the repo, in the session scratchpad.

### Re-run: liquidation bunching before and after the phase-in

The same 12-day replay, seed 7. "Drop" means 16:11 (10x → 5x) or Saturday 00:00 (5x → 3x).

| | default before | default after | stress before | stress after |
|---|---|---|---|---|
| events: partial / partial backstop / full backstop / ADL | 9 / 2 / 0 / 0 | 12 / 0 / 0 / 0 | 54 / 4 / 2 / 0 | 74 / 1 / 0 / 0 |
| liquidated notional | A$0.63m | A$0.48m | A$4.42m | A$3.41m |
| median notional per event | A$47k | A$36k | A$61k | A$45k |
| at the drop step itself | 9 | **0** | 50 | **0** |
| 0 to 30 min after a drop | 0 | 11 | 1 | 51 |
| 30 to 60 min after | 1 | 1 | 0 | 6 |
| other times | 1 | 0 | 9 | 18 |
| most events in one minute | 3 | 2 | 14 | **5** |
| minutes after the drop (min / median / max, within 60 min) | 0 / 0 / 50 | 13 / 26 / 30 | 0 / 0 / 18 | 3 / 24 / 58 |
| fees to the fund (bots now pay none) | A$0.77m | A$0.63m | A$0.83m | A$0.67m |
| insurance fund end | A$1.77m | A$1.63m | A$0.88m | A$0.67m |
| traders who lost a whole position / top-ups | 0 / 0 | 0 / 0 | 2 / 5 | 0 / 3 |
| ADL | 0 | 0 | 0 | 0 |
| conservation | exact | exact | exact | exact |

- **No liquidation now happens at the drop instant.** They spread over the 30-minute ramp, mostly in its second half, where the rate passes each account's level.
- **More events, each smaller.** Accounts are now trimmed in several partial steps as the rate rises, instead of one larger cut. Total notional is lower, and the stress run has no full backstops and one thin-book backstop (was 2 and 4).
- **Caveat.** The 16:11 clusters are partly a replay artefact: the replay holds the open print all day, so the day's move lands at 16:11 (known issue 4). The phase-in now keeps maintenance at 5% at that jump, which also helps here.
- The committed stress chart (`reports/phase3_sample_stress_insurance_liquidations.png`) is the new run. The before runs are kept locally in `reports/output/phase3_sim*_before_phasein/`.

### Known issues added

- **The house absorbs ADL residue.** With bots exempt from ADL, a bankrupt position that only bots hold the other side of goes to the insurance fund even when it cannot pay, so the fund can go negative until it unwinds. ADL never triggered in either run.
- **Fund income is lower** without bot fees (about A$0.14m to 0.16m less over 12 days); it now comes from users only.
- **One threshold for the whole oracle file.** A Phase 1 tick that blocks for more than about 30 s (a slow Yahoo round, the daily refit at a larger universe) makes the whole market stale for a moment. Phase 4 has to keep ticks short.
