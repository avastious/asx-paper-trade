# Handover (2026-12-22, from the PC session)

Start here; no need to reread the old chat. The goal is at the top of `CLAUDE.md`, the plan
in `reports/goal_plan.md`: Hyperliquid for the ASX, a clean 24/7 paper-perp site with
accurate prices, hosted in the cloud for free.

**Rules:** no paid services, ever. Paper only. These go to the user first: sign-ups, secrets,
deletes, real money.

## Where things stand

Phases 0 to 4 are done. Phase 5 (plugging into Aureous) was replaced by the goal above, which
is phase 6. It was split between three agents:

| Agent's brief | State | Branch |
|---|---|---|
| A: use Hyperliquid's 24/7 markets for overnight and weekend prices, if they backtest better | **Done and tested; not merged** | `workstream-a-accuracy` (`e4ecb7e`, already includes main) |
| B: markets page, simpler trade page, ASX 200 perp | Done, merged to main | none left to merge |
| C: package for a free cloud host | Done, merged to main; not deployed | `workstream-c-cloud` (same as main) |

No agents are running. Only A is left to review and merge.

## Run and test

- Tests: `uv run pytest`. Main, with the PC's `data/` cache: 388 passed. Without `data/`, some
  tests skip and `test_universe.py::test_downloader_skips_cached_retries_once_on_rate_limit_then_stops` fails.
- On the PC the market runs by itself: Task Scheduler task "ASX Paper Market" starts it at
  login (`scripts/install_autostart.ps1`; remove with `uninstall_autostart.ps1`). So don't also
  run `engine.launch`: ports 8765 and 8766 are taken.
- Site: http://127.0.0.1:8766 (markets), `/trade`, `/chart` (back end). Log: `data/live/logs/launch.log`.
- To load new code: stop the task, end its leftover `pythonw` processes (`engine.launch`,
  `oracle.service`, `engine.service`), start the task.

## A: accuracy

Full numbers: `reports/accuracy_xyz.md` on the branch. Tests there, with main merged in: 407
passed, 2 skipped. 147 sessions, top 50 plus index, MAE / RMSE in bps:

| | Current model | With 24/7 markets | Previous close |
|---|---|---|---|
| 07:00, all days | 74.2 / 109.9 | 73.8 / 109.3 | 85.7 / 130.7 |
| 07:00 after a weekend or holiday | 70.7 / 104.7 | 70.1 / 102.9 | 76.7 / 123.1 |
| 20:00 the evening before that | 70.6 / 104.1 | 69.7 / 102.4 | 76.7 / 123.1 |

- The gain is small and not statistically significant (30 weekends and holidays), though it
  points the same way at every snapshot. Direction after weekends is slightly worse (63.3% to
  62.4%). The practical gain: weekend prices move instead of standing still.
- **ASX 200 fix, the stronger reason to merge.** Yahoo's index "open" is just the previous
  close, so the index model on main learned "no overnight move". XJO-PERP and its indicated
  open on main are therefore stuck near the last close. The branch rebuilds the index open from
  its members: 07:00 MAE 31.1 against 40.4 for the previous close.
- Recommendation: merge, restart the task, then check `latest.json` for a sensible `^AXJO` band
  and `xyz:` names in `drivers_asof`. Not yet run live. Add the decision and `uv run python -m
  backtest.xyz` to `CLAUDE.md`.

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

1. Merge A if the user agrees, then check it live (above).
2. Build the image and run `setup_vm.sh` on a Linux machine.
3. User decides on the host; then deploy, and stop the PC auto-start if its state is moved.
4. Label simulated volume; smaller XJO contracts; log retention.
