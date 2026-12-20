"""Margin maths for the perps (pure functions). Stand-in for the Aureous model:
Hyperliquid's public margin model (config/perps.py).

    initial margin      = notional / leverage, leverage = min(setting, state max)
    maintenance margin  = notional * maintenance_rate(state),
                          maintenance_rate = MAINTENANCE_FRACTION / max_leverage(state)
    value               = cash + sum(q * mark)
An account (cross) or an isolated position is liquidated when value < maintenance.
"""
import pandas as pd

from session.policy import maintenance_rate, max_leverage
from session.state import to_utc


def effective_leverage(setting: int, state) -> int:
    """The leverage used for initial margin: the user's setting, capped by the state's max."""
    return max(1, min(int(setting), max_leverage(state)))


def initial_margin(notional: float, leverage: float) -> float:
    if leverage <= 0:
        raise ValueError("leverage must be positive")
    return abs(notional) / leverage


def maintenance_margin(notional: float, state) -> float:
    return abs(notional) * maintenance_rate(state)


def liquidation_price(q: float, cash: float, mmr: float) -> float | None:
    """Price at which a position of q shares backed by `cash` hits maintenance:
    cash + q * p = |q| * p * mmr  =>  p = -cash / (q - |q| * mmr).

    For a cross account, `cash` is the account's cash plus, for every other position,
    its value minus its maintenance margin at the current marks. None if there is no
    positive price at which the position is liquidated."""
    if q == 0:
        return None
    denom = q - abs(q) * mmr
    if denom == 0:
        return None
    p = -cash / denom
    return p if p > 0 else None


class LeverageRamp:
    """One stock's max leverage and maintenance rate over time (decision 1 after Phase 3).

    `target` is the max leverage for new risk and changes at once. The maintenance rate
    (MAINTENANCE_FRACTION / max leverage) follows it: a rise in leverage (a lower rate) is
    instant; a drop (a higher rate) moves linearly in the rate, from the rate in force at
    the change to the new one, over `seconds`. A further change during a ramp starts from
    the rate in force at that instant. Times are tz-aware UTC.
    """

    def __init__(self, seconds: float | None = None):
        from config.perps import LEVERAGE_DROP_PHASE_SECONDS

        self.seconds = float(LEVERAGE_DROP_PHASE_SECONDS if seconds is None else seconds)
        self.target: int | None = None
        self.rate: float | None = None          # rate in force at the last update
        self.ramp: tuple | None = None          # (start UTC, start rate, end rate)

    @property
    def ramping(self) -> bool:
        return self.ramp is not None

    def rate_at(self, now) -> float:
        if self.ramp is None:
            return self.rate
        start, r0, r1 = self.ramp
        f = (to_utc(now) - start).total_seconds() / self.seconds if self.seconds > 0 else 1.0
        return r0 + (r1 - r0) * min(1.0, max(0.0, f))

    def update(self, now, target: int) -> float:
        """Advance to `now` with max leverage `target`; return the maintenance rate in force."""
        from config.perps import MAINTENANCE_FRACTION

        now = to_utc(now)
        new = MAINTENANCE_FRACTION / int(target)
        if self.rate is None:
            self.target, self.rate = int(target), new
            return new
        cur = self.rate_at(now)
        if int(target) != self.target:
            self.target = int(target)
            self.ramp = (now, cur, new) if new > cur else None
            self.rate = cur if new > cur else new
            return self.rate
        self.rate = cur
        if self.ramp is not None and cur >= self.ramp[2]:
            self.ramp, self.rate = None, self.ramp[2]
        return self.rate

    @property
    def phase(self) -> dict | None:
        """The ramp in progress, for the API: start, end, from and to (as leverage)."""
        if self.ramp is None:
            return None
        from config.perps import MAINTENANCE_FRACTION

        start, r0, r1 = self.ramp
        return {"start": start.isoformat(), "end": (start + pd.Timedelta(seconds=self.seconds)).isoformat(),
                "from_leverage": MAINTENANCE_FRACTION / r0, "to_leverage": MAINTENANCE_FRACTION / r1}

    def to_dict(self) -> dict:
        return {"seconds": self.seconds, "target": self.target, "rate": self.rate,
                "ramp": None if self.ramp is None else [self.ramp[0].isoformat(), self.ramp[1], self.ramp[2]]}

    @classmethod
    def from_dict(cls, d: dict) -> "LeverageRamp":
        r = cls(d["seconds"])
        r.target, r.rate = d["target"], d["rate"]
        if d["ramp"] is not None:
            r.ramp = (to_utc(pd.Timestamp(d["ramp"][0])), float(d["ramp"][1]), float(d["ramp"][2]))
        return r
