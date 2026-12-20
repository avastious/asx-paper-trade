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

# Yahoo labels hourly bars by their start time.
HOURLY_BAR_LENGTH_HOURS = 1

# Rolling model.
TRAIN_WINDOW_DAYS = 250
RIDGE_ALPHA = 10.0  # fixed; applied to features standardised inside each training window
BAND_QUANTILES = (0.10, 0.90)

# Data-quality flag: a day counts as a "big move" if |log(close / prev_close)| exceeds this.
BIG_MOVE_LOG_RETURN = 0.02

# Download periods.
DAILY_PERIOD = "2y"
HOURLY_PERIOD = "730d"
