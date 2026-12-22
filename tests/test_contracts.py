"""Contract sizes: one XJO contract is A$0.10 an index point (CONTRACT_DIVISORS). Prices stay
in points, quantities stay whole, and every cash amount is price * qty / divisor. State saved
when a contract was A$1 a point is converted on load with every account's value unchanged."""
import json

import pandas as pd
import pytest

from config.market import LIVE_BOTS
from engine.markets import VolumeTracker
from engine.perps import PerpExchange
from engine.service import MarketService
from engine.ticks import contract_divisor

IDX, BHP = "^AXJO", "BHP.AX"
T0 = pd.Timestamp("2026-12-15T02:00:00Z")          # 13:00 Sydney, continuous


def at(x, price, now=T0, tk=IDX, spread=1.0, depth=100_000):
    """Set the oracle and a two-sided house book around `price`, then step."""
    x.cancel_all("mm", tk)
    x.update_oracle(tk, price, 0.02, now, "continuous", "asx_delayed")
    assert x.place("mm", tk, "buy", depth, now, price=price - spread).ok
    assert x.place("mm", tk, "sell", depth, now, price=price + spread).ok
    x.step(now)


def make(cash=10_000.0, tickers=(IDX, BHP)):
    x = PerpExchange(list(tickers), mark_max_move_bps_per_second=1e6)
    x.open_account("mm", kind="bot", position_limits={tk: 10**9 for tk in tickers})
    x.open_margin_account("u", cash)
    at(x, 8900.0)
    return x


def test_divisors():
    assert contract_divisor(IDX) == 10 and contract_divisor(BHP) == 1 and contract_divisor(None) == 1


def test_a_trade_costs_a_tenth_of_the_index_and_pnl_follows():
    x = make()
    r = x.place_perp("u", IDX, "buy", 3, T0, order_type="market", leverage=5)
    assert r.ok and r.trades[0].price == 8901.0 and r.trades[0].notional == pytest.approx(2670.3)
    a = x.account_summary("u")
    fee = 2670.3 * 4.5e-4
    assert a["cash"] == pytest.approx(10_000 - 2670.3 - fee, abs=0.001)
    p = a["positions"][0]
    assert p["qty"] == 3 and p["entry_price"] == 8901.0 and p["notional"] == pytest.approx(0.3 * p["mark"])
    assert p["unrealised_pnl"] == pytest.approx(0.3 * (p["mark"] - 8901.0))
    assert a["initial"] == pytest.approx(p["notional"] / 5)
    assert a["maintenance"] == pytest.approx(p["notional"] * 0.5 / 10)
    v0 = a["value"]
    m0 = x.mark(IDX)
    at(x, 8950.0, T0 + pd.Timedelta(seconds=600))
    assert x.value("u") - v0 == pytest.approx(0.3 * (x.mark(IDX) - m0), abs=0.001)


def test_liquidation_price_is_in_points_and_a_liquidation_conserves_cash():
    x = make(cash=1_000.0)
    assert x.place_perp("u", IDX, "buy", 10, T0, order_type="market", leverage=10).ok      # A$8,901 on A$1,000
    liq = x.account_summary("u")["positions"][0]["liquidation_price"]
    assert 8000 < liq < 8900
    # at the liquidation price, value equals maintenance
    a = x.accounts["u"]
    assert a.cash_units / 1000 + 10 * liq / 10 == pytest.approx(10 * liq / 10 * 0.05, abs=0.01)
    at(x, round(liq * 0.999, 0), T0 + pd.Timedelta(seconds=600))
    row = x.liquidation_log[-1]
    assert row["account"] == "u" and row["kind"] in ("partial", "partial_backstop")
    assert 0 < row["qty_closed"] < 10
    assert row["notional_closed"] == pytest.approx(row["qty_closed"] * x.mark(IDX) / 10, rel=0.01)
    assert x.total_value_units() == x.deposits_units and x.net_positions()[IDX] == 0


@pytest.mark.parametrize("price,kind", [(8100.0, "backstop"), (7600.0, "backstop"), (7600.0, "adl")])
def test_backstop_and_adl_settle_at_contract_value(price, kind):
    x = make(cash=1_000.0)
    if kind == "adl":
        x.accounts["insurance"].cash_units -= 999_999_000
        x.deposits_units -= 999_999_000
    x.open_margin_account("short", 100_000.0)
    assert x.place_perp("u", IDX, "buy", 10, T0, order_type="market", leverage=10).ok
    assert x.place_perp("short", IDX, "sell", 10, T0, order_type="market").ok
    at(x, price, T0 + pd.Timedelta(seconds=600))
    row = x.liquidation_log[0]
    assert row["account"] == "u" and row["kind"] == kind and x.value("u") == 0
    assert row["notional_closed"] == pytest.approx(x.mark(IDX), rel=1e-6)           # 10 contracts = A$1 a point
    if kind == "adl":
        adl = x.adl_log[0]
        assert adl["counterparty"] == "short" and 7600 < adl["price"] < 8901            # bankruptcy price, in points
    assert x.total_value_units() == x.deposits_units and x.net_positions()[IDX] == 0


def test_funding_is_paid_on_contract_value():
    x = make(cash=100_000.0)
    assert x.place_perp("u", IDX, "buy", 10, T0, order_type="market").ok
    before = x.accounts["u"].cash_units
    x.funding.samples[IDX] = [0.0008]                   # rate 0.0001
    x.funding.sample = lambda *a: None
    x.step(T0 + pd.Timedelta(hours=1))
    assert before - x.accounts["u"].cash_units == pytest.approx(8900 * 0.0001 * 1000, abs=1)


def old_state(x) -> dict:
    """`x`'s state as the code before contract sizes saved it."""
    d = json.loads(json.dumps(x.state_dict()))
    del d["contract_divisors"]
    for a in d["accounts"]:
        for m in (a["positions"], a["position_limits"]):
            if IDX in m:
                assert m[IDX] % 10 == 0
                m[IDX] //= 10
    for o in d["open_orders"]:
        if o["ticker"] == IDX:
            o["qty"], o["remaining"] = o["qty"] // 10, o["remaining"] // 10
    return d


def test_state_saved_with_a_dollar_a_point_is_converted_once(tmp_path):
    x = make(cash=100_000.0)
    at(x, 45.0, tk=BHP, spread=0.05)
    assert x.place_perp("u", IDX, "buy", 20, T0, order_type="market").ok
    assert x.place_perp("u", BHP, "sell", 100, T0, order_type="market").ok
    assert x.place_perp("u", IDX, "buy", 10, T0, price=8890.0, isolated=True).ok
    (tmp_path / "state.json").write_text(json.dumps(old_state(x)), encoding="utf-8")
    y = PerpExchange.load_state(tmp_path)
    for a in x.accounts:
        assert y.value(a) == pytest.approx(x.value(a)) and y.accounts[a].positions == x.accounts[a].positions
        assert y.initial_required(a) == pytest.approx(x.initial_required(a))
        assert y.accounts[a].position_limits == x.accounts[a].position_limits
    assert y.entry == x.entry
    assert [o.to_dict() for o in y.open_orders.values()] == [o.to_dict() for o in x.open_orders.values()]
    y.save_state()                                       # converted state is not converted again
    z = PerpExchange.load_state(tmp_path)
    assert z.accounts["u"].positions == {IDX: 20, BHP: -100} and z.value("u") == pytest.approx(x.value("u"))


def test_volume_counts_contract_value_and_reads_old_logs(tmp_path):
    rows = [{"ticker": IDX, "price": 8900.0, "qty": 1, "ts": "2026-12-15T01:00:00+00:00"},                   # old: A$1 a point
            {"ticker": IDX, "price": 8900.0, "qty": 10, "notional": 8900.0, "ts": "2026-12-15T01:01:00+00:00"}]
    (tmp_path / "2026-12-15.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    v = VolumeTracker()
    assert v.load(tmp_path, T0) == 2 and v.total(IDX, T0) == pytest.approx(17_800.0)


def test_bots_quote_the_same_dollar_depth_and_the_site_gets_the_contract_size(tmp_path):
    f = tmp_path / "latest.json"
    recs = [{"ticker": tk, "now": T0.isoformat(), "state": "continuous", "oracle_source": "asx_nowcast",
             "oracle_price": p, "fair_price": None, "band_lo": None, "band_hi": None} for tk, p in ((IDX, 8900.0), (BHP, 45.0))]
    f.write_text(json.dumps({"generated_at": T0.isoformat(), "prices": recs}), encoding="utf-8")
    s = MarketService(store=tmp_path / "m", oracle_file=f, tickers=[BHP], bots=LIVE_BOTS,
                      day_sigma=lambda tk, d: 0.004, previous_close=lambda tk, d: None)
    s.tick(T0)
    book = s.handle("GET", f"/perp/book?ticker={IDX}&depth=50", now=T0)[1]
    assert 1_000_000 < sum(q for _, q, _ in book["bids"]) * 890 < 50_000_000
    lim = s.perps.accounts["mm_core"].position_limits
    assert lim[IDX] * 890 == pytest.approx(8 * lim[BHP] * 45, rel=0.01)               # 8x a stock's, in dollars
    rows = {m["ticker"]: m for m in s.handle("GET", "/api/markets", now=T0)[1]["markets"]}
    assert rows[IDX]["contract_size"] == 0.1 and "A$0.10" in rows[IDX]["unit_note"] and rows[BHP]["contract_size"] == 1
