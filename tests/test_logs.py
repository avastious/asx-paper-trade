"""Old day logs are compressed without loss; nothing else is touched."""
import gzip

import pandas as pd

from engine.logs import compress_old

NOW = pd.Timestamp("2026-12-22T09:00Z")


def test_only_old_day_logs_are_compressed_and_every_byte_is_kept(tmp_path):
    text = b'{"id": 1, "price": 45.12}\r\n' * 5000
    keep = ["2026-12-22.jsonl", "2026-12-15.jsonl", "state.json", "state.json.prev", "account_keys.json", "log.jsonl",
            "2026-12-01.jsonl.bak", "last_close.json", "2026-13-45.csv"]
    for name in keep + ["2026-12-14.jsonl", "2026-12-14.csv"]:
        (tmp_path / name).write_bytes(text)
    done = compress_old([tmp_path, tmp_path / "missing"], NOW)
    assert sorted(p.name for p in done) == ["2026-12-14.csv", "2026-12-14.jsonl"]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(keep + ["2026-12-14.csv.gz", "2026-12-14.jsonl.gz"])
    with gzip.open(tmp_path / "2026-12-14.jsonl.gz") as f:
        assert f.read() == text
    assert compress_old([tmp_path], NOW) == []


def test_a_log_is_kept_when_its_gz_is_broken_or_different(tmp_path):
    for day, packed in (("2026-12-01", b"not gzip"), ("2026-12-02", gzip.compress(b"half"))):
        (tmp_path / f"{day}.jsonl").write_bytes(b"whole\n")
        (tmp_path / f"{day}.jsonl.gz").write_bytes(packed)
    assert compress_old([tmp_path], NOW) == []
    assert (tmp_path / "2026-12-01.jsonl").read_bytes() == (tmp_path / "2026-12-02.jsonl").read_bytes() == b"whole\n"


def test_an_interrupted_run_is_finished(tmp_path):
    (tmp_path / "2026-12-01.csv").write_bytes(b"a,1\n")
    (tmp_path / "2026-12-01.csv.gz").write_bytes(gzip.compress(b"a,1\n"))      # stopped before the plain file went
    (tmp_path / "2026-12-02.csv").write_bytes(b"b,2\n")
    (tmp_path / "2026-12-02.csv.gz.tmp").write_bytes(b"half")                  # stopped while writing
    assert len(compress_old([tmp_path], NOW)) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-12-01.csv.gz", "2026-12-02.csv.gz"]
