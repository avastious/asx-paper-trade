"""Live fair price and oracle: compute_fair_price(now) for every ticker.

The oracle source follows the session state (session/state.py):
  OVERNIGHT, PRE_OPEN, WEEKEND_HOLIDAY  "model": fair price for the next open
  OPENING_AUCTION                       "hold_auction": the fair price at the auction start
  CONTINUOUS                            "asx_nowcast": the delayed quote carried forward to now
                                        (oracle/nowcast.py), when a model and live drivers exist;
                                        else "asx_delayed": the latest delayed quote; with no quote
                                        (cache replay) "asx_open_print": today's open; before
                                        the open print is visible "hold_awaiting_open_print"
  CLOSING_AUCTION                       "hold_last_price": the last quote (or open print)
  HALTED                                "halted_frozen": the last published value

Fair price F = C_adj * exp(r_hat), where C_adj is the previous session's official
close adjusted for a dividend / split effective on the target session, and r_hat
the snapshot model (fairvalue/live.py) applied to driver returns since the anchor.
Overnight and at weekends the US index, copper, gold and oil returns come from
Hyperliquid's 24/7 trade.xyz perps where fresh (config XYZ_OVERNIGHT_DRIVERS), else
from Yahoo. For ^AXJO the "dividend" is the index points its members' dividends going
ex on the target session take off the price index (fairvalue/index.py).
Everything is evaluated from data whose event time is strictly before the
evaluation instant (oracle/marketdata.py), so a cache replay behaves as live.
"""
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from config.live import (
    DRIVER_STALE_AFTER_MINUTES, FUTURES_DAILY_BREAK, LIVE_RIDGE_ALPHAS, LIVE_TICKERS,
    LIVE_TRAIN_WINDOW_DAYS, NEW_YORK_TZ, NOWCAST_HOLD_MAX_MINUTES, OPEN_SCHEDULE, QUOTE_STALE_AFTER_MINUTES, US_EQUITY_CLOSE, US_EQUITY_OPEN,
)
from config.universe import ASX_INDEX, LIVE_EXTRA_DRIVERS, US_LISTINGS
from fairvalue.adjustments import adjusted_previous_close
from fairvalue.index import index_dividend_points, index_weights
from fairvalue.live import (
    ModelSet, band_offsets_at, blended_prediction, extras_in, live_features, model_label_at, model_weights_at, refit,
)
from oracle.marketdata import MarketData, Quote
from session.state import (
    SessionState, live_mark_instants, prev_trading_day, session_state, session_times, sydney_date,
    target_session, to_utc,
)

US_EQUITY_DRIVERS = set(US_LISTINGS.values()) | set(LIVE_EXTRA_DRIVERS)


@dataclass
class FairPrice:
    ticker: str
    now: pd.Timestamp
    state: SessionState
    oracle_source: str
    oracle_price: float | None
    delayed: bool = False
    target_session: date | None = None
    model_label: str | None = None
    model_weights: dict = field(default_factory=dict)
    fair_price: float | None = None
    band_lo: float | None = None
    band_hi: float | None = None
    r_hat: float | None = None
    alpha: float | None = None
    anchor_session: date | None = None
    anchor_time: pd.Timestamp | None = None
    anchor_close: float | None = None
    anchor_close_adj: float | None = None
    anchor_provisional: bool = False
    dividend: float = 0.0
    split_ratio: float = 1.0
    dividend_source: str = "none"
    drivers_asof: dict = field(default_factory=dict)
    stale: dict = field(default_factory=dict)
    flags: list = field(default_factory=list)
    delayed_price: float | None = None        # the free ~20-minute-delayed ASX price, in the day session

    def to_dict(self) -> dict:
        def conv(v):
            if isinstance(v, pd.Timestamp):
                return v.isoformat()
            if isinstance(v, date):
                return v.isoformat()
            if isinstance(v, SessionState):
                return v.value
            if isinstance(v, float) and not np.isfinite(v):
                return None
            if isinstance(v, dict):
                return {k: conv(x) for k, x in v.items()}
            if isinstance(v, list):
                return [conv(x) for x in v]
            return v

        return {k: conv(v) for k, v in asdict(self).items()}


def market_should_be_open(driver: str, ts: pd.Timestamp) -> bool:
    """Rough trading hours of a driver at UTC instant `ts` (New York clock via zoneinfo)."""
    if driver.startswith("xyz:"):      # Hyperliquid trade.xyz perps trade 24/7
        return True
    ny = to_utc(ts).tz_convert(NEW_YORK_TZ)
    wd, t = ny.weekday(), ny.time()
    if driver in US_EQUITY_DRIVERS:
        return wd < 5 and US_EQUITY_OPEN <= t < US_EQUITY_CLOSE
    brk_start, brk_end = FUTURES_DAILY_BREAK
    if wd == 5 or (wd == 6 and t < brk_end) or (wd == 4 and t >= brk_start):
        return False
    return not (brk_start <= t < brk_end)


def driver_stale(driver: str, asof: pd.Timestamp | None, now: pd.Timestamp) -> bool:
    limit = pd.Timedelta(minutes=DRIVER_STALE_AFTER_MINUTES)
    if not (market_should_be_open(driver, now) and market_should_be_open(driver, now - limit)):
        return False
    return asof is None or now - asof > limit


class FairPriceEngine:
    def __init__(
        self,
        data: MarketData,
        tickers=LIVE_TICKERS,
        alphas=LIVE_RIDGE_ALPHAS,
        schedule: str = OPEN_SCHEDULE,
        quotes: dict[str, Quote] | None = None,
        halted=frozenset(),
        frozen: dict[str, float] | None = None,
        model_dir: Path | None = None,
        train_window: int = LIVE_TRAIN_WINDOW_DAYS,
    ):
        self.data = data
        self.tickers = list(tickers)
        self.alphas = tuple(alphas)
        self.train_window = int(train_window)
        self.schedule = schedule
        self.quotes = dict(quotes or {})
        self.nowcaster = None
        self.nowcast_hold: dict[str, tuple[float, pd.Timestamp]] = {}   # set by the publisher                       # oracle/nowcast.Nowcaster, live only
        self.halted = set(halted)
        self.frozen = dict(frozen or {})
        self.model_dir = model_dir
        self._models: dict[tuple, ModelSet] = {}
        self._oos_cache: dict = {}

    # --- models -------------------------------------------------------------------

    def models_for(self, target: date, at) -> ModelSet:
        """Models for `target` fitted on what is known at `at` (refit when new daily data lands)."""
        key = (target, self.data.last_data_day(self.tickers, target))
        if key not in self._models:
            view = self.data.view(at)
            ms = refit(view.daily, view.hourly, target, self.tickers, self.alphas, window=self.train_window,
                       oos_cache=self._oos_cache)
            self._models[key] = ms
            if self.model_dir is not None:
                self.model_dir.mkdir(parents=True, exist_ok=True)
                path = self.model_dir / f"models_{target.isoformat()}.json"
                path.write_text(json.dumps(ms.to_dict(), indent=1), encoding="utf-8")
        return self._models[key]

    # --- evaluation -----------------------------------------------------------------

    def _anchor(self, tk: str, prev: date, at: pd.Timestamp, fp: FairPrice) -> float | None:
        close = self.data.final_close(tk, prev, at)
        if close is not None:
            return close
        q = self.quotes.get(tk)
        if q is not None and q.session_date == prev and q.as_of < at:
            fp.anchor_provisional = True
            fp.flags.append("anchor_provisional_last_quote")
            return q.price
        last = self.data.last_final_close(tk, prev, at)
        if last is None:
            return None
        fp.flags.append(f"anchor_stale_using_{last[0].isoformat()}")
        return last[1]

    def _model_value(self, tk: str, target: date, at: pd.Timestamp, fp: FairPrice) -> None:
        """Fill the model fields of `fp` with the fair price for `target` evaluated at `at`."""
        prev = prev_trading_day(target)
        anchor_time = session_times(prev, tk, self.schedule).anchor
        fp.target_session, fp.anchor_session, fp.anchor_time = target, prev, anchor_time
        close = self._anchor(tk, prev, at, fp)
        if close is None:
            fp.flags.append("no_anchor_close")
            return
        if tk == ASX_INDEX:
            div, split, source = self._index_dividend(target, prev, close, at)
        else:
            div, split, source = self.data.corporate_action(tk, target)
        fp.dividend, fp.split_ratio, fp.dividend_source = div, split, source
        fp.anchor_close = close
        fp.anchor_close_adj = adjusted_previous_close(close, div, split)
        models = self.models_for(target, at).models.get(tk)
        if not models:
            fp.flags.append("no_model")
            return
        marks = live_mark_instants(target, prev)
        label = model_label_at(at, marks)
        model = models[label]
        feats, asof = live_features(self.data.hourly, anchor_time, at, US_LISTINGS.get(tk),
                                    xyz=self.data.xyz, xyz_live=self.data.xyz_live,
                                    extra=extras_in(tk, self.data.hourly))
        bad = [k for k, v in feats.items() if not np.isfinite(v)]
        if bad:
            fp.flags.append("missing_driver_data:" + ",".join(bad))
            feats = {k: (v if np.isfinite(v) else 0.0) for k, v in feats.items()}
        weights = {lb: w for lb, w in model_weights_at(at, marks).items() if lb in models}
        if label not in weights:  # a blend partner is missing: incoming model alone
            weights = {label: 1.0}
        total = sum(weights.values())
        weights = {lb: w / total for lb, w in weights.items()}
        fp.model_label, fp.alpha, fp.model_weights = label, model.alpha, weights
        fp.r_hat = blended_prediction(models, weights, feats)
        lo, hi = band_offsets_at(at, anchor_time, marks, {lb: (m.band_lo, m.band_hi) for lb, m in models.items()})
        fp.fair_price = fp.anchor_close_adj * float(np.exp(fp.r_hat))
        fp.band_lo = fp.anchor_close_adj * float(np.exp(fp.r_hat + lo))
        fp.band_hi = fp.anchor_close_adj * float(np.exp(fp.r_hat + hi))
        fp.drivers_asof = asof
        fp.stale = {name: driver_stale(name, ts, fp.now) for name, ts in asof.items()}
        if any(fp.stale.values()):
            fp.flags.append("stale_drivers:" + ",".join(k for k, v in fp.stale.items() if v))

    def _index_dividend(self, target: date, prev: date, index_close: float, at) -> tuple[float, float, str]:
        """Index points the members' dividends going ex on `target` take off ^AXJO at the open
        (the price index drops by them; the model predicts the dividend-adjusted move)."""
        weights = index_weights([t for t in self.tickers if t != ASX_INDEX])
        actions, sources = {}, set()
        for tk, w in weights.items():
            div, _, src = self.data.corporate_action(tk, target)
            close = self.data.final_close(tk, prev, at)
            if div > 0 and close:
                actions[tk] = (div, close)
                sources.add(src)
        points = index_dividend_points(index_close, actions, weights)
        return points, 1.0, ("members_" + "_".join(sorted(sources))) if actions else "none"

    def _nowcast_fitting(self, day: date) -> bool:
        return self.nowcaster is not None and self.nowcaster.fitted_for != day

    def _hold_value(self, tk: str, now: pd.Timestamp) -> float | None:
        h = self.nowcast_hold.get(tk)
        if h is None or now - h[1] > pd.Timedelta(minutes=NOWCAST_HOLD_MAX_MINUTES):
            return None
        return h[0]

    def _fresh_quote(self, tk: str, day: date, now: pd.Timestamp) -> Quote | None:
        q = self.quotes.get(tk)
        if q is None or q.session_date != day or not q.as_of < now:
            return None
        return q

    def compute_one(self, tk: str, now) -> FairPrice:
        now = to_utc(now)
        state = session_state(now, tk, self.schedule, self.halted)
        fp = FairPrice(ticker=tk, now=now, state=state, oracle_source="", oracle_price=None)
        today = sydney_date(now)

        if state is SessionState.HALTED:
            fp.oracle_source = "halted_frozen"
            fp.oracle_price = self.frozen.get(tk)
            if fp.oracle_price is None:
                fp.flags.append("halted_without_frozen_value")
            return fp

        if state in (SessionState.OVERNIGHT, SessionState.PRE_OPEN, SessionState.WEEKEND_HOLIDAY):
            self._model_value(tk, target_session(now, tk, self.schedule), now, fp)
            fp.oracle_source, fp.oracle_price = "model", fp.fair_price
            return fp

        if state is SessionState.OPENING_AUCTION:
            self._model_value(tk, today, session_times(today, tk, self.schedule).auction_start, fp)
            fp.oracle_source, fp.oracle_price = "hold_auction", fp.fair_price
            return fp

        # CONTINUOUS or CLOSING_AUCTION: the real (delayed) ASX price.
        quote = self._fresh_quote(tk, today, now)
        open_print = self.data.open_print(tk, today, now, self.schedule)
        holding = state is SessionState.CLOSING_AUCTION
        warm_hold = None if holding or self.nowcaster is None else self._hold_value(tk, now)
        if quote is None and warm_hold is not None:
            # just restarted, this stock's delayed price not fetched yet: hold the last nowcast
            fp.oracle_source, fp.oracle_price = "hold_nowcast_fitting", warm_hold
            fp.flags.append("nowcast_warming_up")
        elif quote is not None:
            fp.oracle_source = "hold_last_price" if holding else "asx_delayed"
            fp.oracle_price, fp.delayed = quote.price, True
            fp.delayed_price = quote.price
            nc = None if holding or self.nowcaster is None else self.nowcaster.predict(tk, now, quote.as_of, quote.price)
            if nc is not None:      # carry the delayed price forward to now (oracle/nowcast.py)
                fp.oracle_source = "asx_nowcast"
                fp.oracle_price = fp.fair_price = float(nc[0])
                fp.band_lo, fp.band_hi = float(nc[1]), float(nc[2])
            elif self._nowcast_fitting(today) and warm_hold is not None:
                # models still being fitted after a restart: hold the last nowcast, don't jump to the raw price
                fp.oracle_source, fp.oracle_price = "hold_nowcast_fitting", warm_hold
                fp.flags.append("nowcast_fitting")
            if now - quote.as_of > pd.Timedelta(minutes=QUOTE_STALE_AFTER_MINUTES):
                fp.flags.append("quote_stale")
                fp.stale["asx_quote"] = True
        elif open_print is not None:
            fp.oracle_source = "hold_last_price" if holding else "asx_open_print"
            fp.oracle_price, fp.delayed = open_print, True
            fp.flags.append("no_intraday_quote_using_open")
        else:
            self._model_value(tk, today, session_times(today, tk, self.schedule).auction_start, fp)
            fp.oracle_source = "hold_awaiting_open_print"
            fp.oracle_price = fp.fair_price
        return fp

    def compute(self, now) -> dict[str, FairPrice]:
        return {tk: self.compute_one(tk, now) for tk in self.tickers}


def compute_fair_price(now, data: MarketData | None = None, **engine_kwargs) -> dict[str, FairPrice]:
    """One-shot convenience wrapper: build an engine on `data` (default: the cache) and compute at `now`."""
    return FairPriceEngine(data or MarketData.from_cache(), **engine_kwargs).compute(now)
