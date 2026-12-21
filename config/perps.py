"""Phase 3 (perps: margin, mark price, funding, liquidations) settings. Paper only.

Max leverage and whether liquidations run are per session state, in SESSION_POLICY
(config/market.py), read through session/policy.py. Everything here is a first guess
for a paper market, to be tuned later.

Margin is a stand-in for the Aureous model, which is not available here. Aureous runs
on Hyperliquid markets, so this follows Hyperliquid's public margin model:
  initial margin      = notional / leverage           (leverage <= the state's max)
  maintenance margin  = notional * MAINTENANCE_FRACTION / max leverage
                        (half the initial margin at max leverage)
  cross margin by default (one balance backs every position), isolated optional;
  an account (or an isolated position) is liquidated when its value falls below its
  maintenance margin. Value = cash + sum(position * mark).
"""
# --- margin ---------------------------------------------------------------------------
MAINTENANCE_FRACTION = 0.5          # maintenance margin = this * initial margin at max leverage
DEFAULT_LEVERAGE = 3                # a user's leverage setting per stock until they change it
LEVERAGE_SETTING_MAX = 10           # highest setting accepted; the state's max caps it in use
PERP_STARTING_CASH = 100_000.0      # default paper deposit for a new perp account

# --- leverage changes at a state change (user decisions 1 and 2 after Phase 3) -----------
# A drop in max leverage (16:11 10x -> 5x, Saturday or holiday 00:00 5x -> 3x, a halt
# 10x or 5x -> 3x, an announcement cut) is phased in: from the change, the maintenance
# rate moves linearly from the old rate to the new one over LEVERAGE_DROP_PHASE_SECONDS.
# New risk is capped at the new max at once. A rise in max leverage is instant.
LEVERAGE_DROP_PHASE_SECONDS = 30 * 60
# While a stock's oracle is the model or a held model value (MODEL_ORACLE_SOURCES below),
# max leverage is at most this, so 5x holds after 10:00 until the delayed real open price
# has arrived; then the state's max (10x) applies at once.
MODEL_ORACLE_MAX_LEVERAGE = 5

# --- fees (Hyperliquid base tier as a stand-in): to the insurance fund -----------------
# Users pay them; the house bots and the insurance fund do not (user decision 4).
TAKER_FEE_BPS = 4.5
MAKER_FEE_BPS = 1.5
HOUSE_BOTS_PAY_FEES = False

# --- mark price ---------------------------------------------------------------------------
# mark = median(oracle, oracle + EMA_150s(mid - oracle), median(best bid, best ask, last trade)),
# then capped to move at most MARK_MAX_MOVE_BPS_PER_SECOND per second, then kept inside the
# price band around the oracle (max(3 sigma, 25 bps), the exchange band). The band wins
# when the two conflict. A missing component (no two-sided book yet, no trade) counts as
# the oracle.
MARK_EMA_SECONDS = 150.0
MARK_MAX_MOVE_BPS_PER_SECOND = 1.0

# --- open handover -----------------------------------------------------------------------
# When a stock's oracle switches from the model (or a held model value) to a real ASX
# price, the oracle switches at once, the mark slides linearly from its last value to the
# new mark over HANDOVER_SECONDS, and that stock's liquidations are paused meanwhile.
HANDOVER_SECONDS = 90.0             # configurable, 60 to 120
HANDOVER_SECONDS_RANGE = (60.0, 120.0)
MODEL_ORACLE_SOURCES = ("model", "hold_auction", "hold_awaiting_open_print")
REAL_ORACLE_SOURCES = ("asx_nowcast", "hold_nowcast_fitting", "asx_delayed", "asx_open_print", "hold_last_price")

# --- funding -------------------------------------------------------------------------------
# Every FUNDING_SAMPLE_SECONDS the premium (mark - oracle) / oracle is sampled. On each UTC
# hour the rate is mean(premium) / FUNDING_PREMIUM_DIVISOR, capped at +-FUNDING_CAP_PER_HOUR;
# longs pay shorts position * oracle * rate (shorts pay when negative). It runs in every
# state, overnight and at weekends against the model fair price.
FUNDING_SAMPLE_SECONDS = 5.0
FUNDING_PREMIUM_DIVISOR = 8.0
FUNDING_CAP_PER_HOUR = 0.001        # 0.1% per hour

# --- liquidations -------------------------------------------------------------------------------
# Below maintenance: cancel the account's orders, then close through the book (market,
# inside the band) just enough that value >= (1 + LIQ_TARGET_BUFFER) * maintenance.
# If the book cannot take all of it while value is still above BACKSTOP_FRACTION *
# maintenance, the insurance fund takes over just the unfilled part at the mark. At or
# below BACKSTOP_FRACTION * maintenance the fund takes over every position at the mark,
# keeping any margin left and paying any deficit.
# If the fund cannot pay, the positions are auto-deleveraged (ADL) against the opposite
# side at the bankruptcy price, most profitable and most leveraged first. House bots are
# not ADL counterparties (user decision 4): what only they hold the other side of is taken
# by the insurance fund at the bankruptcy price (the house absorbs it).
LIQ_TARGET_BUFFER = 0.25
BACKSTOP_FRACTION = 2.0 / 3.0
INSURANCE_ACCOUNT = "insurance"
INSURANCE_SEED_CASH = 1_000_000.0
INSURANCE_UNWIND_MAX_NOTIONAL = 250_000.0   # per stock per tick, through the book
HOUSE_BOTS_IN_ADL = False

# --- simulation (engine/perp_sim.py) ------------------------------------------------------------
PERP_SIM_TRADERS = 60
PERP_SIM_TRADER_CASH = 50_000.0
PERP_SIM_OPEN_RATE_PER_HOUR = 0.25          # per idle trader: chance per hour of opening a position
PERP_SIM_LEVERAGE_CHOICES = (2, 3, 5, 8, 10)
PERP_SIM_MARGIN_USE = (0.3, 0.9)            # share of free margin committed (uniform)
PERP_SIM_HOLD_HOURS = (2.0, 48.0)           # log-uniform holding time
PERP_SIM_ISOLATED_SHARE = 0.25
