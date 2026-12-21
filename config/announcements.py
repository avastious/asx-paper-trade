"""Phase 4 rule-based announcement handling (free data only, no Claude API, no paid feed).

Source: the JSON endpoint behind asx.com.au's company announcement pages (Markit Digital for
ASX), free and keyless. It gives each stock's 5 latest announcements with headline, type,
release time (UTC) and ASX's own price-sensitive marker. It has no history, so the rules
below are set by judgement, not calibrated; every announcement seen is logged
(data/live/announcements/log.jsonl) so they can be calibrated later.

Rules (first match wins; regexes are case-insensitive, on the headline and the type):
  halt     trading halt / suspension: the stock is halted (oracle state HALTED, frozen price)
           until a resume announcement, or for at most HALT_MAX_HOURS as a safety net.
  resume   reinstatement / resumption: ends the halt, then a "major" window from its time.
  major    price sensitive and a deal, raise, guidance or impairment word.
  results  price sensitive and a results, report or dividend word.
  other    any other price-sensitive announcement.
  Not price sensitive and not halt/resume: ignored.
Effects while a window is open: the stock's sigma (so the price band and every bot's spread)
is multiplied by sigma_mult, and perp max leverage is capped at leverage_cap (phased in like
any leverage drop). Windows: released during continuous trading -> WINDOW_INTRADAY after
release; otherwise until WINDOW_AFTER_OPEN after the stock's next continuous open (the whole
overnight, when the fair-price model cannot know the news). Never shorter than WINDOW_INTRADAY.
"""
from datetime import timedelta

ANNOUNCEMENTS_URL = "https://asx.api.markitdigital.com/asx-research/1.0/companies/{code}/announcements"
USER_AGENT = "Mozilla/5.0 (asx-paper-market; local paper trading)"
FETCH_TIMEOUT_SECONDS = 10

# Polling: at most this many stocks per 5-second publisher tick (so a slow reply never holds up
# the fair price for long); a full round restarts every POLL_ROUND_MINUTES (top 50: 25 ticks of
# 2, about 2 minutes, so each stock is checked every 5 minutes).
POLL_MAX_PER_TICK = 2
POLL_ROUND_MINUTES = 5

WINDOW_INTRADAY = timedelta(hours=2)
WINDOW_AFTER_OPEN = timedelta(hours=1)
HALT_MAX_HOURS = 72

_DEAL = (r"takeover|scheme|merger|acqui|divest|demerger|placement|capital raising|entitlement|"
         r"purchase plan|\bspp\b|guidance|downgrade|upgrade|impairment|write.?down|profit warning|"
         r"strategic review|non.?binding|indicative|proposal|bidder|target.?s statement|offer")
_RESULTS = (r"result|half.?year|full.?year|first half|second half|\bh[12]\b|revenue|profit|"
            r"performance update|operating update|capital markets day|annual report|quarterly|appendix 4[cde]|\b4[cde]\b|earnings|"
            r"trading update|dividend|distribution|investor (day|presentation)|agm|production report")

# (name, regex, needs ASX price-sensitive marker, sigma multiplier, perp leverage cap)
RULES = [
    ("halt", r"trading halt|suspension from (official )?quotation|voluntary suspension|pause in trading",
     False, None, None),
    ("resume", r"reinstatement|resumption of trading|lifting of (the )?(trading halt|suspension)",
     False, 3.0, 3),
    ("major", _DEAL, True, 3.0, 3),
    ("results", _RESULTS, True, 2.0, 5),
    ("other", r".", True, 1.5, 5),
]
