"""80% prediction bands calibrated on out-of-sample residuals.

For a prediction on day D (one stock, snapshot and method), the calibration pool
is that method's own out-of-sample residuals (actual - pred) at the same
snapshot, realised on days strictly before D and within the last `lookback_days`
trading days. Flagged days are left out. A residual for day d < D is known by the
open of d, which is before every snapshot for D (the earliest, 22:00 Sydney, is on
the evening of prev(D) >= d).

Pool choice: the stock's own residuals if there are at least `min_stock`; else the
residuals of every stock in its group if there are at least `min_group`; else the
in-sample band from the rolling fit is kept (band_source = "insample").

The offsets are empirical quantiles with the split-conformal rank correction: the
lower edge is the floor(q_lo (n+1))-th smallest residual and the upper edge the
ceil(q_hi (n+1))-th, which covers at least q_hi - q_lo on exchangeable data.
"""
import math

import numpy as np
import pandas as pd

from config.universe import BAND_QUANTILES

_EPS = 1e-9


def conformal_offsets(resid: np.ndarray, quantiles: tuple[float, float] = BAND_QUANTILES) -> tuple[float, float]:
    """Lower/upper band offsets from residuals using finite-sample order statistics."""
    r = np.sort(np.asarray(resid, dtype=float))
    n = len(r)
    q_lo, q_hi = quantiles
    k_lo = min(max(math.floor(q_lo * (n + 1) + _EPS), 1), n)
    k_hi = min(max(math.ceil(q_hi * (n + 1) - _EPS), 1), n)
    return float(r[k_lo - 1]), float(r[k_hi - 1])


def calibrate_bands(
    preds: pd.DataFrame,
    groups: dict[str, str],
    min_stock: int,
    min_group: int,
    lookback_days: int,
    quantiles: tuple[float, float] = BAND_QUANTILES,
) -> pd.DataFrame:
    """Replace lo/hi with out-of-sample-calibrated bands.

    `preds` is long: session_date, stock, snapshot, method, pred, lo, hi, actual,
    flagged. Returns a copy with lo_insample/hi_insample (the original band), the
    calibrated lo/hi, band_source (stock / group / insample / none) and n_calib,
    with a fresh RangeIndex.
    """
    out = preds.reset_index(drop=True)
    out["lo_insample"], out["hi_insample"] = out["lo"], out["hi"]
    out["band_source"] = "none"
    out["n_calib"] = 0

    days = np.array(sorted(out["session_date"].unique()))
    day_pos = {d: i for i, d in enumerate(days)}
    group_of = {s: groups.get(s, s) for s in out["stock"].unique()}

    pred = out["pred"].to_numpy(dtype=float)
    actual = out["actual"].to_numpy(dtype=float)
    eligible = np.isfinite(pred) & np.isfinite(actual) & ~out["flagged"].to_numpy(dtype=bool)
    resid_all = actual - pred
    pos_all = out["session_date"].map(day_pos).to_numpy(dtype=int)
    lo = out["lo"].to_numpy(dtype=float).copy()
    hi = out["hi"].to_numpy(dtype=float).copy()
    source = out["band_source"].to_numpy(dtype=object).copy()
    n_calib = np.zeros(len(out), dtype=int)

    for _, g in out.groupby(["snapshot", "method"], sort=False):
        rows = g.index.to_numpy()
        # Sorted (day position, residual) pools per stock and per group.
        pools = {}
        for key_of in (lambda s: ("stock", s), lambda s: ("group", group_of[s])):
            keys = g["stock"].map(key_of)
            for key, idx in g.groupby(keys.to_numpy(), sort=False).groups.items():
                idx = np.asarray(idx)
                idx = idx[eligible[idx]]
                order = np.argsort(pos_all[idx], kind="stable")
                pools[key] = (pos_all[idx][order], resid_all[idx][order])
        for i in rows[np.isfinite(pred[rows])]:
            j = pos_all[i]
            start = j - lookback_days
            stock = out.at[i, "stock"]
            for key, minimum in ((("stock", stock), min_stock), (("group", group_of[stock]), min_group)):
                pos, res = pools.get(key, (np.empty(0, int), np.empty(0)))
                a, b = np.searchsorted(pos, start, side="left"), np.searchsorted(pos, j, side="left")
                if b - a >= minimum:
                    off_lo, off_hi = conformal_offsets(res[a:b], quantiles)
                    lo[i], hi[i] = pred[i] + off_lo, pred[i] + off_hi
                    source[i], n_calib[i] = key[0], b - a
                    break
            else:
                source[i] = "insample"

    out["lo"], out["hi"], out["band_source"], out["n_calib"] = lo, hi, source, n_calib
    return out
