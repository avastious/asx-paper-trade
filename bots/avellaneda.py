"""Avellaneda-Stoikov quoting maths for the market-maker bots (pure functions).

Units (config/market.py): prices relative to the fair price F, inventory relative to
the bot's limit Q, sigma the one-sigma relative uncertainty of F from Phase 1.

    p_res  = F - q * gamma * sigma^2 * tau           (applied as F * (1 - (q/Q) gamma sigma^2 tau))
    delta  = (delta_min + kappa * sigma) * spread_mult(state, t)
    centre = p_res + learning_weight * sigma * flow_signal * F    (flow_signal in [-1, 1])
    level k: bid = centre * (1 - delta (1 + k spacing)) rounded down to the ASX step,
             ask = centre * (1 + delta (1 + k spacing)) rounded up
    size k  = size_notional / F * depth_growth^k * size_mult(state, t) * min(1, sigma_ref / sigma)
Total bid size is capped at Q - q and total ask size at Q + q (hard inventory limit).
Levels beyond the exchange's price band are pulled in to the band edge (levels that
would land on the same edge price are dropped), so very wide states still quote.
"""
from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from config.market import BOT_REFRESH_SECONDS, BOT_REFRESH_TICKS, PRE_OPEN_NARROW_FROM, STATE_PARAMS
from engine.ticks import round_down, round_up, tick_size, tick_units
from session.state import SYDNEY, SessionState, to_utc


@dataclass(frozen=True)
class BotParams:
    name: str
    gamma: float
    delta_min_bps: float
    kappa: float
    levels: int
    level_spacing: float
    size_notional: float
    depth_growth: float
    inventory_limit_notional: float
    sigma_ref_bps: float
    tau: float = 1.0


@dataclass(frozen=True)
class Quote:
    side: str
    price_units: int
    qty: int


def reservation_price(fair: float, q: float, gamma: float, sigma: float, tau: float = 1.0) -> float:
    return fair - q * gamma * sigma ** 2 * tau


def half_spread(delta_min: float, kappa: float, sigma: float) -> float:
    return delta_min + kappa * sigma


def state_multipliers(state: SessionState, now, auction_start: pd.Timestamp) -> tuple[float, float]:
    """(spread_mult, size_mult) for `state` at `now`. Pre-open narrows linearly from
    PRE_OPEN_NARROW_FROM (Sydney) to the opening-auction values at `auction_start`."""
    p = STATE_PARAMS[SessionState(state).value]
    if SessionState(state) is not SessionState.PRE_OPEN:
        return (p["spread_mult"], p["size_mult"])
    now, auction_start = to_utc(now), to_utc(auction_start)
    local_day = auction_start.tz_convert(SYDNEY).date()
    start = pd.Timestamp(datetime.combine(local_day, PRE_OPEN_NARROW_FROM, tzinfo=SYDNEY)).tz_convert("UTC")
    if now <= start or auction_start <= start:
        return (p["spread_mult"], p["size_mult"])
    a = STATE_PARAMS[SessionState.OPENING_AUCTION.value]
    w = min(1.0, (now - start) / (auction_start - start))
    return (p["spread_mult"] + w * (a["spread_mult"] - p["spread_mult"]),
            p["size_mult"] + w * (a["size_mult"] - p["size_mult"]))


def level_sizes(params: BotParams, fair: float, sigma: float, size_mult: float) -> list[int]:
    shrink = min(1.0, (params.sigma_ref_bps / 1e4) / sigma) if sigma > 0 else 1.0
    base = params.size_notional / fair * size_mult * shrink
    return [int(base * params.depth_growth ** k + 1e-9) for k in range(params.levels)]


def build_quotes(params: BotParams, fair: float, sigma: float, q: int, limit: int, state: SessionState, now,
                 auction_start: pd.Timestamp, flow_signal: float = 0.0, learning_weight: float = 0.0,
                 band: tuple[float, float] | None = None, ticker: str | None = None) -> list[Quote]:
    """The bot's desired ladder (bids best first, then asks best first). `ticker` picks a
    market's own price step (engine/ticks.py), if it has one."""
    spread_mult, size_mult = state_multipliers(state, now, auction_start)
    q_rel = q / limit if limit > 0 else 0.0
    centre = fair * reservation_price(1.0, q_rel, params.gamma, sigma, params.tau)
    centre += fair * learning_weight * sigma * max(-1.0, min(1.0, flow_signal))
    delta = half_spread(params.delta_min_bps / 1e4, params.kappa, sigma) * spread_mult
    sizes = level_sizes(params, fair, sigma, size_mult)
    lo_u = round_up(band[0], ticker) if band is not None else 1
    hi_u = round_down(band[1], ticker) if band is not None else None
    out = []
    for side, capacity in (("buy", limit - q), ("sell", limit + q)):
        prev = None
        for k, size in enumerate(sizes):
            off = delta * (1 + k * params.level_spacing)
            if side == "buy":
                u = round_down(centre * (1 - off), ticker)
                if prev is not None and u >= prev:
                    u = prev - tick_units(prev - 1, ticker)
                u = max(u, lo_u)                     # clamp into the price band
            else:
                u = round_up(centre * (1 + off), ticker)
                if prev is not None and u <= prev:
                    u = prev + tick_units(prev + 1, ticker)
                if hi_u is not None:
                    u = min(u, hi_u)
            if u == prev or u <= 0 or (hi_u is not None and not lo_u <= u <= hi_u):
                continue                             # collapsed onto the band edge
            prev = u
            qty = min(size, capacity)
            if qty <= 0:
                break
            out.append(Quote(side, u, qty))
            capacity -= qty
    return out


def needs_refresh(now, last_time, fair: float, last_fair: float | None,
                  every_seconds: float = BOT_REFRESH_SECONDS, ticks: int = BOT_REFRESH_TICKS,
                  ticker: str | None = None) -> bool:
    """Refresh every `every_seconds`, or sooner when the fair price moved more than `ticks` steps."""
    if last_time is None or last_fair is None:
        return True
    if to_utc(now) - to_utc(last_time) >= pd.Timedelta(seconds=every_seconds):
        return True
    return abs(fair - last_fair) > ticks * tick_size(fair, ticker) + 1e-12
