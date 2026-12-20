"""Session state machine and live calendar (written before session/state.py).

Sydney DST 2026: ends Sun 5 Apr (AEDT UTC+11 -> AEST UTC+10), starts Sun 4 Oct.
New York DST 2026: starts Sun 8 Mar, ends Sun 1 Nov. So 8 Mar to 4 Apr and
4 Oct to 31 Oct are the mismatched weeks (AEDT with EDT).
Instants are built from Sydney / New York wall clocks through zoneinfo and then
checked against UTC literals worked out by hand.
"""
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from session.state import (
    SessionState,
    is_trading_day,
    live_mark_instants,
    next_trading_day,
    open_group,
    prev_trading_day,
    session_state,
    session_times,
    target_session,
    trading_days,
)

SYD = ZoneInfo("Australia/Sydney")
NY = ZoneInfo("America/New_York")


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


def utc(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz="UTC")


# --- calendar ---------------------------------------------------------------

def test_weekends_and_holidays_are_not_trading_days():
    assert not is_trading_day(date(2026, 12, 19))  # Saturday
    assert not is_trading_day(date(2026, 12, 20))  # Sunday
    assert is_trading_day(date(2026, 12, 21))
    for hol in [date(2026, 1, 26), date(2026, 4, 3), date(2026, 4, 6), date(2026, 6, 8),
                date(2026, 12, 25), date(2026, 12, 28), date(2025, 4, 25)]:
        assert not is_trading_day(hol), hol
    assert is_trading_day(date(2026, 10, 5))  # NSW Labour Day: ASX open
    assert is_trading_day(date(2026, 12, 24))  # early close, still a trading day


def test_next_and_prev_trading_day_skip_easter_2026():
    assert next_trading_day(date(2026, 4, 2)) == date(2026, 4, 7)
    assert prev_trading_day(date(2026, 4, 7)) == date(2026, 4, 2)
    assert next_trading_day(date(2026, 12, 24)) == date(2026, 12, 29)


def test_calendar_outside_validity_raises():
    with pytest.raises(ValueError):
        is_trading_day(date(2028, 1, 4))


CACHE = Path(__file__).resolve().parent.parent / "data" / "daily_IDX_AXJO.csv"


@pytest.mark.skipif(not CACHE.exists(), reason="needs the cached ^AXJO daily bars")
def test_calendar_matches_axjo_trading_days():
    from ingest.yahoo import fetch_daily

    bars = fetch_daily("^AXJO", "2y", offline=True).dropna(subset=["close"])
    cached = sorted(bars.index)
    assert trading_days(cached[0], cached[-1]) == cached


# --- instants and DST -----------------------------------------------------------

def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        session_state(pd.Timestamp("2026-06-01 01:00"))


def test_session_times_winter_and_summer_in_utc():
    win = session_times(date(2026, 6, 15), "CBA.AX")  # AEST, UTC+10
    assert win.pre_open_start == utc("2026-06-14 21:00")
    assert win.auction_start == utc("2026-06-14 23:59")
    assert win.continuous_start == utc("2026-06-15 00:00")
    assert win.close_auction_start == utc("2026-06-15 06:00")
    assert win.anchor == utc("2026-06-15 06:10")
    assert win.close_auction_end == utc("2026-06-15 06:11")
    summer = session_times(date(2026, 12, 15), "CBA.AX")  # AEDT, UTC+11
    assert summer.auction_start == utc("2026-12-14 22:59")
    assert summer.anchor == utc("2026-12-15 05:10")


def test_early_close_day():
    t = session_times(date(2026, 12, 24), "BHP.AX")
    assert t.close_auction_start == syd("2026-12-24", "14:00")
    assert t.anchor == syd("2026-12-24", "14:10")
    assert t.close_auction_end == syd("2026-12-24", "14:11")
    assert session_state(syd("2026-12-24", "13:59")) is SessionState.CONTINUOUS
    assert session_state(syd("2026-12-24", "14:05")) is SessionState.CLOSING_AUCTION
    assert session_state(syd("2026-12-24", "14:30")) is SessionState.OVERNIGHT
    assert session_state(syd("2026-12-23", "14:30")) is SessionState.CONTINUOUS


@pytest.mark.parametrize("day", ["2026-06-16", "2026-12-15", "2026-03-31", "2026-10-07"])
def test_state_through_a_trading_day(day):
    """Winter, summer and both mismatched-DST stretches."""
    cases = [
        ("00:30", SessionState.OVERNIGHT),
        ("06:59:59", SessionState.OVERNIGHT),
        ("07:00", SessionState.PRE_OPEN),
        ("09:58:59", SessionState.PRE_OPEN),
        ("09:59", SessionState.OPENING_AUCTION),
        ("09:59:59", SessionState.OPENING_AUCTION),
        ("10:00", SessionState.CONTINUOUS),
        ("15:59:59", SessionState.CONTINUOUS),
        ("16:00", SessionState.CLOSING_AUCTION),
        ("16:10:59", SessionState.CLOSING_AUCTION),
        ("16:11", SessionState.OVERNIGHT),
        ("23:59", SessionState.OVERNIGHT),
    ]
    for t, expected in cases:
        assert session_state(syd(day, t), "CBA.AX") is expected, (day, t)


def test_dst_transition_weekends():
    # Sydney DST ends Sun 5 Apr 2026, inside the Easter break (Fri 3 and Mon 6 are holidays).
    assert session_state(syd("2026-04-02", "16:30")) is SessionState.OVERNIGHT
    assert session_state(syd("2026-04-03", "10:30")) is SessionState.WEEKEND_HOLIDAY
    assert session_state(syd("2026-04-05", "02:30")) is SessionState.WEEKEND_HOLIDAY  # repeated hour
    assert session_state(syd("2026-04-06", "10:30")) is SessionState.WEEKEND_HOLIDAY
    assert session_state(syd("2026-04-07", "10:30")) is SessionState.CONTINUOUS
    # Same UTC hour, either side of the change: 23:30 UTC is 10:30 AEDT on Thu 2 Apr
    # but 09:30 AEST on Tue 7 Apr.
    assert session_state(utc("2026-04-01 23:30")) is SessionState.CONTINUOUS
    assert session_state(utc("2026-04-06 23:30")) is SessionState.PRE_OPEN
    # Sydney DST starts Sun 4 Oct 2026: Mon 5 Oct opens at 10:00 AEDT = 23:00 UTC Sun.
    assert session_state(utc("2026-10-04 22:59:30")) is SessionState.OPENING_AUCTION
    assert session_state(utc("2026-10-04 23:00")) is SessionState.CONTINUOUS
    # The previous Friday (AEST) opened at 00:00 UTC.
    assert session_state(utc("2026-10-01 23:30")) is SessionState.PRE_OPEN


def test_weekend_and_holiday_state():
    assert session_state(syd("2026-12-19", "12:00")) is SessionState.WEEKEND_HOLIDAY
    assert session_state(syd("2026-12-20", "23:00")) is SessionState.WEEKEND_HOLIDAY
    assert session_state(syd("2026-12-21", "03:00")) is SessionState.OVERNIGHT
    assert session_state(syd("2026-12-25", "11:00")) is SessionState.WEEKEND_HOLIDAY


def test_halted_overrides_everything():
    for t in ["03:00", "08:00", "11:00", "16:05"]:
        assert session_state(syd("2026-12-21", t), "BHP.AX", halted={"BHP.AX"}) is SessionState.HALTED
    assert session_state(syd("2026-12-21", "11:00"), "CBA.AX", halted={"BHP.AX"}) is SessionState.CONTINUOUS


# --- open schedules -----------------------------------------------------------

def test_open_groups():
    assert open_group("ANZ.AX", "staggered") == "A-B"
    assert open_group("BHP.AX", "staggered") == "A-B"
    assert open_group("CBA.AX", "staggered") == "C-F"
    assert open_group("GMG.AX", "staggered") == "G-M"
    assert open_group("NAB.AX", "staggered") == "N-R"
    assert open_group("WOW.AX", "staggered") == "S-Z"
    assert open_group("^AXJO", "staggered") == "S-Z"
    assert open_group("WOW.AX", "single") == "A-Z"


def test_single_schedule_opens_everyone_together():
    for tk in ["ANZ.AX", "CBA.AX", "WOW.AX"]:
        assert session_state(syd("2026-06-16", "09:59:30"), tk, schedule="single") is SessionState.OPENING_AUCTION
        assert session_state(syd("2026-06-16", "10:00:01"), tk, schedule="single") is SessionState.CONTINUOUS


def test_staggered_schedule():
    day = "2026-12-15"
    at = lambda t, tk: session_state(syd(day, t), tk, schedule="staggered")  # noqa: E731
    assert at("09:59:30", "BHP.AX") is SessionState.PRE_OPEN
    assert at("09:59:50", "BHP.AX") is SessionState.OPENING_AUCTION
    assert at("10:00:20", "BHP.AX") is SessionState.CONTINUOUS
    assert at("10:00:20", "CBA.AX") is SessionState.PRE_OPEN
    assert at("10:02:15", "CBA.AX") is SessionState.OPENING_AUCTION
    assert at("10:05:00", "WOW.AX") is SessionState.PRE_OPEN
    assert at("10:09:00", "WOW.AX") is SessionState.OPENING_AUCTION
    assert at("10:09:16", "WOW.AX") is SessionState.CONTINUOUS
    assert session_times(date(2026, 12, 15), "WOW.AX", "staggered").continuous_start == syd(day, "10:09:15")


# --- target session and live marks -----------------------------------------------------

def test_target_session():
    assert target_session(syd("2026-12-18", "16:30")) == date(2026, 12, 21)  # Fri evening -> Mon
    assert target_session(syd("2026-12-19", "12:00")) == date(2026, 12, 21)
    assert target_session(syd("2026-12-21", "08:00")) == date(2026, 12, 21)
    assert target_session(syd("2026-12-21", "09:59:30")) == date(2026, 12, 21)  # in the auction
    assert target_session(syd("2026-12-21", "10:30")) == date(2026, 12, 22)
    assert target_session(syd("2026-12-24", "15:00")) == date(2026, 12, 29)
    # Staggered: WOW still targets today at 10:05, BHP has opened.
    assert target_session(syd("2026-12-21", "10:05"), "WOW.AX", "staggered") == date(2026, 12, 21)
    assert target_session(syd("2026-12-21", "10:05"), "BHP.AX", "staggered") == date(2026, 12, 22)


@pytest.mark.parametrize(
    "target, prev, mark_0800_utc, ny_close_utc",
    [
        # AEDT with EST (southern summer): 16:00 New York = 08:00 Sydney = 21:00 UTC.
        ("2026-12-15", "2026-12-14", "2026-12-14 21:01", "2026-12-14 21:00"),
        # AEST with EDT (southern winter): 16:00 New York = 06:00 Sydney = 20:00 UTC.
        ("2026-06-16", "2026-06-15", "2026-06-15 22:01", "2026-06-15 20:00"),
        # AEDT with EDT (mismatched weeks): 16:00 New York = 07:00 Sydney.
        ("2026-03-31", "2026-03-30", "2026-03-30 21:01", "2026-03-30 20:00"),
    ],
)
def test_0801_mark_sees_new_york_close(target, prev, mark_0800_utc, ny_close_utc):
    marks = live_mark_instants(date.fromisoformat(target), date.fromisoformat(prev))
    assert marks["08:00"] == utc(mark_0800_utc)
    assert marks["08:00"] == syd(target, "08:01")
    ny_close = pd.Timestamp(datetime.combine(date.fromisoformat(prev), time(16), tzinfo=NY)).tz_convert("UTC")
    assert ny_close == utc(ny_close_utc)
    assert ny_close < marks["08:00"]  # strictly before: visible under the live rule


def test_live_marks_and_their_order():
    marks = live_mark_instants(date(2026, 12, 21), date(2026, 12, 18))  # Monday after a weekend
    assert list(marks) == ["22:00", "07:00", "08:00", "09:50", "09:59"]
    assert marks["22:00"] == syd("2026-12-18", "22:01")
    assert marks["07:00"] == syd("2026-12-21", "07:01")
    assert marks["09:50"] == syd("2026-12-21", "09:50")
    assert marks["09:59"] == syd("2026-12-21", "09:59")
    assert all(str(ts.tz) == "UTC" for ts in marks.values())
