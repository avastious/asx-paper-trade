"""Time zone tests for anchor and snapshot instants (written before session/calendar.py).

Sydney DST 2026: ends Sun 5 Apr (AEDT UTC+11 -> AEST UTC+10), starts Sun 4 Oct.
New York DST 2026: starts Sun 8 Mar, ends Sun 1 Nov.
"""
from datetime import date
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from session.calendar import anchor_instant, build_calendar, snapshot_instant

NY = ZoneInfo("America/New_York")


def utc(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz="UTC")


def test_instants_are_utc():
    ts = snapshot_instant("07:00", date(2026, 4, 2), date(2026, 4, 1))
    assert isinstance(ts, pd.Timestamp)
    assert str(ts.tz) == "UTC"
    assert str(anchor_instant(date(2026, 4, 1)).tz) == "UTC"


@pytest.mark.parametrize(
    "label, expected",
    [
        ("22:00", "2026-04-01 11:00"),  # evening of prev day (Wed 1 Apr, AEDT)
        ("07:00", "2026-04-01 20:00"),
        ("08:00", "2026-04-01 21:00"),
        ("09:50", "2026-04-01 22:50"),
        ("09:59", "2026-04-01 22:59"),
    ],
)
def test_snapshots_before_sydney_dst_ends(label, expected):
    assert snapshot_instant(label, date(2026, 4, 2), date(2026, 4, 1)) == utc(expected)


@pytest.mark.parametrize(
    "label, expected",
    [
        # Prev trading day Thu 2 Apr is still AEDT (UTC+11) ...
        ("22:00", "2026-04-02 11:00"),
        # ... but target Tue 7 Apr (after Easter) is AEST (UTC+10).
        ("07:00", "2026-04-06 21:00"),
        ("08:00", "2026-04-06 22:00"),
        ("09:50", "2026-04-06 23:50"),
        ("09:59", "2026-04-06 23:59"),
    ],
)
def test_snapshots_across_sydney_dst_end(label, expected):
    assert snapshot_instant(label, date(2026, 4, 7), date(2026, 4, 2)) == utc(expected)


@pytest.mark.parametrize(
    "label, expected",
    [
        # Prev trading day Fri 2 Oct is AEST (UTC+10) ...
        ("22:00", "2026-10-02 12:00"),
        # ... target Mon 5 Oct is AEDT (UTC+11).
        ("07:00", "2026-10-04 20:00"),
        ("09:59", "2026-10-04 22:59"),
    ],
)
def test_snapshots_across_sydney_dst_start(label, expected):
    assert snapshot_instant(label, date(2026, 10, 5), date(2026, 10, 2)) == utc(expected)


@pytest.mark.parametrize(
    "prev_day, expected",
    [
        (date(2026, 4, 1), "2026-04-01 05:10"),   # AEDT
        (date(2026, 4, 7), "2026-04-07 06:10"),   # AEST
        (date(2026, 10, 2), "2026-10-02 06:10"),  # AEST
        (date(2026, 10, 5), "2026-10-05 05:10"),  # AEDT
    ],
)
def test_anchor_is_1610_sydney(prev_day, expected):
    assert anchor_instant(prev_day) == utc(expected)


@pytest.mark.parametrize(
    "target, prev, ny_hour",
    [
        (date(2026, 2, 10), date(2026, 2, 9), 15),     # AEDT + EST: 16h apart
        (date(2026, 3, 20), date(2026, 3, 19), 16),    # AEDT + EDT (NY switched 8 Mar): 15h
        (date(2026, 6, 10), date(2026, 6, 9), 17),     # AEST + EDT: 14h
        (date(2026, 10, 27), date(2026, 10, 26), 16),  # AEDT + EDT: 15h
        (date(2026, 11, 3), date(2026, 11, 2), 15),    # AEDT + EST (NY switched 1 Nov): 16h
    ],
)
def test_sydney_new_york_gap_changes_with_both_dst_rules(target, prev, ny_hour):
    snap = snapshot_instant("07:00", target, prev)
    assert snap.tz_convert(NY).hour == ny_hour


def test_unknown_snapshot_label_raises():
    with pytest.raises(KeyError):
        snapshot_instant("10:30", date(2026, 4, 2), date(2026, 4, 1))


def test_build_calendar_flags():
    days = [date(2026, 4, d) for d in (1, 2, 7, 8, 9, 10, 13)]
    cal = build_calendar(days)
    assert list(cal.index) == days
    assert pd.isna(cal.loc[date(2026, 4, 1), "prev_date"])
    assert cal.loc[date(2026, 4, 7), "prev_date"] == date(2026, 4, 2)
    # Tue 7 Apr follows Good Friday and Easter Monday: post-holiday, not a Monday.
    assert bool(cal.loc[date(2026, 4, 7), "is_post_holiday"])
    assert not bool(cal.loc[date(2026, 4, 7), "is_monday"])
    # An ordinary Monday is a Monday but not post-holiday.
    assert bool(cal.loc[date(2026, 4, 13), "is_monday"])
    assert not bool(cal.loc[date(2026, 4, 13), "is_post_holiday"])
    assert cal.loc[date(2026, 4, 13), "prev_date"] == date(2026, 4, 10)
    assert not bool(cal.loc[date(2026, 4, 8), "is_post_holiday"])
