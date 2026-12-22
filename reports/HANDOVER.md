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
| A: use Hyperliquid's 24/7 markets for overnight and weekend prices, if they backtest better | **Still running, no results, nothing adopted** | `worktree-agent-ab52cdec505938170` (local); to be pushed as `workstream-a-accuracy` |
| B: markets page, simpler trade page, ASX 200 perp | Done, merged to main | none left to merge |
| C: package for a free cloud host | Done, merged to main; not deployed | `workstream-c-cloud` (same as main) |

Only A is left to review, test and merge. It runs inside the old chat: closing that chat
before it finishes stops it. Its files, committed or not, are in
`.claude/worktrees/agent-ab52cdec505938170`.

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

- The Docker image has never been built (cloud session: base images could not be downloaded).
- `deploy/setup_vm.sh`, systemd, Caddy and SIGTERM were tested on Linux with made-up prices. What
  that did not cover is listed under "Linux test" in `reports/cloud_hosting.md`.
- Yahoo may rate-limit cloud addresses; the live delayed prices depend on it.

## Known issues

- Trade and chart logs grow about 20 to 40 MB a day with no pruning. Pruning deletes data, so
  it needs the user's OK.
- The XJO contract is now A$0.10 a point (about A$890). Saved state converts on first load and older
  code would then misread it: copy `data/market` before updating the PC, in case you go back.
- `ASX_DATA_DIR` moves only live and market state; the Yahoo cache stays in `<repo>/data`.

## Next steps

1. Finish A; adopt or reject on its numbers.
2. Build the Docker image (only needed for the Railway fallback).
3. User decides on the host; then deploy, and stop the PC auto-start if its state is moved.
4. Log retention (needs the user's OK). Simulated labels and smaller XJO contracts are done.
