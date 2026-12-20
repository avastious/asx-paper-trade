"""Ridge alpha chosen by walk-forward CV inside each training window (written before the code).

The rolling model hands the fitter only the training window's rows, in time order.
Alpha is chosen on expanding walk-forward folds of those rows (each validation
block lies strictly after its training rows), so nothing from the prediction day
or later can influence the choice. No network.
"""
import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import Ridge
from sklearn.model_selection import TimeSeriesSplit

from config.universe import RIDGE_ALPHAS, RIDGE_CV_SPLITS
from fairvalue.model import (
    ridge_cv_fitter,
    ridge_fitter,
    ridge_path,
    rolling_predictions,
    select_alpha_walk_forward,
    walk_forward_folds,
)


def make_data(n=400, p=6, signal=1.0, seed=0):
    rng = np.random.default_rng(seed)
    X = rng.normal(0, 1, (n, p)) * rng.uniform(0.5, 3.0, p)  # unequal scales
    beta = np.array([0.8, -0.5, 0.3, 0.0, 0.0, 0.1])[:p] * signal
    y = X @ beta + rng.normal(0, 1.0, n) + 0.2
    return X, y


def test_grid_is_log_spaced_from_0p1_to_1000():
    assert RIDGE_ALPHAS[0] == pytest.approx(0.1) and RIDGE_ALPHAS[-1] == pytest.approx(1000.0)
    ratios = np.diff(np.log10(RIDGE_ALPHAS))
    assert np.allclose(ratios, ratios[0]) and ratios[0] > 0
    assert RIDGE_CV_SPLITS >= 3


@pytest.mark.parametrize("n", [40, 250, 251])
def test_walk_forward_folds_match_time_series_split(n):
    ours = walk_forward_folds(n, RIDGE_CV_SPLITS)
    ref = list(TimeSeriesSplit(n_splits=RIDGE_CV_SPLITS).split(np.zeros(n)))
    assert len(ours) == len(ref)
    for (tr, va), (rtr, rva) in zip(ours, ref):
        np.testing.assert_array_equal(tr, rtr)
        np.testing.assert_array_equal(va, rva)
        assert tr.max() < va.min()  # validation strictly after training


@pytest.mark.parametrize("alpha", [0.1, 3.0, 1000.0])
def test_ridge_path_matches_sklearn_on_standardised_features(alpha):
    X, y = make_data(n=250)
    coefs, intercept, mean, std = ridge_path(X, y, np.array([alpha]))
    Xs = (X - X.mean(axis=0)) / X.std(axis=0)
    ref = Ridge(alpha=alpha).fit(Xs, y)
    np.testing.assert_allclose(coefs[:, 0], ref.coef_, rtol=1e-8, atol=1e-10)
    assert intercept == pytest.approx(ref.intercept_)
    # And the fixed-alpha fitter (used for ablations) agrees with sklearn too.
    Xn = X[:5]
    np.testing.assert_allclose(ridge_fitter(alpha)(X, y)(Xn), ref.predict((Xn - mean) / std), rtol=1e-8)


def test_cv_prefers_heavy_shrinkage_on_pure_noise_and_light_on_strong_signal():
    X, y_noise = make_data(n=250, signal=0.0, seed=1)
    X2, y_signal = make_data(n=250, signal=3.0, seed=2)
    a_noise = select_alpha_walk_forward(X, y_noise, np.array(RIDGE_ALPHAS), RIDGE_CV_SPLITS)
    a_signal = select_alpha_walk_forward(X2, y_signal, np.array(RIDGE_ALPHAS), RIDGE_CV_SPLITS)
    assert a_noise > a_signal
    assert a_signal <= 10.0


def test_cv_fitter_reports_chosen_alpha_and_predicts_with_it():
    X, y = make_data(n=250)
    alphas = np.array(RIDGE_ALPHAS)
    predict = ridge_cv_fitter(alphas, RIDGE_CV_SPLITS)(X, y)
    chosen = select_alpha_walk_forward(X, y, alphas, RIDGE_CV_SPLITS)
    assert predict.alpha == chosen
    np.testing.assert_allclose(predict(X[:7]), ridge_fitter(chosen)(X, y)(X[:7]), rtol=1e-10)


def test_single_alpha_grid_is_a_fixed_alpha():
    X, y = make_data(n=250)
    predict = ridge_cv_fitter(np.array([10.0]), RIDGE_CV_SPLITS)(X, y)
    assert predict.alpha == 10.0
    np.testing.assert_allclose(predict(X[:7]), ridge_fitter(10.0)(X, y)(X[:7]), rtol=1e-10)


def _rolling(X, y, window=250):
    usable = np.ones(len(y), dtype=bool)
    return rolling_predictions(
        X, y, usable, pd.RangeIndex(len(y)), ridge_cv_fitter(np.array(RIDGE_ALPHAS), RIDGE_CV_SPLITS), window
    )


def test_rolling_output_records_alpha_per_prediction():
    X, y = make_data(n=300)
    out = _rolling(X, y)
    assert "alpha" in out.columns
    done = out["pred"].notna()
    assert done.sum() == 50
    assert out.loc[done, "alpha"].isin(RIDGE_ALPHAS).all()
    assert out.loc[~done, "alpha"].isna().all()


@pytest.mark.parametrize("i", [250, 275, 299])
def test_alpha_and_prediction_ignore_the_prediction_day_and_later(i):
    X, y = make_data(n=300, seed=3)
    base = _rolling(X, y).loc[i, ["pred", "alpha", "lo", "hi"]].to_numpy(dtype=float)

    rng = np.random.default_rng(9)
    X2, y2 = X.copy(), y.copy()
    y2[i:] = y2[i:] * 50 + rng.normal(0, 10, len(y) - i)  # wild future targets
    X2[i + 1 :] = rng.normal(0, 10, X2[i + 1 :].shape)  # wild future features (row i's own X is known)
    after = _rolling(X2, y2).loc[i, ["pred", "alpha", "lo", "hi"]].to_numpy(dtype=float)
    np.testing.assert_allclose(after, base, rtol=0, atol=1e-12)


def test_alpha_ignores_rows_before_the_window():
    X, y = make_data(n=300, seed=4)
    i = 290  # window = rows 40..289
    base = _rolling(X, y).loc[i, ["pred", "alpha"]].to_numpy(dtype=float)
    y2 = y.copy()
    y2[:40] = 1e3
    after = _rolling(X, y2).loc[i, ["pred", "alpha"]].to_numpy(dtype=float)
    np.testing.assert_allclose(after, base, rtol=0, atol=1e-12)


def test_alpha_selection_is_sensitive_to_window_data():
    """Control: changing targets inside the window does change the selection outcome."""
    X, y = make_data(n=300, signal=3.0, seed=5)
    i = 299
    base = _rolling(X, y).loc[i, ["pred", "alpha"]].to_numpy(dtype=float)
    y2 = y.copy()
    y2[49:299] = np.random.default_rng(6).normal(0, 1, 250)  # replace the window with noise
    after = _rolling(X, y2).loc[i, ["pred", "alpha"]].to_numpy(dtype=float)
    assert after[1] > base[1]
