"""Perp mark price (Hyperliquid-style), per stock.

    p1 = oracle
    p2 = oracle + EMA_150s(book mid - oracle)
    p3 = median(best bid, best ask, last trade)
    raw mark = median(p1, p2, p3)
A missing component (no two-sided book yet, no EMA yet, no trades) counts as the oracle,
and p3 is the median of whichever of bid, ask and last trade exist.

Then the mark may move at most MARK_MAX_MOVE_BPS_PER_SECOND per second, and is kept
inside the price band around the oracle, oracle * exp(+-max(3 sigma, 25 bps)). The band
wins: after an oracle jump the mark goes at once to the edge of the new band, then
catches up at the capped speed.

Open handover: when the oracle source switches from the model (or a held model value)
to a real ASX price, the oracle switches at once and the mark slides linearly from its
last value to the (band-clamped) new mark over HANDOVER_SECONDS; the stock's
liquidations pause meanwhile. A stock that does not open (halted, or no open print yet)
never makes that switch, so it stays on the model.
"""
import math

import pandas as pd

from config.perps import (
    HANDOVER_SECONDS, HANDOVER_SECONDS_RANGE, MARK_EMA_SECONDS, MARK_MAX_MOVE_BPS_PER_SECOND, MODEL_ORACLE_SOURCES,
    REAL_ORACLE_SOURCES,
)
from session.state import to_utc


def median_available(values) -> float | None:
    v = sorted(float(x) for x in values if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def raw_mark(oracle: float, ema_diff: float | None, bid: float | None, ask: float | None,
             last: float | None) -> float:
    p2 = oracle + (ema_diff if ema_diff is not None else 0.0)
    p3 = median_available([bid, ask, last])
    return median_available([oracle, p2, oracle if p3 is None else p3])


def clamp_to_band(price: float, lo: float, hi: float) -> float:
    return min(max(price, lo), hi)


def rate_cap(prev: float, target: float, dt_seconds: float, max_bps_per_second: float) -> float:
    """Move from `prev` toward `target` by at most max_bps_per_second * dt (log terms)."""
    limit = max_bps_per_second * max(dt_seconds, 0.0) / 1e4
    step = math.log(target / prev)
    return prev * math.exp(max(-limit, min(limit, step)))


class MarkTracker:
    def __init__(self, ema_seconds: float = MARK_EMA_SECONDS,
                 max_move_bps_per_second: float = MARK_MAX_MOVE_BPS_PER_SECOND,
                 handover_seconds: float = HANDOVER_SECONDS):
        lo, hi = HANDOVER_SECONDS_RANGE
        if not lo <= handover_seconds <= hi:
            raise ValueError(f"handover_seconds must be within {lo} to {hi}")
        self.ema_seconds = float(ema_seconds)
        self.max_move = float(max_move_bps_per_second)
        self.handover_seconds = float(handover_seconds)
        self.ema_diff: float | None = None
        self.mark: float | None = None
        self.last_time: pd.Timestamp | None = None
        self.source: str | None = None
        self.handover: tuple[pd.Timestamp, float] | None = None   # (start, mark at the switch)

    def in_handover(self, now) -> bool:
        if self.handover is None:
            return False
        return (to_utc(now) - self.handover[0]).total_seconds() < self.handover_seconds

    def update(self, now, oracle: float, band_lo: float, band_hi: float, bid: float | None, ask: float | None,
               last: float | None, source: str | None) -> float:
        now = to_utc(now)
        dt = 0.0 if self.last_time is None else max((now - self.last_time).total_seconds(), 0.0)
        if bid is not None and ask is not None:
            diff = (bid + ask) / 2 - oracle
            if self.ema_diff is None:
                self.ema_diff = diff
            else:
                a = 1.0 - math.exp(-dt / self.ema_seconds)
                self.ema_diff += a * (diff - self.ema_diff)
        if (self.mark is not None and self.source in MODEL_ORACLE_SOURCES and source in REAL_ORACLE_SOURCES):
            self.handover = (now, self.mark)
        target = clamp_to_band(raw_mark(oracle, self.ema_diff, bid, ask, last), band_lo, band_hi)
        if self.handover is not None:
            start, frm = self.handover
            w = min(1.0, (now - start).total_seconds() / self.handover_seconds)
            mark = frm + w * (target - frm)
            if w >= 1.0:
                self.handover = None
        elif self.mark is None:
            mark = target
        else:
            mark = clamp_to_band(rate_cap(self.mark, target, dt, self.max_move), band_lo, band_hi)
        self.mark, self.last_time, self.source = mark, now, source
        return mark

    def state_dict(self) -> dict:
        return {"ema_diff": self.ema_diff, "mark": self.mark, "source": self.source,
                "last_time": None if self.last_time is None else self.last_time.isoformat(),
                "handover": None if self.handover is None else [self.handover[0].isoformat(), self.handover[1]]}

    def load(self, d: dict) -> None:
        self.ema_diff, self.mark, self.source = d["ema_diff"], d["mark"], d["source"]
        self.last_time = None if d["last_time"] is None else to_utc(pd.Timestamp(d["last_time"]))
        self.handover = None if d["handover"] is None else (to_utc(pd.Timestamp(d["handover"][0])), d["handover"][1])
