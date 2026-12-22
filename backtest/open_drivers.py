"""Backtest: do free US-listed prices that carry Australian news improve the opening price?

`uv run python -m backtest.open_drivers [--holdout] [--jobs N] [--refresh]`

The live model knows the overnight move of the S&P 500, AUD/USD, copper, gold, oil and, for a
few stocks, a US listing. Candidates (all free, Yahoo hourly, about three years):

  ewa       + EWA, the US-listed fund of Australian shares, in AUD terms, for every stock.
  sector    + the US sector funds that match the stock's sector (SECTOR_FUNDS), in AUD terms.
  adr       + US listings the live model lacks: RIO (Rio Tinto plc) and WDS (Woodside).
  all       ewa + sector + adr.
  *_w500    the same with a 500-day training window instead of 250.
  live      all_w500 with the xyz perps standing in for four futures at prediction time, as the
            live oracle does (backtest.xyz). Equal to all_w500 before xyz history starts, late
            May 2026. A check of what runs, not a candidate.
  *_pool    the average of the stock's own model and one fitted on its sector's average open.

Method: 3 years of daily bars; rolling ridge exactly as live (walk-forward alpha, only days
before the prediction day). Scored days are split in time: the older half ("dev") is for
choosing, the newer half ("holdout") is printed only with --holdout, once, for the choice.
No look-ahead: a US bar counts once it has closed (16:00 New York = 08:00 Sydney in summer).
"""
import argparse
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.dataset import FEATURE_PREFIX, build_stock_frame, feature_columns
from backtest.run import asx_calendar, drivers_for
from config.live import LIVE_RIDGE_ALPHAS
from config.universe import (
    ASX_INDEX, AUDUSD, HOURLY_PERIOD, NEW_YORK_TZ, RELATED_ADR, RIDGE_CV_SPLITS, SECTOR_FUNDS, SECTORS, UNIVERSES,
    US_EQUITY_CLOSE, US_LISTINGS,
)
from fairvalue.features import driver_log_return, in_aud_terms, substituted_log_return
from fairvalue.index import index_weights, synthetic_index_daily
from fairvalue.model import ridge_cv_fitter
from ingest.hyperliquid import XYZ_DRIVERS, fetch_hourly_xyz
from ingest.yahoo import _load_or_fetch, daily_bars_from_yahoo, fetch_hourly, hourly_bars_from_yahoo

FUNDS = sorted({f for v in SECTOR_FUNDS.values() for f in v} | set(RELATED_ADR.values()) | {"EWA"})
OUT = Path(__file__).resolve().parent.parent / "reports" / "output" / "open_drivers.csv"
SNAPS = ("07:00", "08:00", "09:59")
WINDOWS = {"": 250, "_w500": 500}
FEATURE_SETS = ("base", "ewa", "sector", "adr", "all")


def extra_names(stock: str, which: str) -> list[str]:
    names = []
    if which in ("ewa", "all"):
        names.append("EWA")
    if which in ("sector", "all"):
        names += SECTOR_FUNDS.get(SECTORS.get(stock, ""), []) if stock != ASX_INDEX else ["XLF", "XME"]
    if which in ("adr", "all") and stock in RELATED_ADR:
        names.append(RELATED_ADR[stock])
    return names


def rolling(X, y, usable, window, X_now=None):
    fit = ridge_cv_fitter(LIVE_RIDGE_ALPHAS, RIDGE_CV_SPLITS)
    X_now = X if X_now is None else X_now
    out, pos = np.full(len(y), np.nan), np.flatnonzero(usable)
    ok = np.isfinite(X).all(axis=1)
    for i in range(len(y)):
        k = np.searchsorted(pos, i)
        if ok[i] and k >= min(window, 250):               # 500: uses what there is, at least 250
            tr = pos[max(0, k - window):k]
            out[i] = fit(X[tr], y[tr])(X_now[i:i + 1])[0]
    return out


def one(job):
    stock, daily, cal, hourly, sector_y, xyz = job
    rows = []
    for snap in SNAPS:
        f = build_stock_frame(daily, cal, hourly, snap, US_LISTINGS.get(stock))
        a, s = pd.DatetimeIndex(f["anchor_utc"]), pd.DatetimeIndex(f["snapshot_utc"])
        aud = f[f"{FEATURE_PREFIX}{AUDUSD}"].to_numpy()
        base = f[feature_columns(f)].to_numpy(dtype=float)
        y, usable = f["target"].to_numpy(), f["usable"].to_numpy(dtype=bool)
        ys = sector_y.reindex(f.index).to_numpy(dtype=float)
        out = pd.DataFrame({"day": f.index, "stock": stock, "snap": snap, "actual": y, "scored": usable,
                            "prev_close": 0.0, "after_break": [(d - p).days > 1 for d, p in zip(f.index, f["prev_date"])]})
        for which in FEATURE_SETS:
            extra = [in_aud_terms(driver_log_return(hourly[n], a, s), aud) for n in extra_names(stock, which)]
            X = np.column_stack([base] + extra) if extra else base
            for tag, w in WINDOWS.items():
                own = rolling(X, y, usable & np.isfinite(X).all(axis=1), w)
                out[which + tag] = own
                if which + tag == "all_w500":
                    now = X.copy()
                    for k, c in enumerate(feature_columns(f)):
                        coin = XYZ_DRIVERS.get(c[len(FEATURE_PREFIX):])
                        if coin in xyz:
                            now[:, k] = substituted_log_return(hourly[c[len(FEATURE_PREFIX):]], xyz[coin], a, s)
                    out["live"] = rolling(X, y, usable & np.isfinite(X).all(axis=1), w, now)
                pool = rolling(X, ys, np.isfinite(ys) & np.isfinite(X).all(axis=1), w)
                out[which + tag + "_pool"] = (own + pool) / 2
        rows.append(out)
    return pd.concat(rows)


def score(p: pd.DataFrame, methods) -> pd.DataFrame:
    rows = []
    base = (p["base"] - p["actual"]).abs()
    for m in methods:
        e = p[m] - p["actual"]
        d = (e.abs() - base).groupby(p["day"]).mean()
        rows.append({"method": m, "MAE": e.abs().mean() * 1e4, "RMSE": np.sqrt((e ** 2).mean()) * 1e4,
                     "hit": (np.sign(p[m]) == np.sign(p["actual"]))[p["actual"] != 0].mean(),
                     "dMAE": d.mean() * 1e4, "t": d.mean() / d.std() * np.sqrt(len(d)) if d.std() > 0 else 0.0,
                     "n": len(p)})
    return pd.DataFrame(rows).set_index("method").round(3)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--holdout", nargs="+", metavar="METHOD", help="score these methods on the newer half")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    args = ap.parse_args()
    stocks = list(UNIVERSES["top50"])
    daily = {t: daily_bars_from_yahoo(_load_or_fetch("daily3y", t, "3y", "1d", args.refresh)) for t in stocks + [ASX_INDEX]}
    hourly = {d: fetch_hourly(d, HOURLY_PERIOD, args.refresh) for d in drivers_for(stocks)}
    for f in FUNDS:
        hourly[f] = hourly_bars_from_yahoo(_load_or_fetch("hourly", f, HOURLY_PERIOD, "1h", args.refresh),
                                           (NEW_YORK_TZ, US_EQUITY_CLOSE))
    cal = asx_calendar(daily)
    daily[ASX_INDEX] = synthetic_index_daily(daily[ASX_INDEX], daily, index_weights(stocks))
    frames = {t: build_stock_frame(daily[t], cal, hourly, "07:00", US_LISTINGS.get(t)) for t in stocks}
    y = pd.DataFrame({t: f["target"].where(f["usable"]) for t, f in frames.items()})
    xyz, jobs = {c: fetch_hourly_xyz(c, offline=True) for c in XYZ_DRIVERS.values()}, []
    for t in stocks + [ASX_INDEX]:
        mates = [u for u in stocks if t == ASX_INDEX or SECTORS.get(u) == SECTORS.get(t)]
        jobs.append((t, daily[t], cal, hourly, y[mates].mean(axis=1), xyz))
    with ProcessPoolExecutor(args.jobs) as ex:
        p = pd.concat(ex.map(one, jobs))
    methods = ["prev_close"] + [w + t + q for w in FEATURE_SETS for t in WINDOWS for q in ("", "_pool")]
    p = p[p["scored"] & np.isfinite(p[methods]).all(axis=1)]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    p.to_csv(OUT, index=False)                    # read by backtest.weekend
    days = np.array(sorted(p["day"].unique()))
    cut = days[len(days) // 2]
    part, name = (p[p["day"] >= cut], "HOLDOUT") if args.holdout else (p[p["day"] < cut], "dev")
    show = ["prev_close", "base"] + args.holdout if args.holdout else methods
    print(f"{name}: {part['day'].min()} to {part['day'].max()}, {part['day'].nunique()} sessions")
    for label, q in [(s, part[part["snap"] == s]) for s in SNAPS] + [
            ("08:00 after weekend/holiday", part[(part["snap"] == "08:00") & part["after_break"]]),
            ("08:00 ^AXJO", part[(part["snap"] == "08:00") & (part["stock"] == ASX_INDEX)])]:
        print(f"\n== {label}\n{score(q, show).to_string()}")


if __name__ == "__main__":
    main()
