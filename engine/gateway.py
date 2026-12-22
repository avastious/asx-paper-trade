"""Public gateway: the one HTTP port a cloud host exposes (config/runtime.py, ASX_HTTP_PORT).

A small reverse proxy (standard library) in front of the market service, which itself stays
on 127.0.0.1. Started by engine/launch.py when a public port is set. It forwards every
request unchanged, gzips large text replies, and in public mode (ASX_PUBLIC_MODE=1):

  - refuses the operator's back-end routes (ASX_PUBLIC_BLOCK; default the /chart page and
    its data series; /chart/tickers stays open because the trader page uses it),
  - drops "cash" from POST /accounts and /perp/accounts, so every paper account opens with
    the default starting balance,
  - refuses POST bodies over MAX_BODY_BYTES and rate-limits writes and account openings per
    client address.

The oracle service is never exposed (it binds 127.0.0.1 and the gateway does not proxy it).
Paper money only.
"""
from __future__ import annotations

import gzip
import http.client
import json
import threading
import time as _time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from config.runtime import (
    ACCOUNT_OPEN_PATHS, ACCOUNTS_PER_HOUR_PER_CLIENT, LOCAL_HOST, MAX_BODY_BYTES, RuntimeSettings,
    WRITES_PER_MINUTE_PER_CLIENT,
)

UPSTREAM_TIMEOUT_SECONDS = 15
GZIP_MIN_BYTES = 1024
GZIP_TYPES = ("application/json", "text/", "application/javascript")
MAX_TRACKED_CLIENTS = 20_000


class RateLimiter:
    """Sliding-window counter per client: at most `limit` events per `window` seconds."""

    def __init__(self, limit: int, window: float, clock=_time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.events: dict[str, deque] = {}
        self.lock = threading.Lock()

    def allow(self, client: str) -> bool:
        now = self.clock()
        with self.lock:
            if len(self.events) > MAX_TRACKED_CLIENTS:      # bound memory under a flood
                self.events.clear()
            q = self.events.setdefault(client, deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


class Gateway:
    """The decisions, kept apart from the socket code so they can be tested directly."""

    def __init__(self, settings: RuntimeSettings, clock=_time.monotonic):
        self.s = settings
        self.writes = RateLimiter(WRITES_PER_MINUTE_PER_CLIENT, 60.0, clock)
        self.accounts = RateLimiter(ACCOUNTS_PER_HOUR_PER_CLIENT, 3600.0, clock)

    def refuse(self, method: str, raw_path: str, body_len: int, client: str) -> tuple[int, dict] | None:
        """(status, error body) if the request must not reach the market service, else None."""
        path = urlparse(raw_path).path
        if method not in ("GET", "HEAD", "POST"):
            return 405, {"error": "use GET or POST"}
        if not self.s.public_mode:
            return None
        if self.s.is_blocked(path):
            return 404, {"error": "unknown endpoint"}
        if method == "POST":
            if body_len > MAX_BODY_BYTES:
                return 413, {"error": f"body over {MAX_BODY_BYTES} bytes"}
            if not self.writes.allow(client):
                return 429, {"error": "too many requests; slow down"}
            if path in ACCOUNT_OPEN_PATHS and not self.accounts.allow(client):
                return 429, {"error": "too many new accounts from this address; try again later"}
        return None

    def rewrite_body(self, raw_path: str, body: bytes) -> bytes:
        """Public mode: drop "cash" from account opening. Other bodies pass unchanged."""
        if not self.s.public_mode or urlparse(raw_path).path not in ACCOUNT_OPEN_PATHS:
            return body
        try:
            obj = json.loads(body or b"{}")
        except ValueError:
            return body                          # the market service answers 400 itself
        if isinstance(obj, dict) and "cash" in obj:
            obj.pop("cash")
            return json.dumps(obj).encode("utf-8")
        return body

    def client_of(self, peer: str, forwarded_for: str | None) -> str:
        if self.s.trust_proxy and forwarded_for:
            return forwarded_for.split(",")[-1].strip() or peer   # the hop our own proxy added
        return peer


def _wants_gzip(accept_encoding: str | None, content_type: str, size: int) -> bool:
    return (size >= GZIP_MIN_BYTES and "gzip" in (accept_encoding or "").lower()
            and content_type.startswith(GZIP_TYPES))


def start_gateway(settings: RuntimeSettings, host: str | None = None, port: int | None = None,
                  upstream_port: int | None = None) -> ThreadingHTTPServer:
    """Serve the gateway on host:port (default the settings' public address) in a thread."""
    gw = Gateway(settings)
    up_port = settings.market_port if upstream_port is None else upstream_port

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reply(self, code: int, body: bytes, content_type: str, extra: dict | None = None,
                   head: bool = False) -> None:
            if _wants_gzip(self.headers.get("Accept-Encoding"), content_type, len(body)):
                body = gzip.compress(body, compresslevel=5)
                extra = {**(extra or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _error(self, code: int, obj: dict, head: bool = False) -> None:
            self._reply(code, json.dumps(obj).encode("utf-8"), "application/json",
                        {"Cache-Control": "no-store"}, head)

        def _proxy(self, method: str) -> None:
            head = method == "HEAD"
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._error(400, {"error": "bad Content-Length"})
            if n < 0:
                return self._error(400, {"error": "bad Content-Length"})
            client = gw.client_of(self.client_address[0], self.headers.get("X-Forwarded-For"))
            refused = gw.refuse(method, self.path, n, client)
            if refused is not None:
                if refused[0] == 413:
                    self.close_connection = True       # do not read a huge body
                return self._error(*refused, head=head)
            body = self.rfile.read(n) if n else b""
            if method == "POST":
                body = gw.rewrite_body(self.path, body)
            conn = http.client.HTTPConnection(LOCAL_HOST, up_port, timeout=UPSTREAM_TIMEOUT_SECONDS)
            try:
                headers = {"Content-Type": self.headers.get("Content-Type", "application/json")} if method == "POST" else {}
                conn.request("GET" if head else method, self.path, body=body if method == "POST" else None,
                             headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                ctype = resp.getheader("Content-Type", "application/octet-stream")
                extra = {"Cache-Control": resp.getheader("Cache-Control") or "no-store"}
                self._reply(resp.status, data, ctype, extra, head)
            except (OSError, http.client.HTTPException):
                self._error(502, {"error": "market service not reachable (starting or restarting)"}, head)
            finally:
                conn.close()

        def do_GET(self):  # noqa: N802
            self._proxy("GET")

        def do_HEAD(self):  # noqa: N802
            self._proxy("HEAD")

        def do_POST(self):  # noqa: N802
            self._proxy("POST")

        def do_PUT(self):  # noqa: N802
            self._error(405, {"error": "use GET or POST"})

        do_DELETE = do_PATCH = do_PUT

        def log_message(self, *args):  # keep the log to the services' own lines
            pass

    server = ThreadingHTTPServer((settings.http_host if host is None else host,
                                  settings.public_port if port is None else port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="gateway").start()
    return server
