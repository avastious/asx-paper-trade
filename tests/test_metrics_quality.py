"""Metrics and data-quality flags on tiny synthetic inputs."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from backtest.metrics import evaluate
from ingest.quality import flag_suspicious_opens


def test_evaluate_basic_metrics():
    actual = np.array([0.01, -0.02, 0.0, 0.005])
    pred = np.array([0.005, -0.01, 0.001, 0.0])
    m = evaluate(actual, pred, pred - 0.008, pred + 0.008)  # 1 of 4 errors exceeds 80 bps
    assert m["n"] == 4
    assert m["mae_bps"] == pytest.approx(np.mean([50, 100, 10, 50]))
    assert m["rmse_bps"] == pytest.approx(np.sqrt(np.mean(np.square([50, 100, 10, 50]))))
    assert m["r2_vs_zero"] == pytest.approx(1 - np.sum((actual - pred) ** 2) / np.sum(actual**2))
    # Actual-zero and predicted-zero days are excluded from the hit rate.
    assert m["n_hit_eval"] == 2 and m["hit_rate"] == 1.0
    assert m["n_actual_zero"] == 1 and m["n_pred_zero"] == 1
    assert m["coverage_80"] == pytest.approx(0.75)


def test_zero_prediction_has_zero_r2_and_no_hit_rate():
    actual = np.array([0.01, -0.02])
    m = evaluate(actual, np.zeros(2), np.full(2, -0.03), np.full(2, 0.03))
    assert m["r2_vs_zero"] == 0.0
    assert np.isnan(m["hit_rate"])


def test_quality_flags():
    days = [date(2026, 3, d) for d in (2, 3, 4, 5, 6)]
    df = pd.DataFrame(
        {
            "open": [100.0, 101.0, 105.0, 99.0, 99.0],
            "high": [101.0, 102.0, 104.0, 100.0, 100.0],
            "low": [99.0, 100.0, 103.0, 98.0, 95.0],
            "close": [100.0, 101.5, 103.5, 99.0, 96.0],
            "volume": [10, 10, 10, 0, 10],
        },
        index=days,
    )
    f = flag_suspicious_opens(df, big_move=0.02)
    assert list(f["flag_open_outside_range"]) == [False, False, True, False, False]
    assert list(f["flag_zero_volume"]) == [False, False, False, True, False]
    # 6 Mar: open equals previous close (99) on a ~3% down day.
    assert list(f["flag_open_eq_prev_close_big_move"]) == [False, False, False, False, True]
    assert list(f["flagged"]) == [False, False, True, True, True]
