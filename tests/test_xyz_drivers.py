"""Hyperliquid trade.xyz 24/7 perps as overnight drivers: hourly ingestion (UTC, keyed by
start with close_time = start + 1h, open candles dropped) and the extended driver return
(Yahoo up to its last closed bar, then the xyz move since that bar's close), with no look-ahead."""
import numpy as np
import pandas as pd
import pytest

from fairvalue.features import extended_log_return, substituted_log_return, with_close_times


def _ms(ts: str) -> int:
    return int(pd.Timestamp(ts).timestamp() * 1000)


def _candle(start: str, close: float) -> dict:
    t = _ms(start)
    return {"t": t, "T": t + 3_599_999, "o": str(close), "h": str(close), "l": str(close), "c": str(close)}


# --- ingestion ---------------------------------------------------------------------------

def test_hourly_candles_become_utc_bars_with_close_time_start_plus_one_hour():
    from ingest.hyperliquid import candles_to_hourly_bars

    bars = candles_to_hourly_bars([_candle("2026-12-19T01:00Z", 10), _candle("2026-12-19T00:00Z", 9)])
    assert str(bars.index.tz) == "UTC"
    assert list(bars.index) == list(pd.to_datetime(["2026-12-19T00:00Z", "2026-12-19T01:00Z"], utc=True))
    assert list(bars["close_time"]) == list(pd.to_datetime(["2026-12-19T01:00Z", "2026-12-19T02:00Z"], utc=True))
    assert list(bars["close"]) == [9.0, 10.0]


def test_fetch_hourly_xyz_drops_open_candle_merges_cache_and_works_offline(tmp_path):
    from ingest.hyperliquid import fetch_hourly_xyz

    first = [_candle("2026-12-19T00:00Z", 1), _candle("2026-12-19T01:00Z", 2), _candle("2026-12-19T02:00Z", 3)]
    got = fetch_hourly_xyz("xyz:SP500", now=pd.Timestamp("2026-12-19T02:30Z"), post=lambda p: first,
                           data_dir=tmp_path)
    assert list(got["close"]) == [1.0, 2.0]            # the 02:00 candle is still open at 02:30
    # Hyperliquid keeps only the latest 5,000 candles: older cached bars must survive a later fetch
    later = [_candle("2026-12-19T02:00Z", 3.5), _candle("2026-12-19T03:00Z", 4)]
    got = fetch_hourly_xyz("xyz:SP500", now=pd.Timestamp("2026-12-19T04:00Z"), post=lambda p: later,
                           data_dir=tmp_path)
    assert list(got["close"]) == [1.0, 2.0, 3.5, 4.0]
    off = fetch_hourly_xyz("xyz:SP500", offline=True, data_dir=tmp_path)
    assert off["close"].equals(got["close"]) and off["close_time"].equals(got["close_time"])
    with pytest.raises(FileNotFoundError):
        fetch_hourly_xyz("xyz:GOLD", offline=True, data_dir=tmp_path)


def test_fetch_hourly_xyz_request_shape(tmp_path):
    from ingest.hyperliquid import fetch_hourly_xyz

    seen = []
    fetch_hourly_xyz("xyz:GOLD", now=pd.Timestamp("2026-12-19T04:00Z"), post=lambda p: seen.append(p) or [],
                     data_dir=tmp_path, days=3)
    assert seen and all(p["type"] == "candleSnapshot" and p["req"]["coin"] == "xyz:GOLD"
                        and p["req"]["interval"] == "1h" for p in seen)
    assert max(p["req"]["endTime"] for p in seen) == _ms("2026-12-19T04:00Z")


# --- extended driver return ----------------------------------------------------------------

def _hourly(start: str, closes) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="1h", tz="UTC")
    return with_close_times(pd.DataFrame({"close": np.asarray(closes, dtype=float)}, index=idx))


def _weekend():
    """Yahoo ES stops with the bar closing Fri 22:00 UTC; the xyz perp trades on through the weekend."""
    es = _hourly("2026-12-18T05:00Z", [100.0] + [101.0] * 16)                  # last bar closes 22:00 UTC Fri
    xyz = _hourly("2026-12-18T05:00Z", [50.0] + [50.5] * 16 + [51.0] * 40)    # 51 from Fri 22:00 UTC onwards
    return es, xyz


def test_extended_return_adds_the_xyz_move_after_yahoo_goes_quiet():
    es, xyz = _weekend()
    snap = pd.DatetimeIndex([pd.Timestamp("2026-12-20T09:00Z")])             # Sunday
    anchor = pd.DatetimeIndex([pd.Timestamp("2026-12-18T06:00Z")])
    got = extended_log_return(es, xyz, anchor, snap)[0]
    yahoo_leg = np.log(101 / 100)
    xyz_leg = np.log(51.0 / 50.5)                                            # since ES's last close (Fri 22:00)
    assert got == pytest.approx(yahoo_leg + xyz_leg)


def test_extended_return_equals_yahoo_when_xyz_missing_or_not_newer():
    es, xyz = _weekend()
    anchor = pd.DatetimeIndex([pd.Timestamp("2026-12-18T06:00Z")])
    snap = pd.DatetimeIndex([pd.Timestamp("2026-12-18T12:00Z")])             # both feeds live: no extension
    assert extended_log_return(es, xyz, anchor, snap)[0] == pytest.approx(np.log(101 / 100))
    empty = xyz.iloc[:0]
    snap = pd.DatetimeIndex([pd.Timestamp("2026-12-20T09:00Z")])
    assert extended_log_return(es, empty, anchor, snap)[0] == pytest.approx(np.log(101 / 100))
    assert extended_log_return(es, None, anchor, snap)[0] == pytest.approx(np.log(101 / 100))


def test_extended_return_has_no_look_ahead():
    es, xyz = _weekend()
    anchor = pd.DatetimeIndex([pd.Timestamp("2026-12-18T06:00Z")])
    snap = pd.DatetimeIndex([pd.Timestamp("2026-12-20T09:30Z")])
    base = extended_log_return(es, xyz, anchor, snap)[0]
    x2 = xyz.copy()
    x2.loc[x2["close_time"] > snap[0], "close"] *= 3                          # bars closing after the snapshot
    assert extended_log_return(es, x2, anchor, snap)[0] == base
    x3 = xyz.copy()
    x3.loc[x3["close_time"] == pd.Timestamp("2026-12-20T09:00Z"), "close"] = 60.0   # closed at 09:00 <= 09:30: used
    assert extended_log_return(es, x3, anchor, snap)[0] == pytest.approx(np.log(101 / 100) + np.log(60 / 50.5))


def test_substituted_return_uses_xyz_from_the_anchor_and_falls_back_to_yahoo():
    es, xyz = _weekend()
    anchor = pd.DatetimeIndex([pd.Timestamp("2026-12-18T06:00Z")])
    snap = pd.DatetimeIndex([pd.Timestamp("2026-12-20T09:00Z")])
    assert substituted_log_return(es, xyz, anchor, snap)[0] == pytest.approx(np.log(51.0 / 50.0))
    late_xyz = xyz[xyz.index >= pd.Timestamp("2026-12-18T08:00Z")]            # xyz history starts after the anchor
    assert substituted_log_return(es, late_xyz, anchor, snap)[0] == pytest.approx(np.log(101 / 100))


# --- live: substitution in the overnight model ------------------------------------------------

def _yahoo_drivers():
    from config.universe import COMMON_DRIVERS

    return {name: _hourly("2026-12-18T00:00Z", [100.0] + [101.0] * 22) for name in COMMON_DRIVERS}


def test_live_features_take_the_xyz_return_and_name_the_source():
    from fairvalue.live import live_features

    es, xyz = _weekend()
    hourly = _yahoo_drivers()
    anchor = pd.Timestamp("2026-12-18T06:00Z")
    at = pd.Timestamp("2026-12-20T09:30Z")                                   # Sunday: Yahoo shut
    feats, asof = live_features(hourly, anchor, at, None, xyz={"xyz:SP500": xyz})
    assert feats["ret_ES=F"] == pytest.approx(np.log(51.0 / 50.0))           # xyz anchor bar closes 06:00
    assert asof["xyz:SP500"] == pd.Timestamp("2026-12-20T09:00Z") and "ES=F" not in asof
    assert feats["ret_GC=F"] == pytest.approx(np.log(101 / 101))             # no xyz gold given: Yahoo
    assert "GC=F" in asof


def test_live_features_prefer_a_newer_live_mid_strictly_before_now():
    from fairvalue.live import live_features

    es, xyz = _weekend()
    anchor = pd.Timestamp("2026-12-18T06:00Z")
    at = pd.Timestamp("2026-12-20T09:30Z")
    live = pd.DataFrame({"close": [52.0, 99.0],
                         "close_time": pd.DatetimeIndex(["2026-12-20T09:29:55Z", "2026-12-20T09:30Z"])})
    feats, asof = live_features(_yahoo_drivers(), anchor, at, None, xyz={"xyz:SP500": xyz},
                                xyz_live={"xyz:SP500": live})
    assert feats["ret_ES=F"] == pytest.approx(np.log(52.0 / 50.0))          # the 09:30:00 sample is not before at
    assert asof["xyz:SP500"] == pd.Timestamp("2026-12-20T09:29:55Z")


def test_live_features_fall_back_to_yahoo_when_xyz_is_stale_or_has_no_anchor():
    from fairvalue.live import live_features

    es, xyz = _weekend()
    hourly = _yahoo_drivers()
    anchor = pd.Timestamp("2026-12-18T06:00Z")
    stale = xyz[xyz["close_time"] <= pd.Timestamp("2026-12-19T00:00Z")]
    at = pd.Timestamp("2026-12-20T09:30Z")
    feats, asof = live_features(hourly, anchor, at, None, xyz={"xyz:SP500": stale}, xyz_stale_minutes=90)
    assert "ES=F" in asof and feats["ret_ES=F"] == pytest.approx(np.log(101 / 101))
    late = xyz[xyz["close_time"] > anchor]                                    # no bar at or before the anchor
    feats, asof = live_features(hourly, anchor, at, None, xyz={"xyz:SP500": late})
    assert "ES=F" in asof


def test_market_data_keeps_recent_mids_and_hides_future_ones():
    from oracle.marketdata import MarketData

    md = MarketData({}, {})
    t0 = pd.Timestamp("2026-12-20T09:00Z")
    md.add_xyz_mids({"xyz:SP500": "6800.5", "xyz:GOLD": None}, t0, keep_minutes=60)
    md.add_xyz_mids({"xyz:SP500": 6801.0}, t0 + pd.Timedelta(minutes=30), keep_minutes=60)
    md.add_xyz_mids({"xyz:SP500": 6802.0}, t0 + pd.Timedelta(minutes=90), keep_minutes=60)
    live = md.xyz_live["xyz:SP500"]
    assert list(live["close"]) == [6801.0, 6802.0] and "xyz:GOLD" not in md.xyz_live
    view = md.view(t0 + pd.Timedelta(minutes=90))                           # strictly before
    assert list(view.xyz_live["xyz:SP500"]["close"]) == [6801.0]
    assert md.without_xyz().xyz_live == {}


def test_xyz_perps_count_as_always_open():
    from oracle.engine import driver_stale, market_should_be_open

    sat = pd.Timestamp("2026-12-19T12:00Z")
    assert market_should_be_open("xyz:SP500", sat) and not market_should_be_open("ES=F", sat)
    assert driver_stale("xyz:SP500", sat - pd.Timedelta(hours=3), sat)
    assert not driver_stale("xyz:SP500", sat - pd.Timedelta(minutes=5), sat)
