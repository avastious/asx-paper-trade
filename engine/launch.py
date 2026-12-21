"""Start everything for the live chart: `uv run python -m engine.launch`.

Runs the Phase 1 fair-price service (oracle.service, http://127.0.0.1:8765/latest, with
announcements) and the paper market with perps and bots (engine.service with --demo-flow,
http://127.0.0.1:8766), then prints the chart address: http://127.0.0.1:8766/chart.
Ctrl+C stops both. Options: --no-demo-flow (no paper noise trader), --offline (cache only).
"""
import argparse
import subprocess
import sys
import time

from config.market import MARKET_HTTP_HOST, MARKET_HTTP_PORT


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-demo-flow", action="store_true", help="no paper noise trader")
    parser.add_argument("--offline", action="store_true", help="oracle from the cache only (no Yahoo, no announcements)")
    args = parser.parse_args()
    oracle = [sys.executable, "-m", "oracle.service"] + (["--offline"] if args.offline else [])
    market = [sys.executable, "-m", "engine.service"] + ([] if args.no_demo_flow else ["--demo-flow"])
    procs = [subprocess.Popen(oracle)]
    time.sleep(5)            # let the oracle publish its first latest.json
    procs.append(subprocess.Popen(market))
    print(f"\nLive chart: http://{MARKET_HTTP_HOST}:{MARKET_HTTP_PORT}/chart   (Ctrl+C stops everything)\n", flush=True)
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        print("a service stopped; stopping the other", flush=True)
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
