"""Daytime nowcast features use nothing after the target instant, and nothing of the stock
after t - delay (bars are keyed by close time)."""
import numpy as np
import pandas as pd

from fairvalue.nowcast import features_at, level_asof


def _bars(start, n, f):
    idx = pd.date_range(start, periods=n, freq="5min", tz="UTC")
    return pd.Series([f(i) for i in range(n)], index=idx, dtype=float)


def test_level_asof_takes_the_bar_closing_at_or_before():
    s = _bars("2026-12-15T00:05Z", 4, lambda i: 10 + i)       # closes 00:05 .. 00:20
    got = level_asof(s, pd.DatetimeIndex(["2026-12-15T00:04Z", "2026-12-15T00:05Z", "2026-12-15T00:09Z"]))
    assert np.isnan(got[0]) and list(got[1:]) == [10, 10]


def test_features_ignore_data_after_their_cutoffs():
    t = pd.Timestamp("2026-12-15T02:00Z")
    stock = _bars("2026-12-15T00:05Z", 40, lambda i: 100 + i)
    es = _bars("2026-12-15T00:05Z", 40, lambda i: 5000 + i)
    aud = _bars("2026-12-15T00:05Z", 40, lambda i: 0.65 + i / 1000)
    drivers = lambda e, a: {"es": (e, 10), "aud": (a, 0)}
    base = features_at(stock, drivers(es, aud), [t])
    # change the stock after t - 20 min (but not at t) and ES after t - 10 min: features unchanged
    s2, e2 = stock.copy(), es.copy()
    s2[(s2.index > t - pd.Timedelta(minutes=20)) & (s2.index < t)] *= 1.5
    e2[e2.index > t - pd.Timedelta(minutes=10)] *= 1.5
    s2[s2.index > t] *= 2
    a2 = aud.copy()
    a2[a2.index > t] *= 2
    got = features_at(s2, drivers(e2, a2), [t])
    for c in ("es", "aud", "mom", "delayed"):
        assert got[c].iloc[0] == base[c].iloc[0], c
    assert got["y"].iloc[0] == base["y"].iloc[0]    # y uses S(t) and S(t-20) only


def test_hyperliquid_candles_keyed_by_close_time_and_cached(tmp_path, monkeypatch):
    import ingest.hyperliquid as hl

    monkeypatch.setattr(hl, "DATA_DIR", tmp_path)
    t0 = int(pd.Timestamp("2026-12-15T00:00Z").timestamp() * 1000)
    candles = [{"t": t0 + i * 300_000, "T": t0 + i * 300_000 + 299_999, "c": str(100 + i)} for i in range(3)]
    s = hl.fetch_5m("xyz:SP500", now=pd.Timestamp("2026-12-15T00:12Z"), post=lambda p: candles)
    assert list(s.index) == list(pd.to_datetime(["2026-12-15T00:05Z", "2026-12-15T00:10Z"], utc=True))  # open candle dropped
    again = hl.fetch_5m("xyz:SP500", offline=True)
    assert again.equals(s)


def test_live_nowcaster_fits_and_carries_the_delayed_price_forward():
    """Synthetic market: the stock moves 1:1 with the Nikkei. The fit learns it, and the
    live prediction carries the 20-minute-old price forward by the Nikkei's move since then."""
    from datetime import date

    from oracle.nowcast import Nowcaster
    from session.state import session_times

    rng = np.random.default_rng(0)
    idx = pd.date_range("2026-12-01T00:00Z", "2026-12-16T08:00Z", freq="5min")
    jp = pd.Series(np.exp(np.cumsum(rng.normal(0, 0.001, len(idx)))) * 50000, index=idx)
    stock = pd.Series(jp.to_numpy() / 1000 * np.exp(rng.normal(0, 0.0001, len(idx))), index=idx)
    flat = pd.Series(1.0, index=idx)
    drivers = {"jp": ("hl", "x", 0), "aud": ("yahoo", "y", 0)}
    nc = Nowcaster(drivers)
    assert nc.fit(date(2026, 12, 15), {"BHP.AX": stock}, {"jp": jp, "aud": flat}) == 1
    now = session_times(date(2026, 12, 15), "BHP.AX").continuous_start + pd.Timedelta(hours=2)
    as_of = now - pd.Timedelta(minutes=20)
    nc.live = {}                                                      # fit seeds samples; clear them
    assert nc.predict("BHP.AX", now, as_of, 50.0) is None            # no live driver samples
    nc.observe_drivers({"jp": pd.Series([50000.0, 51000.0], index=pd.DatetimeIndex([as_of - pd.Timedelta(minutes=1), now])),
                        "aud": pd.Series([1.0, 1.0], index=pd.DatetimeIndex([as_of - pd.Timedelta(minutes=1), now]))})
    p, lo, hi = nc.predict("BHP.AX", now, as_of, 50.0)
    assert abs(p / 50.0 - 1.02) < 0.002 and lo < p < hi                # +2% Nikkei -> about +2%


def test_engine_uses_the_nowcast_in_the_day_session_only():
    from datetime import date

    from oracle.engine import FairPriceEngine
    from oracle.marketdata import MarketData, Quote
    from session.state import session_times

    class Fixed:
        def predict(self, tk, now, as_of, price):
            return price * 1.01, price * 1.005, price * 1.015

    bars = pd.DataFrame({"open": [10.0], "close": [10.0]}, index=pd.Index([date(2026, 12, 14)], name="session_date"))
    eng = FairPriceEngine(MarketData({"BHP.AX": bars}, {}), ["BHP.AX"], (1.0,), "single")
    now = session_times(date(2026, 12, 15), "BHP.AX", "single").continuous_start + pd.Timedelta(hours=1)
    eng.quotes["BHP.AX"] = Quote(10.0, 10.0, date(2026, 12, 15), now - pd.Timedelta(minutes=20), now)
    assert eng.compute_one("BHP.AX", now).oracle_source == "asx_delayed"
    eng.nowcaster = Fixed()
    fp = eng.compute_one("BHP.AX", now)
    assert fp.oracle_source == "asx_nowcast" and abs(fp.oracle_price - 10.1) < 1e-9 and fp.delayed_price == 10.0
    assert fp.band_lo < fp.oracle_price < fp.band_hi


def test_engine_holds_the_last_nowcast_while_the_models_are_fitted():
    """After a restart the models are refitted in the background. Until then the oracle holds the
    last nowcast it published (if recent), not the raw 20-minute-late price."""
    from datetime import date

    from oracle.engine import FairPriceEngine
    from oracle.marketdata import MarketData, Quote
    from session.state import session_times

    class Fitting:
        fitted_for = None

        def predict(self, tk, now, as_of, price):
            return None

    day = date(2026, 12, 15)
    bars = pd.DataFrame({"open": [10.0], "close": [10.0]}, index=pd.Index([date(2026, 12, 14)], name="session_date"))
    eng = FairPriceEngine(MarketData({"BHP.AX": bars}, {}), ["BHP.AX"], (1.0,), "single")
    now = session_times(day, "BHP.AX", "single").continuous_start + pd.Timedelta(hours=1)
    eng.quotes["BHP.AX"] = Quote(10.2, 10.0, day, now - pd.Timedelta(minutes=20), now)
    eng.nowcaster = Fitting()
    eng.nowcast_hold = {"BHP.AX": (10.1, now - pd.Timedelta(minutes=2))}
    fp = eng.compute_one("BHP.AX", now)
    assert fp.oracle_source == "hold_nowcast_fitting" and fp.oracle_price == 10.1 and fp.delayed_price == 10.2
    eng.nowcast_hold = {"BHP.AX": (10.1, now - pd.Timedelta(hours=2))}          # too old: the delayed price
    assert eng.compute_one("BHP.AX", now).oracle_source == "asx_delayed"
    eng.nowcast_hold = {"BHP.AX": (10.1, now)}
    eng.nowcaster.fitted_for = day                                               # fitted, no model for it
    assert eng.compute_one("BHP.AX", now).oracle_source == "asx_delayed"
    del eng.quotes["BHP.AX"]                                                     # delayed price not fetched yet
    fp = eng.compute_one("BHP.AX", now)
    assert fp.oracle_source == "hold_nowcast_fitting" and fp.oracle_price == 10.1


def test_previous_nowcasts_read_from_the_last_publish(tmp_path):
    import json

    from oracle.service import previous_nowcasts

    p = tmp_path / "latest.json"
    assert previous_nowcasts(p) == {}
    p.write_text(json.dumps({"generated_at": "2026-12-15T01:00:00+00:00", "prices": [
        {"ticker": "BHP.AX", "oracle_source": "asx_nowcast", "oracle_price": 45.1},
        {"ticker": "CBA.AX", "oracle_source": "asx_delayed", "oracle_price": 160.0}]}), encoding="utf-8")
    assert previous_nowcasts(p) == {"BHP.AX": (45.1, pd.Timestamp("2026-12-15T01:00:00Z"))}
    p.write_bytes(b"\0" * 20)
    assert previous_nowcasts(p) == {}
