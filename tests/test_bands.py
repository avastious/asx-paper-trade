"""80% bands calibrated on out-of-sample residuals (written before fairvalue/bands.py).

For a prediction on day D, the band uses only the method's own out-of-sample
residuals (actual - pred, same snapshot) realised on days strictly before D,
within a trailing lookback. Per stock when it has enough of them, else pooled
over its stock group, else the in-sample band is kept. No network.
"""
import numpy as np
import pandas as pd
import pytest

from config.universe import BAND_GROUPS, ASX_STOCKS
from fairvalue.bands import calibrate_bands, conformal_offsets

GROUPS = {"AAA": "g1", "BBB": "g1", "CCC": "g2"}
MIN_STOCK, MIN_GROUP, LOOKBACK = 30, 40, 80


def test_every_stock_has_a_band_group():
    assert set(ASX_STOCKS) <= set(BAND_GROUPS)
    sizes = pd.Series({s: BAND_GROUPS[s] for s in ASX_STOCKS}).value_counts()
    assert (sizes >= 3).all()


@pytest.mark.parametrize("n, k_lo, k_hi", [(60, 6, 55), (250, 25, 226), (9, 1, 9), (100, 10, 91)])
def test_conformal_offsets_pick_finite_sample_order_statistics(n, k_lo, k_hi):
    resid = np.random.default_rng(n).permutation(np.arange(1.0, n + 1))  # values = ranks
    lo, hi = conformal_offsets(resid, (0.10, 0.90))
    assert (lo, hi) == (float(k_lo), float(k_hi))


def test_conformal_offsets_cover_about_80pct_on_exchangeable_data():
    rng = np.random.default_rng(0)
    hits = []
    for _ in range(4000):
        r = rng.standard_t(4, 61)
        lo, hi = conformal_offsets(r[:60], (0.10, 0.90))
        hits.append(lo <= r[60] <= hi)
    assert 0.78 <= np.mean(hits) <= 0.83


def synthetic_preds(seed=0, n_days=150):
    rng = np.random.default_rng(seed)
    days = [ts.date() for ts in pd.bdate_range("2026-01-05", periods=n_days)]
    scale = {"AAA": 0.005, "BBB": 0.02, "CCC": 0.01}
    rows = []
    for method in ["model", "other"]:
        for stock, s in scale.items():
            start = {"AAA": 0, "BBB": 100, "CCC": 0}[stock]  # BBB has predictions only from day 100
            for j, d in enumerate(days):
                pred = rng.normal(0, 0.003) if j >= start else np.nan
                actual = pred + rng.standard_t(5) * s if j >= start else rng.normal(0, s)
                rows.append({"session_date": d, "stock": stock, "snapshot": "07:00", "method": method,
                             "pred": pred, "lo": pred - 0.001, "hi": pred + 0.001, "actual": actual,
                             "flagged": False})
    return pd.DataFrame(rows), days


def calibrate(preds):
    return calibrate_bands(preds, GROUPS, min_stock=MIN_STOCK, min_group=MIN_GROUP, lookback_days=LOOKBACK)


def row(out, d, stock, method="model"):
    sel = out[(out["session_date"] == d) & (out["stock"] == stock) & (out["method"] == method)]
    assert len(sel) == 1
    return sel.iloc[0]


def test_band_equals_order_statistics_of_prior_own_residuals():
    preds, days = synthetic_preds()
    out = calibrate(preds)
    D = days[120]
    window = set(days[120 - LOOKBACK : 120])
    p = preds[(preds["stock"] == "AAA") & (preds["method"] == "model")]
    prior = p[p["session_date"].isin(window)]
    resid = (prior["actual"] - prior["pred"]).to_numpy()
    lo, hi = conformal_offsets(resid, (0.10, 0.90))
    r = row(out, D, "AAA")
    assert r["band_source"] == "stock" and r["n_calib"] == LOOKBACK
    assert r["lo"] == pytest.approx(r["pred"] + lo) and r["hi"] == pytest.approx(r["pred"] + hi)
    # In-sample band kept for comparison.
    assert r["lo_insample"] == pytest.approx(r["pred"] - 0.001)


def test_falls_back_to_group_then_insample():
    preds, days = synthetic_preds()
    out = calibrate(preds)
    # BBB predicts from day 100: at day 110 it has 10 own residuals (< 30) -> pooled with AAA in g1.
    r = row(out, days[110], "BBB")
    assert r["band_source"] == "group"
    assert r["n_calib"] == 10 + LOOKBACK
    # CCC is alone in g2: on day 20 it has 20 own residuals and 20 in its group -> in-sample band.
    r = row(out, days[20], "CCC")
    assert r["band_source"] == "insample"
    assert r["lo"] == pytest.approx(r["pred"] - 0.001)
    # The first prediction day has no prior residuals at all.
    assert row(out, days[0], "AAA")["band_source"] == "insample"


def test_rows_without_prediction_get_no_band():
    preds, days = synthetic_preds()
    out = calibrate(preds)
    r = row(out, days[50], "BBB")
    assert np.isnan(r["pred"]) and np.isnan(r["lo"]) and np.isnan(r["hi"])


@pytest.mark.parametrize("j", [60, 105, 149])
def test_band_ignores_day_D_and_later(j):
    preds, days = synthetic_preds()
    D = days[j]
    base = calibrate(preds).set_index(["session_date", "stock", "method"])
    later = preds["session_date"] >= D
    bumped = preds.copy()
    bumped.loc[later, "actual"] = bumped.loc[later, "actual"] * 40 + 0.3
    after_D = preds["session_date"] > D
    bumped.loc[after_D, "pred"] = bumped.loc[after_D, "pred"] - 0.2
    after = calibrate(bumped).set_index(["session_date", "stock", "method"])
    for stock in GROUPS:
        for method in ["model", "other"]:
            a, b = after.loc[(D, stock, method)], base.loc[(D, stock, method)]
            np.testing.assert_allclose([a["lo"], a["hi"]], [b["lo"], b["hi"]], rtol=0, atol=1e-15)
            assert a["band_source"] == b["band_source"]


def test_band_responds_to_prior_residuals():
    """Control: inflating residuals before D widens the band at D."""
    preds, days = synthetic_preds()
    D = days[120]
    base = row(calibrate(preds), D, "AAA")
    bumped = preds.copy()
    prior = (bumped["session_date"] < D) & (bumped["stock"] == "AAA")
    bumped.loc[prior, "actual"] = bumped.loc[prior, "pred"] + (bumped.loc[prior, "actual"] - bumped.loc[prior, "pred"]) * 3
    after = row(calibrate(bumped), D, "AAA")
    assert after["hi"] - after["lo"] > 2.5 * (base["hi"] - base["lo"])


def test_flagged_days_and_other_methods_do_not_enter_the_pool():
    preds, days = synthetic_preds()
    D = days[120]
    base = row(calibrate(preds), D, "AAA")
    bumped = preds.copy()
    # Huge errors on flagged AAA days before D, and on another method's AAA rows.
    sel = (bumped["stock"] == "AAA") & (bumped["session_date"] < D)
    flag_rows = sel & (bumped["method"] == "model") & bumped["session_date"].isin(days[100:110])
    bumped.loc[flag_rows, ["actual", "flagged"]] = [5.0, True]
    bumped.loc[sel & (bumped["method"] == "other"), "actual"] = 5.0
    after = row(calibrate(bumped), D, "AAA")
    assert after["n_calib"] == LOOKBACK - 10
    assert after["hi"] < 0.5
