"""No look-ahead: perturbing data after the snapshot / prediction day must not change the prediction.

Synthetic fixtures only; no network.
"""
import numpy as np
import pandas as pd
import pytest

from backtest.methods import predict_all_methods
from backtest.dataset import build_stock_frame
from config.universe import SNAPSHOTS
from fairvalue.features import with_close_times
from session.calendar import build_calendar, snapshot_instant

DRIVERS = ["ES=F", "AUDUSD=X", "HG=F", "GC=F", "CL=F", "BHP"]
WINDOW = 40
N_DAYS = 70
TARGET_IDX = 60


def synthetic_daily(rng):
    days = [ts.date() for ts in pd.bdate_range("2025-06-02", periods=N_DAYS)]
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, N_DAYS)))
    open_ = close * np.exp(rng.normal(0, 0.005, N_DAYS))
    df = pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) * 1.005,
            "low": np.minimum(open_, close) * 0.995,
            "close": close,
            "volume": 1000.0,
            "dividends": 0.0,
            "splits": 0.0,
        },
        index=pd.Index(days, name="session_date"),
    )
    df.iloc[[20, 45, TARGET_IDX], df.columns.get_loc("dividends")] = 0.5  # incl. an ex-date on D
    return df


def synthetic_hourly(rng):
    starts = pd.date_range("2025-05-25", "2025-09-10", freq="1h", tz="UTC")
    out = {}
    for name in DRIVERS:
        level = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, len(starts))))
        out[name] = with_close_times(pd.DataFrame({"close": level}, index=starts))
    return out


def predictions_at(daily, hourly, label, target_day):
    cal = build_calendar(list(daily.index))
    frame = build_stock_frame(daily, cal, hourly, label, us_listing="BHP")
    preds = predict_all_methods(frame, window=WINDOW)  # ridge alpha by walk-forward CV
    return {name: p.loc[target_day, ["pred", "lo", "hi", "alpha"]].to_numpy(dtype=float) for name, p in preds.items()}


def perturb_after(daily, hourly, target_day, snap, rng):
    daily = daily.copy()
    later = daily.index >= target_day
    for col in ["open", "high", "low", "close", "volume"]:
        daily.loc[later, col] = daily.loc[later, col] * rng.uniform(0.5, 1.5, later.sum())
    new_hourly = {}
    for name, bars in hourly.items():
        bars = bars.copy()
        after = (bars["close_time"] > snap).to_numpy()
        bars.loc[after, "close"] = bars.loc[after, "close"] * rng.uniform(0.5, 1.5, after.sum())
        new_hourly[name] = bars
    return daily, new_hourly


@pytest.mark.parametrize("label", list(SNAPSHOTS))
def test_prediction_unchanged_when_future_data_perturbed(label):
    rng = np.random.default_rng(0)
    daily, hourly = synthetic_daily(rng), synthetic_hourly(rng)
    days = list(daily.index)
    target, prev = days[TARGET_IDX], days[TARGET_IDX - 1]
    snap = snapshot_instant(label, target, prev)

    base = predictions_at(daily, hourly, label, target)
    daily2, hourly2 = perturb_after(daily, hourly, target, snap, np.random.default_rng(1))
    after = predictions_at(daily2, hourly2, label, target)

    assert set(base) == set(after) and len(base) >= 4
    for name in base:
        assert np.all(np.isfinite(base[name][:3])), name
        np.testing.assert_allclose(after[name], base[name], rtol=0, atol=1e-12, err_msg=name)


def test_perturbing_data_before_snapshot_does_change_prediction():
    """Sanity check that the test above is sensitive at all."""
    rng = np.random.default_rng(0)
    daily, hourly = synthetic_daily(rng), synthetic_hourly(rng)
    days = list(daily.index)
    target, prev = days[TARGET_IDX], days[TARGET_IDX - 1]
    snap = snapshot_instant("07:00", target, prev)

    base = predictions_at(daily, hourly, "07:00", target)
    bumped = {k: v.copy() for k, v in hourly.items()}
    es = bumped["ES=F"]
    last_before = es.index[(es["close_time"] <= snap).to_numpy()][-1]
    es.loc[last_before, "close"] *= 1.05
    after = predictions_at(daily, bumped, "07:00", target)
    assert not np.allclose(after["model"], base["model"])
