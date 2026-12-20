"""Corporate-action adjustment of the previous close and the close-to-open target.

Dividends are Yahoo's cash amount per share on the ex-date (franking credits are
ignored). Splits use Yahoo's ratio (new shares per old share; 0 means no split).
"""
import numpy as np
import pandas as pd


def adjusted_previous_close(prev_close: float, dividend: float = 0.0, split_ratio: float = 1.0) -> float:
    """Previous close restated for actions effective on the target day (ex-date / split date)."""
    ratio = split_ratio if split_ratio and split_ratio > 0 else 1.0
    return prev_close / ratio - dividend


def add_close_to_open_targets(daily: pd.DataFrame, prices_already_split_adjusted: bool = False) -> pd.DataFrame:
    """Add prev_close, adj_prev_close, target, raw_target and is_ex_div to a daily frame.

    `daily` is indexed by session date (sorted) with open, close, dividends, splits.
    target = log(open_D / adj_prev_close); raw_target = log(open_D / prev_close).
    Set prices_already_split_adjusted for Yahoo data, whose OHLC history is
    back-adjusted for splits (otherwise a split would be applied twice).
    """
    out = daily.sort_index().copy()
    out["prev_close"] = out["close"].shift(1)
    splits = out["splits"].fillna(0.0)
    if prices_already_split_adjusted:
        splits = splits * 0.0
    out["adj_prev_close"] = [
        adjusted_previous_close(p, d, s)
        for p, d, s in zip(out["prev_close"], out["dividends"].fillna(0.0), splits)
    ]
    out["target"] = np.log(out["open"] / out["adj_prev_close"])
    out["raw_target"] = np.log(out["open"] / out["prev_close"])
    out["is_ex_div"] = out["dividends"].fillna(0.0) > 0
    return out
