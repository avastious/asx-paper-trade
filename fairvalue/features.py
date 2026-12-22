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


def _last_close_time_at(bars: pd.DataFrame, instants: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """close_time of the last bar whose close_time <= each instant (NaT if none)."""
    close_times = pd.DatetimeIndex(bars["close_time"]).tz_convert("UTC").as_unit("ns")
    pos = close_times.searchsorted(pd.DatetimeIndex(instants).as_unit("ns"), side="right") - 1
    return pd.DatetimeIndex([close_times[p] if p >= 0 else pd.NaT for p in pos], tz="UTC")


def extended_log_return(
    yahoo: pd.DataFrame, xyz: pd.DataFrame | None, anchors: pd.DatetimeIndex, snapshots: pd.DatetimeIndex
) -> np.ndarray:
    """Yahoo driver return from the anchor to its last bar closed by the snapshot, plus the 24/7
    xyz perp's move from that bar's close time to the snapshot (bars closed at or before each).

    When Yahoo is live the two instants coincide and the xyz leg is 0; when Yahoo is shut
    (weekends, the daily futures break, US holidays) the xyz perp carries the move. Without xyz
    data for an instant the xyz leg is 0, i.e. the plain Yahoo return.
    """
    base = driver_log_return(yahoo, anchors, snapshots)
    if xyz is None or not len(xyz):
        return base
    t_y = _last_close_time_at(yahoo, snapshots)
    leg = np.log(level_at(xyz, snapshots) / level_at(xyz, t_y))
    later = np.asarray(pd.DatetimeIndex(snapshots) > t_y) & ~np.asarray(pd.isna(t_y))
    leg = np.where(later & np.isfinite(leg), leg, 0.0)
    return base + leg


def substituted_log_return(
    yahoo: pd.DataFrame, xyz: pd.DataFrame | None, anchors: pd.DatetimeIndex, snapshots: pd.DatetimeIndex
) -> np.ndarray:
    """The xyz perp's own return from the anchor to the snapshot; the Yahoo return where xyz has no data."""
    base = driver_log_return(yahoo, anchors, snapshots)
    if xyz is None or not len(xyz):
        return base
    alt = driver_log_return(xyz, anchors, snapshots)
    return np.where(np.isfinite(alt), alt, base)
