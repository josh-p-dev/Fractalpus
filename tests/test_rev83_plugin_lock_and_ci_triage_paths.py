"""Behavioral tests for Windows plugin_lock contention/retry and ci_triage_v2 path validation."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    build_ci_triage_sniper_cmd,
    extract_suspect_files,
)
from fractalpus.plugin_recovery import _state_dir_for_live, plugin_lock


def _hold_plugin_lock_worker(
    live_str: str,
    hold_s: float,
    ready_evt: Any,
    release_evt: Any | None = None,
) -> None:
    live = Path(live_str)
    with plugin_lock(live, timeout_s=5.0, poll_interval_s=0.02):
        ready_evt.set()
        if release_evt is not None:
            release_evt.wait(timeout=10.0)
        else:
            time.sleep(hold_s)


def _meta_path_for(live: Path) -> Path:
    lock_name = (
        "activation.lock"
        if live.name.lower() == "fractalpus"
        else f"{live.name}.activation.lock"
    )
    return _state_dir_for_live(live) / f"{lock_name}.meta"


def test_plugin_lock_retries_until_other_process_releases(tmp_path: Path) -> None:
    live = tmp_path / "plugins" / "fractalpus"
    live.mkdir(parents=True)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    proc = ctx.Process(target=_hold_plugin_lock_worker, args=(str(live), 0.35, ready, None))
    proc.start()
    try:
        assert ready.wait(timeout=5.0), "child failed to acquire plugin_lock"
        t0 = time.monotonic()
        with plugin_lock(live, timeout_s=5.0, poll_interval_s=0.03):
            elapsed = time.monotonic() - t0
            assert elapsed >= 0.2, f"expected bounded wait while child held lock, got {elapsed:.3f}s"
    finally:
        proc.join(timeout=5.0)
        if proc.is_alive():
            proc.terminate()
    assert not _meta_path_for(live).exists()


def test_plugin_lock_timeout_reports_holder_pid_and_acquired_utc(tmp_path: Path) -> None:
    live = tmp_path / "plugins" / "fractalpus"
    live.mkdir(parents=True)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    proc = ctx.Process(target=_hold_plugin_lock_worker, args=(str(live), 0.0, ready, release))
    proc.start()
    try:
        assert ready.wait(timeout=5.0), "child failed to acquire plugin_lock"
        with pytest.raises(OSError) as exc_info:
            with plugin_lock(live, timeout_s=0.0):
                pass
        msg = str(exc_info.value)
        assert f"pid={proc.pid}" in msg
        assert "acquired_utc=" in msg
    finally:
        release.set()
        proc.join(timeout=5.0)
        if proc.is_alive():
            proc.terminate()


def test_plugin_lock_fd_is_non_inheritable_and_released_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path / "plugins" / "fractalpus"
    live.mkdir(parents=True)
    captured_inheritable: list[bool] = []
    real_open = Path.open

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        fh = real_open(self, mode, *args, **kwargs)
        if self.name.endswith("activation.lock"):
            captured_inheritable.append(fh)
        return fh

    monkeypatch.setattr(Path, "open", spy_open)
    with plugin_lock(live, timeout_s=1.0):
        assert len(captured_inheritable) == 1
        assert os.get_inheritable(captured_inheritable[0].fileno()) is False
        meta = json.loads(_meta_path_for(live).read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert isinstance(meta["acquired_utc"], str) and meta["acquired_utc"]

    # After exit, metadata is cleaned up and another process can acquire immediately.
    assert not _meta_path_for(live).exists()
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    proc = ctx.Process(target=_hold_plugin_lock_worker, args=(str(live), 0.0, ready, release))
    proc.start()
    try:
        assert ready.wait(timeout=5.0), "lock was not released cleanly after context exit"
    finally:
        release.set()
        proc.join(timeout=5.0)


def test_plugin_lock_serializes_concurrent_threads(tmp_path: Path) -> None:
    live = tmp_path / "plugins" / "fractalpus"
    live.mkdir(parents=True)
    inside = 0
    max_concurrent = 0
    guard = threading.Lock()
    errors: list[BaseException] = []

    def worker() -> None:
        nonlocal inside, max_concurrent
        try:
            with plugin_lock(live, timeout_s=5.0, poll_interval_s=0.02):
                with guard:
                    inside += 1
                    max_concurrent = max(max_concurrent, inside)
                time.sleep(0.08)
                with guard:
                    inside -= 1
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert max_concurrent == 1


def test_extract_suspect_files_rejects_bare_tech_names_and_nonexistent_paths(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    real_file = tmp_path / "src" / "app.py"
    real_file.parent.mkdir(parents=True)
    real_file.write_text("print('ok')\n", encoding="utf-8")

    log = (
        "Setting up Node.js v20.11.0\n"
        "Detected Vue.js and Next.js frameworks, using Python.py runtime\n"
        "ERROR src/does_not_exist.py:12: boom\n"
        "FAILED src/app.py::test_ok - AssertionError\n"
    )
    files, truncated = extract_suspect_files(log, max_files=20, repo_root=tmp_path)
    assert files == ["src/app.py"]
    assert truncated == 0

    # Without repo_root, bare tech names are still rejected while relative paths remain.
    files_no_root, _ = extract_suspect_files(log, max_files=20)
    for bad in ("Node.js", "Python.py", "Vue.js", "Next.js"):
        assert bad not in files_no_root
    assert "src/app.py" in files_no_root


def test_extract_suspect_files_intersects_with_pr_changed_files(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    for rel in ("src/changed.py", "src/untouched.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# file\n", encoding="utf-8")

    log = (
        "Setting up Node.js v20\n"
        "FAILED src/untouched.py::test_u - AssertionError\n"
        "FAILED src/changed.py::test_c - AssertionError\n"
    )
    files, _ = extract_suspect_files(
        log,
        max_files=20,
        repo_root=tmp_path,
        changed_files=["src/changed.py"],
    )
    assert files == ["src/changed.py"]


def test_build_ci_triage_sniper_cmd_filters_nodejs_and_non_repo_files(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    real = tmp_path / "fractalpus" / "worker.py"
    real.parent.mkdir(parents=True)
    real.write_text("x = 1\n", encoding="utf-8")
    brief = tmp_path / "brief.md"
    brief.write_text("# brief\n", encoding="utf-8")

    cmd = build_ci_triage_sniper_cmd(
        pr_number=99,
        head_sha="deadbeef1234",
        check_name="node-ci",
        brief_md_path=brief,
        repo_root=tmp_path,
        suspect_files=["Node.js", "Vue.js", "Next.js", "Python.py", "fractalpus/worker.py"],
        changed_files=["fractalpus/worker.py"],
    )
    assert "Node.js" not in cmd
    assert "Vue.js" not in cmd
    assert "Next.js" not in cmd
    assert "Python.py" not in cmd
    assert "fractalpus/worker.py" in cmd


def test_ci_triage_sniper_run_once_filters_nodejs_and_intersects_pr_files(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    for rel in ("src/real_changed.py", "src/other.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def ok(): pass\n", encoding="utf-8")

    sample_prs = [
        {
            "number": 4242,
            "headRefName": "fix/node-log",
            "headRefOid": "1234567890abcdef",
            "files": [{"path": "src/real_changed.py"}],
            "statusCheckRollup": [
                {
                    "name": "ci",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/10/job/20",
                }
            ],
        }
    ]
    captured_cmds: list[list[str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(sample_prs), stderr=""
            )
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=(
                    "Run Node.js 20.x\n"
                    "FAILED src/other.py::test_x - AssertionError\n"
                    "FAILED src/real_changed.py::test_y - AssertionError\n"
                ),
                stderr="",
            )
        if cmd[:1] == ["git"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        dry_run=False,
        use_jev=False,
        subprocess_runner=runner,
        comms_emitter=lambda target, **kw: {"ok": True, "to": target},
    )
    res = sniper.run_once()
    assert len(res["actions"]) == 1
    assert res["actions"][0]["suspect_files"] == ["src/real_changed.py"]
    assert "Node.js" not in captured_cmds[0]
    assert "src/other.py" not in captured_cmds[0]
    assert "src/real_changed.py" in captured_cmds[0]
