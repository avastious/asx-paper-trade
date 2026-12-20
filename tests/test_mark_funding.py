"""Phase 3 mark price and funding (written before engine/mark.py and engine/funding.py).

Mark = median(oracle, oracle + 150 s EMA of (book mid - oracle), median(best bid, best ask,
last trade)); capped in speed per second, then kept inside the band around the oracle
(the band wins). At the open (oracle switches from the model to a real ASX price) the
oracle switches at once, the mark slides over HANDOVER_SECONDS and liquidations of that
stock pause. Funding: hourly, mean premium of mark over oracle / 8, capped; longs pay
shorts when the mark is above the oracle; it runs in every state.
"""
import math

import numpy as np
import pandas as pd
import pytest

from config.perps import FUNDING_CAP_PER_HOUR, FUNDING_PREMIUM_DIVISOR, INSURANCE_ACCOUNT
from engine.funding import FundingClock, funding_payments, funding_rate, premium
from engine.mark import MarkTracker, clamp_to_band, median_available, rate_cap, raw_mark
from engine.perps import PerpExchange

T0 = pd.Timestamp("2026-12-15T02:00:00Z")      # 13:00 Sydney
S = pd.Timedelta(seconds=1)


# --- median of three ------------------------------------------------------------------------------

def test_median_available():
    assert median_available([3.0, 1.0, 2.0]) == 2.0
    assert median_available([1.0, None, 3.0]) == 2.0
    assert median_available([None, 5.0, None]) == 5.0
    assert median_available([None, None]) is None


def test_raw_mark_is_median_of_three():
    # oracle 100, ema diff +0.30 -> p2 100.30; book 100.10/100.20, last 100.50 -> p3 100.20
    assert raw_mark(100.0, 0.30, 100.10, 100.20, 100.50) == pytest.approx(100.20)
    # one-sided book, no trade: p3 = the oracle; no EMA yet: p2 = the oracle
    assert raw_mark(100.0, None, None, 100.20, None) == pytest.approx(100.0)
    # a far last trade alone cannot drag the mark: p3 is clipped by the book
    assert raw_mark(100.0, 0.0, 99.9, 100.1, 120.0) == pytest.approx(100.0)


def test_band_clamp_and_rate_cap():
    assert clamp_to_band(101.0, 99.0, 100.5) == 100.5
    assert clamp_to_band(98.0, 99.0, 100.5) == 99.0
    assert clamp_to_band(100.0, 99.0, 100.5) == 100.0
    # 1 bps per second: a 30 bps jump takes 30 s
    assert rate_cap(100.0, 100.3, 1.0, 1.0) == pytest.approx(100.0 * math.exp(1e-4))
    assert rate_cap(100.0, 99.7, 10.0, 1.0) == pytest.approx(100.0 * math.exp(-1e-3))
    assert rate_cap(100.0, 100.05, 10.0, 1.0) == pytest.approx(100.05)


def test_tracker_ema_follows_the_book_over_150s():
    m = MarkTracker(ema_seconds=150.0, max_move_bps_per_second=1000.0)
    m.update(T0, 100.0, 95.0, 105.0, 100.4, 100.6, None, "model")       # mid - oracle = 0.5
    assert m.ema_diff == pytest.approx(0.5)
    m.update(T0 + 150 * S, 100.0, 95.0, 105.0, 99.9, 100.1, None, "model")  # mid - oracle = 0
    assert m.ema_diff == pytest.approx(0.5 * math.exp(-1.0))


def test_tracker_band_wins_over_rate_cap():
    m = MarkTracker(max_move_bps_per_second=1.0)
    m.update(T0, 100.0, 99.75, 100.25, 99.99, 100.01, None, "model")
    assert m.mark == pytest.approx(100.0)
    # the oracle jumps 100 bps: the rate cap would allow 1 bps, the new band starts 25 bps below
    m.update(T0 + S, 101.0, 101.0 * math.exp(-25e-4), 101.0 * math.exp(25e-4), 100.99, 101.01, None, "model")
    assert m.mark == pytest.approx(101.0 * math.exp(-25e-4))
    # then it catches up at 1 bps per second
    before = m.mark
    m.update(T0 + 2 * S, 101.0, 101.0 * math.exp(-25e-4), 101.0 * math.exp(25e-4), 100.99, 101.01, None, "model")
    assert m.mark == pytest.approx(before * math.exp(1e-4))


def test_open_handover_slides_the_mark_and_pauses_liquidations():
    m = MarkTracker(max_move_bps_per_second=1.0, handover_seconds=90.0)
    lo, hi = 99.0, 101.0
    m.update(T0, 100.0, lo, hi, 99.99, 100.01, None, "hold_auction")
    assert not m.in_handover(T0)
    # the open print: oracle 102 (a 2% gap). Oracle switches at once; the mark slides.
    lo2, hi2 = 102 * math.exp(-0.01), 102 * math.exp(0.01)
    m.update(T0 + S, 102.0, lo2, hi2, 101.99, 102.01, None, "asx_open_print")
    assert m.in_handover(T0 + S) and m.mark == pytest.approx(100.0)
    m.update(T0 + 46 * S, 102.0, lo2, hi2, 101.99, 102.01, None, "asx_open_print")
    assert m.mark == pytest.approx(101.0, abs=0.01)                    # halfway after 45 s
    assert m.in_handover(T0 + 46 * S)
    m.update(T0 + 91 * S, 102.0, lo2, hi2, 101.99, 102.01, None, "asx_open_print")
    assert m.mark == pytest.approx(102.0, abs=0.01) and not m.in_handover(T0 + 91 * S)


def test_no_handover_if_the_stock_does_not_open():
    m = MarkTracker(handover_seconds=90.0)
    m.update(T0, 100.0, 99.0, 101.0, 99.99, 100.01, None, "hold_auction")
    m.update(T0 + S, 100.0, 99.0, 101.0, 99.99, 100.01, None, "hold_awaiting_open_print")   # no open print yet
    m.update(T0 + 2 * S, 100.0, 98.0, 102.0, 99.99, 100.01, None, "halted_frozen")          # halted
    assert not m.in_handover(T0 + 2 * S)


def test_handover_seconds_must_be_in_range():
    with pytest.raises(ValueError):
        MarkTracker(handover_seconds=30.0)
    with pytest.raises(ValueError):
        MarkTracker(handover_seconds=180.0)
    MarkTracker(handover_seconds=60.0)
    MarkTracker(handover_seconds=120.0)


# --- funding maths ----------------------------------------------------------------------------------

def test_funding_rate_is_mean_premium_over_8_capped():
    assert premium(100.2, 100.0) == pytest.approx(0.002)
    assert funding_rate([0.002, 0.004]) == pytest.approx(0.003 / FUNDING_PREMIUM_DIVISOR)
    assert funding_rate([0.5]) == pytest.approx(FUNDING_CAP_PER_HOUR)
    assert funding_rate([-0.5]) == pytest.approx(-FUNDING_CAP_PER_HOUR)
    assert funding_rate([]) == 0.0


def test_funding_payments_longs_pay_shorts_and_conserve():
    pos = {"a": 100, "b": -60, "c": -40}
    pays, residue = funding_payments(pos, 50.0, 0.0001)      # 1 bps
    assert pays["a"] == round(100 * 50.0 * 0.0001 * 1000)     # long pays (units)
    assert pays["b"] < 0 and pays["c"] < 0                    # shorts receive
    assert sum(pays.values()) + residue == 0
    pays, residue = funding_payments({"a": 7, "b": -7}, 33.33, 0.000123)
    assert sum(pays.values()) + residue == 0


def test_funding_clock_samples_and_settles_on_the_hour():
    c = FundingClock(sample_seconds=5.0)
    t = pd.Timestamp("2026-12-15T02:59:00Z")
    c.start(t)
    for k in range(12):
        c.sample("BHP.AX", t + k * 5 * S, 0.001)
    assert c.due(t + 59 * S) is None
    hour = c.due(pd.Timestamp("2026-12-15T03:00:00Z"))
    assert hour == pd.Timestamp("2026-12-15T03:00:00Z")
    rates = c.settle(hour)
    assert rates["BHP.AX"]["rate"] == pytest.approx(0.001 / 8) and rates["BHP.AX"]["samples"] == 12
    assert c.due(pd.Timestamp("2026-12-15T03:30:00Z")) is None


# --- in the exchange -------------------------------------------------------------------------------------

def setup_x(state="overnight", source="model"):
    x = PerpExchange(["BHP.AX"])
    x.open_account("mm", kind="bot", position_limits={"BHP.AX": 1_000_000})
    x.update_oracle("BHP.AX", 50.0, 0.004, T0, state, source)
    x.open_margin_account("long", 50_000.0)
    x.open_margin_account("short", 50_000.0)
    x.place("mm", "BHP.AX", "sell", 1_000, T0, price=50.10)
    x.place("long", "BHP.AX", "buy", 1_000, T0, order_type="market")
    x.place("mm", "BHP.AX", "buy", 1_000, T0, price=50.08)
    x.place("short", "BHP.AX", "sell", 1_000, T0, order_type="market")
    x.place("mm", "BHP.AX", "buy", 500, T0, price=50.08)
    x.place("mm", "BHP.AX", "sell", 500, T0, price=50.12)
    return x


def test_exchange_funding_runs_hourly_at_weekends_and_conserves():
    x = setup_x(state="weekend_holiday")
    start = pd.Timestamp("2026-12-19T01:30:00Z")             # Saturday in Sydney
    cash0 = {a: x.accounts[a].cash_units for a in ("long", "short")}
    for k in range(0, 121):
        now = start + pd.Timedelta(minutes=k)
        x.update_oracle("BHP.AX", 50.0, 0.004, now, "weekend_holiday", "model")
        x.step(now)
    assert len(x.funding_log) == 2                            # 02:00 and 03:00 UTC
    for row in x.funding_log:
        assert row["state"] == "weekend_holiday" and row["rate"] > 0     # book above the oracle
    assert x.accounts["long"].cash_units < cash0["long"]                  # longs paid
    assert x.accounts["short"].cash_units > cash0["short"]                # shorts received
    assert x.total_value_units() == x.deposits_units
    assert 50.0 < x.mark("BHP.AX") <= 50.0 * math.exp(max(3 * 0.004, 25e-4))
