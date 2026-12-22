#!/usr/bin/env bash
# Set up (or re-run to repair) the ASX 24/7 paper market on a fresh Ubuntu 24.04 VM, e.g. an
# Oracle Cloud Always Free instance (deploy/oracle-cloud.md). Paper money only. Idempotent.
#
#   sudo bash setup_vm.sh [--src DIR | --repo URL [--branch main]] [--site HOST] [--no-caddy]
#
#   --src DIR     use a copy of the repo you uploaded (scp) instead of cloning
#   --repo URL    git URL to clone (default below; a private repo needs your own git access)
#   --site HOST   public host name for HTTPS, e.g. 203-0-113-7.sslip.io or your domain
#   --no-caddy    no reverse proxy (then reach the gateway yourself, e.g. an SSH tunnel)
#
# What it does: installs git, curl and Caddy from Ubuntu; creates the system user `asx`; puts
# the code in /opt/asx-perps; installs uv (pinned) and the locked dependencies; writes
# /etc/asx-perps.env (once; your edits are kept); installs and starts the systemd unit
# asx-perps.service (Restart=always); opens ports 80 and 443 in the VM's own firewall; adds a
# swap file on small VMs. No accounts, keys or secrets are created.
set -euo pipefail

REPO_URL="https://github.com/avastious/asx-paper-trade.git"
BRANCH="main"
SRC=""
SITE=""
CADDY=1
APP=/opt/asx-perps
UV_VERSION=0.13.15

while [ $# -gt 0 ]; do
    case "$1" in
        --src) SRC="$2"; shift 2 ;;
        --repo) REPO_URL="$2"; shift 2 ;;
        --branch) BRANCH="$2"; shift 2 ;;
        --site) SITE="$2"; shift 2 ;;
        --no-caddy) CADDY=0; shift ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "unknown option $1" >&2; exit 2 ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
say() { echo "== $*"; }

say "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q git curl ca-certificates rsync iptables-persistent
if [ "$CADDY" -eq 1 ]; then apt-get install -y -q caddy; fi

say "swap (small VMs only)"
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 2000 ] && ! swapon --show | grep -q /swapfile; then
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

say "user and code in $APP"
id asx >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin asx
mkdir -p "$APP"
if [ -n "$SRC" ]; then
    rsync -a --delete --exclude data --exclude .venv --exclude .git "$SRC"/ "$APP"/
elif [ -d "$APP/.git" ]; then
    sudo -u asx git -C "$APP" fetch -q origin "$BRANCH" && sudo -u asx git -C "$APP" checkout -q "$BRANCH" \
        && sudo -u asx git -C "$APP" pull -q --ff-only origin "$BRANCH"
else
    chown asx:asx "$APP"
    sudo -u asx git clone -q --branch "$BRANCH" "$REPO_URL" "$APP"
fi
mkdir -p "$APP/data"
chown -R asx:asx "$APP"

say "uv $UV_VERSION and the locked dependencies"
if ! command -v uv >/dev/null || ! uv --version | grep -q "$UV_VERSION"; then
    curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
sudo -u asx env HOME="$APP" UV_CACHE_DIR="$APP/data/.cache/uv" bash -c "cd $APP && uv sync --locked --no-dev"

say "settings and service"
[ -f /etc/asx-perps.env ] || install -m 0644 "$APP/deploy/asx-perps.env" /etc/asx-perps.env
if [ -n "$SITE" ] && ! grep -q '^ASX_PUBLIC_BASE_URL=' /etc/asx-perps.env; then
    echo "ASX_PUBLIC_BASE_URL=https://$SITE" >> /etc/asx-perps.env
fi
install -m 0644 "$APP/deploy/asx-perps.service" /etc/systemd/system/asx-perps.service
systemctl daemon-reload
systemctl enable asx-perps >/dev/null
systemctl restart asx-perps

if [ "$CADDY" -eq 1 ]; then
    say "Caddy (HTTPS) and the VM firewall"
    if [ -n "$SITE" ]; then
        sed "s/^SITE {/$SITE {/" "$APP/deploy/Caddyfile" > /etc/caddy/Caddyfile
    else
        sed "s/^SITE {/:80 {/" "$APP/deploy/Caddyfile" | grep -v Strict-Transport-Security > /etc/caddy/Caddyfile
    fi
    systemctl enable caddy >/dev/null
    systemctl reload-or-restart caddy
    for port in 80 443; do
        if ! iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
            # Oracle's Ubuntu images end INPUT with a REJECT rule: insert just before it.
            n=$(iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" {print $1; exit}')
            if [ -n "$n" ]; then iptables -I INPUT "$n" -p tcp --dport "$port" -m state --state NEW -j ACCEPT
            else iptables -A INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT; fi
        fi
    done
    netfilter-persistent save >/dev/null
fi

say "done"
echo "Status:  systemctl status asx-perps      Logs: journalctl -u asx-perps -f"
echo "Health:  curl -s http://127.0.0.1:8080/health | head -c 300; echo"
if [ -n "$SITE" ]; then echo "Site:    https://$SITE/trade"; else echo "Site:    http://<public-ip>/trade"; fi
echo "Remember the cloud firewall too (Oracle: VCN security list ingress for TCP 80 and 443)."
