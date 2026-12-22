"""Phase 2 (paper spot market and bots) settings: price steps, price band, accounts.

Every time here is a local wall-clock time in a named IANA zone (converted through
zoneinfo); nothing in this file is a UTC offset.
"""
from datetime import time

from config.universe import ASX_INDEX, LIVE_STOCKS

# Tradable tickers: the live universe's stocks (config/universe.py), on spot and perps.
MARKET_TICKERS = list(LIVE_STOCKS)

# ---------------------------------------------------------------------------
# ASX 200 perp (workstream B, 2026-12-22). The oracle's ^AXJO record is the fair price
# of a perp-only market shown as "ASX 200" / XJO-PERP (no spot book: an index has no
# shares). One contract is A$0.10 per index point (about A$890 a contract at 8,900; it was
# A$1 a point until 2026-12-22, too coarse for small accounts), in whole contracts like
# the stocks. CONTRACT_DIVISORS is how many contracts make A$1 a point; keep every price
# step divisible by it so cash stays exact. Raising it converts saved state on load
# (engine/exchange.py); lowering it is refused. The price step is 0.1 point (about 0.1 bps), not the
# equity table. Bots quote it with INDEX_BOT_SIZE_SCALE times their stock sizes and
# inventory limits (an index book is deeper than a single stock's, and at the stock
# sizes a level would round to a few contracts at weekends).
# ---------------------------------------------------------------------------
PERP_ONLY_TICKERS = [ASX_INDEX]
TICK_OVERRIDES = {ASX_INDEX: 0.1}
CONTRACT_DIVISORS = {ASX_INDEX: 10}        # stocks: 1 (one contract = one share)
BOT_SIZE_SCALE = {ASX_INDEX: 8.0}
# Display names for the consumer pages (stocks: config/universe_asx200.py names).
MARKET_DISPLAY = {ASX_INDEX: {"code": "XJO", "name": "ASX 200", "kind": "index", "unit": "contracts",
                              "unit_note": "1 contract = A$0.10 per index point"}}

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

# ---------------------------------------------------------------------------
# Oracle uncertainty (engine/reference.py). sigma is a one-sigma log uncertainty.
# - Overnight / pre-open / opening auction / weekend: from the Phase 1 80% band,
#   sigma = (ln band_hi - ln band_lo) / (2 * 1.2816).
# - Continuous / closing auction (oracle = ~20-minute delayed ASX price, no band):
#   the trailing daily volatility scaled to the feed delay,
#   sigma = std(daily log returns, last DAYTIME_VOL_LOOKBACK_DAYS before today)
#           * sqrt(ASX_FREE_DELAY_MINUTES / CONTINUOUS_SESSION_MINUTES).
# - Halted (frozen price): the daytime sigma times HALT_SIGMA_MULT.
# ---------------------------------------------------------------------------
DAYTIME_VOL_LOOKBACK_DAYS = 60
CONTINUOUS_SESSION_MINUTES = 360      # 10:00 to 16:00 Sydney
HALT_SIGMA_MULT = 3.0
SIGMA_FLOOR_BPS = 5.0

# ---------------------------------------------------------------------------
# Bots (bots/avellaneda.py). Prices are measured relative to the fair price F and
# inventory relative to the bot's limit, so the Avellaneda-Stoikov reservation price
#   p_res = F - q * gamma * sigma^2 * tau
# is applied as p_res / F = 1 - (q / Q) * gamma * sigma^2 * tau (gamma dimensionless,
# sigma the one-sigma relative uncertainty, tau = 1: sigma already describes the
# horizon to the next price discovery). Half-spread (relative):
#   delta = (delta_min + kappa * sigma) * state spread_mult
# Level k (0-based) sits at centre * (1 -+ delta * (1 + k * level_spacing)); bids round
# down and asks round up to the ASX step. Size of level k:
#   size_notional / F * depth_growth^k * state size_mult * min(1, sigma_ref / sigma)
# Inventory limit Q (shares) = inventory_limit_notional / F at start, enforced by the
# bot (total bids <= Q - q, total asks <= Q + q) and by the exchange.
#
# gamma (user decision 2 after Phase 2). mm_core, mm_deep and mm_wide all have
# delta_min / kappa = 12 bps, so their half-spread is kappa * (12 bps + sigma). Their skew
# at limit use u is u * gamma * sigma^2, so skew / half-spread = u * (gamma / kappa) *
# sigma^2 / (12 bps + sigma). Giving mm_deep and mm_wide mm_core's gamma / kappa
# (30 / 0.25 = 120) makes that ratio equal to mm_core's at every limit use and every
# sigma: gamma 60 and 120 (were 15 and 10). Chosen by this rule, not from simulated PnL.
# ---------------------------------------------------------------------------
BOTS = [
    {"name": "mm_core", "gamma": 30.0, "delta_min_bps": 3.0, "kappa": 0.25, "levels": 3, "level_spacing": 0.5,
     "size_notional": 25_000.0, "depth_growth": 1.5, "inventory_limit_notional": 400_000.0, "sigma_ref_bps": 30.0},
    {"name": "mm_deep", "gamma": 60.0, "delta_min_bps": 6.0, "kappa": 0.5, "levels": 5, "level_spacing": 0.6,
     "size_notional": 50_000.0, "depth_growth": 1.3, "inventory_limit_notional": 1_000_000.0, "sigma_ref_bps": 30.0},
    {"name": "mm_skew", "gamma": 80.0, "delta_min_bps": 4.0, "kappa": 0.3, "levels": 3, "level_spacing": 0.5,
     "size_notional": 15_000.0, "depth_growth": 1.5, "inventory_limit_notional": 150_000.0, "sigma_ref_bps": 30.0},
    {"name": "mm_wide", "gamma": 120.0, "delta_min_bps": 12.0, "kappa": 1.0, "levels": 4, "level_spacing": 0.5,
     "size_notional": 100_000.0, "depth_growth": 1.2, "inventory_limit_notional": 2_000_000.0, "sigma_ref_bps": 30.0},
]

# Live market only (engine.service main; the Phase 2/3 simulations and backtests keep BOTS):
# a tight, deep liquidity bot so the trader page's book and candles look like a liquid
# market (2026-12-21). Half-spread 0.4 bps + 0.035 sigma: about 3 bps a side overnight
# and under 2 bps by day (CBA spread about 9 and 5 cents). gamma / kappa = 120 as for the
# others, so its inventory skew scales the same way. Twelve levels spaced out to about
# 7x the touch, and a higher sigma_ref so its size shrinks less overnight.
LIVE_EXTRA_BOTS = [
    {"name": "mm_tight", "gamma": 4.2, "delta_min_bps": 0.4, "kappa": 0.035, "levels": 12, "level_spacing": 0.6,
     "size_notional": 20_000.0, "depth_growth": 1.3, "inventory_limit_notional": 3_000_000.0, "sigma_ref_bps": 80.0},
]
LIVE_BOTS = BOTS + LIVE_EXTRA_BOTS

# ---------------------------------------------------------------------------
# Session policy: what each session state (session/state.py) decides, in one place
# (read through session/policy.py).
# - oracle_sources: what the Phase 1 oracle (oracle/engine.py) publishes in that state.
# - spread_mult, size_mult: bot quoting (Phase 2). Overnight spreads grow through sigma
#   itself. Pre-open narrows linearly from PRE_OPEN_NARROW_FROM (Sydney) to the
#   opening-auction values at the auction start.
# - max_leverage: perps (Phase 3, paper; tune later). Maintenance margin is half the
#   initial margin at max leverage, so it follows the state too (config/perps.py).
# - liquidations: False = no liquidations in that state (opening auction).
# ---------------------------------------------------------------------------
SESSION_POLICY = {
    "continuous": {"oracle_sources": ("asx_nowcast", "hold_nowcast_fitting", "asx_delayed", "asx_open_print", "hold_awaiting_open_print"),
                   "spread_mult": 1.0, "size_mult": 1.0, "max_leverage": 10, "liquidations": True},
    "closing_auction": {"oracle_sources": ("hold_last_price", "hold_awaiting_open_print"),
                        "spread_mult": 1.5, "size_mult": 0.6, "max_leverage": 10, "liquidations": True},
    "overnight": {"oracle_sources": ("model",),
                  "spread_mult": 1.0, "size_mult": 0.8, "max_leverage": 5, "liquidations": True},
    "pre_open": {"oracle_sources": ("model",),
                 "spread_mult": 1.25, "size_mult": 0.8, "max_leverage": 5, "liquidations": True},
    "opening_auction": {"oracle_sources": ("hold_auction",),
                        "spread_mult": 1.1, "size_mult": 0.8, "max_leverage": 5, "liquidations": False},
    "weekend_holiday": {"oracle_sources": ("model",),
                        "spread_mult": 2.0, "size_mult": 0.3, "max_leverage": 3, "liquidations": True},
    "halted": {"oracle_sources": ("halted_frozen",),
               "spread_mult": 4.0, "size_mult": 0.15, "max_leverage": 3, "liquidations": True},
}
# The bots' view of the table (Phase 2 name).
STATE_PARAMS = {s: {"spread_mult": p["spread_mult"], "size_mult": p["size_mult"]} for s, p in SESSION_POLICY.items()}
PRE_OPEN_NARROW_FROM = time(9, 40)

# Refresh: every BOT_REFRESH_SECONDS, or sooner when the fair price moves by more than
# BOT_REFRESH_TICKS price steps.
BOT_REFRESH_SECONDS = 1.0
BOT_REFRESH_TICKS = 1

# Learning from users (user decision, pegged vs learning): the centre moves by
#   LEARNING_WEIGHT * sigma * tanh(net user flow / LEARNING_FLOW_NORM_NOTIONAL) * F,
# where net user flow is the signed notional of user fills (buys +), decayed with
# half-life LEARNING_HALFLIFE_MINUTES. 0 = pegged to the fair price (default).
LEARNING_WEIGHT = 0.0
LEARNING_HALFLIFE_MINUTES = 30.0
LEARNING_FLOW_NORM_NOTIONAL = 250_000.0

# ---------------------------------------------------------------------------
# Local market service (engine/service.py): localhost only, next to the Phase 1
# service on 8765. It reads the Phase 1 oracle from MARKET_ORACLE_FILE.
# ---------------------------------------------------------------------------
MARKET_HTTP_HOST = "127.0.0.1"
MARKET_HTTP_PORT = 8766
# Phase 1 publishes every 60 s. Output older than ORACLE_STALE_SECONDS (one missed publish
# plus 30 s) is stale: at this one threshold the bots pull their quotes AND new orders are
# refused, and perp marks, funding samples and liquidations pause (fix after Phase 3; was 180).
ORACLE_STALE_SECONDS = 90
# Phase 1 fetch failures (latest.json "feed"; rule in engine/feed.py). Live mode only:
#   failing  no fetch has succeeded for FEED_FAILING_AFTER_MINUTES -> every stock as stale;
#            a stock's own fetch failing that long -> that stock as stale;
#   degraded a stock's own fetch failing, or a driver failing while its oracle is the model
#            -> its sigma x FEED_DEGRADED_SIGMA_MULT (band and bot spreads widen).
FEED_FAILING_AFTER_MINUTES = 30
FEED_DEGRADED_SIGMA_MULT = 1.5
STATE_SAVE_EVERY_SECONDS = 10

# ---------------------------------------------------------------------------
# Simulation (engine/sim.py): synthetic users. Rates are orders per minute per stock.
# ---------------------------------------------------------------------------
SIM_SEED = 7
SIM_USERS = 40
SIM_USER_CASH = 10_000_000.0
SIM_USER_POSITION_NOTIONAL = 1_000_000.0   # starting shares per stock, so users can sell
SIM_ORDER_RATE_PER_MIN = {
    "continuous": 1.5, "closing_auction": 1.0, "overnight": 0.25, "pre_open": 0.4,
    "opening_auction": 1.0, "weekend_holiday": 0.08, "halted": 0.2,
}
SIM_MARKET_ORDER_PROB = 0.35
SIM_ORDER_NOTIONAL_MEDIAN = 8_000.0
SIM_ORDER_NOTIONAL_SIGMA = 1.0             # lognormal
SIM_LIMIT_OFFSET_SIGMAS = 1.0              # limit price = ref * exp(N(0, this * sigma))
SIM_LIMIT_TTL_MINUTES = 30
# Live paper background flow (engine/chartfeed.DemoFlow, launch.py's demo trader): market
# orders per minute per stock (DEMO_PERP_SHARE of them on perps, the rest spot), so nearly every 1-minute
# candle has trades and volume day and night (2026-12-21; was the simulation's rates).
DEMO_RATE_PER_MIN = {
    "continuous": 14.0, "closing_auction": 12.0, "overnight": 12.0, "pre_open": 12.0,
    "opening_auction": 12.0, "weekend_holiday": 6.0, "halted": 0.5,
}
DEMO_PERP_SHARE = 0.7                      # the trader page charts perps
# Part of that flow rests as passive limit orders near the fair price, as other traders
# would post, so prints land at many prices rather than only the bots' best bid and ask:
# buy at fair * exp(-|N(0, offset)|), sell above; cancelled after the TTL if not filled.
DEMO_LIMIT_PROB = 0.5
DEMO_LIMIT_OFFSET_BPS = 4.0
DEMO_LIMIT_TTL_SECONDS = 180
SIM_ARB_PROB = 0.5
SIM_ARB_EDGE_BPS = 2.0
SIM_ARB_MAX_NOTIONAL = 200_000.0
# Synthetic halts: (ticker, Sydney date, start, end) in Sydney wall-clock time.
SIM_HALTS = [("BHP.AX", "2026-12-10", time(11, 0), time(13, 0))]
