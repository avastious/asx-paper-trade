"""Metric tables, CSVs and charts for the Phase 0 backtest."""
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest.methods import METHODS  # noqa: E402
from backtest.metrics import BPS, evaluate  # noqa: E402
from config.universe import ASX_INDEX, LOW_CONFIDENCE_SNAPSHOTS, RIDGE_ALPHAS, SNAPSHOTS  # noqa: E402
from ingest.quality import flag_suspicious_opens  # noqa: E402

SUBSETS = {
    "all": lambda d: np.ones(len(d), dtype=bool),
    "normal": lambda d: ~(d["is_ex_div"] | d["is_monday"] | d["is_post_holiday"]),
    "ex_div": lambda d: d["is_ex_div"],
    "monday": lambda d: d["is_monday"],
    "post_holiday": lambda d: d["is_post_holiday"],
}
SNAP_ORDER = list(SNAPSHOTS)


def metrics_table(preds: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (snap, method), g in preds.groupby(["snapshot", "method"]):
        for subset, select in SUBSETS.items():
            s = g[np.asarray(select(g), dtype=bool)]
            row = {"snapshot": snap, "method": method, "subset": subset,
                   **evaluate(s["actual"], s["pred"], s["lo"], s["hi"])}
            if "lo_insample" in s:
                inside = (s["actual"] >= s["lo_insample"]) & (s["actual"] <= s["hi_insample"])
                row["coverage_80_insample"] = inside.mean() if len(s) else np.nan
            rows.append(row)
    out = pd.DataFrame(rows)
    out["confidence"] = ["low" if s in LOW_CONFIDENCE_SNAPSHOTS else "normal" for s in out["snapshot"]]
    out["snapshot"] = pd.Categorical(out["snapshot"], SNAP_ORDER, ordered=True)
    out["method"] = pd.Categorical(out["method"], METHODS, ordered=True)
    return out.sort_values(["subset", "snapshot", "method"]).reset_index(drop=True)


def paired_day_test(preds: pd.DataFrame, a: str, b: str) -> pd.DataFrame:
    """Mean of daily (cross-stock average) |err_a| - |err_b| in bps, with a t-stat over days.

    Averaging across stocks first respects that stocks on the same day share the same shock.
    """
    rows = []
    for snap, g in preds.groupby("snapshot"):
        abs_err = (g["actual"] - g["pred"]).abs() * BPS
        wide = abs_err.groupby([g["session_date"], g["stock"], g["method"]]).first().unstack("method")
        daily_diff = (wide[a] - wide[b]).groupby(level="session_date").mean()
        se = daily_diff.std(ddof=1) / np.sqrt(len(daily_diff))
        rows.append({"snapshot": snap, "compare": f"{a} - {b}", "mean_diff_bps": daily_diff.mean(),
                     "se_bps": se, "t_stat": daily_diff.mean() / se, "n_days": len(daily_diff)})
    out = pd.DataFrame(rows)
    out["snapshot"] = pd.Categorical(out["snapshot"], SNAP_ORDER, ordered=True)
    return out.sort_values("snapshot").reset_index(drop=True)


def headline(table: pd.DataFrame, subset: str) -> pd.DataFrame:
    t = table[table["subset"] == subset]
    wide = t.pivot(index="snapshot", columns="method", values=["mae_bps", "hit_rate", "coverage_80", "r2_vs_zero"])
    return wide.round(3)


def _fmt(table: pd.DataFrame, subset: str) -> str:
    cols = ["snapshot", "confidence", "method", "n", "mae_bps", "rmse_bps", "r2_vs_zero", "hit_rate",
            "n_hit_eval", "coverage_80", "coverage_80_insample"]
    t = table[table["subset"] == subset][[c for c in cols if c in table]]
    return markdown_table(t)


def alpha_distribution(preds: pd.DataFrame) -> pd.DataFrame:
    """Share of model predictions per chosen ridge alpha, by snapshot."""
    m = preds[preds["method"] == "model"]
    counts = pd.crosstab(m["snapshot"], m["alpha"].round(3), normalize="index")
    counts.columns = [f"a={c:g}" for c in counts.columns]
    return counts.reindex([s for s in SNAP_ORDER if s in counts.index]).round(3)


def band_diagnostics(preds: pd.DataFrame) -> pd.DataFrame:
    """Model coverage by band source (stock / group / insample) and snapshot."""
    m = preds[preds["method"] == "model"].copy()
    m["inside"] = (m["actual"] >= m["lo"]) & (m["actual"] <= m["hi"])
    m["width_bps"] = (m["hi"] - m["lo"]) * BPS
    out = m.groupby(["snapshot", "band_source"], observed=True).agg(
        n=("inside", "size"), coverage_80=("inside", "mean"), mean_width_bps=("width_bps", "mean")
    )
    return out.round(3).reset_index()


def coverage_by_stock(preds: pd.DataFrame) -> pd.DataFrame:
    m = preds[preds["method"] == "model"].copy()
    m["inside"] = (m["actual"] >= m["lo"]) & (m["actual"] <= m["hi"])
    m["inside_insample"] = (m["actual"] >= m["lo_insample"]) & (m["actual"] <= m["hi_insample"])
    return m.pivot_table(index="stock", columns="snapshot", values=["inside", "inside_insample"],
                         aggfunc="mean", observed=True).round(3)


def markdown_table(df: pd.DataFrame, digits: int = 3) -> str:
    """Minimal GitHub-markdown table (avoids a tabulate dependency)."""
    def cell(v):
        return f"{v:.{digits}f}" if isinstance(v, (float, np.floating)) else str(v)

    lines = ["| " + " | ".join(map(str, df.columns)) + " |", "|" + "---|" * len(df.columns)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join(lines)


def flag_summary(daily: dict) -> pd.DataFrame:
    rows = []
    for stock in [t for t in daily if t != ASX_INDEX] + [ASX_INDEX]:
        f = flag_suspicious_opens(daily[stock])
        rows.append({"stock": stock, "days": len(f), **f.drop(columns="flagged").sum().to_dict(),
                     "flagged": int(f["flagged"].sum())})
    return pd.DataFrame(rows)


def plot_mae_by_snapshot(table: pd.DataFrame, path: Path, title: str) -> None:
    t = table[table["subset"] == "all"]
    fig, ax = plt.subplots(figsize=(7, 4))
    for method in METHODS:
        m = t[t["method"] == method].sort_values("snapshot")
        ax.plot(m["snapshot"].astype(str), m["mae_bps"], marker="o", label=method)
    ax.set_xlabel("Snapshot (Sydney time)")
    ax.set_ylabel("MAE (bps)")
    ax.set_title(title)
    ax.grid(alpha=0.3)
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def plot_scatter(preds: pd.DataFrame, snapshot: str, path: Path) -> None:
    g = preds[preds["snapshot"] == snapshot]
    fig, axes = plt.subplots(1, 2, figsize=(9, 4.5), sharex=True, sharey=True)
    for ax, method in zip(axes, ["model", "index_only"]):
        m = g[g["method"] == method]
        ax.scatter(m["pred"] * BPS, m["actual"] * BPS, s=4, alpha=0.3)
        lim = np.nanpercentile(np.abs(m["actual"] * BPS), 99.5)
        ax.plot([-lim, lim], [-lim, lim], color="grey", lw=1)
        ax.set_xlim(-lim, lim)
        ax.set_ylim(-lim, lim)
        ax.set_title(f"{method} at {snapshot}")
        ax.set_xlabel("Predicted close-to-open (bps)")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("Actual close-to-open (bps)")
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def write_outputs(preds: pd.DataFrame, daily: dict, out_dir: Path, grid=RIDGE_ALPHAS) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    stocks = preds[preds["stock"] != ASX_INDEX]
    clean = stocks[~stocks["flagged"]]
    index_clean = preds[(preds["stock"] == ASX_INDEX) & ~preds["flagged"]]

    preds.to_csv(out_dir / "predictions.csv", index=False)
    tables = {
        "metrics_stocks_clean": metrics_table(clean),
        "metrics_stocks_incl_flagged": metrics_table(stocks),
        "metrics_axjo_clean": metrics_table(index_clean),
    }
    for name, t in tables.items():
        t.to_csv(out_dir / f"{name}.csv", index=False)
    tests = pd.concat([paired_day_test(clean, "model", b) for b in ["prev_close_adj", "index_only"]])
    tests.to_csv(out_dir / "paired_tests.csv", index=False)
    alphas = alpha_distribution(clean)
    alphas.to_csv(out_dir / "alpha_distribution.csv")
    bands = band_diagnostics(clean)
    bands.to_csv(out_dir / "band_diagnostics.csv", index=False)
    coverage_by_stock(clean).to_csv(out_dir / "coverage_by_stock.csv")
    flags = flag_summary(daily)
    flags.to_csv(out_dir / "data_quality_flags.csv", index=False)
    per_stock = (
        clean.assign(abs_err_bps=(clean["actual"] - clean["pred"]).abs() * BPS)
        .pivot_table(index=["stock", "snapshot"], columns="method", values="abs_err_bps", aggfunc="mean", observed=True)
        .round(1)
    )
    per_stock.to_csv(out_dir / "mae_by_stock.csv")

    plot_mae_by_snapshot(tables["metrics_stocks_clean"], out_dir / "mae_by_snapshot.png",
                         f"Open prediction MAE, {stocks['stock'].nunique()} ASX stocks (flagged days excluded)")
    plot_scatter(clean, "09:59", out_dir / "scatter_0959.png")
    plot_scatter(clean, "07:00", out_dir / "scatter_0700.png")

    sample = clean[clean["method"] == "model"]
    summary = [
        f"Evaluation dates: {sample['session_date'].min()} to {sample['session_date'].max()}",
        f"Stock-day-snapshot rows (clean, per method): {len(sample)}; "
        f"distinct days: {sample['session_date'].nunique()}",
        f"Rows per snapshot: {sample.groupby('snapshot').size().to_dict()}",
        f"Flagged stock-days in evaluation sample (excluded): "
        f"{int(stocks[stocks['method'] == 'model'].groupby('snapshot')['flagged'].sum().max())} per snapshot",
        "",
        "Flag counts over all downloaded days:",
        flags.to_string(index=False),
        "",
        "Paired day-level tests (negative mean_diff = model better):",
        tests.round(2).to_string(index=False),
        "",
        "Low-confidence snapshots: " + "; ".join(f"{k}: {v}" for k, v in LOW_CONFIDENCE_SNAPSHOTS.items()),
        "",
        f"Chosen ridge alpha (walk-forward CV, grid {[round(a, 3) for a in grid]}), share of predictions:",
        alphas.to_string(),
        "",
        "Model band coverage by band source:",
        bands.to_string(index=False),
    ]
    for subset in SUBSETS:
        summary += ["", f"## stocks clean, subset={subset}", _fmt(tables["metrics_stocks_clean"], subset)]
    summary += ["", "## stocks incl. flagged, subset=all", _fmt(tables["metrics_stocks_incl_flagged"], "all")]
    summary += ["", "## ^AXJO clean, subset=all", _fmt(tables["metrics_axjo_clean"], "all")]
    (out_dir / "summary.md").write_text("\n".join(summary), encoding="utf-8")
    print("\n".join(summary[:4]))
    print(f"Outputs written to {out_dir}")
