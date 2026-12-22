# Cloud hosting: free hosts compared (workstream C, 2026-12-22)

Goal: run the oracle, the market (bots, perps, paper demo flow) and the public site 24/7
with the user's PC off, on a genuinely free tier (standing rule: no paid services). Nothing
has been signed up for; every sign-up and login waits for the user's approval.

## What the app needs

Measured on this PC (2026-12-22): oracle ~145 MB RAM and ~13% of one core in its first
10 minutes (model fitting; lower afterwards), market ~50 to 130 MB and ~4% of a core;
together about 300 MB and 0.1 to 0.2 vCPU on average. Outbound HTTPS every few seconds
(Yahoo, api.hyperliquid.xyz, asx.com.au). State on disk: ~100 MB history cache plus
market logs growing ~20 to 40 MB a day (trade and chart logs). One public HTTP port. It must
not sleep: prices move overnight and at weekends with no visitors.

## Comparison

Sources are the providers' own pages, read 2026-12-22 unless noted.

| Host | Free for good, or trial? | Card at sign-up | Sleeps without visitors? | RAM / CPU / disk | Persistent disk | Outbound | Region near AU | Fit |
|---|---|---|---|---|---|---|---|---|
| **Oracle Cloud Always Free** (A1 Flex or E2.1.Micro VM) | Always Free, no time limit (US$300 30-day trial on top, not needed) | Yes, identity check: temporary hold, no charge; no prepaid/virtual cards | No (a VM). Can be *reclaimed* if idle 7 days: CPU p95, network and (A1) memory all < 20% | A1: 2 OCPU / 12 GB total free; Micro: 1/8 OCPU, 1 GB, up to 2 | Yes, 200 GB block storage total (boot volume ~47-50 GB) | 10 TB/month | **Sydney, Melbourne** (home region) | **Best**: always on, real disk, AU region |
| Google Cloud e2-micro | Always free (plus $300 / 90-day trial) | Yes (billing account) | No (a VM) | 2 shared vCPU (0.25 sustained), 1 GB, 30 GB disk | Yes | **1 GB/month, and traffic to Australia is excluded** (billed) | No: us-west1, us-central1, us-east1 only | Poor: every byte to Australian users would be billed |
| Hugging Face Spaces (Docker) | Docker Spaces now need a paid plan (PRO) to create; free accounts get static or ZeroGPU Gradio only | n/a | Free hardware sleeps when unused | CPU Basic 2 vCPU / 16 GB | No (ephemeral; storage paid) | ok | n/a | Ruled out (paid) |
| Koyeb Free | Free instance, one per org | Not stated | **Yes, scales to zero after 1 h without traffic** | 512 MB, 0.1 vCPU, 2 GB SSD | No volumes on free | ok | Frankfurt or Washington only | Ruled out (sleeps, no disk) |
| Render Free | Free web service, 750 h/month | Not for free services | **Yes, after 15 min without inbound traffic** (~1 min to wake) | 512 MB, 0.1 CPU | No (ephemeral) | ok | not stated on the free page | Ruled out (sleeps, no disk) |
| Fly.io | Free plan: $1 starting credit; $5/month usage **only with a card**; over $5 moves to the paid Developer plan automatically | Card needed for the $5/month | No | 3 machines, 5 GB volumes | Yes | in the $5 | Sydney region exists (not on the pricing page) | Ruled out: card + automatic paid overflow breaks the no-paid rule |
| Railway Free | $5 usage a month, renews; trial $5 / 30 days | **No card** | "Serverless": sleeps after 5-10 min **without outbound traffic** (this app always has outbound traffic); always-on is listed as a Hobby (paid) feature | 0.5 GB RAM, up to 1 vCPU per service | One 0.5 GB volume | $0.05/GB from the $5 | No region choice on Free | **Fallback only**: likely runs out of credit before month end (~$5-7/month of usage), volume fills in ~2 weeks |
| Deta Space | Shut down in 2024 (from memory, not re-checked) | | | | | | | Gone |
| Static front end (Cloudflare Pages / GitHub Pages) + engine elsewhere | Free | No | Static never sleeps | n/a | n/a | ok | Cloudflare AU edge | Does not remove the need for an always-on engine (the price, books and bots are server-side); worth it later only to serve the static page from a CDN |

Notes on the table:

- Oracle: compute, storage, outbound and reclamation rules from Oracle's "Always Free
  Resources" page (docs.oracle.com, © 2026); card hold wording from the Oracle Free Tier
  FAQ (oracle.com/cloud/free/faq). Sign-up problems (card rejections, A1 "out of capacity"
  in busy regions) are widely reported by users; they are anecdotal but common.
- Google: docs.cloud.google.com/free/docs/free-cloud-features.
- Hugging Face: huggingface.co/docs/hub/spaces-overview ("Gradio and Docker Spaces run on
  compute and require a paid plan to create").
- Koyeb: koyeb.com/docs/reference/instances. Render: render.com/docs/free.
- Fly.io: docs.fly.io/about/pricing. Railway: docs.railway.com/reference/pricing/free-trial,
  /plans and /app-sleeping.
- Terms of service: a 24/7 process is normal use of a VM (Oracle, Google). On sleep-based
  platforms (Railway, Render, Koyeb) keeping a free service awake by design or with
  external pings goes against the intent of the free plan; not recommended. Oracle's
  reclamation rule is about idle VMs; this app is not idle in CPU or memory terms at the
  recommended size.

## Recommendation

**Primary: Oracle Cloud Always Free, home region Sydney (or Melbourne), one
`VM.Standard.A1.Flex` with 1 OCPU and 2 GB, Ubuntu 24.04, run with systemd.** It is the only
option that is free with no time limit, always on, has a real disk, sits in Australia, and
has ample outbound traffic. 2 GB (not more) keeps memory use above Oracle's 20% idle line.
If A1 capacity is short, use `VM.Standard.E2.1.Micro` (1 GB + 2 GB swap) in the same account.

**Fallback: Railway Free (Docker, no card)**, best effort only, if the Oracle card check
cannot be passed: expect it to stop when the $5 runs out late in the month, and the 0.5 GB
volume to need pruning. Everything else free either sleeps, has no disk, is outside
Australia with billed egress to Australia, or needs a card with automatic paid overflow.

Main risk on any cloud host: **Yahoo rate-limits data-centre addresses** more than home
connections. The oracle already copes with fetch failures (feed status, holds), and the
history can be seeded from this PC (`scripts/pack_seed.py`), but the live delayed prices
and nowcast inputs come from Yahoo. Check `/health` "feed" for the first days after the
move; if Yahoo blocks the VM, the options are free: slower polling, or more weight on the
Hyperliquid xyz feeds (workstream A).

## What the user does (needs approval first)

1. Approve the Oracle Cloud Free Tier sign-up (own email, card for identity check only,
   home region Sydney or Melbourne, stay on Free Tier; do not upgrade to Pay As You Go).
2. Create the VM, add the ingress rule for ports 80/443, keep the SSH key private
   (`deploy/oracle-cloud.md`, steps 2 to 4).
3. Run `deploy/setup_vm.sh` on the VM, optionally upload a seed (`scripts/pack_seed.py`),
   and check `/health` and `/trade` (steps 5 to 7).
4. Decide whether the PC's market (accounts, trade history) moves to the cloud
   (`--with-state`) and the Windows auto-start is removed, so only one market runs.

## What was built for this (branch of workstream C)

- `config/runtime.py`: settings from environment variables (data folder, gateway host and
  port, `PORT`, public mode, blocked routes, trusted proxy, first-boot download, oracle
  watchdog, log file). Unset means the local behaviour is unchanged.
- `engine/gateway.py`: the one public port. Reverse proxy to the market service (which
  stays on 127.0.0.1); gzip (the trader page's `/perp/reference` drops from 23 KB to 4 KB);
  in public mode blocks the back-end routes, drops `cash` from account opening, caps bodies
  and rate-limits writes and new accounts. The oracle's API is never exposed.
- `engine/launch.py`: SIGTERM handling and graceful stop (SIGINT to each service on Linux so
  it saves state), non-blocking restarts with backoff, oracle staleness watchdog, first-boot
  history download, settings from the environment; local use unchanged.
- `Dockerfile`, `.dockerignore`: uv with the locked dependencies, slim Python 3.12, non-root,
  `/app/data` volume, health check. Docker is not installed on this PC, so the image has
  not been built here.
- `deploy/`: Oracle guide, Railway guide, VM setup and update scripts, systemd unit
  (`Restart=always`), Caddy HTTPS config, cloud-init, endpoint list.
- `scripts/pack_seed.py`: packs the cache (and optionally the state) for the VM.
- Tests: `tests/test_runtime.py`, `tests/test_launch.py`, `tests/test_gateway.py`,
  `tests/test_pack_seed.py`. A local smoke run (spare ports, offline, public mode) served
  `/trade`, blocked `/chart`, kept `/chart/tickers`, and opened a perp account at the default
  balance when asked for 99,999,999.

## Open items

- Not yet verified on Linux: the SIGTERM path, `setup_vm.sh`, the Docker build (no Docker or
  VM here). Do this on the VM after sign-up.
- For `engine/service.py` (other workstream): account authentication, hide the oracle
  file path in `/health`, cap or expire accounts, prune old trade/chart logs, and hide the
  "Back end" link when `/chart` is blocked (`deploy/README.md`).
- `ingest/yahoo.DATA_DIR` is fixed to `<repo>/data`; reading `ASX_DATA_DIR` there (one line)
  would let the cache move with the state. Not needed for the recommended setups.

## Linux test (2026-12-22)

`setup_vm.sh --src` on Ubuntu 24.04 (amd64) in a container booted with systemd, with Oracle's
closing REJECT firewall rule added, offline on **made-up** price history:

- Install, a second run (nothing duplicated), firewall rules placed before the REJECT, Caddy HTTPS
  with its local certificate, all 51 markets live, orders through the public gateway: all worked.
- Memory about 260 to 290 MB (limit 900 MB).
- Stop with SIGTERM: 1.5 s with state saved, and accounts intact after a restart.
- Fixed: SIGTERM was ignored during the first-boot download, so systemd killed the launcher after
  45 s. It now stops in under a second. The gateway also starts first and answers 502 "starting"
  instead of refusing connections.

Docker: the unmodified Dockerfile built in about 30 s and ran as the non-root user, health check
answering, stop in 1.5 s with exit code 0, account kept in the volume. Docker Hub was rate-limiting, so
the base was uv's `python3.12-bookworm-slim`, not `python:3.12-slim-bookworm` itself. Image: 971 MB on disk.

Real data from this cloud address: the first-boot Yahoo download took about 2.5 minutes with no rate
limit, and Hyperliquid and ASX announcements answered. Another host's address may differ.

Not tested: the uv download from astral.sh (uv came from GitHub releases), `git clone` mode,
`update.sh`, a real Let's Encrypt certificate and an ARM VM.
