"""ASX trading calendar and the UTC instants used by the Phase 0 backtest.

Sydney wall-clock times are turned into UTC through zoneinfo, so daylight saving
in Sydney (and its different switch dates from New York) is handled by the tz
database, never by fixed offsets.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from config.universe import ANCHOR_TIME, SNAPSHOTS

SYDNEY = ZoneInfo("Australia/Sydney")


def sydney_wall_to_utc(day: date, at: time) -> pd.Timestamp:
    """The UTC instant of Sydney wall-clock time `at` on `day`."""
    local = datetime.combine(day, at, tzinfo=SYDNEY)
    return pd.Timestamp(local).tz_convert("UTC")


def anchor_instant(prev_day: date) -> pd.Timestamp:
    """Official close (~16:10 Sydney) of the previous ASX session, in UTC."""
    return sydney_wall_to_utc(prev_day, ANCHOR_TIME)


def snapshot_instant(label: str, target_day: date, prev_day: date) -> pd.Timestamp:
    """UTC instant of snapshot `label` for the open on `target_day`.

    The 22:00 snapshot falls on the evening of the previous ASX trading day; the
    others fall on the morning of the target day.
    """
    at, which = SNAPSHOTS[label]
    day = prev_day if which == "prev_evening" else target_day
    return sydney_wall_to_utc(day, at)


def build_calendar(trading_days: list[date]) -> pd.DataFrame:
    """One row per ASX trading day with the previous trading day and day-type flags.

    is_post_holiday: at least one weekday lies strictly between the previous
    trading day and this one (e.g. the Tuesday after Easter Monday).
    """
    days = sorted(set(trading_days))
    prev = [None] + days[:-1]
    gaps = [
        np.nan if p is None else int(np.busday_count(p, d)) - 1
        for p, d in zip(prev, days)
    ]
    cal = pd.DataFrame(
        {
            "prev_date": prev,
            "weekdays_skipped": gaps,
            "is_monday": [d.weekday() == 0 for d in days],
        },
        index=pd.Index(days, name="session_date"),
    )
    cal["is_post_holiday"] = cal["weekdays_skipped"].fillna(0) >= 1
    return cal
