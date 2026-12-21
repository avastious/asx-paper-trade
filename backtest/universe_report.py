"""Phase 4 universe comparison: `uv run python -m backtest.universe_report reports/output/phase4_backtest_top50`.

Reads a backtest's predictions.csv (backtest.run --universe ...) and the cached daily bars,
and writes, next to it:
  by_group.csv      headline metrics (clean days) for the original 15 against the new names,
                    per snapshot and method;
  by_stock_new.csv  per stock: coverage (usable days), model MAE at 07:00 and 09:59, the
                    gain over the previous-close baseline, liquidity and open-price flags;
  universe.md       the same as markdown tables.
Thin names: median daily traded value (close x volume) over the last 60 sessions below
THIN_TRADED_VALUE_AUD. Open anomalies: the share of days ingest/quality.py flags.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.metrics import BPS, evaluate
from backtest.report import markdown_table
from config.universe import ASX_INDEX, ASX_STOCKS, DAILY_PERIOD
from ingest.quality import flag_suspicious_opens
from ingest.yahoo import fetch_daily

THIN_TRADED_VALUE_AUD = 10e6
HEADLINE_SNAPSHOTS = ("07:00", "09:59")


def group_metrics(preds: pd.DataFrame) -> pd.DataFrame:
    p = preds[(preds["stock"] != ASX_INDEX) & ~preds["flagged"]].copy()
    p["group"] = np.where(p["stock"].isin(ASX_STOCKS), "original15", "new")
    rows = []
    for (grp, snap, method), g in p.groupby(["group", "snapshot", "method"]):
        m = evaluate(g["actual"], g["pred"], g["lo"], g["hi"])
        rows.append({"group": grp, "snapshot": snap, "method": method, "stocks": g["stock"].nunique(),
                     **{k: m[k] for k in ("n", "mae_bps", "rmse_bps", "r2_vs_zero", "hit_rate", "coverage_80")}})
    return pd.DataFrame(rows)


def stock_table(preds: pd.DataFrame) -> pd.DataFrame:
    p = preds[preds["stock"] != ASX_INDEX]
    rows = []
    for tk, g in p.groupby("stock"):
        d = fetch_daily(tk, DAILY_PERIOD, offline=True)
        flags = flag_suspicious_opens(d)
        tv = (d["close"] * d["volume"]).tail(60).median()
        row = {"stock": tk, "group": "original15" if tk in ASX_STOCKS else "new", "daily_bars": len(d),
               "eval_days": int(g.loc[g["method"] == "model", "session_date"].nunique()),
               "median_traded_value_60d_aud_m": round(tv / 1e6, 1), "thin": bool(tv < THIN_TRADED_VALUE_AUD),
               "open_flag_pct": round(100 * flags["flagged"].mean(), 2),
               "zero_volume_days": int(flags["flag_zero_volume"].sum())}
        clean = g[~g["flagged"]]
        for snap in HEADLINE_SNAPSHOTS:
            s = clean[clean["snapshot"] == snap]
            err = {m: (x["actual"] - x["pred"]).abs().mean() * BPS for m, x in s.groupby("method")}
            row[f"model_mae_{snap}"] = round(err.get("model", np.nan), 1)
            row[f"gain_vs_prev_close_{snap}"] = round(err.get("prev_close_adj", np.nan) - err.get("model", np.nan), 1)
        rows.append(row)
    return pd.DataFrame(rows).sort_values(["group", "stock"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    preds = pd.read_csv(args.folder / "predictions.csv")
    gm = group_metrics(preds)
    st = stock_table(preds)
    gm.to_csv(args.folder / "by_group.csv", index=False)
    st.to_csv(args.folder / "by_stock.csv", index=False)
    head = gm[gm["snapshot"].isin(HEADLINE_SNAPSHOTS) & gm["method"].isin(["model", "index_only", "prev_close_adj"])]
    lines = ["# Universe comparison (clean days)", "", markdown_table(head.round(3), 3), "",
             f"Thin names (median 60-day traded value < A${THIN_TRADED_VALUE_AUD / 1e6:.0f}m): "
             f"{', '.join(st.loc[st['thin'], 'stock']) or 'none'}",
             "Most open-price flags: " + ", ".join(f"{r.stock} {r.open_flag_pct}%" for r in
                                                  st.nlargest(5, "open_flag_pct").itertuples()),
             "Least model gain at 09:59 (bps): " + ", ".join(f"{r['stock']} {r['gain_vs_prev_close_09:59']}"
                                                            for _, r in st.nsmallest(5, "gain_vs_prev_close_09:59").iterrows()),
             "", markdown_table(st, 1)]
    (args.folder / "universe.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:8]))


if __name__ == "__main__":
    main()
