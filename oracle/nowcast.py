"""Live daytime nowcast for the oracle (see fairvalue/nowcast.py and config/live.py).

Once per Sydney day (and at start-up) `fit` refits every stock's model on the previous
NOWCAST_TRAIN_DAYS sessions of free 5-minute bars. Every tick the publisher feeds it live
driver prices (`observe_drivers`) and each new delayed quote (`observe_quote`); `predict`
then carries the delayed quote forward to now: price x exp(model(features)), with the 80%
band from the fit's residuals. No model or not enough live samples -> None (the oracle keeps
the delayed price, as before).
"""
from collections import deque

import numpy as np
import pandas as pd

from config.live import (
    LIVE_RIDGE_ALPHAS, NOWCAST_CV_SPLITS, NOWCAST_DELAY_MINUTES, NOWCAST_DRIVERS, NOWCAST_TRAIN_DAYS,
)
from fairvalue.nowcast import features_at, fit_stock, level_asof
from session.state import is_trading_day, session_times, sydney_date, to_utc

KEEP = pd.Timedelta(hours=3)


def _instants(ticker, days, delay=NOWCAST_DELAY_MINUTES):
    D, out = pd.Timedelta(minutes=delay), []
    for d in days:
        if is_trading_day(d):
            st = session_times(d, ticker)
            out.append(pd.date_range((st.continuous_start + pd.Timedelta(minutes=5)).ceil("5min") + 2 * D,
                                     st.close_auction_start, freq="5min"))
    return pd.DatetimeIndex(np.concatenate(out), tz="UTC") if out else pd.DatetimeIndex([], tz="UTC")


class Nowcaster:
    def __init__(self, drivers=NOWCAST_DRIVERS, delay: float = NOWCAST_DELAY_MINUTES):
        self.drivers = dict(drivers)
        self.cols = list(self.drivers) + ["mom"]
        self.delay = pd.Timedelta(minutes=delay)
        self.models: dict[str, tuple] = {}           # ticker -> (predictor, lo, hi)
        self.fitted_for = None                       # Sydney date the models are for
        self.live: dict[str, pd.Series] = {}         # driver -> recent prices by time
        self.quotes: dict[str, deque] = {}           # ticker -> (as_of, price)

    # --- fitting -----------------------------------------------------------------------
    def fit(self, day, stocks: dict[str, pd.Series], driver_bars: dict[str, pd.Series]) -> int:
        """Fit each stock on the NOWCAST_TRAIN_DAYS sessions before `day`. Returns how many fitted."""
        drv = {n: (driver_bars[n], late) for n, (_, _, late) in self.drivers.items() if n in driver_bars}
        if len(drv) < len(self.drivers):
            return 0
        models = {}
        for tk, s in stocks.items():
            days = sorted({sydney_date(t) for t in s.index if sydney_date(t) < day})[-NOWCAST_TRAIN_DAYS:]
            if len(days) < NOWCAST_TRAIN_DAYS:
                continue
            f = features_at(s, drv, _instants(tk, days, self.delay.total_seconds() / 60)).dropna()
            if len(f) >= 50:
                models[tk] = fit_stock(f, self.cols, LIVE_RIDGE_ALPHAS, NOWCAST_CV_SPLITS)
        self.models, self.fitted_for = models, day
        self.observe_drivers({n: driver_bars[n] for n in self.drivers})   # seed: live samples start now
        return len(models)

    # --- live inputs ---------------------------------------------------------------------
    def observe_drivers(self, prices: dict[str, pd.Series]) -> None:
        """New driver prices: name -> Series of prices indexed by the time each was current."""
        for name, s in prices.items():
            old = self.live.get(name)
            s = s if old is None else pd.concat([old, s])
            s = s[~s.index.duplicated(keep="last")].sort_index()
            self.live[name] = s[s.index >= s.index.max() - KEEP]

    def observe_quote(self, ticker: str, as_of, price: float) -> None:
        q = self.quotes.setdefault(ticker, deque(maxlen=200))
        if not q or q[-1][0] < as_of:
            q.append((to_utc(as_of), float(price)))

    # --- prediction ----------------------------------------------------------------------
    def features(self, ticker: str, now, as_of, price: float) -> dict | None:
        now, as_of = to_utc(now), to_utc(as_of)
        out = {}
        for name, (_, _, late) in self.drivers.items():
            s = self.live.get(name)
            if s is None or not len(s):
                return None
            a, b = level_asof(s, [as_of])[0], level_asof(s, [now - pd.Timedelta(minutes=late)])[0]
            if not (np.isfinite(a) and np.isfinite(b)) or s.index.min() > as_of:
                return None
            out[name] = float(np.log(b) - np.log(a))
        q = self.quotes.get(ticker)
        prev = None
        if q:
            qs = pd.Series([p for _, p in q], index=pd.DatetimeIndex([t for t, _ in q]))
            prev = level_asof(qs, [as_of - self.delay])[0]
        out["mom"] = float(np.log(price) - np.log(prev)) if prev and np.isfinite(prev) and \
            sydney_date(as_of - self.delay) == sydney_date(as_of) else 0.0
        return out

    def predict(self, ticker: str, now, as_of, price: float):
        """(price now, band_lo, band_hi) or None."""
        m = self.models.get(ticker)
        if m is None:
            return None
        feats = self.features(ticker, now, as_of, price)
        if feats is None:
            return None
        model, lo, hi = m
        r = float(model(np.array([[feats[c] for c in self.cols]]))[0])
        return price * np.exp(r), price * np.exp(r + lo), price * np.exp(r + hi)


def fetch_live_drivers(now, drivers=NOWCAST_DRIVERS, yahoo: bool = True, mids: dict | None = None) -> dict[str, pd.Series]:
    """Current driver prices (network): Hyperliquid mids (one request, stamped now; or `mids`
    already fetched this tick) and Yahoo 1-minute bars (stamped by bar close; ES=F arrives
    about 10 minutes late on its own)."""
    import yfinance as yf

    from ingest.hyperliquid import _post

    now = to_utc(now)
    out = {}
    hl = {n: sym for n, (src, sym, _) in drivers.items() if src == "hl"}
    if hl:
        mids = mids if mids is not None else _post({"type": "allMids", "dex": "xyz"})
        for n, sym in hl.items():
            if sym in mids:
                out[n] = pd.Series([float(mids[sym])], index=pd.DatetimeIndex([now]))
    for n, (src, sym, _) in drivers.items():
        if src == "yahoo" and yahoo:
            h = yf.Ticker(sym).history(period="1d", interval="1m")
            if len(h):
                idx = h.index.tz_convert("UTC") + pd.Timedelta(minutes=1)
                s = pd.Series(h["Close"].to_numpy(float), index=idx)
                out[n] = s[s.index <= now]
    return out


def fit_inputs(tickers, offline: bool = False, drivers=NOWCAST_DRIVERS):
    """Free 5-minute bars for the fit (network unless offline; cached either way)."""
    from ingest.hyperliquid import fetch_5m
    from ingest.yahoo import fetch_intraday_5m

    stocks, bars = {}, {}
    for tk in tickers:
        try:
            stocks[tk] = fetch_intraday_5m(tk, refresh=not offline, offline=offline)["close"]
        except Exception:  # noqa: BLE001 - a stock without bars just gets no nowcast
            pass
    for n, (src, sym, _) in drivers.items():
        bars[n] = fetch_5m(sym, offline=offline) if src == "hl" else \
            fetch_intraday_5m(sym, refresh=not offline, offline=offline)["close"]
    return stocks, bars
