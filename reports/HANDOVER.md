# Handover (2026-12-22, from the PC session)

| Workstream | State | Where |
|---|---|---|
| B, consumer site and XJO-PERP | Done, tested, running on the PC | main |
| C, cloud packaging | Code done and tested; nothing deployed | main, and branch `workstream-c-cloud` |
| A, price accuracy | **In progress on the PC. No results yet; nothing adopted** | will be pushed as `workstream-a-accuracy` |

Tests on main with the PC's `data/` cache: 388 passed. Without `data/`, some tests skip and
`tests/test_universe.py::test_downloader_skips_cached_retries_once_on_rate_limit_then_stops`
fails because it needs `data/daily_CBA_AX.csv`.

## A: accuracy

Question: do Hyperliquid's free 24/7 trade.xyz perps (SP500, XYZ100, GOLD, CL, COPPER,
JP225 and others) beat the current model at real opens, above all Friday close to Monday
open? Adopt only if better out of sample. It must run on the PC (needs Yahoo, Hyperliquid and
the cache). Results will go in `reports/accuracy_xyz.md`. It owns `oracle/`, `fairvalue/`,
`backtest/`, `ingest/`, `config/live.py` and `config/universe*.py` until handed over.

## C: cloud

- `config/runtime.py` (environment settings), `engine/launch.py` (supervisor, SIGTERM, backoff,
  stale-oracle restart), `engine/gateway.py` (only public port), `Dockerfile`, `deploy/`.
- Gateway in public mode: back-end and spot routes blocked, account keys, other traders' ids
  hidden, starting cash fixed, writes and new accounts rate-limited. Details: `deploy/README.md`.
- Hosting (`reports/cloud_hosting.md`): recommended Oracle Cloud Always Free, Sydney or
  Melbourne. Fallback Railway Free, best effort only: its credit and disk run out.

**Waiting for the user's approval:** the host sign-up (Oracle asks for a card as an identity
check), creating the VM, and any change to repo visibility. The user does sign-up, card and
password steps themselves.

## Not verified

- The Docker image has never been built (no Docker on the PC).
- `deploy/setup_vm.sh`, the systemd unit and the Linux SIGTERM path have never run on Linux.
- Yahoo may rate-limit cloud addresses; the live delayed prices depend on it.

## Known issues

- Trade and chart logs grow about 20 to 40 MB a day with no pruning. Pruning deletes data, so
  it needs the user's OK.
- XJO-PERP trades in whole contracts of about A$8,900, coarse for small accounts.
- 24h volume and most trades are the paper bots and background flow, not real users. The site
  should say so before it is public.
- `ASX_DATA_DIR` moves only live and market state; the Yahoo cache stays in `<repo>/data`.

## Next steps

1. Finish A; adopt or reject on its numbers.
2. Build the image and run `setup_vm.sh` on a Linux machine.
3. User decides on the host; then deploy, and stop the PC auto-start if its state is moved.
4. Label simulated volume; smaller XJO contracts; log retention.
