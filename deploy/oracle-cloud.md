# Oracle Cloud Always Free (recommended host)

A small Linux VM in Oracle's Sydney or Melbourne region that is free with no time limit
(Always Free), runs 24/7 without visitors, keeps its disk across restarts, and allows
10 TB a month of outbound traffic. Paper money only; nothing here costs money as long as
the account stays on the Free Tier and only Always Free shapes are used.

Steps 1 to 3 are the user's own (sign-up, login, key): **they need the user's approval and
are not done by the agents.**

## 1. Sign up (user, needs approval)

1. Go to <https://www.oracle.com/cloud/free/> and choose "Start for free".
2. Use your own email; choose **Home Region: Australia East (Sydney)** or **Australia
   Southeast (Melbourne)**. The home region cannot be changed later, and Always Free VMs
   only run in the home region.
3. Oracle asks for a credit or debit card **for identity verification only**. It places a
   temporary authorisation hold (removed by the bank in a few days); Always Free use is not
   charged. Prepaid, virtual and single-use cards are refused.
4. Stay on the **Free Tier** account type. Do **not** click "Upgrade to Pay As You Go":
   that makes later usage beyond the free limits billable. (Pay As You Go accounts are
   protected from idle reclamation and get more capacity, but they carry billing risk, so it
   would need a separate, explicit decision.)
5. The US$300 / 30-day trial credit that comes with sign-up is not needed and simply
   expires; Always Free resources keep running afterwards.

## 2. Create the VM (user, in the Oracle console)

Compute > Instances > Create instance:

- **Image:** Canonical Ubuntu 24.04 (the "aarch64" build for Ampere).
- **Shape:** Ampere > `VM.Standard.A1.Flex`, **1 OCPU, 2 GB memory**, inside the A1 free
  allowance (1,500 OCPU-hours and 9,000 GB-hours a month, i.e. 2 OCPU / 12 GB running all
  month, per Oracle's Always Free page in December 2026). Check the console shows the
  "Always Free-eligible" label on the shape before creating.
  - Why small: Oracle may reclaim an Always Free VM that is idle for 7 days (CPU 95th
    percentile, network and, on A1, memory all under 20%). The app uses ~300 MB, so 2 GB
    keeps memory use above 20%.
  - If A1 says "Out of capacity" (common in Sydney), retry later or another availability
    domain, or use `VM.Standard.E2.1.Micro` (AMD, 1/8 OCPU, 1 GB, Always Free); the setup
    script adds 2 GB of swap there. The micro is slower; turn the demo flow down if CPU is
    pegged (`ASX_DEMO_FLOW=0` in `/etc/asx-perps.env`).
- **Networking:** create a new VCN with a public subnet; **assign a public IPv4 address**.
- **SSH keys:** "Generate a key pair for me" and download the private key (keep it private;
  it is a secret and stays with the user), or paste your own public key.
- **Boot volume:** the default (about 47 to 50 GB) is inside the 200 GB free allowance.
- Optional: paste `deploy/cloud-init.yaml` under Advanced options > Management (only works
  if the GitHub repo is public); otherwise do step 5 by hand.

## 3. Open the ports (user, in the Oracle console)

Networking > Virtual cloud networks > your VCN > Security lists > Default > Add ingress
rules: source `0.0.0.0/0`, TCP, destination ports `80` and `443`. (Port 22 for SSH is open
by default.) The VM's own firewall is opened by the setup script.

## 4. Log in

```
ssh -i path/to/private.key ubuntu@<public-ip>
```

## 5. Install the app

If the GitHub repo is public:

```
git clone https://github.com/avastious/asx-paper-trade.git ~/asx-src
sudo bash ~/asx-src/deploy/setup_vm.sh --src ~/asx-src --site <ip-with-dashes>.sslip.io
```

If it is private, upload a copy from this PC instead (no git credentials on the VM), from
PowerShell in the repo folder:

```
git archive --format=tar.gz -o asx-src.tar.gz HEAD
scp -i path\to\private.key asx-src.tar.gz ubuntu@<public-ip>:~
ssh -i path\to\private.key ubuntu@<public-ip> "mkdir -p asx-src && tar -xzf asx-src.tar.gz -C asx-src && sudo bash asx-src/deploy/setup_vm.sh --src ~/asx-src --site <ip-with-dashes>.sslip.io"
```

`<ip-with-dashes>.sslip.io` (e.g. `203-0-113-7.sslip.io` for 203.0.113.7) is a free host
name that needs no account and resolves to your IP, so Caddy can get a free Let's Encrypt
certificate. A domain you own works the same way. Without `--site` the site is plain HTTP on
port 80.

## 6. Seed the data (recommended)

Yahoo often rate-limits cloud addresses, so copying this PC's cache makes the first start
quick and reliable (otherwise `ASX_BOOTSTRAP_CACHE=1` downloads it, throttled). On this PC:

```
uv run python scripts/pack_seed.py                 # history only, ~100 MB
uv run python scripts/pack_seed.py --with-state    # also accounts, positions, trade logs
scp -i path\to\private.key seed.tar.gz ubuntu@<public-ip>:~
```

On the VM:

```
sudo systemctl stop asx-perps
sudo -u asx tar -xzf ~/seed.tar.gz -C /opt/asx-perps/data
sudo systemctl start asx-perps
```

If you carry the state over, stop the PC's copy (`scripts\uninstall_autostart.ps1`) so two
markets do not run with the same accounts.

## 7. Check

```
systemctl status asx-perps
journalctl -u asx-perps -f            # both services' output
curl -s http://127.0.0.1:8080/health  # through the gateway
```

Then open `https://<ip-with-dashes>.sslip.io/trade`. The back end (`/chart`) is blocked in
public mode; to see it, use an SSH tunnel to the market itself:
`ssh -i key -L 8766:127.0.0.1:8766 ubuntu@<public-ip>` and open http://127.0.0.1:8766/chart.

## Running it

- **Restarts:** systemd restarts the launcher if it exits (`Restart=always`); the launcher
  restarts a crashed service with backoff (10 s doubling to 5 min) and restarts the oracle if
  it stops publishing for 10 minutes. The VM restarts the service on boot.
- **State** is in `/opt/asx-perps/data` on the boot volume: kept across restarts, reboots
  and updates. Back up with `sudo tar -czf ~/asx-data.tgz -C /opt/asx-perps data` and `scp`
  it home now and then (the boot volume is not backed up automatically).
- **Update:** `sudo bash /opt/asx-perps/deploy/update.sh` (git clone) or, for an uploaded
  copy, upload the new archive, extract to `~/asx-src` and
  `sudo bash ~/asx-src/deploy/update.sh --src ~/asx-src`. State is kept.
- **Settings:** edit `/etc/asx-perps.env`, then `sudo systemctl restart asx-perps`.
- **Stop:** `sudo systemctl stop asx-perps` (state is saved on the way down).

## Limits to expect

- A1: 2 OCPU / 12 GB free in total; this uses 1 OCPU / 2 GB. Network: 10 TB a month
  outbound (an open trader page polls about 5 to 10 KB/s gzipped, 20 to 35 MB an hour, so thousands of
  user-hours a day fit).
- Idle reclamation: unlikely at these settings (memory above 20%), but if Oracle stops the
  VM it can be started again from the console; the disk is kept.
- Always Free accounts get no Oracle support.
