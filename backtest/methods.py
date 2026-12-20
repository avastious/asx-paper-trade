"""The overnight model and the baselines, all as predicted log returns from the adjusted previous close.

- model:          rolling ridge on all driver features of the snapshot; alpha chosen by
                  walk-forward CV inside each training window.
- index_only:     rolling OLS (with intercept) on the ES=F log return alone (USD terms).
- prev_close_adj: predicted open = dividend-adjusted previous close (predicted return 0).
- prev_close_raw: predicted open = unadjusted previous close
                  (predicted return log(prev_close / adj_prev_close), > 0 on ex-dates).
"""
import numpy as np
import pandas as pd

from backtest.dataset import FEATURE_PREFIX, feature_columns
from config.universe import ES, RIDGE_ALPHAS, RIDGE_CV_SPLITS
from fairvalue.model import ols_fitter, offset_fitter, ridge_cv_fitter, rolling_predictions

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


def _fitter(method: str, alphas, cv_splits: int):
    return {
        "model": ridge_cv_fitter(alphas, cv_splits),
        "index_only": ols_fitter(),
        "prev_close_adj": offset_fitter(),
        "prev_close_raw": offset_fitter(),
    }[method]


def predict_all_methods(
    frame: pd.DataFrame, window: int, alphas=RIDGE_ALPHAS, cv_splits: int = RIDGE_CV_SPLITS
) -> dict[str, pd.DataFrame]:
    """Rolling out-of-sample predictions for every method. A one-element `alphas` fixes the ridge alpha."""
    y = frame["target"].to_numpy(dtype=float)
    usable = frame["usable"].to_numpy(dtype=bool)
    return {
        m: rolling_predictions(_inputs(frame, m), y, usable, frame.index, _fitter(m, alphas, cv_splits), window)
        for m in METHODS
    }
