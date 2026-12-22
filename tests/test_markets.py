"""Consumer markets page (workstream B): /api/markets, the pages at / and /markets, the
ASX 200 perp (^AXJO as XJO-PERP: perps only, 0.1-point steps, bots quote it), 24 h volume,
the last official close and the plain-words session text. Fake oracle; no network, no cache."""
import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from config.market import LIVE_BOTS
from engine.markets import LastClose, VolumeTracker, session_words
from engine.reference import Z80
from engine.service import HtmlPage, MarketService
from engine.ticks import is_on_tick, round_down, round_up, tick_size

IDX = "^AXJO"
NIGHT = pd.Timestamp("2026-12-15T10:00:00Z")      # Tue 21:00 Sydney: overnight, predicting Wed's open
DAY = pd.Timestamp("2026-12-16T02:00:00Z")        # Wed 13:00 Sydney: continuous
SAT = pd.Timestamp("2026-12-19T02:00:00Z")        # Saturday


def write_oracle(path, now, state, prices, close_session="2026-12-15"):
    recs = []
    for tk, (p, close) in prices.items():
        model = state not in ("continuous", "closing_auction")
        recs.append({"ticker": tk, "now": now.isoformat(), "state": state,
                     "oracle_source": "model" if model else "asx_nowcast", "oracle_price": p,
                     "fair_price": p if model else None,
                     "band_lo": p * np.exp(-Z80 * 0.004) if model else None,
                     "band_hi": p * np.exp(Z80 * 0.004) if model else None,
                     "anchor_close": close if model else None, "anchor_session": close_session if model else None,
                     "target_session": "2026-12-16" if model else None, "delayed_price": None if model else p})
    path.write_text(json.dumps({"generated_at": now.isoformat(), "prices": recs}), encoding="utf-8")


@pytest.fixture
def svc(tmp_path):
    oracle = tmp_path / "latest.json"
    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"], bots=LIVE_BOTS,
                      day_sigma=lambda tk, d: 0.004, previous_close=lambda tk, d: None)
    return s, oracle


def run(s, oracle, t0, state, prices, n=5, **kw):
    for k in range(n):
        t = t0 + pd.Timedelta(seconds=k)
        write_oracle(oracle, t, state, prices, **kw)
        s.tick(t)
    return t


PRICES = {IDX: (8890.0, 8900.0), "BHP.AX": (45.0, 45.5), "CBA.AX": (167.5, 167.0)}


def test_index_price_step_is_a_tenth_of_a_point():
    assert tick_size(8890.0, IDX) == pytest.approx(0.1)
    assert tick_size(8890.0) == pytest.approx(0.01)            # stocks keep the ASX equity table
    assert tick_size(1.5, "BHP.AX") == pytest.approx(0.005)
    assert is_on_tick(8890.1, IDX) and not is_on_tick(8890.15, IDX)
    assert round_down(8890.17, IDX) == 8_890_100 and round_up(8890.11, IDX) == 8_890_200
    assert round_down(0.01, IDX) == 100                        # below the first step: the smallest price


def test_xjo_is_a_perp_only_market_quoted_by_the_bots(svc):
    s, oracle = svc
    t = run(s, oracle, NIGHT, "overnight", PRICES)
    assert IDX in s.perps.books and IDX not in s.exchange.books
    code, b = s.handle("GET", f"/perp/book?ticker={IDX}&depth=50", now=t)
    assert code == 200 and b["bids"] and b["asks"]
    best_bid, best_ask = b["bids"][0][0], b["asks"][0][0]
    assert best_bid < 8890.0 < best_ask and (best_ask - best_bid) / 8890 < 10e-4   # under 10 bps wide
    for px, qty, _ in b["bids"] + b["asks"]:
        assert is_on_tick(px, IDX) and qty >= 1
    assert sum(q for _, q, _ in b["bids"]) * 889 > 1_000_000      # deep: over A$1m a side
    assert s.handle("GET", f"/book?ticker={IDX}", now=t)[0] == 404   # no spot book for an index
    # a user trades it like a stock perp: whole contracts, A$0.10 a point
    assert s.handle("POST", "/perp/accounts", {"id": "u1"}, now=t)[0] == 200
    code, r = s.handle("POST", "/perp/orders", {"account": "u1", "ticker": IDX, "side": "buy", "qty": 3,
                                                "type": "market", "leverage": 3}, now=t)
    assert code == 200 and r["ok"] and sum(x["qty"] for x in r["trades"]) == 3
    code, r = s.handle("POST", "/perp/orders", {"account": "u1", "ticker": IDX, "side": "buy", "qty": 1,
                                                "type": "limit", "price": 8880.05}, now=t)
    assert not r["ok"] and r["reason"] == "price_not_on_tick"
    code, c = s.handle("GET", f"/trade/candles?ticker={IDX}&interval=60", now=t)
    assert code == 200 and c["candles"]


def test_markets_api_overnight_then_day(svc):
    s, oracle = svc
    t = run(s, oracle, NIGHT, "overnight", PRICES)
    code, m = s.handle("GET", "/api/markets", now=t)
    assert code == 200 and m["paper_only"] and not m["market"]["open"]
    assert m["market"]["text"].startswith("Market closed, ASX opens tomorrow 10:00")
    rows = m["markets"]
    assert [r["ticker"] for r in rows] == [IDX, "BHP.AX", "CBA.AX"]       # ASX 200 first
    x = rows[0]
    assert (x["code"], x["name"], x["symbol"], x["kind"], x["unit"]) == ("XJO", "ASX 200", "XJO-PERP", "index", "contracts")
    assert x["tick"] == pytest.approx(0.1)
    assert x["indicated_open"] == pytest.approx(8890.0) and x["indicated_open_for"] == "2026-12-16"
    assert x["indicated_open_pct"] == pytest.approx((8890 / 8900 - 1) * 100)
    assert x["last_close"] == 8900.0 and x["last_close_session"] == "2026-12-15"
    assert x["change_pct"] == pytest.approx((x["price"] / 8900 - 1) * 100)
    assert x["price"] == pytest.approx(8890.0, rel=5e-4)                  # the perp mark, near the fair price
    assert (x["status"], x["status_label"]) == ("overnight", "Overnight")
    assert "Price from the overnight model" in x["status_text"]
    assert rows[1]["name"] == "BHP" and rows[2]["name"] == "Commonwealth Bank"
    assert x["volume_24h"] == pytest.approx(sum(tr.price * tr.qty / 10 for tr in s.perps.trades(IDX)))

    # next day, continuous: the oracle has no anchor close, the last one seen is kept
    s.save()
    day = {tk: (p * 1.01, None) for tk, (p, _) in PRICES.items()}
    t = run(s, oracle, DAY, "continuous", day)
    code, m = s.handle("GET", "/api/markets", now=t)
    x = m["markets"][0]
    assert m["market"]["open"] and m["market"]["text"] == "ASX open, closes in 3h 00m."
    assert x["indicated_open"] is None and x["last_close"] == 8900.0
    assert (x["status"], x["status_label"]) == ("live", "Live ASX")
    # the last close survives a restart (store/last_close.json)
    s2 = MarketService(store=s.store, oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"],
                       day_sigma=lambda tk, d: 0.004, previous_close=lambda tk, d: None)
    assert s2.last_close.get(IDX, date(2026, 12, 16)) == (date(2026, 12, 15), 8900.0)


def test_pages_served(svc):
    s, oracle = svc
    t = run(s, oracle, NIGHT, "overnight", PRICES, n=1)
    for path in ("/", "/markets"):
        code, page = s.handle("GET", path, now=t)
        assert code == 200 and isinstance(page, HtmlPage) and "/api/markets" in page and "Indicated open" in page
    code, page = s.handle("GET", "/trade", now=t)
    assert code == 200 and 'id="infoPop"' in page and "/api/markets" in page and 'href="/markets"' in page
    assert ">Back end<" not in page                      # back-end view only from the details popover


def test_pages_say_the_volume_and_trades_are_simulated(svc):
    s, _ = svc
    markets, trade = (str(s.handle("GET", p, now=NIGHT)[1]) for p in ("/markets", "/trade"))
    for page in (markets, trade):
        assert "24h simulated volume" in page and "our own bots" in page


def test_volume_tracker_window_and_reload(tmp_path):
    v = VolumeTracker()
    t0 = pd.Timestamp("2026-12-15T00:00:00Z")
    v.add("A", t0, 100.0)
    v.add("A", t0 + pd.Timedelta(hours=5), 50.0)
    v.add("B", t0 + pd.Timedelta(hours=5), 7.0)
    assert v.total("A", t0 + pd.Timedelta(hours=6)) == 150.0
    assert v.total("A", t0 + pd.Timedelta(hours=24, minutes=2)) == 50.0      # the first is out of the window
    d = tmp_path / "trades"
    d.mkdir()
    rows = [{"ticker": "A", "price": 10.0, "qty": 3, "ts": "2026-12-14T12:00:00+00:00"},   # 23:00 Sydney 14th
            {"ticker": "A", "price": 10.0, "qty": 1, "ts": "2026-12-15T01:00:00+00:00"},
            {"ticker": "A", "price": 10.0, "qty": 9, "ts": "2026-12-13T12:00:00+00:00"}]   # too old
    (d / "2026-12-14.jsonl").write_text(json.dumps(rows[0]) + "\n" + json.dumps(rows[2]) + "\n", encoding="utf-8")
    (d / "2026-12-15.jsonl").write_text(json.dumps(rows[1]) + "\n{half", encoding="utf-8")
    w = VolumeTracker()
    assert w.load(d, pd.Timestamp("2026-12-15T02:00:00Z")) == 2
    assert w.total("A", pd.Timestamp("2026-12-15T02:00:00Z")) == 40.0


def test_last_close_keeps_newest_and_falls_back(tmp_path):
    lc = LastClose(tmp_path / "lc.json", fallback=lambda tk, d: (date(2026, 12, 11), 1.0))
    lc.update({"ticker": "A", "anchor_close": 10.0, "anchor_session": "2026-12-15"})
    lc.update({"ticker": "A", "anchor_close": 9.0, "anchor_session": "2026-12-14"})     # older: ignored
    assert lc.get("A", date(2026, 12, 16)) == (date(2026, 12, 15), 10.0)
    assert lc.get("B", date(2026, 12, 16)) == (date(2026, 12, 11), 1.0)
    lc.save()
    assert LastClose(tmp_path / "lc.json").get("A", date(2026, 12, 16)) == (date(2026, 12, 15), 10.0)


def test_session_words_in_plain_english():
    w = session_words("weekend_holiday", SAT, "CBA.AX", "model")
    assert w["status_label"] == "Weekend" and "opens Mon 10:00" in w["status_text"]
    holiday = pd.Timestamp("2026-12-25T02:00:00Z")                       # Christmas, a Friday
    assert session_words("weekend_holiday", holiday, "CBA.AX")["status_label"] == "Holiday"
    pre = pd.Timestamp("2026-12-15T21:30:00Z")                           # Wed 08:30 Sydney
    w = session_words("pre_open", pre, "CBA.AX", "model")
    assert w["status_label"] == "Pre-open" and "opens in 1h 30m" in w["status_text"]
    assert session_words("halted", DAY, "CBA.AX")["status"] == "halted"
    assert session_words("continuous", DAY, "CBA.AX", "hold_awaiting_open_print")["status_label"] == "Opening"


@pytest.mark.parametrize("page", ["trade.html", "markets.html"])
def test_every_element_the_script_uses_exists(page):
    import re
    from engine.service import STATIC

    html = (STATIC / page).read_text(encoding="utf-8")
    ids = set(re.findall(r'id="([\w-]+)"', html))
    used = set(re.findall(r'\$\("#([\w-]+)', html))
    assert used and used <= ids, sorted(used - ids)
