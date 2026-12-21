"""End-to-end Phase 0 backtest: `uv run python -m backtest.run [--offline | --refresh] [--fixed-alpha A] [--grid phase1]
[--universe original15|top50|asx200] [--jobs N]`.

Loads cached Yahoo data (downloading only what is missing, or nothing with
--offline), builds features for every stock and snapshot, runs the model and
baselines out of sample, calibrates the 80% bands on out-of-sample residuals and
writes metric CSVs, tables and charts to reports/output/.
"""
import argparse
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.dataset import build_stock_frame
from backtest.methods import METHODS, predict_all_methods
from backtest.report import write_outputs
from config.live import LIVE_RIDGE_ALPHAS
from config.universe import (
    ASX_INDEX, ASX_STOCKS, BAND_GROUPS, BAND_LOOKBACK_DAYS, BAND_MIN_GROUP, BAND_MIN_STOCK, COMMON_DRIVERS,
    DAILY_PERIOD, HOURLY_PERIOD, RIDGE_ALPHAS, SNAPSHOTS, TRAIN_WINDOW_DAYS, UNIVERSES, US_LISTINGS,
)
from fairvalue.bands import calibrate_bands
from ingest.yahoo import fetch_daily, fetch_hourly
from session.calendar import build_calendar

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output"
DAY_COLUMNS = ["is_ex_div", "is_monday", "is_post_holiday", "flagged", "dividends"]


def drivers_for(stocks) -> list[str]:
    return COMMON_DRIVERS + sorted({US_LISTINGS[t] for t in stocks if t in US_LISTINGS})


def load_data(refresh: bool = False, offline: bool = False, stocks=ASX_STOCKS) -> tuple[dict, dict]:
    daily = {t: fetch_daily(t, DAILY_PERIOD, refresh, offline) for t in list(stocks) + [ASX_INDEX]}
    hourly = {t: fetch_hourly(t, HOURLY_PERIOD, refresh, offline) for t in drivers_for(stocks)}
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


def _stock_rows(stock: str, daily_stock: pd.DataFrame, cal: pd.DataFrame, hourly: dict, window: int,
                alphas) -> list[pd.DataFrame]:
    rows = []
    for label in SNAPSHOTS:
        frame = build_stock_frame(daily_stock, cal, hourly, label, US_LISTINGS.get(stock))
        rows.append(_long_rows(frame, predict_all_methods(frame, window, alphas), stock, label))
    return rows


def build_predictions(daily: dict, hourly: dict, window: int, alphas=RIDGE_ALPHAS, stocks=None,
                      jobs: int = 1) -> pd.DataFrame:
    """Out-of-sample predictions for `stocks` (default: every stock in `daily`) and the index.
    With jobs > 1 the stocks run in parallel processes (same results, stock by stock)."""
    cal = asx_calendar(daily)
    names = [t for t in (stocks if stocks is not None else daily) if t != ASX_INDEX] + [ASX_INDEX]
    rows = []
    if jobs > 1:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            futs = [pool.submit(_stock_rows, t, daily[t], cal, hourly, window, alphas) for t in names]
            for f in futs:
                rows += f.result()
    else:
        for t in names:
            rows += _stock_rows(t, daily[t], cal, hourly, window, alphas)
    preds = calibrate_bands(
        pd.concat(rows, ignore_index=True), BAND_GROUPS,
        min_stock=BAND_MIN_STOCK, min_group=BAND_MIN_GROUP, lookback_days=BAND_LOOKBACK_DAYS,
    )
    return _common_sample(preds)


def _common_sample(preds: pd.DataFrame) -> pd.DataFrame:
    """Keep stock-day-snapshots where every method has a prediction and the actual is known."""
    ok = np.isfinite(preds["pred"]) & np.isfinite(preds["actual"])
    counts = ok.groupby([preds["stock"], preds["snapshot"], preds["session_date"]]).transform("sum")
    return preds[counts == len(METHODS)].reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="re-download instead of using the data/ cache")
    parser.add_argument("--offline", action="store_true", help="never touch the network; fail if a cache file is missing")
    parser.add_argument("--fixed-alpha", type=float, default=None,
                        help="ablation: fixed ridge alpha instead of walk-forward CV")
    parser.add_argument("--grid", choices=["phase0", "phase1"], default="phase0",
                        help="ridge alpha grid: phase0 (0.1-1000, the Phase 0 results) or phase1 (0.01-10000)")
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR, help="output directory")
    parser.add_argument("--universe", choices=sorted(UNIVERSES), default="original15",
                        help="stocks to backtest (config/universe.py); the Phase 0 results are original15")
    parser.add_argument("--jobs", type=int, default=1, help="parallel processes (default 1)")
    args = parser.parse_args()
    if args.refresh and args.offline:
        parser.error("--refresh and --offline are mutually exclusive")

    stocks = UNIVERSES[args.universe]
    daily, hourly = load_data(args.refresh, args.offline, stocks)
    grid = RIDGE_ALPHAS if args.grid == "phase0" else LIVE_RIDGE_ALPHAS
    alphas = grid if args.fixed_alpha is None else (args.fixed_alpha,)
    t0 = time.time()
    preds = build_predictions(daily, hourly, TRAIN_WINDOW_DAYS, alphas, stocks,
                              jobs=max(1, min(args.jobs, os.cpu_count() or 1)))
    print(f"predictions for {len(stocks)} stocks in {time.time() - t0:.0f}s")
    write_outputs(preds, daily, args.out, grid=grid)


if __name__ == "__main__":
    main()
