"""Daytime nowcast: the ASX price now, from the ~20-minute-delayed free price carried forward
with what is visible now. See config/live.py (NOWCAST_*) and reports/nowcast_notes.md.

Target and features for a target instant t (log returns; a price at an instant is the last bar
closing at or before it, so nothing after t is used, and nothing of the stock after t - D):
  y        = log S(t) - log S(t - D)                      what the nowcast must add
  <driver> = log X(t - L_x) - log X(t - D)                each driver x, visible L_x late
  mom      = log S(t - D) - log S(t - 2D)                 the stock's own last delayed move
"""
import numpy as np
import pandas as pd

from config.live import NOWCAST_DELAY_MINUTES


def level_asof(series: pd.Series, instants) -> np.ndarray:
    """Last value whose close time is at or before each instant (NaN if none)."""
    idx = pd.DatetimeIndex(instants)
    pos = series.index.searchsorted(idx, side="right") - 1
    vals = series.to_numpy(dtype=float)
    return np.where(pos >= 0, vals[np.clip(pos, 0, None)], np.nan)


def features_at(stock: pd.Series, drivers: dict[str, tuple[pd.Series, float]], instants,
                delay=NOWCAST_DELAY_MINUTES) -> pd.DataFrame:
    """drivers: name -> (close series, minutes late). Returns y, one column per driver, mom, delayed."""
    t = pd.DatetimeIndex(instants)
    D = pd.Timedelta(minutes=delay)
    lg = np.log
    s_now, s_d, s_2d = (level_asof(stock, t - k) for k in (pd.Timedelta(0), D, 2 * D))
    out = {"y": lg(s_now) - lg(s_d)}
    for name, (series, late) in drivers.items():
        lag = pd.Timedelta(minutes=late)
        out[name] = lg(level_asof(series, t - lag)) - lg(level_asof(series, t - D)) if lag < D else 0.0
    out["mom"] = lg(s_d) - lg(s_2d)
    out["delayed"] = s_d
    return pd.DataFrame(out, index=t)


def fit_stock(f: pd.DataFrame, cols, alphas, n_splits: int):
    """Ridge (alpha by walk-forward CV) on feature rows `f` (y + cols). Returns (predictor, lo, hi)
    where lo/hi are the 80% residual offsets on those rows."""
    from fairvalue.bands import conformal_offsets
    from fairvalue.model import ridge_cv_fitter

    y = f["y"].to_numpy()
    model = ridge_cv_fitter(alphas, n_splits)(f[list(cols)].to_numpy(), y)
    lo, hi = conformal_offsets(y - model(f[list(cols)].to_numpy()))
    return model, lo, hi
