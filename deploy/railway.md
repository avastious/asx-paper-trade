# Railway Free plan (best-effort fallback)

Use only if the Oracle sign-up is not possible (for example the card check fails). It needs
no card, but it is **not** a dependable 24/7 home for this app; read the limits first.
Sign-up and login are the user's own and need approval; nothing here has been done.

## Limits (Railway docs, checked 2026-12-22)

- $5 of usage a month, no card. When it runs out, **services stop until the next billing
  cycle**; the volume is kept. Prices: RAM $10 per GB-month, CPU $20 per vCPU-month,
  egress $0.05 per GB.
- This app needs about 0.3 GB RAM (~$3) and 0.1 to 0.2 vCPU on average (~$2 to $4): it
  will likely run out before the month ends. `ASX_DEMO_FLOW=0` lowers CPU.
- Free services "run serverless": they sleep after 5 to 10 minutes **without outbound
  traffic**. This app polls Yahoo, Hyperliquid and ASX every few seconds, so in practice it
  should not sleep, but Railway states always-on is a paid (Hobby) feature, so do not rely
  on it.
- One volume of 0.5 GB. The history cache is ~100 MB and the market's trade and chart logs
  grow ~20 to 40 MB a day, so the volume fills in a couple of weeks unless old trade logs
  are pruned.
- No region choice on Free (likely US or EU: ~200 ms from Australia; fine for paper).
- 0.5 GB RAM per service: enough, with little headroom.

## Steps (user)

1. Sign up at <https://railway.com> (GitHub login or email; no card) and stay on Free.
2. New Project > Deploy from GitHub repo > `avastious/asx-paper-trade` (grant Railway read
   access to that one repo only). Railway finds the `Dockerfile` and builds it.
3. Service > Settings > Networking > Generate Domain (a free `*.up.railway.app` address,
   HTTPS included). Railway sets `PORT`, which the gateway listens on (the image defaults it to 8080).
4. Service > Volumes > add a volume mounted at **`/app/data`** (keeps the cache, accounts and
   state across restarts and deploys).
5. Variables (the Dockerfile already sets the rest): `ASX_PUBLIC_BASE_URL=https://<domain>`;
   optionally `ASX_DEMO_FLOW=0` to save credit. Railway mounts volumes as root, while the
   image runs as the non-root user `asx`; if the log shows "Permission denied" under
   `/app/data`, add `RAILWAY_RUN_UID=0` (Railway's documented switch to run as root).
6. Deploy, then open `https://<domain>/health` and `/trade`. The first boot downloads the
   history (a few minutes; Yahoo may rate-limit cloud addresses, in which case it retries
   with backoff).

Updates: push to the branch Railway watches; it rebuilds and restarts, keeping the volume.
