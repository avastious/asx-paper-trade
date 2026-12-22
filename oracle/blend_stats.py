"""Per-minute fair-price moves at the live marks, with and without the model blend.

`uv run python -m oracle.blend_stats` reads the models a cache replay saved in
data/replay/models and the cached hourly bars (no network, no refit), and for every
target session, ticker and model handover (the marks 22:01, 07:01, 08:01 and 09:50;
09:59 has no successor) evaluates log(F) minute by minute from the mark to 16
minutes after it (09:50: up to 09:59), under the unblended Phase 1 rule (model of
the next mark alone) and under the blend. It prints the median, 90th percentile and
maximum of the largest one-minute move per stock-mark, in bps. The minute before
a mark is left out on purpose: it is where the hourly bar closing on the hour
becomes visible, a driver move that the blend does not (and should not) smooth.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from config.universe import US_LISTINGS
from fairvalue.live import ModelSet, blended_prediction, extras_in, live_features, model_label_at, model_weights_at
from ingest.yahoo import DATA_DIR
from oracle.marketdata import MarketData
from session.state import live_mark_instants, session_times

MIN = pd.Timedelta(minutes=1)


def mark_moves(models_dir: Path, data: MarketData) -> pd.DataFrame:
    rows = []
    for path in sorted(models_dir.glob("models_*.json")):
        ms = ModelSet.from_dict(json.loads(path.read_text(encoding="utf-8")))
        marks = live_mark_instants(ms.target_session, ms.prev_session)
        for tk, models in ms.models.items():
            anchor = session_times(ms.prev_session, tk).anchor
            labels = list(marks)
            for label, nxt in zip(labels, labels[1:]):
                mark = marks[label]
                if mark >= max(b["close_time"].max() for b in data.hourly.values()):
                    continue
                ts = [mark + k * MIN for k in range(0, 17) if mark + k * MIN <= marks[nxt]]
                feats = [live_features(data.hourly, anchor, t, US_LISTINGS.get(tk),
                                       extra=extras_in(tk, data.hourly))[0] for t in ts]
                if any(not np.isfinite(v) for f in feats for v in f.values()):
                    continue
                old = [models[model_label_at(t, marks)].predict(f) for t, f in zip(ts, feats)]
                new = [blended_prediction(models, model_weights_at(t, marks), f) for t, f in zip(ts, feats)]
                rows.append({"target": ms.target_session, "ticker": tk, "mark": label,
                             "unblended_bps": float(np.max(np.abs(np.diff(old)))) * 1e4,
                             "blended_bps": float(np.max(np.abs(np.diff(new)))) * 1e4})
    return pd.DataFrame(rows)


def summary(df: pd.DataFrame) -> pd.DataFrame:
    def stats(s):
        return pd.Series({"median": s.median(), "p90": s.quantile(0.9), "max": s.max()})

    parts = {"all marks": df}
    parts.update({f"{m} mark": g for m, g in df.groupby("mark", sort=False)})
    out = {}
    for name, g in parts.items():
        out[(name, "unblended")] = stats(g["unblended_bps"])
        out[(name, "blended")] = stats(g["blended_bps"])
    return pd.DataFrame(out).T.round(2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", type=Path, default=DATA_DIR / "replay" / "models")
    args = parser.parse_args()
    df = mark_moves(args.models, MarketData.from_cache())
    print(f"{len(df)} stock-marks, {df['target'].nunique()} target sessions")
    print("largest one-minute move from the mark to mark + 16 min, bps")
    print(summary(df).to_string())


if __name__ == "__main__":
    main()
