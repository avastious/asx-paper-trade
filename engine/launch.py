"""Start everything for the live chart: `uv run python -m engine.launch`.

Runs the Phase 1 fair-price service (oracle.service, http://127.0.0.1:8765/latest, with
announcements) and the paper market with perps and bots (engine.service with --demo-flow,
http://127.0.0.1:8766), then prints the chart address: http://127.0.0.1:8766/chart.
Ctrl+C stops both. Options: --no-demo-flow (no paper noise trader), --offline (cache only),
--log FILE (append both services' output to FILE; used by the Windows auto-start,
scripts/install_autostart.ps1, which runs this with the windowless pythonw.exe).
If a service stops on its own it is started again after RESTART_DELAY_SECONDS (the other
keeps running); Ctrl+C stops both.
"""
import argparse
from pathlib import Path
import subprocess
import sys
import time

from config.market import MARKET_HTTP_HOST, MARKET_HTTP_PORT

RESTART_DELAY_SECONDS = 10


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-demo-flow", action="store_true", help="no paper noise trader")
    parser.add_argument("--offline", action="store_true", help="oracle from the cache only (no Yahoo, no announcements)")
    parser.add_argument("--log", type=Path, help="append both services' output to this file")
    args = parser.parse_args()
    out = None
    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        out = args.log.open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = out
        print(f"--- launch {time.strftime('%Y-%m-%dT%H:%M:%S%z')} ---", flush=True)
    oracle = [sys.executable, "-m", "oracle.service"] + (["--offline"] if args.offline else [])
    market = [sys.executable, "-m", "engine.service"] + ([] if args.no_demo_flow else ["--demo-flow"])
    kw = {} if out is None else {"stdout": out, "stderr": subprocess.STDOUT}
    procs = [subprocess.Popen(oracle, **kw)]
    time.sleep(5)            # let the oracle publish its first latest.json
    procs.append(subprocess.Popen(market, **kw))
    print(f"\nLive chart: http://{MARKET_HTTP_HOST}:{MARKET_HTTP_PORT}/chart   (Ctrl+C stops everything)\n", flush=True)
    cmds = [oracle, market]
    try:
        while True:
            time.sleep(1)
            for k, p in enumerate(procs):
                if p.poll() is not None:
                    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {cmds[k][2]} stopped (code {p.returncode}); "
                          f"restarting in {RESTART_DELAY_SECONDS} s", flush=True)
                    time.sleep(RESTART_DELAY_SECONDS)
                    procs[k] = subprocess.Popen(cmds[k], **kw)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
