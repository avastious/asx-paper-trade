"""engine/gateway.py: public gateway in front of the market service (ephemeral ports only)."""
import gzip
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from config.runtime import ACCOUNTS_PER_HOUR_PER_CLIENT, MAX_BODY_BYTES, load
from engine.gateway import Gateway, RateLimiter, start_gateway


@pytest.fixture()
def upstream():
    """A stand-in market service on an ephemeral 127.0.0.1 port that echoes requests."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def _send(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            seen.append(("GET", self.path, None))
            self._send({"path": self.path, "pad": "x" * 3000})

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            seen.append(("POST", self.path, body))
            self._send({"path": self.path, "body": body})

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], seen
    srv.shutdown()


def _gw(env, upstream_port):
    s = load({"ASX_HTTP_PORT": "18080", **env})
    srv = start_gateway(s, host="127.0.0.1", port=0, upstream_port=upstream_port)
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _req(url, body=None, headers=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    r = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_forwards_everything_when_not_public(upstream):
    port, seen = upstream
    srv, base = _gw({}, port)
    try:
        code, _, body = _req(base + "/chart/series?ticker=BHP.AX")
        assert code == 200 and json.loads(body)["path"] == "/chart/series?ticker=BHP.AX"
        code, _, body = _req(base + "/perp/accounts", {"id": "a", "cash": 5})
        assert json.loads(body)["body"] == {"id": "a", "cash": 5}
    finally:
        srv.shutdown()


KEY, OTHER = "k" * 64, "z" * 64


def test_public_mode_blocks_backend_and_strips_cash(upstream, tmp_path):
    port, seen = upstream
    srv, base = _gw({"ASX_PUBLIC_MODE": "1", "ASX_DATA_DIR": str(tmp_path)}, port)
    try:
        for p in ("/chart", "/chart/series?ticker=BHP.AX", "/chart/trades?ticker=BHP.AX", "/trades", "/account?id=a"):
            assert _req(base + p)[0] == 404
        for p in ("/chart/tickers", "/trade", "/", "/markets", "/api/markets"):       # the site's pages
            assert _req(base + p)[0] == 200
        assert _req(base + "/orders", {"account": "a"})[0] == 404                     # spot is not public
        code, _, body = _req(base + "/perp/accounts", {"id": "acc", "cash": 1e12}, {"X-Account-Key": KEY})
        assert code == 200 and json.loads(body)["body"] == {"id": "acc"}
        assert _req(base + "/perp/orders", b"x" * (MAX_BODY_BYTES + 1))[0] == 413
        assert not any(p.startswith("/chart/series") for _, p, _ in seen)
    finally:
        srv.shutdown()


def test_an_account_needs_its_own_key(upstream, tmp_path):
    port, seen = upstream
    env = {"ASX_PUBLIC_MODE": "1", "ASX_DATA_DIR": str(tmp_path)}
    srv, base = _gw(env, port)
    order = {"account": "acc", "ticker": "BHP.AX", "side": "buy", "qty": 1}
    try:
        assert _req(base + "/perp/accounts", {"id": "acc"})[0] == 400                   # no key
        assert _req(base + "/perp/accounts", {"id": "acc"}, {"X-Account-Key": "short"})[0] == 400
        assert _req(base + "/perp/accounts", {"id": "acc"}, {"X-Account-Key": KEY})[0] == 200
    finally:
        srv.shutdown()
    srv, base = _gw(env, port)                                                        # keys survive a restart
    try:
        n = len(seen)
        for path in ("/perp/orders", "/perp/cancel", "/perp/leverage", "/perp/margin"):
            assert _req(base + path, order)[0] == 403
            assert _req(base + path, order, {"X-Account-Key": OTHER})[0] == 403
        assert _req(base + "/perp/orders", {**order, "account": "nobody"}, {"X-Account-Key": KEY})[0] == 403
        assert _req(base + "/perp/account?id=acc", headers={"X-Account-Key": OTHER})[0] == 403
        assert _req(base + "/perp/account?id=nobody", headers={"X-Account-Key": KEY})[0] == 404
        assert _req(base + "/perp/account?id=acc&id=b", headers={"X-Account-Key": KEY})[0] == 400
        assert len(seen) == n                                                         # none reached the market
        assert _req(base + "/perp/orders", order, {"X-Account-Key": KEY})[0] == 200
        assert _req(base + "/perp/account?id=acc", headers={"X-Account-Key": KEY})[0] == 200
        assert KEY not in (tmp_path / "market" / "account_keys.json").read_text()     # only its hash is stored
    finally:
        srv.shutdown()


def test_a_browser_that_forgot_its_account_gets_it_back_from_the_cookie(upstream, tmp_path):
    port, _ = upstream
    env = {"ASX_PUBLIC_MODE": "1", "ASX_DATA_DIR": str(tmp_path)}
    srv, base = _gw(env, port)
    try:
        _, h, _ = _req(base + "/perp/accounts", {"id": "acc"}, {"X-Account-Key": KEY})
        sc = h["Set-Cookie"]
        assert "HttpOnly" in sc and "SameSite=Strict" in sc and "Secure" not in sc      # plain http here
        cookie = {"Cookie": "other=1; " + sc.split(";")[0]}
        code, h, body = _req(base + "/account/restore", headers=cookie)
        assert code == 200 and json.loads(body) == {"id": "acc", "key": KEY} and h["Cache-Control"] == "no-store"
        for bad in ({}, {"Cookie": f"asx_account=acc.{OTHER}"}, {"Cookie": "asx_account=acc"}, {"Cookie": "asx_account"}):
            assert _req(base + "/account/restore", headers=bad)[0] == 404
        # the recovery code on another device: viewing the account with its key backs it up there too
        _, h, _ = _req(base + "/perp/account?id=acc", headers={"X-Account-Key": KEY})
        assert h["Set-Cookie"].startswith(f"asx_account=acc.{KEY};")
        _, h, _ = _req(base + "/perp/account?id=acc", headers={"X-Account-Key": KEY, **cookie})
        assert h["Set-Cookie"] is None                                                   # already backed up
        assert _req(base + "/perp/account?id=acc", headers={"X-Account-Key": OTHER})[1]["Set-Cookie"] is None
        assert _req(base + "/perp/account?id=acc", headers=cookie)[0] == 403             # the cookie alone never trades
        for bad_id in ("a;b", "x" * 41, "a.b", 5):
            assert _req(base + "/perp/accounts", {"id": bad_id}, {"X-Account-Key": KEY})[0] == 400
        assert _req(base + "/perp/accounts", {"id": "acc2"}, {"X-Account-Key": "k" * 40 + ";"})[0] == 400
    finally:
        srv.shutdown()
    gw = Gateway(load({**env, "ASX_PUBLIC_BASE_URL": "https://asx.example.org"}))
    assert "Secure" in gw.set_cookie("GET", "/perp/account?id=acc", b"", 200, KEY, None)["Set-Cookie"]


def test_feeds_hide_other_accounts_and_health_hides_paths(tmp_path):
    gw = Gateway(load({"ASX_PUBLIC_MODE": "1", "ASX_DATA_DIR": str(tmp_path)}))
    gw.keys.record("a", KEY)
    trades = json.dumps([{"buyer": "a", "seller": "b", "price": 1}, {"buyer": "a~BHP.AX", "seller": "ab"}]).encode()
    mine = json.loads(gw.after_reply("GET", "/perp/trades?limit=5", b"", 200, trades, "a", KEY))
    assert mine == [{"buyer": "a", "seller": "other", "price": 1}, {"buyer": "a~BHP.AX", "seller": "other"}]
    for key in (None, OTHER):
        out = json.loads(gw.after_reply("GET", "/perp/trades", b"", 200, trades, "a", key))
        assert {v for t in out for k, v in t.items() if k != "price"} == {"other"}
    liq = json.dumps({"liquidations": [{"account": "b"}], "adl": [{"bankrupt": "b", "counterparty": "c"}]}).encode()
    out = gw.after_reply("GET", "/perp/liquidations", b"", 200, liq, None, None)
    assert json.loads(out) == {"liquidations": [{"account": "other"}], "adl": [{"bankrupt": "other", "counterparty": "other"}]}
    h = json.dumps({"oracle_stale": False, "oracle_file": "/x", "recovered_state_files": []}).encode()
    assert json.loads(gw.after_reply("GET", "/health", b"", 200, h, None, None)) == {"oracle_stale": False}


def test_gzip_when_accepted(upstream):
    port, _ = upstream
    srv, base = _gw({}, port)
    try:
        code, headers, body = _req(base + "/perp/reference", headers={"Accept-Encoding": "gzip"})
        assert code == 200 and headers["Content-Encoding"] == "gzip"
        assert json.loads(gzip.decompress(body))["path"] == "/perp/reference"
        code, headers, body = _req(base + "/perp/reference")
        assert headers.get("Content-Encoding") is None and json.loads(body)["path"] == "/perp/reference"
    finally:
        srv.shutdown()


def test_502_when_market_down():
    srv, base = _gw({}, 1)              # nothing listens on port 1
    try:
        code, _, body = _req(base + "/health")
        assert code == 502 and "not reachable" in json.loads(body)["error"]
    finally:
        srv.shutdown()


def test_account_rate_limit_and_client_address():
    t = [0.0]
    gw = Gateway(load({"ASX_PUBLIC_MODE": "1"}), clock=lambda: t[0])
    for _ in range(ACCOUNTS_PER_HOUR_PER_CLIENT):
        assert gw.refuse("POST", "/perp/accounts", 10, "1.2.3.4") is None
    assert gw.refuse("POST", "/perp/accounts", 10, "1.2.3.4")[0] == 429
    assert gw.refuse("POST", "/perp/accounts", 10, "5.6.7.8") is None      # per client
    t[0] = 3601
    assert gw.refuse("POST", "/perp/accounts", 10, "1.2.3.4") is None
    assert gw.refuse("PUT", "/perp/orders", 0, "x")[0] == 405
    assert gw.client_of("10.0.0.1", "9.9.9.9, 1.1.1.1") == "10.0.0.1"       # proxy not trusted
    trusted = Gateway(load({"ASX_TRUST_PROXY": "1"}))
    assert trusted.client_of("10.0.0.1", "9.9.9.9, 1.1.1.1") == "1.1.1.1"


def test_rate_limiter_window():
    t = [0.0]
    rl = RateLimiter(2, 60, clock=lambda: t[0])
    assert rl.allow("a") and rl.allow("a") and not rl.allow("a")
    t[0] = 60.5
    assert rl.allow("a")
