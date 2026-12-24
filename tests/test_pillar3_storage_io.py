"""Tests for fractalpus.storage_io."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest import mock

import pytest

from fractalpus import storage_io
from fractalpus.storage_io import (
    ProcessFileLock,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    locked_append_jsonl,
    locked_read_jsonl,
    locked_rewrite_jsonl,
    sha256_canonical,
    sha256_file,
)


def test_public_all_exports() -> None:
    expected = {
        "ProcessFileLock",
        "file_lock",
        "atomic_write_bytes",
        "atomic_write_text",
        "atomic_write_json",
        "locked_append_jsonl",
        "locked_read_jsonl",
        "locked_rewrite_jsonl",
        "sha256_file",
        "sha256_canonical",
    }
    assert set(storage_io.__all__) == expected
    for name in expected:
        assert hasattr(storage_io, name)


def test_atomic_write_bytes_text_json(tmp_path: Path) -> None:
    nested = tmp_path / "a" / "b" / "c"

    bin_path = nested / "data.bin"
    payload_bytes = b"\x00\x01\x02hello\xff"
    atomic_write_bytes(bin_path, payload_bytes)
    assert bin_path.read_bytes() == payload_bytes

    txt_path = nested / "note.txt"
    atomic_write_text(txt_path, "héllo wörld\n", encoding="utf-8")
    assert txt_path.read_text(encoding="utf-8") == "héllo wörld\n"

    json_path = nested / "obj.json"
    obj = {"z": 1, "a": {"d": 4, "b": 2}, "u": "λ"}
    atomic_write_json(json_path, obj)
    raw = json_path.read_text(encoding="utf-8")
    assert json.loads(raw) == obj
    assert raw.index('"a"') < raw.index('"u"') < raw.index('"z"')
    assert list(p for p in nested.iterdir() if p.suffix == ".tmp") == []


def test_atomic_write_cleans_temp_file_on_replace_failure(tmp_path: Path) -> None:
    target = tmp_path / "fail.txt"
    with mock.patch("fractalpus.storage_io.os.replace", side_effect=OSError("disk error")):
        with pytest.raises(OSError, match="disk error"):
            atomic_write_text(target, "should not persist")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_atomic_write_retries_transient_permission_error(tmp_path: Path) -> None:
    target = tmp_path / "retry.bin"
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("transient sharing violation")
        real_replace(src, dst)

    with mock.patch("fractalpus.storage_io.os.replace", side_effect=flaky_replace):
        atomic_write_bytes(target, b"ok")

    assert calls["n"] == 3
    assert target.read_bytes() == b"ok"


def test_dead_pid_lock_recovery(tmp_path: Path) -> None:
    lock_path = tmp_path / "dead.lock"
    # Very high PID guaranteed not to exist on typical systems; also mock
    # _is_pid_alive to keep the test deterministic across all OSes.
    lock_path.write_text(f"99999999:{time.time()}\n", encoding="utf-8")
    with mock.patch("fractalpus.storage_io._is_pid_alive", return_value=False):
        with ProcessFileLock(lock_path, timeout_s=1.0, stale_s=300.0):
            assert lock_path.exists()
            content = lock_path.read_text(encoding="utf-8").strip()
            assert content.startswith(f"{os.getpid()}:")
    assert not lock_path.exists()


def test_stale_ttl_lock_recovery(tmp_path: Path) -> None:
    lock_path = tmp_path / "stale.lock"
    lock_path.write_text(f"{os.getpid()}:{time.time() - 120}\n", encoding="utf-8")
    old_mtime = time.time() - 120
    os.utime(lock_path, (old_mtime, old_mtime))

    with ProcessFileLock(lock_path, timeout_s=1.0, stale_s=1.0):
        assert lock_path.exists()
    assert not lock_path.exists()


def test_lock_timeout_raises(tmp_path: Path) -> None:
    target = tmp_path / "busy.json"
    with file_lock(target, timeout_s=1.0, stale_s=30.0):
        with pytest.raises(TimeoutError):
            with file_lock(target, timeout_s=0.1, stale_s=30.0):
                pass


def test_locked_read_and_rewrite_jsonl(tmp_path: Path) -> None:
    jsonl = tmp_path / "nested" / "records.jsonl"
    assert locked_read_jsonl(jsonl) == []

    jsonl.parent.mkdir(parents=True, exist_ok=True)
    jsonl.write_text(
        '\n{"id": 1}\n\n{not valid json\n"just a string"\n{"id": 2, "ok": true}\n   \n',
        encoding="utf-8",
    )
    assert locked_read_jsonl(jsonl) == [{"id": 1}, {"id": 2, "ok": True}]

    new_records = [{"k": "a", "n": 10}, {"k": "b", "n": 20}]
    locked_rewrite_jsonl(jsonl, new_records)
    assert locked_read_jsonl(jsonl) == new_records


def test_concurrent_threads_locked_append_jsonl(tmp_path: Path) -> None:
    jsonl = tmp_path / "threads.jsonl"
    n_threads = 6
    per_thread = 15

    def worker(tid: int) -> None:
        for i in range(per_thread):
            locked_append_jsonl(jsonl, {"tid": tid, "i": i}, timeout_s=10.0)

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        list(pool.map(worker, range(n_threads)))

    records = locked_read_jsonl(jsonl)
    assert len(records) == n_threads * per_thread
    keys = {(r["tid"], r["i"]) for r in records}
    assert len(keys) == n_threads * per_thread


def test_concurrent_subprocesses_locked_append_jsonl(tmp_path: Path) -> None:
    jsonl = tmp_path / "procs.jsonl"
    repo_root = str(Path(__file__).resolve().parent.parent)
    n_procs = 5
    per_proc = 10

    script = (
        "import sys; "
        f"sys.path.insert(0, {repo_root!r}); "
        "from pathlib import Path; "
        "from fractalpus.storage_io import locked_append_jsonl; "
        "p = Path(sys.argv[1]); wid = int(sys.argv[2]); count = int(sys.argv[3]); "
        "[locked_append_jsonl(p, {'wid': wid, 'i': i}, timeout_s=15.0) for i in range(count)]"
    )

    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(jsonl), str(wid), str(per_proc)])
        for wid in range(n_procs)
    ]
    for proc in procs:
        assert proc.wait(timeout=30) == 0

    records = locked_read_jsonl(jsonl)
    assert len(records) == n_procs * per_proc
    keys = {(r["wid"], r["i"]) for r in records}
    assert len(keys) == n_procs * per_proc


def test_sha256_file_and_canonical(tmp_path: Path) -> None:
    data_file = tmp_path / "big.bin"
    payload = (b"0123456789abcdef" * 8192) + b"tail"  # > 128KB (multi-chunk)
    data_file.write_bytes(payload)
    assert sha256_file(data_file) == hashlib.sha256(payload).hexdigest()

    a = {"b": [1, {"y": 2, "x": 3}], "a": "café"}
    b = {"a": "café", "b": [1, {"x": 3, "y": 2}]}
    digest_a = sha256_canonical(a)
    digest_b = sha256_canonical(b)
    assert digest_a == digest_b
    expected = hashlib.sha256(
        json.dumps(a, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert digest_a == expected
    assert sha256_canonical({"a": 1}) != sha256_canonical({"a": 2})
