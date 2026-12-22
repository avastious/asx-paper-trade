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

Consumer pages (workstream B): http://127.0.0.1:8766/ (or /markets) lists the markets,
ASX 200 first, with the 24/7 price, change since the last ASX close, 24 h volume and the
indicated open (engine/markets.py); /trade?ticker=CBA.AX is the trade page.
  GET  /api/markets                      the markets page's data (engine/markets.py)
The ASX 200 (^AXJO, shown as XJO-PERP) trades on perps only (PERP_ONLY_TICKERS, config/market.py).

Live chart (Phase 4): open http://127.0.0.1:8766/chart in a browser. Data routes:
  GET  /chart/tickers                    stocks, with state and any announcement rule
  GET  /chart/series?ticker=BHP.AX&since=<unix s>   fair, oracle, band, book mid, perp mark
  GET  /chart/trades?ticker=BHP.AX&since_spot=<id>&since_perp=<id>
`--demo-flow` adds a paper noise trader (engine/chartfeed.py) so trades print 24/7.

Perps (Phase 3, engine/perps.py) run next to the spot market on their own books, with
their own bots (same parameters) and margin accounts:

  GET  /perp/reference                  oracle, mark, band, state, max leverage, funding estimate
  GET  /perp/book?ticker=BHP.AX&depth=10
  GET  /perp/trades?ticker=BHP.AX&limit=100
  GET  /perp/account?id=alice           value, margin, positions (entry, mark, PnL, liq price), isolated
  GET  /perp/funding?ticker=BHP.AX&limit=100   hourly funding history
  GET  /perp/liquidations?limit=100     liquidation events and ADL fills
  GET  /perp/insurance                  insurance fund value, cash and positions
  POST /perp/accounts  {"id": "alice", "cash": 100000}
  POST /perp/leverage  {"account": "alice", "ticker": "BHP.AX", "leverage": 5}
  POST /perp/orders    {"account", "ticker", "side", "type", "price", "qty",
                        "leverage": 5, "margin_mode": "cross" | "isolated", "reduce_only": false}
  POST /perp/cancel    {"account": "alice", "order_id": 123}
  POST /perp/margin    {"account": "alice", "ticker": "BHP.AX", "amount": 500}   isolated margin +/-

If the oracle output is older than ORACLE_STALE_SECONDS (90 s: one missed Phase 1 publish
plus 30 s) the bots pull their quotes and new orders are refused (no reference) until it
is fresh again; perp marks, funding samples and liquidations pause. Phase 1 fetch
failures (latest.json "feed") are judged by engine/feed.py: a degraded feed widens the
affected stocks' sigma (band and bot spreads), a failing one counts as a stale oracle,
for every stock or just the one whose own fetch is failing. The status is on /health,
/reference and /perp/reference. State is saved to data/market/state.json and
data/market/perps/state.json every few seconds and on exit; trades go to
data/market/trades/ and data/market/perps/trades/. Paper money only: nothing is routed anywhere.
"""
import argparse
import json
from dataclasses import replace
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
    BOT_REFRESH_SECONDS, BOTS, LIVE_BOTS, FEED_DEGRADED_SIGMA_MULT, LEARNING_WEIGHT, MARKET_HTTP_HOST, MARKET_HTTP_PORT,
    MARKET_TICKERS, ORACLE_STALE_SECONDS, PERP_ONLY_TICKERS, STATE_SAVE_EVERY_SECONDS, USER_STARTING_CASH,
)
from config.perps import INSURANCE_ACCOUNT, PERP_STARTING_CASH
from engine.exchange import Exchange
from engine.chartfeed import CANDLE_INTERVALS, ChartRecorder, DemoFlow, candles, trades_json
from engine.feed import feed_health, ticker_feed_status
from engine.funding import funding_rate
from engine.logs import start_compressor
from engine.markets import LastClose, VolumeTracker, cached_previous_close, markets_view
from engine.perps import ISO_SEP, PerpExchange
from engine.reference import daytime_sigma, reference_from_record
from ingest.durable import Unreadable, move_aside, read_json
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



STATIC = Path(__file__).resolve().parent / "static"
CHART_PAGE = STATIC / "chart.html"
TRADE_PAGE = STATIC / "trade.html"
MARKETS_PAGE = STATIC / "markets.html"
VENDOR_FILES = {"lightweight-charts.js": "application/javascript; charset=utf-8",
                "LICENSE-lightweight-charts": "text/plain; charset=utf-8"}


class HtmlPage(str):
    """A handler result sent as text/html instead of JSON."""
    content_type = "text/html; charset=utf-8"


class StaticFile(HtmlPage):
    """A handler result sent as a static file with its own content type."""

    def __new__(cls, text: str, content_type: str):
        obj = super().__new__(cls, text)
        obj.content_type = content_type
        return obj

class MarketService:
    def __init__(self, store: Path = MARKET_DIR, oracle_file: Path = ORACLE_FILE, tickers=MARKET_TICKERS,
                 bots=BOTS, learning_weight: float = LEARNING_WEIGHT, day_sigma=cached_day_sigma,
                 chart_store: Path | None = None, demo_flow: bool = False, perp_only=PERP_ONLY_TICKERS,
                 previous_close=cached_previous_close):
        self.store = Path(store)
        self.oracle_file = Path(oracle_file)
        self.tickers = list(tickers)                   # spot and perps
        self.perp_tickers = self.tickers + [tk for tk in perp_only if tk not in self.tickers]   # + perp-only (ASX 200)
        self.bot_params = [BotParams(**b) for b in bots]
        self.learning_weight = learning_weight
        self.day_sigma = day_sigma
        self.lock = threading.RLock()
        self.clock = lambda: pd.Timestamp.now(tz="UTC")
        self.recovered: list[str] = []                 # unreadable state files moved aside at start-up
        tag = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
        for f in (self.store / "state.json", self.store / "perps" / "state.json"):
            try:
                if f.exists() or f.with_name(f.name + ".prev").exists():
                    read_json(f)
            except Unreadable:      # zeroed by a power loss: keep it aside, start that book fresh
                moved = move_aside(f, tag)
                self.recovered.append(str(moved))
                print(f"WARNING: {f} was unreadable; moved to {moved} and started fresh", flush=True)
        if (self.store / "state.json").exists() or (self.store / "state.json.prev").exists():
            self.exchange = Exchange.load_state(self.store)
            for tk in list(self.exchange.refs):   # saved references are old: trade only on a fresh oracle
                self.exchange.clear_reference(tk)
        else:
            self.exchange = Exchange(self.tickers, store=self.store)
        self.perp_store = self.store / "perps"
        if (self.perp_store / "state.json").exists() or (self.perp_store / "state.json.prev").exists():
            self.perps = PerpExchange.load_state(self.perp_store)
            for tk in list(self.perps.oracle):    # trade perps only on a fresh oracle
                self.perps.mark_oracle_stale(tk)
        else:
            self.perps = PerpExchange(self.perp_tickers, store=self.perp_store)
        for x, tks in ((self.exchange, self.tickers), (self.perps, self.perp_tickers)):   # new books for new markets
            for tk in tks:
                x.add_ticker(tk)
        self.volume = VolumeTracker()                  # 24 h perp traded value (markets page)
        self.volume.load(self.perp_store / "trades", self.clock())
        self.perps.trade_listeners.append(self.volume.on_trade)
        self.last_close = LastClose(self.store / "last_close.json", fallback=previous_close)
        self.perp_bots: list[MarketMakerBot] = []
        self.bots: list[MarketMakerBot] = []
        self.refs = {}
        self.oracle_mtime = None
        self.oracle_generated_at: pd.Timestamp | None = None
        self.oracle_stale = True
        self.oracle_stale_reason: str | None = "no_oracle_yet"
        self.feed: dict | None = None
        self.feed_health: dict = feed_health(None, self.clock())
        self.feed_status: dict[str, str] = {}          # ticker -> ok / degraded / failing
        self._records: list = []
        self.chart = ChartRecorder(chart_store)
        self.demo = DemoFlow(self) if demo_flow else None
        if any(p.name in self.exchange.accounts for p in self.bot_params):
            self._make_bots({})
            for b in self.bots:
                b.pull()   # stale quotes from before the restart
        if any(p.name in self.perps.accounts for p in self.bot_params):
            self._make_perp_bots({})
            for b in self.perp_bots:
                b.pull()

    # --- oracle and bots --------------------------------------------------------------------

    def _make_bots(self, fair0: dict) -> None:
        self.bots = [MarketMakerBot(p, self.exchange, self.tickers, fair0, self.learning_weight)
                     for p in self.bot_params]

    def _make_perp_bots(self, fair0: dict) -> None:
        self.perp_bots = [MarketMakerBot(p, self.perps, self.perp_tickers, fair0, self.learning_weight)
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
        self.feed = payload.get("feed")
        self._records = [r for r in payload.get("prices", []) if r.get("ticker") in self.perp_tickers]
        for r in self._records:
            self.last_close.update(r)

    def tick(self, now=None) -> None:
        """Read the oracle, update references and bands, refresh the bots."""
        now = to_utc(now if now is not None else self.clock())
        with self.lock:
            self._read_oracle()
            self.feed_health = feed_health(self.feed, now)
            if self.oracle_generated_at is None:
                reason = "no_oracle_yet"
            elif (now - self.oracle_generated_at).total_seconds() > ORACLE_STALE_SECONDS:
                reason = "oracle_file_old"
            elif self.feed_health["status"] == "failing":
                reason = "feed_failing"
            else:
                reason = None
            stale = reason is not None
            self.oracle_stale_reason = reason
            if stale:
                if not self.oracle_stale or self.exchange.refs or self.perps.refs:
                    for b in self.bots + self.perp_bots:
                        b.pull()
                    for tk in list(self.exchange.refs):
                        self.exchange.clear_reference(tk)
                    for tk in list(self.perps.oracle):
                        self.perps.mark_oracle_stale(tk)
                    self.refs = {}
                self.oracle_stale = True
                self.feed_status = {tk: "failing" for tk in self.perp_tickers} if reason == "feed_failing" else {}
                self.perps.step(now)          # funding settles on the hour (no samples: rate 0)
                return
            self.oracle_stale = False
            day = sydney_date(now)
            for rec in self._records:
                tk, source = rec["ticker"], rec.get("oracle_source") or ""
                status = self.feed_status[tk] = ticker_feed_status(self.feed_health, tk, source, now)
                if status == "failing":       # this stock's own feed: as a stale oracle
                    for b in self.bots + self.perp_bots:
                        b.pull(tk)
                    self.exchange.clear_reference(tk)
                    self.perps.mark_oracle_stale(tk)
                    self.refs.pop(tk, None)
                    continue
                ref = reference_from_record(rec, self.day_sigma(tk, day))
                ann = rec.get("announcement") or {}
                cap = ann.get("leverage_cap")
                if self.perps.leverage_caps.get(tk) != cap and tk in self.perps.books:
                    self.perps.set_leverage_cap(tk, cap, now)   # announcement rules (Phase 4)
                if ref is not None:
                    if status == "degraded":
                        ref = replace(ref, sigma=ref.sigma * FEED_DEGRADED_SIGMA_MULT)
                    if ann.get("sigma_mult"):   # price-sensitive announcement: wider band and spreads
                        ref = replace(ref, sigma=ref.sigma * float(ann["sigma_mult"]))
                    self.refs[ref.ticker] = ref
                    if ref.ticker in self.exchange.books:      # perp-only markets have no spot book
                        self.exchange.set_reference(ref.ticker, ref.price, ref.sigma, now, ref.state.value)
                    self.perps.update_oracle(ref.ticker, ref.price, ref.sigma, now, ref.state, source)
            spot_refs = {tk: r for tk, r in self.refs.items() if tk in self.tickers}
            if not self.bots and spot_refs:
                self._make_bots({tk: r.price for tk, r in spot_refs.items()})
            if not self.perp_bots and self.refs:
                self._make_perp_bots({tk: r.price for tk, r in self.refs.items()})
            for bots, tks in ((self.bots, self.tickers), (self.perp_bots, self.perp_tickers)):
                for b in bots:
                    for tk, ref in self.refs.items():
                        if tk not in b.limits and tk in tks:
                            b.add_ticker(tk, ref.price)
                        if tk in b.limits:
                            b.refresh(tk, ref, now)
            if self.demo is not None:
                self.demo.step(now)
            self.perps.step(now)
            self.chart.sample(now, self)

    def save(self) -> None:
        with self.lock:
            self.exchange.save_state()
            self.perps.save_state()
            self.last_close.save()

    # --- API ----------------------------------------------------------------------------------

    def handle(self, method: str, path: str, body: dict | None = None, now=None) -> tuple[int, object]:
        url = urlparse(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        now = to_utc(now if now is not None else self.clock())
        x = self.exchange
        with self.lock:
            if method == "GET":
                if url.path == "/chart" or url.path == "/chart/":
                    return 200, HtmlPage(CHART_PAGE.read_text(encoding="utf-8"))
                if url.path.startswith("/chart/"):
                    return self._chart_get(url.path, q)
                if url.path in ("/", "/markets", "/markets/"):
                    return 200, HtmlPage(MARKETS_PAGE.read_text(encoding="utf-8"))
                if url.path == "/api/markets":
                    return 200, markets_view(self, now)
                if url.path in ("/trade", "/trade/"):
                    return 200, HtmlPage(TRADE_PAGE.read_text(encoding="utf-8"))
                if url.path == "/trade/candles":
                    return self._candles_get(q)
                if url.path.startswith("/static/vendor/"):
                    name = url.path.rsplit("/", 1)[-1]
                    if name not in VENDOR_FILES:
                        return 404, {"error": "unknown file"}
                    return 200, StaticFile((STATIC / "vendor" / name).read_text(encoding="utf-8"), VENDOR_FILES[name])
                if url.path == "/health":
                    return 200, {"now": now.isoformat(), "oracle_file": str(self.oracle_file),
                                 "oracle_generated_at": None if self.oracle_generated_at is None
                                 else self.oracle_generated_at.isoformat(),
                                 "oracle_stale": self.oracle_stale, "oracle_stale_reason": self.oracle_stale_reason,
                                 "oracle_stale_after_seconds": ORACLE_STALE_SECONDS,
                                 "recovered_state_files": self.recovered,
                                 "feed": self.feed_health,
                                 "tickers_by_feed_status": {st: sorted(t for t, v in self.feed_status.items() if v == st)
                                                            for st in ("degraded", "failing")},
                                 "tickers_live": len(x.refs),
                                 "accounts": len(x.accounts), "open_orders": len(x.open_orders),
                                 "bots": [b.name for b in self.bots], "paper_only": True,
                                 "perps": {"tickers_live": len(self.perps.refs),
                                           "margin_accounts": len(self.perps.margin_accounts()),
                                           "open_orders": len(self.perps.open_orders),
                                           "insurance_value": self._insurance_value()}}
                if url.path == "/reference":
                    return 200, {tk: {**r, "as_of": r["as_of"].isoformat(), "feed_status": self.feed_status.get(tk, "ok")}
                                 for tk in x.refs if (r := x.reference(tk)) is not None}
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
                if url.path.startswith("/perp/"):
                    return self._perp_get(url.path, q, now)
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
                if url.path.startswith("/perp/"):
                    return self._perp_post(url.path, body, now)
                return 404, {"error": "unknown endpoint"}
            return 405, {"error": "use GET or POST"}


    # --- perp API ------------------------------------------------------------------------------

    def _chart_get(self, path: str, q: dict) -> tuple[int, object]:
        if path == "/chart/tickers":
            recs = {r["ticker"]: r for r in self._records}
            return 200, [{"ticker": tk, "state": (recs.get(tk) or {}).get("state"),
                          "announcement": ((recs.get(tk) or {}).get("announcement") or {}).get("rule"),
                          "headline": ((recs.get(tk) or {}).get("announcement") or {}).get("headline"),
                          "delayed_price": (recs.get(tk) or {}).get("delayed_price"),
                          "oracle_source": (recs.get(tk) or {}).get("oracle_source")}
                         for tk in self.perp_tickers]
        tk = q.get("ticker")
        if tk not in self.perp_tickers:
            return 404, {"error": "unknown ticker", "tickers": self.perp_tickers}
        try:
            if path == "/chart/series":
                return 200, self.chart.get(tk, float(q.get("since", 0)))
            if path == "/chart/trades":
                spot = trades_json(self.exchange, tk, int(q.get("since_spot", 0)), kind="spot") \
                    if tk in self.exchange.books else []
                return 200, (spot + trades_json(self.perps, tk, int(q.get("since_perp", 0)), kind="perp"))
        except ValueError:
            return 400, {"error": "since, since_spot and since_perp are numbers"}
        return 404, {"error": "chart endpoints: /chart/tickers, /chart/series, /chart/trades"}

    def _candles_get(self, q: dict) -> tuple[int, object]:
        tk = q.get("ticker")
        if tk not in self.perp_tickers:
            return 404, {"error": "unknown ticker", "tickers": self.perp_tickers}
        try:
            interval = int(q.get("interval", 60))
        except ValueError:
            interval = 0
        if interval not in CANDLE_INTERVALS:
            return 400, {"error": f"interval must be one of {list(CANDLE_INTERVALS)} seconds"}
        trades = trades_json(self.perps, tk, 0, limit=20_000, kind="perp")
        return 200, {"ticker": tk, "interval": interval, "candles": candles(self.chart.get(tk), trades, interval)}

    def _insurance_value(self) -> float | None:
        try:
            return self.perps.value(INSURANCE_ACCOUNT)
        except KeyError:          # it holds a stock with no oracle yet (just restarted)
            return None

    def _perp_user(self, acct_id) -> str | None:
        """Error text if `acct_id` is not a user's (cross) perp account."""
        if not isinstance(acct_id, str) or acct_id not in self.perps.accounts:
            return "unknown account"
        if self.perps.accounts[acct_id].kind != "margin" or ISO_SEP in acct_id:
            return "only user perp accounts can be used through the API"
        return None

    def _perp_get(self, path: str, q: dict, now) -> tuple[int, object]:
        px = self.perps
        if path == "/perp/reference":
            out = {}
            for tk, o in px.oracle.items():
                r = px.reference(tk)
                samples = px.funding.samples.get(tk, [])
                out[tk] = {"oracle": o["price"], "oracle_source": o["source"], "oracle_stale": o["stale"],
                           "state": o["state"], "mark": px.mark(tk), "sigma": o["sigma"],
                           "band_lo": None if r is None else r["band_lo"], "band_hi": None if r is None else r["band_hi"],
                           "max_leverage": px.max_leverage_of(tk), "maintenance_rate": px.maintenance_rate_of(tk),
                           "leverage_phase": px.ramps[tk].phase, "feed_status": self.feed_status.get(tk, "ok"),
                           "liquidations_paused": px.liquidations_paused(tk, now),
                           "in_open_handover": tk in px.trackers and px.trackers[tk].in_handover(now),
                           "funding_estimate_hourly": funding_rate(samples) if samples else None,
                           "next_funding": (now.floor("h") + pd.Timedelta(hours=1)).isoformat()}
            return 200, out
        if path == "/perp/book":
            tk = q.get("ticker")
            if tk not in px.books:
                return 404, {"error": "unknown ticker", "tickers": px.tickers}
            return 200, {"ticker": tk, "mark": px.mark(tk) if tk in px.oracle else None, **px.depth(tk, int(q.get("depth", 10)))}
        if path == "/perp/trades":
            return 200, [t.to_dict() for t in px.trades(q.get("ticker"), int(q.get("limit", 100)))]
        if path in ("/perp/account", "/perp/positions"):
            err = self._perp_user(q.get("id"))
            if err:
                return 404, {"error": err}
            return 200, px.account_summary(q["id"])
        if path == "/perp/funding":
            rows = [r for r in px.funding_log if q.get("ticker") in (None, r["ticker"])]
            return 200, rows[-int(q.get("limit", 100)):]
        if path == "/perp/liquidations":
            n = int(q.get("limit", 100))
            return 200, {"liquidations": px.liquidation_log[-n:], "adl": px.adl_log[-n:]}
        if path == "/perp/insurance":
            ins = px.accounts[INSURANCE_ACCOUNT]
            return 200, {"value": px.value(INSURANCE_ACCOUNT), "cash": ins.cash_units / 1000,
                         "positions": {tk: v for tk, v in ins.positions.items() if v},
                         "fees_collected": px.fees_units / 1000}
        return 404, {"error": "unknown endpoint"}

    def _perp_post(self, path: str, body: dict, now) -> tuple[int, object]:
        px = self.perps
        reserved = {p.name for p in self.bot_params} | {INSURANCE_ACCOUNT}
        if path == "/perp/accounts":
            acct = body.get("id")
            if not isinstance(acct, str) or not acct or ISO_SEP in acct:
                return 400, {"error": f"need a string id without {ISO_SEP!r}"}
            if acct in px.accounts or acct in reserved:
                return 409, {"error": "account exists or is reserved"}
            try:
                cash = float(body.get("cash", PERP_STARTING_CASH))
            except (TypeError, ValueError):
                return 400, {"error": "cash must be a number"}
            if cash < 0:
                return 400, {"error": "cash must be >= 0"}
            px.open_margin_account(acct, cash)
            return 200, px.account_summary(acct)
        err = self._perp_user(body.get("account"))
        if err:
            return (403 if body.get("account") in reserved else 404), {"error": err}
        acct = body["account"]
        if path == "/perp/leverage":
            reason = px.set_leverage(acct, body.get("ticker"), body.get("leverage"))
            return 200, {"ok": reason is None, "reason": reason}
        if path == "/perp/orders":
            if any(k not in body for k in ("ticker", "side", "qty")):
                return 400, {"error": "need account, ticker, side, qty (and price for a limit order)"}
            mode = body.get("margin_mode", "cross")
            if mode not in ("cross", "isolated"):
                return 400, {"error": "margin_mode must be cross or isolated"}
            r = px.place_perp(acct, body["ticker"], body["side"], body["qty"], now,
                              order_type=body.get("type", "limit"), price=body.get("price"),
                              leverage=body.get("leverage"), isolated=mode == "isolated",
                              reduce_only=bool(body.get("reduce_only", False)))
            return 200, {"ok": r.ok, "reason": r.reason, "order": None if r.order is None else r.order.to_dict(),
                         "trades": [t.to_dict() for t in r.trades]}
        if path == "/perp/cancel":
            try:
                oid = int(body.get("order_id"))
            except (TypeError, ValueError):
                return 400, {"error": "need account and order_id"}
            o = px.open_orders.get(oid)
            owner = None if o is None else o.account
            ok = owner is not None and (owner == acct or owner.startswith(acct + ISO_SEP)) and px.cancel(owner, oid, now)
            return 200, {"ok": bool(ok)}
        if path == "/perp/margin":
            try:
                amount = float(body.get("amount"))
            except (TypeError, ValueError):
                return 400, {"error": "need account, ticker and a numeric amount"}
            reason = px.add_isolated_margin(acct, body.get("ticker"), amount, now)
            return 200, {"ok": reason is None, "reason": reason}
        return 404, {"error": "unknown endpoint"}


def start_http_server(svc: MarketService, host: str = MARKET_HTTP_HOST, port: int = MARKET_HTTP_PORT):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj) -> None:
            html = isinstance(obj, HtmlPage)
            data = (str(obj) if html else json.dumps(obj)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", obj.content_type if html else "application/json")
            self.send_header("Cache-Control", "no-store")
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
    parser.add_argument("--demo-flow", action="store_true",
                        help="add a paper noise trader so trades print 24/7 (tagged demo on the chart)")
    args = parser.parse_args()
    svc = MarketService(store=args.store, oracle_file=args.oracle, chart_store=args.store / "chart", bots=LIVE_BOTS,
                        demo_flow=args.demo_flow)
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
    print(f"live chart:     http://{MARKET_HTTP_HOST}:{args.port}/chart")
    start_compressor([args.store / "chart", args.store / "trades", args.store / "perps" / "trades"], svc.clock)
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
