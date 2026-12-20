"""Morning chart built from the history store (written before oracle/chart.py). Synthetic records only."""
import json
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from oracle.chart import build_charts, load_history, morning_table

SYD = ZoneInfo("Australia/Sydney")


def syd(d, t):
    return pd.Timestamp(datetime.combine(date.fromisoformat(d), time.fromisoformat(t), tzinfo=SYD)).tz_convert("UTC")


def rec(now, ticker, fair, lo, hi, mark=None, source="model", target="2026-12-15"):
    return {"now": now.isoformat(), "ticker": ticker, "state": "overnight", "oracle_source": source,
            "oracle_price": fair, "delayed": False, "target_session": target, "model_label": "07:00",
            "fair_price": fair, "band_lo": lo, "band_hi": hi, "r_hat": 0.0, "anchor_session": "2026-12-14",
            "anchor_close": 100.0, "anchor_close_adj": 100.0, "anchor_provisional": False, "dividend": 0.0,
            "flags": [], "stale_any": False, "mark": mark, "replay": True}


@pytest.fixture
def store(tmp_path):
    hist = tmp_path / "history"
    hist.mkdir()
    evening = [rec(syd("2026-12-14", "18:00"), tk, 100.2, 99.9, 100.5) for tk in ["AAA.AX", "BBB.AX"]]
    evening += [rec(syd("2026-12-14", "22:01"), tk, 100.3, 99.5, 101.0, mark="22:00") for tk in ["AAA.AX", "BBB.AX"]]
    morning = [
        rec(syd("2026-12-15", "08:01"), "AAA.AX", 101.0, 100.0, 102.0, mark="08:00"),
        rec(syd("2026-12-15", "08:01"), "BBB.AX", 50.0, 49.5, 50.5, mark="08:00"),
        rec(syd("2026-12-15", "09:59"), "AAA.AX", 101.0, 100.0, 102.0, mark="09:59", source="hold_auction"),
        rec(syd("2026-12-15", "09:59"), "BBB.AX", 50.0, 49.5, 50.5, mark="09:59", source="hold_auction"),
        # Daytime record (no target model line): must be ignored.
        {**rec(syd("2026-12-15", "11:00"), "AAA.AX", None, None, None, source="asx_open_print"), "target_session": None},
    ]
    (hist / "2026-12-14.jsonl").write_text("\n".join(json.dumps(r) for r in evening) + "\n", encoding="utf-8")
    (hist / "2026-12-15.jsonl").write_text("\n".join(json.dumps(r) for r in morning) + "\n", encoding="utf-8")
    return tmp_path


def test_load_history_is_utc_and_sorted(store):
    h = load_history(store)
    assert str(h["now"].dt.tz) == "UTC" and h["now"].is_monotonic_increasing
    assert len(h) == 9


def test_morning_table_scores_marks_against_the_real_open(store):
    opens = {("AAA.AX", date(2026, 12, 15)): 101.5, ("BBB.AX", date(2026, 12, 15)): 51.0}
    t = morning_table(load_history(store), opens).set_index("ticker")
    assert t.loc["AAA.AX", "err_bps_0959"] == pytest.approx(1e4 * np.log(101.5 / 101.0))
    assert bool(t.loc["AAA.AX", "inside_0959"]) is True
    assert bool(t.loc["BBB.AX", "inside_0959"]) is False   # 51.0 above the 50.5 band top
    assert t.loc["BBB.AX", "err_bps_0800"] == pytest.approx(1e4 * np.log(51.0 / 50.0))
    assert t.loc["AAA.AX", "prev_close_err_bps"] == pytest.approx(1e4 * np.log(101.5 / 100.0))


def test_incomplete_night_is_not_charted(store, tmp_path):
    (store / "history" / "2026-12-14.jsonl").unlink()  # no 22:00 mark left
    assert build_charts(store, tmp_path / "charts", {}) == []
    assert (tmp_path / "charts" / "index.html").exists()


def test_build_charts_writes_png_and_index(store, tmp_path):
    opens = {("AAA.AX", date(2026, 12, 15)): 101.5, ("BBB.AX", date(2026, 12, 15)): 51.0}
    out = tmp_path / "charts"
    paths = build_charts(store, out, opens)
    assert [p.name for p in paths] == ["morning_2026-12-15.png"]
    assert paths[0].stat().st_size > 10_000
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "morning_2026-12-15.png" in html and "AAA.AX" in html
