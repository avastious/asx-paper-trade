"""Perps in the local market service (engine/service.py): the /perp API, bots on the perp
books, funding and liquidation history, stale-oracle handling and persistence. The
oracle is a fake Phase 1 latest.json; nothing touches the network or the data/ cache.
The spot market keeps working next to the perps.
"""
import json

import numpy as np
import pandas as pd
import pytest

from engine.reference import Z80
from engine.service import MarketService

TICKERS = ["BHP.AX", "CBA.AX"]
T0 = pd.Timestamp("2026-12-15T02:00:00Z")          # 13:00 Sydney, continuous


def write_oracle(path, now, prices=None, state="continuous", source="asx_delayed"):
    prices = prices or {"BHP.AX": 45.0, "CBA.AX": 167.5}
    band = state != "continuous"
    recs = [{"ticker": tk, "now": now.isoformat(), "state": state, "oracle_source": source, "oracle_price": p,
             "fair_price": p if band else None, "band_lo": p * np.exp(-Z80 * 0.006) if band else None,
             "band_hi": p * np.exp(Z80 * 0.006) if band else None} for tk, p in prices.items()]
    path.write_text(json.dumps({"generated_at": now.isoformat(), "prices": recs}), encoding="utf-8")


@pytest.fixture
def svc(tmp_path):
    oracle = tmp_path / "latest.json"
    write_oracle(oracle, T0)
    s = MarketService(store=tmp_path / "market", oracle_file=oracle, tickers=TICKERS, day_sigma=lambda tk, d: 0.003)
    s.tick(T0)
    return s, oracle, tmp_path


def post(s, path, body, now=T0):
    return s.handle("POST", path, body=body, now=now)


def get(s, path, now=T0):
    return s.handle("GET", path, now=now)


def test_perp_books_are_quoted_and_spot_still_works(svc):
    s, _, _ = svc
    code, book = get(s, "/perp/book?ticker=BHP.AX")
    assert code == 200 and book["bids"] and book["asks"]
    assert book["bids"][0][0] < 45.0 < book["asks"][0][0] and book["mark"] == pytest.approx(45.0, abs=0.05)
    code, ref = get(s, "/perp/reference")
    assert ref["BHP.AX"]["max_leverage"] == 10 and ref["BHP.AX"]["state"] == "continuous"
    assert ref["BHP.AX"]["oracle_source"] == "asx_delayed"
    assert s.exchange.depth("BHP.AX")["bids"]                       # spot book too
    post(s, "/accounts", {"id": "spot1", "cash": 10_000})
    assert post(s, "/orders", {"account": "spot1", "ticker": "BHP.AX", "side": "buy", "type": "market",
                               "qty": 10})[1]["ok"]


def test_perp_order_flow_cross_and_isolated(svc):
    s, _, _ = svc
    code, acct = post(s, "/perp/accounts", {"id": "alice", "cash": 20_000})
    assert code == 200 and acct["value"] == pytest.approx(20_000)
    assert post(s, "/perp/accounts", {"id": "alice"})[0] == 409
    assert post(s, "/perp/accounts", {"id": "mm_core"})[0] == 409
    assert post(s, "/perp/accounts", {"id": "insurance"})[0] == 409
    assert post(s, "/perp/leverage", {"account": "alice", "ticker": "BHP.AX", "leverage": 12})[1]["reason"] \
        == "leverage_out_of_range"
    code, r = post(s, "/perp/orders", {"account": "alice", "ticker": "BHP.AX", "side": "buy", "type": "market",
                                       "qty": 2_000, "leverage": 10})
    assert code == 200 and r["ok"] and r["trades"]
    code, r = post(s, "/perp/orders", {"account": "alice", "ticker": "CBA.AX", "side": "sell", "type": "market",
                                       "qty": 20, "leverage": 5, "margin_mode": "isolated"})
    assert r["ok"]
    code, r = post(s, "/perp/orders", {"account": "alice", "ticker": "BHP.AX", "side": "buy", "type": "limit",
                                       "price": 44.7, "qty": 10})
    assert r["ok"] and r["order"]["status"] == "open"
    assert post(s, "/perp/cancel", {"account": "alice", "order_id": r["order"]["id"]})[1]["ok"]
    assert post(s, "/perp/margin", {"account": "alice", "ticker": "CBA.AX", "amount": 100})[1]["ok"]
    code, a = get(s, "/perp/account?id=alice")
    pos = a["positions"][0]
    assert pos["ticker"] == "BHP.AX" and pos["qty"] > 0 and pos["liquidation_price"] < pos["mark"]
    iso = a["isolated"]["CBA.AX"]
    assert iso["mode"] == "isolated" and iso["positions"][0]["qty"] < 0
    assert iso["positions"][0]["liquidation_price"] > iso["positions"][0]["mark"]
    assert get(s, "/perp/account?id=mm_core")[0] == 404
    assert post(s, "/perp/orders", {"account": "mm_core", "ticker": "BHP.AX", "side": "buy", "qty": 1})[0] == 403
    assert post(s, "/perp/orders", {"account": "alice", "ticker": "BHP.AX", "side": "buy", "qty": 1,
                                    "margin_mode": "both"})[0] == 400


def test_funding_history_and_liquidations_over_time(svc):
    s, oracle, _ = svc
    post(s, "/perp/accounts", {"id": "bob", "cash": 10_000})
    assert post(s, "/perp/orders", {"account": "bob", "ticker": "BHP.AX", "side": "buy", "type": "market",
                                    "qty": 2_150, "leverage": 10})[1]["ok"]
    now = T0
    price = 45.0
    for k in range(1, 70):                            # an hour and a bit, the price sliding down
        now = T0 + pd.Timedelta(minutes=k)
        price *= 0.9985
        write_oracle(oracle, now, {"BHP.AX": price, "CBA.AX": 167.5})
        s.tick(now)
    code, rows = get(s, "/perp/funding?ticker=BHP.AX", now=now)
    assert code == 200 and len(rows) == 1 and rows[0]["samples"] > 0
    code, liq = get(s, "/perp/liquidations", now=now)
    assert any(ev["account"] == "bob" for ev in liq["liquidations"])
    code, ins = get(s, "/perp/insurance", now=now)
    assert ins["fees_collected"] > 0
    assert s.perps.total_value_units() == s.perps.deposits_units


def test_stale_oracle_pauses_perps_and_restart_keeps_positions(svc):
    s, oracle, tmp = svc
    post(s, "/perp/accounts", {"id": "carol", "cash": 10_000})
    assert post(s, "/perp/orders", {"account": "carol", "ticker": "BHP.AX", "side": "sell", "type": "market",
                                    "qty": 100})[1]["ok"]
    later = T0 + pd.Timedelta(minutes=10)
    s.tick(later)                                     # oracle now 10 minutes old
    assert s.perps.refs == {} and s.perps.depth("BHP.AX")["bids"] == []
    assert s.perps.liquidations_paused("BHP.AX", later)
    r = post(s, "/perp/orders", {"account": "carol", "ticker": "BHP.AX", "side": "sell", "type": "market",
                                 "qty": 1}, now=later)[1]
    assert not r["ok"] and r["reason"] == "no_reference_price"
    s.save()
    s2 = MarketService(store=tmp / "market", oracle_file=oracle, tickers=TICKERS, day_sigma=lambda tk, d: 0.003)
    assert s2.perps.accounts["carol"].positions["BHP.AX"] == -100
    assert s2.perps.entry_price("carol", "BHP.AX") == pytest.approx(s.perps.entry_price("carol", "BHP.AX"))
    assert s2.perps.refs == {}                        # not trading on the saved oracle
    assert s2.perps.total_value_units() == s2.perps.deposits_units
    write_oracle(oracle, later)
    s2.tick(later)
    assert s2.perps.depth("BHP.AX")["bids"] and get(s2, "/perp/account?id=carol", now=later)[1]["positions"]


# --- the perp simulation on a synthetic path -----------------------------------------------------

def perp_path():
    """08:00-11:30 Sydney: pre-open (model), auction, then the open print 1% away at 10:01."""
    from datetime import date, datetime, time
    from zoneinfo import ZoneInfo

    syd = ZoneInfo("Australia/Sydney")
    rng = np.random.default_rng(0)
    level = {"BHP.AX": 45.0, "CBA.AX": 167.5}
    rows = []
    start = pd.Timestamp(datetime.combine(date(2026, 12, 15), time(8, 0), tzinfo=syd)).tz_convert("UTC")
    for t in pd.date_range(start, start + pd.Timedelta(hours=3.5), freq="60s", inclusive="left"):
        local = t.tz_convert(syd).time()
        if local < time(9, 59):
            state, src = "pre_open", "model"
        elif local < time(10):
            state, src = "opening_auction", "hold_auction"
        elif local < time(10, 1):
            state, src = "continuous", "hold_awaiting_open_print"
        else:
            state, src = "continuous", "asx_open_print"
        for tk in level:
            if local == time(10, 1):
                level[tk] *= 1.01
            elif t.minute % 10 == 0:
                level[tk] *= float(np.exp(rng.normal(0, 0.006)))
            p, band = level[tk], state != "continuous" or src == "hold_awaiting_open_print"
            rows.append({"now": t, "ticker": tk, "state": state, "oracle_source": src, "oracle_price": p,
                         "fair_price": p if band else np.nan, "band_lo": p * np.exp(-Z80 * 0.006) if band else np.nan,
                         "band_hi": p * np.exp(Z80 * 0.006) if band else np.nan})
    return pd.DataFrame(rows)


def test_perp_simulation_runs_and_conserves(tmp_path):
    from engine.perp_sim import PerpSimulation, write_results

    path = perp_path()
    sim = PerpSimulation(path, lambda tk, d: 0.003, seed=2, n_traders=20, n_users=6).run(verbose=False)
    x = sim.x
    assert x.total_value_units() == x.deposits_units
    assert all(v == 0 for v in x.net_positions().values())
    assert sim.counts["trader_opens"] > 0 and len(x.trades()) > 0
    assert len(x.funding_log) == 2 * 3                         # 3 full UTC hours, 2 stocks
    res = write_results(sim, tmp_path / "out")
    assert res["summary"]["conservation"]["cash_sum_equals_deposits"]
    assert {"pre_open", "continuous"} <= set(res["mark"].index)
    oh = res["open"]
    assert len(oh) == 2 and (oh["oracle_gap_bps"].abs() > 50).all()
    assert (oh["mark_vs_new_oracle_at_switch_bps"] > 50).all()   # the mark slides, not jumps
    assert (tmp_path / "out" / "insurance_liquidations.png").exists()
    again = PerpSimulation(path, lambda tk, d: 0.003, seed=2, n_traders=20, n_users=6).run(verbose=False)
    assert len(again.x.trades()) == len(sim.x.trades())
