"""Market-maker bots (written before engine/reference.py, bots/avellaneda.py and bots/marketmaker.py).

Avellaneda-Stoikov reservation price and spread maths, per-state parameters
(including the pre-open narrowing from 09:40), layered sizes that shrink with
uncertainty, hard inventory limits, the refresh rule, the learning weight
(default 0 = pegged), and the uncertainty taken from the Phase 1 band.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from bots.avellaneda import (
    BotParams, build_quotes, half_spread, level_sizes, needs_refresh, reservation_price, state_multipliers,
)
from config.market import BOTS, LEARNING_WEIGHT, STATE_PARAMS
from engine.exchange import Exchange
from engine.reference import Z80, daytime_sigma, reference_from_record, sigma_from_band
from engine.ticks import from_units, is_on_tick
from session.state import SessionState, session_times

SYD = ZoneInfo("Australia/Sydney")
DAY = date(2026, 12, 15)


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


P = BotParams(name="t", gamma=40.0, delta_min_bps=3.0, kappa=0.3, levels=3, level_spacing=0.5,
              size_notional=20_000.0, depth_growth=1.5, inventory_limit_notional=500_000.0, sigma_ref_bps=30.0)
AUCTION = session_times(DAY, "BHP.AX").auction_start


# --- Avellaneda-Stoikov maths --------------------------------------------------------------

def test_reservation_price_formula():
    assert reservation_price(100.0, 0, 0.1, 2.0, 1.0) == 100.0
    assert reservation_price(100.0, 3, 0.1, 2.0, 0.5) == pytest.approx(100.0 - 3 * 0.1 * 4.0 * 0.5)
    assert reservation_price(100.0, -3, 0.1, 2.0, 0.5) > 100.0            # short -> centre above fair
    # Linear in q, gamma and tau, quadratic in sigma.
    s1 = 100.0 - reservation_price(100.0, 1, 0.1, 1.0)
    assert 100.0 - reservation_price(100.0, 1, 0.1, 2.0) == pytest.approx(4 * s1)
    assert 100.0 - reservation_price(100.0, 2, 0.2, 1.0, 2.0) == pytest.approx(8 * s1)


def test_half_spread_grows_with_uncertainty():
    assert half_spread(0.0003, 0.3, 0.0) == pytest.approx(0.0003)
    assert half_spread(0.0003, 0.3, 0.01) == pytest.approx(0.0003 + 0.003)
    assert half_spread(0.0003, 0.3, 0.02) > half_spread(0.0003, 0.3, 0.01)


# --- per-state parameters -----------------------------------------------------------------

def test_state_table_shape():
    sp = {s: STATE_PARAMS[s]["spread_mult"] for s in STATE_PARAMS}
    sz = {s: STATE_PARAMS[s]["size_mult"] for s in STATE_PARAMS}
    assert set(STATE_PARAMS) == {s.value for s in SessionState}
    assert sp["continuous"] == min(sp.values()) and sz["continuous"] == max(sz.values())
    assert sp["closing_auction"] > sp["continuous"]
    assert sp["weekend_holiday"] > sp["overnight"] and sz["weekend_holiday"] < sz["overnight"]
    assert sp["halted"] == max(sp.values()) and sz["halted"] == min(sz.values())
    assert sp["pre_open"] > sp["opening_auction"]


def test_pre_open_narrows_from_0940_to_the_auction():
    early = state_multipliers(SessionState.PRE_OPEN, syd("2026-12-15", "08:30"), AUCTION)
    at940 = state_multipliers(SessionState.PRE_OPEN, syd("2026-12-15", "09:40"), AUCTION)
    mid = state_multipliers(SessionState.PRE_OPEN, syd("2026-12-15", "09:49:30"), AUCTION)
    end = state_multipliers(SessionState.PRE_OPEN, AUCTION - pd.Timedelta(microseconds=1), AUCTION)
    pre, auc = STATE_PARAMS["pre_open"], STATE_PARAMS["opening_auction"]
    assert early == at940 == (pre["spread_mult"], pre["size_mult"])
    assert mid[0] == pytest.approx((pre["spread_mult"] + auc["spread_mult"]) / 2)
    assert end[0] == pytest.approx(auc["spread_mult"])
    assert state_multipliers(SessionState.OPENING_AUCTION, AUCTION, AUCTION) == (auc["spread_mult"], auc["size_mult"])


def test_state_multipliers_for_other_states_are_the_table():
    for s in SessionState:
        if s is SessionState.PRE_OPEN:
            continue
        assert state_multipliers(s, syd("2026-12-15", "12:00"), AUCTION) == (
            STATE_PARAMS[s.value]["spread_mult"], STATE_PARAMS[s.value]["size_mult"])


# --- sizes and quotes ------------------------------------------------------------------------

def test_level_sizes_shrink_as_uncertainty_grows():
    calm = level_sizes(P, 50.0, 0.002, 1.0)
    assert calm == [400, 600, 900]              # 20,000 / 50 = 400, growing 1.5x per level
    sizes = [sum(level_sizes(P, 50.0, s, 1.0)) for s in (0.001, 0.003, 0.006, 0.012, 0.024)]
    assert sizes[0] == sizes[1] and all(a >= b for a, b in zip(sizes, sizes[1:])) and sizes[-1] < sizes[0]
    assert sum(level_sizes(P, 50.0, 0.002, 0.3)) < sum(calm)


def quotes(sigma=0.003, q=0, state=SessionState.CONTINUOUS, now=None, flow=0.0, weight=0.0, fair=45.0, limit=10_000,
           band=None):
    return build_quotes(P, fair, sigma, q, limit, state, now or syd("2026-12-15", "12:00"), AUCTION,
                        flow_signal=flow, learning_weight=weight, band=band)


def test_quotes_straddle_fair_on_ticks_and_are_layered():
    qs = quotes()
    bids = [x for x in qs if x.side == "buy"]
    asks = [x for x in qs if x.side == "sell"]
    assert len(bids) == len(asks) == 3
    assert all(is_on_tick(from_units(x.price_units)) for x in qs)
    assert all(from_units(b.price_units) < 45.0 < from_units(a.price_units) for b in bids for a in asks)
    assert [b.price_units for b in bids] == sorted({b.price_units for b in bids}, reverse=True)
    assert [a.price_units for a in asks] == sorted({a.price_units for a in asks})
    # Inner half-spread is delta_min + kappa * sigma around the (flat-inventory) fair price.
    d = half_spread(3e-4, 0.3, 0.003)
    assert from_units(bids[0].price_units) == pytest.approx(45.0 * (1 - d), abs=0.0100001)
    assert from_units(asks[0].price_units) == pytest.approx(45.0 * (1 + d), abs=0.0100001)


def test_tight_in_the_day_wide_at_3am():
    day = quotes(sigma=0.003, state=SessionState.CONTINUOUS)
    night = quotes(sigma=0.009, state=SessionState.OVERNIGHT, now=syd("2026-12-15", "03:00"))
    spread = lambda qs: (min(x.price_units for x in qs if x.side == "sell")  # noqa: E731
                         - max(x.price_units for x in qs if x.side == "buy"))
    assert spread(night) > 2 * spread(day)
    assert sum(x.qty for x in night) < sum(x.qty for x in day)
    weekend = quotes(sigma=0.009, state=SessionState.WEEKEND_HOLIDAY)
    halted = quotes(sigma=0.009, state=SessionState.HALTED)
    assert spread(halted) > spread(weekend) > spread(night)
    assert sum(x.qty for x in halted) < sum(x.qty for x in weekend) < sum(x.qty for x in night)


def test_inventory_skews_and_limits_quotes():
    flat, long_ = quotes(q=0), quotes(q=5_000)
    mid = lambda qs: (max(x.price_units for x in qs if x.side == "buy")  # noqa: E731
                      + min(x.price_units for x in qs if x.side == "sell")) / 2
    assert mid(long_) < mid(flat) < mid(quotes(q=-5_000))
    for q in (-10_000, -9_900, -3_000, 0, 3_000, 9_900, 10_000):
        qs = quotes(q=q)
        assert sum(x.qty for x in qs if x.side == "buy") <= 10_000 - q
        assert sum(x.qty for x in qs if x.side == "sell") <= 10_000 + q
    assert not [x for x in quotes(q=10_000) if x.side == "buy"]
    assert not [x for x in quotes(q=-10_000) if x.side == "sell"]


def test_quotes_beyond_the_band_are_pulled_to_its_edge():
    qs = quotes(sigma=0.009, state=SessionState.HALTED, band=(44.8, 45.2))
    assert all(44.8 <= from_units(x.price_units) <= 45.2 for x in qs)
    assert [from_units(x.price_units) for x in qs] == [44.8, 45.2]  # one level per side, at the edges


def test_learning_weight_defaults_to_pegged():
    assert LEARNING_WEIGHT == 0.0
    assert quotes(flow=0.9, weight=0.0) == quotes(flow=0.0, weight=0.0)
    up = quotes(flow=0.9, weight=0.5)
    assert min(x.price_units for x in up if x.side == "sell") > min(x.price_units for x in quotes() if x.side == "sell")
    down = quotes(flow=-0.9, weight=0.5)
    assert max(x.price_units for x in down if x.side == "buy") < max(x.price_units for x in quotes() if x.side == "buy")


def test_refresh_rule():
    t0 = pd.Timestamp("2026-12-15T01:00:00Z")
    assert needs_refresh(t0, None, 45.0, None)
    assert not needs_refresh(t0 + pd.Timedelta(milliseconds=500), t0, 45.005, 45.0)
    assert needs_refresh(t0 + pd.Timedelta(seconds=1), t0, 45.0, 45.0)              # every second
    assert needs_refresh(t0 + pd.Timedelta(milliseconds=200), t0, 45.02, 45.0)      # moved > one 1c step
    assert not needs_refresh(t0 + pd.Timedelta(milliseconds=200), t0, 45.01, 45.0)  # exactly one step


def test_config_bots():
    assert 3 <= len(BOTS) <= 5
    names = [b["name"] for b in BOTS]
    assert len(set(names)) == len(names)
    for b in BOTS:
        BotParams(**b)


def test_deep_and_wide_skew_like_core():
    """User decision 2 after Phase 2: at any limit use and sigma, mm_deep's and mm_wide's
    inventory skew as a share of their half-spread equals mm_core's."""
    bots = {b["name"]: BotParams(**b) for b in BOTS}

    def skew_over_half_spread(p, use, sigma):
        return use * p.gamma * sigma ** 2 / half_spread(p.delta_min_bps / 1e4, p.kappa, sigma)

    for name in ("mm_deep", "mm_wide"):
        for use in (0.25, 0.5, 1.0):
            for sigma in (0.0037, 0.0076, 0.0148):
                assert skew_over_half_spread(bots[name], use, sigma) == pytest.approx(
                    skew_over_half_spread(bots["mm_core"], use, sigma))


# --- reference (uncertainty from the Phase 1 band) ---------------------------------------------

def test_sigma_from_band_inverts_an_80pct_normal_band():
    f, s = 50.0, 0.01
    assert sigma_from_band(f * np.exp(-Z80 * s), f * np.exp(Z80 * s)) == pytest.approx(s)


def test_reference_from_records():
    model = {"ticker": "BHP.AX", "now": "2026-12-14T16:00:00+00:00", "state": "overnight", "oracle_price": 45.0,
             "fair_price": 45.0, "band_lo": 45.0 * np.exp(-Z80 * 0.008), "band_hi": 45.0 * np.exp(Z80 * 0.008)}
    r = reference_from_record(model, day_sigma=0.003)
    assert r.price == 45.0 and r.sigma == pytest.approx(0.008) and r.state is SessionState.OVERNIGHT
    assert r.source == "band"
    cont = {**model, "state": "continuous", "fair_price": None, "band_lo": None, "band_hi": None}
    r = reference_from_record(cont, day_sigma=0.003)
    assert r.sigma == pytest.approx(0.003) and r.source == "daytime"
    halted = {**cont, "state": "halted"}
    assert reference_from_record(halted, day_sigma=0.003).sigma > 0.003
    assert reference_from_record({**model, "oracle_price": None}, day_sigma=0.003) is None


def test_daytime_sigma_uses_only_past_closes():
    idx = [date(2026, 11, 1) + pd.Timedelta(days=i) for i in range(90)]
    idx = [d.date() if hasattr(d, "date") else d for d in idx]
    rng = np.random.default_rng(2)
    closes = pd.Series(50 * np.exp(np.cumsum(rng.normal(0, 0.012, 90))), index=idx)
    day = idx[70]
    s = daytime_sigma(closes, day)
    moved = closes.copy()
    moved.iloc[70:] *= 1.5
    assert daytime_sigma(moved, day) == s
    # About daily vol * sqrt(20 min / 360 min).
    assert s == pytest.approx(0.012 * np.sqrt(20 / 360), rel=0.35)


# --- bot on the exchange ------------------------------------------------------------------------

def test_bot_refresh_posts_diffs_and_respects_limits():
    from bots.marketmaker import MarketMakerBot
    from engine.reference import Reference

    tk = "BHP.AX"
    x = Exchange([tk])
    now = syd("2026-12-15", "12:00")
    ref = Reference(ticker=tk, now=now, state=SessionState.CONTINUOUS, price=45.0, sigma=0.003, source="daytime")
    x.set_reference(tk, ref.price, ref.sigma, now)
    bot = MarketMakerBot(P, x, [tk], {tk: 45.0})
    assert x.accounts["t"].position_limits[tk] == int(500_000 / 45.0)
    assert bot.refresh(tk, ref, now)
    first = {o["id"] for o in x.account_view("t")["open_orders"]}
    assert len(first) == 6
    # Same inputs a second later: nothing changes, orders keep their time priority.
    bot.refresh(tk, ref, now + pd.Timedelta(seconds=1))
    assert {o["id"] for o in x.account_view("t")["open_orders"]} == first
    # Users hammer the bids; the bot's inventory never passes its limit.
    x.open_account("u", kind="user", cash=1e9, positions={tk: 10**6})
    for k in range(200):
        t = now + pd.Timedelta(seconds=2 + k)
        x.place("u", tk, "sell", 2_000, t, order_type="market")
        bot.refresh(tk, ref, t)
        assert abs(x.accounts["t"].positions.get(tk, 0)) <= x.accounts["t"].position_limits[tk]
    assert x.accounts["t"].positions[tk] > 0.8 * x.accounts["t"].position_limits[tk]
    assert not [o for o in x.account_view("t")["open_orders"] if o["side"] == "buy"] or \
        sum(o["remaining"] for o in x.account_view("t")["open_orders"] if o["side"] == "buy") \
        <= x.accounts["t"].position_limits[tk] - x.accounts["t"].positions[tk]


def test_user_flow_signal_counts_users_only_and_decays():
    tk = "BHP.AX"
    x = Exchange([tk], flow_halflife_minutes=30)
    now = syd("2026-12-15", "12:00")
    x.set_reference(tk, 45.0, 0.003, now)
    x.open_account("u", kind="user", cash=1e7)
    x.open_account("b1", kind="bot", position_limits={tk: 10**6})
    x.open_account("b2", kind="bot", position_limits={tk: 10**6})
    x.place("b1", tk, "sell", 1000, now, price=45.05)
    x.place("b2", tk, "buy", 500, now, order_type="market")       # bot-to-bot: no user flow
    assert x.user_flow(tk, now) == 0.0
    x.place("u", tk, "buy", 400, now, order_type="market")
    f0 = x.user_flow(tk, now)
    assert f0 == pytest.approx(400 * 45.05)
    assert x.user_flow(tk, now + pd.Timedelta(minutes=30)) == pytest.approx(f0 / 2)
