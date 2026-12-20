"""Local market service (engine/service.py) and the simulation loop (engine/sim.py).

The oracle is a fake Phase 1 latest.json written to a temporary folder; nothing
touches the network or the data/ cache.
"""
import json
import urllib.error
import urllib.request
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from engine.reference import Z80
from engine.service import MarketService, start_http_server

SYD = ZoneInfo("Australia/Sydney")
TICKERS = ["BHP.AX", "CBA.AX"]


def syd(d: str, t: str) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


def write_oracle(path, now, prices=None, state="overnight"):
    prices = prices or {"BHP.AX": 45.0, "CBA.AX": 167.5}
    recs = []
    for tk, p in prices.items():
        band = state != "continuous"
        recs.append({"ticker": tk, "now": now.isoformat(), "state": state, "oracle_price": p,
                     "fair_price": p if band else None,
                     "band_lo": p * np.exp(-Z80 * 0.006) if band else None,
                     "band_hi": p * np.exp(Z80 * 0.006) if band else None})
    recs.append({"ticker": "^AXJO", "now": now.isoformat(), "state": state, "oracle_price": 8600.0,
                 "fair_price": None, "band_lo": None, "band_hi": None})
    path.write_text(json.dumps({"generated_at": now.isoformat(), "prices": recs}), encoding="utf-8")


@pytest.fixture
def svc(tmp_path):
    oracle = tmp_path / "latest.json"
    now = syd("2026-12-15", "03:00")
    write_oracle(oracle, now)
    s = MarketService(store=tmp_path / "market", oracle_file=oracle, tickers=TICKERS,
                      day_sigma=lambda tk, d: 0.003)
    s.tick(now)
    return s, now, oracle


def test_tick_reads_the_oracle_and_bots_quote(svc):
    s, now, _ = svc
    for tk in TICKERS:
        book = s.exchange.depth(tk)
        assert book["bids"] and book["asks"]
        assert book["bids"][0][0] < s.exchange.reference(tk)["price"] < book["asks"][0][0]
    assert "^AXJO" not in s.exchange.refs
    assert s.exchange.reference("BHP.AX")["sigma"] == pytest.approx(0.006)


def test_stale_oracle_pulls_bots_and_refuses_orders(svc):
    s, now, _ = svc
    s.handle("POST", "/accounts", body={"id": "alice"}, now=now)
    later = now + pd.Timedelta(minutes=10)
    s.tick(later)
    assert s.oracle_stale
    assert s.exchange.depth("BHP.AX")["bids"] == []
    code, res = s.handle("POST", "/orders", body={"account": "alice", "ticker": "BHP.AX", "side": "buy",
                                                    "type": "market", "qty": 10}, now=later)
    assert code == 200 and not res["ok"] and res["reason"] == "no_reference_price"


def test_api_round_trip_over_http(svc):
    s, now, _ = svc
    s.clock = lambda: now + pd.Timedelta(seconds=1)
    server = start_http_server(s, port=0)
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert call("POST", "/accounts", {"id": "alice", "cash": 50_000})[0] == 200
        assert call("POST", "/accounts", {"id": "alice"})[0] == 409
        assert call("POST", "/accounts", {"id": "mm_core"})[0] == 409          # a bot's name
        code, res = call("POST", "/orders", {"account": "alice", "ticker": "BHP.AX", "side": "buy",
                                             "type": "market", "qty": 100})
        assert code == 200 and res["ok"] and sum(t["qty"] for t in res["trades"]) == 100
        code, acct = call("GET", "/account?id=alice")
        assert acct["positions"]["BHP.AX"] == 100 and acct["cash"] < 50_000
        code, res = call("POST", "/orders", {"account": "alice", "ticker": "BHP.AX", "side": "buy",
                                             "price": 44.80, "qty": 10})
        assert res["ok"] and res["order"]["status"] == "open"
        assert call("POST", "/cancel", {"account": "alice", "order_id": res["order"]["id"]})[1]["ok"]
        code, book = call("GET", "/book?ticker=BHP.AX&depth=3")
        assert code == 200 and len(book["bids"]) <= 3 and book["reference"]["price"] == 45.0
        code, trades = call("GET", "/trades?ticker=BHP.AX&limit=5")
        assert code == 200 and trades and trades[-1]["buyer"] == "alice"
        assert call("POST", "/orders", {"account": "mm_core", "ticker": "BHP.AX", "side": "buy",
                                        "type": "market", "qty": 1})[0] == 403
        assert call("POST", "/orders", {"account": "alice"})[0] == 400
        assert call("GET", "/account?id=nobody")[0] == 404
        assert call("GET", "/book?ticker=XXX")[0] == 404
        code, health = call("GET", "/health")
        assert code == 200 and health["oracle_stale"] is False and health["tickers_live"] == 2
        assert call("GET", "/nope")[0] == 404
    finally:
        server.shutdown()


def test_state_persists_across_restarts(svc, tmp_path):
    s, now, oracle = svc
    s.handle("POST", "/accounts", body={"id": "bob", "cash": 10_000}, now=now)
    s.handle("POST", "/orders", body={"account": "bob", "ticker": "CBA.AX", "side": "buy", "type": "market",
                                       "qty": 5}, now=now)
    s.save()
    s2 = MarketService(store=tmp_path / "market", oracle_file=oracle, tickers=TICKERS, day_sigma=lambda tk, d: 0.003)
    assert s2.exchange.account_view("bob")["positions"] == {"CBA.AX": 5}
    assert s2.exchange.orders_of("mm_core") == []          # bots re-quote after a restart
    s2.tick(now + pd.Timedelta(seconds=1))
    assert s2.exchange.orders_of("mm_core")


def test_restart_with_a_stale_oracle_does_not_trade_on_saved_references(svc, tmp_path):
    """End-to-end finding: state.json carries the last references. A restart while the
    Phase 1 service is down must not accept orders against them."""
    s, now, oracle = svc
    s.handle("POST", "/accounts", body={"id": "bob", "cash": 10_000}, now=now)
    s.save()
    later = now + pd.Timedelta(minutes=30)                  # Phase 1 stopped long ago
    s2 = MarketService(store=tmp_path / "market", oracle_file=oracle, tickers=TICKERS, day_sigma=lambda tk, d: 0.003)
    code, res = s2.handle("POST", "/orders", body={"account": "bob", "ticker": "BHP.AX", "side": "buy",
                                                    "price": 45.0, "qty": 1}, now=later)
    assert not res["ok"] and res["reason"] == "no_reference_price"     # before the first tick
    s2.tick(later)
    assert s2.oracle_stale and s2.exchange.refs == {}
    code, res = s2.handle("POST", "/orders", body={"account": "bob", "ticker": "BHP.AX", "side": "buy",
                                                    "price": 45.0, "qty": 1}, now=later)
    assert not res["ok"] and res["reason"] == "no_reference_price"
    assert s2.handle("GET", "/health", now=later)[1]["tickers_live"] == 0


# --- simulation loop on a synthetic path ------------------------------------------------------

def synthetic_path():
    rows = []
    rng = np.random.default_rng(0)
    level = {"BHP.AX": 45.0, "CBA.AX": 167.5}
    for t in pd.date_range(syd("2026-12-15", "08:00"), syd("2026-12-15", "11:00"), freq="60s", inclusive="left"):
        local = t.tz_convert(SYD).time()
        state = "pre_open" if local < time(9, 59) else ("opening_auction" if local < time(10) else "continuous")
        for tk in level:
            if t.minute == 0:
                level[tk] *= float(np.exp(rng.normal(0, 0.004)))
            band = state != "continuous"
            p = level[tk]
            rows.append({"now": t, "ticker": tk, "state": state, "oracle_source": "model", "oracle_price": p,
                         "fair_price": p if band else np.nan,
                         "band_lo": p * np.exp(-Z80 * 0.005) if band else np.nan,
                         "band_hi": p * np.exp(Z80 * 0.005) if band else np.nan})
    return pd.DataFrame(rows)


def test_simulation_runs_and_keeps_invariants():
    from engine.sim import Simulation, apply_halts, by_state_table, pnl_by_state, summary_dict

    path = apply_halts(synthetic_path(), halts=[("BHP.AX", "2026-12-15", time(10, 30), time(10, 45))])
    assert (path[(path["ticker"] == "BHP.AX")]["state"] == "halted").sum() == 15
    sim = Simulation(path, lambda tk, d: 0.003, seed=1, n_users=8).run(verbose=False)
    samples = pd.DataFrame(sim.samples)
    table = by_state_table(samples)
    assert {"pre_open", "continuous", "halted"} <= set(table.index)
    assert table.loc["halted", "spread_bps_median"] > table.loc["continuous", "spread_bps_median"]
    s = summary_dict(sim, samples)
    pnl = pnl_by_state(samples, pd.DataFrame(sim.bot_rows))
    assert "handover pre_open -> opening_auction" in pnl.index and "continuous" in pnl.index
    final = pd.DataFrame(sim.bot_rows).groupby("bot")["pnl"].last()
    assert pnl.drop(columns="all_bots").sum().round(0).to_dict() == final.round(0).to_dict()
    assert s["trades"] > 0 and 0 < s["user_market_fill_rate_pct"] <= 100
    for name, acct in sim.x.accounts.items():
        if acct.kind == "user":
            assert acct.cash_units >= 0 and all(q >= 0 for q in acct.positions.values())
        else:
            assert all(abs(q) <= acct.position_limits[tk] for tk, q in acct.positions.items())
    # Same seed, same result.
    again = Simulation(path, lambda tk, d: 0.003, seed=1, n_users=8).run(verbose=False)
    assert len(again.x.trades()) == len(sim.x.trades())
