"""Rule-based ASX announcement flags (Phase 4). Rules and source: config/announcements.py.

`classify` turns one announcement into a Flag (or None); `AnnouncementWatcher` polls the free
endpoint a few stocks per tick, keeps every stock's recent announcements and answers, at any
instant, which stocks are halted and which carry a widening flag. Everything is derived from
the announcements' own release times, so a restart rebuilds the same flags.
"""
import json
import re
import urllib.request
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

import pandas as pd

from ingest.durable import read_json, write_json
from config.announcements import (
    ANNOUNCEMENTS_URL, FETCH_TIMEOUT_SECONDS, HALT_MAX_HOURS, POLL_MAX_PER_TICK, POLL_ROUND_MINUTES, RULES,
    USER_AGENT, WINDOW_AFTER_OPEN, WINDOW_INTRADAY,
)
from session.state import SessionState, is_trading_day, next_trading_day, session_state, session_times, \
    sydney_date, to_utc

_COMPILED = [(name, re.compile(rx, re.I), ps, mult, cap) for name, rx, ps, mult, cap in RULES]


@dataclass(frozen=True)
class Flag:
    ticker: str
    rule: str
    released: pd.Timestamp
    until: pd.Timestamp
    sigma_mult: float | None
    leverage_cap: int | None
    headline: str
    price_sensitive: bool

    def to_dict(self) -> dict:
        d = asdict(self)
        d["released"], d["until"] = self.released.isoformat(), self.until.isoformat()
        return d


def next_open_after(t: pd.Timestamp, ticker: str) -> pd.Timestamp:
    """The stock's first continuous-session start strictly after `t`."""
    day = sydney_date(t)
    for _ in range(20):
        if is_trading_day(day):
            start = session_times(day, ticker).continuous_start
            if start > t:
                return start
        day = next_trading_day(day) if is_trading_day(day) else day + timedelta(days=1)
    raise ValueError(f"no ASX open within 20 days of {t}")


def window_end(released: pd.Timestamp, ticker: str) -> pd.Timestamp:
    if session_state(released, ticker) is SessionState.CONTINUOUS:
        return released + WINDOW_INTRADAY
    return max(next_open_after(released, ticker) + WINDOW_AFTER_OPEN, released + WINDOW_INTRADAY)


def classify(ticker: str, item: dict) -> Flag | None:
    """One announcement -> its Flag (rule, window, effects), or None if no rule applies."""
    text = f"{item.get('headline', '')} {item.get('announcementType', '')}"
    ps = bool(item.get("isPriceSensitive"))
    released = to_utc(pd.Timestamp(item["date"]))
    for name, rx, needs_ps, mult, cap in _COMPILED:
        if (ps or not needs_ps) and rx.search(text):
            until = released + pd.Timedelta(hours=HALT_MAX_HOURS) if name == "halt" else window_end(released, ticker)
            return Flag(ticker, name, released, until, mult, cap, str(item.get("headline", ""))[:200], ps)
    return None


def fetch_items(ticker: str) -> list[dict]:
    """The stock's latest announcements from the free endpoint (raises on any failure)."""
    url = ANNOUNCEMENTS_URL.format(code=ticker.split(".")[0].lower())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as r:  # noqa: S310 - fixed https host
        return json.loads(r.read().decode("utf-8"))["data"]["items"]


class AnnouncementWatcher:
    def __init__(self, tickers, store: Path | None = None, fetch=fetch_items,
                 max_per_tick: int = POLL_MAX_PER_TICK, round_minutes: float = POLL_ROUND_MINUTES):
        self.tickers = list(tickers)
        self.fetch = fetch
        self.max_per_tick = max_per_tick
        self.round = pd.Timedelta(minutes=round_minutes)
        self.store = None if store is None else Path(store)
        self.items: dict[str, dict[str, dict]] = {}     # ticker -> documentKey -> item
        self.queue: list[str] = []
        self.round_started: pd.Timestamp | None = None
        self.status = {"last_poll": None, "errors": {}, "polled": 0}
        if self.store is not None and (self.store / "recent.json").exists():
            try:
                self.items = read_json(self.store / "recent.json")
            except (OSError, ValueError):   # unreadable: start empty, the next round refetches
                self.items = {}

    def _key(self, item: dict) -> str:
        return item.get("documentKey") or f"{item.get('date')}|{item.get('headline')}"

    def add(self, ticker: str, items: list[dict], now=None) -> list[dict]:
        """Record fetched items; returns the ones not seen before (also appended to the log)."""
        known = self.items.setdefault(ticker, {})
        new = [it for it in items if self._key(it) not in known]
        for it in new:
            known[self._key(it)] = it
        if len(known) > 30:   # keep the latest 30 per stock
            keep = sorted(known.items(), key=lambda kv: kv[1]["date"])[-30:]
            self.items[ticker] = dict(keep)
        if new and self.store is not None:
            self.store.mkdir(parents=True, exist_ok=True)
            with (self.store / "log.jsonl").open("a", encoding="utf-8") as f:
                for it in new:
                    fl = classify(ticker, it)
                    f.write(json.dumps({"ticker": ticker, "seen_at": None if now is None else to_utc(now).isoformat(),
                                        "rule": fl.rule if fl else None, **it}) + "\n")
        return new

    def poll(self, now) -> None:
        """Fetch the next few stocks of the current round (network; failures are recorded)."""
        now = to_utc(now)
        if not self.queue and (self.round_started is None or now - self.round_started >= self.round):
            self.queue, self.round_started = list(self.tickers), now
        batch, self.queue = self.queue[:self.max_per_tick], self.queue[self.max_per_tick:]
        for tk in batch:
            try:
                self.add(tk, self.fetch(tk), now)
                self.status["errors"].pop(tk, None)
            except Exception as err:  # noqa: BLE001 - a failed fetch keeps what we have
                self.status["errors"][tk] = f"{type(err).__name__}: {err}"[:200]
        if batch:
            self.status["last_poll"] = now.isoformat()
            self.status["polled"] += len(batch)
            if self.store is not None:
                self.store.mkdir(parents=True, exist_ok=True)
                write_json(self.store / "recent.json", self.items)

    def state(self, now) -> tuple[set[str], dict[str, Flag]]:
        """(halted stocks, active widening flag per stock) at `now`. A halt lasts until a later
        resume announcement or HALT_MAX_HOURS; of several open windows the strongest wins."""
        now = to_utc(now)
        halted, active = set(), {}
        for tk, known in self.items.items():
            flags = sorted((f for f in (classify(tk, it) for it in known.values()) if f is not None),
                           key=lambda f: f.released)
            flags = [f for f in flags if f.released <= now]
            last_halt = max((f.released for f in flags if f.rule == "halt"), default=None)
            last_resume = max((f.released for f in flags if f.rule == "resume"), default=None)
            if last_halt is not None and (last_resume is None or last_resume < last_halt) \
                    and now < last_halt + pd.Timedelta(hours=HALT_MAX_HOURS):
                halted.add(tk)
            live = [f for f in flags if f.rule != "halt" and f.released <= now < f.until]
            if live:
                active[tk] = max(live, key=lambda f: (f.sigma_mult or 0, f.released))
        return halted, active
