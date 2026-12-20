"""Phase 3 liquidations, insurance fund and auto-deleveraging (written before the
liquidation engine in engine/perps.py).

Below maintenance (value at the MARK, never the last trade): cancel the account's orders,
close through the book just enough to restore value >= 1.25 x maintenance (partial); what
a thin book cannot take, the insurance fund takes over at the mark. At or below 2/3 of
maintenance the fund takes every position over at the mark, keeping any margin left and
paying any deficit. If the fund
cannot pay, ADL: the positions are closed against the opposite side at the bankruptcy
price, ranked by unrealised PnL % x leverage (house bots count as 1x). The fund unwinds
what it took over through the book; if its own value goes negative its positions are
ADL'd too. Liquidations pause in the opening auction and the open handover window.
Conservation: cash, PnL, funding, fees and the fund always sum to the deposits.
"""
import math

import numpy as np
import pandas as pd
import pytest

from config.perps import INSURANCE_ACCOUNT
from engine.perps import PerpExchange
from engine.ticks import from_units, round_down, round_up

TK = "BHP.AX"
T0 = pd.Timestamp("2026-12-15T02:00:00Z")      # 13:00 Sydney
S = pd.Timedelta(seconds=1)


def make(insurance=1_000_000.0, max_move=1e6, tickers=(TK,)):
    x = PerpExchange(list(tickers), insurance_cash=insurance, mark_max_move_bps_per_second=max_move)
    x.open_account("mm", kind="bot", position_limits={tk: 10_000_000 for tk in tickers})
    return x


def at(x, price, now, state="continuous", source="asx_delayed", sigma=0.02, spread=0.01, depth=100_000,
       quote=True, step=True, tk=TK):
    x.update_oracle(tk, price, sigma, now, state, source)
    x.cancel_all("mm", tk)
    if quote:
        assert x.place("mm", tk, "buy", depth, now, price=from_units(round_down(price - spread))).ok
        assert x.place("mm", tk, "sell", depth, now, price=from_units(round_up(price + spread))).ok
    if step:
        x.step(now)


def long_alice(x, qty=1_900, lev=10, cash=10_000.0, now=T0):
    x.open_margin_account("alice", cash)
    x.set_leverage("alice", TK, lev)
    r = x.place("alice", TK, "buy", qty, now, order_type="market")
    assert r.ok and r.order.filled == qty


def conserved(x):
    assert x.total_value_units() == x.deposits_units
    assert all(v == 0 for v in x.net_positions().values())


# --- trigger ----------------------------------------------------------------------------------------

def test_trigger_uses_the_mark_not_the_last_trade():
    x = make()
    at(x, 50.0, T0)
    long_alice(x)
    at(x, 50.0, T0 + S, quote=False)                           # book pulled for a moment
    # a print far down (inside the band) between two other accounts
    x.open_margin_account("p", 100_000.0)
    x.open_margin_account("q", 100_000.0)
    assert x.place("p", TK, "buy", 10, T0 + 2 * S, price=47.1).ok
    assert x.place("q", TK, "sell", 10, T0 + 2 * S, price=47.1).ok
    assert x.last_price[TK] == 47.1
    at(x, 50.0, T0 + 3 * S)
    acct = x.accounts["alice"]
    value_at_last = acct.cash_units / 1000 + 1_900 * 47.1
    assert value_at_last < 1_900 * 47.1 * 0.05                 # the last trade alone would liquidate
    assert x.mark(TK) == pytest.approx(50.0, abs=0.02)
    assert x.liquidation_log == [] and acct.positions[TK] == 1_900
    at(x, 46.9, T0 + 4 * S)                                    # the mark itself falls
    assert x.liquidation_log and x.liquidation_log[0]["account"] == "alice"


# --- partial, backstop, deficit -----------------------------------------------------------------------

def test_partial_liquidation_through_the_book():
    x = make()
    at(x, 50.0, T0)
    long_alice(x)
    at(x, 46.9, T0 + 60 * S)
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "partial" and ev["account"] == "alice"
    q = x.accounts["alice"].positions[TK]
    assert 0 < q < 1_900
    assert ev["qty_closed"] == 1_900 - q
    assert not x.below_maintenance("alice")
    assert x.value("alice") > 0
    conserved(x)


def test_backstop_takes_over_at_the_mark_and_keeps_the_margin():
    x = make()
    at(x, 50.0, T0)
    long_alice(x)
    ins0 = x.value(INSURANCE_ACCOUNT)
    at(x, 46.0, T0 + 60 * S)                                   # value <= 2/3 maintenance
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "backstop" and ev["deficit"] == 0
    assert x.accounts["alice"].positions.get(TK, 0) == 0 and x.accounts["alice"].cash_units == 0
    assert x.accounts[INSURANCE_ACCOUNT].positions[TK] == 1_900
    assert x.value(INSURANCE_ACCOUNT) > ins0                   # it kept alice's remaining margin
    conserved(x)
    at(x, 46.0, T0 + 61 * S)                                   # then unwinds through the book
    assert x.accounts[INSURANCE_ACCOUNT].positions.get(TK, 0) == 0
    conserved(x)


def test_insurance_pays_a_deficit():
    x = make()
    at(x, 50.0, T0)
    long_alice(x)
    ins0 = x.value(INSURANCE_ACCOUNT)
    at(x, 44.0, T0 + 60 * S)                                   # alice's value is negative
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "backstop" and ev["deficit"] == pytest.approx(1_900 * 6.01 - 10_000 + 42.88, abs=1.0)
    assert x.accounts["alice"].cash_units == 0 and not any(x.accounts["alice"].positions.values())
    assert x.value(INSURANCE_ACCOUNT) == pytest.approx(ins0 - ev["deficit"], abs=1.0)
    assert x.adl_log == []
    conserved(x)


# --- ADL ------------------------------------------------------------------------------------------------

def test_adl_when_the_fund_cannot_pay_ranked_and_at_the_bankruptcy_price():
    x = make(insurance=0.0)
    at(x, 50.0, T0)
    long_alice(x)                                              # mm is short 1,900
    x.open_margin_account("bob", 10_000.0)
    x.set_leverage("bob", TK, 5)
    assert x.place("bob", TK, "sell", 500, T0, order_type="market").ok     # bob short 500, mm short 1,400
    assert x.accounts["mm"].positions[TK] == -1_400
    at(x, 44.0, T0 + 60 * S, quote=False)
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "adl" and ev["deficit"] > 0
    fills = [f for f in x.adl_log if f["bankrupt"] == "alice"]
    assert [f["counterparty"] for f in fills] == ["bob", INSURANCE_ACCOUNT]  # users first; house bots exempt
    assert [f["qty"] for f in fills] == [500, 1_400]
    p_b = fills[0]["price"]
    assert p_b > 44.0 and p_b == pytest.approx(44.0 + ev["deficit"] / 1_900, abs=0.01)   # worse than the mark for shorts
    assert x.accounts["alice"].cash_units == 0 and not any(x.accounts["alice"].positions.values())
    assert x.accounts["bob"].positions.get(TK, 0) == 0 and x.accounts["mm"].positions.get(TK, 0) == -1_400
    assert x.accounts[INSURANCE_ACCOUNT].positions[TK] == 1_400              # the fund takes the rest
    assert x.value("bob") > 10_000.0                           # still profitable, less so
    conserved(x)


def test_insurance_fund_with_negative_value_is_deleveraged():
    """Against users only (house bots are exempt from ADL); the rest stays with the fund."""
    x = make(insurance=3_000.0)
    at(x, 50.0, T0)
    long_alice(x)                                              # mm short 1,900
    x.open_margin_account("dave", 20_000.0)
    assert x.place("dave", TK, "sell", 1_000, T0, order_type="market").ok   # dave short 1,000, mm short 900
    at(x, 46.0, T0 + 60 * S, quote=False)                      # backstop: the fund holds 1,900 long
    assert x.accounts[INSURANCE_ACCOUNT].positions[TK] == 1_900
    at(x, 42.0, T0 + 61 * S, quote=False)                      # no book to unwind into; fund value < 0
    fills = [f for f in x.adl_log if f["bankrupt"] == INSURANCE_ACCOUNT]
    assert [(f["counterparty"], f["qty"]) for f in fills] == [("dave", 1_000)]
    assert x.accounts[INSURANCE_ACCOUNT].positions[TK] == 900 and x.accounts["mm"].positions[TK] == -900
    conserved(x)


# --- pauses ----------------------------------------------------------------------------------------------

def test_no_liquidations_in_the_opening_auction():
    x = make()
    at(x, 50.0, T0, state="pre_open", source="model")
    long_alice(x, qty=900, lev=5)
    x.accounts["alice"].cash_units -= 7_000_000                # push it under maintenance
    at(x, 50.0, T0 + S, state="opening_auction", source="hold_auction")
    assert x.below_maintenance("alice") and x.liquidation_log == []
    at(x, 50.0, T0 + 2 * S, state="pre_open", source="model")
    assert x.liquidation_log and x.liquidation_log[0]["account"] == "alice"


def test_liquidations_pause_during_the_open_handover():
    x = make()
    at(x, 50.0, T0, state="opening_auction", source="hold_auction")
    long_alice(x, qty=900, lev=5)
    at(x, 50.5, T0 + 60 * S, source="asx_open_print")         # the open: handover starts (90 s)
    assert x.liquidations_paused(TK, T0 + 60 * S)
    x.accounts["alice"].cash_units -= 8_500_000
    at(x, 50.5, T0 + 120 * S, source="asx_open_print")
    assert x.below_maintenance("alice") and x.liquidation_log == []
    at(x, 50.5, T0 + 151 * S, source="asx_open_print")        # window over
    assert not x.liquidations_paused(TK, T0 + 151 * S)
    assert x.liquidation_log and x.liquidation_log[0]["account"] == "alice"


def test_leverage_drop_at_1611_partially_liquidates_not_closes():
    x = make()
    at(x, 50.0, T0)
    long_alice(x, qty=1_950, lev=10)
    assert not x.below_maintenance("alice")
    t1611 = T0 + 3 * 3600 * S
    at(x, 49.8, t1611, state="overnight", source="model")                 # 10x -> 5x, maintenance 5% -> 10%
    assert x.liquidation_log == []                                        # phased in over 30 minutes
    at(x, 49.8, t1611 + 30 * 60 * S, state="overnight", source="model")
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "partial" and ev["state"] == "overnight"
    assert 0 < x.accounts["alice"].positions[TK] < 1_950
    assert not x.below_maintenance("alice")
    conserved(x)


def test_isolated_liquidation_leaves_the_cross_balance_alone():
    x = make()
    at(x, 50.0, T0)
    x.open_margin_account("carol", 20_000.0)
    assert x.place_perp("carol", TK, "buy", 1_900, T0, order_type="market", leverage=10, isolated=True).ok
    cross_before = x.value("carol")
    at(x, 46.0, T0 + 60 * S)
    assert any(ev["account"] == "carol~BHP.AX" for ev in x.liquidation_log)
    assert x.value("carol") == pytest.approx(cross_before)
    conserved(x)


# --- conservation over a rough random path ------------------------------------------------------------------

def test_conservation_with_funding_liquidations_and_adl():
    rng = np.random.default_rng(11)
    tickers = (TK, "CBA.AX")
    x = make(insurance=2_000.0, max_move=5.0, tickers=tickers)
    base = {TK: 50.0, "CBA.AX": 150.0}
    now = pd.Timestamp("2026-12-15T04:30:00Z")
    for tk in tickers:
        at(x, base[tk], now, tk=tk, step=False)
    x.step(now)
    users = [f"u{i}" for i in range(12)]
    for u in users:
        x.open_margin_account(u, float(rng.integers(3_000, 30_000)))
    price = dict(base)
    states = ["continuous"] * 30 + ["closing_auction"] * 5 + ["overnight"] * 40 + ["weekend_holiday"] * 25
    for i, st in enumerate(states * 2):
        now = now + pd.Timedelta(minutes=2)
        src = {"continuous": "asx_delayed", "closing_auction": "hold_last_price"}.get(st, "model")
        for tk in tickers:
            jump = rng.normal(0, 0.03) if rng.random() < 0.05 else rng.normal(0, 0.004)
            price[tk] = round(price[tk] * math.exp(jump), 2)
            at(x, price[tk], now, state=st, source=src, sigma=0.02, depth=int(rng.integers(200, 3_000)),
               tk=tk, step=False)
        for _ in range(6):
            u = users[rng.integers(len(users))]
            tk = tickers[rng.integers(2)]
            x.place_perp(u, tk, "buy" if rng.random() < 0.5 else "sell", int(rng.integers(10, 400)), now,
                         order_type="market", leverage=int(rng.integers(1, 11)), isolated=bool(rng.random() < 0.3))
        x.step(now)
        conserved(x)
    assert x.liquidation_log, "the path should liquidate someone"
    assert x.funding_log
    assert sum(x.value(a) for a in x.accounts) == pytest.approx(x.deposits_units / 1000, abs=1e-6)


def test_thin_book_backstop_takes_only_the_unfilled_part():
    """Found in the Phase 3 simulation: a partial liquidation the book cannot absorb (thin
    weekend book) must not forfeit the whole account. While the account is above 2/3 of
    maintenance the fund takes over only the unfilled part, at the mark."""
    x = make()
    at(x, 50.0, T0)
    long_alice(x)
    at(x, 46.9, T0 + 60 * S, depth=100)                        # only 100 shares bid
    ev = x.liquidation_log[-1]
    assert ev["kind"] == "partial_backstop"
    q = x.accounts["alice"].positions[TK]
    taken = x.accounts[INSURANCE_ACCOUNT].positions[TK]
    assert 0 < q < 1_900 - 100 and taken > 0 and q + taken + 100 == 1_900
    assert not x.below_maintenance("alice") and x.value("alice") > 3_000
    conserved(x)
