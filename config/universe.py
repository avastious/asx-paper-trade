"""Universe, snapshot times and model parameters (Phase 0; wider universes from Phase 4).

All times here are Sydney wall-clock times. They are converted to UTC through
zoneinfo in session/calendar.py; nothing in this file is a UTC offset.
"""
import os
from datetime import time

from config.universe_asx200 import ASX200

# The Phase 0 universe ("original15"). The Phase 0 backtest and its report use this list.
ASX_STOCKS = [
    "CBA.AX", "NAB.AX", "WBC.AX", "ANZ.AX", "BHP.AX", "RIO.AX", "FMG.AX", "CSL.AX",
    "WDS.AX", "WES.AX", "WOW.AX", "MQG.AX", "GMG.AX", "TLS.AX", "RMD.AX",
]
ASX_INDEX = "^AXJO"

# --- Phase 4: wider universes (free Yahoo data; constituents in config/universe_asx200.py) ---
# Stages, original 15 first, then the rest by the source's market cap:
#   original15  the Phase 0 stocks
#   top50       the 50 largest ASX 200 members (all of the original 15 are among them)
#   asx200      every ASX 200 member with usable free data (184; see UNIVERSE_EXCLUDED)
SECTORS = {f"{code}.AX": sector for code, _, sector, _ in ASX200}
_BY_CAP = [f"{code}.AX" for code, _, _, _ in ASX200]
# Members left out of the live and backtest universes, with the reason (checked on the
# 2026-12-20 downloads; see reports/phase4_notes.md). Rule: no usable free Yahoo history, or
# an ASX line that barely trades (median traded value over the last 60 sessions under
# A$0.5m, or more than 5% zero-volume days), so its Yahoo open is not a usable target.
_NO_DATA = "Yahoo has no daily data (delisted or code changed since April 2026)"
_THIN = "ASX line barely trades (primary listing elsewhere or long suspension)"
UNIVERSE_EXCLUDED: dict[str, str] = {
    "QUB.AX": _NO_DATA, "NSR.AX": _NO_DATA, "IFL.AX": _NO_DATA, "ASK.AX": _NO_DATA,
    "MFG.AX": "Yahoo returns a single daily bar", "VAU.AX": "Yahoo history starts May 2026 and stops 1 Dec 2026",
    "MCY.AX": _THIN, "MEZ.AX": _THIN, "CEN.AX": _THIN, "GNE.AX": _THIN, "RYM.AX": _THIN, "SNZ.AX": _THIN,
    "FRW.AX": _THIN, "BFL.AX": _THIN, "ZIM.AX": _THIN, "CTD.AX": _THIN,
}


def _stage(n: int | None) -> list[str]:
    rest = [t for t in (_BY_CAP if n is None else _BY_CAP[:n]) if t not in ASX_STOCKS and t not in UNIVERSE_EXCLUDED]
    return list(ASX_STOCKS) + rest


UNIVERSES = {"original15": list(ASX_STOCKS), "top50": _stage(50), "asx200": _stage(None)}
# Size band of each member: its stage.
SIZE_BANDS = {t: ("top50" if t in UNIVERSES["top50"] else "rest200") for t in _BY_CAP}

# Which universe the live services (Phase 1 fair price, Phase 2/3 market) run. Set the
# ASX_UNIVERSE environment variable to override for one run, e.g. ASX_UNIVERSE=original15.
LIVE_UNIVERSE_DEFAULT = "top50"
LIVE_UNIVERSE = os.environ.get("ASX_UNIVERSE", LIVE_UNIVERSE_DEFAULT)
if LIVE_UNIVERSE not in UNIVERSES:
    raise ValueError(f"ASX_UNIVERSE={LIVE_UNIVERSE!r}: use one of {sorted(UNIVERSES)}")
LIVE_STOCKS = UNIVERSES[LIVE_UNIVERSE]

# Hourly overnight drivers. Yahoo has no SPI 200 futures, so ES=F is the index proxy.
ES = "ES=F"
AUDUSD = "AUDUSD=X"
COMMON_DRIVERS = [ES, AUDUSD, "HG=F", "GC=F", "CL=F"]

# ASX stock -> its US listing. The US listing's move is expressed in AUD terms
# (US-listing log return minus AUDUSD log return), so only the return matters, but a
# listing is added only where it is the same share class and the ratio is known:
#   BHP  NYSE ADR, 1 ADS = 2 shares          RMD  NYSE share = 10 ASX CDIs
#   AMC  NYSE AMCR, 1 CDI = 1 share (Phase 4) NEM  NYSE NEM, 1 CDI = 1 share (Phase 4)
#   NWS  Nasdaq NWS (class B), 1 CDI = 1 share (Phase 4)
#   XYZ  NYSE XYZ (Block class A), 1 CDI = 1 share (Phase 4)
# Gaps (not mapped, ratio or listing not confirmed): JHX (NYSE JHX), 360 (Nasdaq LIF),
# AAI (NYSE AA), LNW, NXG (NYSE NXE), CSC (TSX), and OTC ADRs (CSL, WBC, ...).
US_LISTINGS = {"BHP.AX": "BHP", "RMD.AX": "RMD",
               "AMC.AX": "AMCR", "NEM.AX": "NEM", "NWS.AX": "NWS", "XYZ.AX": "XYZ"}

# Extra US-listed prices the live model uses for the ASX open (backtest.open_drivers, 2026-12-22):
# EWA (US fund of Australian shares) for every stock, US funds that match the stock's sector,
# and the US listings of Rio Tinto plc and Woodside. In AUD terms, like US_LISTINGS. Phase 0
# backtests do not use them.
SECTOR_FUNDS = {"Financials": ["XLF"], "Materials": ["XME", "GDX", "VALE"], "Energy": ["XLE"],
                "Healthcare": ["XLV"], "Information Technology": ["XLK"], "Real Estate": ["VNQ"],
                "Consumer Staples": ["XLP"], "Consumer Discretionary": ["IWM"], "Industrials": ["IWM"],
                "Communication Services": ["XLK"], "Utilities": ["XLP"]}
RELATED_ADR = {"RIO.AX": "RIO", "WDS.AX": "WDS", "FMG.AX": "RIO", "S32.AX": "RIO", "STO.AX": "WDS"}


def us_extras(ticker: str) -> list[str]:
    """The extra US-listed drivers of one ASX ticker, in feature order."""
    if ticker == ASX_INDEX:
        return ["EWA", "XLF", "XME"]
    return ["EWA"] + SECTOR_FUNDS.get(SECTORS.get(ticker), []) + ([RELATED_ADR[ticker]] if ticker in RELATED_ADR else [])


LIVE_EXTRA_DRIVERS = sorted({d for t in [*LIVE_STOCKS, ASX_INDEX] for d in us_extras(t)})

# Every hourly driver (the backtest loads them all); the live services fetch LIVE_DRIVERS.
HOURLY_DRIVERS = COMMON_DRIVERS + sorted(set(US_LISTINGS.values()))
LIVE_DRIVERS = COMMON_DRIVERS + sorted({US_LISTINGS[t] for t in LIVE_STOCKS if t in US_LISTINGS}) + LIVE_EXTRA_DRIVERS

# Regular-session close of the US listings, as (IANA zone, local wall-clock time).
# Yahoo's last hourly bar of a NYSE day starts at 15:30 and ends at this close,
# so its close time is min(start + 1h, 16:00 New York), never start + 1h.
# Half-day sessions (13:00 close) are not modelled: their last bar keeps the
# conservative start + 1h close time.
NEW_YORK_TZ = "America/New_York"
US_EQUITY_CLOSE = time(16, 0)
HOURLY_SESSION_CLOSE = {listing: (NEW_YORK_TZ, US_EQUITY_CLOSE) 
                        for listing in [*US_LISTINGS.values(), *LIVE_EXTRA_DRIVERS]}

# Anchor: the official ASX close (closing auction, ~16:10 Sydney).
ANCHOR_TIME = time(16, 10)

# Snapshot label -> (Sydney wall-clock time, which day it falls on).
# "prev_evening": evening of the previous ASX trading day; "target_morning": morning of D.
SNAPSHOTS = {
    "22:00": (time(22, 0), "prev_evening"),
    "07:00": (time(7, 0), "target_morning"),
    "08:00": (time(8, 0), "target_morning"),
    "09:50": (time(9, 50), "target_morning"),
    "09:59": (time(9, 59), "target_morning"),
}

# Snapshots reported as low confidence, with the reason shown in the report.
LOW_CONFIDENCE_SNAPSHOTS = {
    "22:00": "little overnight information yet: 22:00 Sydney is 06:00-08:00 New York, before the "
             "09:30 US cash open, so only futures and FX have moved and the US listings not at all",
}

# Yahoo labels hourly bars by their start time.
HOURLY_BAR_LENGTH_HOURS = 1

# Rolling model.
TRAIN_WINDOW_DAYS = 250
# Ridge alpha is chosen inside each training window by walk-forward CV on the
# window's own days (expanding folds, TimeSeriesSplit layout), over a log grid.
# Features are standardised with each fold's / window's own mean and std.
RIDGE_ALPHAS = tuple(10.0 ** (k / 2) for k in range(-2, 7))  # 0.1, 0.316, ..., 1000
RIDGE_CV_SPLITS = 5
BAND_QUANTILES = (0.10, 0.90)

# 80% bands are calibrated on each method's own out-of-sample residuals realised
# strictly before the prediction day (fairvalue/bands.py): per stock once it has
# BAND_MIN_STOCK of them in the lookback, else pooled over its group once the
# group has BAND_MIN_GROUP, else the in-sample band is kept.
BAND_LOOKBACK_DAYS = 250
BAND_MIN_STOCK = 60
BAND_MIN_GROUP = 60
BAND_GROUPS = {
    **{s: "banks_fin" for s in ["CBA.AX", "NAB.AX", "WBC.AX", "ANZ.AX", "MQG.AX"]},
    **{s: "resources" for s in ["BHP.AX", "RIO.AX", "FMG.AX", "WDS.AX"]},
    **{s: "other" for s in ["CSL.AX", "WES.AX", "WOW.AX", "GMG.AX", "TLS.AX", "RMD.AX"]},
    "^AXJO": "index",
}
# Phase 4 members: pooled by GICS sector (the original 15 keep their Phase 0 groups).
BAND_GROUPS.update({t: "sec_" + SECTORS[t].lower().replace(" ", "_") for t in _BY_CAP if t not in BAND_GROUPS})

# Data-quality flag: a day counts as a "big move" if |log(close / prev_close)| exceeds this.
BIG_MOVE_LOG_RETURN = 0.02

# Download periods.
DAILY_PERIOD = "2y"
HOURLY_PERIOD = "730d"
