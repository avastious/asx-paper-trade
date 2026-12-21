"""Phase 4 rule-based announcement flags: classification, windows, halts and their effect on
the market (wider band and bot spreads, perp leverage cap). Fake fetchers; no network."""
import json
from datetime import date

import numpy as np
import pandas as pd

from config.announcements import HALT_MAX_HOURS, WINDOW_AFTER_OPEN, WINDOW_INTRADAY
from ingest.announcements import AnnouncementWatcher, classify, next_open_after
from session.state import session_times

DAY = pd.Timestamp("2026-12-15T00:00:00Z")          # Tue 11:00 Sydney, continuous
NIGHT = pd.Timestamp("2026-12-15T20:00:00Z")        # Wed 07:00 Sydney, before the open


def item(headline, when, ps=True, kind="", key=None):
    return {"headline": headline, "date": pd.Timestamp(when).isoformat(), "isPriceSensitive": ps,
            "announcementType": kind, "documentKey": key or f"{headline}-{when}"}


def test_rules_first_match_wins_and_non_sensitive_is_ignored():
    assert classify("BHP.AX", item("Trading Halt", DAY, ps=False)).rule == "halt"
    assert classify("BHP.AX", item("Reinstatement to Official Quotation", DAY, ps=False)).rule == "resume"
    assert classify("BHP.AX", item("Scheme Implementation Deed", DAY)).rule == "major"
    assert classify("BHP.AX", item("Half Year Results", DAY)).rule == "results"
    assert classify("BHP.AX", item("Board changes", DAY)).rule == "other"
    assert classify("BHP.AX", item("Change of Director's Interest Notice", DAY, ps=False)) is None
    assert classify("BHP.AX", item("Half Year Results", DAY, ps=False)) is None
    f = classify("BHP.AX", item("Placement to raise $1bn", DAY))
    assert (f.sigma_mult, f.leverage_cap) == (3.0, 3)


def test_windows_intraday_and_overnight():
    f = classify("BHP.AX", item("Quarterly production report", DAY))
    assert f.until == DAY + WINDOW_INTRADAY
    g = classify("BHP.AX", item("Quarterly production report", NIGHT))
    open_ = session_times(date(2026, 12, 16), "BHP.AX").continuous_start
    assert next_open_after(NIGHT, "BHP.AX") == open_ and g.until == open_ + WINDOW_AFTER_OPEN
    # released on a Friday evening: widened all weekend, until Monday's open + 1 h
    fri = pd.Timestamp("2026-12-18T08:00:00Z")      # Fri 19:00 Sydney
    h = classify("BHP.AX", item("Takeover offer", fri))
    assert h.until == session_times(date(2026, 12, 21), "BHP.AX").continuous_start + WINDOW_AFTER_OPEN


def test_watcher_halts_until_resume_and_strongest_window_wins(tmp_path):
    feed = {"BHP.AX": [item("Trading Halt", DAY, ps=False)], "CBA.AX": [item("Board changes", DAY),
                                                                        item("Takeover offer", DAY)]}
    w = AnnouncementWatcher(["BHP.AX", "CBA.AX"], store=tmp_path, fetch=lambda tk: feed[tk])
    w.poll(DAY)
    halted, active = w.state(DAY + pd.Timedelta(minutes=1))
    assert halted == {"BHP.AX"} and active["CBA.AX"].rule == "major"
    assert w.state(DAY - pd.Timedelta(minutes=1)) == (set(), {})          # nothing before release
    t = DAY + pd.Timedelta(hours=26)
    feed["BHP.AX"].append(item("Reinstatement to Official Quotation", t, ps=False))
    w.poll(t)
    halted, active = w.state(t + pd.Timedelta(minutes=1))
    assert not halted and active["BHP.AX"].rule == "resume" and "CBA.AX" not in active
    # a halt with no resume ends after HALT_MAX_HOURS (safety net)
    w2 = AnnouncementWatcher(["X.AX"], fetch=lambda tk: [item("Trading Halt", DAY, ps=False)])
    w2.poll(DAY)
    assert w2.state(DAY + pd.Timedelta(hours=HALT_MAX_HOURS + 1))[0] == set()
    # restart: the store rebuilds the same state, and each item is logged once
    w3 = AnnouncementWatcher(["BHP.AX", "CBA.AX"], store=tmp_path, fetch=lambda tk: feed[tk])
    assert w3.state(t + pd.Timedelta(minutes=1))[1]["BHP.AX"].rule == "resume"
    assert len((tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()) == 4


def test_polling_is_spread_over_ticks_and_failures_are_kept():
    calls = []

    def fetch(tk):
        calls.append(tk)
        if tk == "T03.AX":
            raise OSError("timeout")
        return []

    w = AnnouncementWatcher([f"T{i:02d}.AX" for i in range(25)], fetch=fetch, max_per_tick=10, round_minutes=5)
    counts = []
    for k in range(6):
        n = len(calls)
        w.poll(DAY + pd.Timedelta(minutes=k))
        counts.append(len(calls) - n)
    assert counts == [10, 10, 5, 0, 0, 10]
    assert "T03.AX" in w.status["errors"]


def test_market_widens_band_and_caps_perp_leverage(tmp_path):
    from engine.reference import Z80
    from engine.service import MarketService

    oracle = tmp_path / "latest.json"
    p = 45.0

    def write(t, ann):
        rec = {"ticker": "BHP.AX", "now": t.isoformat(), "state": "continuous", "oracle_source": "asx_delayed",
               "oracle_price": p, "fair_price": p, "band_lo": p * np.exp(-Z80 * 0.004),
               "band_hi": p * np.exp(Z80 * 0.004), "announcement": ann}
        oracle.write_text(json.dumps({"generated_at": t.isoformat(), "prices": [rec]}), encoding="utf-8")

    s = MarketService(store=tmp_path / "m", oracle_file=oracle, tickers=["BHP.AX"], day_sigma=lambda tk, d: 0.004)
    write(DAY, None)
    s.tick(DAY)
    base = s.refs["BHP.AX"].sigma
    assert "BHP.AX" not in s.perps.leverage_caps
    fl = classify("BHP.AX", item("Takeover offer", DAY)).to_dict()
    t = DAY + pd.Timedelta(seconds=30)
    write(t, fl)
    s.tick(t)
    assert s.refs["BHP.AX"].sigma == base * 3.0 and s.perps.leverage_caps["BHP.AX"] == 3
    t2 = t + pd.Timedelta(seconds=30)
    write(t2, None)
    s.tick(t2)
    assert s.refs["BHP.AX"].sigma == base and "BHP.AX" not in s.perps.leverage_caps


def test_unreadable_store_starts_empty(tmp_path):
    (tmp_path / "recent.json").write_text("", encoding="utf-8")
    w = AnnouncementWatcher(["BHP.AX"], store=tmp_path, fetch=lambda tk: [])
    assert w.items == {}
