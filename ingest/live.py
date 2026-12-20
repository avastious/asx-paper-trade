"""Incremental Yahoo updates for the live service.

Only new bars are fetched (from a little before the last cached bar) and merged
into the data/ cache; nothing already cached is re-downloaded in bulk. Bars that
are still in progress are never written: an hourly bar is written once its close
time has passed, and a daily bar once its session is final (the official close
plus FINAL_DAILY_FETCH_AFTER_MINUTES). Today's partial daily bar becomes a delayed
Quote instead. Refetched overlapping rows replace the cached ones, so a value
Yahoo revises within the overlap is corrected.
"""
from pathlib import Path

import numpy as np
import pandas as pd

from config.live import (
    ASX_FREE_DELAY_MINUTES, BAR_FETCH_GRACE_SECONDS, DRIVER_FETCH_EVERY_MINUTES,
    FINAL_DAILY_FETCH_AFTER_MINUTES, OPEN_SCHEDULE, QUOTE_FETCH_EVERY_MINUTES,
)
from config.universe import HOURLY_SESSION_CLOSE
from ingest.yahoo import DATA_DIR, _cache_path, _utc_index, daily_bars_from_yahoo, hourly_bars_from_yahoo
from oracle.marketdata import Quote
from session.state import SYDNEY, is_trading_day, prev_trading_day, session_times, sydney_date, to_utc

HOURLY_OVERLAP = pd.Timedelta(days=1)
DAILY_OVERLAP = pd.Timedelta(days=5)
NO_CACHE_LOOKBACK = pd.Timedelta(days=7)


class YahooFetcher:
    """Thin yfinance wrapper (free, no key). Returns Yahoo's raw tz-aware frames."""

    def _history(self, ticker: str, start: pd.Timestamp, interval: str) -> pd.DataFrame:
        import yfinance as yf

        raw = yf.Ticker(ticker).history(start=start.strftime("%Y-%m-%d"), interval=interval,
                                        auto_adjust=False, actions=True)
        if raw is None or raw.empty:
            raise RuntimeError(f"Yahoo returned no {interval} data for {ticker} since {start.date()}")
        return raw

    def hourly(self, ticker: str, start: pd.Timestamp) -> pd.DataFrame:
        return self._history(ticker, start, "1h")

    def daily(self, ticker: str, start: pd.Timestamp) -> pd.DataFrame:
        return self._history(ticker, start, "1d")


class IncrementalUpdater:
    def __init__(self, fetcher, data_dir: Path = DATA_DIR, schedule: str = OPEN_SCHEDULE):
        self.fetcher = fetcher
        self.data_dir = Path(data_dir)
        self.schedule = schedule

    def _path(self, kind: str, ticker: str) -> Path:
        return self.data_dir / _cache_path(kind, ticker).name

    def _read(self, kind: str, ticker: str) -> pd.DataFrame | None:
        path = self._path(kind, ticker)
        if not path.exists():
            return None
        raw = pd.read_csv(path, index_col=0)
        raw.index = pd.to_datetime(raw.index, utc=True)
        return raw

    def _write(self, kind: str, ticker: str, raw: pd.DataFrame, index_name: str) -> None:
        path = self._path(kind, ticker)
        path.parent.mkdir(parents=True, exist_ok=True)
        out = raw.copy()
        out.index.name = index_name
        tmp = path.with_suffix(".tmp")
        out.to_csv(tmp)
        tmp.replace(path)

    @staticmethod
    def _merge(cached: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
        new = new.set_axis(_utc_index(new.index))
        if cached is not None:
            new = new.reindex(columns=cached.columns)
            merged = pd.concat([cached, new])
        else:
            merged = new
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        return merged

    def _start(self, cached: pd.DataFrame | None, now: pd.Timestamp, overlap: pd.Timedelta) -> pd.Timestamp:
        return (cached.index.max() - overlap) if cached is not None and len(cached) else now - NO_CACHE_LOOKBACK

    def update_hourly(self, ticker: str, now) -> pd.DataFrame:
        """Fetch new hourly bars, append the closed ones to the cache, return the parsed bars."""
        now = to_utc(now)
        cached = self._read("hourly", ticker)
        new = self.fetcher.hourly(ticker, self._start(cached, now, HOURLY_OVERLAP))
        merged = self._merge(cached, new)
        session_close = HOURLY_SESSION_CLOSE.get(ticker)
        parsed = hourly_bars_from_yahoo(merged, session_close)
        closed = (parsed["close_time"] <= now).to_numpy()
        merged = merged.loc[parsed.index[closed]]
        self._write("hourly", ticker, merged, "Datetime")
        return parsed[closed]

    def _final_after(self, day, ticker: str) -> pd.Timestamp:
        return session_times(day, ticker, self.schedule).anchor + pd.Timedelta(minutes=FINAL_DAILY_FETCH_AFTER_MINUTES)

    def update_daily(self, ticker: str, now) -> tuple[pd.DataFrame, Quote | None]:
        """Fetch recent daily bars; append final sessions to the cache; today's partial bar -> Quote."""
        now = to_utc(now)
        cached = self._read("daily", ticker)
        new = self.fetcher.daily(ticker, self._start(cached, now, DAILY_OVERLAP))
        new = new.set_axis(_utc_index(new.index))
        days = np.array([ts.tz_convert(SYDNEY).date() for ts in new.index])
        today = sydney_date(now)
        final = np.array([d < today or (d == today and now >= self._final_after(d, ticker)) for d in days])
        quote = None
        partial = new[(days == today) & ~final]
        if len(partial) and is_trading_day(today):
            row = partial.iloc[-1]
            price, open_ = float(row.get("Close", np.nan)), float(row.get("Open", np.nan))
            opened = now >= session_times(today, ticker, self.schedule).continuous_start
            if opened and np.isfinite(price) and price > 0 and np.isfinite(open_) and open_ > 0:
                quote = Quote(price=price, open=open_, session_date=today,
                              as_of=now - pd.Timedelta(minutes=ASX_FREE_DELAY_MINUTES), fetched_at=now)
        merged = self._merge(cached, new[final]) if final.any() or cached is None else cached
        if len(merged):
            self._write("daily", ticker, merged, "Date")
        return daily_bars_from_yahoo(merged) if len(merged) else daily_bars_from_yahoo(new.iloc[:0]), quote


# --- schedule --------------------------------------------------------------------------

def drivers_due(now, last_fetch) -> bool:
    """Hourly drivers are due every DRIVER_FETCH_EVERY_MINUTES, and once a bar boundary
    (:00 or :30 UTC) plus a grace period has passed since the last fetch."""
    now = to_utc(now)
    if last_fetch is None:
        return True
    if now - last_fetch >= pd.Timedelta(minutes=DRIVER_FETCH_EVERY_MINUTES):
        return True
    grace = pd.Timedelta(seconds=BAR_FETCH_GRACE_SECONDS)
    boundary = (now - grace).floor("30min")
    return boundary + grace > last_fetch


def latest_final_session(now, ticker: str = "", schedule: str = OPEN_SCHEDULE):
    """The most recent ASX session whose daily bar should be final by `now`."""
    now = to_utc(now)
    day = sydney_date(now)
    if is_trading_day(day):
        final_at = session_times(day, ticker, schedule).anchor + pd.Timedelta(minutes=FINAL_DAILY_FETCH_AFTER_MINUTES)
        if now >= final_at:
            return day
    return prev_trading_day(day)


def daily_due(now, last_fetch, have_latest_final: bool, schedule: str = OPEN_SCHEDULE) -> bool:
    """Daily bars / quotes: every QUOTE_FETCH_EVERY_MINUTES from the open until today's final
    bar is in, and every QUOTE_FETCH_EVERY_MINUTES while any final bar is missing (catch-up)."""
    now = to_utc(now)
    period_passed = last_fetch is None or now - last_fetch >= pd.Timedelta(minutes=QUOTE_FETCH_EVERY_MINUTES)
    if not period_passed:
        return False
    if not have_latest_final:
        return True
    day = sydney_date(now)
    if not is_trading_day(day):
        return False
    t = session_times(day, "", schedule)
    return t.auction_start <= now < t.anchor + pd.Timedelta(minutes=FINAL_DAILY_FETCH_AFTER_MINUTES)
