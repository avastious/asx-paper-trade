"""Hourly perp funding (Hyperliquid-style, simplified: no interest-rate component).

Every FUNDING_SAMPLE_SECONDS the premium (mark - oracle) / oracle of each stock is
sampled. On each UTC hour the rate for the hour just ended is
    rate = clamp(mean(premium) / FUNDING_PREMIUM_DIVISOR, -FUNDING_CAP_PER_HOUR, +FUNDING_CAP_PER_HOUR)
and each position pays q * oracle * rate (longs pay shorts when the rate is positive).
Payments are rounded to integer cash units; the rounding residue goes to the insurance
fund, so funding moves no money in or out of the system. It runs in every session
state; overnight and at weekends the oracle is the model fair price. An hour with no
samples (oracle stale all hour) has rate 0.
"""
import pandas as pd

from config.perps import FUNDING_CAP_PER_HOUR, FUNDING_PREMIUM_DIVISOR, FUNDING_SAMPLE_SECONDS
from session.state import to_utc


def premium(mark: float, oracle: float) -> float:
    return (mark - oracle) / oracle


def funding_rate(premiums, divisor: float = FUNDING_PREMIUM_DIVISOR, cap: float = FUNDING_CAP_PER_HOUR) -> float:
    premiums = list(premiums)
    if not premiums:
        return 0.0
    r = sum(premiums) / len(premiums) / divisor
    return max(-cap, min(cap, r))


def funding_payments(positions: dict[str, int], oracle: float, rate: float) -> tuple[dict[str, int], int]:
    """Units each account pays (negative: receives), and the residue the insurance fund
    pays so that the total is exactly zero (payments + residue == 0)."""
    pays = {a: round(q * oracle * rate * 1000) for a, q in positions.items() if q}
    return pays, -sum(pays.values())


class FundingClock:
    def __init__(self, sample_seconds: float = FUNDING_SAMPLE_SECONDS):
        self.sample_every = pd.Timedelta(seconds=sample_seconds)
        self.hour: pd.Timestamp | None = None
        self.samples: dict[str, list[float]] = {}
        self.last_sample: dict[str, pd.Timestamp] = {}

    def start(self, now) -> None:
        if self.hour is None:
            self.hour = to_utc(now).floor("h")

    def sample(self, ticker: str, now, prem: float) -> None:
        now = to_utc(now)
        last = self.last_sample.get(ticker)
        if last is None or now - last >= self.sample_every:
            self.samples.setdefault(ticker, []).append(float(prem))
            self.last_sample[ticker] = now

    def due(self, now) -> pd.Timestamp | None:
        """The hour boundary to settle at, if one has passed since the last settlement."""
        self.start(now)
        h = to_utc(now).floor("h")
        return h if h > self.hour else None

    def settle(self, hour: pd.Timestamp) -> dict[str, dict]:
        out = {tk: {"rate": funding_rate(v), "premium_mean": sum(v) / len(v), "samples": len(v)}
               for tk, v in self.samples.items() if v}
        self.samples = {}
        self.hour = to_utc(hour)
        return out
