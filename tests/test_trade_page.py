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


def test_candles_ohlc_volume_and_fair():
    s = [{"t": 120.0, "mark": 10.0, "fair": 10.1}, {"t": 150.0, "mark": 11.0, "fair": None, "oracle": 10.9},
         {"t": 170.0, "mark": 9.5}, {"t": 185.0, "mark": 10.2, "fair": 10.2}, {"t": 190.0, "mark": None}]
    tr = [{"t": 130.0, "qty": 2, "price": 10.0}, {"t": 181.0, "qty": 1, "price": 10.2}, {"t": 5.0, "qty": 9, "price": 1.0}]
    out = candles(s, tr, 60)
    assert [c["time"] for c in out] == [120, 180]
    a, b = out
    assert (a["open"], a["high"], a["low"], a["close"]) == (10.0, 11.0, 9.5, 9.5)
    assert a["fair"] == 10.9 and a["volume"] == 20.0      # last fair-or-oracle in the candle
    assert b["volume"] == 10.2 and b["open"] == b["close"] == 10.2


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
