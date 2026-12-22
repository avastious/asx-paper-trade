"""ASX price steps and tick rounding.

Prices are handled as integer units of $0.001 (every ASX step is a multiple of it),
so the order book never compares floats. The step table is config/market.py.
A market may have its own fixed step (TICK_OVERRIDES, e.g. the ASX 200 perp at 0.1
point); pass its `ticker` to use it. Without a ticker the ASX equity table applies.
"""
import math

from config.market import ASX_PRICE_STEPS, CONTRACT_DIVISORS, PRICE_UNIT, TICK_OVERRIDES

_SCALE = round(1 / PRICE_UNIT)


def _table(steps) -> tuple:
    # (upper bound in units, inclusive, or None; step in units)
    return tuple((None if hi is None else round(hi * _SCALE), round(step * _SCALE)) for hi, step in steps)


_STEPS = _table(ASX_PRICE_STEPS)
_OVERRIDES = {tk: _table(((None, step),)) for tk, step in TICK_OVERRIDES.items()}


def contract_divisor(ticker: str | None) -> int:
    """Contracts that make A$1 per A$1 (or point) of price: a trade of q contracts at price p
    is worth p * q / contract_divisor. 1 for stocks (config/market.py CONTRACT_DIVISORS)."""
    return CONTRACT_DIVISORS.get(ticker, 1)


def to_units(price: float) -> int:
    """Price in integer units of $0.001. Raises if not a whole number of units or not positive."""
    u = round(price * _SCALE)
    if u <= 0 or abs(price * _SCALE - u) > 1e-6:
        raise ValueError(f"price {price!r} is not a positive multiple of {PRICE_UNIT}")
    return u


def from_units(units: int) -> float:
    return round(units / _SCALE, 3)


def tick_units(units: float, ticker: str | None = None) -> int:
    """Step (in units) that applies at a price of `units` (in `ticker`'s market, if given)."""
    for hi, step in _OVERRIDES.get(ticker, _STEPS):
        if hi is None or units <= hi:
            return step
    raise AssertionError("unreachable")


def tick_size(price: float, ticker: str | None = None) -> float:
    return tick_units(price * _SCALE, ticker) / _SCALE


def _units_on_tick(u: int, ticker: str | None = None) -> bool:
    return u > 0 and u % tick_units(u, ticker) == 0


def is_on_tick(price: float, ticker: str | None = None) -> bool:
    try:
        return _units_on_tick(to_units(price), ticker)
    except ValueError:
        return False


def round_down(price: float, ticker: str | None = None) -> int:
    """Largest valid price (units) at or below `price`."""
    x = price * _SCALE
    step = tick_units(x, ticker)
    u = math.floor(x / step + 1e-9) * step
    if u <= 0 and ticker in _OVERRIDES:      # below the first step: the smallest valid price
        return step
    return max(u, 1) if _units_on_tick(max(u, 1), ticker) else round_down((u - 1) / _SCALE, ticker)


def round_up(price: float, ticker: str | None = None) -> int:
    """Smallest valid price (units) at or above `price`."""
    x = price * _SCALE
    step = tick_units(x, ticker)
    u = math.ceil(x / step - 1e-9) * step
    return u if _units_on_tick(u, ticker) else round_up((u + 1) / _SCALE, ticker)


def round_nearest(price: float, ticker: str | None = None) -> int:
    lo, hi = round_down(price, ticker), round_up(price, ticker)
    return lo if price * _SCALE - lo < hi - price * _SCALE else hi
