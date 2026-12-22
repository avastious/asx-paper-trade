"""Build the per-stock, per-snapshot modelling frame: target, driver features and day flags."""
import numpy as np
import pandas as pd

from config.universe import AUDUSD, COMMON_DRIVERS
from fairvalue.adjustments import add_close_to_open_targets
from fairvalue.features import driver_log_return, in_aud_terms
from ingest.quality import flag_suspicious_opens
from session.calendar import anchor_instant, snapshot_instant

FEATURE_PREFIX = "ret_"


def feature_columns(frame: pd.DataFrame) -> list[str]:
    return [c for c in frame.columns if c.startswith(FEATURE_PREFIX)]


def _instants(cal: pd.DataFrame, label: str) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    anchors = [anchor_instant(p) for p in cal["prev_date"]]
    snaps = [snapshot_instant(label, d, p) for d, p in zip(cal.index, cal["prev_date"])]
    return pd.DatetimeIndex(anchors), pd.DatetimeIndex(snaps)


def _driver_features(
    hourly: dict[str, pd.DataFrame], anchors, snaps, us_listing: str | None, extra=()
) -> dict[str, np.ndarray]:
    feats = {f"{FEATURE_PREFIX}{name}": driver_log_return(hourly[name], anchors, snaps) for name in COMMON_DRIVERS}
    for listing in ([us_listing] if us_listing else []) + list(extra):
        usd = driver_log_return(hourly[listing], anchors, snaps)
        feats[f"{FEATURE_PREFIX}{listing}_aud"] = in_aud_terms(usd, feats[f"{FEATURE_PREFIX}{AUDUSD}"])
    return feats


def build_stock_frame(
    daily: pd.DataFrame,
    calendar: pd.DataFrame,
    hourly: dict[str, pd.DataFrame],
    snapshot_label: str,
    us_listing: str | None = None,
    extra=(),
) -> pd.DataFrame:
    """One row per target day D with the close-to-open target and the snapshot's features.

    Rows are kept only where the stock traded on the previous ASX trading day, so
    the previous close is the official close at the anchor. `extra` names further US-listed
    drivers, taken in AUD terms like the US listing.
    """
    bars = add_close_to_open_targets(daily, prices_already_split_adjusted=True)
    bars = bars.join(flag_suspicious_opens(daily))
    bars["own_prev_date"] = pd.Series(bars.index, index=bars.index).shift(1)

    cal = calendar.dropna(subset=["prev_date"])
    frame = cal.join(bars, how="inner")
    frame = frame[frame["own_prev_date"] == frame["prev_date"]].copy()

    anchors, snaps = _instants(frame, snapshot_label)
    frame["anchor_utc"], frame["snapshot_utc"] = anchors, snaps
    for col, values in _driver_features(hourly, anchors, snaps, us_listing, extra).items():
        frame[col] = values

    frame["raw_offset"] = np.log(frame["prev_close"] / frame["adj_prev_close"])
    feats = feature_columns(frame)
    complete = np.isfinite(frame[feats + ["target", "raw_offset"]].to_numpy(dtype=float)).all(axis=1)
    frame["usable"] = complete & ~frame["flagged"].to_numpy(dtype=bool)
    return frame
