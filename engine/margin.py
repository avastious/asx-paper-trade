"""Margin maths for the perps (pure functions). Stand-in for the Aureous model:
Hyperliquid's public margin model (config/perps.py).

    initial margin      = notional / leverage, leverage = min(setting, state max)
    maintenance margin  = notional * maintenance_rate(state),
                          maintenance_rate = MAINTENANCE_FRACTION / max_leverage(state)
    value               = cash + sum(q * mark)
An account (cross) or an isolated position is liquidated when value < maintenance.
"""
from session.policy import maintenance_rate, max_leverage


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
