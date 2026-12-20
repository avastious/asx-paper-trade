"""Matching engine and paper accounts (written before engine/exchange.py).

Invariants: price-time priority, trades at the resting price, partial fills,
cancels, market orders are immediate-or-cancel, no self-trade, the price band
around the oracle, no negative cash or short positions for users, hard position
limits for bots, conservation of cash and shares, trade log and persistence.
"""
import json

import numpy as np
import pandas as pd
import pytest

from engine.exchange import Exchange

T0 = pd.Timestamp("2026-12-14T01:00:00Z")
TK = "BHP.AX"


def t(sec: float) -> pd.Timestamp:
    return T0 + pd.Timedelta(seconds=sec)


@pytest.fixture
def ex():
    x = Exchange([TK, "CBA.AX"], band_sigmas=3.0, band_min_bps=25.0)
    x.set_reference(TK, 100.0, 0.01, T0)  # band = 100 * exp(+-0.03) = [97.04, 103.05]
    for name in ["a", "b", "c"]:
        x.open_account(name, kind="user", cash=1_000_000.0, positions={TK: 10_000})
    x.open_account("bot", kind="bot", position_limits={TK: 5_000})
    return x


def test_price_time_priority_and_trade_at_resting_price(ex):
    ex.place("a", TK, "sell", 100, t(1), price=100.10)
    ex.place("b", TK, "sell", 100, t(2), price=100.10)
    ex.place("c", TK, "sell", 100, t(3), price=100.05)   # better price, later time
    r = ex.place("bot", TK, "buy", 250, t(4), price=100.20)
    assert r.ok
    fills = [(tr.seller, tr.price, tr.qty) for tr in r.trades]
    assert fills == [("c", 100.05, 100), ("a", 100.10, 100), ("b", 100.10, 50)]
    assert r.order.status == "filled"
    book = ex.depth(TK)
    assert book["asks"] == [(100.10, 50, 1)] and book["bids"] == []


def test_partial_fill_rests_the_remainder_at_its_limit(ex):
    ex.place("a", TK, "sell", 100, t(1), price=100.00)
    r = ex.place("b", TK, "buy", 300, t(2), price=100.02)
    assert [tr.qty for tr in r.trades] == [100]
    assert r.order.status == "partial" and r.order.remaining == 200
    assert ex.best_bid(TK) == 100.02 and ex.best_ask(TK) is None
    r2 = ex.place("c", TK, "sell", 50, t(3), order_type="market")
    assert r2.trades[0].price == 100.02 and r2.trades[0].buyer == "b"
    assert ex.order(r.order.id).remaining == 150


def test_market_order_is_immediate_or_cancel(ex):
    r = ex.place("a", TK, "buy", 100, t(1), order_type="market")
    assert r.ok and r.trades == [] and r.order.status == "cancelled"
    ex.place("b", TK, "sell", 40, t(2), price=100.0)
    r = ex.place("a", TK, "buy", 100, t(3), order_type="market")
    assert sum(tr.qty for tr in r.trades) == 40 and r.order.status == "cancelled"
    assert r.order.remaining == 60 and ex.depth(TK)["bids"] == []


def test_cancel(ex):
    r = ex.place("a", TK, "buy", 100, t(1), price=99.0)
    before = ex.account_view("a")["available_cash"]
    assert not ex.cancel("b", r.order.id, t(2))           # not yours
    assert ex.cancel("a", r.order.id, t(2))
    assert not ex.cancel("a", r.order.id, t(3))           # already gone
    assert ex.depth(TK)["bids"] == []
    assert ex.account_view("a")["available_cash"] == pytest.approx(before + 9_900.0)
    assert ex.order(r.order.id).status == "cancelled"


def test_no_self_trade_cancels_the_resting_order(ex):
    ex.place("bot", TK, "sell", 100, t(1), price=100.00)
    ex.place("a", TK, "sell", 100, t(2), price=100.01)
    r = ex.place("bot", TK, "buy", 100, t(3), price=100.05)
    assert [(tr.seller, tr.price) for tr in r.trades] == [("a", 100.01)]
    assert all(tr.buyer != tr.seller for tr in ex.trades())
    assert ex.account_view("bot")["open_orders"] == []
    assert ex.account_view("bot")["positions"][TK] == 100


def test_band_rejects_orders_outside_and_market_orders_stop_at_the_band(ex):
    assert ex.place("a", TK, "buy", 10, t(1), price=97.10).ok
    r = ex.place("a", TK, "buy", 10, t(1), price=97.00)
    assert not r.ok and r.reason == "outside_price_band"
    assert ex.place("a", TK, "sell", 10, t(1), price=103.00).ok
    assert ex.place("a", TK, "sell", 10, t(1), price=103.10).reason == "outside_price_band"
    lo, hi = ex.band(TK)
    assert lo == pytest.approx(100 * np.exp(-0.03)) and hi == pytest.approx(100 * np.exp(0.03))
    # The minimum band applies when uncertainty is tiny.
    ex.set_reference("CBA.AX", 100.0, 0.0001, T0)
    lo, hi = ex.band("CBA.AX")
    assert hi == pytest.approx(100 * np.exp(0.0025))


def test_band_move_purges_resting_orders_outside_it(ex):
    keep = ex.place("a", TK, "buy", 10, t(1), price=99.50).order
    gone = ex.place("b", TK, "sell", 10, t(1), price=102.50).order
    cancelled = ex.set_reference(TK, 97.0, 0.01, t(2))   # new band [94.13, 99.95]
    assert [o.id for o in cancelled] == [gone.id]
    assert ex.order(gone.id).status == "cancelled" and ex.order(gone.id).reason == "outside_price_band"
    assert ex.order(keep.id).status == "open"


def test_no_reference_no_trading():
    x = Exchange([TK])
    x.open_account("a", kind="user", cash=1000.0)
    assert x.place("a", TK, "buy", 1, T0, price=10.0).reason == "no_reference_price"


def test_input_validation(ex):
    assert ex.place("a", TK, "buy", 10, t(1), price=100.005).reason == "price_not_on_tick"
    assert ex.place("a", TK, "buy", 0, t(1), price=100.0).reason == "bad_quantity"
    assert ex.place("a", TK, "buy", 1.5, t(1), price=100.0).reason == "bad_quantity"
    assert ex.place("a", "XXX.AX", "buy", 1, t(1), price=100.0).reason == "unknown_ticker"
    assert ex.place("zz", TK, "buy", 1, t(1), price=100.0).reason == "unknown_account"
    assert ex.place("a", TK, "hold", 1, t(1), price=100.0).reason == "bad_side"
    assert ex.place("a", TK, "buy", 1, t(1)).reason == "limit_needs_price"
    with pytest.raises(ValueError):
        ex.place("a", TK, "buy", 1, pd.Timestamp("2026-12-14 01:00"), price=100.0)  # naive time


def test_users_cannot_buy_beyond_cash_or_sell_beyond_position():
    x = Exchange([TK])
    x.set_reference(TK, 100.0, 0.01, T0)
    x.open_account("u", kind="user", cash=10_000.0, positions={TK: 50})
    x.open_account("mm", kind="bot", position_limits={TK: 10_000})
    assert x.place("u", TK, "buy", 102, t(1), price=99.0).reason == "insufficient_cash"
    assert x.place("u", TK, "buy", 60, t(1), price=99.0).ok          # reserves 5,940
    assert x.place("u", TK, "buy", 50, t(1), price=99.0).reason == "insufficient_cash"
    assert x.place("u", TK, "sell", 51, t(1), price=101.0).reason == "insufficient_position"
    assert x.place("u", TK, "sell", 30, t(1), price=101.0).ok
    assert x.place("u", TK, "sell", 30, t(1), order_type="market").reason == "insufficient_position"
    # A market buy whose sweep would cost more than the free cash is rejected.
    x.place("mm", TK, "sell", 100, t(2), price=100.0)
    assert x.place("u", TK, "buy", 50, t(3), order_type="market").reason == "insufficient_cash"
    r = x.place("u", TK, "buy", 40, t(3), order_type="market")
    assert r.ok and sum(tr.qty for tr in r.trades) == 40
    v = x.account_view("u")
    assert v["cash"] == pytest.approx(10_000 - 4_000) and v["available_cash"] >= 0


def test_bot_position_limit_counts_open_orders(ex):
    assert ex.place("bot", TK, "buy", 3_000, t(1), price=99.0).ok
    assert ex.place("bot", TK, "buy", 2_001, t(1), price=98.9).reason == "position_limit"
    assert ex.place("bot", TK, "buy", 2_000, t(1), price=98.9).ok
    # Bots may go short, down to -limit.
    assert ex.place("bot", TK, "sell", 5_000, t(1), price=101.0).ok
    assert ex.place("bot", TK, "sell", 1, t(1), price=101.0).reason == "position_limit"


def test_random_flow_keeps_invariants():
    rng = np.random.default_rng(11)
    x = Exchange([TK])
    x.set_reference(TK, 50.0, 0.01, T0)
    users = [f"u{i}" for i in range(6)]
    for u in users:
        x.open_account(u, kind="user", cash=20_000.0, positions={TK: 300})
    x.open_account("mm", kind="bot", position_limits={TK: 2_000})
    cash0 = sum(x.account_view(a)["cash"] for a in users + ["mm"])
    shares0 = sum(x.account_view(a)["positions"].get(TK, 0) for a in users + ["mm"])
    open_ids = []
    for k in range(3000):
        now = t(k)
        if k % 200 == 0:
            x.set_reference(TK, 50.0 * np.exp(rng.normal(0, 0.01)), 0.01, now)
        who = "mm" if rng.random() < 0.3 else users[rng.integers(len(users))]
        if open_ids and rng.random() < 0.2:
            oid = open_ids.pop(rng.integers(len(open_ids)))
            x.cancel(x.order(oid).account, oid, now)
            continue
        side = "buy" if rng.random() < 0.5 else "sell"
        qty = int(rng.integers(1, 120))
        if rng.random() < 0.3:
            r = x.place(who, TK, side, qty, now, order_type="market")
        else:
            px = round(x.reference(TK)["price"] * np.exp(rng.normal(0, 0.01)), 2)
            r = x.place(who, TK, side, qty, now, price=px)
            if r.ok and r.order.remaining > 0:
                open_ids.append(r.order.id)
        for a in users:
            v = x.account_view(a)
            assert v["cash"] >= -1e-9 and v["available_cash"] >= -1e-9
            assert v["positions"].get(TK, 0) >= 0
        assert abs(x.account_view("mm")["positions"].get(TK, 0)) <= 2_000
        bb, ba = x.best_bid(TK), x.best_ask(TK)
        assert bb is None or ba is None or bb < ba   # the book is never crossed
    assert len(x.trades()) > 100
    assert sum(x.account_view(a)["cash"] for a in users + ["mm"]) == pytest.approx(cash0)
    assert sum(x.account_view(a)["positions"].get(TK, 0) for a in users + ["mm"]) == shares0
    assert all(tr.buyer != tr.seller for tr in x.trades())


def test_trade_log_and_state_round_trip(tmp_path, ex):
    store = tmp_path / "market"
    x = Exchange([TK], store=store)
    x.set_reference(TK, 100.0, 0.01, T0)
    x.open_account("a", kind="user", cash=100_000.0, positions={TK: 100})
    x.open_account("b", kind="user", cash=100_000.0)
    x.place("a", TK, "sell", 30, t(1), price=100.50)
    x.place("a", TK, "sell", 30, t(2), price=100.40)
    x.place("b", TK, "buy", 40, t(3), price=100.50)
    x.place("b", TK, "buy", 10, t(4), price=99.00)
    lines = [json.loads(s) for f in sorted((store / "trades").glob("*.jsonl")) for s in f.read_text().splitlines()]
    assert [(r["price"], r["qty"]) for r in lines] == [(100.40, 30), (100.50, 10)]
    x.save_state()
    y = Exchange.load_state(store)
    assert y.depth(TK) == x.depth(TK)
    assert y.account_view("a") == x.account_view("a") and y.account_view("b") == x.account_view("b")
    # Time priority survives the reload: a new order at the same price queues behind.
    y.open_account("c", kind="user", cash=0.0, positions={TK: 10})
    y.place("c", TK, "sell", 10, t(5), price=100.50)
    r = y.place("b", TK, "buy", 30, t(6), price=100.50)
    assert [tr.seller for tr in r.trades] == ["a", "c"]
