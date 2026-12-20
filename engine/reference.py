"""The market's reference for each stock: the Phase 1 oracle price and its current
one-sigma uncertainty sigma_i(t) (a relative, log-return sigma). See config/market.py.

Bots quote around the reference price and size their spread from sigma; the
exchange's price band is a multiple of sigma around the price.
"""
import math
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from config.live import ASX_FREE_DELAY_MINUTES
from config.market import (
    CONTINUOUS_SESSION_MINUTES, DAYTIME_VOL_LOOKBACK_DAYS, HALT_SIGMA_MULT, SIGMA_FLOOR_BPS,
)
from session.state import SessionState, to_utc

Z80 = 1.2815515655446004   # standard normal 90% quantile: an 80% two-sided band is +-Z80 sigma


@dataclass(frozen=True)
class Reference:
    ticker: str
    now: pd.Timestamp
    state: SessionState
    price: float
    sigma: float
    source: str          # "band" (Phase 1 band), "daytime" (delayed-price vol) or "halted"


def sigma_from_band(band_lo: float, band_hi: float) -> float:
    """One-sigma log uncertainty implied by an 80% band, treated as normal in log price."""
    return (math.log(band_hi) - math.log(band_lo)) / (2 * Z80)


def daytime_sigma(closes: pd.Series, day: date, lookback: int = DAYTIME_VOL_LOOKBACK_DAYS,
                  delay_minutes: float = ASX_FREE_DELAY_MINUTES,
                  session_minutes: float = CONTINUOUS_SESSION_MINUTES,
                  floor_bps: float = SIGMA_FLOOR_BPS) -> float:
    """Uncertainty of a delayed daytime price: trailing daily vol (closes strictly before
    `day`) scaled to the feed delay."""
    past = closes[closes.index < day].astype(float)
    past = past[past > 0].iloc[-(lookback + 1):]
    rets = np.diff(np.log(past.to_numpy()))
    vol = float(np.std(rets, ddof=1)) if len(rets) >= 2 else 0.0
    return max(vol * math.sqrt(delay_minutes / session_minutes), floor_bps / 1e4)


def _get(rec, key):
    return rec.get(key) if isinstance(rec, dict) else getattr(rec, key, None)


def reference_from_record(rec, day_sigma: float, floor_bps: float = SIGMA_FLOOR_BPS) -> Reference | None:
    """Reference from a Phase 1 record (a FairPrice or its dict / history line)."""
    price = _get(rec, "oracle_price")
    if price is None or not np.isfinite(price) or price <= 0:
        return None
    state = SessionState(_get(rec, "state"))
    lo, hi, fair = _get(rec, "band_lo"), _get(rec, "band_hi"), _get(rec, "fair_price")
    if state is SessionState.HALTED:
        sigma, source = day_sigma * HALT_SIGMA_MULT, "halted"
    elif fair is not None and lo is not None and hi is not None and 0 < lo < hi:
        sigma, source = sigma_from_band(lo, hi), "band"
    else:
        sigma, source = day_sigma, "daytime"
    now = _get(rec, "now")
    return Reference(ticker=_get(rec, "ticker"), now=to_utc(pd.Timestamp(now)), state=state, price=float(price),
                     sigma=max(float(sigma), floor_bps / 1e4), source=source)
