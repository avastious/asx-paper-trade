"""Free, keyless 24/7 prices from Hyperliquid's public info API (trade.xyz builder markets):
live S&P 500, Nikkei 225, KOSPI 200, copper, gold and oil perps. Used by the daytime nowcast
(fairvalue/nowcast.py), because the free ASX price is ~20 minutes late and ES=F on Yahoo
~10 minutes late, while these print in real time while the ASX trades.

Hyperliquid serves only the latest ~5,000 candles per interval, so 5-minute candles are
cached in data/hl5m_<coin>.csv and merged on every fetch: history grows while this runs.
Read only; no account, no key, paper trading only.
"""
import json
import time as _time
import urllib.request

import pandas as pd

from ingest.yahoo import DATA_DIR

INFO_URL = "https://api.hyperliquid.xyz/info"
HL_DRIVERS = ["xyz:SP500", "xyz:JP225", "xyz:KR200", "xyz:COPPER"]


def _post(payload: dict, timeout: float = 20) -> list | dict:
    req = urllib.request.Request(INFO_URL, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https host
        return json.loads(r.read())


def _path(coin: str):
    return DATA_DIR / f"hl5m_{coin.replace(':', '_')}.csv"


def candles_to_series(candles: list[dict]) -> pd.Series:
    """Close prices indexed by candle close time (UTC). Only closed candles are kept by the caller."""
    if not candles:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    idx = pd.to_datetime([int(c["T"]) + 1 for c in candles], unit="ms", utc=True).floor("min")
    return pd.Series([float(c["c"]) for c in candles], index=idx, dtype=float)


def fetch_5m(coin: str, now=None, offline: bool = False, post=_post, days: int = 40) -> pd.Series:
    """Cached 5-minute closes for `coin`, merged with what Hyperliquid has now (unless offline)."""
    path = _path(coin)
    old = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    if path.exists():
        df = pd.read_csv(path, index_col=0)
        old = pd.Series(df["close"].to_numpy(float), index=pd.to_datetime(df.index, utc=True))
    if offline:
        if not len(old):
            raise FileNotFoundError(f"offline: no cached Hyperliquid candles for {coin}")
        return old
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    end = int(now.timestamp() * 1000)
    got = []
    window = 15 * 86_400_000                 # < 5,000 five-minute candles per request
    start = end - days * 86_400_000
    while start < end:
        got += post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "5m", "startTime": start,
                                                       "endTime": min(start + window, end)}}) or []
        start += window
        _time.sleep(0.3)
    new = candles_to_series(got)
    new = new[new.index <= now]              # closed candles only
    merged = pd.concat([old, new])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    path.parent.mkdir(parents=True, exist_ok=True)
    merged.rename("close").rename_axis("close_time_utc").to_csv(path)
    return merged
