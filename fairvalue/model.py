"""Rolling-window regressions with residual-quantile prediction bands.

For prediction day D (row i) the model is fitted on the last `window` usable rows
strictly before row i. The band returned here (lo/hi) is the prediction plus the
10th/90th percentile of the in-sample residuals of that same training window; the
backtest replaces it with a band calibrated on out-of-sample residuals
(fairvalue/bands.py) and keeps this one as lo_insample/hi_insample.

The ridge model chooses its alpha by walk-forward CV on the training window's own
rows (in time order), so the choice never sees the prediction day or later.
"""
from typing import Callable

import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression

from config.universe import BAND_QUANTILES

Predictor = Callable[[np.ndarray], np.ndarray]
Fitter = Callable[[np.ndarray, np.ndarray], Predictor]


def _standardise(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean, std = X.mean(axis=0), X.std(axis=0)
    return mean, np.where(std > 0, std, 1.0)


def ridge_path(X: np.ndarray, y: np.ndarray, alphas: np.ndarray):
    """Closed-form ridge (unpenalised intercept) on X standardised with its own mean/std.

    Returns (coefs of shape (n_features, n_alphas), intercept, mean, std). Same
    solution as sklearn's Ridge(alpha) on the standardised features, for every
    alpha from one SVD.
    """
    mean, std = _standardise(X)
    Xs = (X - mean) / std
    y_mean = y.mean()
    U, s, Vt = np.linalg.svd(Xs, full_matrices=False)
    shrink = s[:, None] / (s[:, None] ** 2 + np.asarray(alphas, dtype=float)[None, :])
    coefs = Vt.T @ (shrink * (U.T @ (y - y_mean))[:, None])
    return coefs, y_mean, mean, std


def walk_forward_folds(n: int, n_splits: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """Expanding-window folds over rows 0..n-1 in time order (sklearn TimeSeriesSplit layout).

    Each validation block is contiguous and lies strictly after its training rows.
    """
    test_size = n // (n_splits + 1)
    folds = []
    for k in range(n_splits):
        val_start = n - (n_splits - k) * test_size
        folds.append((np.arange(val_start), np.arange(val_start, val_start + test_size)))
    return folds


def select_alpha_walk_forward(X: np.ndarray, y: np.ndarray, alphas: np.ndarray, n_splits: int) -> float:
    """Alpha with the lowest pooled squared error over the walk-forward validation blocks.

    Only the rows passed in are used. Exact ties go to the larger alpha.
    """
    alphas = np.asarray(alphas, dtype=float)
    if len(alphas) == 1:
        return float(alphas[0])
    sse = np.zeros(len(alphas))
    for tr, va in walk_forward_folds(len(y), n_splits):
        coefs, intercept, mean, std = ridge_path(X[tr], y[tr], alphas)
        pred = intercept + ((X[va] - mean) / std) @ coefs
        sse += ((y[va, None] - pred) ** 2).sum(axis=0)
    best = np.flatnonzero(sse <= sse.min() * (1 + 1e-12))
    return float(alphas[best.max()])


def _ridge_predictor(X: np.ndarray, y: np.ndarray, alpha: float) -> Predictor:
    coefs, intercept, mean, std = ridge_path(X, y, np.array([alpha]))
    beta = coefs[:, 0]

    def predict(Xn: np.ndarray) -> np.ndarray:
        return intercept + ((Xn - mean) / std) @ beta

    predict.alpha = float(alpha)
    return predict


def ridge_fitter(alpha: float) -> Fitter:
    """Ridge with a fixed alpha on features standardised with the training window's own mean and std."""

    def fit(X: np.ndarray, y: np.ndarray) -> Predictor:
        return _ridge_predictor(X, y, alpha)

    return fit


def ridge_cv_fitter(alphas, n_splits: int) -> Fitter:
    """Ridge whose alpha is chosen by walk-forward CV on the training rows it is given.

    The returned predictor carries the chosen alpha as `.alpha`.
    """
    alphas = np.asarray(alphas, dtype=float)

    def fit(X: np.ndarray, y: np.ndarray) -> Predictor:
        return _ridge_predictor(X, y, select_alpha_walk_forward(X, y, alphas, n_splits))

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
    rows: np.ndarray | None = None,
    min_window: int | None = None,
) -> pd.DataFrame:
    """Out-of-sample prediction and band for every row with finite features and a full window.

    min_window: fit on fewer rows, down to this many, while history is short (default `window`).
    rows: optional row positions to predict (others stay NaN); default all rows.
    """
    n = len(y)
    out = np.full((n, 5), np.nan)
    usable_pos = np.flatnonzero(usable)
    predictable = np.isfinite(X).all(axis=1)
    for i in range(n) if rows is None else rows:
        n_before = np.searchsorted(usable_pos, i)  # usable rows strictly before i
        if not predictable[i] or n_before < (window if min_window is None else min_window):
            continue
        train = usable_pos[max(0, n_before - window) : n_before]
        predict = fitter(X[train], y[train])
        resid = y[train] - predict(X[train])
        pred = predict(X[i : i + 1])[0]
        lo_q, hi_q = np.quantile(resid, band)
        out[i] = (pred, pred + lo_q, pred + hi_q, len(train), getattr(predict, "alpha", np.nan))
    return pd.DataFrame(out, index=index, columns=["pred", "lo", "hi", "n_train", "alpha"])
