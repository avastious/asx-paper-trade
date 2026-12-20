"""ASX price steps and tick rounding.

Prices are handled as integer units of $0.001 (every ASX step is a multiple of it),
so the order book never compares floats. The step table is config/market.py.
"""
import math

from config.market import ASX_PRICE_STEPS, PRICE_UNIT

_SCALE = round(1 / PRICE_UNIT)
# (upper bound in units, inclusive, or None; step in units)
_STEPS = tuple((None if hi is None else round(hi * _SCALE), round(step * _SCALE)) for hi, step in ASX_PRICE_STEPS)


def to_units(price: float) -> int:
    """Price in integer units of $0.001. Raises if not a whole number of units or not positive."""
    u = round(price * _SCALE)
    if u <= 0 or abs(price * _SCALE - u) > 1e-6:
        raise ValueError(f"price {price!r} is not a positive multiple of {PRICE_UNIT}")
    return u


def from_units(units: int) -> float:
    return round(units / _SCALE, 3)


def tick_units(units: float) -> int:
    """Step (in units) that applies at a price of `units`."""
    for hi, step in _STEPS:
        if hi is None or units <= hi:
            return step
    raise AssertionError("unreachable")


def tick_size(price: float) -> float:
    return tick_units(price * _SCALE) / _SCALE


def _units_on_tick(u: int) -> bool:
    return u > 0 and u % tick_units(u) == 0


def is_on_tick(price: float) -> bool:
    try:
        return _units_on_tick(to_units(price))
    except ValueError:
        return False


def round_down(price: float) -> int:
    """Largest valid price (units) at or below `price`."""
    x = price * _SCALE
    step = tick_units(x)
    u = math.floor(x / step + 1e-9) * step
    return max(u, 1) if _units_on_tick(max(u, 1)) else round_down((u - 1) / _SCALE)


def round_up(price: float) -> int:
    """Smallest valid price (units) at or above `price`."""
    x = price * _SCALE
    step = tick_units(x)
    u = math.ceil(x / step - 1e-9) * step
    return u if _units_on_tick(u) else round_up((u + 1) / _SCALE)


def round_nearest(price: float) -> int:
    lo, hi = round_down(price), round_up(price)
    return lo if price * _SCALE - lo < hi - price * _SCALE else hi
