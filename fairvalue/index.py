"""The S&P/ASX 200 (^AXJO) open, rebuilt from its members.

Yahoo's daily ^AXJO "open" is the previous close on almost every day (the index value at
10:00:00 is computed before its stocks have opened), so it cannot be the index's open
target: a model fitted to it learns "no overnight move" and a band of a few bps.

Instead the index's close-to-open move on day D is the cap-weighted mean of its members'
close-to-open log returns (members with an open on D and a close on the index's previous
session; weights renormalised over them). Member dividends going ex on D are carried into
the index frame as dividend points, so the frame's target (add_close_to_open_targets) is the
dividend-adjusted move and its raw target the price-index move, as for a stock.

Weights are market caps from config/universe_asx200.py (a fixed snapshot, free source); the
members are whatever stocks are given (the live top 50 are ~76% of the index's cap; their
cap-weighted close-to-close return tracks ^AXJO with correlation 0.98 over two years).
"""
import numpy as np
import pandas as pd

from config.universe_asx200 import ASX200

MIN_WEIGHT = 0.5      # a day needs members with at least this share of the weight


def index_weights(tickers) -> dict[str, float]:
    """Cap weights (summing to 1) over the given tickers that are ASX 200 members."""
    cap = {f"{code}.AX": float(mcap) for code, _, _, mcap in ASX200}
    members = [t for t in tickers if t in cap]
    total = sum(cap[t] for t in members)
    return {t: cap[t] / total for t in members}


def _member_returns(bars: pd.DataFrame, days: pd.Index, prev_days: pd.Series) -> pd.DataFrame:
    """Per index day: raw and dividend-adjusted log(open / previous close) of one member, NaN if
    the member did not trade on the index's previous session or has no open."""
    b = bars.sort_index()
    prev_close = b["close"].shift(1)
    own_prev = pd.Series(b.index, index=b.index).shift(1)
    div = b["dividends"].fillna(0.0) if "dividends" in b else 0.0
    raw = np.log(b["open"] / prev_close)
    adj = np.log(b["open"] / (prev_close - div))
    out = pd.DataFrame({"raw": raw, "adj": adj, "own_prev": own_prev}).reindex(days)
    ok = out["own_prev"].to_numpy() == prev_days.reindex(days).to_numpy()
    out.loc[~ok, ["raw", "adj"]] = np.nan
    return out[["raw", "adj"]]


def synthetic_index_daily(index_daily: pd.DataFrame, members: dict[str, pd.DataFrame], weights: dict[str, float],
                          min_weight: float = MIN_WEIGHT) -> pd.DataFrame:
    """Copy of the index's daily frame with `open` and `dividends` rebuilt from its members.

    open_D      = close_prev * exp(sum w_i raw_i / sum w_i)
    dividends_D = close_prev * (1 - exp(sum w_i (raw_i - adj_i) / sum w_i))   (index points)
    over members with a usable return on D; NaN open where they hold < min_weight of the weight.
    """
    out = index_daily.sort_index().copy()
    days = out.index
    prev_days = pd.Series([None] + list(days[:-1]), index=days, dtype=object)
    raw_sum = pd.Series(0.0, index=days)
    adj_sum = pd.Series(0.0, index=days)
    w_sum = pd.Series(0.0, index=days)
    for tk, w in weights.items():
        if tk not in members or w <= 0:
            continue
        r = _member_returns(members[tk], days, prev_days)
        ok = np.isfinite(r["raw"]) & np.isfinite(r["adj"])
        raw_sum += np.where(ok, w * r["raw"], 0.0)
        adj_sum += np.where(ok, w * r["adj"], 0.0)
        w_sum += np.where(ok, w, 0.0)
    total = sum(w for t, w in weights.items() if t in members)
    good = (w_sum >= min_weight * total) & (w_sum > 0)
    raw = (raw_sum / w_sum.where(good)).to_numpy()
    adj = (adj_sum / w_sum.where(good)).to_numpy()
    prev_close = out["close"].shift(1).to_numpy(dtype=float)
    out["open"] = prev_close * np.exp(raw)
    out["dividends"] = np.where(np.isfinite(raw), prev_close * (1 - np.exp(raw - adj)), 0.0)
    out["splits"] = 0.0
    return out


def index_dividend_points(index_close: float, actions: dict[str, tuple[float, float]],
                          weights: dict[str, float]) -> float:
    """Index points the dividends going ex on a target day take off the index at its open.

    actions: member -> (dividend per share, member's previous close). Members with no entry
    count as no dividend; weights are renormalised over the members given in `weights`.
    """
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    drag = 0.0
    for tk, (div, close) in actions.items():
        if tk in weights and div and close and close > div:
            drag += weights[tk] / total * np.log((close - div) / close)
    return float(index_close * (1 - np.exp(drag)))
