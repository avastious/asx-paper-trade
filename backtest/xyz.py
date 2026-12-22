"""Backtest: do Hyperliquid's 24/7 trade.xyz perps make the overnight and weekend fair price better?

`uv run python -m backtest.xyz [--universe original15|top50] [--jobs N] [--out DIR]` (offline: reads
the data/ cache; fill it first with `ingest.hyperliquid.fetch_hourly_xyz` for the XYZ_DRIVERS coins).

The xyz hourly history starts in late May 2026 (Hyperliquid serves 5,000 hourly candles), far
short of the 250-day training window, so the xyz perps cannot get their own fitted coefficients
yet. They are tested as stand-ins for the Yahoo drivers they track (ES=F -> xyz:SP500, HG=F ->
xyz:COPPER, GC=F -> xyz:GOLD, CL=F -> xyz:CL), using the Phase 0 ridge as fitted:

  model           Phase 0/1 model: Yahoo drivers (the current live model).
  xyz_ext         same fit; at prediction time each driver's Yahoo return is extended by the
                  xyz perp's move since Yahoo's last closed bar (fairvalue.features.extended_log_return).
                  Equal to `model` whenever Yahoo is live; differs when Yahoo is shut (weekends,
                  the daily futures break, US holidays).
  xyz_ext_tr      as xyz_ext, but also trained on extended features where xyz history exists.
  xyz_sub         same fit as `model`; xyz perp return from the anchor replaces the Yahoo return.
  index_only, prev_close_adj, prev_close_raw   the Phase 0 baselines.

Snapshots are the Phase 0 ones plus "sun20": 20:00 Sydney on the calendar day before a target
session that follows a weekend or holiday (Sunday evening for a Monday open), scored with the
07:00 model as the live engine does then. That is the weekend test: Yahoo has not moved since
Saturday morning, the xyz perps have.

No look-ahead: features use bars closed at or before each snapshot (bar close = start + 1h),
fits use only days before the prediction day, bands use residuals realised before it.
Scored only on target days whose anchor is after the first xyz bar (`EVAL_FROM`).
"""
import argparse
import os
from concurrent.futures import ProcessPoolExecutor
from datetime import date, time
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.dataset import FEATURE_PREFIX, build_stock_frame, feature_columns
from backtest.metrics import BPS, evaluate
from backtest.report import markdown_table
from backtest.run import DAY_COLUMNS, asx_calendar, load_data
from config.live import LIVE_RIDGE_ALPHAS
from config.universe import (
    ASX_INDEX, AUDUSD, BAND_GROUPS, BAND_LOOKBACK_DAYS, BAND_MIN_GROUP, BAND_MIN_STOCK, BAND_QUANTILES, ES,
    RIDGE_CV_SPLITS, SNAPSHOTS, TRAIN_WINDOW_DAYS, UNIVERSES, US_LISTINGS,
)
from fairvalue.bands import calibrate_bands
from fairvalue.features import extended_log_return, in_aud_terms, substituted_log_return
from fairvalue.index import index_weights, synthetic_index_daily
from fairvalue.model import ols_fitter, ridge_cv_fitter
from ingest.hyperliquid import XYZ_DRIVERS, fetch_hourly_xyz
from session.calendar import sydney_wall_to_utc

OUT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output" / "xyz"
METHODS = ["model", "xyz_ext", "xyz_ext_tr", "xyz_sub", "index_only", "index_xyz_ext", "prev_close_adj",
           "prev_close_raw"]
WEEKEND_LABEL = "sun20"
WEEKEND_TIME = time(20, 0)
WEEKEND_MODEL = "07:00"
SNAP_ORDER = [WEEKEND_LABEL] + list(SNAPSHOTS)


def eve_instants(target_days, prev_days) -> list:
    """20:00 Sydney on the calendar day before each target day, where that day is not the previous
    session (i.e. the target follows a weekend or holiday); else NaT."""
    out = []
    for d, p in zip(target_days, prev_days):
        eve = date.fromordinal(d.toordinal() - 1)
        out.append(sydney_wall_to_utc(eve, WEEKEND_TIME) if eve > p else pd.NaT)
    return out


def variant_features(frame: pd.DataFrame, hourly: dict, xyz: dict, us_listing: str | None, anchors, snaps,
                     how: str) -> np.ndarray:
    """Feature matrix in the frame's column order with each mapped driver replaced (how = yahoo/ext/sub)."""
    fn = {"ext": extended_log_return, "sub": substituted_log_return}.get(how)
    cols = {}
    for c in feature_columns(frame):
        name = c[len(FEATURE_PREFIX):]
        if name in hourly:
            if fn is not None and name in XYZ_DRIVERS:
                cols[c] = fn(hourly[name], xyz.get(XYZ_DRIVERS[name]), anchors, snaps)
            else:
                cols[c] = extended_log_return(hourly[name], None, anchors, snaps)
    if us_listing:
        usd = extended_log_return(hourly[us_listing], None, anchors, snaps)
        cols[f"{FEATURE_PREFIX}{us_listing}_aud"] = in_aud_terms(usd, cols[f"{FEATURE_PREFIX}{AUDUSD}"])
    return np.column_stack([cols[c] for c in feature_columns(frame)])


def _rolling_multi(X_train: np.ndarray, y: np.ndarray, usable: np.ndarray, fitter, window: int,
                   X_preds: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """One rolling fit per row on X_train (last `window` usable rows strictly before it), applied to
    every matrix in X_preds. Returns name -> (n, 3) array of pred, lo, hi (in-sample band)."""
    n = len(y)
    out = {k: np.full((n, 3), np.nan) for k in X_preds}
    usable_pos = np.flatnonzero(usable)
    for i in range(n):
        n_before = np.searchsorted(usable_pos, i)
        if n_before < window or not any(np.isfinite(Xp[i]).all() for Xp in X_preds.values()):
            continue
        train = usable_pos[n_before - window: n_before]
        predict = fitter(X_train[train], y[train])
        lo_q, hi_q = np.quantile(y[train] - predict(X_train[train]), BAND_QUANTILES)
        for k, Xp in X_preds.items():
            if np.isfinite(Xp[i]).all():
                p = predict(Xp[i: i + 1])[0]
                out[k][i] = (p, p + lo_q, p + hi_q)
    return out


def _long(frame: pd.DataFrame, res: dict[str, np.ndarray], stock: str, label: str) -> pd.DataFrame:
    parts = []
    for method, arr in res.items():
        part = frame[DAY_COLUMNS].copy()
        part["pred"], part["lo"], part["hi"] = arr[:, 0], arr[:, 1], arr[:, 2]
        part["actual"] = frame["target"]
        part["method"], part["stock"], part["snapshot"] = method, stock, label
        parts.append(part)
    return pd.concat(parts).reset_index()


def stock_rows(stock: str, daily_stock: pd.DataFrame, cal: pd.DataFrame, hourly: dict, xyz: dict,
               window: int, alphas) -> list[pd.DataFrame]:
    us = US_LISTINGS.get(stock)
    ridge = ridge_cv_fitter(alphas, RIDGE_CV_SPLITS)
    rows = []
    for label in SNAPSHOTS:
        frame = build_stock_frame(daily_stock, cal, hourly, label, us)
        anchors, snaps = pd.DatetimeIndex(frame["anchor_utc"]), pd.DatetimeIndex(frame["snapshot_utc"])
        y = frame["target"].to_numpy(dtype=float)
        usable = frame["usable"].to_numpy(dtype=bool)
        X = {how: variant_features(frame, hourly, xyz, us, anchors, snaps, how) for how in ("yahoo", "ext", "sub")}
        assert np.allclose(X["yahoo"], frame[feature_columns(frame)].to_numpy(dtype=float), equal_nan=True)
        es_col = feature_columns(frame).index(f"{FEATURE_PREFIX}{ES}")
        usable_ext = usable & np.isfinite(X["ext"]).all(axis=1)
        preds = _rolling_multi(X["yahoo"], y, usable, ridge, window,
                               {"model": X["yahoo"], "xyz_ext": X["ext"], "xyz_sub": X["sub"]})
        preds |= _rolling_multi(X["ext"], y, usable_ext, ridge, window, {"xyz_ext_tr": X["ext"]})
        preds |= _rolling_multi(X["yahoo"][:, [es_col]], y, usable, ols_fitter(), window,
                                {"index_only": X["yahoo"][:, [es_col]], "index_xyz_ext": X["ext"][:, [es_col]]})
        raw = frame["raw_offset"].to_numpy(dtype=float)
        preds["prev_close_adj"] = np.column_stack([np.zeros(len(y))] * 3)
        preds["prev_close_raw"] = np.column_stack([raw] * 3)
        rows.append(_long(frame, preds, stock, label))

        if label == WEEKEND_MODEL:
            eves = pd.DatetimeIndex(eve_instants(frame.index, frame["prev_date"]))
            has = ~eves.isna()
            Xe = {how: np.full_like(X["yahoo"], np.nan) for how in ("yahoo", "ext", "sub")}
            if has.any():
                for how in Xe:
                    Xe[how][has] = variant_features(frame, hourly, xyz, us, anchors[has], eves[has], how)
            wk = _rolling_multi(X["yahoo"], y, usable, ridge, window,
                                {"model": Xe["yahoo"], "xyz_ext": Xe["ext"], "xyz_sub": Xe["sub"]})
            wk |= _rolling_multi(X["ext"], y, usable_ext, ridge, window, {"xyz_ext_tr": Xe["ext"]})
            wk |= _rolling_multi(X["yahoo"][:, [es_col]], y, usable, ols_fitter(), window,
                                 {"index_only": Xe["yahoo"][:, [es_col]], "index_xyz_ext": Xe["ext"][:, [es_col]]})
            nan = np.where(has, 0.0, np.nan)
            wk["prev_close_adj"] = np.column_stack([nan] * 3)
            wk["prev_close_raw"] = np.column_stack([raw + nan] * 3)
            rows.append(_long(frame, wk, stock, WEEKEND_LABEL))
    return rows


def load_xyz(offline: bool = True) -> dict[str, pd.DataFrame]:
    return {coin: fetch_hourly_xyz(coin, offline=offline) for coin in XYZ_DRIVERS.values()}


def eval_from(xyz: dict) -> pd.Timestamp:
    """Score only targets whose anchor is after every mapped xyz perp has history."""
    return max(pd.DatetimeIndex(b["close_time"]).min() for b in xyz.values())


def build(stocks, jobs: int = 1, window: int = TRAIN_WINDOW_DAYS, alphas=LIVE_RIDGE_ALPHAS,
          offline: bool = True, index_target: str = "synthetic") -> pd.DataFrame:
    daily, hourly = load_data(offline=offline, stocks=stocks)
    if index_target == "synthetic":   # Yahoo's ^AXJO open is the previous close (fairvalue/index.py)
        daily[ASX_INDEX] = synthetic_index_daily(daily[ASX_INDEX], daily, index_weights(stocks))
    xyz = load_xyz(offline=offline)
    cal = asx_calendar(daily)
    names = [t for t in stocks if t != ASX_INDEX] + [ASX_INDEX]
    rows = []
    with ProcessPoolExecutor(max_workers=max(1, jobs)) as pool:
        futs = [pool.submit(stock_rows, t, daily[t], cal, hourly, xyz, window, alphas) for t in names]
        for f in futs:
            rows += f.result()
    long = pd.concat(rows, ignore_index=True)
    long = calibrate_bands(long, BAND_GROUPS, min_stock=BAND_MIN_STOCK, min_group=BAND_MIN_GROUP,
                           lookback_days=BAND_LOOKBACK_DAYS)
    start = eval_from(xyz)
    anchors = cal["prev_date"].dropna().map(lambda p: sydney_wall_to_utc(p, time(16, 10)))
    scored_days = set(anchors[anchors > start].index)
    long = long[long["session_date"].isin(scored_days)]
    ok = np.isfinite(long["pred"]) & np.isfinite(long["actual"]) & ~long["flagged"].astype(bool)
    counts = ok.groupby([long["stock"], long["snapshot"], long["session_date"]]).transform("sum")
    return long[ok & (counts == len(METHODS))].reset_index(drop=True)


SUBSETS = {
    "all": lambda d: np.ones(len(d), dtype=bool),
    "weekday_overnight": lambda d: ~(d["is_monday"] | d["is_post_holiday"]),
    "after_weekend_or_holiday": lambda d: d["is_monday"] | d["is_post_holiday"],
}


def metrics(preds: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (snap, method), g in preds.groupby(["snapshot", "method"]):
        for subset, sel in SUBSETS.items():
            s = g[np.asarray(sel(g), dtype=bool)]
            if len(s):
                rows.append({"snapshot": snap, "subset": subset, "method": method,
                             **evaluate(s["actual"], s["pred"], s["lo"], s["hi"])})
    out = pd.DataFrame(rows)
    out["snapshot"] = pd.Categorical(out["snapshot"], SNAP_ORDER, ordered=True)
    out["method"] = pd.Categorical(out["method"], METHODS, ordered=True)
    return out.sort_values(["subset", "snapshot", "method"]).reset_index(drop=True)


def paired(preds: pd.DataFrame, a: str, b: str, subset: str) -> pd.DataFrame:
    """Daily cross-stock mean of |err_a| - |err_b| (bps) with a t-stat over days (negative = a better)."""
    rows = []
    sel = preds[np.asarray(SUBSETS[subset](preds), dtype=bool)]
    for snap, g in sel.groupby("snapshot", observed=True):
        err = (g["actual"] - g["pred"]).abs() * BPS
        wide = err.groupby([g["session_date"], g["stock"], g["method"]]).first().unstack("method")
        d = (wide[a] - wide[b]).groupby(level="session_date").mean()
        se = d.std(ddof=1) / np.sqrt(len(d)) if len(d) > 1 else np.nan
        rows.append({"snapshot": snap, "subset": subset, "compare": f"{a} - {b}", "mean_diff_bps": d.mean(),
                     "se_bps": se, "t_stat": d.mean() / se if se else np.nan, "n_days": len(d)})
    out = pd.DataFrame(rows)
    if len(out):
        out["snapshot"] = pd.Categorical(out["snapshot"], SNAP_ORDER, ordered=True)
        out = out.sort_values("snapshot")
    return out.reset_index(drop=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--universe", choices=sorted(UNIVERSES), default="original15")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--index-target", choices=["synthetic", "yahoo"], default="synthetic",
                    help="^AXJO open: rebuilt from the members' opens (default) or Yahoo's (= previous close)")
    args = ap.parse_args()
    stocks = UNIVERSES[args.universe]
    preds = build(stocks, jobs=min(args.jobs, os.cpu_count() or 1), index_target=args.index_target)
    args.out.mkdir(parents=True, exist_ok=True)
    preds.to_csv(args.out / f"preds_{args.universe}.csv", index=False)
    table = metrics(preds)
    table.to_csv(args.out / f"metrics_{args.universe}.csv", index=False)
    tests = pd.concat([paired(preds, m, "model", s) for m in ("xyz_ext", "xyz_ext_tr", "xyz_sub")
                       for s in SUBSETS], ignore_index=True)
    tests.to_csv(args.out / f"paired_{args.universe}.csv", index=False)
    cols = ["snapshot", "method", "n", "mae_bps", "rmse_bps", "r2_vs_zero", "hit_rate", "coverage_80"]
    lines = [f"# xyz driver backtest ({args.universe}), targets {preds['session_date'].min()} to "
             f"{preds['session_date'].max()}", ""]
    for s in SUBSETS:
        lines += [f"## {s}", "", markdown_table(table[table["subset"] == s][cols]), ""]
    lines += ["## paired daily |err| difference vs model (bps; negative = xyz better)", "",
              markdown_table(tests), ""]
    ix = preds[preds["stock"] == ASX_INDEX]
    if len(ix):
        t = metrics(ix)
        for s in SUBSETS:
            lines += [f"## {ASX_INDEX} ({args.index_target} open target), {s}", "",
                      markdown_table(t[t["subset"] == s][cols]), ""]
    (args.out / f"summary_{args.universe}.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
