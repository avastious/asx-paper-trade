"""Overnight driver features: log return of each driver from the anchor to a snapshot.

Hourly bars are indexed by their START time in UTC (Yahoo's labelling). A bar is
usable at instant t only if its close time (start + 1h, or the session close for US
listings when that comes first) is at or before t.
"""
from datetime import datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from config.universe import HOURLY_BAR_LENGTH_HOURS


def _require_utc(index: pd.Index) -> None:
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or str(index.tz) != "UTC":
        raise ValueError("hourly bars must be indexed by tz-aware UTC start times")


def session_close_utc(starts: pd.DatetimeIndex, tz_name: str, close: time) -> pd.DatetimeIndex:
    """UTC instant of the local session close on each bar's local trading date (via zoneinfo)."""
    zone = ZoneInfo(tz_name)
    local_dates = starts.tz_convert(zone).date
    by_date = {
        d: pd.Timestamp(datetime.combine(d, close, tzinfo=zone)).tz_convert("UTC") for d in set(local_dates)
    }
    return pd.DatetimeIndex([by_date[d] for d in local_dates]).as_unit(starts.unit)


def with_close_times(bars: pd.DataFrame, session_close: tuple[str, time] | None = None) -> pd.DataFrame:
    """Return a sorted copy of `bars` with a `close_time` column.

    close_time = start + bar length, capped at the local session close when
    `session_close` = (IANA zone, local close time) is given. The cap matters for
    US listings, whose last bar starts at 15:30 New York and ends at the 16:00 close.
    A bar starting at or after the session close (pre/post market) is left uncapped.
    """
    _require_utc(bars.index)
    out = bars.sort_index().copy()
    close_time = out.index + pd.Timedelta(hours=HOURLY_BAR_LENGTH_HOURS)
    if session_close is not None and len(out):
        cap = session_close_utc(out.index, *session_close)
        in_session = out.index < cap
        close_time = close_time.where(~(in_session & (cap < close_time)), cap)
    out["close_time"] = close_time
    return out


def level_at(bars: pd.DataFrame, instants: pd.DatetimeIndex) -> np.ndarray:
    """Close of the last bar whose close_time <= each instant (NaN if none)."""
    close_times = pd.DatetimeIndex(bars["close_time"]).as_unit("ns")
    pos = close_times.searchsorted(pd.DatetimeIndex(instants).as_unit("ns"), side="right") - 1
    closes = bars["close"].to_numpy(dtype=float)
    return np.where(pos >= 0, closes[np.clip(pos, 0, None)], np.nan)


def driver_log_return(
    bars: pd.DataFrame, anchors: pd.DatetimeIndex, snapshots: pd.DatetimeIndex
) -> np.ndarray:
    """log(level at snapshot / level at anchor). 0 if no bar has closed since the anchor."""
    return np.log(level_at(bars, snapshots) / level_at(bars, anchors))


def in_aud_terms(usd_listing_return: np.ndarray, audusd_return: np.ndarray) -> np.ndarray:
    """Log return of a USD-priced listing measured in AUD (AUD price = USD price / AUDUSD)."""
    return usd_listing_return - audusd_return
