"""Dividend and split adjustment of the previous close (written before fairvalue/adjustments.py)."""
import math
from datetime import date

import numpy as np
import pandas as pd
import pytest

from fairvalue.adjustments import add_close_to_open_targets, adjusted_previous_close


def test_ex_date_subtracts_dividend():
    assert adjusted_previous_close(100.0, dividend=1.5) == pytest.approx(98.5)


def test_non_ex_date_unchanged():
    assert adjusted_previous_close(100.0) == 100.0
    # Yahoo uses 0 to mean "no split".
    assert adjusted_previous_close(100.0, dividend=0.0, split_ratio=0.0) == 100.0


def test_split_divides_previous_close():
    assert adjusted_previous_close(100.0, split_ratio=2.0) == pytest.approx(50.0)


def test_split_and_dividend_same_day():
    # The dividend is per post-split share.
    assert adjusted_previous_close(100.0, dividend=0.5, split_ratio=2.0) == pytest.approx(49.5)


def daily(rows):
    df = pd.DataFrame(rows, columns=["session_date", "open", "close", "dividends", "splits"])
    return df.set_index("session_date")


def test_targets_series_with_multiple_dividends():
    d = [date(2026, 2, n) for n in (2, 3, 4, 5, 6)]
    df = daily(
        [
            (d[0], 100.0, 100.0, 0.0, 0.0),
            (d[1], 99.0, 99.5, 1.0, 0.0),   # ex-date, $1.00
            (d[2], 99.0, 99.0, 0.0, 0.0),   # normal day
            (d[3], 98.0, 98.4, 0.6, 0.0),   # second ex-date, $0.60
            (d[4], 98.4, 98.0, 0.0, 0.0),
        ]
    )
    out = add_close_to_open_targets(df)
    assert np.isnan(out.loc[d[0], "target"])
    assert out.loc[d[1], "prev_close"] == 100.0
    assert out.loc[d[1], "adj_prev_close"] == pytest.approx(99.0)
    assert out.loc[d[1], "target"] == pytest.approx(0.0)
    assert out.loc[d[1], "raw_target"] == pytest.approx(math.log(99.0 / 100.0))
    assert out.loc[d[2], "adj_prev_close"] == pytest.approx(99.5)
    assert out.loc[d[2], "target"] == pytest.approx(math.log(99.0 / 99.5))
    assert out.loc[d[3], "adj_prev_close"] == pytest.approx(98.4)
    assert out.loc[d[3], "target"] == pytest.approx(math.log(98.0 / 98.4))
    assert out.loc[d[4], "adj_prev_close"] == pytest.approx(98.4)
    assert list(out["is_ex_div"]) == [False, True, False, True, False]


def test_targets_series_with_split_on_unadjusted_prices():
    d = [date(2026, 2, n) for n in (2, 3)]
    df = daily([(d[0], 100.0, 100.0, 0.0, 0.0), (d[1], 51.0, 50.0, 0.0, 2.0)])
    out = add_close_to_open_targets(df)
    assert out.loc[d[1], "adj_prev_close"] == pytest.approx(50.0)
    assert out.loc[d[1], "target"] == pytest.approx(math.log(51.0 / 50.0))


def test_split_ignored_when_prices_already_split_adjusted():
    # Yahoo back-adjusts OHLC for splits, so the previous close is already in post-split units.
    d = [date(2026, 2, n) for n in (2, 3)]
    df = daily([(d[0], 50.0, 50.0, 0.0, 0.0), (d[1], 51.0, 50.0, 0.25, 2.0)])
    out = add_close_to_open_targets(df, prices_already_split_adjusted=True)
    assert out.loc[d[1], "adj_prev_close"] == pytest.approx(49.75)
