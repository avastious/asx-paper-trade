"""Live fair-price model: refit for one target session, and evaluation at any instant.

Model. For target session D, one ridge regression per ticker and Phase 0 snapshot
(22:00, 07:00, 08:00, 09:50, 09:59), fitted exactly as in Phase 0: the last 250
usable stock-days strictly before D, features standardised in-window, alpha by
walk-forward CV inside the window (Phase 1 grid by default, config/live.py).

Which model at instant t. The live marks are 22:01 (prev evening), 07:01, 08:01,
09:50 and 09:59 (config LIVE_MARKS). At t the engine uses the model of the first
mark at or after t, so 16:11-22:01 uses the 22:00 model, 22:01-07:01 the 07:00
model, and so on; after 09:59 the 09:59 model. At each mark the live value is the
Phase 0 snapshot prediction (bars visible strictly before the mark = bars closed
at or before the snapshot), which the replay test checks.

Blend (user decision 3). So the price does not step when the model switches, the
outgoing model hands over to the incoming one linearly over MODEL_BLEND_MINUTES
(15) after each mark, or over the whole gap when the next mark is closer (09:50 to
09:59). r_hat(t) = (1 - w) * r_out(x_t) + w * r_in(x_t): both models are applied
to the same drivers x_t visible strictly before t, so the blend adds no look-ahead.
At a mark instant w = 0, so the value there is still the Phase 0 prediction.

Band. For each ticker and snapshot, 80% offsets are calibrated exactly as in
Phase 0 (fairvalue/bands.py): split-conformal quantiles of that model's own
out-of-sample residuals over the last 250 trading days before D, per stock with
a group fallback. Over the night the offsets are interpolated in time: zero at
the anchor (the fair price is the official close then), growing with the square
root of time to the 22:00-mark values (diffusion), linear between marks, and held
after the last mark. At every mark the band is therefore the calibrated 80% band
for the open at that snapshot.
"""
from dataclasses import asdict, dataclass, field
from datetime import date

import numpy as np
import pandas as pd

from backtest.dataset import build_stock_frame, feature_columns
from config.live import INDEX_OPEN_FROM_MEMBERS, LIVE_TRAIN_MIN_DAYS, LIVE_TRAIN_WINDOW_DAYS, MODEL_BLEND_MINUTES, XYZ_STALE_AFTER_MINUTES
from config.universe import (
    ASX_INDEX, AUDUSD, BAND_GROUPS, BAND_LOOKBACK_DAYS, BAND_MIN_GROUP, BAND_MIN_STOCK, BAND_QUANTILES,
    COMMON_DRIVERS, RIDGE_CV_SPLITS, SNAPSHOTS, US_LISTINGS, us_extras,
)
from fairvalue.bands import calibrate_bands
from fairvalue.features import in_aud_terms
from fairvalue.index import index_weights, synthetic_index_daily
from fairvalue.model import ridge_cv_fitter, ridge_path, rolling_predictions, select_alpha_walk_forward
from ingest.hyperliquid import XYZ_DRIVERS
from session.calendar import build_calendar
from session.state import prev_trading_day, to_utc, trading_days

FEATURE_PREFIX = "ret_"


# --- pure helpers -----------------------------------------------------------------

def level_before(bars: pd.DataFrame, instants) -> np.ndarray:
    """Close of the last bar whose close_time is STRICTLY before each instant (NaN if none).

    The live rule: at `now`, only bars that have already closed count.
    """
    inst = pd.DatetimeIndex(np.atleast_1d(pd.DatetimeIndex(pd.Index(np.atleast_1d(instants))))).as_unit("ns")
    close_times = pd.DatetimeIndex(bars["close_time"]).as_unit("ns")
    pos = close_times.searchsorted(inst, side="left") - 1
    closes = bars["close"].to_numpy(dtype=float)
    return np.where(pos >= 0, closes[np.clip(pos, 0, None)], np.nan)


def level_at_or_before(bars: pd.DataFrame, instant) -> float:
    """Close of the last bar closed at or before `instant` (the Phase 0 anchor rule; the anchor is in the past)."""
    close_times = pd.DatetimeIndex(bars["close_time"]).as_unit("ns")
    pos = close_times.searchsorted(pd.DatetimeIndex([instant]).as_unit("ns"), side="right")[0] - 1
    return float(bars["close"].iloc[pos]) if pos >= 0 else np.nan


def last_close_time_before(bars: pd.DataFrame, instant) -> pd.Timestamp | None:
    close_times = pd.DatetimeIndex(bars["close_time"]).as_unit("ns")
    pos = close_times.searchsorted(pd.DatetimeIndex([instant]).as_unit("ns"), side="left")[0] - 1
    return close_times[pos].tz_convert("UTC") if pos >= 0 else None


def model_label_at(now, marks: dict[str, pd.Timestamp]) -> str:
    """Snapshot model used at `now`: the first mark at or after `now`, else the last one."""
    now = to_utc(now)
    for label, mark in marks.items():
        if now <= mark:
            return label
    return list(marks)[-1]


def model_weights_at(now, marks: dict[str, pd.Timestamp],
                     blend_minutes: float = MODEL_BLEND_MINUTES) -> dict[str, float]:
    """Weights of the snapshot models at `now` (see Blend in the module docstring).

    The incoming model is the one of the first mark at or after `now`. Within the
    blend window after the previous mark, the previous mark's model keeps weight
    1 - w; at the mark instant itself w = 0.
    """
    now = to_utc(now)
    labels = list(marks)
    incoming = model_label_at(now, marks)
    i = labels.index(incoming)
    if i == 0 or now > marks[incoming]:
        return {incoming: 1.0}
    outgoing = labels[i - 1]
    start = marks[outgoing]
    length = min(pd.Timedelta(minutes=blend_minutes), marks[incoming] - start)
    w = (now - start) / length
    if w >= 1.0:
        return {incoming: 1.0}
    return {outgoing: float(1.0 - w), incoming: float(w)}


def blended_prediction(models: dict, weights: dict[str, float], feats: dict[str, float]) -> float:
    """Weighted log-return prediction of the snapshot models in `weights`."""
    return float(sum(w * models[label].predict(feats) for label, w in weights.items()))


def band_offsets_at(now, anchor, marks: dict[str, pd.Timestamp], offsets: dict[str, tuple[float, float]]):
    """(lo, hi) log-return band offsets at `now`, interpolated in time (see module docstring)."""
    now, anchor = to_utc(now), to_utc(anchor)
    labels = list(marks)
    first = marks[labels[0]]
    if now <= anchor:
        return (0.0, 0.0)
    if now <= first:
        frac = np.sqrt((now - anchor) / (first - anchor))
        lo, hi = offsets[labels[0]]
        return (float(lo * frac), float(hi * frac))
    for a, b in zip(labels, labels[1:]):
        if now <= marks[b]:
            w = (now - marks[a]) / (marks[b] - marks[a])
            (lo_a, hi_a), (lo_b, hi_b) = offsets[a], offsets[b]
            return (float(lo_a + w * (lo_b - lo_a)), float(hi_a + w * (hi_b - hi_a)))
    return tuple(float(v) for v in offsets[labels[-1]])


def xyz_level_before(bars: pd.DataFrame | None, live: pd.DataFrame | None, at) -> tuple[float, pd.Timestamp | None]:
    """Latest xyz price strictly before `at`: the later of the last closed hourly bar and the last
    live mid sample (the mid on a tie). (nan, None) if neither."""
    best, when = np.nan, None
    for src in (bars, live):
        if src is None or not len(src):
            continue
        t = last_close_time_before(src, at)
        if t is not None and (when is None or t >= when):
            best, when = float(level_before(src, at)[0]), t
    return best, when


def extras_in(ticker: str, hourly: dict) -> list[str]:
    """The ticker's extra US drivers (config.universe.us_extras) that `hourly` holds; without
    them (Phase 0 data) the model is the original one."""
    return [d for d in us_extras(ticker) if d in hourly]


def live_features(hourly: dict[str, pd.DataFrame], anchor, at, us_listing: str | None,
                  xyz: dict[str, pd.DataFrame] | None = None, xyz_live: dict[str, pd.DataFrame] | None = None,
                  xyz_stale_minutes: float = XYZ_STALE_AFTER_MINUTES, extra=()):
    """Driver log returns from the anchor (bars closed at or before it) to `at` (bars closed
    strictly before it), in the Phase 0 feature order; plus each driver's as-of close time.

    With `xyz` (Hyperliquid perp hourly bars, plus optional live mid samples), each Yahoo driver
    in XYZ_DRIVERS takes its xyz perp's return instead: anchor level from the hourly bar closed
    at or before the anchor (the backtest rule), current level from the latest bar or mid before
    `at`. If either is missing, or the current one is older than `xyz_stale_minutes`, the
    driver keeps its Yahoo return. as-of entries name the source used (e.g. "xyz:SP500").
    """
    feats, asof = {}, {}
    at_utc = to_utc(at)
    for name in COMMON_DRIVERS:
        coin = XYZ_DRIVERS.get(name)
        if xyz and coin in xyz:
            x_anchor = level_at_or_before(xyz[coin], anchor) if len(xyz[coin]) else np.nan
            x_now, x_when = xyz_level_before(xyz[coin], (xyz_live or {}).get(coin), at)
            fresh = x_when is not None and at_utc - x_when <= pd.Timedelta(minutes=xyz_stale_minutes)
            if fresh and np.isfinite(x_anchor) and np.isfinite(x_now) and x_anchor > 0 and x_now > 0:
                feats[f"{FEATURE_PREFIX}{name}"] = float(np.log(x_now / x_anchor))
                asof[coin] = x_when
                continue
        bars = hourly[name]
        feats[f"{FEATURE_PREFIX}{name}"] = float(np.log(level_before(bars, at)[0] / level_at_or_before(bars, anchor)))
        asof[name] = last_close_time_before(bars, at)
    for listing in ([us_listing] if us_listing else []) + list(extra):
        bars = hourly[listing]
        usd = float(np.log(level_before(bars, at)[0] / level_at_or_before(bars, anchor)))
        feats[f"{FEATURE_PREFIX}{listing}_aud"] = float(in_aud_terms(usd, feats[f"{FEATURE_PREFIX}{AUDUSD}"]))
        asof[listing] = last_close_time_before(bars, at)
    return feats, asof


# --- fitted models -------------------------------------------------------------------

@dataclass
class SnapshotModel:
    label: str
    features: list[str]
    coef: list[float]        # on raw (unstandardised) features
    intercept: float         # on raw features
    alpha: float
    n_train: int
    band_lo: float           # calibrated 80% offsets (log return)
    band_hi: float
    band_source: str
    n_calib: int

    def predict(self, feats: dict[str, float]) -> float:
        x = np.array([feats[f] for f in self.features], dtype=float)
        return float(self.intercept + x @ np.asarray(self.coef, dtype=float))


@dataclass
class ModelSet:
    target_session: date
    prev_session: date
    last_data_day: date
    alphas: tuple
    models: dict[str, dict[str, SnapshotModel]] = field(default_factory=dict)  # ticker -> label -> model

    def to_dict(self) -> dict:
        return {
            "target_session": self.target_session.isoformat(),
            "prev_session": self.prev_session.isoformat(),
            "last_data_day": self.last_data_day.isoformat(),
            "alphas": list(self.alphas),
            "models": {tk: {lb: asdict(m) for lb, m in by.items()} for tk, by in self.models.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ModelSet":
        return cls(
            target_session=date.fromisoformat(d["target_session"]),
            prev_session=date.fromisoformat(d["prev_session"]),
            last_data_day=date.fromisoformat(d["last_data_day"]),
            alphas=tuple(d["alphas"]),
            models={tk: {lb: SnapshotModel(**m) for lb, m in by.items()} for tk, by in d["models"].items()},
        )


def _final_fit(X: np.ndarray, y: np.ndarray, usable: np.ndarray, alphas, cv_splits: int, window: int,
               min_window: int):
    train = np.flatnonzero(usable)[-window:]
    if len(train) < min_window:
        return None
    Xt, yt = X[train], y[train]
    alpha = select_alpha_walk_forward(Xt, yt, np.asarray(alphas, dtype=float), cv_splits)
    coefs, intercept, mean, std = ridge_path(Xt, yt, np.array([alpha]))
    beta = coefs[:, 0] / std
    raw_intercept = float(intercept - mean @ beta)
    resid = yt - (raw_intercept + Xt @ beta)
    lo_q, hi_q = np.quantile(resid, BAND_QUANTILES)
    return alpha, beta, raw_intercept, len(train), float(lo_q), float(hi_q)


def refit(
    daily: dict[str, pd.DataFrame],
    hourly: dict[str, pd.DataFrame],
    target: date,
    tickers: list[str],
    alphas,
    window: int = LIVE_TRAIN_WINDOW_DAYS,
    min_window: int = LIVE_TRAIN_MIN_DAYS,
    cv_splits: int = RIDGE_CV_SPLITS,
    oos_cache: dict | None = None,
) -> ModelSet:
    """Fit every ticker's snapshot models for target session `target`.

    `daily` and `hourly` must already be truncated to what is known at fit time
    (MarketData.view); only stock-days strictly before `target` are used.
    `oos_cache` memoises out-of-sample predictions by (ticker, label, day): a
    prediction for day d uses only data before d, so it never changes.
    """
    prev = prev_trading_day(target)
    if INDEX_OPEN_FROM_MEMBERS and ASX_INDEX in tickers and ASX_INDEX in daily:
        # Yahoo's ^AXJO open is the previous close: rebuild it from the members' opens (fairvalue/index.py)
        weights = index_weights([t for t in tickers if t != ASX_INDEX])
        if weights:
            daily = {**daily, ASX_INDEX: synthetic_index_daily(daily[ASX_INDEX], daily, weights)}
    first = min(df.index.min() for tk, df in daily.items() if tk in tickers and len(df))
    days = trading_days(first, prev)
    cal = build_calendar(days)
    # Band pool for D: residuals of the last BAND_LOOKBACK_DAYS trading days before D.
    lookback_start = days[max(0, len(days) - BAND_LOOKBACK_DAYS)]
    cache = {} if oos_cache is None else oos_cache
    fitter = ridge_cv_fitter(alphas, cv_splits)
    last_day = max(df.index.max() for tk, df in daily.items() if tk in tickers and len(df))
    out = ModelSet(target_session=target, prev_session=prev, last_data_day=last_day, alphas=tuple(alphas))

    for label in SNAPSHOTS:
        long_parts, finals = [], {}
        for tk in tickers:
            frame = build_stock_frame(daily[tk], cal, hourly, label, US_LISTINGS.get(tk), extras_in(tk, hourly))
            frame = frame[frame.index < target]
            feats = feature_columns(frame)
            X = frame[feats].to_numpy(dtype=float)
            y = frame["target"].to_numpy(dtype=float)
            usable = frame["usable"].to_numpy(dtype=bool)
            dates = list(frame.index)
            want = [i for i, d in enumerate(dates) if d >= lookback_start]
            missing = np.array([i for i in want if (tk, label, dates[i]) not in cache], dtype=int)
            if len(missing):
                p = rolling_predictions(X, y, usable, frame.index, fitter, window, rows=missing,
                                        min_window=min(window, min_window))
                for i in missing:
                    cache[(tk, label, dates[i])] = tuple(p.iloc[i][["pred", "lo", "hi"]].to_numpy(dtype=float))
            pred = np.full(len(dates), np.nan)
            lo = np.full(len(dates), np.nan)
            hi = np.full(len(dates), np.nan)
            for i in want:
                pred[i], lo[i], hi[i] = cache[(tk, label, dates[i])]
            part = pd.DataFrame({
                "session_date": dates, "stock": tk, "snapshot": label, "method": "model",
                "pred": pred, "lo": lo, "hi": hi, "actual": y, "flagged": frame["flagged"].to_numpy(dtype=bool),
            })
            fit = _final_fit(X, y, usable, alphas, cv_splits, window, min(window, min_window))
            if fit is None:
                continue
            finals[tk] = (feats, fit)
            part.loc[len(part)] = {"session_date": target, "stock": tk, "snapshot": label, "method": "model",
                                   "pred": 0.0, "lo": fit[4], "hi": fit[5], "actual": np.nan, "flagged": False}
            long_parts.append(part)
        if not long_parts:
            continue
        cal_df = calibrate_bands(pd.concat(long_parts, ignore_index=True), BAND_GROUPS,
                                 min_stock=BAND_MIN_STOCK, min_group=BAND_MIN_GROUP, lookback_days=BAND_LOOKBACK_DAYS)
        on_target = cal_df[cal_df["session_date"] == target].set_index("stock")
        for tk, (feats, (alpha, beta, icpt, n_train, _, _)) in finals.items():
            row = on_target.loc[tk]
            out.models.setdefault(tk, {})[label] = SnapshotModel(
                label=label, features=feats, coef=[float(b) for b in beta], intercept=icpt, alpha=float(alpha),
                n_train=int(n_train), band_lo=float(row["lo"]), band_hi=float(row["hi"]),
                band_source=str(row["band_source"]), n_calib=int(row["n_calib"]),
            )
    return out
