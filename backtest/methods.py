"""The overnight model and the baselines, all as predicted log returns from the adjusted previous close.

- model:          rolling ridge on all driver features of the snapshot.
- index_only:     rolling OLS (with intercept) on the ES=F log return alone (USD terms).
- prev_close_adj: predicted open = dividend-adjusted previous close (predicted return 0).
- prev_close_raw: predicted open = unadjusted previous close
                  (predicted return log(prev_close / adj_prev_close), > 0 on ex-dates).
"""
import numpy as np
import pandas as pd

from backtest.dataset import FEATURE_PREFIX, feature_columns
from config.universe import ES
from fairvalue.model import ols_fitter, offset_fitter, ridge_fitter, rolling_predictions

METHODS = ["model", "index_only", "prev_close_adj", "prev_close_raw"]


def _inputs(frame: pd.DataFrame, method: str) -> np.ndarray:
    if method == "model":
        return frame[feature_columns(frame)].to_numpy(dtype=float)
    if method == "index_only":
        return frame[[f"{FEATURE_PREFIX}{ES}"]].to_numpy(dtype=float)
    if method == "prev_close_adj":
        return np.zeros((len(frame), 1))
    if method == "prev_close_raw":
        return frame[["raw_offset"]].to_numpy(dtype=float)
    raise KeyError(method)


def _fitter(method: str, alpha: float):
    return {
        "model": ridge_fitter(alpha),
        "index_only": ols_fitter(),
        "prev_close_adj": offset_fitter(),
        "prev_close_raw": offset_fitter(),
    }[method]


def predict_all_methods(frame: pd.DataFrame, window: int, alpha: float) -> dict[str, pd.DataFrame]:
    y = frame["target"].to_numpy(dtype=float)
    usable = frame["usable"].to_numpy(dtype=bool)
    return {
        m: rolling_predictions(_inputs(frame, m), y, usable, frame.index, _fitter(m, alpha), window)
        for m in METHODS
    }
