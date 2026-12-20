"""Hourly bar close-time handling and driver features (written before fairvalue/features.py).

Yahoo labels hourly bars by START time; a bar may be used at instant t only if
start + 1h <= t.
"""
import math

import numpy as np
import pandas as pd
import pytest

from fairvalue.features import driver_log_return, in_aud_terms, level_at, with_close_times


def utc(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz="UTC")


@pytest.fixture
def bars():
    # Bars starting 03:00Z .. 12:00Z on 1 Apr 2026, close = 100 + start hour.
    starts = pd.date_range("2026-04-01 03:00", "2026-04-01 12:00", freq="1h", tz="UTC")
    df = pd.DataFrame({"close": [100.0 + ts.hour for ts in starts]}, index=starts)
    return with_close_times(df)


def test_close_time_is_start_plus_one_hour(bars):
    assert bars["close_time"].iloc[0] == utc("2026-04-01 04:00")
    assert (bars["close_time"] - bars.index == pd.Timedelta(hours=1)).all()


def test_with_close_times_rejects_non_utc():
    idx = pd.date_range("2026-04-01", periods=3, freq="1h", tz="America/New_York")
    with pytest.raises(ValueError):
        with_close_times(pd.DataFrame({"close": [1.0, 2.0, 3.0]}, index=idx))


def test_level_at_anchor_uses_last_bar_closed_by_then(bars):
    # Anchor 05:10Z: the bar starting 04:00 closed at 05:00 -> usable; the 05:00 bar closes 06:00 -> not.
    assert level_at(bars, pd.DatetimeIndex([utc("2026-04-01 05:10")]))[0] == 104.0


def test_bar_closing_exactly_at_snapshot_is_included(bars):
    assert level_at(bars, pd.DatetimeIndex([utc("2026-04-01 11:00")]))[0] == 110.0


def test_bar_ending_after_snapshot_is_excluded(bars):
    # At 10:59Z the bar starting 10:00 is still open (closes 11:00).
    assert level_at(bars, pd.DatetimeIndex([utc("2026-04-01 10:59")]))[0] == 109.0


def test_half_hour_bar_start_is_excluded_until_it_closes():
    # A US-equity style bar starting 13:30Z closes 14:30Z.
    starts = pd.DatetimeIndex([utc("2026-04-01 12:30"), utc("2026-04-01 13:30")])
    df = with_close_times(pd.DataFrame({"close": [50.0, 60.0]}, index=starts))
    assert level_at(df, pd.DatetimeIndex([utc("2026-04-01 14:00")]))[0] == 50.0
    assert level_at(df, pd.DatetimeIndex([utc("2026-04-01 14:30")]))[0] == 60.0


def test_level_before_any_bar_is_nan(bars):
    assert np.isnan(level_at(bars, pd.DatetimeIndex([utc("2026-04-01 03:59")]))[0])


def test_driver_log_return_anchor_to_snapshot(bars):
    anchors = pd.DatetimeIndex([utc("2026-04-01 05:10")])
    snaps = pd.DatetimeIndex([utc("2026-04-01 11:00")])
    assert driver_log_return(bars, anchors, snaps)[0] == pytest.approx(math.log(110.0 / 104.0))


def test_feature_is_zero_when_no_new_bar_since_anchor():
    # Last bar closes 05:00Z, then nothing until a bar that closes after the snapshot.
    starts = pd.DatetimeIndex([utc("2026-04-01 04:00"), utc("2026-04-01 20:00")])
    df = with_close_times(pd.DataFrame({"close": [104.0, 999.0]}, index=starts))
    out = driver_log_return(
        df, pd.DatetimeIndex([utc("2026-04-01 05:10")]), pd.DatetimeIndex([utc("2026-04-01 20:59")])
    )
    assert out[0] == 0.0


def test_feature_nan_when_no_bar_before_anchor(bars):
    out = driver_log_return(
        bars, pd.DatetimeIndex([utc("2026-04-01 03:30")]), pd.DatetimeIndex([utc("2026-04-01 11:00")])
    )
    assert np.isnan(out[0])


def test_us_listing_in_aud_terms():
    # USD price up 2% (log), AUD up 1% vs USD (log) -> AUD value up 1% (log).
    assert in_aud_terms(np.array([0.02]), np.array([0.01]))[0] == pytest.approx(0.01)
