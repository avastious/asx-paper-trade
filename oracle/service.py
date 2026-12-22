"""Local fair-price publisher: `uv run python -m oracle.service [--once | --replay-from-cache START END]`.

Runs 24/7 on this machine. Every minute it fetches what is due (new hourly driver
bars, delayed ASX quotes during the session, the final daily bars after the close),
computes every ticker's fair price / oracle price (oracle/engine.py) and publishes:
  <out>/latest.json             the latest values (also at http://127.0.0.1:8765/latest)
  <out>/history/YYYY-MM-DD.jsonl append-only history (Sydney date), every 5 minutes,
                                at every live mark (22:01, 07:01, 08:01, 09:50, 09:59)
                                and on every state change
  <out>/models/models_D.json    the models fitted for target session D
<out> is data/live for the live service and data/replay for cache replays.

Yahoo hiccups: a failed fetch keeps the last good data; the output carries the
feed status and per-driver staleness flags. feed.failures lists every driver or
ticker whose latest fetch failed, with when its failures began ("since"), and is
cleared name by name on success; the market judges it (engine/feed.py). After 3
failed ticks in a row the service backs off for 15 minutes instead of retrying
every minute.
Halts: list tickers in <out>/halted.json (e.g. ["BHP.AX"]) to freeze them at the
last published value; remove them to resume.
Announcements (Phase 4, live mode only; --no-announcements to skip): the free ASX
announcements endpoint is polled a few stocks a minute (ingest/announcements.py). A trading
halt announcement halts the stock as halted.json does, until a reinstatement; a
price-sensitive one puts an "announcement" flag on the stock's record, which the market
uses to widen its band and spreads and cap perp leverage. Kept in <out>/announcements/.
Daytime nowcast (live mode; --no-nowcast to skip): the free ASX price is ~20 minutes late, so
in the continuous session the oracle carries it forward to now with live drivers (Hyperliquid
Nikkei, KOSPI, copper; Yahoo ES=F and AUD/USD), source "asx_nowcast" (oracle/nowcast.py).
Overnight and weekend drivers (live mode, config XYZ_OVERNIGHT_DRIVERS): Hyperliquid's 24/7
trade.xyz perps (S&P 500, copper, gold, oil) replace the matching Yahoo futures in the overnight
model: their mids are read every tick (one request, shared with the nowcast) and their hourly
bars refreshed with the Yahoo drivers (cached in data/hl1h_*.csv). A failure falls back to Yahoo.
"""
import argparse
import json
import threading
import time as _time
from datetime import date, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

from config.live import (
    ASX_FREE_DELAY_MINUTES, DAILY_FETCH_MAX_PER_TICK, HISTORY_EVERY_MINUTES, HTTP_HOST, HTTP_PORT, LIVE_RIDGE_ALPHAS, LIVE_TICKERS,
    MARK_WINDOW_SECONDS, NOWCAST_YAHOO_EVERY_SECONDS, OPEN_SCHEDULE, SERVICE_TICK_SECONDS,
    XYZ_HOURLY_FETCH_DAYS, XYZ_OVERNIGHT_DRIVERS,
)
from config.universe import LIVE_DRIVERS
from ingest.live import IncrementalUpdater, YahooFetcher, daily_due, drivers_due, latest_final_session
from ingest.announcements import AnnouncementWatcher
from ingest.durable import read_json, write_json
from ingest.hyperliquid import XYZ_DRIVERS, _post as _hl_post, fetch_hourly_xyz
from oracle.nowcast import Nowcaster, fetch_live_drivers, fit_inputs
from ingest.yahoo import DATA_DIR
from oracle.engine import FairPrice, FairPriceEngine
from oracle.marketdata import MarketData
from session.state import SYDNEY, live_mark_instants, prev_trading_day, sydney_date, to_utc

LIVE_DIR = DATA_DIR / "live"
REPLAY_DIR = DATA_DIR / "replay"
BACKOFF_AFTER_ERRORS = 3
BACKOFF = pd.Timedelta(minutes=15)
MARK_WINDOW = pd.Timedelta(seconds=MARK_WINDOW_SECONDS)
HISTORY_FIELDS = [
    "now", "ticker", "state", "oracle_source", "oracle_price", "delayed", "target_session", "model_label", "model_weights",
    "fair_price", "band_lo", "band_hi", "r_hat", "anchor_session", "anchor_close", "anchor_close_adj",
    "anchor_provisional", "dividend", "flags", "delayed_price",
]


def _iso(ts) -> str | None:
    return None if ts is None else to_utc(ts).isoformat()


def _write_json_atomic(path: Path, obj) -> None:
    write_json(path, obj, indent=1)


def mark_label(fp: FairPrice, now: pd.Timestamp) -> str | None:
    """The live mark this evaluation stands for, if `now` is within one tick after it."""
    if fp.target_session is None:
        return None
    for label, mark in live_mark_instants(fp.target_session, prev_trading_day(fp.target_session)).items():
        if mark <= now < mark + MARK_WINDOW:
            return label
    return None


def previous_nowcasts(path: Path) -> dict[str, tuple[float, pd.Timestamp]]:
    """Nowcast prices from the last latest.json written (before a restart), for the hold while
    the models are refitted. Unreadable or missing file: nothing to hold."""
    try:
        d = read_json(path)
        t = pd.Timestamp(d["generated_at"])
        return {r["ticker"]: (float(r["oracle_price"]), t) for r in d["prices"]
                if r.get("oracle_source") == "asx_nowcast" and r.get("oracle_price")}
    except Exception:  # noqa: BLE001 - no hold; the delayed price is used as before
        return {}


class XyzSource:
    """Network access to Hyperliquid's free, keyless trade.xyz data (read only)."""

    def __init__(self, data_dir: Path = DATA_DIR, days: int = XYZ_HOURLY_FETCH_DAYS):
        self.data_dir, self.days = Path(data_dir), days

    def hourly(self, coin: str, now) -> pd.DataFrame:
        return fetch_hourly_xyz(coin, now=now, days=self.days, data_dir=self.data_dir)

    def mids(self) -> dict:
        return _hl_post({"type": "allMids", "dex": "xyz"})


class Publisher:
    def __init__(
        self,
        data: MarketData,
        out_dir: Path = LIVE_DIR,
        tickers=LIVE_TICKERS,
        alphas=LIVE_RIDGE_ALPHAS,
        schedule: str = OPEN_SCHEDULE,
        fetcher=None,
        cache_dir: Path = DATA_DIR,
        history_every_minutes: float = HISTORY_EVERY_MINUTES,
        replay: bool = False,
        drivers=LIVE_DRIVERS,
        announcements=None,
        nowcast: bool = False,
        xyz_source=None,
    ):
        self.out_dir = Path(out_dir)
        self.engine = FairPriceEngine(data, tickers, alphas, schedule, model_dir=self.out_dir / "models")
        self.updater = IncrementalUpdater(fetcher, cache_dir, schedule) if fetcher is not None else None
        self.drivers = [d for d in drivers if d in data.hourly]
        self.history_every = pd.Timedelta(minutes=history_every_minutes)
        self.replay = replay
        self.feed = {"mode": "replay" if replay else ("live" if fetcher is not None else "offline"),
                     "last_ok": None, "last_error": None, "last_error_at": None, "consecutive_errors": 0,
                     "last_driver_fetch": None, "last_daily_fetch": None, "backoff_until": None,
                     "failures": {}}
        self._last_driver_fetch = None
        self._last_daily_fetch = None
        self._final_attempts: dict = {}
        self._daily_queue: list[str] = []          # tickers left in the current daily/quote round
        self.announcements = announcements     # AnnouncementWatcher or None
        self.nowcast_status = {"enabled": bool(nowcast), "fitted_for": None, "models": 0, "fitting": False,
                               "last_driver_sample": None, "error": None}
        if nowcast:
            self.engine.nowcaster = Nowcaster()
            self.engine.nowcast_hold = previous_nowcasts(self.out_dir / "latest.json")
        self.ann_active: dict = {}
        self.last_published: dict[str, float] = {}
        self.marks_done: set[tuple] = set()      # (ticker, target session, mark) already labelled
        self._last_yahoo_drivers = None
        self.xyz_source = xyz_source           # XyzSource (live) or None
        self._mids: dict | None = None         # this tick's xyz mids
        self.xyz_status = {"enabled": xyz_source is not None, "coins": XYZ_DRIVERS, "last_mids_ok": None,
                           "last_hourly_ok": None, "error": None, "error_at": None}
        self.last_state: dict[str, str] = {}
        self.last_history_at: pd.Timestamp | None = None

    @property
    def data(self) -> MarketData:
        return self.engine.data

    # --- fetching -------------------------------------------------------------------

    def _have_latest_final(self, now: pd.Timestamp) -> bool:
        day = latest_final_session(now, "", self.engine.schedule)
        if self._final_attempts.get(day, 0) >= 6:  # Yahoo has no bar for some ticker: stop asking
            return True
        return all(day in self.data.daily[tk].index for tk in self.engine.tickers)

    def _record_error(self, now: pd.Timestamp, err: Exception, name: str | None = None, kind: str = "") -> None:
        msg = f"{type(err).__name__}: {err}"[:300]
        self.feed["last_error"] = msg
        self.feed["last_error_at"] = _iso(now)
        if name is not None:
            prev = self.feed["failures"].get(name)
            self.feed["failures"][name] = {"kind": kind, "since": prev["since"] if prev else _iso(now),
                                           "last_error_at": _iso(now), "error": msg}

    def _record_ok(self, name: str) -> None:
        self.feed["failures"].pop(name, None)

    def _fetch(self, now: pd.Timestamp) -> None:
        backoff = self.feed["backoff_until"]
        if backoff is not None and now < pd.Timestamp(backoff):
            return
        errors = attempts = 0
        if drivers_due(now, self._last_driver_fetch):
            self._last_driver_fetch = now
            self.feed["last_driver_fetch"] = _iso(now)
            for name in self.drivers:
                attempts += 1
                try:
                    self.data.hourly[name] = self.updater.update_hourly(name, now)
                    self._record_ok(name)
                except Exception as err:  # noqa: BLE001 - any Yahoo failure keeps the last good data
                    errors += 1
                    self._record_error(now, err, name, "driver")
            if self.xyz_source is not None:
                for coin in XYZ_DRIVERS.values():
                    try:
                        self.data.xyz[coin] = self.xyz_source.hourly(coin, now)
                        self.xyz_status["last_hourly_ok"] = _iso(now)
                    except Exception as err:  # noqa: BLE001 - keep the cached bars; mids or Yahoo cover
                        self._xyz_error(now, f"hourly {coin}", err)
        if not self._daily_queue and daily_due(now, self._last_daily_fetch, self._have_latest_final(now),
                                               self.engine.schedule):
            self._last_daily_fetch = now
            self.feed["last_daily_fetch"] = _iso(now)
            day = latest_final_session(now, "", self.engine.schedule)
            self._final_attempts[day] = self._final_attempts.get(day, 0) + 1
            self._daily_queue = list(self.engine.tickers)
        if self._daily_queue:
            batch, self._daily_queue = (self._daily_queue[:DAILY_FETCH_MAX_PER_TICK],
                                        self._daily_queue[DAILY_FETCH_MAX_PER_TICK:])
            for tk in batch:
                attempts += 1
                try:
                    bars, quote = self.updater.update_daily(tk, now)
                    if len(bars):
                        self.data.daily[tk] = bars
                    if quote is not None:
                        self.engine.quotes[tk] = quote
                        if self.engine.nowcaster is not None:
                            self.engine.nowcaster.observe_quote(tk, quote.as_of, quote.price)
                    elif tk in self.engine.quotes and self.engine.quotes[tk].session_date != sydney_date(now):
                        del self.engine.quotes[tk]
                    self._record_ok(tk)
                except Exception as err:  # noqa: BLE001
                    errors += 1
                    self._record_error(now, err, tk, "daily")
        if attempts == 0:
            return
        if errors < attempts:
            self.feed["last_ok"] = _iso(now)
        if errors:
            self.feed["consecutive_errors"] += 1
            if self.feed["consecutive_errors"] >= BACKOFF_AFTER_ERRORS:
                self.feed["backoff_until"] = _iso(now + BACKOFF)
        else:
            self.feed["consecutive_errors"] = 0
            self.feed["backoff_until"] = None

    # --- publishing -------------------------------------------------------------------

    def _nowcast_step(self, now) -> None:
        """Live: refit once per Sydney day (background thread), sample live drivers every tick."""
        nc, st = self.engine.nowcaster, self.nowcast_status
        day = sydney_date(now)
        if nc.fitted_for != day and not st["fitting"]:
            st["fitting"] = True
            stocks = [t for t in self.engine.tickers if not t.startswith("^")]

            def run():
                try:
                    st["models"] = nc.fit(day, *fit_inputs(stocks))
                    st["fitted_for"] = day.isoformat()
                except Exception as err:  # noqa: BLE001 - keep the delayed price
                    st["error"] = f"fit: {type(err).__name__}: {err}"[:200]
                    nc.fitted_for = day
                finally:
                    st["fitting"] = False
            threading.Thread(target=run, daemon=True).start()
        yahoo = (self._last_yahoo_drivers is None
                 or now - self._last_yahoo_drivers >= pd.Timedelta(seconds=NOWCAST_YAHOO_EVERY_SECONDS))
        try:
            nc.observe_drivers(fetch_live_drivers(now, yahoo=yahoo, mids=self._mids))
            if yahoo:
                self._last_yahoo_drivers = now
            st["last_driver_sample"] = _iso(now)
        except Exception as err:  # noqa: BLE001 - stale drivers: predict() falls back
            st["error"] = f"drivers: {type(err).__name__}: {err}"[:200]

    def _xyz_mids(self, now) -> None:
        """Live xyz mids every tick, stamped now, for the overnight model (and shared with the nowcast)."""
        try:
            self._mids = self.xyz_source.mids()
            self.data.add_xyz_mids({c: self._mids[c] for c in XYZ_DRIVERS.values() if c in self._mids}, now)
            self.xyz_status["last_mids_ok"] = _iso(now)
        except Exception as err:  # noqa: BLE001 - stale xyz falls back to Yahoo in the model
            self._mids = None
            self._xyz_error(now, "mids", err)

    def _xyz_error(self, now, what: str, err: Exception) -> None:
        # Kept out of feed.failures: the model falls back to Yahoo, so the market need not degrade.
        self.xyz_status["error"] = f"{what}: {type(err).__name__}: {err}"[:200]
        self.xyz_status["error_at"] = _iso(now)

    def _halted(self) -> set[str]:
        path = self.out_dir / "halted.json"
        if not path.exists():
            return set()
        try:
            return set(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError):
            return set()

    def tick(self, now) -> dict[str, FairPrice]:
        now = to_utc(now)
        if self.updater is not None:
            self._fetch(now)
        self._mids = None
        if self.xyz_source is not None:
            self._xyz_mids(now)
        if self.engine.nowcaster is not None and self.updater is not None:
            self._nowcast_step(now)
        halted = self._halted()
        self.ann_active = {}
        if self.announcements is not None:
            if self.updater is not None:
                self.announcements.poll(now)
            ann_halted, self.ann_active = self.announcements.state(now)
            halted |= ann_halted & set(self.engine.tickers)
        self.engine.halted = halted
        self.engine.frozen = {tk: self.last_published[tk] for tk in halted if tk in self.last_published}
        results = self.engine.compute(now)
        marks = {}
        for tk, fp in results.items():        # each live mark is labelled once, on its first tick
            label = mark_label(fp, now)
            key = (tk, fp.target_session, label)
            marks[tk] = None if label is None or key in self.marks_done else label
            if marks[tk] is not None:
                self.marks_done.add(key)
        self._write_latest(now, results, marks)
        changed = any(self.last_state.get(tk) != fp.state.value for tk, fp in results.items())
        periodic = self.last_history_at is None or now - self.last_history_at >= self.history_every
        if periodic or changed or any(marks.values()):
            self._append_history(now, results, marks)
            self.last_history_at = now if periodic else self.last_history_at
        for tk, fp in results.items():
            self.last_state[tk] = fp.state.value
            if fp.oracle_price is not None and tk not in halted:
                self.last_published[tk] = fp.oracle_price
            if fp.oracle_source == "asx_nowcast":
                self.engine.nowcast_hold[tk] = (fp.oracle_price, now)
        return results

    def _write_latest(self, now, results, marks) -> None:
        payload = {
            "generated_at": _iso(now),
            "wall_clock_utc": _iso(pd.Timestamp.now(tz="UTC")),
            "mode": self.feed["mode"],
            "open_schedule": self.engine.schedule,
            "asx_daytime_prices": f"delayed about {ASX_FREE_DELAY_MINUTES} minutes (free Yahoo data)",
            "feed": self.feed,
            "nowcast": self.nowcast_status,
            "xyz_drivers": self.xyz_status,
            "announcements": None if self.announcements is None else {
                **self.announcements.status, "active": len(self.ann_active),
                "halted": sorted(t for t in self.engine.halted)},
            "prices": [{**fp.to_dict(), "mark": marks[tk],
                        "announcement": self.ann_active[tk].to_dict() if tk in self.ann_active else None}
                       for tk, fp in results.items()],
        }
        _write_json_atomic(self.out_dir / "latest.json", payload)

    def _append_history(self, now, results, marks) -> None:
        path = self.out_dir / "history" / f"{now.tz_convert(SYDNEY).date().isoformat()}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for tk, fp in results.items():
                d = fp.to_dict()
                rec = {k: d[k] for k in HISTORY_FIELDS}
                rec["stale_any"] = any(bool(v) for v in d["stale"].values())
                rec["mark"] = marks[tk]
                rec["replay"] = self.replay
                rec["announcement"] = self.ann_active[tk].rule if tk in self.ann_active else None
                f.write(json.dumps(rec) + "\n")


# --- HTTP ---------------------------------------------------------------------------------

def start_http_server(out_dir: Path, host: str = HTTP_HOST, port: int = HTTP_PORT) -> ThreadingHTTPServer:
    """Serve <out_dir>/latest.json read-only on localhost: /latest, /health, /history?date=YYYY-MM-DD."""
    out_dir = Path(out_dir)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            latest_path = out_dir / "latest.json"
            if url.path in ("/", "/latest", "/health"):
                if not latest_path.exists():
                    return self._send(503, {"error": "nothing published yet"})
                latest = json.loads(latest_path.read_text(encoding="utf-8"))
                if url.path == "/health":
                    return self._send(200, {k: latest[k] for k in ("generated_at", "mode", "feed")})
                return self._send(200, latest)
            if url.path == "/history":
                day = parse_qs(url.query).get("date", [None])[0]
                try:
                    day = date.fromisoformat(day).isoformat()
                except (TypeError, ValueError):
                    return self._send(400, {"error": "use /history?date=YYYY-MM-DD (Sydney date)"})
                path = out_dir / "history" / f"{day}.jsonl"
                lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
                return self._send(200, [json.loads(x) for x in lines])
            return self._send(404, {"error": "endpoints: /latest, /health, /history?date=YYYY-MM-DD"})

        def log_message(self, *args):  # keep the console quiet
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- modes ---------------------------------------------------------------------------------

def _sydney_midnight(day: date) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(day, time(0), tzinfo=SYDNEY)).tz_convert("UTC")


def replay(data: MarketData, start: date, end: date, out_dir: Path = REPLAY_DIR, step_minutes: int = 15,
           tickers=LIVE_TICKERS, alphas=LIVE_RIDGE_ALPHAS, schedule: str = OPEN_SCHEDULE) -> Publisher:
    """Run the live path over cached data for Sydney dates [start, end], every `step_minutes`
    and at every live mark, writing history to `out_dir`. No network."""
    out_dir = Path(out_dir)
    lo, hi = _sydney_midnight(start), _sydney_midnight(end + timedelta(days=1))
    for d in pd.date_range(start, end, freq="D"):  # replay output for these dates is regenerated
        (out_dir / "history" / f"{d.date().isoformat()}.jsonl").unlink(missing_ok=True)
    instants = set(pd.date_range(lo, hi, freq=f"{step_minutes}min", inclusive="left"))
    d = start
    while d <= end + timedelta(days=4):
        try:
            for mark in live_mark_instants(d, prev_trading_day(d)).values():
                if lo <= mark < hi:
                    instants.add(mark)
        except ValueError:
            pass
        d += timedelta(days=1)
    pub = Publisher(data, out_dir=out_dir, tickers=tickers, alphas=alphas, schedule=schedule,
                    history_every_minutes=step_minutes, replay=True)
    for now in sorted(instants):
        pub.tick(now)
    return pub


def _summary(results: dict[str, FairPrice]) -> str:
    rows = ["ticker   state            source                    price      band_lo    band_hi   target      flags"]
    for tk, fp in results.items():
        f = lambda v: "      -   " if v is None else f"{v:10.3f}"  # noqa: E731
        rows.append(f"{tk:8} {fp.state.value:16} {fp.oracle_source:24} {f(fp.oracle_price)} {f(fp.band_lo)} "
                    f"{f(fp.band_hi)}  {fp.target_session or '-'}  {','.join(fp.flags)[:60]}")
    return "\n".join(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="one tick, print a summary, exit")
    parser.add_argument("--at", help="with --once: evaluate at this tz-aware instant (implies --offline)")
    parser.add_argument("--offline", action="store_true", help="never touch the network (cache only)")
    parser.add_argument("--replay-from-cache", nargs=2, metavar=("START", "END"),
                        help="replay Sydney dates START..END (YYYY-MM-DD) from the cache into data/replay")
    parser.add_argument("--step-minutes", type=int, default=15, help="replay step (default 15)")
    parser.add_argument("--schedule", choices=["single", "staggered"], default=OPEN_SCHEDULE)
    parser.add_argument("--out", type=Path, default=None, help="output folder (default data/live or data/replay)")
    parser.add_argument("--no-http", action="store_true", help="do not start the local HTTP endpoint")
    parser.add_argument("--port", type=int, default=HTTP_PORT)
    parser.add_argument("--no-announcements", action="store_true", help="do not poll ASX announcements")
    parser.add_argument("--no-nowcast", action="store_true", help="daytime oracle = the delayed price, not the nowcast")
    args = parser.parse_args()

    if args.replay_from_cache:
        start, end = (date.fromisoformat(x) for x in args.replay_from_cache)
        t0 = _time.time()
        pub = replay(MarketData.from_cache(), start, end, args.out or REPLAY_DIR, args.step_minutes,
                     schedule=args.schedule)
        print(f"replayed {start}..{end} in {_time.time() - t0:.0f}s -> {pub.out_dir}")
        return

    offline = args.offline or args.at is not None
    out_dir = args.out or LIVE_DIR
    watcher = None if (offline or args.no_announcements) else AnnouncementWatcher(
        [t for t in LIVE_TICKERS if not t.startswith("^")], store=Path(out_dir) / "announcements")
    pub = Publisher(MarketData.from_cache(), out_dir=out_dir, schedule=args.schedule,
                    fetcher=None if offline else YahooFetcher(), announcements=watcher,
                    nowcast=not (offline or args.no_nowcast),
                    xyz_source=None if (offline or not XYZ_OVERNIGHT_DRIVERS) else XyzSource())
    if args.once:
        now = to_utc(pd.Timestamp(args.at)) if args.at else pd.Timestamp.now(tz="UTC")
        results = pub.tick(now)
        print(f"{_iso(now)} ({now.tz_convert(SYDNEY):%a %Y-%m-%d %H:%M %Z})  feed={pub.feed['mode']} "
              f"last_error={pub.feed['last_error']}")
        print(_summary(results))
        print(f"-> {out_dir / 'latest.json'}")
        return

    server = None if args.no_http else start_http_server(out_dir, port=args.port)
    if server is not None:
        print(f"serving http://{HTTP_HOST}:{server.server_address[1]}/latest")
    try:
        while True:
            now = pd.Timestamp.now(tz="UTC")
            pub.tick(now)
            nxt = now.floor(f"{SERVICE_TICK_SECONDS}s") + pd.Timedelta(seconds=SERVICE_TICK_SECONDS)
            _time.sleep(max(0.5, (nxt - pd.Timestamp.now(tz="UTC")).total_seconds() + 0.2))
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    main()
