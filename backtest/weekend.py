"""Backtest: can the open after a weekend or holiday be predicted better?

`uv run python -m backtest.weekend [--holdout]`, after `backtest.open_drivers` (reads its output).

On a Monday the live model's US prices date from Friday's New York close. In the Sydney summer
US futures reopen at 10:00 Sydney, after the ASX open; in winter at 08:00. So the correction
must come from something that trades at weekends. Each candidate adds one term to the live
model's prediction on days after a break, with one coefficient shared by all stocks (a break
happens about once a week, too rarely for each stock to learn its own):

  scale    prediction x k
  btc      + b x bitcoin's move from the last US stock close to the snapshot
  eth      the same with ether
  btc_beta + b x that move x the stock's own S&P 500 sensitivity (trailing 250 days)
  bias     + the average miss on earlier such days

The coefficient is fitted on earlier break days only (at least 25), by least squares with a
ridge that pulls it to "no correction". Same time split as backtest.open_drivers.
"""
import argparse

import numpy as np
import pandas as pd

from backtest.open_drivers import OUT, score
from config.universe import HOURLY_PERIOD
from fairvalue.features import driver_log_return
from ingest.yahoo import fetch_hourly
from session.calendar import snapshot_instant

MIN_DAYS = 25
MODEL = "all_w500"
METHODS = ["scale", "btc", "eth", "btc_beta", "bias"]


def last_us_close(ts: pd.Timestamp) -> pd.Timestamp:
    """The last 16:00 New York on a weekday at or before `ts` (US holidays ignored)."""
    ny = ts.tz_convert("America/New_York")
    d = pd.Timestamp(f"{ny.date()} 16:00", tz="America/New_York")
    while d > ny or d.weekday() >= 5:
        d = pd.Timestamp(f"{(d - pd.Timedelta(days=1)).date()} 16:00", tz="America/New_York")
    return d.tz_convert("UTC")


def walk_forward(q: pd.DataFrame, x: str) -> np.ndarray:
    """Correction b x q[x], b fitted on the residuals of earlier days. The ridge equals the
    information of MIN_DAYS average days."""
    out = np.zeros(len(q))
    by_day = pd.DataFrame({"day": q["day"], "xx": q[x] ** 2, "xy": q[x] * (q["actual"] - q["base"])}).groupby("day").sum()
    xx, xy = by_day["xx"].to_numpy(), by_day["xy"].to_numpy()
    b = pd.Series(0.0, index=by_day.index)
    for i in range(MIN_DAYS, len(by_day)):
        b.iloc[i] = xy[:i].sum() / (xx[:i].sum() + MIN_DAYS * xx[:i].mean())
    out = q["day"].map(b).to_numpy() * q[x].to_numpy()
    return np.where(np.isfinite(out), out, 0.0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--holdout", action="store_true")
    args = ap.parse_args()
    p = pd.read_csv(OUT, parse_dates=["day"])
    p["day"] = p["day"].dt.date
    days = np.array(sorted(p["day"].unique()))
    cut = days[len(days) // 2]
    coins = {c: fetch_hourly(f"{c.upper()}-USD", HOURLY_PERIOD) for c in ("btc", "eth")}
    for snap in ("07:00", "08:00", "09:59"):
        q = p[(p["snap"] == snap) & p["after_break"]].copy()
        q["base"] = q[MODEL]
        ds = sorted(q["day"].unique())
        at = pd.DatetimeIndex([snapshot_instant(snap, d, d) for d in ds])
        frm = pd.DatetimeIndex([last_us_close(t) for t in at])
        for c, bars in coins.items():
            q[f"x_{c}"] = q["day"].map(dict(zip(ds, driver_log_return(bars, frm, at)))).fillna(0.0)
        # sensitivity to the market: slope of the stock's opens on the average open, earlier days only
        allr = p[p["snap"] == snap].pivot_table(index="day", columns="stock", values="actual")
        mkt = allr.mean(axis=1)
        beta = allr.rolling(250, min_periods=60).cov(mkt).div(mkt.rolling(250, min_periods=60).var(), axis=0).shift(1)
        q["beta"] = [beta.at[d, s] if s in beta.columns else 1.0 for d, s in zip(q["day"], q["stock"])]
        q["x_btc_beta"] = q["x_btc"] * q["beta"].fillna(1.0)
        q["x_scale"], q["x_bias"] = q["base"], 1.0
        for m in METHODS:
            q[m] = q["base"] + walk_forward(q, f"x_{m}")
        part = q[q["day"] >= cut] if args.holdout else q[q["day"] < cut]
        part = part[part["day"] >= ds[MIN_DAYS]]
        print(f"\n== {'HOLDOUT' if args.holdout else 'dev'} {snap}, {part['day'].nunique()} days after a break")
        print(score(part, ["prev_close", "base"] + METHODS).to_string())


if __name__ == "__main__":
    main()
