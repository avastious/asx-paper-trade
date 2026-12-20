"""Model blend at the live marks (user decision 3, written before the code).

At each live mark the outgoing snapshot model hands over to the incoming one over
about 15 minutes (shorter when the next mark is closer, as 09:50 to 09:59). Both
models are evaluated on the same drivers at the same instant t, so the blend uses
nothing that the unblended path does not, and at a mark instant the weight of the
incoming model is zero (the value is still the Phase 0 snapshot prediction).

The cap: a one-minute move may be no larger than what the drivers themselves
explain (the larger of the two models' responses to the driver change) plus the
model gap spread over the blend length. With unchanged drivers the switch alone
moves the price by at most gap / blend minutes per minute, never the whole gap.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from fairvalue.live import SnapshotModel, blended_prediction, model_weights_at
from session.state import live_mark_instants

SYD = ZoneInfo("Australia/Sydney")
TARGET, PREV = date(2026, 12, 15), date(2026, 12, 14)
MARKS = live_mark_instants(TARGET, PREV)
MIN = pd.Timedelta(minutes=1)


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


def model(label: str, coef, intercept: float) -> SnapshotModel:
    return SnapshotModel(label=label, features=["a", "b"], coef=list(coef), intercept=intercept, alpha=1.0,
                         n_train=250, band_lo=-0.01, band_hi=0.01, band_source="stock", n_calib=250)


# Deliberately different models, so an unblended switch would step by tens of bps.
MODELS = {
    "22:00": model("22:00", [0.05, 0.00], 0.0000),
    "07:00": model("07:00", [0.60, 0.20], 0.0040),
    "08:00": model("08:00", [0.80, 0.10], -0.0030),
    "09:50": model("09:50", [0.70, 0.30], 0.0060),
    "09:59": model("09:59", [0.90, 0.05], -0.0050),
}


# --- weights ----------------------------------------------------------------------------

def test_weights_are_the_mark_model_alone_at_mark_instants():
    for label, mark in MARKS.items():
        assert model_weights_at(mark, MARKS) == {label: 1.0}


def test_weights_before_first_mark_and_after_last():
    assert model_weights_at(syd("2026-12-14", "18:00"), MARKS) == {"22:00": 1.0}
    assert model_weights_at(syd("2026-12-15", "10:30"), MARKS) == {"09:59": 1.0}


def test_weights_ramp_linearly_over_15_minutes_after_a_mark():
    w = model_weights_at(MARKS["22:00"] + pd.Timedelta(minutes=7.5), MARKS)
    assert w == pytest.approx({"22:00": 0.5, "07:00": 0.5})
    w = model_weights_at(MARKS["08:00"] + 3 * MIN, MARKS)
    assert w == pytest.approx({"08:00": 0.8, "09:50": 0.2})
    assert model_weights_at(MARKS["22:00"] + 15 * MIN, MARKS) == {"07:00": 1.0}
    assert model_weights_at(syd("2026-12-15", "03:00"), MARKS) == {"07:00": 1.0}


def test_short_gap_blends_over_the_gap_and_reaches_the_next_mark_model():
    # 09:50 to 09:59 is 9 minutes: the blend takes the whole gap.
    w = model_weights_at(MARKS["09:50"] + pd.Timedelta(minutes=4.5), MARKS)
    assert w == pytest.approx({"09:50": 0.5, "09:59": 0.5})
    assert model_weights_at(MARKS["09:59"], MARKS) == {"09:59": 1.0}


def test_weights_are_a_convex_combination_everywhere():
    t = MARKS["22:00"] - pd.Timedelta(hours=6)
    while t <= MARKS["09:59"] + pd.Timedelta(minutes=30):
        w = model_weights_at(t, MARKS)
        assert all(v >= 0 for v in w.values()) and sum(w.values()) == pytest.approx(1.0)
        assert len(w) <= 2
        t += MIN


def test_blended_prediction_is_the_weighted_log_return():
    feats = {"a": 0.01, "b": -0.02}
    w = {"08:00": 0.25, "09:50": 0.75}
    expect = 0.25 * MODELS["08:00"].predict(feats) + 0.75 * MODELS["09:50"].predict(feats)
    assert blended_prediction(MODELS, w, feats) == pytest.approx(expect)


# --- the per-minute cap at marks ------------------------------------------------------------

def _path(feats_at, start, end, blend=True):
    """Per-minute log fair-price path r(t) on [start, end]."""
    out, t = [], start
    while t <= end:
        f = feats_at(t)
        if blend:
            w = model_weights_at(t, MARKS)
        else:  # the Phase 1 behaviour: the model of the next mark, alone
            from fairvalue.live import model_label_at
            w = {model_label_at(t, MARKS): 1.0}
        out.append((t, w, f, blended_prediction(MODELS, w, f)))
        t += MIN
    return out


def _cap(prev, cur, blend_minutes):
    """Driver-explained move plus the model gap spread over the blend."""
    (_, w0, f0, _), (_, w1, f1, _) = prev, cur
    labels = set(w0) | set(w1)
    driver = max(abs(MODELS[lb].predict(f1) - MODELS[lb].predict(f0)) for lb in labels)
    gap = max(abs(MODELS[a].predict(f1) - MODELS[b].predict(f1)) for a in labels for b in labels)
    return driver + gap / blend_minutes + 1e-12


@pytest.mark.parametrize("label", list(MARKS))
def test_switch_alone_does_not_step_with_constant_drivers(label):
    feats = {"a": 0.012, "b": -0.008}
    mark = MARKS[label]
    blend_minutes = 9 if label in ("09:50", "09:59") else 15  # 09:59 window sees the end of the 9-min blend
    path = _path(lambda t: feats, mark - 2 * MIN, mark + 20 * MIN)
    moves = [abs(b[3] - a[3]) for a, b in zip(path, path[1:])]
    for a, b in zip(path, path[1:]):
        assert abs(b[3] - a[3]) <= _cap(a, b, blend_minutes)
    if label != "09:59":  # the last mark has no successor
        old = _path(lambda t: feats, mark - 2 * MIN, mark + 20 * MIN, blend=False)
        old_step = max(abs(b[3] - a[3]) for a, b in zip(old, old[1:]))
        assert old_step > 10e-4  # the unblended switch steps by more than 10 bps here
        assert max(moves) <= old_step / blend_minutes + 1e-12


@pytest.mark.parametrize("label", list(MARKS))
def test_per_minute_move_is_capped_by_driver_moves_when_drivers_move(label):
    rng = np.random.default_rng(3)
    mark = MARKS[label]
    blend_minutes = 9 if label in ("09:50", "09:59") else 15  # 09:59 window sees the end of the 9-min blend
    # Drivers jump every minute (worse than hourly bars), so the driver term matters.
    walk = {}
    level = np.array([0.01, -0.005])
    t = mark - 2 * MIN
    while t <= mark + 20 * MIN:
        level = level + rng.normal(0, 0.002, 2)
        walk[t] = {"a": float(level[0]), "b": float(level[1])}
        t += MIN
    path = _path(lambda t: walk[t], mark - 2 * MIN, mark + 20 * MIN)
    for a, b in zip(path, path[1:]):
        assert abs(b[3] - a[3]) <= _cap(a, b, blend_minutes)


# --- engine on the cache -----------------------------------------------------------------

def test_engine_first_minute_after_22_01_is_at_most_a_fifteenth_of_the_gap():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    if not (root / "data" / "hourly_ES_F.csv").exists():
        pytest.skip("needs the data/ cache")
    from oracle.engine import FairPriceEngine
    from oracle.marketdata import MarketData

    engine = FairPriceEngine(MarketData.from_cache(), tickers=["BHP.AX", "CBA.AX"], alphas=(10.0,))
    mark = MARKS["22:00"]
    at_mark, after = engine.compute(mark), engine.compute(mark + MIN)
    for tk in ["BHP.AX", "CBA.AX"]:
        a, b = at_mark[tk], after[tk]
        assert a.model_weights == {"22:00": 1.0}
        assert b.model_weights == pytest.approx({"22:00": 14 / 15, "07:00": 1 / 15})
        # No hourly bar closes between 22:01 and 22:02, so drivers are unchanged and the
        # whole move is the blend: 1/15 of the gap between the two models.
        full = engine.compute(mark + 15 * MIN)[tk].r_hat
        assert b.r_hat - a.r_hat == pytest.approx((full - a.r_hat) / 15, abs=1e-12)
