"""Phase 3 margin and leverage by session state (written before engine/margin.py and
engine/perps.py).

Stand-in for the Aureous model (Hyperliquid's public margin model): initial margin =
notional / leverage, maintenance = half the initial margin at the state's max leverage,
cross by default, isolated optional, liquidation below maintenance (C3).
State-change rule: maintenance follows the current state; existing positions are not
grandfathered; new risk above the new max leverage is refused; reducing is always allowed.
"""
from pathlib import Path

import pandas as pd
import pytest

from config.market import SESSION_POLICY, STATE_PARAMS
from config.perps import INSURANCE_ACCOUNT, MAKER_FEE_BPS, TAKER_FEE_BPS
from engine.margin import (
    effective_leverage, initial_margin, liquidation_price, maintenance_margin,
)
from engine.perps import PerpExchange
from session.policy import liquidations_allowed, maintenance_rate, max_leverage, policy
from session.state import SessionState

T0 = pd.Timestamp("2026-12-15T02:00:00Z")      # 13:00 Sydney, continuous


# --- the policy table --------------------------------------------------------------------------

def test_max_leverage_by_state_is_the_plan_table():
    want = {"continuous": 10, "closing_auction": 10, "overnight": 5, "pre_open": 5, "opening_auction": 5,
            "weekend_holiday": 3, "halted": 3}
    assert {s.value: max_leverage(s) for s in SessionState} == want
    assert [s.value for s in SessionState if not liquidations_allowed(s)] == ["opening_auction"]


def test_maintenance_is_half_the_initial_margin_at_max_leverage():
    assert maintenance_rate(SessionState.CONTINUOUS) == pytest.approx(0.05)
    assert maintenance_rate(SessionState.OVERNIGHT) == pytest.approx(0.10)
    assert maintenance_rate(SessionState.WEEKEND_HOLIDAY) == pytest.approx(1 / 6)
    for s in SessionState:
        assert maintenance_margin(1000.0, s) == pytest.approx(0.5 * initial_margin(1000.0, max_leverage(s)))


def test_one_table_drives_bots_and_leverage():
    assert set(SESSION_POLICY) == {s.value for s in SessionState}
    for s, p in SESSION_POLICY.items():
        assert STATE_PARAMS[s] == {"spread_mult": p["spread_mult"], "size_mult": p["size_mult"]}
        assert policy(s).spread_mult == p["spread_mult"] and policy(s).oracle_sources


def test_oracle_sources_in_the_table_match_what_phase1_published():
    """Every (state, oracle source) pair in the cached simulation path is in the table."""
    path = Path(__file__).resolve().parent.parent / "data" / "sim" / "fair_2026-12-07_2026-12-18_60s.csv.gz"
    if not path.exists():
        pytest.skip("no cached fair-price path")
    pairs = pd.read_csv(path, usecols=["state", "oracle_source"]).drop_duplicates()
    for state, src in pairs.itertuples(index=False):
        assert src in policy(state).oracle_sources, (state, src)


# --- margin maths ---------------------------------------------------------------------------------

def test_initial_margin_and_effective_leverage():
    assert initial_margin(50_000.0, 10) == pytest.approx(5_000.0)
    assert effective_leverage(10, SessionState.CONTINUOUS) == 10
    assert effective_leverage(10, SessionState.OVERNIGHT) == 5      # the state caps the setting
    assert effective_leverage(2, SessionState.WEEKEND_HOLIDAY) == 2
    with pytest.raises(ValueError):
        initial_margin(1.0, 0)


@pytest.mark.parametrize("q", [100, -100])
@pytest.mark.parametrize("mmr", [0.05, 0.10])
def test_liquidation_price_is_where_value_equals_maintenance(q, mmr):
    price, lev = 50.0, 5
    cash = -q * price + abs(q) * price / lev             # opened at 5x: value = initial margin
    p = liquidation_price(q, cash, mmr)
    assert cash + q * p == pytest.approx(abs(q) * p * mmr)
    assert (p < price) if q > 0 else (p > price)
    # a long at 5x with 5% maintenance is liquidated after a fall of about 1/5 - 5%
    if q > 0 and mmr == 0.05:
        assert p == pytest.approx(price * (1 - 1 / lev) / (1 - mmr))


def test_liquidation_price_none_when_never_liquidated():
    assert liquidation_price(100, 10_000.0, 0.05) is None      # long fully covered by cash
    assert liquidation_price(0, 1.0, 0.05) is None


# --- exchange: accounts, orders, the state-change rule ----------------------------------------------

def make_x(state="continuous", price=50.0):
    x = PerpExchange(["BHP.AX", "CBA.AX"])
    for tk, p in (("BHP.AX", price), ("CBA.AX", 150.0)):
        x.update_oracle(tk, p, 0.003, T0, state, "asx_delayed" if state == "continuous" else "model")
    x.open_account("mm", kind="bot", position_limits={"BHP.AX": 1_000_000, "CBA.AX": 1_000_000})
    return x


def quote(x, tk="BHP.AX", bid=49.99, ask=50.01, qty=100_000, now=T0):
    x.cancel_all("mm", tk)
    assert x.place("mm", tk, "buy", qty, now, price=bid).ok
    assert x.place("mm", tk, "sell", qty, now, price=ask).ok


def test_open_margin_account_and_insurance_fund():
    x = make_x()
    x.open_margin_account("alice", 10_000.0)
    v = x.account_summary("alice")
    assert v["value"] == pytest.approx(10_000.0) and v["mode"] == "cross" and v["positions"] == []
    assert x.accounts[INSURANCE_ACCOUNT].kind == "insurance"


def test_order_within_leverage_is_accepted_and_above_is_refused():
    x = make_x()
    quote(x)
    x.open_margin_account("alice", 10_000.0)
    x.set_leverage("alice", "BHP.AX", 10)
    r = x.place("alice", "BHP.AX", "buy", 1_900, T0, order_type="market")       # ~A$95k at 10x
    assert r.ok and r.order.filled == 1_900
    r = x.place("alice", "BHP.AX", "buy", 300, T0, order_type="market")         # would need > A$10k
    assert not r.ok and r.reason == "insufficient_margin"
    s = x.account_summary("alice")
    assert s["positions"][0]["qty"] == 1_900 and s["positions"][0]["entry_price"] == pytest.approx(50.01)


def test_leverage_setting_is_capped_and_validated():
    x = make_x()
    x.open_margin_account("alice", 10_000.0)
    assert x.set_leverage("alice", "BHP.AX", 10) is None
    assert x.set_leverage("alice", "BHP.AX", 11) == "leverage_out_of_range"
    assert x.set_leverage("alice", "BHP.AX", 0) == "leverage_out_of_range"
    assert x.leverage_of("alice", "BHP.AX") == 10


def test_fees_go_to_the_insurance_fund_and_cash_is_conserved():
    x = make_x()
    quote(x)
    x.open_margin_account("alice", 10_000.0)
    total0 = sum(a.cash_units for a in x.accounts.values())
    ins0 = x.accounts[INSURANCE_ACCOUNT].cash_units
    r = x.place("alice", "BHP.AX", "buy", 100, T0, order_type="market")
    notional_units = 50_010 * 100
    taker = round(notional_units * TAKER_FEE_BPS / 1e4)
    maker = round(notional_units * MAKER_FEE_BPS / 1e4)
    assert r.ok
    assert maker > 0
    assert x.accounts[INSURANCE_ACCOUNT].cash_units - ins0 == taker      # the maker is a house bot: no fee
    assert sum(a.cash_units for a in x.accounts.values()) == total0
    assert sum(a.positions.get("BHP.AX", 0) for a in x.accounts.values()) == 0


def test_state_change_keeps_positions_but_blocks_new_risk():
    """16:11: max leverage 10x -> 5x. A ~9.8x position is not closed by the change itself, new
    risk needs the 5x initial margin at once, and maintenance rises from 5% to 10% over the
    next 30 minutes (decision 1 after Phase 3); reducing is allowed."""
    x = make_x()
    quote(x)
    x.open_margin_account("alice", 10_000.0)
    x.set_leverage("alice", "BHP.AX", 10)
    assert x.place("alice", "BHP.AX", "buy", 1_950, T0, order_type="market").ok      # ~9.8x
    assert not x.below_maintenance("alice")
    later = T0 + pd.Timedelta(hours=4)
    x.update_oracle("BHP.AX", 49.8, 0.003, later, "overnight", "model")
    x.update_oracle("CBA.AX", 150.0, 0.003, later, "overnight", "model")
    quote(x, now=later)
    s = x.account_summary("alice")
    assert s["positions"][0]["qty"] == 1_950                                        # not grandfathered, not closed
    assert s["maintenance"] == pytest.approx(1_950 * 49.8 * 0.05, rel=1e-3)        # phase-in starts at the old rate
    assert s["positions"][0]["max_leverage"] == 5 and s["positions"][0]["leverage_phase"] is not None
    for tk, p in (("BHP.AX", 49.8), ("CBA.AX", 150.0)):
        x.update_oracle(tk, p, 0.003, later + pd.Timedelta(minutes=30), "overnight", "model")
    assert x.account_summary("alice")["maintenance"] == pytest.approx(1_950 * 49.8 * 0.10, rel=1e-3)
    assert x.below_maintenance("alice")                                             # liquidation engine's job (C3)
    r = x.place("alice", "CBA.AX", "buy", 1, later, order_type="market")
    assert not r.ok and r.reason == "insufficient_margin"                           # new risk refused
    r = x.place("alice", "BHP.AX", "sell", 600, later, order_type="market")          # reducing is fine
    assert r.ok and r.order.filled == 600


def test_reduce_only_never_increases():
    x = make_x()
    quote(x)
    x.open_margin_account("alice", 10_000.0)
    assert x.place("alice", "BHP.AX", "buy", 100, T0, order_type="market").ok
    r = x.place("alice", "BHP.AX", "sell", 150, T0, order_type="market", reduce_only=True)
    assert not r.ok and r.reason == "reduce_only_would_increase"
    assert x.place("alice", "BHP.AX", "sell", 100, T0, order_type="market", reduce_only=True).ok


def test_shorts_are_allowed_with_margin():
    x = make_x()
    quote(x)
    x.open_margin_account("bob", 10_000.0)
    r = x.place("bob", "BHP.AX", "sell", 500, T0, order_type="market")
    assert r.ok and x.account_summary("bob")["positions"][0]["qty"] == -500


def test_isolated_position_has_its_own_margin():
    x = make_x()
    quote(x)
    x.open_margin_account("carol", 10_000.0)
    r = x.place_perp("carol", "BHP.AX", "buy", 400, T0, order_type="market", leverage=5, isolated=True)
    assert r.ok
    s = x.account_summary("carol")
    iso = s["isolated"]["BHP.AX"]
    assert iso["positions"][0]["qty"] == 400
    assert iso["value"] == pytest.approx(400 * 50.01 / 5, rel=0.02)                 # its margin moved over
    assert s["value"] == pytest.approx(10_000.0 - iso["value"], rel=0.01)
    assert s["positions"] == []                                                     # cross side untouched
    assert x.add_isolated_margin("carol", "BHP.AX", 500.0, T0) is None
    assert x.add_isolated_margin("carol", "BHP.AX", -1e6, T0) == "insufficient_isolated_margin"
    assert x.place("carol~BHP.AX", "CBA.AX", "buy", 1, T0, order_type="market").reason == "isolated_wrong_ticker"


def test_entry_price_tracks_adds_reductions_and_flips():
    x = make_x()
    quote(x, bid=49.99, ask=50.01)
    x.open_margin_account("dan", 50_000.0)
    x.set_leverage("dan", "BHP.AX", 5)
    x.place("dan", "BHP.AX", "buy", 100, T0, order_type="market")
    quote(x, bid=50.19, ask=50.21)
    x.place("dan", "BHP.AX", "buy", 100, T0, order_type="market")
    assert x.entry_price("dan", "BHP.AX") == pytest.approx(50.11)
    x.place("dan", "BHP.AX", "sell", 50, T0, order_type="market")
    assert x.entry_price("dan", "BHP.AX") == pytest.approx(50.11)
    x.place("dan", "BHP.AX", "sell", 250, T0, order_type="market")                  # flips to -100
    assert x.account_summary("dan")["positions"][0]["qty"] == -100
    assert x.entry_price("dan", "BHP.AX") == pytest.approx(50.19)


def test_conservation_over_random_trading():
    """Cash (incl. fees to the insurance fund) sums to deposits; positions net to zero."""
    import numpy as np

    rng = np.random.default_rng(3)
    x = make_x()
    quote(x)
    users = [f"u{i}" for i in range(8)]
    for u in users:
        x.open_margin_account(u, float(rng.integers(2_000, 50_000)))
        x.set_leverage(u, "BHP.AX", int(rng.integers(1, 11)))
    for i in range(1_500):
        u = users[rng.integers(len(users))]
        side = "buy" if rng.random() < 0.5 else "sell"
        qty = int(rng.integers(1, 400))
        if rng.random() < 0.4:
            x.place(u, "BHP.AX", side, qty, T0, order_type="market")
        else:
            px = round(50.0 + float(rng.integers(-20, 21)) / 100, 2)
            x.place_perp(u, "BHP.AX", side, qty, T0, price=px, isolated=bool(rng.random() < 0.2))
        if i % 100 == 0:
            quote(x)
        if i % 50 == 0:
            x.sweep_isolated()
    assert x.total_value_units() == x.deposits_units
    assert x.net_positions() == {"BHP.AX": 0, "CBA.AX": 0}
    total_value = sum(x.value(a) for a in x.accounts)
    assert total_value == pytest.approx(x.deposits_units / 1000, abs=1e-6)
    assert x.fees_units > 0


def test_free_margin_is_value_minus_initial_even_with_negative_cash():
    """Found writing the API: a cross long is bought with cash, so cash goes negative while
    value stays positive. Free margin for an isolated top-up is value - initial, not cash."""
    x = make_x()
    quote(x)
    quote(x, tk="CBA.AX", bid=149.99, ask=150.01)
    x.open_margin_account("erin", 20_000.0)
    x.set_leverage("erin", "BHP.AX", 10)
    assert x.place("erin", "BHP.AX", "buy", 2_000, T0, order_type="market").ok
    assert x.accounts["erin"].cash_units < 0
    r = x.place_perp("erin", "CBA.AX", "sell", 20, T0, order_type="market", leverage=5, isolated=True)
    assert r.ok
    assert x.add_isolated_margin("erin", "CBA.AX", 100.0) is None
    assert x.add_isolated_margin("erin", "CBA.AX", -50.0) is None
