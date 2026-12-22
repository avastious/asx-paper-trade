#!/usr/bin/env bash
# Check a fresh install end to end through the public port: bash deploy/smoke.sh vm|docker
# Used by .github/workflows/linux.yml. It restarts the service, so don't run it on a live site.
set -euo pipefail
MODE="${1:?vm or docker}"
URL=http://127.0.0.1
WAIT_MINUTES="${WAIT_MINUTES:-25}"

live() {   # wait for a fresh oracle and priced markets
    for _ in $(seq $((WAIT_MINUTES * 6))); do
        if curl -sf -m 10 "$URL/api/markets" | python3 -c '
import json, sys
d = json.load(sys.stdin)
ok = [m for m in d["markets"] if m["price"] and not m["stale"]]
print(len(ok), "of", len(d["markets"]), "markets live")
sys.exit(0 if not d["oracle_stale"] and len(ok) >= 45 and any(m["code"] == "XJO" for m in ok) else 1)' 2>/dev/null; then
            return 0
        fi
        sleep 10
    done
    echo "no live prices after $WAIT_MINUTES minutes"; curl -s -m 10 "$URL/health" || true; return 1
}
code() { curl -s -m 10 -o /dev/null -w '%{http_code}' "$@"; }
expect() { local want="$1"; shift; local got; got=$(code "$@"); [ "$got" = "$want" ] || { echo "want $want got $got: $*"; exit 1; }; }

live
KEY=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
J='Content-Type: application/json'
for p in / /markets /trade; do expect 200 "$URL$p"; done
expect 404 "$URL/chart"
expect 200 -H "$J" -H "X-Account-Key: $KEY" -d '{"id":"smoke"}' "$URL/perp/accounts"
ORDER='{"account":"smoke","ticker":"CBA.AX","side":"buy","type":"market","qty":1,"leverage":1}'
expect 403 -H "$J" -d "$ORDER" "$URL/perp/orders"
curl -sf -H "$J" -H "X-Account-Key: $KEY" -d "$ORDER" "$URL/perp/orders"; echo
position() { curl -sf -H "X-Account-Key: $KEY" "$URL/perp/account?id=smoke" | python3 -c '
import json, sys
d = json.load(sys.stdin); print(json.dumps(d)[:400]); assert "CBA.AX" in json.dumps(d["positions"])'; }
position
echo "restarting"
if [ "$MODE" = vm ]; then sudo systemctl restart asx-perps; else docker restart -t 40 asx-perps; fi
sleep 5; live; position
echo "smoke test passed; feed:"
curl -s "$URL/health" | python3 -c 'import json, sys; print(json.dumps(json.load(sys.stdin)["feed"])[:600])'
