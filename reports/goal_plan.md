# Goal plan: Hyperliquid for the ASX (started 2026-12-22)

Goal (user, 2026-12-22): a 24/7 price indicator and paper perp market for ASX stocks and
the ASX 200, run by market-making bots, accurate overnight and at weekends, showing where
each stock should open, hosted in the cloud on a free tier, clean and simple for
Australian retail traders. Possibly real money later (not now: paper only).

## Where we start

Done locally (Phases 0 to 4 and the trader page): fair price engine (overnight model,
daytime nowcast), bots, perps with margin, funding and liquidations, trader page in the
Aureous/Hyperliquid style, top-50 universe, announcement rules, Windows auto-start.

Gaps against the goal:

1. **Cloud.** Runs only on this PC.
2. **Weekend accuracy.** At weekends the fair price barely moves: Yahoo futures and FX
   are shut. Overnight, ES=F is 10 minutes late.
3. **ASX 200 itself** is not tradable; `^AXJO` is only a delayed reference.
4. **"Where it should open"** is in the data but not shown plainly.
5. **Consumer site.** One trader page; no markets overview, no simple mobile view.

## Free data found (checked 2026-12-22)

Hyperliquid's trade.xyz perps (free, keyless `allMids` / `candleSnapshot`, dex `xyz`)
trade 24/7, weekends included: `SP500`, `XYZ100` (Nasdaq-100), `JP225`, `KR200`,
`GOLD`, `SILVER`, `CL`, `BRENTOIL`, `COPPER`, `NATGAS`, `DXY`, `JPY`, `EUR`, and US
single names. They give the overnight model live S&P/Nasdaq/commodity drivers, and the
only free signal for weekend moves. No AUD/USD there (FX closes at weekends anyway).

## Workstreams

A. **Accuracy (oracle).** Add the xyz 24/7 perps as live drivers overnight and at
   weekends; backtest against real opens (overnight and Monday opens) with the Phase 0
   harness and baselines; adopt only if it beats the current model out of sample. Keep the
   no-look-ahead and UTC rules.

B. **Product (site).** A clean consumer site served by the market service: a markets page
   (ASX 200 first, then the stocks) with the 24/7 price, change since the last ASX close,
   and an "Indicated open" before 10:00; the trade page simplified; mobile friendly; an
   ASX 200 perp (`XJO`) with its own fair price. Aureous look kept.

C. **Cloud (free tier).** Package the service (container, one process, settings from the
   environment, state on a small disk or volume), compare free hosts for an always-on
   Python process, and prepare the deploy. The sign-up itself waits for the user's
   approval.

D. **Checks.** Tests pass; each change backtested or checked live before adoption;
   progress recorded here.

## Hosting (pending the user's choice)

Candidates to compare (free, always on, Python, outbound HTTPS, a few hundred MB RAM, a
little disk): Oracle Cloud Always Free VM, Google Cloud e2-micro, Hugging Face Spaces
(Docker), Koyeb, Render. Workstream C records which really stay up without visitors and
which need a card for sign-up.

## Progress

- 2026-12-22: goal recorded; Windows auto-start as a stopgap; plan written; workstreams A,
  B and C started in parallel.
- 2026-12-22 (A, accuracy): xyz perps (S&P 500, copper, gold, oil) adopted as the overnight and
  weekend drivers in place of the Yahoo futures; out of sample (29 May to 22 Dec 2026) they beat
  the current model at every snapshot, overall and after weekends (top 50, 07:00 Monday MAE 70.7
  -> 70.1 bps, RMSE 104.7 -> 102.9), small but consistent. ^AXJO's open target is now rebuilt
  from its members (Yahoo's index open is the previous close). Details: `reports/accuracy_xyz.md`.
- 2026-12-22 (B): markets page at / (ASX 200 first, 24/7 price, change since close, indicated open, 24 h volume, plain-words status), simpler mobile-friendly trade page with a price-details popover, and the ASX 200 as a perp-only market XJO-PERP quoted by the bots; notes in `reports/product_notes.md`.
- 2026-12-22 (C): cloud-ready: env settings (`config/runtime.py`), public gateway with public mode
  (`engine/gateway.py`), launcher with SIGTERM/backoff/watchdog, Dockerfile, `deploy/` guides;
  recommended host Oracle Cloud Always Free (Sydney), fallback Railway Free
  (`reports/cloud_hosting.md`). Sign-up awaits the user's approval.
- 2026-12-22 (A): extra US-listed prices and a 500-day window adopted for the open: error down about
  2 bps (3%) on a held-out half, direction right 65.5% against 63.1% (`reports/accuracy_open.md`).
- 2026-12-22 (B): account recovery (cookie backup and recovery code), ASX 200 contracts of about A$89,
  order size in dollars, phone positions as cards, order book colours fixed.
- 2026-12-22 (A): the two live accuracy changes tested together: 08:00 error 74.1 -> 72.0 bps, after
  weekends 70.8 -> 68.7 (30 days, not yet proven). Bitcoin and other weekend corrections did not help.
- 2026-12-22 (C): old trade and chart logs are compressed about tenfold after 7 days, never deleted.
