"""Contract sizes: the ASX 200's smaller contracts, exact cash, and rescaling saved state."""
import json

import pandas as pd
import pytest

from config.market import CONTRACT_DIVISORS
from engine.contracts import cash_units, notional
from engine.perps import PerpExchange
from session.state import SessionState

XJO, NOW = "^AXJO", pd.Timestamp("2026-12-21T10:00:00Z")


def _market(store=None):
    x = PerpExchange([XJO, "CBA.AX"], store=store)
    for tk, p in ((XJO, 8880.0), ("CBA.AX", 160.0)):
        x.update_oracle(tk, p, 0.006, NOW, SessionState.OVERNIGHT, "model")
    x.open_account("mm", kind="bot", position_limits={XJO: 1_000_000, "CBA.AX": 1_000_000})
    x.open_margin_account("a", 100_000.0)
    x.open_margin_account("b", 100_000.0)
    x.step(NOW)
    return x


def test_one_xjo_contract_is_a_cent_a_point_and_a_stock_contract_is_a_share():
    assert notional(XJO, 8880.0, 1) == pytest.approx(88.80)
    assert notional("CBA.AX", 160.0, 1) == 160.0
    assert cash_units(XJO, 8_880_100, 3) == 266_403          # 3 contracts at 8,880.1 = A$266.403, exact


def test_index_trade_margin_fee_and_pnl_in_dollars():
    x = _market()
    x.place("mm", XJO, "sell", 500, NOW, price=8880.0)
    r = x.place_perp("a", XJO, "buy", 100, NOW, order_type="market", leverage=5)
    assert r.ok and r.trades[0].value == pytest.approx(8880.0) and r.trades[0].to_dict()["value"] == 8880.0
    x.step(NOW)
    p = x.account_summary("a")["positions"][0]
    assert p["entry_price"] == 8880.0 and p["notional"] == pytest.approx(8880.0, rel=1e-3)
    assert x.initial_required("a") == pytest.approx(8880.0 / 5, rel=1e-3)
    assert x.fees_units == round(8880.0 * 4.5e-4 * 1000)     # taker 4.5 bps, in $0.001
    x.marks[XJO] = 8980.0                                     # +100 points x 100 contracts x A$0.01
    row = x.account_summary("a")["positions"][0]
    assert row["unrealised_pnl"] == pytest.approx(100.0)
    assert x.value("a") == pytest.approx(100_000 + 100 - x.fees_units / 1000)
    assert x.total_value_units() == x.deposits_units and x.net_positions()[XJO] == 0


def test_liquidation_price_is_in_points_and_is_where_the_account_hits_maintenance():
    x = _market()
    x.place("mm", XJO, "sell", 100_000, NOW, price=8880.0)
    assert x.place_perp("a", XJO, "buy", 5_000, NOW, order_type="market", leverage=5).ok      # A$444,000
    liq = x.account_summary("a")["positions"][0]["liquidation_price"]
    assert 7000 < liq < 8880
    x.marks[XJO] = liq
    assert x.value("a") == pytest.approx(x.maintenance("a"), rel=1e-6)


def test_too_big_an_index_order_is_refused_on_its_dollar_value():
    x = _market()
    x.place("mm", XJO, "sell", 100_000, NOW, price=8880.0)
    assert x.place_perp("a", XJO, "buy", 5_700, NOW, order_type="market", leverage=5).reason == "insufficient_margin"


def test_funding_uses_dollar_value():
    x = _market()
    x.place("mm", XJO, "sell", 500, NOW, price=8880.0)
    x.place_perp("a", XJO, "buy", 100, NOW, order_type="market", leverage=5)
    before = x.accounts["a"].cash_units
    x.funding.samples = {XJO: [0.004]}                        # premium / 8 = 5 bps an hour
    x._settle_funding(NOW.floor("h"))
    assert before - x.accounts["a"].cash_units == pytest.approx(8880.0 * 0.0005 * 1000, abs=1)


def test_state_saved_with_bigger_contracts_keeps_every_dollar(tmp_path, monkeypatch):
    monkeypatch.setitem(CONTRACT_DIVISORS, XJO, 1)
    x = _market(tmp_path)
    x.place("mm", XJO, "sell", 9, NOW, price=8880.0)
    x.place("mm", XJO, "buy", 4, NOW, price=8860.0)
    assert x.place_perp("a", XJO, "buy", 5, NOW, order_type="market", leverage=5).ok
    x.step(NOW)
    x.save_state()
    old = {a: (x.value(a), x.maintenance(a)) for a in ("a", "b", "insurance")}
    row = x.account_summary("a")["positions"][0]
    raw = json.loads((tmp_path / "state.json").read_text())
    raw.pop("contract_divisors")                              # as saved before contract sizes existed
    (tmp_path / "state.json").write_text(json.dumps(raw))

    monkeypatch.setitem(CONTRACT_DIVISORS, XJO, 100)
    y = PerpExchange.load_state(tmp_path)
    assert y.accounts["a"].positions[XJO] == 500 and y.accounts["mm"].position_limits[XJO] == 100_000_000
    assert sorted((o.side, o.remaining) for o in y.open_orders.values()) == [("buy", 400), ("sell", 400)]
    for a, (v, m) in old.items():
        assert y.value(a) == pytest.approx(v, abs=1e-6) and y.maintenance(a) == pytest.approx(m, abs=1e-6)
    new = y.account_summary("a")["positions"][0]
    for k in ("entry_price", "notional", "unrealised_pnl", "liquidation_price"):
        assert new[k] == pytest.approx(row[k])
    y.save_state()
    z = PerpExchange.load_state(tmp_path)                     # rescaled once, not again
    assert z.accounts["a"].positions[XJO] == 500
    monkeypatch.setitem(CONTRACT_DIVISORS, XJO, 1)
    with pytest.raises(ValueError, match="cannot rescale"):
        PerpExchange.load_state(tmp_path)
