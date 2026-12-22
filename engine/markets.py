"""Consumer view of the markets (workstream B): the data behind the markets page (/ and
/markets, engine/static/markets.html) and the plain-words session text on the trade page.

GET /api/markets returns, for the ASX 200 perp first and then each stock:
  price            the 24/7 price: the perp mark (the oracle price if there is no mark yet)
  last_close       the last official ASX close (closing auction) and its session date
  change_pct       price vs last_close
  volume_24h       perp traded value (A$) over the last 24 hours
  indicated_open   while the oracle is predicting the next open (overnight, pre-open,
                   weekend and the opening auction): the oracle's fair price, which is the
                   predicted opening price, with its % vs last_close and the session it is for
  status, status_label, status_text   session state in plain words (Live ASX, Overnight, ...)
and a market-wide line ("ASX open, closes in 3h 5m" / "ASX closed, opens Tue 10:00").

The last official close: the oracle's anchor close while the model runs (overnight, pre-open,
weekend); in the day session the oracle publishes no anchor, so the last one seen is kept
(store/last_close.json, power-safe) and, if none was seen (fresh start in the day), the
cached daily close before today. All time maths in UTC; Sydney only for the words shown.
"""
import json
import math
from collections import deque
from datetime import date
from pathlib import Path

import pandas as pd

from config.market import MARKET_DISPLAY
from config.universe_asx200 import ASX200
from engine.ticks import contract_divisor, tick_size
from ingest.durable import Unreadable, read_json, write_json
from session.state import SYDNEY, is_trading_day, session_state, session_times, sydney_date, target_session, to_utc

VOLUME_WINDOW = pd.Timedelta(hours=24)
NAMES = {f"{code}.AX": name for code, name, _, _ in ASX200}
MODEL_SOURCES = ("model", "hold_auction")      # the oracle is the predicted open


def display(ticker: str) -> dict:
    """Code, name, kind and unit shown for a market."""
    d = MARKET_DISPLAY.get(ticker)
    if d is not None:
        return dict(d)
    code = ticker.split(".")[0]
    return {"code": code, "name": NAMES.get(ticker, code), "kind": "stock", "unit": "shares", "unit_note": None}


# --- 24h volume ---------------------------------------------------------------------------

class VolumeTracker:
    """Rolling 24-hour traded value per market, in one-minute buckets (fed by the perp
    exchange's trade listener; reloaded from the day trade files after a restart)."""

    def __init__(self, window: pd.Timedelta = VOLUME_WINDOW):
        self.window = window
        self.buckets: dict[str, deque] = {}     # ticker -> deque of [minute epoch, value]

    def add(self, ticker: str, ts, value: float) -> None:
        m = int(to_utc(ts).timestamp() // 60)
        q = self.buckets.setdefault(ticker, deque())
        if q and q[-1][0] == m:
            q[-1][1] += value
        elif q and q[-1][0] > m:              # out of order (reload): find its bucket
            for b in q:
                if b[0] == m:
                    b[1] += value
                    break
            else:
                q.append([m, value])
                self.buckets[ticker] = deque(sorted(q))
        else:
            q.append([m, value])

    def on_trade(self, tr, exchange=None) -> None:
        self.add(tr.ticker, tr.ts, tr.notional)

    def total(self, ticker: str, now) -> float:
        q = self.buckets.get(ticker)
        if not q:
            return 0.0
        first = int((to_utc(now) - self.window).timestamp() // 60)
        while q and q[0][0] <= first:
            q.popleft()
        return float(sum(b[1] for b in q))

    def load(self, trades_dir: Path, now) -> int:
        """Reload the last 24 h from <trades_dir>/YYYY-MM-DD.jsonl (Sydney dates). Returns trades read."""
        now = to_utc(now)
        since = now - self.window
        days = {sydney_date(since), sydney_date(now)}
        n = 0
        for day in sorted(days):
            path = Path(trades_dir) / f"{day.isoformat()}.jsonl"
            if not path.exists():
                continue
            with path.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                        ts = to_utc(pd.Timestamp(d["ts"]))
                    except (ValueError, KeyError, TypeError):
                        continue              # a half-written last line
                    if since < ts <= now:
                        value = d.get("notional")     # logs before 2026-12-22 have none: qty was A$1 a point
                        self.add(d["ticker"], ts, float(d["price"]) * float(d["qty"]) if value is None else float(value))
                        n += 1
        return n


# --- last official close ------------------------------------------------------------------

class LastClose:
    """The last official ASX close per market, as the oracle last published it."""

    def __init__(self, path: Path | None = None, fallback=None):
        self.path = None if path is None else Path(path)
        self.fallback = fallback               # (ticker, day) -> (session date, close) or None
        self.closes: dict[str, tuple[date, float]] = {}
        self._dirty = False
        if self.path is not None and (self.path.exists() or self.path.with_name(self.path.name + ".prev").exists()):
            try:
                raw = read_json(self.path)
                self.closes = {tk: (date.fromisoformat(v["session"]), float(v["close"])) for tk, v in raw.items()}
            except (Unreadable, ValueError, KeyError, TypeError):
                self.closes = {}

    def update(self, rec: dict) -> None:
        close, session = rec.get("anchor_close"), rec.get("anchor_session")
        if close is None or session is None or not math.isfinite(close) or close <= 0:
            return
        day = date.fromisoformat(str(session)[:10])
        old = self.closes.get(rec["ticker"])
        if old is None or day > old[0] or (day == old[0] and close != old[1]):
            self.closes[rec["ticker"]] = (day, float(close))
            self._dirty = True

    def get(self, ticker: str, today: date) -> tuple[date, float] | None:
        """Last close of a session before `today`, or of `today` itself once it is over."""
        c = self.closes.get(ticker)
        if c is not None:
            return c
        if self.fallback is not None:
            return self.fallback(ticker, today)
        return None

    def save(self) -> None:
        if self.path is None or not self._dirty:
            return
        write_json(self.path, {tk: {"session": d.isoformat(), "close": c} for tk, (d, c) in self.closes.items()})
        self._dirty = False


def cached_previous_close(ticker: str, today: date) -> tuple[date, float] | None:
    """Last cached daily close strictly before `today` (offline Yahoo cache), if any."""
    from config.universe import DAILY_PERIOD
    from ingest.yahoo import fetch_daily

    try:
        closes = fetch_daily(ticker, DAILY_PERIOD, offline=True)["close"]
    except Exception:  # noqa: BLE001 - no cache
        return None
    past = closes[[d < today for d in closes.index]].dropna()
    if past.empty:
        return None
    d = past.index[-1]
    return (d if isinstance(d, date) else pd.Timestamp(d).date()), float(past.iloc[-1])


# --- plain words ----------------------------------------------------------------------------

def _dur(td: pd.Timedelta) -> str:
    mins = max(0, int(math.ceil(td.total_seconds() / 60)))
    h, m = divmod(mins, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d}d {h}h"
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _when(ts: pd.Timestamp, now: pd.Timestamp) -> str:
    """'10:00' today, 'tomorrow 10:00', 'Mon 10:00' otherwise (Sydney)."""
    loc, today = ts.tz_convert(SYDNEY), now.tz_convert(SYDNEY).date()
    if loc.date() == today:
        return loc.strftime("%H:%M")
    if (loc.date() - today).days == 1:
        return "tomorrow " + loc.strftime("%H:%M")
    return loc.strftime("%a %H:%M")


def next_open(now, ticker: str = "") -> pd.Timestamp:
    """UTC instant continuous trading next starts (today's if not started yet)."""
    now = to_utc(now)
    day = target_session(now, ticker)
    return session_times(day, ticker).continuous_start


def session_words(state: str, now, ticker: str = "", source: str | None = None) -> dict:
    """Status chip and a short sentence in plain words for one market."""
    now = to_utc(now)
    if state == "halted":
        return {"status": "halted", "status_label": "Halted",
                "status_text": "Trading halted on the ASX. Price held until it resumes."}
    if state in ("continuous", "closing_auction"):
        t = session_times(sydney_date(now), ticker)
        if source in ("hold_awaiting_open_print",):
            return {"status": "opening", "status_label": "Opening",
                    "status_text": "ASX just opened. Waiting for the first ASX price."}
        if state == "closing_auction":
            return {"status": "live", "status_label": "ASX closing",
                    "status_text": "ASX closing auction. Price held until the official close."}
        return {"status": "live", "status_label": "Live ASX",
                "status_text": f"ASX open, closes in {_dur(t.close_auction_start - now)}."}
    op = next_open(now, ticker)
    when = f"opens in {_dur(op - now)}" if op - now < pd.Timedelta(hours=12) else f"opens {_when(op, now)}"
    if state == "weekend_holiday":
        weekday = now.tz_convert(SYDNEY).weekday() < 5
        return {"status": "weekend", "status_label": "Holiday" if weekday else "Weekend",
                "status_text": f"Market closed, ASX {when}. Price from the overnight model."}
    if state == "opening_auction":
        return {"status": "overnight", "status_label": "Opening",
                "status_text": "ASX opening auction now. Price held at the indicated open."}
    label = "Pre-open" if state == "pre_open" else "Overnight"
    return {"status": "overnight", "status_label": label,
            "status_text": f"Market closed, ASX {when}. Price from the overnight model."}


def market_banner(now) -> dict:
    """One line for the whole market (the stocks' session, no halts)."""
    now = to_utc(now)
    state = session_state(now, "A").value
    w = session_words(state, now, "A")
    op = next_open(now)
    return {"state": state, "open": state in ("continuous", "closing_auction"), "text": w["status_text"],
            "next_open": op.isoformat(), "next_open_local": op.tz_convert(SYDNEY).strftime("%a %d %b %H:%M"),
            "trading_day_today": is_trading_day(sydney_date(now))}


def market_row(ticker: str, rec: dict | None, perps, volume: VolumeTracker, closes: LastClose, now) -> dict:
    now = to_utc(now)
    rec = rec or {}
    state = rec.get("state")
    source = rec.get("oracle_source")
    mark = perps.mark(ticker) if ticker in perps.oracle else None
    oracle = rec.get("oracle_price")
    price = mark if mark is not None else oracle
    lc = closes.get(ticker, sydney_date(now))
    last_close = None if lc is None else lc[1]
    chg = None if (price is None or not last_close) else (price / last_close - 1) * 100
    ind = rec.get("fair_price") if source in MODEL_SOURCES else None
    ind_pct = None if (ind is None or not last_close) else (ind / last_close - 1) * 100
    words = session_words(state, now, ticker, source) if state else {"status": "unknown", "status_label": "No price",
                                                                     "status_text": "Waiting for a price."}
    stale = ticker not in perps.oracle or perps.oracle[ticker].get("stale", True)
    ann = rec.get("announcement") or {}
    try:
        max_lev = perps.max_leverage_of(ticker)
    except KeyError:
        max_lev = None
    tgt = rec.get("target_session")
    return {"ticker": ticker, **display(ticker), "symbol": display(ticker)["code"] + "-PERP",
            "price": price, "mark": mark, "fair": oracle, "tick": tick_size(price or 1.0, ticker),
            "contract_size": 1 / contract_divisor(ticker),        # value of a contract = price * this
            "last_close": last_close, "last_close_session": None if lc is None else lc[0].isoformat(),
            "change_pct": chg, "volume_24h": volume.total(ticker, now),
            "indicated_open": ind, "indicated_open_pct": ind_pct,
            "indicated_open_for": None if ind is None or not tgt else str(tgt)[:10],
            "state": state, **words, "stale": stale, "max_leverage": max_lev,
            "announcement": ann.get("rule"), "headline": ann.get("headline")}


def markets_view(svc, now) -> dict:
    now = to_utc(now)
    recs = {r["ticker"]: r for r in svc._records}
    order = [tk for tk in svc.perp_tickers if tk in MARKET_DISPLAY] + \
            [tk for tk in svc.perp_tickers if tk not in MARKET_DISPLAY]
    rows = [market_row(tk, recs.get(tk), svc.perps, svc.volume, svc.last_close, now) for tk in order]
    return {"now": now.isoformat(), "market": market_banner(now), "oracle_stale": svc.oracle_stale,
            "paper_only": True, "markets": rows}
