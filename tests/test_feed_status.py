"""Fixes after Phase 3 (written before the code): a stale price feed pulls bot quotes within
about a minute, and Phase 1 fetch failures reach the market.

Stale file. The market treats the Phase 1 output as stale once its generated_at is older
than ORACLE_STALE_SECONDS (90 s: Phase 1 publishes every 60 s, so this is one missed
publish plus 30 s). At that one threshold the bots pull their quotes AND new orders are
refused; perps pause.

Fetch failures. Phase 1 writes, in latest.json's "feed", a "failures" map: every driver or
ticker whose latest fetch failed, with the time the failures began. The market's rule
(engine/feed.py):
  feed status (live mode only; offline/replay output and files without "feed" are not judged)
    ok        the latest fetch round had no errors and nothing is failing
    degraded  something is failing, and some fetch succeeded less than FEED_FAILING_AFTER_MINUTES ago
    failing   nothing has been fetched successfully for FEED_FAILING_AFTER_MINUTES (30)
  per stock
    failing   the feed is failing, or the stock's own fetch has failed for 30 minutes
    degraded  the stock's own fetch is failing, or a driver is failing while its oracle is
              the model (or a held model value)
  effects: degraded -> sigma x FEED_DEGRADED_SIGMA_MULT (band and bot spreads widen);
           failing  -> as a stale oracle for that stock (bots pull, orders refused, perps pause).
Status shows on /health, /reference and /perp/reference.
"""
import json
import os

import numpy as np
import pandas as pd
import pytest

from config.market import FEED_DEGRADED_SIGMA_MULT, FEED_FAILING_AFTER_MINUTES, ORACLE_STALE_SECONDS
from engine.feed import feed_health, ticker_feed_status
from engine.reference import Z80
from engine.service import MarketService

TICKERS = ["BHP.AX", "CBA.AX"]
T0 = pd.Timestamp("2026-12-15T12:00:00Z")          # 23:00 Sydney, overnight
MIN = pd.Timedelta(minutes=1)


def iso(t):
    return t.isoformat()


def live_feed(now, last_ok_ago=1, errors=0, failures=None):
    return {"mode": "live", "last_ok": iso(now - last_ok_ago * MIN), "last_error": "x" if errors else None,
            "consecutive_errors": errors, "failures": failures or {}}


def write_oracle(path, now, feed=None, state="overnight", source="model", generated_at=None):
    recs = []
    for tk, p in {"BHP.AX": 45.0, "CBA.AX": 167.5}.items():
        recs.append({"ticker": tk, "now": iso(now), "state": state, "oracle_source": source, "oracle_price": p,
                     "fair_price": p, "band_lo": p * np.exp(-Z80 * 0.006), "band_hi": p * np.exp(Z80 * 0.006)})
    payload = {"generated_at": iso(generated_at or now), "prices": recs}
    if feed is not None:
        payload["feed"] = feed
    path.write_text(json.dumps(payload), encoding="utf-8")
    ns = (generated_at or now).value                    # a distinct mtime per write (Windows mtime is coarse)
    os.utime(path, ns=(ns, ns))


@pytest.fixture
def svc(tmp_path):
    oracle = tmp_path / "latest.json"
    write_oracle(oracle, T0)
    s = MarketService(store=tmp_path / "market", oracle_file=oracle, tickers=TICKERS, day_sigma=lambda tk, d: 0.003)
    s.tick(T0)
    return s, oracle


# --- the stale-file threshold --------------------------------------------------------------------

def test_one_threshold_of_90_seconds_for_pulling_quotes_and_refusing_orders(svc):
    s, oracle = svc
    assert ORACLE_STALE_SECONDS == 90
    s.handle("POST", "/accounts", body={"id": "alice"}, now=T0)
    s.tick(T0 + pd.Timedelta(seconds=75))                 # a normal gap between publishes
    assert not s.oracle_stale and s.exchange.depth("BHP.AX")["bids"]
    late = T0 + pd.Timedelta(seconds=91)
    s.tick(late)
    assert s.oracle_stale
    assert s.exchange.depth("BHP.AX")["bids"] == [] and s.perps.depth("BHP.AX")["bids"] == []
    code, res = s.handle("POST", "/orders", body={"account": "alice", "ticker": "BHP.AX", "side": "buy",
                                                    "type": "market", "qty": 1}, now=late)
    assert not res["ok"] and res["reason"] == "no_reference_price"
    assert s.handle("GET", "/health", now=late)[1]["oracle_stale_reason"] == "oracle_file_old"


# --- the rule ----------------------------------------------------------------------------------------

def test_feed_health_rule():
    assert FEED_FAILING_AFTER_MINUTES == 30
    assert feed_health(None, T0)["status"] == "unknown"
    assert feed_health({"mode": "offline", "consecutive_errors": 3}, T0)["status"] == "offline"
    assert feed_health(live_feed(T0), T0)["status"] == "ok"
    f = live_feed(T0, last_ok_ago=12, errors=2, failures={"ES=F": {"kind": "driver", "since": iso(T0 - 12 * MIN)}})
    h = feed_health(f, T0)
    assert h["status"] == "degraded" and h["failing"] == ["ES=F"]
    assert feed_health(live_feed(T0, last_ok_ago=31, errors=4), T0)["status"] == "failing"
    assert feed_health({**live_feed(T0, errors=1), "last_ok": None}, T0)["status"] == "failing"


def test_ticker_status_rule():
    fail = {"BHP.AX": {"kind": "daily", "since": iso(T0 - 40 * MIN)},
            "CBA.AX": {"kind": "daily", "since": iso(T0 - 5 * MIN)},
            "ES=F": {"kind": "driver", "since": iso(T0 - 5 * MIN)}}
    h = feed_health(live_feed(T0, errors=1, failures=fail), T0)
    assert ticker_feed_status(h, "BHP.AX", "asx_delayed", T0) == "failing"
    assert ticker_feed_status(h, "CBA.AX", "asx_delayed", T0) == "degraded"
    assert ticker_feed_status(h, "WBC.AX", "model", T0) == "degraded"        # driver failing, model oracle
    assert ticker_feed_status(h, "WBC.AX", "asx_delayed", T0) == "ok"        # drivers don't feed a real price
    assert ticker_feed_status(feed_health(None, T0), "WBC.AX", "model", T0) == "ok"


# --- the market --------------------------------------------------------------------------------------

def test_degraded_feed_widens_sigma_and_shows_on_health(svc):
    s, oracle = svc
    t = T0 + MIN
    write_oracle(oracle, t, feed=live_feed(t, last_ok_ago=12, errors=1,
                                           failures={"ES=F": {"kind": "driver", "since": iso(t - 12 * MIN)}}))
    s.tick(t)
    assert s.exchange.reference("BHP.AX")["sigma"] == pytest.approx(0.006 * FEED_DEGRADED_SIGMA_MULT)
    assert s.exchange.depth("BHP.AX")["bids"]                                   # still quoting
    h = s.handle("GET", "/health", now=t)[1]
    assert h["feed"]["status"] == "degraded" and h["feed"]["failing"] == ["ES=F"]
    assert s.handle("GET", "/reference", now=t)[1]["BHP.AX"]["feed_status"] == "degraded"
    assert s.handle("GET", "/perp/reference", now=t)[1]["BHP.AX"]["feed_status"] == "degraded"


def test_failing_feed_is_treated_as_stale(svc):
    s, oracle = svc
    t = T0 + MIN
    s.handle("POST", "/accounts", body={"id": "alice"}, now=t)
    write_oracle(oracle, t, feed=live_feed(t, last_ok_ago=31, errors=5))
    s.tick(t)
    assert s.oracle_stale and s.exchange.depth("BHP.AX")["bids"] == []
    res = s.handle("POST", "/orders", body={"account": "alice", "ticker": "BHP.AX", "side": "buy",
                                            "type": "market", "qty": 1}, now=t)[1]
    assert res["reason"] == "no_reference_price"
    h = s.handle("GET", "/health", now=t)[1]
    assert h["feed"]["status"] == "failing" and h["oracle_stale_reason"] == "feed_failing"
    t2 = t + MIN                                                                # Yahoo back
    write_oracle(oracle, t2, feed=live_feed(t2))
    s.tick(t2)
    assert not s.oracle_stale and s.exchange.depth("BHP.AX")["bids"]


def test_one_failing_stock_is_pulled_alone(svc):
    s, oracle = svc
    t = T0 + MIN
    write_oracle(oracle, t, feed=live_feed(t, errors=1, failures={
        "BHP.AX": {"kind": "daily", "since": iso(t - 45 * MIN)}}))
    s.tick(t)
    assert not s.oracle_stale
    assert s.exchange.depth("BHP.AX")["bids"] == [] and "BHP.AX" not in s.exchange.refs
    assert s.perps.liquidations_paused("BHP.AX", t)
    assert s.exchange.depth("CBA.AX")["bids"] and s.perps.depth("CBA.AX")["bids"]
    assert s.handle("GET", "/reference", now=t)[1]["CBA.AX"]["feed_status"] == "ok"


# --- Phase 1 writes the failures ----------------------------------------------------------------------

class FlakyFetcher:
    """Fails for the names in `bad`; for the others returns the tail of the cached bars."""

    def __init__(self, bad, frames):
        self.bad = set(bad)
        self.frames = frames

    def hourly(self, ticker, start):
        if ticker in self.bad:
            raise ConnectionError(f"Yahoo hiccup for {ticker}")
        return self.frames[ticker]

    def daily(self, ticker, start):
        raise ConnectionError("not needed here")


def test_publisher_writes_and_clears_fetch_failures(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "data"
    if not (root / "hourly_ES_F.csv").exists():
        pytest.skip("needs the data/ cache")
    from config.universe import RIDGE_ALPHAS
    from oracle.marketdata import MarketData
    from oracle.service import Publisher

    import shutil

    data = MarketData.from_cache()
    frames = {}
    cache = tmp_path / "cache"
    cache.mkdir()
    for name in data.hourly:
        src = root / f"hourly_{name.replace('=', '_').replace('.', '_')}.csv"
        shutil.copy(src, cache / src.name)              # the updater merges into a copy of the cache
        raw = pd.read_csv(src, index_col=0)
        raw.index = pd.to_datetime(raw.index, utc=True)
        frames[name] = raw.iloc[-30:]
    now = pd.Timestamp("2026-12-15T12:00:00Z")
    pub = Publisher(data, out_dir=tmp_path, tickers=["BHP.AX"], alphas=RIDGE_ALPHAS,
                    fetcher=FlakyFetcher({"ES=F"}, frames), cache_dir=cache)
    pub.tick(now)
    feed = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))["feed"]
    assert set(feed["failures"]) == {"ES=F"}
    f = feed["failures"]["ES=F"]
    assert f["kind"] == "driver" and f["since"] == now.isoformat() and "hiccup" in f["error"]
    pub.tick(now + pd.Timedelta(minutes=10))                 # still failing: `since` is kept
    feed = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))["feed"]
    assert feed["failures"]["ES=F"]["since"] == now.isoformat()
    pub.updater.fetcher.bad = set()
    pub.tick(now + pd.Timedelta(minutes=20))
    feed = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))["feed"]
    assert feed["failures"] == {} and feed["consecutive_errors"] == 0
