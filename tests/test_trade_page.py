"""Trader page (engine/static/trade.html at /trade): page, vendored chart library, mark candles
with perp volume, and a paper order placed the way the page places it. No network."""
import json

import numpy as np
import pandas as pd

from engine.chartfeed import candles
from engine.reference import Z80
from engine.service import HtmlPage, MarketService, StaticFile

NOW = pd.Timestamp("2026-12-15T00:00:00Z")   # continuous


def _oracle(path, t, prices):
    recs = [{"ticker": tk, "now": t.isoformat(), "state": "continuous", "oracle_source": "asx_nowcast",
             "oracle_price": p, "fair_price": p, "delayed_price": p - 0.1, "band_lo": p * np.exp(-Z80 * 0.004),
             "band_hi": p * np.exp(Z80 * 0.004)} for tk, p in prices.items()]
    path.write_text(json.dumps({"generated_at": t.isoformat(), "prices": recs}), encoding="utf-8")


def test_candles_from_trades_without_gaps():
    s = [{"t": 60.0, "mark": 9.8, "fair": 9.9}, {"t": 90.0, "mark": 9.9},
         {"t": 120.0, "mark": 10.0, "fair": 10.1}, {"t": 150.0, "mark": 11.0, "fair": None, "oracle": 10.9},
         {"t": 185.0, "mark": 10.2, "fair": 10.2}, {"t": 250.0, "mark": 12.0}, {"t": 260.0, "mark": 11.5}]
    tr = [{"t": 130.0, "qty": 2, "price": 10.0}, {"t": 131.0, "qty": 1, "price": 10.4},
          {"t": 140.0, "qty": 1, "price": 9.7}, {"t": 181.0, "qty": 1, "price": 10.2}]
    out = candles(s, tr, 60)
    tr.append({"t": 400.0, "qty": 1, "price": 11.6})
    out = candles(s, tr, 60)
    assert [c["time"] for c in out] == [60, 120, 180, 240, 360]
    pre, a, b, nomark, late = out
    assert (pre["open"], pre["high"], pre["low"], pre["close"]) == (9.8, 9.9, 9.8, 9.9)   # mark before any trade
    assert (a["open"], a["high"], a["low"], a["close"]) == (9.9, 10.4, 9.7, 9.7)       # opens at previous close
    assert a["fair"] == 10.9 and abs(a["volume"] - 40.1) < 1e-9
    assert (b["open"], b["close"], b["volume"]) == (9.7, 10.2, 10.2)
    assert (nomark["open"], nomark["high"], nomark["low"], nomark["close"]) == (10.2, 12.0, 10.2, 11.5)  # no trades: mark
    assert (late["open"], late["close"], late["volume"]) == (11.5, 11.6, 11.6)


def test_trade_page_candles_and_paper_order(tmp_path):
    oracle = tmp_path / "latest.json"
    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"],
                      day_sigma=lambda tk, d: 0.004, chart_store=tmp_path / "chart")
    for k in range(30):
        t = NOW + pd.Timedelta(seconds=5 * k)
        _oracle(oracle, t, {"BHP.AX": 45.0, "CBA.AX": 167.5})
        s.tick(t)
    code, page = s.handle("GET", "/trade", now=t)
    assert code == 200 and isinstance(page, HtmlPage) and "lightweight-charts.js" in page
    code, lib = s.handle("GET", "/static/vendor/lightweight-charts.js", now=t)
    assert code == 200 and isinstance(lib, StaticFile) and "javascript" in lib.content_type and "Apache" in lib
    assert s.handle("GET", "/static/vendor/../service.py", now=t)[0] == 404
    code, lic = s.handle("GET", "/static/vendor/LICENSE-lightweight-charts", now=t)
    assert code == 200 and "Apache License" in lic
    code, tks = s.handle("GET", "/chart/tickers", now=t)
    assert tks[0]["delayed_price"] == 44.9 and tks[0]["oracle_source"] == "asx_nowcast"

    # the page's flow: make an account, send a market order with leverage, read it back
    assert s.handle("POST", "/perp/accounts", {"id": "trader-x"}, now=t)[0] == 200
    code, r = s.handle("POST", "/perp/orders", {"account": "trader-x", "ticker": "BHP.AX", "side": "buy", "qty": 100,
                                                "type": "market", "leverage": 5, "margin_mode": "cross",
                                                "reduce_only": False}, now=t)
    assert code == 200 and r["ok"] and sum(x["qty"] for x in r["trades"]) == 100
    t2 = t + pd.Timedelta(seconds=5)
    _oracle(oracle, t2, {"BHP.AX": 45.0, "CBA.AX": 167.5})
    s.tick(t2)
    code, acct = s.handle("GET", "/perp/account?id=trader-x", now=t2)
    assert acct["positions"][0]["qty"] == 100 and acct["positions"][0]["leverage_setting"] == 5

    code, c = s.handle("GET", "/trade/candles?ticker=BHP.AX&interval=60", now=t2)
    assert code == 200 and c["interval"] == 60 and c["candles"]
    assert all(x["low"] <= x["open"] <= x["high"] and x["low"] <= x["close"] <= x["high"] for x in c["candles"])
    assert sum(x["volume"] for x in c["candles"]) > 0      # the order's fills
    assert c["candles"][-1]["fair"] == 45.0
    assert s.handle("GET", "/trade/candles?ticker=BHP.AX&interval=7", now=t2)[0] == 400
    assert s.handle("GET", "/trade/candles?ticker=XXX.AX", now=t2)[0] == 404
