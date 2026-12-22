#!/usr/bin/env bash
# Update the VM to the latest code and restart: sudo bash /opt/asx-perps/deploy/update.sh
# (or with --src DIR for an uploaded copy). State in /opt/asx-perps/data is kept; the
# services save it on the way down (SIGTERM, then SIGINT to each service).
set -euo pipefail
APP=/opt/asx-perps
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
if [ "${1:-}" = "--src" ]; then
    rsync -a --delete --exclude data --exclude .venv --exclude .git "$2"/ "$APP"/
    chown -R asx:asx "$APP"
else
    sudo -u asx git -C "$APP" pull --ff-only
fi
sudo -u asx env HOME="$APP" UV_CACHE_DIR="$APP/data/.cache/uv" bash -c "cd $APP && uv sync --locked --no-dev"
install -m 0644 "$APP/deploy/asx-perps.service" /etc/systemd/system/asx-perps.service
systemctl daemon-reload
systemctl restart asx-perps
sleep 20
curl -fsS http://127.0.0.1:8080/health >/dev/null && echo "up" || { echo "not answering yet: journalctl -u asx-perps -n 50"; exit 1; }
