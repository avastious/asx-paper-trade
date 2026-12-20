"""Ingest converts every Yahoo timestamp to UTC (written before ingest/yahoo.py). No network."""
from datetime import date

import pandas as pd
import pytest

from ingest.yahoo import daily_bars_from_yahoo, hourly_bars_from_yahoo


def yahoo_frame(index):
    n = len(index)
    return pd.DataFrame(
        {
            "Open": [1.0] * n, "High": [1.0] * n, "Low": [1.0] * n, "Close": [1.0] * n,
            "Volume": [10] * n, "Dividends": [0.0] * n, "Stock Splits": [0.0] * n,
        },
        index=index,
    )


def test_hourly_new_york_bars_across_us_dst_start():
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2026-03-06 17:00"), pd.Timestamp("2026-03-09 09:00")]
    ).tz_localize("America/New_York")
    out = hourly_bars_from_yahoo(yahoo_frame(idx))
    assert list(out.index) == [
        pd.Timestamp("2026-03-06 22:00", tz="UTC"),  # EST, UTC-5
        pd.Timestamp("2026-03-09 13:00", tz="UTC"),  # EDT, UTC-4
    ]
    assert out["close_time"].iloc[1] == pd.Timestamp("2026-03-09 14:00", tz="UTC")


def test_hourly_london_fx_bars_across_uk_dst_start():
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2026-03-27 09:00"), pd.Timestamp("2026-03-30 09:00")]
    ).tz_localize("Europe/London")
    out = hourly_bars_from_yahoo(yahoo_frame(idx))
    assert out.index[0] == pd.Timestamp("2026-03-27 09:00", tz="UTC")  # GMT
    assert out.index[1] == pd.Timestamp("2026-03-30 08:00", tz="UTC")  # BST


def test_daily_sydney_bars_keep_sydney_session_date():
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2026-04-02"), pd.Timestamp("2026-04-07")]
    ).tz_localize("Australia/Sydney")
    out = daily_bars_from_yahoo(yahoo_frame(idx))
    assert list(out.index) == [date(2026, 4, 2), date(2026, 4, 7)]
    assert out["bar_start_utc"].iloc[0] == pd.Timestamp("2026-04-01 13:00", tz="UTC")  # AEDT
    assert out["bar_start_utc"].iloc[1] == pd.Timestamp("2026-04-06 14:00", tz="UTC")  # AEST
    assert {"open", "high", "low", "close", "volume", "dividends", "splits"} <= set(out.columns)


def test_naive_timestamps_rejected():
    idx = pd.DatetimeIndex([pd.Timestamp("2026-03-06 17:00")])
    with pytest.raises(ValueError):
        hourly_bars_from_yahoo(yahoo_frame(idx))
    with pytest.raises(ValueError):
        daily_bars_from_yahoo(yahoo_frame(idx))
