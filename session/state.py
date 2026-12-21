"""Live ASX calendar and session state machine (Phase 1).

The state is a pure function of the UTC instant, the ticker (its opening group
when the open is staggered), the open schedule and the manual halt flags. Wall
clock times come from config/live.py and are converted through zoneinfo, so the
different DST dates of Sydney and New York come from the tz database.

States and what the oracle does in each (oracle/engine.py):
  CONTINUOUS       ~10:00-16:00  live (delayed) ASX price
  CLOSING_AUCTION  16:00-16:11   hold the last price; the official close anchors at 16:10
  OVERNIGHT        16:11-07:00   model fair price
  PRE_OPEN         07:00-09:59   model fair price
  OPENING_AUCTION  09:59-10:00   hold the fair price from the auction start until the open print
  WEEKEND_HOLIDAY  whole non-trading days: model fair price (stops moving when US markets close)
  HALTED           manual flag: frozen
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd

from config.live import (
    ANCHOR_TIME, ASX_EARLY_CLOSE_DAYS, ASX_HOLIDAYS, CALENDAR_VALID_FROM, CALENDAR_VALID_TO,
    CLOSE_AUCTION_END, CLOSE_AUCTION_START, EARLY_ANCHOR_TIME, EARLY_CLOSE_AUCTION_END,
    EARLY_CLOSE_AUCTION_START, INDEX_OPEN_GROUP_LETTER, LIVE_MARKS, OPEN_SCHEDULE, OPEN_SCHEDULES,
    PRE_OPEN_START, SYDNEY_TZ,
)

SYDNEY = ZoneInfo(SYDNEY_TZ)


class SessionState(StrEnum):
    CONTINUOUS = "continuous"
    CLOSING_AUCTION = "closing_auction"
    OVERNIGHT = "overnight"
    PRE_OPEN = "pre_open"
    OPENING_AUCTION = "opening_auction"
    WEEKEND_HOLIDAY = "weekend_holiday"
    HALTED = "halted"


# --- calendar ---------------------------------------------------------------

def _check_range(day: date) -> None:
    if not (CALENDAR_VALID_FROM <= day <= CALENDAR_VALID_TO):
        raise ValueError(
            f"{day} is outside the configured ASX calendar ({CALENDAR_VALID_FROM} to {CALENDAR_VALID_TO}); "
            "extend ASX_HOLIDAYS in config/live.py"
        )


def is_trading_day(day: date) -> bool:
    _check_range(day)
    return day.weekday() < 5 and day not in ASX_HOLIDAYS


def is_early_close(day: date) -> bool:
    return day in ASX_EARLY_CLOSE_DAYS


def next_trading_day(day: date) -> date:
    """First trading day strictly after `day`."""
    d = day + timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def prev_trading_day(day: date) -> date:
    """Last trading day strictly before `day`."""
    d = day - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def trading_days(start: date, end: date) -> list[date]:
    """Trading days in [start, end]."""
    out, d = [], start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


# --- instants ---------------------------------------------------------------

def to_utc(ts) -> pd.Timestamp:
    """A tz-aware instant as a UTC Timestamp. Naive input is refused."""
    ts = pd.Timestamp(ts)
    if ts.tzinfo is None:
        raise ValueError("naive datetimes are not allowed; pass a tz-aware UTC instant")
    return ts.tz_convert("UTC")


def sydney_instant(day: date, at: time) -> pd.Timestamp:
    """UTC instant of Sydney wall-clock `at` on `day` (zoneinfo)."""
    return pd.Timestamp(datetime.combine(day, at, tzinfo=SYDNEY)).tz_convert("UTC")


def sydney_date(ts) -> date:
    return to_utc(ts).tz_convert(SYDNEY).date()


def open_group(ticker: str, schedule: str = OPEN_SCHEDULE) -> str:
    """Opening group of `ticker` under `schedule` (by first letter of the ASX code)."""
    groups = OPEN_SCHEDULES[schedule]
    code = ticker.split(".")[0]
    letter = INDEX_OPEN_GROUP_LETTER if code.startswith("^") else code[0].upper()
    if letter.isdigit():          # ASX's first group is 0-9 and A-B
        letter = "A"
    for name in groups:
        lo, hi = name.split("-")
        if lo <= letter <= hi:
            return name
    raise KeyError(f"no opening group for {ticker} in schedule {schedule!r}")


@dataclass(frozen=True)
class SessionTimes:
    """UTC instants of one ticker's ASX session on `day`."""

    day: date
    pre_open_start: pd.Timestamp
    auction_start: pd.Timestamp
    continuous_start: pd.Timestamp
    close_auction_start: pd.Timestamp
    anchor: pd.Timestamp
    close_auction_end: pd.Timestamp


@lru_cache(maxsize=4096)
def session_times(day: date, ticker: str = "", schedule: str = OPEN_SCHEDULE) -> SessionTimes:
    auction, cont = OPEN_SCHEDULES[schedule][open_group(ticker or "A", schedule)]
    early = is_early_close(day)
    return SessionTimes(
        day=day,
        pre_open_start=sydney_instant(day, PRE_OPEN_START),
        auction_start=sydney_instant(day, auction),
        continuous_start=sydney_instant(day, cont),
        close_auction_start=sydney_instant(day, EARLY_CLOSE_AUCTION_START if early else CLOSE_AUCTION_START),
        anchor=sydney_instant(day, EARLY_ANCHOR_TIME if early else ANCHOR_TIME),
        close_auction_end=sydney_instant(day, EARLY_CLOSE_AUCTION_END if early else CLOSE_AUCTION_END),
    )


def session_state(now, ticker: str = "", schedule: str = OPEN_SCHEDULE, halted=frozenset()) -> SessionState:
    """Session state of `ticker` at UTC instant `now`."""
    now = to_utc(now)
    if ticker and ticker in halted:
        return SessionState.HALTED
    day = sydney_date(now)
    if not is_trading_day(day):
        return SessionState.WEEKEND_HOLIDAY
    t = session_times(day, ticker, schedule)
    if now < t.pre_open_start:
        return SessionState.OVERNIGHT
    if now < t.auction_start:
        return SessionState.PRE_OPEN
    if now < t.continuous_start:
        return SessionState.OPENING_AUCTION
    if now < t.close_auction_start:
        return SessionState.CONTINUOUS
    if now < t.close_auction_end:
        return SessionState.CLOSING_AUCTION
    return SessionState.OVERNIGHT


def target_session(now, ticker: str = "", schedule: str = OPEN_SCHEDULE) -> date:
    """The ASX session whose open the overnight model is predicting at `now`:
    the first trading day whose continuous trading has not started yet."""
    now = to_utc(now)
    day = sydney_date(now)
    if is_trading_day(day) and now < session_times(day, ticker, schedule).continuous_start:
        return day
    return next_trading_day(day)


def live_mark_instants(target_day: date, prev_day: date) -> dict[str, pd.Timestamp]:
    """UTC instants of the live marks for the open on `target_day` (config LIVE_MARKS order)."""
    out = {}
    for label, (at, which) in LIVE_MARKS.items():
        out[label] = sydney_instant(prev_day if which == "prev_evening" else target_day, at)
    return out
