"""Yahoo Finance download with on-disk caching. Every timestamp becomes UTC on ingest.

Cached files live in data/ as CSV. A cached file is always used if present; the
network is touched only when it is missing (or refresh=True); with offline=True a
missing file raises instead of downloading.
"""
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from config.universe import HOURLY_SESSION_CLOSE
from fairvalue.features import with_close_times

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SYDNEY = ZoneInfo("Australia/Sydney")

_RENAME = {
    "Open": "open", "High": "high", "Low": "low", "Close": "close",
    "Volume": "volume", "Dividends": "dividends", "Stock Splits": "splits",
}


def _utc_index(index: pd.Index) -> pd.DatetimeIndex:
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None:
        raise ValueError("Yahoo timestamps must be tz-aware; refusing naive datetimes")
    return index.tz_convert("UTC")


def _standard_columns(raw: pd.DataFrame) -> pd.DataFrame:
    df = raw.rename(columns=_RENAME)
    for col in ("dividends", "splits"):
        if col not in df:
            df[col] = 0.0
    return df[[c for c in _RENAME.values() if c in df]]


def hourly_bars_from_yahoo(raw: pd.DataFrame, session_close: tuple[str, time] | None = None) -> pd.DataFrame:
    """Hourly bars indexed by UTC start time, with a close_time column.

    session_close: (IANA zone, local close time) for instruments whose last bar of
    the day is cut short by the session close (US listings); None for futures/FX.
    """
    df = _standard_columns(raw)
    df.index = _utc_index(raw.index)
    df.index.name = "start_utc"
    return with_close_times(df[~df.index.duplicated(keep="last")], session_close)


def daily_bars_from_yahoo(raw: pd.DataFrame) -> pd.DataFrame:
    """Daily ASX bars indexed by Sydney session date, keeping the UTC bar start."""
    df = _standard_columns(raw)
    starts = _utc_index(raw.index)
    df["bar_start_utc"] = starts
    df.index = pd.Index([ts.astimezone(SYDNEY).date() for ts in starts], name="session_date")
    return df[~df.index.duplicated(keep="last")].sort_index()


def _cache_path(kind: str, ticker: str) -> Path:
    safe = ticker.replace("^", "IDX_").replace("=", "_").replace(".", "_")
    return DATA_DIR / f"{kind}_{safe}.csv"


def _download(ticker: str, period: str, interval: str) -> pd.DataFrame:
    import yfinance as yf

    raw = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=False, actions=True)
    if raw.empty:
        raise RuntimeError(f"Yahoo returned no data for {ticker} ({interval})")
    return raw


def _load_or_fetch(
    kind: str, ticker: str, period: str, interval: str, refresh: bool, offline: bool = False
) -> pd.DataFrame:
    path = _cache_path(kind, ticker)
    if path.exists() and not refresh:
        raw = pd.read_csv(path, index_col=0)
        raw.index = pd.to_datetime(raw.index, utc=True)  # stored as ISO UTC
        return raw
    if offline:
        raise FileNotFoundError(f"offline mode: no cached {kind} data for {ticker} at {path}")
    raw = _download(ticker, period, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw.set_axis(_utc_index(raw.index)).to_csv(path)
    return raw


def fetch_daily(ticker: str, period: str, refresh: bool = False, offline: bool = False) -> pd.DataFrame:
    return daily_bars_from_yahoo(_load_or_fetch("daily", ticker, period, "1d", refresh, offline))


def fetch_hourly(ticker: str, period: str, refresh: bool = False, offline: bool = False) -> pd.DataFrame:
    """Hourly bars; US listings get their last bar of the day capped at the 16:00 New York close."""
    raw = _load_or_fetch("hourly", ticker, period, "1h", refresh, offline)
    return hourly_bars_from_yahoo(raw, HOURLY_SESSION_CLOSE.get(ticker))


def fetch_intraday_5m(ticker: str, refresh: bool = False, offline: bool = False) -> pd.DataFrame:
    """5-minute bars (Yahoo keeps about 60 days), indexed by bar *close* time in UTC, column close.
    Yahoo labels a bar by its start, so close time = start + 5 minutes."""
    raw = _load_or_fetch("m5", ticker, "60d", "5m", refresh, offline)
    out = pd.DataFrame({"close": raw["Close"].astype(float)})
    out.index = _utc_index(raw.index) + pd.Timedelta(minutes=5)
    out.index.name = "close_time_utc"
    return out[~out.index.duplicated(keep="last")].dropna().sort_index()
