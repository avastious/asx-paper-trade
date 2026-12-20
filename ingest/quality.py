"""Data-quality flags for Yahoo's ASX daily opens.

Yahoo's "Open" is not guaranteed to be the official opening auction price. A day
is flagged if its open looks wrong; flagged days are excluded from training and
reported separately in the metrics.
"""
import numpy as np
import pandas as pd

from config.universe import BIG_MOVE_LOG_RETURN

TOLERANCE = 1e-6  # relative, for float noise in open vs high/low


def flag_suspicious_opens(daily: pd.DataFrame, big_move: float = BIG_MOVE_LOG_RETURN) -> pd.DataFrame:
    """Boolean flag columns per day plus `flagged` (any flag). Uses only that day's bar and the previous close."""
    prev_close = daily["close"].shift(1)
    open_ = daily["open"]
    flags = pd.DataFrame(index=daily.index)
    flags["flag_missing_open"] = ~(open_ > 0)
    flags["flag_open_outside_range"] = (open_ > daily["high"] * (1 + TOLERANCE)) | (
        open_ < daily["low"] * (1 - TOLERANCE)
    )
    flags["flag_zero_volume"] = daily["volume"].fillna(0) <= 0
    day_move = np.log(daily["close"] / prev_close).abs()
    flags["flag_open_eq_prev_close_big_move"] = (open_ == prev_close) & (day_move > big_move)
    flags["flagged"] = flags.any(axis=1)
    return flags
