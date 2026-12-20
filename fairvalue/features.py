"""Overnight driver features: log return of each driver from the anchor to a snapshot.

Hourly bars are indexed by their START time in UTC (Yahoo's labelling). A bar is
usable at instant t only if its close time (start + 1h) is at or before t.
"""
import numpy as np
import pandas as pd

from config.universe import HOURLY_BAR_LENGTH_HOURS


def _require_utc(index: pd.Index) -> None:
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or str(index.tz) != "UTC":
        raise ValueError("hourly bars must be indexed by tz-aware UTC start times")


def with_close_times(bars: pd.DataFrame) -> pd.DataFrame:
    """Return a sorted copy of `bars` with a `close_time` column (start + bar length)."""
    _require_utc(bars.index)
    out = bars.sort_index().copy()
    out["close_time"] = out.index + pd.Timedelta(hours=HOURLY_BAR_LENGTH_HOURS)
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
