"""End-to-end Phase 0 backtest: `uv run python -m backtest.run [--refresh]`.

Loads cached Yahoo data (downloading only what is missing), builds features for
every stock and snapshot, runs the model and baselines out of sample and writes
metric CSVs, tables and charts to reports/output/.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.dataset import build_stock_frame
from backtest.methods import METHODS, predict_all_methods
from backtest.report import write_outputs
from config.universe import (
    ASX_INDEX, ASX_STOCKS, DAILY_PERIOD, HOURLY_DRIVERS, HOURLY_PERIOD, RIDGE_ALPHA,
    SNAPSHOTS, TRAIN_WINDOW_DAYS, US_LISTINGS,
)
from ingest.yahoo import fetch_daily, fetch_hourly
from session.calendar import build_calendar

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output"
DAY_COLUMNS = ["is_ex_div", "is_monday", "is_post_holiday", "flagged", "dividends"]


def load_data(refresh: bool = False) -> tuple[dict, dict]:
    daily = {t: fetch_daily(t, DAILY_PERIOD, refresh) for t in ASX_STOCKS + [ASX_INDEX]}
    hourly = {t: fetch_hourly(t, HOURLY_PERIOD, refresh) for t in HOURLY_DRIVERS}
    return daily, hourly


def asx_calendar(daily: dict) -> pd.DataFrame:
    """ASX trading days = days on which ^AXJO has a daily bar."""
    index_bars = daily[ASX_INDEX].dropna(subset=["close"])
    return build_calendar(list(index_bars.index))


def _long_rows(frame: pd.DataFrame, preds: dict, stock: str, label: str) -> pd.DataFrame:
    parts = []
    for method, p in preds.items():
        part = frame[DAY_COLUMNS].join(p)
        part["actual"] = frame["target"]
        part["method"], part["stock"], part["snapshot"] = method, stock, label
        parts.append(part)
    return pd.concat(parts).reset_index()


def build_predictions(daily: dict, hourly: dict, window: int, alpha: float) -> pd.DataFrame:
    cal = asx_calendar(daily)
    rows = []
    for stock in ASX_STOCKS + [ASX_INDEX]:
        for label in SNAPSHOTS:
            frame = build_stock_frame(daily[stock], cal, hourly, label, US_LISTINGS.get(stock))
            rows.append(_long_rows(frame, predict_all_methods(frame, window, alpha), stock, label))
    return _common_sample(pd.concat(rows, ignore_index=True))


def _common_sample(preds: pd.DataFrame) -> pd.DataFrame:
    """Keep stock-day-snapshots where every method has a prediction and the actual is known."""
    ok = np.isfinite(preds["pred"]) & np.isfinite(preds["actual"])
    counts = ok.groupby([preds["stock"], preds["snapshot"], preds["session_date"]]).transform("sum")
    return preds[counts == len(METHODS)].reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="re-download instead of using the data/ cache")
    args = parser.parse_args()

    daily, hourly = load_data(args.refresh)
    preds = build_predictions(daily, hourly, TRAIN_WINDOW_DAYS, RIDGE_ALPHA)
    write_outputs(preds, daily, OUTPUT_DIR)


if __name__ == "__main__":
    main()
