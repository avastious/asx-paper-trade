"""Publisher service and incremental cache updates (written before ingest/live.py and oracle/service.py).

The network is replaced by a fake fetcher; nothing here touches Yahoo.
"""
import json
import urllib.request
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from ingest.live import IncrementalUpdater, daily_due, drivers_due
from session.state import session_times

ROOT = Path(__file__).resolve().parent.parent
HAVE_CACHE = (ROOT / "data" / "daily_IDX_AXJO.csv").exists() and (ROOT / "data" / "hourly_ES_F.csv").exists()
needs_cache = pytest.mark.skipif(not HAVE_CACHE, reason="needs the data/ cache")
SYD = ZoneInfo("Australia/Sydney")
NY = ZoneInfo("America/New_York")
COLS = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Dividends", "Stock Splits"]


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


def raw_frame(index, price=100.0) -> pd.DataFrame:
    n = len(index)
    vals = np.full((n, len(COLS)), price, dtype=float)
    vals[:, 5] = 1000.0
    vals[:, 6:] = 0.0
    return pd.DataFrame(vals, index=index, columns=COLS)


class FakeFetcher:
    def __init__(self, hourly=None, daily=None, fail=False):
        self.hourly_frames = hourly or {}
        self.daily_frames = daily or {}
        self.fail = fail
        self.calls = []

    def hourly(self, ticker, start):
        self.calls.append(("hourly", ticker, start))
        if self.fail:
            raise ConnectionError("Yahoo hiccup")
        return self.hourly_frames[ticker]

    def daily(self, ticker, start):
        self.calls.append(("daily", ticker, start))
        if self.fail:
            raise ConnectionError("Yahoo hiccup")
        return self.daily_frames[ticker]


# --- incremental cache updates ---------------------------------------------------------

def test_hourly_update_appends_dedupes_and_drops_the_open_bar(tmp_path):
    cached = raw_frame(pd.date_range("2026-12-17 00:00", periods=10, freq="1h", tz="UTC"), 1.0)
    cached.index.name = "Datetime"
    cached.to_csv(tmp_path / "hourly_ES_F.csv")
    now = pd.Timestamp("2026-12-17 12:20", tz="UTC")
    # Overlaps the cache from 08:00, revises 09:00, and includes the bar still open at 12:20 (12:00-13:00).
    new = raw_frame(pd.date_range("2026-12-17 08:00", "2026-12-17 12:00", freq="1h", tz="UTC"), 2.0)
    upd = IncrementalUpdater(FakeFetcher(hourly={"ES=F": new.tz_convert("America/New_York")}), data_dir=tmp_path)
    bars = upd.update_hourly("ES=F", now)
    assert bars.index.is_unique and bars.index.is_monotonic_increasing
    assert bars.index[-1] == pd.Timestamp("2026-12-17 11:00", tz="UTC")  # 12:00 bar still open: dropped
    assert bars.loc[pd.Timestamp("2026-12-17 09:00", tz="UTC"), "close"] == 2.0  # revised value wins
    assert bars.loc[pd.Timestamp("2026-12-17 07:00", tz="UTC"), "close"] == 1.0
    reread = pd.read_csv(tmp_path / "hourly_ES_F.csv", index_col=0)
    assert len(reread) == 12 and str(pd.to_datetime(reread.index, utc=True).tz) == "UTC"


def test_daily_update_appends_complete_sessions_and_returns_todays_quote(tmp_path):
    def day_index(days):
        return pd.DatetimeIndex([pd.Timestamp(datetime.combine(date.fromisoformat(d), time(0), tzinfo=SYD))
                                 for d in days]).tz_convert("UTC")

    cached = raw_frame(day_index(["2026-12-14", "2026-12-15"]), 50.0)
    cached.index.name = "Date"
    cached.to_csv(tmp_path / "daily_CBA_AX.csv")
    new = raw_frame(day_index(["2026-12-15", "2026-12-16", "2026-12-17"]), 51.0)
    new.loc[new.index[-1], "Close"] = 52.5  # today's partial bar: last price so far
    new.loc[new.index[-1], "Open"] = 51.2
    now = syd("2026-12-17", "11:30")
    upd = IncrementalUpdater(FakeFetcher(daily={"CBA.AX": new.tz_convert(SYD)}), data_dir=tmp_path)
    bars, quote = upd.update_daily("CBA.AX", now)
    assert list(bars.index) == [date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)]
    assert quote is not None and quote.price == 52.5 and quote.open == 51.2
    assert quote.session_date == date(2026, 12, 17)
    assert quote.fetched_at == now and quote.as_of == now - pd.Timedelta(minutes=20)

    # After the close (+30 min) the same bar is final and goes into the cache; no quote.
    later = session_times(date(2026, 12, 17), "CBA.AX").anchor + pd.Timedelta(minutes=31)
    bars, quote = upd.update_daily("CBA.AX", later)
    assert bars.index[-1] == date(2026, 12, 17) and quote is None


def test_daily_update_before_the_open_gives_no_quote(tmp_path):
    idx = pd.DatetimeIndex([pd.Timestamp(datetime.combine(date(2026, 12, 17), time(0), tzinfo=SYD))]).tz_convert("UTC")
    new = raw_frame(idx, 51.0)
    new["Open"] = np.nan
    upd = IncrementalUpdater(FakeFetcher(daily={"CBA.AX": new}), data_dir=tmp_path)
    _, quote = upd.update_daily("CBA.AX", syd("2026-12-17", "09:30"))
    assert quote is None


# --- scheduling ----------------------------------------------------------------------------

def test_drivers_due_after_bar_boundary_with_grace():
    last = syd("2026-12-15", "07:55")
    assert not drivers_due(syd("2026-12-15", "08:00:10"), last)   # boundary passed, within grace
    assert drivers_due(syd("2026-12-15", "08:01"), last)          # in time for the 08:01 mark
    assert not drivers_due(syd("2026-12-15", "08:02"), syd("2026-12-15", "08:01"))
    assert drivers_due(syd("2026-12-15", "08:12"), syd("2026-12-15", "08:01"))  # periodic


def test_daily_due():
    # During trading: every minute for quotes.
    # have_latest_final: the cache holds the bar of the latest session that should be final by now
    # (today's from the anchor + 30 min, else the previous session's).
    assert daily_due(syd("2026-12-15", "11:00"), syd("2026-12-15", "10:54"), have_latest_final=True)
    assert daily_due(syd("2026-12-15", "11:00"), syd("2026-12-15", "10:59"), have_latest_final=True)
    assert not daily_due(syd("2026-12-15", "11:00"), syd("2026-12-15", "10:59:30"), have_latest_final=True)
    # Quotes continue through the closing auction (they give the provisional anchor) ...
    assert not daily_due(syd("2026-12-15", "16:20"), syd("2026-12-15", "16:19:30"), have_latest_final=True)
    assert daily_due(syd("2026-12-15", "16:20"), syd("2026-12-15", "16:14"), have_latest_final=True)
    # ... then every minute until the final bar is in, then nothing.
    assert daily_due(syd("2026-12-15", "16:41"), syd("2026-12-15", "16:36"), have_latest_final=False)
    assert not daily_due(syd("2026-12-15", "17:30"), syd("2026-12-15", "16:41"), have_latest_final=True)
    assert not daily_due(syd("2026-12-19", "12:00"), syd("2026-12-18", "16:45"), have_latest_final=True)
    # Catch-up after downtime (e.g. started on a Saturday without Friday's bar).
    assert daily_due(syd("2026-12-19", "12:00"), None, have_latest_final=False)


# --- publisher ------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def cache_data():
    if not HAVE_CACHE:
        pytest.skip("needs the data/ cache")
    from oracle.marketdata import MarketData

    return MarketData.from_cache()


def make_publisher(data, tmp_path, **kw):
    from config.universe import RIDGE_ALPHAS
    from oracle.service import Publisher

    return Publisher(data.copy(), out_dir=tmp_path, tickers=["BHP.AX", "CBA.AX"], alphas=RIDGE_ALPHAS, **kw)


@needs_cache
def test_tick_publishes_latest_and_history_with_mark(cache_data, tmp_path):
    pub = make_publisher(cache_data, tmp_path)
    pub.tick(syd("2026-12-15", "08:01"))
    latest = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert {p["ticker"] for p in latest["prices"]} == {"BHP.AX", "CBA.AX"}
    bhp = next(p for p in latest["prices"] if p["ticker"] == "BHP.AX")
    assert bhp["state"] == "pre_open" and bhp["oracle_source"] == "model"
    assert bhp["band_lo"] < bhp["fair_price"] < bhp["band_hi"]
    assert latest["generated_at"].endswith("+00:00")
    lines = (tmp_path / "history" / "2026-12-15.jsonl").read_text(encoding="utf-8").splitlines()
    recs = [json.loads(x) for x in lines]
    assert len(recs) == 2 and all(r["mark"] == "08:00" for r in recs)
    # 5 s ticks: the mark is labelled on its first tick only, not on every tick in its minute
    pub.tick(syd("2026-12-15", "08:01:05"))
    latest = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert all(p["mark"] is None for p in latest["prices"])


@needs_cache
def test_fetch_failure_keeps_last_good_value_and_flags_it(cache_data, tmp_path):
    data = cache_data.copy()
    cut = syd("2026-12-15", "03:00")
    for name in data.hourly:
        data.hourly[name] = data.hourly[name][data.hourly[name]["close_time"] < cut]
    for name in data.xyz:                                  # the xyz perps went quiet too
        data.xyz[name] = data.xyz[name][data.xyz[name]["close_time"] < cut]
    from config.universe import RIDGE_ALPHAS
    from oracle.service import Publisher

    pub = Publisher(data, out_dir=tmp_path, tickers=["BHP.AX"], alphas=RIDGE_ALPHAS,
                    fetcher=FakeFetcher(fail=True), cache_dir=tmp_path / "cache")
    pub.tick(syd("2026-12-15", "07:30"))
    latest = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    p = latest["prices"][0]
    assert p["fair_price"] is not None                     # last good data still gives a price
    assert p["stale"]["ES=F"] is True                      # ... flagged stale
    assert latest["feed"]["consecutive_errors"] >= 1 and "hiccup" in latest["feed"]["last_error"]


@needs_cache
def test_halted_ticker_is_frozen_at_last_published(cache_data, tmp_path):
    pub = make_publisher(cache_data, tmp_path)
    first = pub.tick(syd("2026-12-15", "07:01"))["CBA.AX"].oracle_price
    (tmp_path / "halted.json").write_text(json.dumps(["CBA.AX"]), encoding="utf-8")
    out = pub.tick(syd("2026-12-15", "09:50"))
    assert out["CBA.AX"].state.value == "halted" and out["CBA.AX"].oracle_price == first
    assert out["BHP.AX"].state.value == "pre_open"


@needs_cache
def test_replay_writes_a_night_of_history(cache_data, tmp_path):
    from oracle.service import replay

    replay(cache_data.copy(), date(2026, 12, 14), date(2026, 12, 15), out_dir=tmp_path, step_minutes=60,
           tickers=["BHP.AX"])
    recs = []
    for f in sorted((tmp_path / "history").glob("*.jsonl")):
        recs += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
    sources = {r["oracle_source"] for r in recs}
    assert {"model", "asx_open_print", "hold_auction"} <= sources
    assert {r["mark"] for r in recs if r["mark"]} == {"22:00", "07:00", "08:00", "09:50", "09:59"}
    assert all(r["replay"] for r in recs)
    times = [pd.Timestamp(r["now"]) for r in recs]
    assert times == sorted(times)


@needs_cache
def test_http_endpoint_serves_latest(cache_data, tmp_path):
    from oracle.service import start_http_server

    pub = make_publisher(cache_data, tmp_path)
    pub.tick(syd("2026-12-15", "08:01"))
    server = start_http_server(tmp_path, host="127.0.0.1", port=0)
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/latest", timeout=5) as r:
            body = json.loads(r.read())
        assert len(body["prices"]) == 2
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            assert "feed" in json.loads(r.read())
    finally:
        server.shutdown()


class FakeXyz:
    def __init__(self, mids=None, fail=False):
        self._mids, self.fail = mids or {}, fail

    def hourly(self, coin, now):
        raise ConnectionError("hl hiccup")

    def mids(self):
        if self.fail:
            raise ConnectionError("hl hiccup")
        return self._mids


@needs_cache
def test_weekend_tick_uses_live_xyz_mids_and_xyz_failures_do_not_degrade_the_feed(cache_data, tmp_path):
    from config.universe import RIDGE_ALPHAS
    from oracle.service import Publisher

    now = syd("2026-11-29", "20:00")                       # Sunday evening
    base = cache_data.copy()
    sp = base.xyz.get("xyz:SP500")
    if sp is None:
        pytest.skip("needs the cached xyz hourly bars")
    last = float(sp[sp["close_time"] < now]["close"].iloc[-1])

    def run(xyz, sub):
        pub = Publisher(base.copy(), out_dir=tmp_path / sub, tickers=["BHP.AX"], alphas=RIDGE_ALPHAS,
                        fetcher=FakeFetcher(fail=True), cache_dir=tmp_path / "cache", xyz_source=xyz)
        pub.tick(now)                                      # mids stamped `now` are seen from the next tick
        fp = pub.tick(now + pd.Timedelta(seconds=5))["BHP.AX"]
        return pub, fp

    pub0, flat = run(FakeXyz({"xyz:SP500": str(last)}), "a")
    pub1, up = run(FakeXyz({"xyz:SP500": str(last * 1.02)}), "b")
    assert up.fair_price > flat.fair_price                 # a 2% weekend rally lifts the fair price
    assert up.drivers_asof["xyz:SP500"] == now
    pub2, _ = run(FakeXyz(fail=True), "c")
    latest = json.loads((tmp_path / "c" / "latest.json").read_text(encoding="utf-8"))
    assert latest["xyz_drivers"]["error"].startswith("mids")
    assert not any(f.get("kind") == "xyz" for f in latest["feed"]["failures"].values())
