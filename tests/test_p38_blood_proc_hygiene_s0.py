"""Behavioral tests for P38.2 Blood S0 process-tree & subprocess hygiene wiring."""

from __future__ import annotations

import os
import sys

import pytest

from fractalpus import subprocess_utils
from fractalpus.autopilot.cross_os_proc import (
    sweep_process_tree_hygiene,
    verify_exact_pid_kill_target,
)
from fractalpus.subprocess_utils import (
    analyze_process_tree_hygiene,
    audit_managed_subprocess_handles,
    spawn_managed_subprocess,
    validate_exact_numeric_pid,
)


def test_validate_exact_numeric_pid_valid_and_rejections() -> None:
    self_pid = 42000
    parent_pid = 41000

    valid_int = validate_exact_numeric_pid(
        50000, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert valid_int["ok"] is True
    assert valid_int["valid"] is True
    assert valid_int["pid"] == 50000
    assert valid_int["reason"] == "ok"
    assert valid_int["engine"] == "python_fallback"

    valid_str = validate_exact_numeric_pid(
        " 50001 ", self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert valid_str["valid"] is True
    assert valid_str["pid"] == 50001
    assert valid_str["reason"] == "ok"

    for bad_raw in ("*", "python.exe", "", "123abc", None, True):
        res = validate_exact_numeric_pid(
            bad_raw, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
        )
        assert res["ok"] is True
        assert res["valid"] is False
        assert res["pid"] == 0
        assert res["reason"] == "non_numeric"

    for non_pos in (0, -5, "-12"):
        res = validate_exact_numeric_pid(
            non_pos, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
        )
        assert res["valid"] is False
        assert res["pid"] == 0
        assert res["reason"] == "non_positive"

    sys_res = validate_exact_numeric_pid(
        1, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert sys_res["valid"] is False
    assert sys_res["reason"] == "system_pid"

    self_res = validate_exact_numeric_pid(
        self_pid, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert self_res["valid"] is False
    assert self_res["reason"] == "self_pid"

    parent_res = validate_exact_numeric_pid(
        parent_pid, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert parent_res["valid"] is False
    assert parent_res["reason"] == "parent_pid"


def test_analyze_process_tree_hygiene_anomalies_and_protected_exclusion() -> None:
    self_pid = 1000
    parent_pid = 900
    processes = [
        {"pid": 1000, "ppid": 900, "state": "zombie", "open_handles": 2000, "lock_stale": True, "expected_alive": False},
        {"pid": 2001, "ppid": 1000, "state": "zombie", "open_handles": 0, "lock_stale": False, "expected_alive": False},
        {"pid": 2002, "ppid": 99999, "state": "running", "open_handles": 4, "lock_stale": False, "expected_alive": True},
        {"pid": 2003, "ppid": 2004, "state": "running", "open_handles": 2, "lock_stale": False, "expected_alive": True},
        {"pid": 2004, "ppid": 2003, "state": "running", "open_handles": 2, "lock_stale": False, "expected_alive": True},
        {"pid": 2005, "ppid": 1000, "state": "running", "open_handles": 5, "lock_stale": True, "expected_alive": True},
        {"pid": 2006, "ppid": 1000, "state": "exited", "open_handles": 3, "lock_stale": False, "expected_alive": False},
        {"pid": 0, "ppid": 1000, "state": "running", "open_handles": 0, "lock_stale": False, "expected_alive": True},
    ]

    report = analyze_process_tree_hygiene(
        processes, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert report["ok"] is True
    assert report["engine"] == "python_fallback"
    assert report["total_processes"] == len(processes)
    assert report["hygiene_clean"] is False
    assert 2001 in report["zombies"]
    assert 2002 in report["orphans"]
    assert 2003 in report["cycles"] and 2004 in report["cycles"]
    assert 2005 in report["stale_locks"]
    assert 2006 in report["handle_leaks"]
    assert 0 in report["invalid_pids"]
    assert self_pid in report["protected_pids"]
    assert parent_pid in report["protected_pids"]
    assert self_pid not in report["kill_candidates"]
    assert parent_pid not in report["kill_candidates"]
    for expected_candidate in (2001, 2002, 2003, 2004, 2005, 2006):
        assert expected_candidate in report["kill_candidates"]


def test_analyze_process_tree_hygiene_clean_tree() -> None:
    self_pid = 3000
    parent_pid = 2900
    processes = [
        {"pid": 3000, "ppid": 2900, "state": "running", "open_handles": 4, "lock_stale": False, "expected_alive": True},
        {"pid": 3001, "ppid": 3000, "state": "running", "open_handles": 2, "lock_stale": False, "expected_alive": True},
    ]
    report = analyze_process_tree_hygiene(
        processes, self_pid=self_pid, parent_pid=parent_pid, prefer_native=False
    )
    assert report["ok"] is True
    assert report["hygiene_clean"] is True
    assert report["kill_candidates"] == []
    assert report["zombies"] == []
    assert report["orphans"] == []
    assert report["cycles"] == []
    assert report["stale_locks"] == []
    assert report["handle_leaks"] == []


def test_native_vs_python_fallback_parity_and_graceful_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_tree = [
        {"pid": 4000, "ppid": 3900, "state": "running", "open_handles": 2, "lock_stale": False, "expected_alive": True},
        {"pid": 4001, "ppid": 4000, "state": "zombie", "open_handles": 1, "lock_stale": False, "expected_alive": False},
        {"pid": 4002, "ppid": 88888, "state": "running", "open_handles": 1, "lock_stale": True, "expected_alive": True},
    ]
    py_pid = validate_exact_numeric_pid(4001, self_pid=4000, parent_pid=3900, prefer_native=False)
    py_tree = analyze_process_tree_hygiene(sample_tree, self_pid=4000, parent_pid=3900, prefer_native=False)

    native_cmd = subprocess_utils._find_proc_hygiene_s0_command()
    if native_cmd is not None:
        nat_pid = validate_exact_numeric_pid(4001, self_pid=4000, parent_pid=3900, prefer_native=True)
        nat_tree = analyze_process_tree_hygiene(sample_tree, self_pid=4000, parent_pid=3900, prefer_native=True)
        if nat_pid["engine"] == "blood_s0":
            assert nat_pid["valid"] == py_pid["valid"]
            assert nat_pid["pid"] == py_pid["pid"]
            assert nat_pid["reason"] == py_pid["reason"]
        if nat_tree["engine"] == "blood_s0":
            for key in ("zombies", "orphans", "cycles", "stale_locks", "handle_leaks", "kill_candidates", "hygiene_clean"):
                assert nat_tree[key] == py_tree[key]

    # Force unavailable native binary -> must gracefully fall back to python_fallback
    monkeypatch.setattr(subprocess_utils, "_find_proc_hygiene_s0_command", lambda *_a, **_kw: None)
    fb_pid = validate_exact_numeric_pid(4001, self_pid=4000, parent_pid=3900, prefer_native=True)
    fb_tree = analyze_process_tree_hygiene(sample_tree, self_pid=4000, parent_pid=3900, prefer_native=True)
    assert fb_pid["engine"] == "python_fallback"
    assert fb_pid["valid"] is True
    assert fb_tree["engine"] == "python_fallback"
    assert fb_tree["hygiene_clean"] is False


def test_live_spawn_managed_subprocess_and_cross_os_proc_entrypoints() -> None:
    # Live managed subprocess spawn records and validates exact numeric PID
    with spawn_managed_subprocess(
        [sys.executable, "-c", "print('hygiene-ok')"],
        stdout=subprocess_utils.subprocess.PIPE,
        stderr=subprocess_utils.subprocess.PIPE,
        text=True,
    ) as managed:
        pid = managed.pid
        assert isinstance(pid, int) and pid > 0
        assert pid in subprocess_utils._MANAGED_SUBPROCESS_REGISTRY
        out, _err = managed.process.communicate(timeout=10)
        assert "hygiene-ok" in out

    audit = audit_managed_subprocess_handles(prefer_native=False)
    assert audit["ok"] is True
    assert isinstance(audit["hygiene_clean"], bool)

    # Live cross_os_proc entrypoints
    kill_bad = verify_exact_pid_kill_target("python.exe")
    assert kill_bad["ok"] is True
    assert kill_bad["allowed"] is False
    assert kill_bad["reason"] == "non_numeric"

    kill_self = verify_exact_pid_kill_target(os.getpid())
    assert kill_self["allowed"] is False
    assert kill_self["reason"] == "self_pid"

    kill_good = verify_exact_pid_kill_target(65000, self_pid=64000, parent_pid=63000)
    assert kill_good["allowed"] is True
    assert kill_good["pid"] == 65000

    sweep = sweep_process_tree_hygiene(
        [
            {"pid": 64000, "ppid": 63000, "state": "running", "open_handles": 1, "lock_stale": False, "expected_alive": True},
            {"pid": 65001, "ppid": 64000, "state": "zombie", "open_handles": 0, "lock_stale": False, "expected_alive": False},
        ],
        self_pid=64000,
        parent_pid=63000,
    )
    assert sweep["ok"] is True
    assert sweep["hygiene_clean"] is False
    assert 65001 in sweep["verified_kill_candidates"]
    assert 64000 not in sweep["verified_kill_candidates"]
    assert sweep["rejected_kill_candidates"] == []
