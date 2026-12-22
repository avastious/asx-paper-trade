"""The extra US-listed drivers of the live open model, and its longer training window."""
import numpy as np
import pandas as pd
import pytest

from backtest.dataset import _driver_features
from config.universe import COMMON_DRIVERS, HOURLY_SESSION_CLOSE, LIVE_DRIVERS, LIVE_EXTRA_DRIVERS, LIVE_STOCKS, us_extras
from fairvalue.features import with_close_times
from fairvalue.live import extras_in, live_features
from fairvalue.model import ridge_fitter, rolling_predictions


def _bars(name, seed):
    """Hourly bars over two weeks: US-listed names in New York hours only, the rest around the clock."""
    if name in HOURLY_SESSION_CLOSE:
        days = pd.bdate_range("2026-12-07", "2026-12-18")
        idx = pd.DatetimeIndex([pd.Timestamp(f"{d.date()} {h:02d}:30", tz="America/New_York") for d in days
                                for h in range(9, 16)]).tz_convert("UTC")
    else:
        idx = pd.date_range("2026-12-06", "2026-12-20", freq="h", tz="UTC")
    close = 100 * np.exp(np.random.default_rng(seed).normal(0, 0.002, len(idx)).cumsum())
    return with_close_times(pd.DataFrame({"close": close}, index=idx), HOURLY_SESSION_CLOSE.get(name))


HOURLY = {n: _bars(n, i) for i, n in enumerate([*COMMON_DRIVERS, "BHP", "EWA", "XME", "GDX", "VALE"])}
ANCHOR = pd.Timestamp("2026-12-16 16:10", tz="Australia/Sydney").tz_convert("UTC")


def test_every_live_stock_has_its_extras_fetched_and_capped_at_the_new_york_close():
    for t in [*LIVE_STOCKS, "^AXJO"]:
        assert us_extras(t)[0] == "EWA" and len(us_extras(t)) >= 2, t      # the fund of Australia plus its sector
        assert set(us_extras(t)) <= set(LIVE_DRIVERS)
    assert all(d in HOURLY_SESSION_CLOSE for d in LIVE_EXTRA_DRIVERS)


def test_live_features_equal_the_backtest_features():
    at = pd.Timestamp("2026-12-17 08:01", tz="Australia/Sydney").tz_convert("UTC")
    extra = extras_in("BHP.AX", HOURLY)
    assert extra == ["EWA", "XME", "GDX", "VALE"]
    live, asof = live_features(HOURLY, ANCHOR, at, "BHP", extra=extra)
    back = _driver_features(HOURLY, pd.DatetimeIndex([ANCHOR]), pd.DatetimeIndex([at]), "BHP", extra)
    assert list(live) == list(back)
    for k, v in back.items():
        assert live[k] == pytest.approx(v[0])
    assert live["ret_EWA_aud"] != 0 and asof["EWA"] == pd.Timestamp("2026-12-16 16:00", tz="America/New_York")


def test_a_fund_price_after_the_snapshot_never_counts():
    at = pd.Timestamp("2026-12-17 07:01", tz="Australia/Sydney").tz_convert("UTC")
    later = {k: v.copy() for k, v in HOURLY.items()}
    for v in later.values():
        v.loc[v["close_time"] >= at, "close"] *= 5
    extra = extras_in("BHP.AX", HOURLY)
    assert live_features(later, ANCHOR, at, "BHP", extra=extra)[0] == live_features(HOURLY, ANCHOR, at, "BHP", extra=extra)[0]


def test_without_the_funds_the_original_features_are_used():
    hourly = {k: v for k, v in HOURLY.items() if k in COMMON_DRIVERS}
    assert extras_in("CBA.AX", hourly) == []
    assert len(live_features(hourly, ANCHOR, ANCHOR + pd.Timedelta(hours=9), None)[0]) == len(COMMON_DRIVERS)


def test_min_window_fits_on_short_history_but_only_earlier_days():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(60, 2))
    y = X @ [1.0, -2.0] + rng.normal(0, 0.01, 60)
    idx, ok = pd.RangeIndex(60), np.ones(60, dtype=bool)
    fit = ridge_fitter(0.01)
    p = rolling_predictions(X, y, ok, idx, fit, window=50, min_window=20)
    assert p["pred"].first_valid_index() == 20 and list(p["n_train"].dropna().astype(int).head(3)) == [20, 21, 22]
    assert p["n_train"].max() == 50
    assert rolling_predictions(X, y, ok, idx, fit, window=50)["pred"].first_valid_index() == 50     # the default is strict
    y2 = np.where(np.arange(60) < 40, y, 99.0)
    assert np.allclose(rolling_predictions(X, y2, ok, idx, fit, 50, min_window=20)["pred"][20:41], p["pred"][20:41])
