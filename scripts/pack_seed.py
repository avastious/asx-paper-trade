"""Pack this PC's data cache (and optionally the live state) into one file for a cloud VM:
`uv run python scripts/pack_seed.py [--with-state] [--out seed.tar.gz]`.

Why: a first cloud boot can download the history itself (ASX_BOOTSTRAP_CACHE=1), but Yahoo
often rate-limits data-centre addresses, and the nowcast's 5-minute files and Hyperliquid
history only grow while a service runs. Copying the cache over makes the first boot quick.

Packs data/*.csv (daily, hourly, 5-minute and Hyperliquid caches) and, with --with-state,
data/live and data/market (paper accounts, positions, trade logs, models) so the cloud site
continues where this PC left off. Never packs replays, simulations, logs or *.corrupt-* files.
Stop the local services first if you pack the state, so the files are not mid-write
(they are written atomically, so a copy is still readable, just possibly a few seconds old).

On the VM: `tar -xzf seed.tar.gz -C /opt/asx-perps/data` (deploy/oracle-cloud.md, step 6).
"""
from __future__ import annotations

import argparse
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE_DIRS = ("live", "market")
SKIP_PARTS = {"logs", "replay", "sim", "__pycache__"}


def seed_files(data_dir: Path, with_state: bool) -> list[Path]:
    """Files to pack, relative to `data_dir`, sorted."""
    out = [p.relative_to(data_dir) for p in data_dir.glob("*.csv") if p.is_file()]
    if with_state:
        for d in STATE_DIRS:
            for p in (data_dir / d).rglob("*"):
                rel = p.relative_to(data_dir)
                if p.is_file() and not SKIP_PARTS & set(rel.parts) and ".corrupt-" not in p.name:
                    out.append(rel)
    return sorted(out)


def pack(data_dir: Path, out: Path, with_state: bool) -> tuple[int, int]:
    files = seed_files(data_dir, with_state)
    with tarfile.open(out, "w:gz") as tar:
        for rel in files:
            tar.add(data_dir / rel, arcname=rel.as_posix(), recursive=False)
    return len(files), out.stat().st_size


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--with-state", action="store_true", help="also pack data/live and data/market")
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--out", type=Path, default=ROOT / "seed.tar.gz")
    args = parser.parse_args(argv)
    if not args.data.is_dir():
        sys.exit(f"no data folder at {args.data}")
    n, size = pack(args.data, args.out, args.with_state)
    print(f"packed {n} files, {size / 1e6:.1f} MB -> {args.out}")


if __name__ == "__main__":
    main()
