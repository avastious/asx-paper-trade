"""Phase 1 (live fair price) settings: ASX calendar, session times, open schedules,
live mark times, model grid, staleness rules and service cadence.

Every time here is a local wall-clock time in a named IANA zone. They are turned
into UTC through zoneinfo in session/state.py; nothing in this file is a UTC offset.
"""
from datetime import date, time

from config.universe import ASX_INDEX, LIVE_STOCKS

SYDNEY_TZ = "Australia/Sydney"
NEW_YORK_TZ = "America/New_York"

# Tickers the live service publishes (the live universe's stocks, plus the index as an extra row).
LIVE_TICKERS = LIVE_STOCKS + [ASX_INDEX]

# ---------------------------------------------------------------------------
# ASX trading calendar. Weekdays are trading days unless listed here.
# 2024 to 2026 are checked against the days ^AXJO has bars for (tests/test_session_state.py).
# 2027 follows the usual ASX rules and should be checked against ASX's published
# calendar when it is released (in particular Anzac Day 2027, a Sunday, is assumed
# to have no weekday substitute, as in 2021).
# ---------------------------------------------------------------------------
ASX_HOLIDAYS = frozenset({
    date(2024, 1, 1), date(2024, 1, 26), date(2024, 3, 29), date(2024, 4, 1), date(2024, 4, 25),
    date(2024, 6, 10), date(2024, 12, 25), date(2024, 12, 26),
    date(2025, 1, 1), date(2025, 1, 27), date(2025, 4, 18), date(2025, 4, 21), date(2025, 4, 25),
    date(2025, 6, 9), date(2025, 12, 25), date(2025, 12, 26),
    date(2026, 1, 1), date(2026, 1, 26), date(2026, 4, 3), date(2026, 4, 6),
    date(2026, 6, 8), date(2026, 12, 25), date(2026, 12, 28),
    date(2027, 1, 1), date(2027, 1, 26), date(2027, 3, 26), date(2027, 3, 29),
    date(2027, 6, 14), date(2027, 12, 27), date(2027, 12, 28),
})
# Early close (last business day before Christmas and last business day of the year):
# the closing auction runs at 14:00 instead of 16:00.
ASX_EARLY_CLOSE_DAYS = frozenset({
    date(2024, 12, 24), date(2024, 12, 31),
    date(2025, 12, 24), date(2025, 12, 31),
    date(2026, 12, 24), date(2026, 12, 31),
    date(2027, 12, 24), date(2027, 12, 31),
})
CALENDAR_VALID_FROM = date(2024, 1, 1)
CALENDAR_VALID_TO = date(2027, 12, 31)

# ---------------------------------------------------------------------------
# Session times (Sydney wall clock).
# ---------------------------------------------------------------------------
PRE_OPEN_START = time(7, 0)
CLOSE_AUCTION_START = time(16, 0)
ANCHOR_TIME = time(16, 10)          # official close instant; same as Phase 0
CLOSE_AUCTION_END = time(16, 11)    # overnight starts here
EARLY_CLOSE_AUCTION_START = time(14, 0)
EARLY_ANCHOR_TIME = time(14, 10)
EARLY_CLOSE_AUCTION_END = time(14, 11)

# Opening schedules. Each group is (auction start, continuous start), Sydney wall clock.
# "single": one opening auction at 09:59 for every ticker.
# "staggered": the old ASX groups by first letter of the code (nominal 10:00:00,
#   10:02:15, 10:04:30, 10:06:45, 10:09:00, each with a random +/-15 s end); the
#   auction window here is nominal -15 s to nominal +15 s.
OPEN_SCHEDULES = {
    "single": {"A-Z": (time(9, 59, 0), time(10, 0, 0))},
    "staggered": {
        "A-B": (time(9, 59, 45), time(10, 0, 15)),
        "C-F": (time(10, 2, 0), time(10, 2, 30)),
        "G-M": (time(10, 4, 15), time(10, 4, 45)),
        "N-R": (time(10, 6, 30), time(10, 7, 0)),
        "S-Z": (time(10, 8, 45), time(10, 9, 15)),
    },
}
OPEN_SCHEDULE = "single"
# The index is computed once every group has opened, so it goes in the last group.
INDEX_OPEN_GROUP_LETTER = "Z"

# ---------------------------------------------------------------------------
# Live marks: the instant the live service evaluates each Phase 0 snapshot model.
# For snapshots on the hour, one minute after, so the hourly bar (and, in the
# southern summer, the 16:00 New York close) that closes exactly at the hour has
# printed under the live strict-before rule. 08:01 is the user's decision
# (CLAUDE.md, Decisions); 22:01 and 07:01 apply the same reasoning. No bar closes
# between 09:50 and 09:59 Sydney, so those marks are the snapshot times.
# Snapshot label -> (Sydney wall clock, "prev_evening" | "target_morning").
# ---------------------------------------------------------------------------
LIVE_MARKS = {
    "22:00": (time(22, 1), "prev_evening"),
    "07:00": (time(7, 1), "target_morning"),
    "08:00": (time(8, 1), "target_morning"),
    "09:50": (time(9, 50), "target_morning"),
    "09:59": (time(9, 59), "target_morning"),
}
# Model blend (user decision 3): after each mark the outgoing snapshot model hands
# over to the incoming one linearly over this many minutes, or over the whole gap
# when the next mark is closer (09:50 to 09:59 blends over 9 minutes).
MODEL_BLEND_MINUTES = 15

# ---------------------------------------------------------------------------
# Model. Phase 1 alpha grid, fixed in advance (user decision): 0.01 to 10000,
# log-spaced in half decades. Phase 0 keeps its own grid in config/universe.py.
# ---------------------------------------------------------------------------
LIVE_RIDGE_ALPHAS = tuple(10.0 ** (k / 2) for k in range(-4, 9))  # 0.01, 0.0316, ..., 10000

# ---------------------------------------------------------------------------
# Data latency and staleness.
# ---------------------------------------------------------------------------
# Free (Yahoo) ASX prices are delayed about 20 minutes; daytime output is labelled delayed.
ASX_FREE_DELAY_MINUTES = 20
# A driver is flagged stale when its market should be open and its last closed
# bar is older than this.
DRIVER_STALE_AFTER_MINUTES = 90
# A live ASX quote is flagged stale when older than this (on top of the feed delay).
QUOTE_STALE_AFTER_MINUTES = 45

# Futures and FX: closed from Friday 17:00 to Sunday 18:00 New York and in the
# daily 17:00-18:00 New York break. US listings: 09:30-16:00 New York on weekdays
# (US holidays are not modelled, so a US holiday shows the listing as stale).
FUTURES_DAILY_BREAK = (time(17, 0), time(18, 0))
US_EQUITY_OPEN = time(9, 30)
US_EQUITY_CLOSE = time(16, 0)

# ---------------------------------------------------------------------------
# Publisher service cadence.
# ---------------------------------------------------------------------------
# The fair price is published every 5 s so the perp mark (and the trader page's candles) moves
# smoothly; Hyperliquid's oracle updates every few seconds. Slow sources keep their own cadence.
SERVICE_TICK_SECONDS = 5
# A live mark (22:01, 07:01, ...) is labelled on the first tick within this long after it.
MARK_WINDOW_SECONDS = 60
DRIVER_FETCH_EVERY_MINUTES = 10
QUOTE_FETCH_EVERY_MINUTES = 1
# Per-ticker daily/quote fetches are spread over ticks: at most this many per tick, so a wide
# universe (Phase 4) never blocks one tick for minutes. A round of N tickers takes
# ceil(N / DAILY_FETCH_MAX_PER_TICK) ticks; a new round starts once the last one is done
# and QUOTE_FETCH_EVERY_MINUTES have passed since it began. 5 per 5 s tick: 50 stocks in
# about 50 s, one Yahoo request a second rather than bursts.
DAILY_FETCH_MAX_PER_TICK = 5
# Yahoo nowcast inputs (ES=F, AUD/USD 1-minute bars) are re-read at most this often; the free
# Hyperliquid mids are read every tick.
NOWCAST_YAHOO_EVERY_SECONDS = 60
# After a restart the nowcast models are refitted in the background (about a minute). Meanwhile
# the oracle holds the last nowcast it published, if it is at most this old, rather than jumping
# to the raw 20-minute-late price and back (source "hold_nowcast_fitting").
NOWCAST_HOLD_MAX_MINUTES = 30
HISTORY_EVERY_MINUTES = 5
# Grace after a bar boundary (:00 / :30) before fetching drivers, so Yahoo has the closed bar.
BAR_FETCH_GRACE_SECONDS = 30
# Fetch the final daily bars (official close) this long after the anchor, then refit.
FINAL_DAILY_FETCH_AFTER_MINUTES = 30
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8765


# ---------------------------------------------------------------------------
# Daytime nowcast (2026-12-21). No free source has real-time ASX prices (Yahoo and the
# asx.com.au endpoint are both about 20 minutes late), so in the day session the oracle
# carries the delayed price forward over the gap with what is visible now: live Nikkei 225,
# KOSPI 200 and copper perps from Hyperliquid's free API (ingest/hyperliquid.py)
# and live AUD/USD from Yahoo (ES=F on Yahoo is ~10 minutes late). Backtest and notes:
# backtest/nowcast.py, reports/nowcast_notes.md.
NOWCAST_DELAY_MINUTES = 20          # age of the free ASX price
NOWCAST_ES_DELAY_MINUTES = 10       # age of the free ES=F price
NOWCAST_AUD_DELAY_MINUTES = 0       # AUDUSD=X is live
NOWCAST_TRAIN_DAYS = 5              # rolling fit on the previous 5 sessions (free 5-minute history is short)
NOWCAST_CV_SPLITS = 5
# Drivers of the live nowcast: name -> (source, symbol, minutes late).
# Hyperliquid's S&P 500 perp only has history from 3 Dec 2026, so the US comes from ES=F on
# Yahoo (10 minutes late) until enough xyz:SP500 history is cached.
NOWCAST_DRIVERS = {"es": ("yahoo", "ES=F", 10), "jp": ("hl", "xyz:JP225", 0), "kr": ("hl", "xyz:KR200", 0),
                   "cu": ("hl", "xyz:COPPER", 0), "aud": ("yahoo", "AUDUSD=X", 0)}


# ---------------------------------------------------------------------------
# Overnight and weekend drivers from Hyperliquid's 24/7 trade.xyz perps (2026-12-22,
# workstream A; backtest backtest/xyz.py, notes reports/accuracy_xyz.md).
# The overnight model keeps its Yahoo-trained coefficients; at evaluation time the return of
# ES=F, HG=F, GC=F and CL=F since the anchor is replaced by the matching xyz perp's return
# (ingest.hyperliquid.XYZ_DRIVERS): live (mids every tick), free of futures roll jumps and
# trading through weekends, the daily futures break and US holidays. A driver whose xyz price
# is missing or older than XYZ_STALE_AFTER_MINUTES falls back to its Yahoo return.
# ---------------------------------------------------------------------------
XYZ_OVERNIGHT_DRIVERS = True
XYZ_STALE_AFTER_MINUTES = 90
XYZ_LIVE_KEEP_MINUTES = 120        # live mid samples kept in memory (hourly bars cover the rest)
XYZ_HOURLY_FETCH_DAYS = 3          # each hourly refresh re-reads this much history (cache keeps the rest)
# The live open model trains on up to this many days (at least the minimum) and uses the extra US
# prices of config.universe.us_extras. Chosen on Jul 2025 to Apr 2026, confirmed on Apr to Dec
# 2026 (reports/accuracy_open.md). Phase 0 keeps its 250 days.
LIVE_TRAIN_WINDOW_DAYS = 500
LIVE_TRAIN_MIN_DAYS = 250
# The ^AXJO model's open target is rebuilt from the live members' opens (fairvalue/index.py):
# Yahoo's ^AXJO "open" is the previous close, which taught the index model "no overnight move".
INDEX_OPEN_FROM_MEMBERS = True
