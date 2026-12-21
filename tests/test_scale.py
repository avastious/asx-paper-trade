"""Phase 4 scale: with a wide universe the Phase 1 publisher spreads its per-ticker Yahoo
fetches over ticks (at most DAILY_FETCH_MAX_PER_TICK per tick), so one tick never blocks
for minutes and the market's 90 s staleness threshold keeps its headroom. No network."""
from datetime import date

import pandas as pd

from config.live import DAILY_FETCH_MAX_PER_TICK
from oracle.marketdata import MarketData
from oracle.service import Publisher

NOW = pd.Timestamp("2026-12-15T00:00:00Z")      # 11:00 Sydney, continuous


def test_daily_fetches_are_spread_over_ticks(tmp_path):
    assert DAILY_FETCH_MAX_PER_TICK == 5
    tickers = [f"T{i:02d}.AX" for i in range(60)]
    bars = pd.DataFrame({"open": [1.0], "close": [1.0]}, index=pd.Index([date(2026, 12, 14)], name="session_date"))
    data = MarketData({t: bars for t in tickers}, {})
    pub = Publisher(data, out_dir=tmp_path, tickers=tickers, fetcher=object(), drivers=[])
    calls = []
    pub.updater.update_daily = lambda tk, now: (calls.append((tk, now)) or (bars.iloc[:0], None))
    pub._last_driver_fetch = NOW                      # drivers are not the point here
    counts = []
    for k in range(16):                               # 5 s ticks
        n0 = len(calls)
        t = NOW + pd.Timedelta(seconds=5 * k)
        pub._last_driver_fetch = t
        pub._fetch(t)
        counts.append(len(calls) - n0)
    assert counts == [5] * 16                          # 60 stocks over 12 ticks (55 s); the next round at +60 s
    assert calls[60][1] == NOW + pd.Timedelta(minutes=1)
    assert sorted({tk for tk, _ in calls[:60]}) == tickers


def test_market_state_from_a_smaller_universe_takes_new_tickers(tmp_path):
    """Switching the live universe up (original15 -> asx200) keeps the saved state and adds
    books, bot limits and quotes for the new stocks."""
    import json

    import numpy as np

    from engine.reference import Z80
    from engine.service import MarketService

    oracle = tmp_path / "latest.json"
    now = pd.Timestamp("2026-12-15T12:00:00Z")

    def write(prices, t):
        recs = [{"ticker": tk, "now": t.isoformat(), "state": "overnight", "oracle_source": "model",
                 "oracle_price": p, "fair_price": p, "band_lo": p * np.exp(-Z80 * 0.006),
                 "band_hi": p * np.exp(Z80 * 0.006)} for tk, p in prices.items()]
        oracle.write_text(json.dumps({"generated_at": t.isoformat(), "prices": recs}), encoding="utf-8")

    prices = {"BHP.AX": 45.0, "CBA.AX": 167.5, "QBE.AX": 21.0}
    write(prices, now)
    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX"],
                      day_sigma=lambda tk, d: 0.003)
    s.tick(now)
    s.save()
    t2 = now + pd.Timedelta(seconds=30)
    s2 = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX", "CBA.AX", "QBE.AX"],
                       day_sigma=lambda tk, d: 0.003)
    s2.tick(t2)
    for x in (s2.exchange, s2.perps):
        assert x.depth("QBE.AX")["bids"] and x.depth("BHP.AX")["bids"]
    assert all("QBE.AX" in b.limits for b in s2.bots + s2.perp_bots)
