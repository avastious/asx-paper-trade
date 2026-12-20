"""Phase 1 fetch status as the market sees it (fix after Phase 3).

Phase 1 (oracle/service.py) writes a "feed" block into latest.json: mode, last_ok (the
last tick in which any fetch succeeded), consecutive_errors, last_error, and "failures":
every driver ("kind": "driver") or ASX ticker ("kind": "daily") whose latest fetch failed,
with "since" (when its run of failures began). The market judges it by one rule:

  feed status (judged in live mode only; offline / replay output, and output without a
  "feed" block, are "offline" / "unknown" and change nothing)
    ok        nothing is failing
    degraded  something is failing, but a fetch succeeded less than FEED_FAILING_AFTER_MINUTES ago
    failing   no fetch has succeeded for FEED_FAILING_AFTER_MINUTES (or ever, with errors)
  per stock
    failing   the feed is failing, or the stock's own fetch has failed for FEED_FAILING_AFTER_MINUTES
    degraded  the stock's own fetch is failing, or a driver is failing while the stock's oracle
              is the model or a held model value
    ok        otherwise
  effects (engine/service.py): degraded -> sigma x FEED_DEGRADED_SIGMA_MULT, so the price band
  and the bots' spreads widen; failing -> as a stale oracle (bots pull, new orders refused,
  perp marks, funding samples and liquidations pause).
"""
import pandas as pd

from config.market import FEED_FAILING_AFTER_MINUTES
from config.perps import MODEL_ORACLE_SOURCES
from session.state import to_utc


def _ts(v):
    return None if v in (None, "") else to_utc(pd.Timestamp(v))


def feed_health(feed: dict | None, now, failing_after_minutes: float = FEED_FAILING_AFTER_MINUTES) -> dict:
    now = to_utc(now)
    if not isinstance(feed, dict):
        return {"status": "unknown", "reason": "no feed block in the oracle output", "failing": [], "failures": {}}
    mode = feed.get("mode")
    failures = feed.get("failures") or {}
    out = {"mode": mode, "last_ok": feed.get("last_ok"), "last_error": feed.get("last_error"),
           "last_error_at": feed.get("last_error_at"), "consecutive_errors": int(feed.get("consecutive_errors") or 0),
           "backoff_until": feed.get("backoff_until"), "failing": sorted(failures), "failures": failures}
    if mode != "live":
        return {**out, "status": "offline", "reason": f"Phase 1 mode {mode!r}: fetches are not judged"}
    last_ok = _ts(feed.get("last_ok"))
    age = None if last_ok is None else (now - last_ok).total_seconds() / 60
    out["last_ok_age_minutes"] = None if age is None else round(age, 1)
    errors = out["consecutive_errors"] > 0 or bool(failures)
    if not errors:
        return {**out, "status": "ok", "reason": None}
    if age is None or age >= failing_after_minutes:
        return {**out, "status": "failing",
                "reason": f"no successful fetch for {failing_after_minutes:g} minutes" if age is not None
                else "no successful fetch yet"}
    return {**out, "status": "degraded", "reason": "fetch errors: " + (", ".join(sorted(failures)) or "latest round")}


def ticker_feed_status(health: dict, ticker: str, source: str | None, now,
                       failing_after_minutes: float = FEED_FAILING_AFTER_MINUTES) -> str:
    status = health.get("status")
    if status == "failing":
        return "failing"
    if status not in ("ok", "degraded"):
        return "ok"
    failures = health.get("failures") or {}
    own = failures.get(ticker)
    if own is not None:
        since = _ts(own.get("since"))
        if since is not None and (to_utc(now) - since).total_seconds() / 60 >= failing_after_minutes:
            return "failing"
        return "degraded"
    if source in MODEL_ORACLE_SOURCES and any(f.get("kind") == "driver" for f in failures.values()):
        return "degraded"
    return "ok"
