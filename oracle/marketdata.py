"""Market data for the live engine: cached daily and hourly bars, live quotes, corporate actions.

Visibility (no look-ahead). Every price has an event time, and the engine only
uses prices whose event time is strictly before `now`:
  - hourly bar: its close_time (start + 1h, capped at the 16:00 New York close for US listings);
  - daily bar of session d: its close at the official-close anchor of d (16:10, or 14:10 on
    early-close days), its open at the start of continuous trading on d;
  - live quote: its as_of time (fetch time minus the free-feed delay).
Dividends and splits are announced in advance, so the amount for an ex-date may be
used before that day's prices exist (CLAUDE.md rule).

Live, the store simply holds less: today's daily bar is only appended once the
session is complete, and intraday prices arrive as delayed quotes.
"""
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

from config.live import LIVE_TICKERS
from config.universe import DAILY_PERIOD, HOURLY_DRIVERS, HOURLY_PERIOD
from ingest.yahoo import DATA_DIR, fetch_daily, fetch_hourly
from session.state import session_times, to_utc

CORPORATE_ACTIONS_FILE = DATA_DIR / "corporate_actions.csv"


@dataclass(frozen=True)
class Quote:
    """A delayed intraday quote for one ASX session (from today's partial daily bar)."""

    price: float              # last (delayed) price
    open: float | None        # today's open print, if Yahoo has it yet
    session_date: date
    as_of: pd.Timestamp       # UTC; fetch time minus the feed delay
    fetched_at: pd.Timestamp  # UTC


class MarketData:
    def __init__(self, daily: dict[str, pd.DataFrame], hourly: dict[str, pd.DataFrame],
                 actions: pd.DataFrame | None = None):
        self.daily = daily
        self.hourly = hourly
        # Manual corporate actions: ticker, ex_date, dividend, split_ratio (overrides the cache).
        self.actions = actions if actions is not None else pd.DataFrame(
            columns=["ticker", "ex_date", "dividend", "split_ratio"])

    @classmethod
    def from_cache(cls, tickers=LIVE_TICKERS, drivers=HOURLY_DRIVERS, actions_file: Path = CORPORATE_ACTIONS_FILE):
        daily = {t: fetch_daily(t, DAILY_PERIOD, offline=True) for t in tickers}
        hourly = {d: fetch_hourly(d, HOURLY_PERIOD, offline=True) for d in drivers}
        return cls(daily, hourly, load_actions(actions_file))

    def copy(self) -> "MarketData":
        return MarketData({k: v.copy() for k, v in self.daily.items()},
                          {k: v.copy() for k, v in self.hourly.items()}, self.actions.copy())

    # --- visibility ---------------------------------------------------------------

    @staticmethod
    def _anchors(ticker: str, bars: pd.DataFrame) -> pd.DatetimeIndex:
        return pd.DatetimeIndex([session_times(d, ticker).anchor for d in bars.index])

    def view(self, now) -> "MarketData":
        """Everything known strictly before `now`: final daily bars and closed hourly bars."""
        now = to_utc(now)
        daily = {tk: bars[self._anchors(tk, bars) < now] for tk, bars in self.daily.items()}
        hourly = {name: bars[bars["close_time"] < now] for name, bars in self.hourly.items()}
        return MarketData(daily, hourly, self.actions)

    def final_close(self, ticker: str, day: date, now) -> float | None:
        bars = self.daily.get(ticker)
        if bars is None or day not in bars.index or not session_times(day, ticker).anchor < to_utc(now):
            return None
        close = float(bars.at[day, "close"])
        return close if close > 0 else None

    def last_final_close(self, ticker: str, before: date, now) -> tuple[date, float] | None:
        """Most recent final close on a session strictly before `before` (fallback when one is missing)."""
        bars = self.daily.get(ticker)
        if bars is None:
            return None
        for day in reversed(bars.index[bars.index < before]):
            close = self.final_close(ticker, day, now)
            if close is not None:
                return day, close
        return None

    def open_print(self, ticker: str, day: date, now, schedule: str) -> float | None:
        """Session `day`'s opening price, if the open has happened before `now` and the store has it."""
        bars = self.daily.get(ticker)
        if bars is None or day not in bars.index:
            return None
        if not session_times(day, ticker, schedule).continuous_start < to_utc(now):
            return None
        value = float(bars.at[day, "open"])
        return value if value > 0 else None

    def last_data_day(self, tickers, before: date) -> date | None:
        days = [bars.index[bars.index < before].max() for tk, bars in self.daily.items()
                if tk in tickers and (bars.index < before).any()]
        return max(days) if days else None

    # --- corporate actions -------------------------------------------------------------

    def corporate_action(self, ticker: str, ex_date: date) -> tuple[float, float, str]:
        """(dividend, split_ratio, source) effective on `ex_date` (announced in advance).

        Manual file first (dividend and split); else the cached daily bar's dividend
        (Yahoo back-adjusts prices for splits, so cached splits are not re-applied).
        """
        manual = self.actions[(self.actions["ticker"] == ticker) & (self.actions["ex_date"] == ex_date)]
        if len(manual):
            row = manual.iloc[-1]
            return float(row["dividend"] or 0.0), float(row["split_ratio"] or 1.0), "manual"
        bars = self.daily.get(ticker)
        if bars is not None and ex_date in bars.index:
            div = float(bars.at[ex_date, "dividends"] or 0.0)
            if div > 0:
                return div, 1.0, "cache"
        return 0.0, 1.0, "none"


def load_actions(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=["ticker", "ex_date", "dividend", "split_ratio"])
    df = pd.read_csv(path)
    df["ex_date"] = pd.to_datetime(df["ex_date"]).dt.date
    for col, default in (("dividend", 0.0), ("split_ratio", 1.0)):
        df[col] = df[col].fillna(default) if col in df else default
    return df[["ticker", "ex_date", "dividend", "split_ratio"]]
