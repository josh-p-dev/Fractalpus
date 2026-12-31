"""Behavioral parity tests for lock_path_s0, git_lock_probe_s0, and proc_hygiene_s0."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_NATIVE_ROOT = _REPO_ROOT / "fractalpus-native"


def _binary_name(crate: str) -> str:
    return f"{crate}.exe" if sys.platform == "win32" else crate


def _find_native_binary(crate: str) -> Path | None:
    env_override = os.environ.get(f"{crate.upper()}_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
    on_path = shutil.which(_binary_name(crate))
    if on_path:
        return Path(on_path)
    for path in (
        _NATIVE_ROOT / crate / "build" / _binary_name(crate),
        _NATIVE_ROOT / "target" / "release" / _binary_name(crate),
    ):
        if path.is_file():
            return path
    return None


def _run_cli(binary: Path, args: list[str], stdin_payload: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _py_lock_path_for(path: str) -> str:
    normalized = path.replace("\\", "/")
    if not normalized:
        return ""
    while normalized.endswith(".lock"):
        if normalized == ".lock":
            return ".lock"
        normalized = normalized[:-5]
    if not normalized:
        return ".lock"
    return f"{normalized}.lock"


def _py_evaluate_git_locks(req: dict[str, Any]) -> dict[str, Any]:
    stale_after = float(req["stale_after_seconds"])
    now = float(req["now_epoch_seconds"])
    has_live_git = len(req["live_git_pids"]) > 0
    locks: list[dict[str, Any]] = []
    stale_count = 0
    for c in req["candidates"]:
        age = max(0.0, now - float(c["mtime_epoch_seconds"]))
        if has_live_git:
            is_stale, reason = False, "live_git_process"
        elif age > stale_after:
            is_stale, reason = True, "stale_age_no_live_git"
            stale_count += 1
        else:
            is_stale, reason = False, "fresh_lock"
        locks.append(
            {
                "path": c["path"],
                "lock_name": c["lock_name"],
                "scope": c["scope"],
                "age_seconds": age,
                "is_stale": is_stale,
                "reason": reason,
            }
        )
    return {
        "ok": True,
        "git_dir": req["git_dir"],
        "stale_after_seconds": stale_after,
        "lock_count": len(locks),
        "stale_count": stale_count,
        "live_git_pids": list(req["live_git_pids"]),
        "locks": locks,
    }


def _py_validate_pid(raw: str, self_pid: int, parent_pid: int) -> dict[str, Any]:
    trimmed = raw.strip()
    if not trimmed:
        return {"ok": True, "valid": False, "pid": 0, "reason": "non_numeric"}
    if trimmed.startswith("-") and len(trimmed) >= 2 and trimmed[1:].isdigit():
        return {"ok": True, "valid": False, "pid": 0, "reason": "non_positive"}
    if not trimmed.isdigit():
        return {"ok": True, "valid": False, "pid": 0, "reason": "non_numeric"}
    pid = int(trimmed)
    if pid == 0:
        return {"ok": True, "valid": False, "pid": 0, "reason": "non_positive"}
    if pid <= 4:
        return {"ok": True, "valid": False, "pid": pid, "reason": "system_pid"}
    if self_pid > 0 and pid == self_pid:
        return {"ok": True, "valid": False, "pid": pid, "reason": "self_pid"}
    if parent_pid > 0 and pid == parent_pid:
        return {"ok": True, "valid": False, "pid": pid, "reason": "parent_pid"}
    return {"ok": True, "valid": True, "pid": pid, "reason": "ok"}


@pytest.mark.parametrize(
    "crate",
    ["lock_path_s0", "git_lock_probe_s0", "proc_hygiene_s0"],
)
def test_crate_uses_pure_blood_syntax(crate: str) -> None:
    crate_dir = _NATIVE_ROOT / crate
    assert (crate_dir / "package.blood").is_file()
    blood_files = sorted(crate_dir.rglob("*.blood"))
    assert blood_files, f"no .blood sources found in {crate_dir}"
    for bf in blood_files:
        text = bf.read_text(encoding="utf-8")
        assert "#[test]" not in text, f"Rust #[test] syntax found in {bf}"


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        ("a/b/state.json", "a/b/state.json.lock"),
        ("a/b/state.json.lock", "a/b/state.json.lock"),
        ("a/b/state.json.lock.lock.lock", "a/b/state.json.lock"),
        ("a\\b\\state.json.lock.lock", "a/b/state.json.lock"),
        (".lock", ".lock"),
        (".lock.lock", ".lock"),
        ("", ""),
    ],
)
def test_lock_path_for_parity_and_idempotency(raw_path: str, expected: str) -> None:
    assert _py_lock_path_for(raw_path) == expected
    binary = _find_native_binary("lock_path_s0")
    if binary is None:
        return
    proc = _run_cli(binary, [], json.dumps({"op": "lock_path_for", "path": raw_path}))
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["lock_path"] == expected


def test_git_lock_probe_stale_fresh_and_live_git() -> None:
    cases = [
        {
            "op": "probe",
            "git_dir": ".git",
            "stale_after_seconds": 120.0,
            "now_epoch_seconds": 1000.0,
            "live_git_pids": [],
            "candidates": [
                {"path": ".git/index.lock", "lock_name": "index.lock", "scope": "main", "mtime_epoch_seconds": 800.0},
                {"path": ".git/HEAD.lock", "lock_name": "HEAD.lock", "scope": "main", "mtime_epoch_seconds": 950.0},
            ],
        },
        {
            "op": "probe",
            "git_dir": ".git",
            "stale_after_seconds": 120.0,
            "now_epoch_seconds": 1000.0,
            "live_git_pids": [4242],
            "candidates": [
                {
                    "path": ".git/worktrees/lane1/index.lock",
                    "lock_name": "index.lock",
                    "scope": "worktree:lane1",
                    "mtime_epoch_seconds": 100.0,
                }
            ],
        },
    ]
    for req in cases:
        expected = _py_evaluate_git_locks(req)
        if req["live_git_pids"]:
            assert expected["stale_count"] == 0
            assert expected["locks"][0]["reason"] == "live_git_process"
        else:
            assert expected["stale_count"] == 1
            assert expected["locks"][0]["is_stale"] is True
            assert expected["locks"][1]["is_stale"] is False

        binary = _find_native_binary("git_lock_probe_s0")
        if binary is None:
            continue
        proc = _run_cli(binary, [], json.dumps(req))
        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        for key in ("ok", "lock_count", "stale_count", "locks"):
            assert payload[key] == expected[key]


@pytest.mark.parametrize(
    ("raw_pid", "expected_valid", "expected_reason"),
    [
        ("", False, "non_numeric"),
        ("abc12", False, "non_numeric"),
        ("0", False, "non_positive"),
        ("-42", False, "non_positive"),
        ("1", False, "system_pid"),
        ("4", False, "system_pid"),
        ("100", False, "self_pid"),
        ("50", False, "parent_pid"),
        ("4242", True, "ok"),
    ],
)
def test_proc_hygiene_validate_pid_parity(raw_pid: str, expected_valid: bool, expected_reason: str) -> None:
    expected = _py_validate_pid(raw_pid, self_pid=100, parent_pid=50)
    assert expected["valid"] is expected_valid
    assert expected["reason"] == expected_reason
    binary = _find_native_binary("proc_hygiene_s0")
    if binary is None:
        return
    proc = _run_cli(binary, ["validate-pid", raw_pid, "--self-pid", "100", "--parent-pid", "50"])
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["valid"] is expected_valid
    assert payload["reason"] == expected_reason
