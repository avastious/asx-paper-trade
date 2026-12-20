"""Morning charts from the fair-price history store: `uv run python -m oracle.chart [--store data/replay]`.

For each target session (morning) and ticker: the overnight fair price line and its
80% band, from the previous official close to the open, against the anchor close
(dividend-adjusted) and the real opening price (Yahoo daily open, approximate).
Writes one PNG per morning (small multiples, one panel per ticker) and an
index.html with the per-ticker scores at the 08:01 and 09:59 marks.
"""
import argparse
import json
import math
from datetime import date
from html import escape
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from ingest.yahoo import DATA_DIR  # noqa: E402
from session.state import SYDNEY, session_times  # noqa: E402

REPLAY_DIR = DATA_DIR / "replay"
OUT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output" / "phase1_charts"
MODEL_SOURCES = {"model", "hold_auction", "hold_awaiting_open_print"}
BPS = 1e4

# Default validated palette (dataviz skill, light surface): slots 1 and 2, step-100 tint, secondary ink.
FAIR = "#257de0"
BAND = "#cce3fd"
OPEN = "#f47230"
ANCHOR = "#666666"
TEXT = "#191919"
TEXT_2 = "#666666"


def load_history(store: Path, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    """All history records under <store>/history (Sydney-dated JSONL files), sorted by time."""
    files = sorted(Path(store, "history").glob("*.jsonl"))
    if start or end:
        files = [f for f in files if (start is None or date.fromisoformat(f.stem) >= start)
                 and (end is None or date.fromisoformat(f.stem) <= end)]
    recs = [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
    h = pd.DataFrame(recs)
    if h.empty:
        return h
    h["now"] = pd.to_datetime(h["now"], utc=True)
    h["target_session"] = pd.to_datetime(h["target_session"]).dt.date
    h["target_session"] = h["target_session"].where(h["target_session"].notna(), None)
    return h.sort_values("now", kind="stable").reset_index(drop=True)


def _overnight(history: pd.DataFrame) -> pd.DataFrame:
    h = history[history["oracle_source"].isin(MODEL_SOURCES) & history["target_session"].notna()]
    return h[h["fair_price"].notna()]


def morning_table(history: pd.DataFrame, opens) -> pd.DataFrame:
    """One row per (target session, ticker) with the real open and the 08:00 / 09:59 mark scores."""
    h = _overnight(history)
    rows = []
    for (target, tk), g in h.groupby(["target_session", "ticker"], sort=True):
        open_ = opens.get((tk, target))
        row = {"target_session": target, "ticker": tk, "open": open_,
               "anchor_close": g["anchor_close"].iloc[-1], "anchor_close_adj": g["anchor_close_adj"].iloc[-1],
               "n_points": len(g)}
        for label, key in (("08:00", "0800"), ("09:59", "0959")):
            m = g[g["mark"] == label]
            fair = lo = hi = np.nan
            if len(m):
                fair, lo, hi = m.iloc[-1][["fair_price", "band_lo", "band_hi"]].astype(float)
            row[f"fair_{key}"], row[f"lo_{key}"], row[f"hi_{key}"] = fair, lo, hi
            ok = open_ is not None and np.isfinite(fair)
            row[f"err_bps_{key}"] = BPS * math.log(open_ / fair) if ok else np.nan
            row[f"inside_{key}"] = bool(lo <= open_ <= hi) if ok else None
        adj = row["anchor_close_adj"]
        row["prev_close_err_bps"] = BPS * math.log(open_ / adj) if open_ is not None and adj else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def plot_morning(history: pd.DataFrame, target: date, opens, path: Path) -> None:
    h = _overnight(history)
    h = h[h["target_session"] == target]
    tickers = list(dict.fromkeys(h["ticker"]))
    ncols = 4
    nrows = math.ceil(len(tickers) / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(4.2 * ncols, 2.9 * nrows), squeeze=False)
    replay = bool(h["replay"].any()) if "replay" in h else False
    for ax, tk in zip(axes.flat, tickers):
        g = h[h["ticker"] == tk]
        t = g["now"].dt.tz_convert(SYDNEY)
        ax.fill_between(t, g["band_lo"], g["band_hi"], color=BAND, linewidth=0, step="post")
        ax.plot(t, g["fair_price"], color=FAIR, linewidth=1.6, drawstyle="steps-post")
        adj = float(g["anchor_close_adj"].iloc[-1])
        ax.axhline(adj, color=ANCHOR, linewidth=1, linestyle=(0, (4, 3)))
        marks = g[g["mark"].notna()]
        ax.plot(marks["now"].dt.tz_convert(SYDNEY), marks["fair_price"], "o", color=FAIR, markersize=4,
                markeredgecolor="white", markeredgewidth=1)
        open_ = opens.get((tk, target))
        title = tk.replace(".AX", "")
        if open_ is not None:
            t_open = session_times(target, tk).continuous_start.tz_convert(SYDNEY)
            ax.plot([t_open], [open_], "D", color=OPEN, markersize=8, markeredgecolor="white", markeredgewidth=1.5,
                    zorder=5)
            last = g[g["mark"] == "09:59"]
            if len(last):
                r = last.iloc[-1]
                err = BPS * math.log(open_ / r["fair_price"])
                inside = "in band" if r["band_lo"] <= open_ <= r["band_hi"] else "outside band"
                title += f"   open vs 09:59: {err:+.0f} bps, {inside}"
        ax.set_title(title, fontsize=9, color=TEXT, loc="left")
        span_h = (g["now"].max() - g["now"].min()).total_seconds() / 3600
        step = 6 if span_h <= 30 else 24
        ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, step), tz=SYDNEY))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %H:%M" if step == 24 else "%H:%M", tz=SYDNEY))
        ax.tick_params(labelsize=7, colors=TEXT_2)
        ax.grid(axis="y", color="#e6e6e6", linewidth=0.6)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color("#bbbbbb")
    for ax in list(axes.flat)[len(tickers):]:
        ax.set_visible(False)
    handles = [
        plt.Line2D([], [], color=FAIR, linewidth=1.6, label="fair price (dots: live marks 22:01, 07:01, 08:01, 09:50, 09:59)"),
        plt.Rectangle((0, 0), 1, 1, color=BAND, label="80% band (calibrated)"),
        plt.Line2D([], [], color=ANCHOR, linewidth=1, linestyle=(0, (4, 3)), label="previous official close (div-adjusted)"),
        plt.Line2D([], [], color=OPEN, marker="D", linestyle="none", markersize=7, label="real open (Yahoo, approximate)"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=4, frameon=False, fontsize=8)
    source = "replayed from the data/ cache through the live path" if replay else "live service history"
    fig.suptitle(f"Overnight fair price vs real ASX open, {target:%a %d %b %Y} (Sydney time; {source})",
                 fontsize=11, color=TEXT, x=0.01, ha="left")
    fig.tight_layout(rect=(0, 0.04, 1, 0.97))
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=110)
    plt.close(fig)


def _fmt(v, nd=2):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "-"
    if isinstance(v, (bool, np.bool_)):
        return "yes" if v else "no"
    return f"{v:,.{nd}f}" if isinstance(v, (float, np.floating)) else escape(str(v))


def _summary(table: pd.DataFrame) -> pd.DataFrame:
    t = table[table["ticker"] != "^AXJO"].dropna(subset=["open"])
    out = {}
    for key, name in (("0800", "08:01 mark"), ("0959", "09:59 mark")):
        e = t[f"err_bps_{key}"].dropna()
        out[name] = {"n": len(e), "MAE bps": e.abs().mean(), "80% band coverage": t[f"inside_{key}"].dropna().mean()}
    e = t["prev_close_err_bps"].dropna()
    out["previous close (adj)"] = {"n": len(e), "MAE bps": e.abs().mean(), "80% band coverage": np.nan}
    return pd.DataFrame(out).T


def write_index(table: pd.DataFrame, pngs: list[Path], out_dir: Path) -> Path:
    summ = _summary(table)
    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>ASX overnight fair price: morning charts</title>",
        "<style>body{font-family:system-ui,sans-serif;color:#191919;margin:24px;max-width:1500px}"
        "table{border-collapse:collapse;font-size:13px;margin:8px 0 24px}td,th{padding:3px 10px;"
        "border-bottom:1px solid #e6e6e6;text-align:right}th{color:#666}td:first-child,th:first-child{text-align:left}"
        "img{max-width:100%;border:1px solid #e6e6e6}p{color:#444}</style></head><body>",
        "<h1>Overnight fair price vs real ASX open</h1>",
        "<p>Phase 1 morning charts. The fair price is the live path's output; the real open is Yahoo's daily open "
        "(approximate, not guaranteed to be the auction price). Stocks only in the summary (the index is excluded: "
        "Yahoo's ^AXJO open is close to the previous close by construction).</p>",
        "<table><tr><th></th><th>n</th><th>MAE bps</th><th>80% band coverage</th></tr>",
    ]
    for name, r in summ.iterrows():
        parts.append(f"<tr><td>{escape(name)}</td><td>{int(r['n'])}</td><td>{_fmt(r['MAE bps'], 1)}</td>"
                     f"<td>{_fmt(r['80% band coverage'] * 100, 0) + '%' if np.isfinite(r['80% band coverage']) else '-'}</td></tr>")
    parts.append("</table>")
    cols = ["ticker", "anchor_close_adj", "fair_0800", "fair_0959", "lo_0959", "hi_0959", "open", "err_bps_0959",
            "inside_0959", "prev_close_err_bps"]
    heads = ["ticker", "prev close (adj)", "fair 08:01", "fair 09:59", "band lo", "band hi", "real open",
             "error bps (09:59)", "open in band", "prev-close error bps"]
    for png in pngs:
        target = date.fromisoformat(png.stem.split("_")[1])
        parts.append(f"<h2>{target:%A %d %B %Y}</h2><img src='{png.name}' alt='morning chart {target}'>")
        parts.append("<table><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr>")
        for _, r in table[table["target_session"] == target].iterrows():
            parts.append("<tr>" + "".join(f"<td>{_fmt(r[c], 0 if 'bps' in c else 2)}</td>" for c in cols) + "</tr>")
        parts.append("</table>")
    parts.append("</body></html>")
    path = out_dir / "index.html"
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


def build_charts(store: Path, out_dir: Path, opens, start: date | None = None, end: date | None = None) -> list[Path]:
    history = load_history(store)
    if history.empty:
        return []
    table = morning_table(history, opens)
    targets = sorted(t for t in table["target_session"].unique()
                     if (start is None or t >= start) and (end is None or t <= end))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pngs = []
    for target in targets:
        night = history[history["target_session"] == target]
        if not {"22:00", "09:59"} <= set(night["mark"].dropna()):
            continue  # the night is incomplete in the store
        path = out_dir / f"morning_{target.isoformat()}.png"
        plot_morning(history, target, opens, path)
        pngs.append(path)
    table.to_csv(out_dir / "morning_scores.csv", index=False)
    charted = [date.fromisoformat(p.stem.split("_")[1]) for p in pngs]
    write_index(table[table["target_session"].isin(charted)], pngs, out_dir)
    return pngs


def opens_from_cache() -> dict:
    from oracle.marketdata import MarketData

    data = MarketData.from_cache()
    return {(tk, d): float(o) for tk, bars in data.daily.items() for d, o in bars["open"].items() if o > 0}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=REPLAY_DIR, help="history store (data/replay or data/live)")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=None)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    pngs = build_charts(args.store, args.out, opens_from_cache(), args.start, args.end)
    print(f"{len(pngs)} morning charts -> {args.out / 'index.html'}")


if __name__ == "__main__":
    main()
