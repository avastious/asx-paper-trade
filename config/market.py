"""Phase 2 (paper spot market and bots) settings: price steps, price band, accounts.

Every time here is a local wall-clock time in a named IANA zone (converted through
zoneinfo); nothing in this file is a UTC offset.
"""
from config.universe import ASX_STOCKS

# Tradable tickers: the 15 stocks. ^AXJO stays an oracle row only (an index is not traded).
MARKET_TICKERS = list(ASX_STOCKS)

# ---------------------------------------------------------------------------
# ASX price steps for equities (ASX Operating Rules procedures, ASX Trade):
#   up to and including $0.10      $0.001 (0.1 cent)
#   over $0.10 up to $2.00         $0.005 (0.5 cent)
#   over $2.00                     $0.01  (1 cent)
# (upper bound inclusive, step); None = no upper bound. Written from the published
# table as known; re-check against ASX's current procedures if ASX changes it.
# All steps are multiples of $0.001, so the book stores prices as integer units of $0.001.
# ---------------------------------------------------------------------------
ASX_PRICE_STEPS = ((0.10, 0.001), (2.00, 0.005), (None, 0.01))
PRICE_UNIT = 0.001

# ---------------------------------------------------------------------------
# Price band around the oracle: orders priced outside
#   oracle * exp(+-max(PRICE_BAND_SIGMAS * sigma, PRICE_BAND_MIN_BPS / 1e4))
# are rejected, and resting orders left outside when the band moves are cancelled.
# sigma is the current one-sigma uncertainty of the oracle (engine/reference.py).
# ---------------------------------------------------------------------------
PRICE_BAND_SIGMAS = 3.0
PRICE_BAND_MIN_BPS = 25.0

# ---------------------------------------------------------------------------
# Paper accounts. Users: cash and shares, no margin, no short selling.
# ---------------------------------------------------------------------------
USER_STARTING_CASH = 100_000.0
