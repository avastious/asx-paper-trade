"""Local paper market service: `uv run python -m engine.service`.

Runs next to the Phase 1 fair-price service (oracle.service, port 8765) and reads its
output file (data/live/latest.json by default). Every second it takes the oracle price
and uncertainty of each stock (engine/reference.py), moves the exchange's price band,
and lets the market-maker bots re-quote (bots/). Users trade through a local JSON API
on http://127.0.0.1:8766 (localhost only, standard library):

  GET  /health                         service and oracle status
  GET  /reference                      every stock's reference price, sigma, band and state
  GET  /book?ticker=BHP.AX&depth=10    book depth (price, quantity, orders) per side
  GET  /trades?ticker=BHP.AX&limit=100 recent trades (all stocks without ticker)
  GET  /account?id=alice               cash, free cash, positions, open orders
  POST /accounts  {"id": "alice", "cash": 100000}          open a paper account
  POST /orders    {"account": "alice", "ticker": "BHP.AX", "side": "buy",
                   "type": "limit" | "market", "price": 45.12, "qty": 100}
  POST /cancel    {"account": "alice", "order_id": 123}

If the oracle output is older than ORACLE_STALE_SECONDS the bots pull their quotes and
new orders are refused (no reference) until it is fresh again. State is saved to
data/market/state.json every few seconds and on exit; trades go to data/market/trades/.
Paper money only: nothing is routed anywhere.
"""
import argparse
import json
import threading
import time as _time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

from bots.avellaneda import BotParams
from bots.marketmaker import MarketMakerBot
from config.market import (
    BOT_REFRESH_SECONDS, BOTS, LEARNING_WEIGHT, MARKET_HTTP_HOST, MARKET_HTTP_PORT, MARKET_TICKERS,
    ORACLE_STALE_SECONDS, STATE_SAVE_EVERY_SECONDS, USER_STARTING_CASH,
)
from engine.exchange import Exchange
from engine.reference import daytime_sigma, reference_from_record
from ingest.yahoo import DATA_DIR
from session.state import sydney_date, to_utc

MARKET_DIR = DATA_DIR / "market"
ORACLE_FILE = DATA_DIR / "live" / "latest.json"


@lru_cache(maxsize=4096)
def cached_day_sigma(ticker: str, day) -> float:
    """Daytime sigma from the cached daily closes (offline; floor if the cache is missing)."""
    from config.universe import DAILY_PERIOD
    from ingest.yahoo import fetch_daily

    try:
        closes = fetch_daily(ticker, DAILY_PERIOD, offline=True)["close"]
    except Exception:  # noqa: BLE001 - no cache: fall back to the floor
        closes = pd.Series(dtype=float)
    return daytime_sigma(closes, day)


class MarketService:
    def __init__(self, store: Path = MARKET_DIR, oracle_file: Path = ORACLE_FILE, tickers=MARKET_TICKERS,
                 bots=BOTS, learning_weight: float = LEARNING_WEIGHT, day_sigma=cached_day_sigma):
        self.store = Path(store)
        self.oracle_file = Path(oracle_file)
        self.tickers = list(tickers)
        self.bot_params = [BotParams(**b) for b in bots]
        self.learning_weight = learning_weight
        self.day_sigma = day_sigma
        self.lock = threading.RLock()
        self.clock = lambda: pd.Timestamp.now(tz="UTC")
        if (self.store / "state.json").exists():
            self.exchange = Exchange.load_state(self.store)
            for tk in list(self.exchange.refs):   # saved references are old: trade only on a fresh oracle
                self.exchange.clear_reference(tk)
        else:
            self.exchange = Exchange(self.tickers, store=self.store)
        self.bots: list[MarketMakerBot] = []
        self.refs = {}
        self.oracle_mtime = None
        self.oracle_generated_at: pd.Timestamp | None = None
        self.oracle_stale = True
        self._records: list = []
        if any(p.name in self.exchange.accounts for p in self.bot_params):
            self._make_bots({})
            for b in self.bots:
                b.pull()   # stale quotes from before the restart

    # --- oracle and bots --------------------------------------------------------------------

    def _make_bots(self, fair0: dict) -> None:
        self.bots = [MarketMakerBot(p, self.exchange, self.tickers, fair0, self.learning_weight)
                     for p in self.bot_params]

    def _read_oracle(self) -> None:
        try:
            mtime = self.oracle_file.stat().st_mtime_ns
        except FileNotFoundError:
            return
        if mtime == self.oracle_mtime:
            return
        try:
            payload = json.loads(self.oracle_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return   # half-written file: try again next tick
        self.oracle_mtime = mtime
        self.oracle_generated_at = to_utc(pd.Timestamp(payload["generated_at"]))
        self._records = [r for r in payload.get("prices", []) if r.get("ticker") in self.tickers]

    def tick(self, now=None) -> None:
        """Read the oracle, update references and bands, refresh the bots."""
        now = to_utc(now if now is not None else self.clock())
        with self.lock:
            self._read_oracle()
            stale = self.oracle_generated_at is None or \
                (now - self.oracle_generated_at).total_seconds() > ORACLE_STALE_SECONDS
            if stale:
                if not self.oracle_stale or self.exchange.refs:
                    for b in self.bots:
                        b.pull()
                    for tk in list(self.exchange.refs):
                        self.exchange.clear_reference(tk)
                    self.refs = {}
                self.oracle_stale = True
                return
            self.oracle_stale = False
            day = sydney_date(now)
            for rec in self._records:
                ref = reference_from_record(rec, self.day_sigma(rec["ticker"], day))
                if ref is not None:
                    self.refs[ref.ticker] = ref
                    self.exchange.set_reference(ref.ticker, ref.price, ref.sigma, now, ref.state.value)
            if not self.bots and self.refs:
                self._make_bots({tk: r.price for tk, r in self.refs.items()})
            for b in self.bots:
                for tk, ref in self.refs.items():
                    if tk in b.limits:
                        b.refresh(tk, ref, now)

    def save(self) -> None:
        with self.lock:
            self.exchange.save_state()

    # --- API ----------------------------------------------------------------------------------

    def handle(self, method: str, path: str, body: dict | None = None, now=None) -> tuple[int, object]:
        url = urlparse(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        now = to_utc(now if now is not None else self.clock())
        x = self.exchange
        with self.lock:
            if method == "GET":
                if url.path == "/health":
                    return 200, {"now": now.isoformat(), "oracle_file": str(self.oracle_file),
                                 "oracle_generated_at": None if self.oracle_generated_at is None
                                 else self.oracle_generated_at.isoformat(),
                                 "oracle_stale": self.oracle_stale, "tickers_live": len(x.refs),
                                 "accounts": len(x.accounts), "open_orders": len(x.open_orders),
                                 "bots": [b.name for b in self.bots], "paper_only": True}
                if url.path == "/reference":
                    return 200, {tk: {**r, "as_of": r["as_of"].isoformat()} for tk in x.refs
                                 if (r := x.reference(tk)) is not None}
                if url.path == "/book":
                    tk = q.get("ticker")
                    if tk not in x.books:
                        return 404, {"error": "unknown ticker", "tickers": x.tickers}
                    ref = x.reference(tk)
                    depth = x.depth(tk, int(q.get("depth", 10)))
                    return 200, {"ticker": tk, "reference": None if ref is None
                                 else {**ref, "as_of": ref["as_of"].isoformat()}, **depth}
                if url.path == "/trades":
                    rows = x.trades(q.get("ticker"), int(q.get("limit", 100)))
                    return 200, [t.to_dict() for t in rows]
                if url.path == "/account":
                    if q.get("id") not in x.accounts:
                        return 404, {"error": "unknown account"}
                    return 200, x.account_view(q["id"])
                return 404, {"error": "unknown endpoint"}
            if method == "POST":
                body = body or {}
                if url.path == "/accounts":
                    acct = body.get("id")
                    if not isinstance(acct, str) or not acct:
                        return 400, {"error": "need a string id"}
                    if acct in x.accounts or acct in {p.name for p in self.bot_params}:
                        return 409, {"error": "account exists or is reserved"}
                    try:
                        cash = float(body.get("cash", USER_STARTING_CASH))
                    except (TypeError, ValueError):
                        return 400, {"error": "cash must be a number"}
                    if cash < 0:
                        return 400, {"error": "cash must be >= 0"}
                    x.open_account(acct, kind="user", cash=cash)
                    return 200, x.account_view(acct)
                if url.path == "/orders":
                    need = ("account", "ticker", "side", "qty")
                    if any(k not in body for k in need):
                        return 400, {"error": f"need {', '.join(need)} (and price for a limit order)"}
                    acct = x.accounts.get(body["account"])
                    if acct is not None and acct.kind != "user":
                        return 403, {"error": "bot accounts cannot be traded through the API"}
                    r = x.place(body["account"], body["ticker"], body["side"], body["qty"], now,
                                order_type=body.get("type", "limit"), price=body.get("price"))
                    return 200, {"ok": r.ok, "reason": r.reason,
                                 "order": None if r.order is None else r.order.to_dict(),
                                 "trades": [t.to_dict() for t in r.trades]}
                if url.path == "/cancel":
                    acct = x.accounts.get(body.get("account"))
                    if acct is not None and acct.kind != "user":
                        return 403, {"error": "bot accounts cannot be traded through the API"}
                    try:
                        oid = int(body.get("order_id"))
                    except (TypeError, ValueError):
                        return 400, {"error": "need account and order_id"}
                    return 200, {"ok": x.cancel(body.get("account"), oid, now)}
                return 404, {"error": "unknown endpoint"}
            return 405, {"error": "use GET or POST"}


def start_http_server(svc: MarketService, host: str = MARKET_HTTP_HOST, port: int = MARKET_HTTP_PORT):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self._send(*svc.handle("GET", self.path))

        def do_POST(self):  # noqa: N802
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "body must be a JSON object"})
            self._send(*svc.handle("POST", self.path, body))

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--oracle", type=Path, default=ORACLE_FILE, help="Phase 1 latest.json to read")
    parser.add_argument("--store", type=Path, default=MARKET_DIR)
    parser.add_argument("--port", type=int, default=MARKET_HTTP_PORT)
    parser.add_argument("--once", action="store_true", help="one tick, print the top of each book, exit")
    args = parser.parse_args()
    svc = MarketService(store=args.store, oracle_file=args.oracle)
    if args.once:
        svc.tick()
        print(f"oracle {svc.oracle_generated_at} stale={svc.oracle_stale}")
        for tk in svc.tickers:
            ref = svc.exchange.reference(tk)
            print(f"{tk:8s} ref={'-' if ref is None else round(ref['price'], 3)} "
                  f"bid={svc.exchange.best_bid(tk)} ask={svc.exchange.best_ask(tk)}")
        svc.save()
        return
    server = start_http_server(svc, port=args.port)
    print(f"paper market on http://{MARKET_HTTP_HOST}:{args.port}/health  (oracle: {args.oracle}); Ctrl+C to stop")
    last_save = _time.monotonic()
    try:
        while True:
            svc.tick()
            if _time.monotonic() - last_save >= STATE_SAVE_EVERY_SECONDS:
                svc.save()
                last_save = _time.monotonic()
            _time.sleep(BOT_REFRESH_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        svc.save()
        server.shutdown()


if __name__ == "__main__":
    main()
