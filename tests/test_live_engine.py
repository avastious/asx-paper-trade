"""Live fair price engine (written before fairvalue/live.py and oracle/engine.py).

Pure-function tests use synthetic inputs. The replay and no-look-ahead tests use
the data/ cache (and the Phase 0 predictions in reports/output/) and are skipped
when those are absent. No network.
"""
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from config.universe import RIDGE_ALPHAS
from fairvalue.features import with_close_times
from fairvalue.live import band_offsets_at, level_before, model_label_at
from session.state import SessionState, live_mark_instants, session_times

ROOT = Path(__file__).resolve().parent.parent
HAVE_CACHE = (ROOT / "data" / "daily_IDX_AXJO.csv").exists() and (ROOT / "data" / "hourly_ES_F.csv").exists()
PHASE0_PREDS = ROOT / "reports" / "output" / "predictions.csv"
SYD = ZoneInfo("Australia/Sydney")
needs_cache = pytest.mark.skipif(not HAVE_CACHE, reason="needs the data/ cache")


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


# --- pure functions ---------------------------------------------------------------

def test_level_before_is_strict_on_bar_close_time():
    starts = pd.date_range("2026-06-01 00:00", periods=4, freq="1h", tz="UTC")
    bars = with_close_times(pd.DataFrame({"close": [1.0, 2.0, 3.0, 4.0]}, index=starts))
    # The bar starting 00:00 closes at 01:00: not visible at 01:00, visible just after.
    assert np.isnan(level_before(bars, pd.Timestamp("2026-06-01 01:00", tz="UTC"))[0])
    assert level_before(bars, pd.Timestamp("2026-06-01 01:00:00.001", tz="UTC"))[0] == 1.0
    assert level_before(bars, pd.Timestamp("2026-06-01 03:30", tz="UTC"))[0] == 3.0


def test_model_label_is_the_next_mark():
    marks = live_mark_instants(date(2026, 12, 15), date(2026, 12, 14))
    assert model_label_at(syd("2026-12-14", "16:30"), marks) == "22:00"
    assert model_label_at(syd("2026-12-14", "22:01"), marks) == "22:00"
    assert model_label_at(syd("2026-12-14", "22:02"), marks) == "07:00"
    assert model_label_at(syd("2026-12-15", "03:00"), marks) == "07:00"
    assert model_label_at(syd("2026-12-15", "08:00"), marks) == "08:00"
    assert model_label_at(syd("2026-12-15", "08:01"), marks) == "08:00"
    assert model_label_at(syd("2026-12-15", "08:02"), marks) == "09:50"
    assert model_label_at(syd("2026-12-15", "09:55"), marks) == "09:59"
    assert model_label_at(syd("2026-12-15", "10:05"), marks) == "09:59"  # after the last mark


def test_band_offsets_grow_from_zero_and_hit_calibrated_values_at_marks():
    anchor = syd("2026-12-14", "16:10")
    marks = live_mark_instants(date(2026, 12, 15), date(2026, 12, 14))
    offsets = {"22:00": (-0.012, 0.010), "07:00": (-0.010, 0.009), "08:00": (-0.009, 0.009),
               "09:50": (-0.008, 0.008), "09:59": (-0.008, 0.008)}
    assert band_offsets_at(anchor, anchor, marks, offsets) == (0.0, 0.0)
    for label, mark in marks.items():
        assert band_offsets_at(mark, anchor, marks, offsets) == pytest.approx(offsets[label])
    # Square-root growth between the anchor and the first mark: a quarter of the way = half width.
    quarter = anchor + (marks["22:00"] - anchor) / 4
    assert band_offsets_at(quarter, anchor, marks, offsets) == pytest.approx((-0.006, 0.005))
    # Linear between marks.
    mid = marks["22:00"] + (marks["07:00"] - marks["22:00"]) / 2
    assert band_offsets_at(mid, anchor, marks, offsets) == pytest.approx((-0.011, 0.0095))
    # Held after the last mark.
    assert band_offsets_at(syd("2026-12-15", "10:05"), anchor, marks, offsets) == pytest.approx((-0.008, 0.008))


# --- engine on the cache --------------------------------------------------------

TICKERS = ["BHP.AX", "CBA.AX", "TLS.AX"]


@pytest.fixture(scope="module")
def data():
    if not HAVE_CACHE:
        pytest.skip("needs the data/ cache")
    from oracle.marketdata import MarketData

    return MarketData.from_cache()


def make_engine(data, alphas=RIDGE_ALPHAS, **kw):
    from oracle.engine import FairPriceEngine

    return FairPriceEngine(data, tickers=TICKERS, alphas=alphas, **kw)


@needs_cache
@pytest.mark.skipif(not PHASE0_PREDS.exists(), reason="needs the Phase 0 predictions")
def test_replay_reproduces_phase0_at_the_marks(data):
    """At each live mark, log(fair / adjusted close) equals the Phase 0 prediction for
    that snapshot and the band offsets equal Phase 0's calibrated band (same alpha grid).
    The model blend (decision 3) starts at the mark with zero weight on the incoming model,
    so the comparison at the mark instants is unchanged."""
    p0 = pd.read_csv(PHASE0_PREDS, parse_dates=["session_date"])
    p0 = p0[(p0["method"] == "model") & p0["stock"].isin(TICKERS)]
    p0["session_date"] = p0["session_date"].dt.date
    p0 = p0.set_index(["session_date", "stock", "snapshot"])
    engine = make_engine(data.without_xyz())     # Phase 0 is the Yahoo-only model
    # BHP ex-dividend Thursday (AEST); summer Tuesday; mismatched-DST Tuesday; a Monday.
    days = [date(2026, 9, 3), date(2026, 12, 15), date(2026, 10, 20), date(2026, 11, 30)]
    checked = 0
    for day in days:
        from session.state import prev_trading_day

        marks = live_mark_instants(day, prev_trading_day(day))
        for label, mark in marks.items():
            out = engine.compute(mark)
            for tk in TICKERS:
                key = (day, tk, label)
                if key not in p0.index:
                    continue
                row, fp = p0.loc[key], out[tk]
                assert fp.target_session == day and fp.model_label == label
                assert fp.model_weights == {label: 1.0}  # blend weight is zero at a mark instant
                # 09:59 is also the auction start: the held value is the mark value.
                assert fp.oracle_source == ("hold_auction" if label == "09:59" else "model")
                assert fp.r_hat == pytest.approx(row["pred"], abs=1e-9), key
                assert np.log(fp.band_lo / fp.anchor_close_adj) == pytest.approx(row["lo"], abs=1e-9), key
                assert np.log(fp.band_hi / fp.anchor_close_adj) == pytest.approx(row["hi"], abs=1e-9), key
                assert fp.alpha == pytest.approx(row["alpha"]), key
                checked += 1
    assert checked >= 50


def _perturb_after(data, now):
    """Copy of `data` with every price that becomes known at or after `now` scrambled."""
    rng = np.random.default_rng(7)
    out = data.copy()
    for name, bars in [*out.hourly.items(), *out.xyz.items(), *out.xyz_live.items()]:
        late = bars["close_time"] >= now
        bars.loc[late, "close"] = bars.loc[late, "close"] * np.exp(rng.normal(0, 0.05, late.sum()))
    for tk, bars in out.daily.items():
        anchors = pd.DatetimeIndex([session_times(d, tk).anchor for d in bars.index])
        opens = pd.DatetimeIndex([session_times(d, tk).continuous_start for d in bars.index])
        late_close = np.asarray(anchors >= now)
        late_open = np.asarray(opens >= now)
        for col in ["high", "low", "close", "volume"]:
            bars[col] = bars[col].astype(float)
            bars.loc[late_close, col] = bars.loc[late_close, col] * np.exp(rng.normal(0, 0.05, late_close.sum()))
        bars.loc[late_open, "open"] = bars.loc[late_open, "open"] * np.exp(rng.normal(0, 0.05, late_open.sum()))
    return out


def _snapshot(result):
    return {tk: (fp.state, fp.oracle_source, fp.oracle_price, fp.fair_price, fp.band_lo, fp.band_hi)
            for tk, fp in result.items()}


@needs_cache
@pytest.mark.parametrize("now", [
    "2026-11-25 03:00",   # overnight
    "2026-11-25 08:01",   # 08:00 mark, summer (US close at 08:00 exactly)
    "2026-07-15 07:01",   # winter morning
    "2026-11-25 09:59:30",  # opening auction: hold
    "2026-11-25 11:00",   # continuous, replay: open print
    "2026-11-25 16:10:30",  # closing auction
    "2026-11-28 12:00",   # Saturday
])
def test_no_lookahead(data, now):
    day, t = now.split(" ")
    instant = syd(day, t)
    base = _snapshot(make_engine(data, alphas=(10.0,)).compute(instant))
    moved = _snapshot(make_engine(_perturb_after(data, instant), alphas=(10.0,)).compute(instant))
    assert base == moved


@needs_cache
@pytest.mark.parametrize("xyz", [False, True])
def test_perturbing_the_past_does_change_the_price(data, xyz):
    """The US index driver is ES=F on Yahoo, or the xyz:SP500 perp where its history is cached."""
    instant = syd("2026-11-25", "08:01")
    src = data if xyz else data.without_xyz()
    if xyz and "xyz:SP500" not in src.xyz:
        pytest.skip("needs the cached xyz:SP500 hourly bars")
    base = make_engine(src, alphas=(10.0,)).compute(instant)
    past = src.copy()
    es = past.xyz["xyz:SP500"] if xyz else past.hourly["ES=F"]
    recent = (es["close_time"] < instant) & (es["close_time"] >= instant - pd.Timedelta(hours=3))
    es.loc[recent, "close"] *= 1.02
    moved = make_engine(past, alphas=(10.0,)).compute(instant)
    assert moved["BHP.AX"].fair_price != base["BHP.AX"].fair_price


@needs_cache
def test_oracle_source_by_state(data):
    from oracle.marketdata import Quote

    engine = make_engine(data, alphas=(10.0,))
    auction = engine.compute(syd("2026-11-25", "09:59:30"))["CBA.AX"]
    at_start = engine.compute(syd("2026-11-25", "09:59"))["CBA.AX"]
    assert auction.state is SessionState.OPENING_AUCTION and auction.oracle_source == "hold_auction"
    assert auction.oracle_price == at_start.fair_price  # held at the auction start

    day = engine.compute(syd("2026-11-25", "11:00"))["CBA.AX"]
    assert day.state is SessionState.CONTINUOUS and day.oracle_source == "asx_open_print"
    assert day.oracle_price == pytest.approx(data.daily["CBA.AX"].loc[date(2026, 11, 25), "open"])
    assert day.delayed and day.fair_price is None

    quote = Quote(price=150.0, open=149.0, session_date=date(2026, 11, 25),
                  as_of=syd("2026-11-25", "10:40"), fetched_at=syd("2026-11-25", "11:00"))
    live = make_engine(data, alphas=(10.0,), quotes={"CBA.AX": quote}).compute(syd("2026-11-25", "11:00:30"))
    assert live["CBA.AX"].oracle_source == "asx_delayed" and live["CBA.AX"].oracle_price == 150.0

    over = engine.compute(syd("2026-11-25", "20:00"))["CBA.AX"]
    assert over.state is SessionState.OVERNIGHT and over.oracle_source == "model"
    assert over.anchor_close == pytest.approx(data.daily["CBA.AX"].loc[date(2026, 11, 25), "close"])
    assert not over.anchor_provisional
    assert over.band_lo < over.fair_price < over.band_hi
    from ingest.hyperliquid import XYZ_DRIVERS
    assert "AUDUSD=X" in over.drivers_asof
    for name, coin in XYZ_DRIVERS.items():      # each driver from Yahoo or its xyz perp, not both
        assert (name in over.drivers_asof) != (coin in over.drivers_asof)

    halted = make_engine(data, alphas=(10.0,), halted={"CBA.AX"}, frozen={"CBA.AX": 123.0})
    h = halted.compute(syd("2026-11-25", "20:00"))["CBA.AX"]
    assert h.state is SessionState.HALTED and h.oracle_source == "halted_frozen" and h.oracle_price == 123.0


@needs_cache
def test_provisional_anchor_from_quote_when_close_not_in_yet(data):
    from oracle.marketdata import Quote

    live_like = data.copy()
    live_like.daily["CBA.AX"] = live_like.daily["CBA.AX"].drop(index=date(2026, 11, 25))
    quote = Quote(price=151.0, open=149.0, session_date=date(2026, 11, 25),
                  as_of=syd("2026-11-25", "15:59"), fetched_at=syd("2026-11-25", "16:19"))
    fp = make_engine(live_like, alphas=(10.0,), quotes={"CBA.AX": quote}).compute(syd("2026-11-25", "16:20"))["CBA.AX"]
    assert fp.anchor_provisional and fp.anchor_close == 151.0
    assert fp.oracle_source == "model"


@needs_cache
def test_weekend_price_stops_moving_after_us_close_without_xyz(data):
    engine = make_engine(data.without_xyz(), alphas=(10.0,))
    sat = engine.compute(syd("2026-11-28", "12:00"))["BHP.AX"]
    sun = engine.compute(syd("2026-11-29", "20:00"))["BHP.AX"]
    assert sat.state is SessionState.WEEKEND_HOLIDAY and sat.target_session == date(2026, 11, 30)
    assert sat.fair_price == pytest.approx(sun.fair_price)


@needs_cache
def test_weekend_price_moves_with_the_xyz_perps(data):
    """At the weekend Yahoo is shut; the fair price follows the 24/7 xyz perps' weekend moves."""
    if not {"xyz:SP500", "xyz:COPPER", "xyz:GOLD", "xyz:CL"} <= set(data.xyz):
        pytest.skip("needs the cached xyz hourly bars")
    engine = make_engine(data, alphas=(10.0,))
    sat = engine.compute(syd("2026-11-28", "12:00"))["BHP.AX"]
    sun = engine.compute(syd("2026-11-29", "20:00"))["BHP.AX"]
    assert sat.state is SessionState.WEEKEND_HOLIDAY and sat.target_session == date(2026, 11, 30)
    assert sun.fair_price != pytest.approx(sat.fair_price, rel=1e-9)
    assert {"xyz:SP500", "xyz:COPPER", "xyz:GOLD", "xyz:CL"} <= set(sun.drivers_asof)
    assert "ES=F" not in sun.drivers_asof and not any(sun.stale.values())
    assert sun.band_lo < sun.fair_price < sun.band_hi


@needs_cache
def test_index_gets_a_real_overnight_model_and_member_dividends(data, monkeypatch):
    """^AXJO's Yahoo open is the previous close; with the open rebuilt from its members the
    index model predicts real overnight moves with a real band, and members going ex-dividend
    take index points off its adjusted close (BHP ex-dividend 3 Sep 2026)."""
    import fairvalue.live as live
    from oracle.engine import FairPriceEngine

    tickers = ["BHP.AX", "CBA.AX", "TLS.AX", "^AXJO"]
    at = syd("2026-09-03", "08:01")
    ix = FairPriceEngine(data, tickers=tickers, alphas=(10.0,)).compute(at)["^AXJO"]
    width = np.log(ix.band_hi / ix.band_lo)
    assert width > 0.003 and abs(ix.r_hat) > 1e-4
    assert ix.dividend > 0 and ix.dividend_source.startswith("members")
    assert ix.anchor_close_adj == pytest.approx(ix.anchor_close - ix.dividend)

    monkeypatch.setattr(live, "INDEX_OPEN_FROM_MEMBERS", False)
    old = FairPriceEngine(data, tickers=tickers, alphas=(10.0,)).compute(at)["^AXJO"]
    assert np.log(old.band_hi / old.band_lo) < width / 3          # the degenerate Yahoo-open model
