"""Yahoo Finance download with on-disk caching. Every timestamp becomes UTC on ingest.

Cached files live in data/ as CSV. A cached file is always used if present; the
network is touched only when it is missing (or refresh=True).
"""
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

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


def hourly_bars_from_yahoo(raw: pd.DataFrame) -> pd.DataFrame:
    """Hourly bars indexed by UTC start time, with a close_time column."""
    df = _standard_columns(raw)
    df.index = _utc_index(raw.index)
    df.index.name = "start_utc"
    return with_close_times(df[~df.index.duplicated(keep="last")])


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


def _load_or_fetch(kind: str, ticker: str, period: str, interval: str, refresh: bool) -> pd.DataFrame:
    path = _cache_path(kind, ticker)
    if path.exists() and not refresh:
        raw = pd.read_csv(path, index_col=0)
        raw.index = pd.to_datetime(raw.index, utc=True)  # stored as ISO UTC
        return raw
    raw = _download(ticker, period, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw.set_axis(_utc_index(raw.index)).to_csv(path)
    return raw


def fetch_daily(ticker: str, period: str, refresh: bool = False) -> pd.DataFrame:
    return daily_bars_from_yahoo(_load_or_fetch("daily", ticker, period, "1d", refresh))


def fetch_hourly(ticker: str, period: str, refresh: bool = False) -> pd.DataFrame:
    return hourly_bars_from_yahoo(_load_or_fetch("hourly", ticker, period, "1h", refresh))
