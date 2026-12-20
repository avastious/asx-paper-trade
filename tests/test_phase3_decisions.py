"""User decisions after Phase 3 (written before the code):

1. Leverage drops at a state change (16:11 10x -> 5x, Saturday 00:00 5x -> 3x, a halt, an
   announcement cut) are phased in: the maintenance rate moves linearly from the old to the
   new rate over LEVERAGE_DROP_PHASE_SECONDS (30 minutes) after the change. New risk is
   capped at the new max at once. Step-ups are instant.
2. After the open, max leverage stays at 5x until the oracle has switched to a real ASX
   price for that stock (source no longer a model / held model value); then 10x at once.
3. Parameters unchanged (leverage table, funding cap and divisor, fees 4.5 / 1.5 bps).
4. House bots pay no fees and are not ADL counterparties. If only bots hold the other
   side, the insurance fund takes the rest at the bankruptcy price (the house absorbs it).
"""
import pandas as pd
import pytest

from config.perps import (
    FUNDING_CAP_PER_HOUR, FUNDING_PREMIUM_DIVISOR, INSURANCE_ACCOUNT, LEVERAGE_DROP_PHASE_SECONDS,
    MAKER_FEE_BPS, MODEL_ORACLE_MAX_LEVERAGE, TAKER_FEE_BPS,
)
from engine.margin import LeverageRamp
from engine.perps import PerpExchange
from engine.ticks import from_units, round_down, round_up
from session.policy import max_leverage, max_leverage_for

TK = "BHP.AX"
T0 = pd.Timestamp("2026-12-15T02:00:00Z")      # 13:00 Sydney
S = pd.Timedelta(seconds=1)
M = pd.Timedelta(minutes=1)


def make(insurance=1_000_000.0, tickers=(TK,)):
    x = PerpExchange(list(tickers), insurance_cash=insurance, mark_max_move_bps_per_second=1e6)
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


def conserved(x):
    assert x.total_value_units() == x.deposits_units
    assert all(v == 0 for v in x.net_positions().values())


# --- decision 3: parameters kept ------------------------------------------------------------------

def test_parameters_are_kept():
    assert (TAKER_FEE_BPS, MAKER_FEE_BPS) == (4.5, 1.5)
    assert (FUNDING_CAP_PER_HOUR, FUNDING_PREMIUM_DIVISOR) == (0.001, 8.0)
    assert {s: max_leverage(s) for s in ("continuous", "closing_auction", "overnight", "pre_open",
                                         "opening_auction", "weekend_holiday", "halted")} == {
        "continuous": 10, "closing_auction": 10, "overnight": 5, "pre_open": 5, "opening_auction": 5,
        "weekend_holiday": 3, "halted": 3}
    assert LEVERAGE_DROP_PHASE_SECONDS == 30 * 60


# --- decision 1: the ramp itself --------------------------------------------------------------------

def test_ramp_drop_is_linear_in_maintenance_rate_over_30_minutes():
    r = LeverageRamp()
    assert r.update(T0, 10) == pytest.approx(0.05)
    assert r.update(T0 + M, 5) == pytest.approx(0.05)                 # the change instant: old rate
    assert r.target == 5                                              # new risk: 5x at once
    assert r.update(T0 + 16 * M, 5) == pytest.approx(0.075)           # half way
    assert r.update(T0 + 31 * M, 5) == pytest.approx(0.10)            # done
    assert r.update(T0 + 40 * M, 5) == pytest.approx(0.10) and not r.ramping


def test_ramp_step_up_is_instant_and_a_second_drop_restarts_from_the_current_rate():
    r = LeverageRamp()
    r.update(T0, 5)
    assert r.update(T0 + S, 10) == pytest.approx(0.05) and not r.ramping           # step-up: at once
    r.update(T0 + 10 * M, 5)                                                        # 10x -> 5x
    mid = r.update(T0 + 25 * M, 5)                                                  # half way: 7.5%
    assert mid == pytest.approx(0.075)
    assert r.update(T0 + 25 * M, 3) == pytest.approx(0.075)                         # 5x -> 3x: from 7.5%
    assert r.update(T0 + 40 * M, 3) == pytest.approx(0.075 + 0.5 * (0.5 / 3 - 0.075))
    assert r.update(T0 + 41 * M, 10) == pytest.approx(0.05) and not r.ramping       # step-up mid-ramp


def test_ramp_round_trips_through_state():
    r = LeverageRamp()
    r.update(T0, 10)
    r.update(T0 + M, 5)
    r2 = LeverageRamp.from_dict(r.to_dict())
    assert r2.update(T0 + 16 * M, 5) == pytest.approx(0.075)


# --- decision 1 on the exchange ----------------------------------------------------------------------

def long_alice(x, qty=1_950, lev=10, cash=10_000.0, now=T0):
    x.open_margin_account("alice", cash)
    x.set_leverage("alice", TK, lev)
    r = x.place("alice", TK, "buy", qty, now, order_type="market")
    assert r.ok and r.order.filled == qty


def test_1611_drop_is_phased_so_the_account_is_not_liquidated_at_the_instant():
    x = make()
    at(x, 50.0, T0)
    long_alice(x)                                                        # ~9.8x
    t1611 = T0 + 3 * 3600 * S
    at(x, 49.8, t1611, state="overnight", source="model")                # 10x -> 5x
    assert x.liquidation_log == []                                       # not at the instant
    assert x.maintenance_rate_of(TK) == pytest.approx(0.05)
    assert x.max_leverage_of(TK) == 5                                    # new risk: 5x at once
    x.open_margin_account("bob", 10_000.0)
    assert not x.place_perp("bob", TK, "buy", 1_200, t1611, order_type="market", leverage=10).ok   # ~6x
    assert x.place_perp("bob", TK, "buy", 900, t1611, order_type="market", leverage=10).ok         # ~4.5x
    at(x, 49.8, t1611 + 20 * M, state="overnight", source="model")
    assert x.maintenance_rate_of(TK) == pytest.approx(0.05 + 0.05 * 20 / 30)
    assert not any(e["account"] == "alice" for e in x.liquidation_log)
    for k in range(21, 32):
        at(x, 49.8, t1611 + k * M, state="overnight", source="model")
    ev = [e for e in x.liquidation_log if e["account"] == "alice"]
    assert len(ev) == 1 and ev[0]["kind"] == "partial"
    t_ev = pd.Timestamp(ev[0]["time"])
    assert t1611 + 25 * M <= t_ev <= t1611 + 30 * M                        # later in the window, not at 16:11
    assert x.maintenance_rate_of(TK) == pytest.approx(0.10)
    assert not x.below_maintenance("alice")
    conserved(x)


def test_saturday_and_halt_drops_are_phased_too():
    x = make()
    at(x, 50.0, T0, state="overnight", source="model")
    sat = T0 + 3600 * S
    at(x, 50.0, sat, state="weekend_holiday", source="model")             # 5x -> 3x
    assert x.maintenance_rate_of(TK) == pytest.approx(0.10) and x.max_leverage_of(TK) == 3
    at(x, 50.0, sat + 15 * M, state="weekend_holiday", source="model")
    assert x.maintenance_rate_of(TK) == pytest.approx(0.10 + 0.5 * (0.5 / 3 - 0.10))
    y = make()
    at(y, 50.0, T0)
    at(y, 50.0, T0 + M, state="halted", source="halted_frozen")            # 10x -> 3x
    assert y.maintenance_rate_of(TK) == pytest.approx(0.05) and y.max_leverage_of(TK) == 3
    at(y, 50.0, T0 + 31 * M, state="halted", source="halted_frozen")
    assert y.maintenance_rate_of(TK) == pytest.approx(0.5 / 3)
    at(y, 50.0, T0 + 32 * M)                                                # halt lifted: 10x at once
    assert y.maintenance_rate_of(TK) == pytest.approx(0.05) and y.max_leverage_of(TK) == 10


def test_phase_state_survives_a_restart(tmp_path):
    x = PerpExchange([TK], store=tmp_path, mark_max_move_bps_per_second=1e6)
    x.update_oracle(TK, 50.0, 0.02, T0, "continuous", "asx_delayed")
    x.update_oracle(TK, 50.0, 0.02, T0 + M, "overnight", "model")
    x.save_state()
    y = PerpExchange.load_state(tmp_path)
    y.update_oracle(TK, 50.0, 0.02, T0 + 16 * M, "overnight", "model")
    assert y.maintenance_rate_of(TK) == pytest.approx(0.075)


# --- decision 2: hold 5x until the real open price has arrived ---------------------------------------

def test_max_leverage_for_state_and_source():
    assert MODEL_ORACLE_MAX_LEVERAGE == 5
    assert max_leverage_for("continuous", "hold_awaiting_open_print") == 5
    assert max_leverage_for("continuous", "asx_delayed") == 10
    assert max_leverage_for("continuous", "asx_open_print") == 10
    assert max_leverage_for("closing_auction", "hold_last_price") == 10
    assert max_leverage_for("closing_auction", "hold_awaiting_open_print") == 5
    assert max_leverage_for("weekend_holiday", "model") == 3
    assert max_leverage_for("opening_auction", "hold_auction") == 5


def test_5x_holds_after_the_open_until_the_real_price_arrives_then_10x_at_once():
    x = make()
    at(x, 50.0, T0, state="opening_auction", source="hold_auction")
    at(x, 50.0, T0 + M, state="continuous", source="hold_awaiting_open_print")     # 10:00, no print yet
    assert x.max_leverage_of(TK) == 5 and x.maintenance_rate_of(TK) == pytest.approx(0.10)
    x.open_margin_account("alice", 10_000.0)
    assert not x.place_perp("alice", TK, "buy", 1_200, T0 + M, order_type="market", leverage=10).ok
    at(x, 50.2, T0 + 20 * M, source="asx_open_print")                              # delayed open print
    assert x.max_leverage_of(TK) == 10 and x.maintenance_rate_of(TK) == pytest.approx(0.05)
    assert x.place_perp("alice", TK, "buy", 1_900, T0 + 20 * M, order_type="market", leverage=10).ok


# --- decision 4: house bots pay no fees, are not ADL counterparties ----------------------------------

def test_house_bots_pay_no_fees_users_still_do():
    x = make()
    at(x, 50.0, T0)
    x.open_margin_account("alice", 10_000.0)
    x.open_margin_account("bob", 10_000.0)
    ins0, mm0 = x.accounts[INSURANCE_ACCOUNT].cash_units, x.accounts["mm"].cash_units
    assert x.place("alice", TK, "buy", 100, T0, order_type="market").ok         # alice takes from the bot
    notional = 50_010 * 100
    assert x.accounts[INSURANCE_ACCOUNT].cash_units - ins0 == round(notional * TAKER_FEE_BPS / 1e4)
    assert x.accounts["mm"].cash_units - mm0 == notional                       # bot: no maker fee
    x.cancel_all("mm", TK)
    assert x.place("bob", TK, "sell", 50, T0, price=50.05).ok                    # bob rests (maker)
    ins1 = x.accounts[INSURANCE_ACCOUNT].cash_units
    assert x.place("alice", TK, "buy", 50, T0, order_type="market").ok
    n2 = 50_050 * 50
    assert x.accounts[INSURANCE_ACCOUNT].cash_units - ins1 == round(n2 * TAKER_FEE_BPS / 1e4) + round(
        n2 * MAKER_FEE_BPS / 1e4)
    conserved(x)


def test_adl_skips_house_bots_and_the_fund_takes_what_only_bots_could():
    x = make(insurance=0.0)
    at(x, 50.0, T0)
    x.open_margin_account("alice", 10_000.0)
    x.set_leverage("alice", TK, 10)
    assert x.place("alice", TK, "buy", 1_900, T0, order_type="market").ok      # mm short 1,900
    x.open_margin_account("bob", 10_000.0)
    x.set_leverage("bob", TK, 5)
    assert x.place("bob", TK, "sell", 500, T0, order_type="market").ok         # bob short 500, mm short 1,400
    at(x, 44.0, T0 + 60 * S, quote=False)
    fills = [f for f in x.adl_log if f["bankrupt"] == "alice"]
    assert [f["counterparty"] for f in fills] == ["bob", INSURANCE_ACCOUNT]    # never the bot
    assert [f["qty"] for f in fills] == [500, 1_400]
    assert x.accounts["mm"].positions[TK] == -1_400                            # the bot is untouched
    assert x.accounts[INSURANCE_ACCOUNT].positions[TK] == 1_400
    assert x.accounts["alice"].cash_units == 0 and not any(x.accounts["alice"].positions.values())
    conserved(x)
    n_events = len(x.liquidation_log)
    at(x, 44.0, T0 + 61 * S, quote=False)                                     # fund has no user to ADL against
    assert len(x.liquidation_log) == n_events                                 # and logs no empty ADL event
    conserved(x)
