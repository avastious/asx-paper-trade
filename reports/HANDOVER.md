# Handover (2026-12-22, from the PC session; updated by the cloud session)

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
| A: use Hyperliquid's 24/7 markets for overnight and weekend prices, if they backtest better | **Done and reviewed; not merged, one fix needed first** | `workstream-a-accuracy` |
| B: markets page, simpler trade page, ASX 200 perp | Done, merged to main | none left to merge |
| C: package for a free cloud host | Done, merged to main; not deployed | `workstream-c-cloud` (same as main) |

Only A is left to merge, if the user agrees.

## Run and test

- Tests: `uv run pytest`. Main, with the PC's `data/` cache: 388 passed. Without `data/`, some
  tests skip and none should fail (cloud session: 380 passed, 21 skipped).
- On the PC the market runs by itself: Task Scheduler task "ASX Paper Market" starts it at
  login (`scripts/install_autostart.ps1`; remove with `uninstall_autostart.ps1`). So don't also
  run `engine.launch`: ports 8765 and 8766 are taken.
- Site: http://127.0.0.1:8766 (markets), `/trade`, `/chart` (back end). Log: `data/live/logs/launch.log`.
- To load new code: stop the task, end its leftover `pythonw` processes (`engine.launch`,
  `oracle.service`, `engine.service`), start the task.

## A: accuracy

Numbers: `reports/accuracy_xyz.md` on its branch. 07:00 MAE 74.2 to 73.8 bps on all days, 70.7 to
70.1 after weekends: small and not statistically significant, but the same way at every snapshot.
It also fixes the ASX 200: on main, XJO's indicated open is stuck near the last close (07:00 MAE
40.4 bps for the previous close, 31.1 with the fix). Direction after weekends is slightly worse
(63.3% to 62.4%).

Reviewed in the cloud session, and the top-50 backtest re-run there on freshly downloaded data: same
result (07:00 MAE 74.2 to 73.9; ASX 200 32.1 to 31.2, previous close 40.5). No look-ahead or UTC
problems in the live code. **One bug to fix with the merge:** `live_features` checks the age of
the current perp price but not of the price at the ASX close. With a gap in `data/hl1h_*.csv` (service
off, then a holiday longer than the 3 days re-read each hour, such as Christmas) it uses a price from
days before the close. A test case gave +296 bps where the true move was 0. Fix: use Yahoo when the
bar at the close is over 90 minutes old, and set `XYZ_HOURLY_FETCH_DAYS` to 10. Merged locally with
this fix and the new XJO contracts: 398 passed, 25 skipped without `data/`. A few minutes live on real
prices (22 Dec, 19:53 Sydney): 51 markets, no flags, all four perps in `drivers_asof`, ASX 200 band
about +/-0.5%. A weekend and a real open have not been seen live yet.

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

- The Docker image was built and run (trade, clean stop, state kept) on a stand-in for its base image,
  uv's `python3.12-bookworm-slim`, because Docker Hub was rate-limiting. Not yet on Railway.
- `deploy/setup_vm.sh`, systemd, Caddy and SIGTERM were tested on Linux with made-up prices. What
  that did not cover is listed under "Linux test" in `reports/cloud_hosting.md`.
- Yahoo may rate-limit cloud addresses; the live delayed prices depend on it. From the cloud session's
  address the full first-boot download worked; the chosen host's address is untested.

## Known issues

- Trade and chart logs grow about 20 to 40 MB a day with no pruning. Pruning deletes data, so
  it needs the user's OK.
- The XJO contract is now A$0.10 a point (about A$890). Saved state converts on first load and older
  code would then misread it: copy `data/market` before updating the PC, in case you go back.
- `ASX_DATA_DIR` moves only live and market state; the Yahoo cache stays in `<repo>/data`.

## Next steps

1. If the user agrees, merge A with the fix above, then check `latest.json` live: a sensible `^AXJO`
   band and `xyz:` names in `drivers_asof`.
2. User decides on the host; then deploy, and stop the PC auto-start if its state is moved.
3. Log retention (needs the user's OK). Simulated labels and smaller XJO contracts are done.
