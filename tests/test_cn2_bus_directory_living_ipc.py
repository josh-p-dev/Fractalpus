"""Tests for CN-2 #8343: Pure-Blood bus directory & living-issue index IPC cutover."""
from __future__ import annotations

import ast
import concurrent.futures
import json
import pathlib
import socketserver
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.bus import directory as bus_directory
from fractalpus.bus import directory_snapshot_cache as snap_cache
from scripts import living_issue_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class _InMemoryDirectoryIpcServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], shifts_dir: pathlib.Path) -> None:
        self.shifts_dir = shifts_dir
        self._lock = threading.Lock()
        self.generation = 0
        self.dir_entries: list[str] = []
        self.issues: dict[str, dict[str, Any]] = {}
        self.requests = 0
        super().__init__(server_address, _IpcHandler)


class _IpcHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        srv = self.server
        assert isinstance(srv, _InMemoryDirectoryIpcServer)
        line = self.rfile.readline(65536)
        if not line:
            return
        req = json.loads(line.decode("utf-8"))
        op = req.get("op")
        with srv._lock:
            srv.requests += 1
            if op == "directory":
                resp = {
                    "ok": True,
                    "engine": "blood_s0_ipc",
                    "exists": True,
                    "entries": list(srv.dir_entries),
                    "count": len(srv.dir_entries),
                    "generation": srv.generation,
                }
            elif op == "living_issue":
                num = str(req.get("issue_number"))
                issue = srv.issues.get(num)
                resp = (
                    {"ok": True, "issue": dict(issue), "generation": srv.generation}
                    if issue is not None
                    else {"ok": False, "error": "miss"}
                )
            elif op == "living_issue_title":
                num = str(req.get("issue_number"))
                issue = srv.issues.get(num)
                resp = (
                    {"ok": True, "title": str(issue.get("title", "")), "generation": srv.generation}
                    if issue is not None
                    else {"ok": False, "error": "miss"}
                )
            elif op == "invalidate":
                srv.generation += 1
                kind = req.get("kind")
                if kind == "living_issue":
                    num = str(req.get("issue_number"))
                    issue = req.get("issue")
                    if isinstance(issue, dict):
                        srv.issues[num] = dict(issue)
                    else:
                        srv.issues.pop(num, None)
                resp = {"ok": True, "generation": srv.generation}
            else:
                resp = {"ok": False, "error": "unknown_op"}
        self.wfile.write((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        self.wfile.flush()


@pytest.fixture()
def ipc_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    snap_cache.clear_all()
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    # Seed 200 shift cards.
    entries: list[str] = []
    for i in range(200):
        name = f"shift-{i:04d}.json"
        (shifts_dir / name).write_text(json.dumps({"cid": f"cid-{i:04d}", "slot": f"s{i}"}), encoding="utf-8")
        entries.append(name)

    # Seed 500 cached issues.
    issues_map: dict[str, dict[str, Any]] = {}
    for i in range(1, 501):
        rec = {
            "issue_number": i,
            "title": f"Issue {i} title",
            "body": f"## Summary\nBody for issue {i}\n",
            "body_sha256": f"sha-{i}",
            "comments": [],
            "fetched_at_utc": "2027-01-01T00:00:00Z",
            "stale": False,
        }
        issues_map[str(i)] = rec

    srv = _InMemoryDirectoryIpcServer(("127.0.0.1", 0), shifts_dir)
    srv.dir_entries = sorted(entries)
    srv.issues = issues_map
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setenv("FRACTALPUS_DIRECTORY_IPC_ADDR", f"127.0.0.1:{port}")
    try:
        yield tmp_path, shifts_dir, srv
    finally:
        srv.shutdown()
        srv.server_close()
        snap_cache.clear_all()


def test_list_bus_directory_skips_subprocess_when_ipc_active(ipc_env) -> None:
    tmp_path, shifts_dir, srv = ipc_env
    fake_bin = tmp_path / "bus_status_fast.exe"
    fake_bin.write_bytes(b"stub")

    with patch.object(bus_directory.subprocess, "run") as mock_run:
        result = bus_directory.list_bus_directory(shifts_dir, binary_path=fake_bin, use_cache=False)

    assert mock_run.call_count == 0
    assert result["ok"] is True
    assert result["used_native"] is True
    assert result["engine"] == "blood_s0_ipc"
    assert result["count"] == 200
    assert srv.requests >= 1


def test_parallel_readers_fast_and_zero_stale_after_invalidation(ipc_env) -> None:
    tmp_path, shifts_dir, _srv = ipc_env

    # Warm snapshot cache for directory reads and verify parallel read latency across 50 readers.
    warm = bus_directory.list_bus_directory(shifts_dir)
    assert warm["ok"] is True
    assert warm["count"] == 200

    latencies_ms: list[float] = []

    def _reader(idx: int) -> float:
        t0 = time.perf_counter()
        if idx % 2 == 0:
            res = bus_directory.list_bus_directory(shifts_dir)
            assert res["count"] == 200
        else:
            title = living_issue_cache.get_cached_issue_title(tmp_path, (idx % 500) + 1)
            assert title.startswith("Issue ")
        return (time.perf_counter() - t0) * 1000.0

    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
        futs = [pool.submit(_reader, i) for i in range(50)]
        latencies_ms = [f.result() for f in futs]

    latencies_ms.sort()
    p99_ms = latencies_ms[int(len(latencies_ms) * 0.99)]
    assert p99_ms < 500.0  # bounded under 50-thread Windows loopback contention

    # Mutate issue #42 via write_cached_issue and verify immediate atomic invalidation (0 stale reads).
    updated_title = "Issue 42 updated atomically"
    living_issue_cache.write_cached_issue(
        tmp_path,
        42,
        {"title": updated_title, "body": "## Summary\nUpdated\n"},
    )
    assert living_issue_cache.get_cached_issue_title(tmp_path, 42) == updated_title
    cached = living_issue_cache.read_cached_issue(tmp_path, 42)
    assert cached["cache_status"] == "ok"
    assert cached["title"] == updated_title


def test_lockless_disk_fallback_when_ipc_offline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snap_cache.clear_all()
    monkeypatch.delenv("FRACTALPUS_DIRECTORY_IPC_ADDR", raising=False)
    monkeypatch.delenv("FRACTALPUS_DIRECTORY_IPC_PORT", raising=False)

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "a.json").write_text('{"cid":"a"}', encoding="utf-8")
    (shifts_dir / "b.json").write_text('{"cid":"b"}', encoding="utf-8")

    dir_res = bus_directory.list_bus_directory(shifts_dir, use_cache=False)
    assert dir_res["ok"] is True
    assert dir_res["engine"] == "python_fallback"
    assert dir_res["entries"] == ["a.json", "b.json"]

    living_issue_cache.write_cached_issue(
        tmp_path,
        7,
        {"title": "Offline disk issue", "body": "## Summary\nDisk fallback\n"},
    )
    assert living_issue_cache.get_cached_issue_title(tmp_path, 7) == "Offline disk issue"
    assert living_issue_cache.read_cached_issue(tmp_path, 7)["cache_status"] == "ok"


def test_living_issue_cache_is_pure_stdlib() -> None:
    src = (REPO_ROOT / "scripts" / "living_issue_cache.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("fractalpus"), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("fractalpus"), f"Forbidden from-import: {node.module}"
