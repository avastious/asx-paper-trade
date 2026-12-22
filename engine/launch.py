"""Start everything for the live site: `uv run python -m engine.launch`.

Runs the Phase 1 fair-price service (oracle.service, http://127.0.0.1:8765/latest, with
announcements) and the paper market with perps and bots (engine.service with --demo-flow,
http://127.0.0.1:8766), then prints the site address (trader page /trade, back end /chart).
Options: --no-demo-flow (no paper noise trader), --offline (cache only), --log FILE (append
both services' output to FILE; used by the Windows auto-start, scripts/install_autostart.ps1,
which runs this with the windowless pythonw.exe).

Cloud and other settings come from environment variables (config/runtime.py): the data
folder, a public gateway port (engine/gateway.py, which binds ASX_HTTP_HOST, e.g. 0.0.0.0,
while both services stay on 127.0.0.1), public mode, a first-boot download of missing Yahoo
history (ASX_BOOTSTRAP_CACHE=1), and the oracle watchdog. With none set it behaves as before.

Supervision: a service that stops is started again after RESTART_DELAY_SECONDS, doubling on
repeated failures up to MAX_RESTART_DELAY_SECONDS (reset once it has run STABLE_SECONDS); the
other keeps running. If the oracle's latest.json has not changed for ASX_ORACLE_RESTART_AFTER
seconds (default 600) the oracle is restarted. Ctrl+C or SIGTERM (docker stop, systemd) stops
both gracefully: on Linux/macOS each service gets SIGINT so it saves its state before exiting.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from config.runtime import RuntimeSettings, SettingsError, load

RESTART_DELAY_SECONDS = 10
MAX_RESTART_DELAY_SECONDS = 300
STABLE_SECONDS = 600
ORACLE_HEAD_START_SECONDS = 5        # let the oracle publish its first latest.json
STOP_GRACE_SECONDS = 20              # each service's time to save state after SIGINT
POSIX = os.name == "posix"


def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def log(msg: str) -> None:
    print(f"{_ts()} launch: {msg}", flush=True)


class Stopping(Exception):
    """SIGTERM arrived during the first-boot download."""


# --- commands ------------------------------------------------------------------------------

def build_commands(s: RuntimeSettings, python: str = sys.executable) -> dict[str, list[str]]:
    """The two service command lines for these settings (ports and, if moved, state folders)."""
    oracle = [python, "-m", "oracle.service", "--port", str(s.oracle_port)]
    if s.offline:
        oracle.append("--offline")
    market = [python, "-m", "engine.service", "--port", str(s.market_port)]
    if s.demo_flow:
        market.append("--demo-flow")
    if s.custom_data_dir:
        oracle += ["--out", str(s.live_dir)]
        market += ["--store", str(s.market_dir), "--oracle", str(s.oracle_file)]
    return {"oracle": oracle, "market": market}


def restart_delay(failures: int) -> float:
    """Seconds to wait before restart number `failures` (1, 2, ...) in a row."""
    return float(min(RESTART_DELAY_SECONDS * 2 ** max(failures - 1, 0), MAX_RESTART_DELAY_SECONDS))


def oracle_is_stale(oracle_file: Path, started_wall: float, now_wall: float, after: int) -> bool:
    """True if the oracle has run at least `after` s and latest.json is older than `after` s."""
    if after <= 0 or now_wall - started_wall < after:
        return False
    try:
        mtime = oracle_file.stat().st_mtime
    except OSError:
        return True
    return now_wall - max(mtime, started_wall) >= after


# --- first-boot data -----------------------------------------------------------------------

def missing_cache() -> tuple[list[str], list[str]]:
    """Live tickers without a cached daily file and drivers without a cached hourly file."""
    from config.live import LIVE_TICKERS
    from config.universe import LIVE_DRIVERS
    from ingest.yahoo import _cache_path
    return ([t for t in LIVE_TICKERS if not _cache_path("daily", t).exists()],
            [d for d in LIVE_DRIVERS if not _cache_path("hourly", d).exists()])


def ensure_cache(download=None, missing=missing_cache, stop: threading.Event | None = None) -> bool:
    """Download any missing history the live universe needs (free Yahoo, throttled).
    True if nothing is missing afterwards. Raises Stopping between two downloads once `stop`
    is set, so a stop does not wait minutes for the rest."""
    tickers, drivers = missing()
    if not tickers and not drivers:
        return True
    if download is None:
        from ingest.universe import download_missing as download
    log(f"downloading missing history: {len(tickers)} stocks, {len(drivers)} drivers (free Yahoo, throttled)")
    kw = {}
    if stop is not None:
        def sleep(seconds: float) -> None:
            if stop.wait(seconds):
                raise Stopping
        kw["sleep"] = sleep
    res = download(tickers, drivers, **kw)
    log(f"history download: downloaded {len(res.get('downloaded', []))}, failed {len(res.get('failed', {}))}, "
        f"stopped: {res.get('stopped')}")
    tickers, drivers = missing()
    if tickers or drivers:
        log(f"still missing: {(tickers + drivers)[:10]}{' ...' if len(tickers) + len(drivers) > 10 else ''}")
    return not tickers and not drivers


# --- supervision ---------------------------------------------------------------------------

class Supervisor:
    """Keeps the named services running; non-blocking restarts with backoff."""

    def __init__(self, cmds: dict[str, list[str]], popen=subprocess.Popen, popen_kw: dict | None = None,
                 clock=time.monotonic, wall=time.time, pre_start: dict | None = None):
        self.cmds, self.popen, self.kw = cmds, popen, dict(popen_kw or {})
        if POSIX:
            self.kw.setdefault("start_new_session", True)   # Ctrl+C reaches only us; we forward it once
        self.clock, self.wall = clock, wall
        self.pre_start = pre_start or {}
        self.procs: dict[str, subprocess.Popen | None] = {n: None for n in cmds}
        self.started: dict[str, float] = {}
        self.started_wall: dict[str, float] = {}
        self.failures: dict[str, int] = {n: 0 for n in cmds}
        self.restart_at: dict[str, float | None] = {n: None for n in cmds}

    def start(self, name: str) -> None:
        hook = self.pre_start.get(name)
        if hook is not None:
            hook()
        self.procs[name] = self.popen(self.cmds[name], **self.kw)
        self.started[name], self.started_wall[name] = self.clock(), self.wall()
        self.restart_at[name] = None

    def poll(self) -> None:
        """One supervision step: schedule or perform restarts of stopped services."""
        now = self.clock()
        for name, p in self.procs.items():
            if p is None or p.poll() is None:
                continue
            if self.restart_at[name] is None:
                ran = now - self.started.get(name, now)
                self.failures[name] = 1 if ran >= STABLE_SECONDS else self.failures[name] + 1
                delay = restart_delay(self.failures[name])
                log(f"{name} stopped (code {p.returncode}) after {ran:.0f} s; restarting in {delay:.0f} s")
                self.restart_at[name] = now + delay
            elif now >= self.restart_at[name]:
                self.start(name)

    def watch_oracle(self, oracle_file: Path, after: int) -> None:
        p = self.procs.get("oracle")
        if p is None or p.poll() is not None:
            return
        if oracle_is_stale(oracle_file, self.started_wall["oracle"], self.wall(), after):
            log(f"oracle has not published {oracle_file.name} for {after} s; restarting it")
            stop_process(p)

    def stop_all(self) -> None:
        live = [p for p in self.procs.values() if p is not None and p.poll() is None]
        for p in live:
            _signal_stop(p)
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        for p in live:
            try:
                p.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()


def _signal_stop(p) -> None:
    try:
        if POSIX:
            p.send_signal(signal.SIGINT)   # the services save state on KeyboardInterrupt
        else:
            p.terminate()                  # Windows: as before
    except OSError:
        pass


def stop_process(p) -> None:
    _signal_stop(p)
    try:
        p.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        p.kill()


# --- main ----------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-demo-flow", action="store_true", help="no paper noise trader")
    parser.add_argument("--offline", action="store_true", help="oracle from the cache only (no Yahoo, no announcements)")
    parser.add_argument("--log", type=Path, help="append both services' output to this file")
    args = parser.parse_args(argv)
    try:
        s = load()
    except SettingsError as err:
        sys.exit(f"launch: {err}")
    if args.no_demo_flow:
        s = replace(s, demo_flow=False)
    if args.offline:
        s = replace(s, offline=True)
    if args.log is not None:
        s = replace(s, log_file=args.log)

    out = None
    if s.log_file is not None:
        s.log_file.parent.mkdir(parents=True, exist_ok=True)
        out = s.log_file.open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = out
        print(f"--- launch {_ts()} ---", flush=True)
    if s.custom_data_dir:
        from ingest.yahoo import DATA_DIR
        s.data_dir.mkdir(parents=True, exist_ok=True)
        log(f"state in {s.data_dir}; the Yahoo history cache stays in {DATA_DIR}")

    stop = threading.Event()

    def _on_term(signum, frame):  # noqa: ARG001
        stop.set()
    signal.signal(signal.SIGTERM, _on_term)

    pre = {}
    if s.bootstrap_cache and not s.offline:
        pre["oracle"] = lambda: ensure_cache(stop=stop)
    kw = {} if out is None else {"stdout": out, "stderr": subprocess.STDOUT}
    sup = Supervisor(build_commands(s), popen_kw=kw, pre_start=pre)
    gateway = None
    try:
        # The gateway first: a first boot can download for minutes, and meanwhile the site
        # answers "starting" instead of refusing connections.
        if s.gateway:
            from engine.gateway import start_gateway
            gateway = start_gateway(s)
            log(f"public gateway on {s.http_host}:{s.public_port} -> market 127.0.0.1:{s.market_port}"
                f" (public mode {'on' if s.public_mode else 'off'})")
        sup.start("oracle")
        if not stop.wait(ORACLE_HEAD_START_SECONDS):
            sup.start("market")
        site = s.site_url()
        print(f"\nTrader page: {site}/trade   Back end: {site}/chart   (Ctrl+C stops everything)\n", flush=True)
        while not stop.is_set():
            stop.wait(1)
            sup.poll()
            sup.watch_oracle(s.oracle_file, s.oracle_restart_after)
        log("SIGTERM: stopping")
    except Stopping:
        log("SIGTERM: stopping (history download not finished; it resumes at the next start)")
    except KeyboardInterrupt:
        log("Ctrl+C: stopping")
    finally:
        if gateway is not None:
            gateway.shutdown()
        sup.stop_all()


if __name__ == "__main__":
    main()
