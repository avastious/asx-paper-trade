# Deploying the ASX 24/7 paper market

Everything runs as one launcher process (`python -m engine.launch`) that supervises the
oracle (fair price) and the market (books, bots, perps, paper demo flow), plus a small
public gateway (`engine/gateway.py`) on one HTTP port. Paper money only.

Host comparison and the reasons for the choice: `reports/cloud_hosting.md`.

| Guide | Host | Cost | Card at sign-up |
|---|---|---|---|
| [oracle-cloud.md](oracle-cloud.md) (recommended) | Oracle Cloud Always Free VM, Sydney or Melbourne | free, no time limit | yes, identity check only (temporary hold, no charge) |
| [railway.md](railway.md) (best-effort fallback) | Railway Free plan, Docker | free, $5 a month of usage | no |

No host is set up yet. `setup_vm.sh`, the systemd unit and Caddy were tested on 2026-12-22 in an
Ubuntu 24.04 container running systemd (details: `reports/cloud_hosting.md`). The sign-up and every login are for the
user to do and approve.

## Files

- `../Dockerfile`, `../.dockerignore`: one container (uv, locked dependencies, non-root user
  `asx`, state in the `/app/data` volume, health check on `/health`).
- `setup_vm.sh`: one-shot, re-runnable setup for an Ubuntu 24.04 VM (systemd, Caddy HTTPS,
  firewall, swap). `update.sh`: pull, sync, restart.
- `asx-perps.service`: systemd unit (`Restart=always`, graceful stop). `asx-perps.env`: the
  settings it reads. `Caddyfile`: HTTPS reverse proxy. `cloud-init.yaml`: optional
  first-boot script (public repo only).
- `../scripts/pack_seed.py`: packs this PC's data cache (and optionally accounts and state)
  so the cloud copy starts quickly and keeps its history.

## Settings

All in `config/runtime.py` (environment variables). With none set, the app behaves as it
does on this PC. The cloud ones:

| Variable | Cloud value | Meaning |
|---|---|---|
| `ASX_HTTP_HOST` | `0.0.0.0` (container) / `127.0.0.1` (VM behind Caddy) | where the gateway listens |
| `ASX_HTTP_PORT` or `PORT` | `8080` | gateway port; unset means no gateway |
| `ASX_PUBLIC_MODE` | `1` | back-end routes off, fixed starting balance, rate limits |
| `ASX_TRUST_PROXY` | `1` behind Caddy only | client address from X-Forwarded-For |
| `ASX_BOOTSTRAP_CACHE` | `1` | first boot downloads missing Yahoo history |
| `ASX_ORACLE_RESTART_AFTER` | `600` | restart the oracle if it stops publishing |
| `ASX_PUBLIC_BASE_URL` | `https://...` | printed address |
| `ASX_DATA_DIR` | leave unset | state folder; the Yahoo cache stays in `<repo>/data`, so mount the disk there |

The oracle (8765) and market (8766) always bind 127.0.0.1. Only the gateway is public.

## Public endpoints (public mode)

Open (read only): `/`, `/markets`, `/api/markets`, `/trade`, `/trade/candles`,
`/static/vendor/*`, `/health` (without file paths), `/chart/tickers` (the trade page uses
it), `/perp/reference`, `/perp/book`, `/perp/trades` and `/perp/liquidations` (other
traders' ids shown as "other"), `/perp/funding`, `/perp/insurance`.

Needs the account's own key (`X-Account-Key`, made by the browser; the server keeps only its
SHA-256 in `data/market/account_keys.json`): `GET /perp/account`, `/perp/positions`, `POST
/perp/orders`, `/perp/cancel`, `/perp/leverage`, `/perp/margin` (240 writes a client a
minute, 16 KB bodies). `POST /perp/accounts` opens an account and records its key (any
`cash` field is dropped; 10 a client address an hour, 5,000 accounts in total). Accounts
without a recorded key, such as ones made locally, cannot be used through the public site.
Serve the site over HTTPS, or keys travel in the clear.

Blocked (`ASX_PUBLIC_BLOCK`, default): the back-end view (`/chart`, `/chart/series`,
`/chart/trades`) and all spot routes. The oracle's own API is never exposed.

Known gaps in the market service, for whoever owns `engine/service.py` (not changed here):

1. **Authentication** is done by the gateway in public mode only (above). The market service
   itself has none, so it must stay on 127.0.0.1.
2. `/health` shows the oracle file's full path; drop it or make it relative in public mode.
3. Account count is unbounded (state and trade logs grow); the gateway's per-address
   limit slows this but a cap or expiry for idle accounts belongs in the service.
4. Trade logs under `data/market/**/trades/` grow without limit; a retention rule (keep N
   days) is needed for small disks.
5. The trader page links to `/chart` ("Back end"); hide the link when the route is blocked.
