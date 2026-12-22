"""scripts/pack_seed.py: what goes into the cloud seed file."""
import importlib.util
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("pack_seed", ROOT / "scripts" / "pack_seed.py")
pack_seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack_seed)


def _tree(d: Path):
    for rel in ("daily_BHP_AX.csv", "hourly_ES_F.csv", "live/latest.json", "live/models/m.pkl",
                "live/logs/launch.log", "market/state.json", "market/state.json.corrupt-20261221T023303Z",
                "market/perps/trades/2026-12-22.jsonl", "replay/history/x.jsonl", "sim/a.csv"):
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def test_cache_only(tmp_path):
    _tree(tmp_path)
    assert [p.as_posix() for p in pack_seed.seed_files(tmp_path, False)] == ["daily_BHP_AX.csv", "hourly_ES_F.csv"]


def test_with_state_skips_logs_replays_and_corrupt_files(tmp_path):
    _tree(tmp_path / "data")
    n, _ = pack_seed.pack(tmp_path / "data", tmp_path / "seed.tar.gz", True)
    with tarfile.open(tmp_path / "seed.tar.gz") as tar:
        names = sorted(tar.getnames())
    assert names == ["daily_BHP_AX.csv", "hourly_ES_F.csv", "live/latest.json", "live/models/m.pkl",
                     "market/perps/trades/2026-12-22.jsonl", "market/state.json"]
    assert n == len(names)
