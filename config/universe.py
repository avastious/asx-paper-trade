"""Phase 0 universe, snapshot times and model parameters.

All times here are Sydney wall-clock times. They are converted to UTC through
zoneinfo in session/calendar.py; nothing in this file is a UTC offset.
"""
from datetime import time

ASX_STOCKS = [
    "CBA.AX", "NAB.AX", "WBC.AX", "ANZ.AX", "BHP.AX", "RIO.AX", "FMG.AX", "CSL.AX",
    "WDS.AX", "WES.AX", "WOW.AX", "MQG.AX", "GMG.AX", "TLS.AX", "RMD.AX",
]
ASX_INDEX = "^AXJO"

# Hourly overnight drivers. Yahoo has no SPI 200 futures, so ES=F is the index proxy.
ES = "ES=F"
AUDUSD = "AUDUSD=X"
COMMON_DRIVERS = [ES, AUDUSD, "HG=F", "GC=F", "CL=F"]

# ASX stock -> its US listing. The US listing's move is expressed in AUD terms
# (US-listing log return minus AUDUSD log return).
US_LISTINGS = {"BHP.AX": "BHP", "RMD.AX": "RMD"}

HOURLY_DRIVERS = COMMON_DRIVERS + sorted(set(US_LISTINGS.values()))

# Regular-session close of the US listings, as (IANA zone, local wall-clock time).
# Yahoo's last hourly bar of a NYSE day starts at 15:30 and ends at this close,
# so its close time is min(start + 1h, 16:00 New York), never start + 1h.
# Half-day sessions (13:00 close) are not modelled: their last bar keeps the
# conservative start + 1h close time.
NEW_YORK_TZ = "America/New_York"
US_EQUITY_CLOSE = time(16, 0)
HOURLY_SESSION_CLOSE = {listing: (NEW_YORK_TZ, US_EQUITY_CLOSE) for listing in US_LISTINGS.values()}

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

# Data-quality flag: a day counts as a "big move" if |log(close / prev_close)| exceeds this.
BIG_MOVE_LOG_RETURN = 0.02

# Download periods.
DAILY_PERIOD = "2y"
HOURLY_PERIOD = "730d"
