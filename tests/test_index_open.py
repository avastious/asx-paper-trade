"""The ASX 200 open target. Yahoo's ^AXJO "open" is the previous close (the index is computed
before its stocks open), so the index's open is rebuilt from its members' real opens:
cap-weighted mean of their close-to-open log returns, dividend drag carried as index points."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from fairvalue.adjustments import add_close_to_open_targets
from fairvalue.index import index_dividend_points, index_weights, synthetic_index_daily

D = [date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)]


def _daily(opens, closes, divs=(0, 0, 0)):
    return pd.DataFrame({"open": opens, "close": closes, "dividends": list(divs), "splits": [0.0] * 3},
                        index=pd.Index(D, name="session_date"))


def test_weights_are_cap_weights_over_the_given_members():
    w = index_weights(["CBA.AX", "BHP.AX", "^AXJO", "NOPE.AX"])
    assert set(w) == {"CBA.AX", "BHP.AX"}
    assert sum(w.values()) == pytest.approx(1.0)
    assert w["CBA.AX"] > w["BHP.AX"]


def test_synthetic_open_is_the_weighted_member_open_return():
    idx = _daily([8000, 8000, 8100], [8000, 8100, 8200])                    # Yahoo: open == prev close
    a = _daily([10, 10.2, 10.0], [10, 10.0, 10.0])                          # +2% open on day 2, 0 on day 3
    b = _daily([20, 19.6, 20.2], [20, 20.0, 20.0])                          # -2% then +1%
    out = synthetic_index_daily(idx, {"A": a, "B": b}, {"A": 0.75, "B": 0.25})
    r2 = 0.75 * np.log(10.2 / 10) + 0.25 * np.log(19.6 / 20)
    r3 = 0.75 * np.log(10.0 / 10) + 0.25 * np.log(20.2 / 20)
    assert out.loc[D[1], "open"] == pytest.approx(8000 * np.exp(r2))
    assert out.loc[D[2], "open"] == pytest.approx(8100 * np.exp(r3))
    assert list(out["close"]) == [8000, 8100, 8200]                         # closes stay the real index
    t = add_close_to_open_targets(out, prices_already_split_adjusted=True)
    assert t.loc[D[1], "target"] == pytest.approx(r2)


def test_member_dividends_become_index_points_and_the_target_is_dividend_adjusted():
    idx = _daily([8000, 8000, 8100], [8000, 8100, 8200])
    a = _daily([10, 9.8, 10.0], [10, 10.0, 10.0], divs=(0, 0.3, 0))         # ex-div 0.30 on day 2
    b = _daily([20, 20.0, 20.0], [20, 20.0, 20.0])
    w = {"A": 0.5, "B": 0.5}
    out = synthetic_index_daily(idx, {"A": a, "B": b}, w)
    t = add_close_to_open_targets(out, prices_already_split_adjusted=True)
    target = 0.5 * np.log(9.8 / (10 - 0.3)) + 0.5 * 0.0                    # members' adjusted returns
    raw = 0.5 * np.log(9.8 / 10)
    assert t.loc[D[1], "target"] == pytest.approx(target)
    assert t.loc[D[1], "raw_target"] == pytest.approx(raw)
    assert out.loc[D[1], "dividends"] > 0


def test_missing_members_are_reweighted_and_low_coverage_days_dropped():
    idx = _daily([8000, 8000, 8100], [8000, 8100, 8200])
    a = _daily([10, 10.2, 10.0], [10, 10.0, 10.0])
    b = _daily([20, np.nan, 20.2], [20, 20.0, 20.0])                        # B has no open on day 2
    out = synthetic_index_daily(idx, {"A": a, "B": b}, {"A": 0.6, "B": 0.4}, min_weight=0.5)
    assert out.loc[D[1], "open"] == pytest.approx(8000 * 10.2 / 10)         # A alone (60% >= 50%)
    out = synthetic_index_daily(idx, {"A": a, "B": b}, {"A": 0.4, "B": 0.6}, min_weight=0.5)
    assert np.isnan(out.loc[D[1], "open"])                                  # only 40% of the weight


def test_index_dividend_points_for_a_target_day():
    pts = index_dividend_points(8000.0, {"A": (0.3, 10.0), "B": (0.0, 20.0)}, {"A": 0.5, "B": 0.5})
    assert pts == pytest.approx(8000 * (1 - np.exp(0.5 * np.log((10 - 0.3) / 10))))
    assert index_dividend_points(8000.0, {}, {"A": 1.0}) == 0.0
