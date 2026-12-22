"""Shrink old day logs without losing anything.

Trade logs (YYYY-MM-DD.jsonl) and chart samples (YYYY-MM-DD.csv) grow by about 40 MB a day and
gzip to about a tenth. Files dated more than COMPRESS_AFTER_DAYS ago become <name>.gz, which
is read back and compared before the plain file goes. No log is ever dropped (2026-12-22: at
about 1.5 GB a year there is no need). Only files named exactly by a date are touched, so
state, account keys and backups are safe. Read one with gzip.open or `zcat`.
"""
import gzip
import hashlib
import os
import re
import shutil
import threading
from datetime import date
from pathlib import Path

import pandas as pd

COMPRESS_AFTER_DAYS = 7          # the service reads back at most two days, so a week is plenty
CHECK_EVERY_HOURS = 6
_DAY_LOG = re.compile(r"(\d{4}-\d{2}-\d{2})\.(?:jsonl|csv)")


def _digest(f) -> str:
    h = hashlib.sha256()
    while chunk := f.read(1 << 20):
        h.update(chunk)
    return h.hexdigest()


def _same(plain: Path, packed: Path) -> bool:
    try:
        with plain.open("rb") as a, gzip.open(packed, "rb") as b:
            return _digest(a) == _digest(b)
    except (OSError, EOFError):
        return False


def compress(path: Path) -> bool:
    """Replace `path` by a verified <path>.gz. False (nothing removed) if it cannot be verified."""
    out = path.with_name(path.name + ".gz")
    if not out.exists():
        tmp = path.with_name(path.name + ".gz.tmp")
        with path.open("rb") as src, tmp.open("wb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, out)
    if not _same(path, out):
        return False
    path.unlink()
    return True


def compress_old(dirs, now, after_days: int = COMPRESS_AFTER_DAYS) -> list[Path]:
    """Compress the day logs in `dirs` dated more than `after_days` before `now`. Returns those done."""
    today = pd.Timestamp(now).tz_convert("UTC").date()
    done = []
    for d in map(Path, dirs):
        for path in sorted(d.iterdir()) if d.is_dir() else []:
            m = _DAY_LOG.fullmatch(path.name)
            try:
                old = m is not None and (today - date.fromisoformat(m[1])).days > after_days
                if old and compress(path):
                    done.append(path)
                elif old:
                    print(f"WARNING: {path} kept: its .gz does not match", flush=True)
            except (OSError, ValueError) as err:       # locked or odd file: leave it for the next pass
                print(f"WARNING: could not compress {path}: {err}", flush=True)
    return done


def start_compressor(dirs, clock) -> threading.Event:
    """Compress now and every CHECK_EVERY_HOURS in the background; set the returned event to stop."""
    stop = threading.Event()

    def run():
        while True:
            done = compress_old(dirs, clock())
            if done:
                print(f"compressed {len(done)} old log file(s)", flush=True)
            if stop.wait(CHECK_EVERY_HOURS * 3600):
                return
    threading.Thread(target=run, daemon=True, name="log-compressor").start()
    return stop
