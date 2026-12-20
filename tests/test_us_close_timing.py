"""US-listing close timing (written before the fix in fairvalue/features.py and ingest/yahoo.py).

BHP and RMD trade on the NYSE, 09:30-16:00 America/New_York. Yahoo's hourly bars
start at 09:30, 10:30, ..., 15:30, so the last bar of the day lasts only 30
minutes and ends at the 16:00 close. Treating it as start + 1h (16:30) hid the
close from the 08:00 Sydney snapshot whenever Sydney is on AEDT and New York on
EST (16:30 EST = 08:30 AEDT).

Sydney and New York switch daylight saving on different dates, giving three regimes:
- AEDT + EST (Nov to early Mar): 16:00 New York = 08:00 Sydney exactly.
- AEDT + EDT (mid Mar to early Apr, and Oct): 16:00 New York = 07:00 Sydney.
- AEST + EDT (Apr to Oct): 16:00 New York = 06:00 Sydney.
(AEST + EST never happens.) A bar is visible at a snapshot when its close time is
at or before the snapshot instant, so in the first regime the close is visible to
08:00 with zero slack. No network.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import ingest.yahoo as yahoo
from config.universe import HOURLY_SESSION_CLOSE, US_LISTINGS
from fairvalue.features import level_at
from ingest.yahoo import hourly_bars_from_yahoo
from session.calendar import snapshot_instant

NEW_YORK = ZoneInfo("America/New_York")
SYDNEY = ZoneInfo("Australia/Sydney")
STARTS_NY = [time(9, 30), time(10, 30), time(11, 30), time(12, 30), time(13, 30), time(14, 30), time(15, 30)]

# (US session date in New York, next ASX trading day D, Sydney offset, New York offset)
REGIMES = [
    pytest.param(date(2026, 1, 14), date(2026, 1, 15), "AEDT", "EST", id="summer_AEDT_EST"),
    pytest.param(date(2026, 7, 15), date(2026, 7, 16), "AEST", "EDT", id="winter_AEST_EDT"),
    pytest.param(date(2026, 3, 18), date(2026, 3, 19), "AEDT", "EDT", id="march_mismatch"),
    pytest.param(date(2026, 10, 14), date(2026, 10, 15), "AEDT", "EDT", id="october_mismatch"),
    pytest.param(date(2026, 3, 9), date(2026, 3, 10), "AEDT", "EDT", id="first_US_EDT_day"),
    pytest.param(date(2026, 11, 2), date(2026, 11, 3), "AEDT", "EST", id="first_US_EST_day"),
]


def yahoo_us_session(ny_day: date) -> pd.DataFrame:
    """Yahoo-style hourly frame for one NYSE session, indexed by New York start times.

    Close = 100 + bar number, so the 15:30 bar (the 16:00 close) has close 106.
    """
    idx = pd.DatetimeIndex([pd.Timestamp(datetime.combine(ny_day, t, tzinfo=NEW_YORK)) for t in STARTS_NY])
    n = len(idx)
    closes = [100.0 + i for i in range(n)]
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes,
         "Volume": [10] * n, "Dividends": [0.0] * n, "Stock Splits": [0.0] * n},
        index=idx,
    )


def ny_close_utc(ny_day: date) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(ny_day, time(16, 0), tzinfo=NEW_YORK)).tz_convert("UTC")


def test_every_us_listing_has_the_nyse_session_close():
    for listing in US_LISTINGS.values():
        tz_name, close = HOURLY_SESSION_CLOSE[listing]
        assert ZoneInfo(tz_name) == NEW_YORK
        assert close == time(16, 0)


@pytest.mark.parametrize("ny_day, target, syd_abbr, ny_abbr", REGIMES)
def test_regime_fixture_is_what_it_claims(ny_day, target, syd_abbr, ny_abbr):
    assert datetime.combine(ny_day, time(16, 0), tzinfo=NEW_YORK).tzname() == ny_abbr
    assert datetime.combine(target, time(8, 0), tzinfo=SYDNEY).tzname() == syd_abbr


@pytest.mark.parametrize("ny_day, target, syd_abbr, ny_abbr", REGIMES)
def test_last_bar_closes_at_1600_new_york(ny_day, target, syd_abbr, ny_abbr):
    bars = hourly_bars_from_yahoo(yahoo_us_session(ny_day), HOURLY_SESSION_CLOSE["BHP"])
    assert bars["close_time"].iloc[-1] == ny_close_utc(ny_day)
    # Every full-hour bar still closes at start + 1h.
    full = bars.iloc[:-1]
    assert ((full["close_time"] - full.index) == pd.Timedelta(hours=1)).all()
    assert str(bars["close_time"].dt.tz) == "UTC"


@pytest.mark.parametrize("ny_day, target, syd_abbr, ny_abbr", REGIMES)
def test_1600_close_is_visible_to_0800_snapshot(ny_day, target, syd_abbr, ny_abbr):
    prev = ny_day  # the ASX trading day before D is the same calendar date as the NY session
    bars = hourly_bars_from_yahoo(yahoo_us_session(ny_day), HOURLY_SESSION_CLOSE["BHP"])
    snap_0800 = snapshot_instant("08:00", target, prev)
    close = ny_close_utc(ny_day)

    assert close <= snap_0800
    if (syd_abbr, ny_abbr) == ("AEDT", "EST"):
        assert close == snap_0800  # zero slack in the southern summer
    else:
        assert close < snap_0800
    assert level_at(bars, pd.DatetimeIndex([snap_0800]))[0] == 106.0  # the 16:00 close


@pytest.mark.parametrize("ny_day, target, syd_abbr, ny_abbr", REGIMES)
def test_close_not_visible_to_previous_evening_snapshot(ny_day, target, syd_abbr, ny_abbr):
    prev = ny_day
    bars = hourly_bars_from_yahoo(yahoo_us_session(ny_day), HOURLY_SESSION_CLOSE["BHP"])
    snap_2200 = snapshot_instant("22:00", target, prev)
    assert ny_close_utc(ny_day) > snap_2200
    # 22:00 Sydney is before (or right at) the NYSE open, so no bar of that session has closed.
    assert np.isnan(level_at(bars, pd.DatetimeIndex([snap_2200]))[0])


@pytest.mark.parametrize("ny_day, target, syd_abbr, ny_abbr", REGIMES)
def test_close_not_visible_one_minute_before_it_happens(ny_day, target, syd_abbr, ny_abbr):
    bars = hourly_bars_from_yahoo(yahoo_us_session(ny_day), HOURLY_SESSION_CLOSE["BHP"])
    just_before = ny_close_utc(ny_day) - pd.Timedelta(minutes=1)
    assert level_at(bars, pd.DatetimeIndex([just_before]))[0] == 105.0  # the 14:30 bar


def test_0700_snapshot_sees_close_only_when_ny_offset_allows():
    # Summer (AEDT+EST): 07:00 Sydney = 15:00 New York; the 14:30 bar is still open,
    # so the last closed bar is the 13:30 one.
    bars = hourly_bars_from_yahoo(yahoo_us_session(date(2026, 1, 14)), HOURLY_SESSION_CLOSE["BHP"])
    snap = snapshot_instant("07:00", date(2026, 1, 15), date(2026, 1, 14))
    assert level_at(bars, pd.DatetimeIndex([snap]))[0] == 104.0
    # Winter (AEST+EDT): 07:00 Sydney is an hour after the close -> sees it.
    bars = hourly_bars_from_yahoo(yahoo_us_session(date(2026, 7, 15)), HOURLY_SESSION_CLOSE["BHP"])
    snap = snapshot_instant("07:00", date(2026, 7, 16), date(2026, 7, 15))
    assert level_at(bars, pd.DatetimeIndex([snap]))[0] == 106.0


def test_session_close_does_not_shorten_futures_bars():
    # Without a session close (futures, FX) every bar still closes at start + 1h.
    raw = yahoo_us_session(date(2026, 1, 14))
    bars = hourly_bars_from_yahoo(raw)
    assert ((bars["close_time"] - bars.index) == pd.Timedelta(hours=1)).all()


def test_fetch_hourly_applies_session_close_to_us_listings(monkeypatch):
    raw = yahoo_us_session(date(2026, 1, 14))
    monkeypatch.setattr(yahoo, "_load_or_fetch", lambda *a, **k: raw)
    for listing in US_LISTINGS.values():
        assert yahoo.fetch_hourly(listing, "730d")["close_time"].iloc[-1] == ny_close_utc(date(2026, 1, 14))
    # A futures contract is not capped.
    assert yahoo.fetch_hourly("ES=F", "730d")["close_time"].iloc[-1] == ny_close_utc(date(2026, 1, 14)) + pd.Timedelta(minutes=30)
