"""Market data for the live engine: cached daily and hourly bars, live quotes, corporate actions.

Visibility (no look-ahead). Every price has an event time, and the engine only
uses prices whose event time is strictly before `now`:
  - hourly bar: its close_time (start + 1h, capped at the 16:00 New York close for US listings);
  - daily bar of session d: its close at the official-close anchor of d (16:10, or 14:10 on
    early-close days), its open at the start of continuous trading on d;
  - live quote: its as_of time (fetch time minus the free-feed delay);
  - xyz perp (Hyperliquid, 24/7): an hourly bar's close_time, a live mid's sample time.
Dividends and splits are announced in advance, so the amount for an ex-date may be
used before that day's prices exist (CLAUDE.md rule).

Live, the store simply holds less: today's daily bar is only appended once the
session is complete, and intraday prices arrive as delayed quotes.
"""
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

from config.live import LIVE_TICKERS, XYZ_LIVE_KEEP_MINUTES, XYZ_OVERNIGHT_DRIVERS
from config.universe import DAILY_PERIOD, HOURLY_PERIOD, LIVE_DRIVERS, LIVE_EXTRA_DRIVERS
from ingest.hyperliquid import XYZ_DRIVERS, fetch_hourly_xyz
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


def _empty_live() -> pd.DataFrame:
    return pd.DataFrame({"close": pd.Series(dtype=float),
                         "close_time": pd.Series(dtype="datetime64[ns, UTC]")})


def load_xyz_cache(coins=None, data_dir: Path = DATA_DIR) -> dict[str, pd.DataFrame]:
    """Cached hourly xyz bars for the overnight drivers; coins without a cache are left out."""
    out = {}
    for coin in (coins if coins is not None else XYZ_DRIVERS.values()):
        try:
            out[coin] = fetch_hourly_xyz(coin, offline=True, data_dir=data_dir)
        except FileNotFoundError:
            pass
    return out


class MarketData:
    def __init__(self, daily: dict[str, pd.DataFrame], hourly: dict[str, pd.DataFrame],
                 actions: pd.DataFrame | None = None, xyz: dict[str, pd.DataFrame] | None = None,
                 xyz_live: dict[str, pd.DataFrame] | None = None):
        self.daily = daily
        self.hourly = hourly
        # Hyperliquid xyz perps: hourly bars (close, close_time) and live mid samples (close, close_time).
        self.xyz = dict(xyz or {})
        self.xyz_live = dict(xyz_live or {})
        # Manual corporate actions: ticker, ex_date, dividend, split_ratio (overrides the cache).
        self.actions = actions if actions is not None else pd.DataFrame(
            columns=["ticker", "ex_date", "dividend", "split_ratio"])

    @classmethod
    def from_cache(cls, tickers=LIVE_TICKERS, drivers=LIVE_DRIVERS, actions_file: Path = CORPORATE_ACTIONS_FILE):
        daily = {t: fetch_daily(t, DAILY_PERIOD, offline=True) for t in tickers}
        hourly = {d: fetch_hourly(d, HOURLY_PERIOD, offline=True) for d in drivers}
        xyz = load_xyz_cache() if XYZ_OVERNIGHT_DRIVERS else {}
        return cls(daily, hourly, load_actions(actions_file), xyz)

    def copy(self) -> "MarketData":
        return MarketData({k: v.copy() for k, v in self.daily.items()},
                          {k: v.copy() for k, v in self.hourly.items()}, self.actions.copy(),
                          {k: v.copy() for k, v in self.xyz.items()},
                          {k: v.copy() for k, v in self.xyz_live.items()})

    def without_xyz(self) -> "MarketData":
        """Same data with the xyz perps removed (the Yahoo-only model, as in Phase 0/1)."""
        return MarketData(self.daily, self.hourly, self.actions)

    def phase0(self) -> "MarketData":
        """Same data with only the original model's drivers (no xyz perps, no extra US prices)."""
        return MarketData(self.daily, {k: v for k, v in self.hourly.items() if k not in LIVE_EXTRA_DRIVERS}, self.actions)

    def add_xyz_mids(self, mids: dict[str, float], at, keep_minutes: float = XYZ_LIVE_KEEP_MINUTES) -> None:
        """Record live xyz mids sampled at `at` (UTC); keeps the last `keep_minutes` of samples."""
        at = to_utc(at)
        cutoff = at - pd.Timedelta(minutes=keep_minutes)
        for coin, price in mids.items():
            try:
                price = float(price)
            except (TypeError, ValueError):
                continue
            if not price > 0:
                continue
            old = self.xyz_live.get(coin, _empty_live())
            row = pd.DataFrame({"close": [price], "close_time": pd.DatetimeIndex([at])})
            new = pd.concat([old[old["close_time"] >= cutoff], row], ignore_index=True)
            self.xyz_live[coin] = new.sort_values("close_time", kind="stable").reset_index(drop=True)

    # --- visibility ---------------------------------------------------------------

    @staticmethod
    def _anchors(ticker: str, bars: pd.DataFrame) -> pd.DatetimeIndex:
        return pd.DatetimeIndex([session_times(d, ticker).anchor for d in bars.index])

    def view(self, now) -> "MarketData":
        """Everything known strictly before `now`: final daily bars and closed hourly bars."""
        now = to_utc(now)
        daily = {tk: bars[self._anchors(tk, bars) < now] for tk, bars in self.daily.items()}
        hourly = {name: bars[bars["close_time"] < now] for name, bars in self.hourly.items()}
        xyz = {name: bars[bars["close_time"] < now] for name, bars in self.xyz.items()}
        live = {name: s[s["close_time"] < now] for name, s in self.xyz_live.items()}
        return MarketData(daily, hourly, self.actions, xyz, live)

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
