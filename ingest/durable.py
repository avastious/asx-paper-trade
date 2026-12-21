"""Power-safe JSON files. A plain write-then-rename can leave a file of zero bytes when Windows
loses power or the PC is switched off before the data reaches the disk (seen 2026-12-21 on
the market state and the oracle's files). `write_json` flushes the new file to disk before the
swap and keeps the previous good copy as <name>.prev; `read_json` falls back to that copy.
"""
import json
import os
from pathlib import Path


class Unreadable(ValueError):
    """Neither the file nor its .prev copy holds valid JSON."""


def _prev(path: Path) -> Path:
    return path.with_name(path.name + ".prev")


def write_json(path, obj, indent=None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=indent)
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8"))
            os.replace(path, _prev(path))          # keep the last good copy
        except (OSError, ValueError):
            pass                                   # never let a bad file overwrite a good .prev
    os.replace(tmp, path)
    return path


def read_json(path):
    """The file's JSON, else its .prev copy's; raises Unreadable if neither is valid
    (FileNotFoundError if neither exists)."""
    path = Path(path)
    if not path.exists() and not _prev(path).exists():
        raise FileNotFoundError(path)
    for p in (path, _prev(path)):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    raise Unreadable(f"{path} and its .prev copy are not valid JSON")


def move_aside(path, now_tag: str) -> Path | None:
    """Rename an unreadable file to <name>.corrupt-<tag> (kept, not deleted)."""
    path = Path(path)
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.corrupt-{now_tag}")
    os.replace(path, dest)
    return dest
