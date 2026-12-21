"""One-off download of the Phase 4 wider universe's history (free Yahoo data):
`uv run python -m ingest.universe --stage top50` (or asx200).

Only tickers with no file in data/ are downloaded (2 years of daily bars with dividends and
splits, and 730 days of hourly bars for new US-listing drivers); a cached file is never
re-downloaded. Requests are throttled. If Yahoo rate-limits, the run waits and retries once;
if it is still limited, it stops, keeps what it has and says so (no loop). Results are
written to data/universe_download_log.json.
"""
import argparse
import json
import time as _time

import pandas as pd

from config.universe import DAILY_PERIOD, HOURLY_PERIOD, UNIVERSES, US_LISTINGS
from ingest.yahoo import DATA_DIR, _cache_path, fetch_daily, fetch_hourly

LOG_FILE = DATA_DIR / "universe_download_log.json"
THROTTLE_SECONDS = 1.5
RATE_LIMIT_WAIT_SECONDS = 90


def _is_rate_limit(err: Exception) -> bool:
    text = f"{type(err).__name__} {err}".lower()
    return "ratelimit" in text or "rate limit" in text or "too many requests" in text or "429" in text


def download_missing(tickers, drivers=(), throttle: float = THROTTLE_SECONDS, wait: float = RATE_LIMIT_WAIT_SECONDS,
                     fetch_daily_fn=fetch_daily, fetch_hourly_fn=fetch_hourly, sleep=_time.sleep) -> dict:
    """Download what is not cached. Returns {"downloaded", "cached", "failed", "stopped"}."""
    jobs = [("daily", t) for t in tickers] + [("hourly", d) for d in drivers]
    out = {"downloaded": [], "cached": [], "failed": {}, "stopped": None}
    for i, (kind, name) in enumerate(jobs):
        if _cache_path(kind, name).exists():
            out["cached"].append(name)
            continue
        fn = (lambda: fetch_daily_fn(name, DAILY_PERIOD)) if kind == "daily" else (
            lambda: fetch_hourly_fn(name, HOURLY_PERIOD))
        for attempt in (1, 2):
            try:
                fn()
                out["downloaded"].append(name)
                break
            except Exception as err:  # noqa: BLE001
                if _is_rate_limit(err) and attempt == 1:
                    print(f"  rate-limited at {name}; waiting {wait:.0f}s", flush=True)
                    sleep(wait)
                    continue
                if _is_rate_limit(err):
                    out["stopped"] = f"Yahoo still rate-limiting at {name} after waiting; stopped with " \
                                     f"{len(jobs) - i} jobs left"
                    return out
                out["failed"][name] = f"{type(err).__name__}: {err}"[:200]
                break
        sleep(throttle)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stage", choices=sorted(UNIVERSES), default="top50")
    args = parser.parse_args()
    tickers = UNIVERSES[args.stage]
    drivers = sorted({US_LISTINGS[t] for t in tickers if t in US_LISTINGS})
    t0 = _time.time()
    res = download_missing(tickers, drivers)
    res["stage"], res["seconds"] = args.stage, round(_time.time() - t0)
    res["at"] = pd.Timestamp.now(tz="UTC").isoformat()
    log = json.loads(LOG_FILE.read_text(encoding="utf-8")) if LOG_FILE.exists() else []
    log.append(res)
    LOG_FILE.write_text(json.dumps(log, indent=1), encoding="utf-8")
    print(f"{args.stage}: downloaded {len(res['downloaded'])}, cached {len(res['cached'])}, "
          f"failed {len(res['failed'])} {res['failed'] or ''}, stopped: {res['stopped']}, {res['seconds']}s")


if __name__ == "__main__":
    main()
