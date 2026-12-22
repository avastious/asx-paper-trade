"""Live chart page (engine/static/chart.html): the market service serves the page, samples fair/band/mid/mark into a
series (and to disk, reloaded on restart), and the demo noise trader prints spot and perp
trades. No network."""
import json

import numpy as np
import pandas as pd

from engine.reference import Z80
from engine.service import HtmlPage, MarketService

NOW = pd.Timestamp("2026-12-15T00:00:00Z")   # continuous


def _oracle(path, t, prices):
    recs = [{"ticker": tk, "now": t.isoformat(), "state": "continuous", "oracle_source": "asx_delayed",
             "oracle_price": p, "fair_price": p, "band_lo": p * np.exp(-Z80 * 0.004),
             "band_hi": p * np.exp(Z80 * 0.004)} for tk, p in prices.items()]
    path.write_text(json.dumps({"generated_at": t.isoformat(), "prices": recs}), encoding="utf-8")


def test_chart_page_series_and_demo_trades(tmp_path):
    oracle = tmp_path / "latest.json"
    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"],
                      day_sigma=lambda tk, d: 0.004, chart_store=tmp_path / "chart", demo_flow=True)
    s.demo.rate_scale = 200.0                       # plenty of orders in a few ticks
    for k in range(12):
        t = NOW + pd.Timedelta(seconds=5 * k)
        _oracle(oracle, t, {"BHP.AX": 45.0, "CBA.AX": 167.5})
        s.tick(t)
    code, page = s.handle("GET", "/chart", now=t)
    assert code == 200 and isinstance(page, HtmlPage) and "<canvas" in page
    code, tks = s.handle("GET", "/chart/tickers", now=t)
    assert [x["ticker"] for x in tks] == ["BHP.AX", "CBA.AX", "^AXJO"]   # + the ASX 200 perp (perps only)
    code, ser = s.handle("GET", "/chart/series?ticker=BHP.AX", now=t)
    assert code == 200 and len(ser) == 12
    last = ser[-1]
    assert last["fair"] == 45.0 and last["lo"] < 45.0 < last["hi"]
    assert last["mid"] is not None and last["mark"] is not None and last["state"] == "continuous"
    code, ser2 = s.handle("GET", f"/chart/series?ticker=BHP.AX&since={ser[-3]['t']}", now=t)
    assert len(ser2) == 2
    code, trades = s.handle("GET", "/chart/trades?ticker=BHP.AX", now=t)
    kinds = {x["kind"] for x in trades}
    assert kinds == {"spot", "perp"} and all(x["demo"] for x in trades)
    top_spot = max(x["id"] for x in trades if x["kind"] == "spot")
    code, newer = s.handle("GET", f"/chart/trades?ticker=BHP.AX&since_spot={top_spot}&since_perp=999999999", now=t)
    assert newer == []
    assert s.handle("GET", "/chart/series?ticker=XXX.AX", now=t)[0] == 404
    # samples persist and reload (the recorder keeps the last 24 h by wall clock)
    from engine.chartfeed import ChartRecorder

    s.chart.series.clear()
    rec = ChartRecorder(tmp_path / "chart", keep_hours=24 * 3650)
    assert len(rec.get("BHP.AX")) == 12


def test_demo_flow_rests_limits_and_cancels_them_after_the_ttl(tmp_path):
    from config.market import DEMO_LIMIT_TTL_SECONDS
    oracle = tmp_path / "latest.json"
    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"],
                      day_sigma=lambda tk, d: 0.004, demo_flow=True)
    s.demo.rate_scale = 50.0
    for k in range(6):
        t = NOW + pd.Timedelta(seconds=5 * k)
        _oracle(oracle, t, {"BHP.AX": 45.0, "CBA.AX": 167.5})
        s.tick(t)
    resting = list(s.demo.resting)
    assert resting, "some demo limit orders should rest"
    for _, x, acct, oid in resting:
        o = x.open_orders.get(oid)
        if o is not None:
            fair = 45.0 if o.ticker == "BHP.AX" else 167.5
            assert (o.side == "buy") == (o.price <= fair)      # passive: bids at or below fair, asks above
    s.demo.rate_scale = 0.0
    later = t + pd.Timedelta(seconds=DEMO_LIMIT_TTL_SECONDS + 5)
    _oracle(oracle, later, {"BHP.AX": 45.0, "CBA.AX": 167.5})
    s.tick(later)
    assert not s.demo.resting
    assert all(oid not in x.open_orders for _, x, _a, oid in resting)
