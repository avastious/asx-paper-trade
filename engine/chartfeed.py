"""Data for the live chart page (engine/static/chart.html, served at /chart by engine.service).

ChartRecorder samples every stock every SAMPLE_SECONDS: the oracle's fair price, oracle price
and 80% band (in the day session, when the oracle is the delayed real price: that price, and
an 80% band from the market's sigma for the stock), the spot book's mid, the perp mark and mid, the session state and any
announcement rule. Samples go to memory (the last KEEP_HOURS) and to
<store>/YYYY-MM-DD.csv (UTC date), so a restart reloads the last day. Trades come straight
from the exchanges' recent-trade buffers.

DemoFlow (opt-in, `engine.service --demo-flow`) is a paper noise trader so the chart has
trades to show when no one else is trading: one spot and one perp account sending small
random market orders at the simulation's per-state rates. Its trades are tagged "demo".
"""
import math
from collections import deque
from pathlib import Path

import numpy as np
import pandas as pd

from engine.reference import Z80
from config.market import (
    DEMO_LIMIT_OFFSET_BPS, DEMO_LIMIT_PROB, DEMO_LIMIT_TTL_SECONDS, DEMO_PERP_SHARE, DEMO_RATE_PER_MIN, SIM_ORDER_NOTIONAL_MEDIAN,
    SIM_ORDER_NOTIONAL_SIGMA,
)
from engine.ticks import contract_divisor, from_units, round_down, round_up

SAMPLE_SECONDS = 5
KEEP_HOURS = 24
FIELDS = ["t", "fair", "oracle", "lo", "hi", "mid", "mark", "perp_mid", "state", "ann"]
DEMO_SPOT, DEMO_PERP = "demo_spot", "demo_perp"
DEMO_CASH = 50_000_000.0
DEMO_RATE_SCALE = 1.0   # x DEMO_RATE_PER_MIN (config/market.py)


def _num(v):
    return None if v is None or (isinstance(v, float) and not math.isfinite(v)) else round(float(v), 4)


def _mid(x, tk):
    if tk not in x.books:            # e.g. the ASX 200: a perp-only market has no spot book
        return None
    b, a = x.best_bid(tk), x.best_ask(tk)
    return None if b is None or a is None else (b + a) / 2


class ChartRecorder:
    def __init__(self, store: Path | None = None, sample_seconds: float = SAMPLE_SECONDS, keep_hours: float = KEEP_HOURS):
        self.store = None if store is None else Path(store)
        self.every = pd.Timedelta(seconds=sample_seconds)
        self.keep = pd.Timedelta(hours=keep_hours)
        self.series: dict[str, deque] = {}
        self.last: pd.Timestamp | None = None
        if self.store is not None:
            self._load()

    def _load(self) -> None:
        now = pd.Timestamp.now(tz="UTC")
        first = (now - self.keep).date().isoformat()
        for path in sorted(self.store.glob("*.csv")):
            if path.stem < first:
                continue
            df = pd.read_csv(path, names=["ticker"] + FIELDS, header=None, keep_default_na=True)
            df = df[df["t"] >= (now - self.keep).timestamp()]
            for row in df.itertuples(index=False):
                vals = [None if (isinstance(v, float) and math.isnan(v)) else v for v in row[1:]]
                self.series.setdefault(row[0], deque()).append(tuple(vals))

    def sample(self, now, svc) -> bool:
        """Record one sample per stock if SAMPLE_SECONDS have passed. Returns True if it did."""
        if self.last is not None and now - self.last < self.every:
            return False
        self.last = now
        t = round(now.timestamp(), 1)
        rows = []
        for rec in svc._records:
            tk = rec["ticker"]
            ann = (rec.get("announcement") or {}).get("rule")
            fair, lo, hi = rec.get("fair_price"), rec.get("band_lo"), rec.get("band_hi")
            ref = svc.refs.get(tk)
            if fair is None:              # daytime: the oracle is the delayed real price
                fair = rec.get("oracle_price")
            if (lo is None or hi is None) and ref is not None:   # 80% band from the market's sigma
                lo, hi = ref.price * math.exp(-Z80 * ref.sigma), ref.price * math.exp(Z80 * ref.sigma)
            row = (t, _num(fair), _num(rec.get("oracle_price")), _num(lo),
                   _num(hi), _num(_mid(svc.exchange, tk)), _num(svc.perps.mark(tk)),
                   _num(_mid(svc.perps, tk)), rec.get("state"), ann)
            q = self.series.setdefault(tk, deque())
            q.append(row)
            while q and q[0][0] < t - self.keep.total_seconds():
                q.popleft()
            rows.append((tk, row))
        if self.store is not None and rows:
            self.store.mkdir(parents=True, exist_ok=True)
            with (self.store / f"{now.date().isoformat()}.csv").open("a", encoding="utf-8") as f:
                for tk, row in rows:
                    f.write(",".join([tk] + ["" if v is None else str(v) for v in row]) + "\n")
        return True

    def get(self, ticker: str, since: float = 0.0) -> list[dict]:
        return [dict(zip(FIELDS, r)) for r in self.series.get(ticker, ()) if r[0] > since]


def trades_json(x, ticker: str, since_id: int = 0, limit: int = 500, kind: str = "spot") -> list[dict]:
    out = []
    for tr in x.trades(ticker, limit=limit):
        if tr.id <= since_id:
            continue
        demo = DEMO_SPOT in (tr.buyer, tr.seller) or DEMO_PERP in (tr.buyer, tr.seller)
        out.append({"id": tr.id, "t": round(tr.ts.timestamp(), 3), "price": tr.price, "qty": tr.qty,
                    "notional": tr.notional,
                    "side": tr.aggressor, "kind": kind, "demo": demo})
    return out


class DemoFlow:
    """Small random paper orders on spot and perps, so trades print 24/7: market orders,
    and passive limit orders near the fair price that are cancelled after a TTL."""

    def __init__(self, svc, seed: int = 11, rate_scale: float = DEMO_RATE_SCALE):
        self.svc = svc
        self.rng = np.random.default_rng(seed)
        self.rate_scale = rate_scale
        self.last: pd.Timestamp | None = None
        self.resting: deque = deque()        # (expiry, exchange, account, order id)
        if DEMO_SPOT not in svc.exchange.accounts:
            svc.exchange.open_account(DEMO_SPOT, kind="user", cash=DEMO_CASH)
        if DEMO_PERP not in svc.perps.accounts:
            svc.perps.open_margin_account(DEMO_PERP, DEMO_CASH)

    def _limit_price(self, ref, side: str) -> float:
        off = abs(self.rng.normal(0.0, DEMO_LIMIT_OFFSET_BPS)) / 1e4
        if side == "buy":
            return from_units(round_down(ref.price * math.exp(-off), ref.ticker))
        return from_units(round_up(ref.price * math.exp(off), ref.ticker))

    def step(self, now) -> int:
        """Send this interval's orders and cancel expired ones. Returns how many were sent."""
        dt = 1.0 if self.last is None else min(60.0, (now - self.last).total_seconds())
        self.last = now
        svc = self.svc
        while self.resting and self.resting[0][0] <= now:
            _, x, acct, oid = self.resting.popleft()
            x.cancel(acct, oid, now)
        sent = 0
        ttl = pd.Timedelta(seconds=DEMO_LIMIT_TTL_SECONDS)
        for tk, ref in list(svc.refs.items()):
            rate = DEMO_RATE_PER_MIN.get(ref.state.value, 0.5) * self.rate_scale * dt / 60
            for _ in range(self.rng.poisson(rate)):
                notional = SIM_ORDER_NOTIONAL_MEDIAN * math.exp(self.rng.normal(0, SIM_ORDER_NOTIONAL_SIGMA))
                qty = max(1, int(notional * contract_divisor(tk) / ref.price))
                limit = self.rng.random() < DEMO_LIMIT_PROB
                if tk in svc.exchange.books and self.rng.random() >= DEMO_PERP_SHARE:
                    x, acct = svc.exchange, DEMO_SPOT
                    pos = x.accounts[acct].positions.get(tk, 0)
                    side = "sell" if pos >= qty and self.rng.random() < 0.5 else "buy"
                    kw = {}
                else:
                    x, acct = svc.perps, DEMO_PERP
                    pos = x.accounts[acct].positions.get(tk, 0)
                    side = "sell" if (pos > 0 or (pos == 0 and self.rng.random() < 0.5)) else "buy"
                    kw = {"leverage": 2}
                place = x.place if x is svc.exchange else x.place_perp
                if limit:
                    res = place(acct, tk, side, qty, now, order_type="limit", price=self._limit_price(ref, side),
                                tag="demo", **kw)
                    if res.ok and res.order is not None and res.order.status in ("open", "partial"):
                        self.resting.append((now + ttl, x, acct, res.order.id))
                else:
                    place(acct, tk, side, qty, now, order_type="market", tag="demo", **kw)
                sent += 1
        return sent


CANDLE_INTERVALS = (60, 300, 900, 3600)   # seconds offered by the trader page


def candles(samples: list[dict], trades: list[dict], interval: int, field: str = "mark") -> list[dict]:
    """OHLC candles of perp trade prices (as on Hyperliquid) with perp traded volume.

    Each candle opens at the previous close, so the chart has no gaps. A candle with no
    trades follows the mark (from the 5 s samples; trades are not kept across a restart),
    and one with neither is flat at the previous close. Times are UTC epoch seconds at the candle start. `fair` is
    the last oracle fair price in the candle.
    """
    out: dict[int, dict] = {}
    marks: dict[int, list] = {}
    for s in samples:
        t0 = int(s["t"] // interval * interval)
        f = s.get("fair") if s.get("fair") is not None else s.get("oracle")
        c = out.setdefault(t0, {"time": t0, "volume": 0.0, "fair": None, "px": []})
        if f is not None:
            c["fair"] = f
        if s.get(field) is not None:
            marks.setdefault(t0, []).append(s[field])
    for tr in sorted(trades, key=lambda r: r["t"]):
        t0 = int(tr["t"] // interval * interval)
        c = out.setdefault(t0, {"time": t0, "volume": 0.0, "fair": None, "px": []})
        c["volume"] += tr.get("notional", tr["qty"] * tr["price"])
        c["px"].append(tr["price"])
    res, prev = [], None
    for t0 in sorted(out):
        c = out.pop(t0)
        px = c.pop("px")
        if not px:                       # no trades in this candle: follow the mark
            px = marks.get(t0, [])
        if not px and prev is None:
            continue
        o = prev if prev is not None else px[0]
        seq = [o] + px
        c.update(open=o, high=max(seq), low=min(seq), close=seq[-1])
        prev = c["close"]
        res.append(c)
    return res
