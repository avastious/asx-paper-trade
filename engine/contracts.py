"""Contract sizes (config/market.py CONTRACT_DIVISORS).

A stock perp's contract is one share: price x qty dollars. A market with a divisor d has
smaller contracts, worth price x qty / d dollars; the ASX 200's d = 100 makes one contract
A$0.01 per index point (about A$89). Quantities stay whole numbers of contracts, and cash
stays exact because the market's price step (in $0.001 units) is a multiple of d.
"""
from config.market import CONTRACT_DIVISORS, TICK_OVERRIDES
from engine.ticks import to_units

for _tk, _d in CONTRACT_DIVISORS.items():
    if _d != int(_d) or _d < 1 or to_units(TICK_OVERRIDES.get(_tk, 0.001)) % _d:
        raise ValueError(f"contract divisor {_d} of {_tk} must divide its price step in $0.001 units")


def divisor(ticker: str) -> int:
    return CONTRACT_DIVISORS.get(ticker, 1)


def notional(ticker: str, price: float, qty: float) -> float:
    """Dollar value of `qty` contracts at `price`."""
    return price * qty / divisor(ticker)


def cash_units(ticker: str, price_units: int, qty: int) -> int:
    """Exact cash (in $0.001 units) for `qty` contracts at a price on the market's step."""
    return price_units * qty // divisor(ticker)
