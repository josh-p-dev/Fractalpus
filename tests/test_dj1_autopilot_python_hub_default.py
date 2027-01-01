"""Tests for DJ-1 #8561: autopilot --python-hub default, parallel ticks, native stop, evolution pkg."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.autopilot import cross_os_proc, multi_repo_hub
from fractalpus.commands import autopilot_cmd


def _build_autopilot_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    autopilot_cmd.register_parser(subparsers)
    return parser


def test_autopilot_start_defaults_to_python_hub_and_native_opt_in() -> None:
    parser = _build_autopilot_parser()

    bare_args = parser.parse_args(["autopilot", "start"])
    assert bare_args.python_hub is True

    explicit_py = parser.parse_args(["autopilot", "start", "--python-hub"])
    assert explicit_py.python_hub is True

    explicit_native = parser.parse_args(["autopilot", "start", "--native-hub"])
    assert explicit_native.python_hub is False


def test_stop_hub_terminates_tracked_native_blood_pid(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    pid_path = multi_repo_hub.resolve_hub_paths(hub_dir=hub_dir)["pid"]
    pid_path.write_text(
        json.dumps({"pid": 424242, "engine": "native_blood"}),
        encoding="utf-8",
    )

    terminated: list[int] = []
    alive_state = {"alive": True}

    inactive_lock = cross_os_proc.PIDLockInspection(
        status="pid_reused_cmdline_mismatch",
        path=str(pid_path),
        pid=424242,
        alive=True,
        data={"pid": 424242, "engine": "native_blood"},
        reason="cmdline mismatch",
    )

    def _fake_alive(pid: int) -> bool:
        return pid == 424242 and alive_state["alive"]

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def terminate(self) -> None:
            terminated.append(self.pid)
            alive_state["alive"] = False

    fake_psutil = types.SimpleNamespace(Process=_FakeProcess)

    with (
        patch.object(multi_repo_hub, "inspect_pid_lock", return_value=inactive_lock),
        patch(
            "fractalpus.autopilot.native_hub_bridge.inspect_hub_pid_lock",
            return_value={
                "active": True,
                "pid": 424242,
                "engine": "native_blood",
                "data": {"pid": 424242, "engine": "native_blood"},
            },
        ),
        patch.object(multi_repo_hub, "is_pid_alive", side_effect=_fake_alive),
        patch.object(multi_repo_hub, "verify_process_ownership", return_value=(True, "verified")),
        patch.dict(sys.modules, {"psutil": fake_psutil}),
    ):
        res = multi_repo_hub.stop_hub(timeout=0.5, hub_dir=hub_dir)

    assert res["ok"] is True
    assert res["was_running"] is True
    assert res["stopped_pid"] == 424242
    assert res["status"] == "stopped"
    assert terminated == [424242]
    assert not pid_path.exists()


def test_run_once_executes_due_repos_concurrently(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    multi_repo_hub.enroll_repo(repo_a, interval=0.05, hub_dir=hub_dir)
    multi_repo_hub.enroll_repo(repo_b, interval=0.05, hub_dir=hub_dir)

    barrier = threading.Barrier(2, timeout=2.0)

    def _slow_tick(repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        # A 2-party barrier guarantees true concurrent execution: serial ticks would time out.
        barrier.wait()
        time.sleep(0.1)
        return {"status": "running", "repo": str(repo_dir)}

    hub = multi_repo_hub.MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=_slow_tick,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )

    receipts = hub.run_once()

    assert len(receipts) == 2
    assert all(r["status"] == "running" for r in receipts)


def test_evolution_package_discoverable_and_lockfile_bom_free(tmp_path: Path) -> None:
    evo_mod = importlib.import_module("fractalpus.evolution")
    assert getattr(evo_mod, "__file__", None) is not None
    assert Path(str(evo_mod.__file__)).name == "__init__.py"

    lock_path = tmp_path / "fractalpus.lock.json"
    cross_os_proc.atomic_write_lockfile(lock_path, {"pid": 1234, "engine": "python_hub"})
    raw = lock_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["pid"] == 1234
