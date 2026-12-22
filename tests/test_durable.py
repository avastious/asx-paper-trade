"""Power-safe state files: a zeroed state.json (power loss) falls back to the previous copy,
and with no good copy the market moves the file aside and starts fresh instead of crashing."""
import json

import pandas as pd

from ingest.durable import Unreadable, read_json, write_json


def test_write_keeps_prev_and_read_falls_back(tmp_path):
    p = tmp_path / "state.json"
    write_json(p, {"v": 1})
    write_json(p, {"v": 2})
    assert read_json(p) == {"v": 2} and json.loads((tmp_path / "state.json.prev").read_text()) == {"v": 1}
    p.write_bytes(b"\0" * 64)                              # what a power loss left behind
    assert read_json(p) == {"v": 1}
    write_json(p, {"v": 3})                                # a bad file never replaces the good .prev
    assert json.loads((tmp_path / "state.json.prev").read_text()) == {"v": 1}
    p.write_bytes(b"\0")
    (tmp_path / "state.json.prev").write_bytes(b"\0")
    try:
        read_json(p)
        raise AssertionError("expected Unreadable")
    except Unreadable:
        pass


def test_market_survives_zeroed_state(tmp_path):
    from engine.service import MarketService

    store = tmp_path / "m"
    (store / "perps").mkdir(parents=True)
    (store / "state.json").write_bytes(b"\0" * 100)
    (store / "perps" / "state.json").write_bytes(b"\0" * 100)
    s = MarketService(store=store, oracle_file=tmp_path / "none.json", tickers=["BHP.AX"], day_sigma=lambda tk, d: 0.004)
    assert len(s.recovered) == 2 and all(".corrupt-" in r for r in s.recovered)
    assert s.exchange.tickers == ["BHP.AX"] and s.perps.tickers == ["BHP.AX", "^AXJO"]   # + the ASX 200 perp
    s.tick(pd.Timestamp("2026-12-15T00:00Z"))
    s.save()
    MarketService(store=store, oracle_file=tmp_path / "none.json", tickers=["BHP.AX"], day_sigma=lambda tk, d: 0.004)
