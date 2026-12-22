"""Public gateway: the one HTTP port a cloud host exposes (config/runtime.py, ASX_HTTP_PORT).

A small reverse proxy (standard library) in front of the market service, which itself stays
on 127.0.0.1. Started by engine/launch.py when a public port is set. It forwards every
request unchanged, gzips large text replies, and in public mode (ASX_PUBLIC_MODE=1):

  - refuses the operator's back-end routes (ASX_PUBLIC_BLOCK; default the /chart page and
    its data series; /chart/tickers stays open because the trader page uses it),
  - drops "cash" from POST /accounts and /perp/accounts, so every paper account opens with
    the default starting balance,
  - protects accounts with a key: the browser makes a random key and sends it as
    X-Account-Key; opening an account records the key's SHA-256, and viewing or trading that
    account then needs the same key. An account without a recorded key cannot be used,
  - backs the browser's account up in a cookie (HttpOnly, SameSite=Strict, a year), so an account
    survives a browser that clears the page's own storage: GET /account/restore returns it to
    the page. It is set when an account is opened or opened with its recovery code,
  - hides other traders' account ids in the trade and liquidation feeds, and the file paths
    in /health,
  - refuses POST bodies over MAX_BODY_BYTES and rate-limits writes and account openings per
    client address.

The oracle service is never exposed (it binds 127.0.0.1 and the gateway does not proxy it).
Paper money only.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import http.client
import json
import re
import threading
import time as _time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from config.runtime import (
    ACCOUNT_OPEN_PATHS, ACCOUNTS_PER_HOUR_PER_CLIENT, LOCAL_HOST, MAX_BODY_BYTES, MAX_PUBLIC_ACCOUNTS,
    MIN_ACCOUNT_KEY_CHARS, RuntimeSettings, WRITES_PER_MINUTE_PER_CLIENT,
)
from engine.perps import ISO_SEP
from ingest.durable import read_json, write_json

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


class AccountKeys:
    """Account id -> SHA-256 of its key, kept on disk. The keys are long and random (made by
    the browser), so a plain hash is enough."""

    def __init__(self, path: Path | None):
        self.path = path
        self.lock = threading.Lock()
        self.hashes: dict[str, str] = {}
        if path is not None and (path.exists() or path.with_name(path.name + ".prev").exists()):
            self.hashes = dict(read_json(path))      # unreadable: refuse to start rather than unlock accounts

    @staticmethod
    def _hash(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def known(self, acct) -> bool:
        return isinstance(acct, str) and acct in self.hashes

    def check(self, acct, key: str | None) -> bool:
        return bool(key) and self.known(acct) and hmac.compare_digest(self.hashes[acct], self._hash(key))

    def record(self, acct: str, key: str) -> None:
        with self.lock:
            self.hashes[acct] = self._hash(key)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                write_json(self.path, self.hashes)


ACCOUNT_FIELDS = ("buyer", "seller", "account", "counterparty", "bankrupt")
RESTORE_PATH = "/account/restore"
COOKIE = "asx_account"
COOKIE_SECONDS = 365 * 24 * 3600
ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{3,40}")
ACCOUNT_KEY = re.compile(r"[A-Za-z0-9_-]{%d,128}" % MIN_ACCOUNT_KEY_CHARS)
ACCOUNT_VIEW_PATHS = ("/perp/account", "/perp/positions")
MASKED_PATHS = ("/perp/trades", "/perp/liquidations")
HIDDEN_HEALTH_FIELDS = ("oracle_file", "recovered_state_files")


def mask_accounts(obj, own: str | None):
    """`obj` with every account id replaced by "other", except `own` and its isolated sub-accounts."""
    if isinstance(obj, list):
        return [mask_accounts(x, own) for x in obj]
    if isinstance(obj, dict):
        return {k: ("other" if k in ACCOUNT_FIELDS and isinstance(v, str)
                    and (own is None or v.split(ISO_SEP)[0] != own) else mask_accounts(v, own))
                for k, v in obj.items()}
    return obj


class Gateway:
    """The decisions, kept apart from the socket code so they can be tested directly."""

    def __init__(self, settings: RuntimeSettings, clock=_time.monotonic):
        self.s = settings
        self.keys = AccountKeys(settings.account_keys_file if settings.public_mode else None)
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

    def authorise(self, method: str, raw_path: str, body: bytes, key: str | None) -> tuple[int, dict] | None:
        """Public mode: (status, error) unless `key` opens the account this request uses."""
        if not self.s.public_mode:
            return None
        url = urlparse(raw_path)
        if method == "POST":
            try:
                obj = json.loads(body or b"{}")
            except ValueError:
                return 400, {"error": "body must be JSON"}
            if not isinstance(obj, dict):
                return 400, {"error": "body must be a JSON object"}
            if url.path in ACCOUNT_OPEN_PATHS:
                if not key or not ACCOUNT_KEY.fullmatch(key):
                    return 400, {"error": f"need an X-Account-Key of {MIN_ACCOUNT_KEY_CHARS} to 128 letters and digits"}
                if not isinstance(obj.get("id"), str) or not ACCOUNT_ID.fullmatch(obj["id"]):
                    return 400, {"error": "need an id of 3 to 40 letters and digits"}
                if len(self.keys.hashes) >= MAX_PUBLIC_ACCOUNTS:
                    return 503, {"error": "the site is full; try again later"}
                return None
            acct = obj.get("account")
        elif url.path in ACCOUNT_VIEW_PATHS:
            ids = parse_qs(url.query).get("id", [])
            if len(ids) != 1:
                return 400, {"error": "need one id"}
            acct = ids[0]
            if not self.keys.known(acct):
                return 404, {"error": "unknown account"}
        else:
            return None
        return None if self.keys.check(acct, key) else (403, {"error": "wrong or missing account key"})

    @staticmethod
    def cookie_account(header: str | None) -> tuple[str | None, str | None]:
        """(id, key) from the request's Cookie header, or (None, None)."""
        try:
            c = SimpleCookie(header or "").get(COOKIE)
        except CookieError:
            c = None
        acct, _, key = c.value.partition(".") if c is not None else ("", "", "")
        return (acct, key) if ACCOUNT_ID.fullmatch(acct) and ACCOUNT_KEY.fullmatch(key) else (None, None)

    def restore(self, cookie: str | None) -> tuple[int, dict]:
        acct, key = self.cookie_account(cookie)
        if acct is not None and self.keys.check(acct, key):
            return 200, {"id": acct, "key": key}
        return 404, {"error": "no saved account"}

    def set_cookie(self, method: str, raw_path: str, body: bytes, status: int, key: str | None,
                   cookie: str | None) -> dict:
        """Headers that back up the account this request opened or viewed, if not backed up yet."""
        url = urlparse(raw_path)
        if not self.s.public_mode or status != 200:
            return {}
        if method == "POST" and url.path in ACCOUNT_OPEN_PATHS:
            acct = json.loads(body)["id"]
        elif method != "POST" and url.path in ACCOUNT_VIEW_PATHS:
            acct = parse_qs(url.query)["id"][0]
        else:
            return {}
        if not self.keys.check(acct, key) or self.cookie_account(cookie) == (acct, key):
            return {}
        secure = "; Secure" if self.s.site_url().startswith("https://") else ""
        return {"Set-Cookie": f"{COOKIE}={acct}.{key}; Path=/; Max-Age={COOKIE_SECONDS}; HttpOnly; SameSite=Strict{secure}"}

    def after_reply(self, method: str, raw_path: str, body: bytes, status: int, data: bytes,
                    acct: str | None, key: str | None) -> bytes:
        """Public mode: remember a new account's key; hide other accounts and server paths."""
        path = urlparse(raw_path).path
        if not self.s.public_mode or status != 200:
            return data
        if method == "POST" and path in ACCOUNT_OPEN_PATHS:
            self.keys.record(json.loads(body)["id"], key)
        elif path in MASKED_PATHS:
            own = acct if self.keys.check(acct, key) else None
            return json.dumps(mask_accounts(json.loads(data), own)).encode("utf-8")
        elif path == "/health":
            obj = json.loads(data)
            return json.dumps({k: v for k, v in obj.items() if k not in HIDDEN_HEALTH_FIELDS}).encode("utf-8")
        return data

    def rewrite_body(self, raw_path: str, body: bytes) -> bytes:
        """Public mode: drop "cash" from account opening. Other bodies pass unchanged."""
        if not self.s.public_mode or urlparse(raw_path).path not in ACCOUNT_OPEN_PATHS:
            return body
        try:
            obj = json.loads(body or b"{}")
        except ValueError:
            return body                          # the market service answers 400 itself
        if isinstance(obj, dict):
            obj.pop("cash", None)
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
            cookie = self.headers.get("Cookie")
            if settings.public_mode and method != "POST" and urlparse(self.path).path == RESTORE_PATH:
                status, obj = gw.restore(cookie)
                return self._reply(status, json.dumps(obj).encode("utf-8"), "application/json",
                                   {"Cache-Control": "no-store"}, head)
            key, acct = self.headers.get("X-Account-Key"), self.headers.get("X-Account-Id")
            refused = gw.authorise(method, self.path, body, key)
            if refused is not None:
                return self._error(*refused, head=head)
            if method == "POST":
                body = gw.rewrite_body(self.path, body)
            conn = http.client.HTTPConnection(LOCAL_HOST, up_port, timeout=UPSTREAM_TIMEOUT_SECONDS)
            try:
                headers = {"Content-Type": self.headers.get("Content-Type", "application/json")} if method == "POST" else {}
                conn.request("GET" if head else method, self.path, body=body if method == "POST" else None,
                             headers=headers)
                resp = conn.getresponse()
                data = gw.after_reply(method, self.path, body, resp.status, resp.read(), acct, key)
                ctype = resp.getheader("Content-Type", "application/octet-stream")
                extra = {"Cache-Control": resp.getheader("Cache-Control") or "no-store",
                         **gw.set_cookie(method, self.path, body, resp.status, key, cookie)}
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
