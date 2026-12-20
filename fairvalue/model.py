"""Rolling-window regressions with residual-quantile prediction bands.

For prediction day D (row i) the model is fitted on the last `window` usable rows
strictly before row i. The 80% band is the prediction plus the 10th/90th
percentile of the in-sample residuals of that same training window.
"""
from typing import Callable

import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression, Ridge

from config.universe import BAND_QUANTILES

Predictor = Callable[[np.ndarray], np.ndarray]
Fitter = Callable[[np.ndarray, np.ndarray], Predictor]


def ridge_fitter(alpha: float) -> Fitter:
    """Ridge on features standardised with the training window's own mean and std."""

    def fit(X: np.ndarray, y: np.ndarray) -> Predictor:
        mean, std = X.mean(axis=0), X.std(axis=0)
        std = np.where(std > 0, std, 1.0)
        reg = Ridge(alpha=alpha).fit((X - mean) / std, y)
        return lambda Xn: reg.predict((Xn - mean) / std)

    return fit


def ols_fitter() -> Fitter:
    def fit(X: np.ndarray, y: np.ndarray) -> Predictor:
        reg = LinearRegression().fit(X, y)
        return reg.predict

    return fit


def offset_fitter() -> Fitter:
    """No fitting: the prediction is the first column of X (e.g. 0 or a fixed offset)."""

    def fit(X: np.ndarray, y: np.ndarray) -> Predictor:
        return lambda Xn: Xn[:, 0]

    return fit


def rolling_predictions(
    X: np.ndarray,
    y: np.ndarray,
    usable: np.ndarray,
    index: pd.Index,
    fitter: Fitter,
    window: int,
    band: tuple[float, float] = BAND_QUANTILES,
) -> pd.DataFrame:
    """Out-of-sample prediction and band for every row with finite features and a full window."""
    n = len(y)
    out = np.full((n, 4), np.nan)
    usable_pos = np.flatnonzero(usable)
    predictable = np.isfinite(X).all(axis=1)
    for i in range(n):
        n_before = np.searchsorted(usable_pos, i)  # usable rows strictly before i
        if not predictable[i] or n_before < window:
            continue
        train = usable_pos[n_before - window : n_before]
        predict = fitter(X[train], y[train])
        resid = y[train] - predict(X[train])
        pred = predict(X[i : i + 1])[0]
        lo_q, hi_q = np.quantile(resid, band)
        out[i] = (pred, pred + lo_q, pred + hi_q, len(train))
    return pd.DataFrame(out, index=index, columns=["pred", "lo", "hi", "n_train"])
