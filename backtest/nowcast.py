"""Daytime nowcast backtest: `uv run python -m backtest.nowcast [--offline] [--universe top50]`.

Free 5-minute bars: Yahoo for the stocks, ES=F and AUD/USD (about 60 days), Hyperliquid for
the live S&P 500, Nikkei, KOSPI and copper perps (cached, from 24 Nov 2026). Every 5 minutes of each stock's continuous session,
from 2 delays after its open to the closing auction, it predicts the price now from the
20-minute-delayed price (fairvalue/nowcast.py) and compares with the price 20 minutes later,
i.e. the true price at that instant. Baseline: the delayed price itself (what the oracle used
before). Two nowcasts on the same instants: "yahoo" (ES=F 10 min late, AUD/USD, own move) and
"live" (the config's NOWCAST_DRIVERS, all live, plus own move). Per stock and test day, ridge (alpha by walk-forward CV, Phase 1 grid) is fitted on
the previous NOWCAST_TRAIN_DAYS sessions only; the 80% band comes from that window's residual
quantiles. Writes reports/output/nowcast/ (CSV and summary.md).
"""
import argparse
import time as _time
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.metrics import BPS, evaluate
from backtest.report import markdown_table
from config.live import LIVE_RIDGE_ALPHAS, NOWCAST_CV_SPLITS, NOWCAST_DELAY_MINUTES, NOWCAST_DRIVERS, NOWCAST_TRAIN_DAYS
from config.universe import AUDUSD, ES, UNIVERSES

SETS = {"yahoo": ["es", "aud", "mom"], "live": list(NOWCAST_DRIVERS) + ["mom"]}
from fairvalue.bands import conformal_offsets
from fairvalue.model import ridge_cv_fitter
from fairvalue.nowcast import features_at
from ingest.hyperliquid import fetch_5m
from ingest.yahoo import fetch_intraday_5m
from session.state import is_trading_day, session_times, sydney_date

OUT = Path(__file__).resolve().parent.parent / "reports" / "output" / "nowcast"


def instants_for(ticker: str, days) -> pd.DatetimeIndex:
    out = []
    D = pd.Timedelta(minutes=NOWCAST_DELAY_MINUTES)
    for d in days:
        if not is_trading_day(d):
            continue
        st = session_times(d, ticker)
        first = (st.continuous_start + pd.Timedelta(minutes=5)).ceil("5min") + 2 * D   # S(t-2D) is today's
        out.append(pd.date_range(first, st.close_auction_start, freq="5min"))
    return pd.DatetimeIndex(np.concatenate(out) if out else [], tz="UTC")


def stock_rows(tk: str, stock: pd.Series, drivers: dict) -> pd.DataFrame:
    days = sorted({sydney_date(t) for t in stock.index})
    f = features_at(stock, drivers, instants_for(tk, days)).dropna()
    f["day"] = [sydney_date(t) for t in f.index]
    fit = ridge_cv_fitter(LIVE_RIDGE_ALPHAS, NOWCAST_CV_SPLITS)
    rows = []
    udays = sorted(f["day"].unique())
    for i, d in enumerate(udays):
        if i < NOWCAST_TRAIN_DAYS:
            continue
        tr = f[f["day"].isin(udays[i - NOWCAST_TRAIN_DAYS:i])]
        te = f[f["day"] == d]
        y = tr["y"].to_numpy()
        row = pd.DataFrame({"stock": tk, "day": d, "t": te.index, "actual": te["y"].to_numpy()})
        row["base_lo"], row["base_hi"] = conformal_offsets(y)
        for name, cols in SETS.items():
            model = fit(tr[cols].to_numpy(), y)
            lo, hi = conformal_offsets(y - model(tr[cols].to_numpy()))
            pred = model(te[cols].to_numpy())
            row[f"pred_{name}"], row[f"lo_{name}"], row[f"hi_{name}"] = pred, pred + lo, pred + hi
            row[f"alpha_{name}"] = model.alpha
        rows.append(row)
    return pd.concat(rows) if rows else pd.DataFrame()


def summarise(p: pd.DataFrame) -> pd.DataFrame:
    rows = []
    methods = [(f"nowcast_{n}", p[f"pred_{n}"], p[f"lo_{n}"], p[f"hi_{n}"]) for n in SETS]
    for name, pred, lo, hi in methods + [("delayed price (before)", 0 * p["actual"], p["base_lo"], p["base_hi"])]:
        m = evaluate(p["actual"], pred, lo, hi)
        rows.append({"method": name, **{k: m[k] for k in ("n", "mae_bps", "rmse_bps", "r2_vs_zero", "hit_rate",
                                                          "coverage_80")},
                     "band_width_bps": float(np.median(hi - lo)) * BPS})
    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--universe", default="top50", choices=sorted(UNIVERSES))
    args = parser.parse_args()
    drivers = {"es": (fetch_intraday_5m(ES, offline=True)["close"], 10)}
    for name, (src, sym, late) in NOWCAST_DRIVERS.items():
        ser = fetch_5m(sym, offline=args.offline) if src == "hl" else fetch_intraday_5m(sym, offline=args.offline)["close"]
        drivers[name] = (ser, late)
    parts = []
    for tk in UNIVERSES[args.universe]:
        try:
            stock = fetch_intraday_5m(tk, offline=args.offline)["close"]
        except Exception as err:  # noqa: BLE001
            print(f"{tk}: no 5-minute data ({err})")
            continue
        if not args.offline:
            _time.sleep(0.5)
        parts.append(stock_rows(tk, stock, drivers))
    p = pd.concat(parts, ignore_index=True)
    OUT.mkdir(parents=True, exist_ok=True)
    p.to_csv(OUT / "predictions.csv.gz", index=False)
    overall = summarise(p)
    hours = p.assign(hour=pd.to_datetime(p["t"], utc=True).dt.tz_convert("Australia/Sydney").dt.hour)
    by_hour = pd.concat([summarise(g).assign(hour=h) for h, g in hours.groupby("hour")])
    by_stock = pd.concat([summarise(g).assign(stock=s) for s, g in p.groupby("stock")])
    gain = by_stock.pivot(index="stock", columns="method", values="mae_bps")
    gain["gain_bps"] = gain["delayed price (before)"] - gain["nowcast_live"]
    for name, df in (("overall", overall), ("by_hour", by_hour), ("by_stock", by_stock)):
        df.to_csv(OUT / f"{name}.csv", index=False)
    days = sorted(p["day"].unique())
    lines = [f"# Daytime nowcast backtest ({p['stock'].nunique()} stocks, test days {days[0]} to {days[-1]}, "
             f"{len(days)} days)", "", "Target: the true price now. yahoo: the 20-minute-delayed price, ES=F 10 "
             "minutes late, AUD/USD live, own move. live: ES=F 10 minutes late, Hyperliquid Nikkei 225, KOSPI 200 "
             "and copper (live), AUD/USD live, own move.", "", markdown_table(overall.round(3), 3), "",
             "## By Sydney hour", "", markdown_table(by_hour.round(2), 2), "",
             f"Stocks where the live nowcast helps most / least (MAE gain, bps): "
             + ", ".join(f"{s} {g:+.1f}" for s, g in gain["gain_bps"].sort_values(ascending=False).head(5).items())
             + " / " + ", ".join(f"{s} {g:+.1f}" for s, g in gain["gain_bps"].sort_values().head(5).items()),
             "", "Chosen alpha (live), share: "
             + ", ".join(f"{a:g} {v:.0%}" for a, v in p["alpha_live"].value_counts(normalize=True).head(4).items())]
    (OUT / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:8]))


if __name__ == "__main__":
    main()
