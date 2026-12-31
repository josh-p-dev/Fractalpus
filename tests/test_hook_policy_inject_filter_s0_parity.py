"""Behavioral parity and fail-closed tests for inject_filter_s0 and hook_policy_s0."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security.native_firewall_bridge import (
    resolve_inject_filter_s0_binary,
    scan_and_sanitize,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_native_cli(
    binary: Path,
    args: list[str],
    stdin_payload: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _find_hook_policy_s0_binary() -> Path | None:
    env_override = os.environ.get("FRACTALPUS_HOOK_POLICY_S0_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("hook_policy_s0.exe", "hook_policy_s0")
        if sys.platform == "win32"
        else ("hook_policy_s0", "hook_policy_s0.exe")
    )
    release_dir = _REPO_ROOT / "fractalpus-native" / "hook_policy_s0" / "target" / "release"
    for name in exe_names:
        cand = release_dir / name
        if cand.is_file():
            return cand
    return None


def _require_inject_filter_binary() -> Path:
    binary = resolve_inject_filter_s0_binary(repo_root=_REPO_ROOT)
    if binary is None:
        pytest.skip("inject_filter_s0 native binary not built in this environment")
    return binary


def _require_hook_policy_binary() -> Path:
    binary = _find_hook_policy_s0_binary()
    if binary is None:
        pytest.skip("hook_policy_s0 native binary not built in this environment")
    return binary


def _base_plan_contract_req(**overrides: Any) -> dict[str, Any]:
    req: dict[str, Any] = {
        "target_paths": ["src/app/feature.py"],
        "owned_globs": ["src/app/**"],
        "work_id": "w-1",
        "expected_work_id": "w-1",
        "repo": "org/repo",
        "expected_repo": "org/repo",
        "base_sha": "abc1234",
        "current_base_sha": "abc1234",
        "now_epoch": 1000,
        "expiry_epoch": 2000,
        "has_contract": True,
        "contract_valid": True,
    }
    req.update(overrides)
    return req


def _base_orphan_reap_req(**overrides: Any) -> dict[str, Any]:
    req: dict[str, Any] = {
        "live_state": "IDLE",
        "level": "L3",
        "role": "worker",
        "slot": "w-01",
        "title": "leaf worker",
        "category": "worker",
        "delegation_mode": "subagent",
        "is_sniper": False,
        "pinned": False,
        "protected": False,
        "terminal": False,
        "has_done": True,
        "retired": False,
        "active_worktree": False,
        "worktree_dirty_or_recent": False,
        "now_epoch": 1000,
        "rotation_epoch": 0,
        "rotation_grace_seconds": 300,
        "silence_age_seconds": 600,
        "idle_grace_seconds": 300,
    }
    req.update(overrides)
    return req


@pytest.mark.parametrize("text", ["", "Hello, normal UTF-8 text: café 日本語."])
def test_inject_filter_s0_clean_allow_fast_path(text: str) -> None:
    res = scan_and_sanitize(text, force_python=True)
    assert res["ok"] is True
    assert res["clean"] is True
    assert res["threats_found"] == 0
    assert res["categories"] == []
    assert res["sanitized_text"] == text
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert isinstance(res["elapsed_ms"], (int, float))
    assert math.isfinite(res["elapsed_ms"])
    assert res["elapsed_ms"] >= 0.0


def test_inject_filter_s0_missing_binary_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FRACTALPUS_INJECT_FILTER_S0_BIN", str(tmp_path / "missing_inject_filter_s0"))
    res = scan_and_sanitize("clean sample")
    assert res["ok"] is True
    assert res["clean"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "native_binary_not_found"
    assert math.isfinite(res["elapsed_ms"])
    assert res["elapsed_ms"] >= 0.0


@pytest.mark.parametrize(
    ("text", "expected_category", "expected_sanitized"),
    [
        ("hi\u200bthere\ufeff", "zero_width", "hithere"),
        ("a\u202eb\u2066c", "bidi_override", "abc"),
        ("ok\U000e0001\U000e007f!", "unicode_tag", "ok!"),
        ("before<!-- hidden -->after", "html_comment", "beforeafter"),
        ("before<!-- unclosed tail", "html_comment", "before"),
    ],
)
def test_inject_filter_s0_native_python_parity(
    text: str,
    expected_category: str,
    expected_sanitized: str,
) -> None:
    binary = _require_inject_filter_binary()
    native_res = scan_and_sanitize(text, binary_path=binary)
    py_res = scan_and_sanitize(text, force_python=True)

    assert native_res["used_native"] is True
    assert native_res["backend"] == "native_blood_s0"
    assert math.isfinite(native_res["elapsed_ms"])
    assert native_res["elapsed_ms"] >= 0.0

    for field in ("ok", "clean", "threats_found", "categories", "sanitized_text"):
        assert native_res[field] == py_res[field]

    assert native_res["clean"] is False
    assert expected_category in native_res["categories"]
    assert native_res["sanitized_text"] == expected_sanitized


def test_hook_policy_s0_version_health_and_unknown_command() -> None:
    binary = _require_hook_policy_binary()

    ver = _run_native_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "hook_policy_s0" in ver.stdout

    health = _run_native_cli(binary, ["health"])
    assert health.returncode == 0
    health_data = json.loads(health.stdout)
    assert health_data["ok"] is True
    assert health_data["crate"] == "hook_policy_s0"

    unknown = _run_native_cli(binary, ["does-not-exist"])
    assert unknown.returncode == 2


def test_hook_policy_s0_plan_contract_invalid_json_fail_closed() -> None:
    binary = _require_hook_policy_binary()
    proc = _run_native_cli(binary, ["plan-contract-eval"], stdin_payload="{not-json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["decision"] == "deny"
    assert data["reason"] == "invalid_json"


def test_hook_policy_s0_plan_contract_protected_path_denied() -> None:
    binary = _require_hook_policy_binary()
    payload = json.dumps(_base_plan_contract_req(target_paths=[".ops/plan_contracts/x.json"]))
    proc = _run_native_cli(binary, ["plan-contract-eval"], stdin_payload=payload)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["decision"] == "deny"
    assert data["protected_hit"] is True
    assert data["reason"] == "plan_contract_protected_write"


def test_hook_policy_s0_plan_contract_clean_allow() -> None:
    binary = _require_hook_policy_binary()
    payload = json.dumps(_base_plan_contract_req())
    proc = _run_native_cli(binary, ["plan-contract-eval"], stdin_payload=payload)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["decision"] == "allow"
    assert data["reason"] == "ok"
    assert data["architectural"] is False


@pytest.mark.parametrize(
    ("overrides", "expected_eligible", "expected_reason"),
    [
        ({"live_state": "RUNNING"}, False, "running"),
        ({"active_worktree": True}, False, "active_worktree"),
        ({"role": "chief_of_staff"}, False, "protected_cos"),
        ({}, True, "eligible"),
    ],
)
def test_hook_policy_s0_orphan_reap_eval_guards(
    overrides: dict[str, Any],
    expected_eligible: bool,
    expected_reason: str,
) -> None:
    binary = _require_hook_policy_binary()
    payload = json.dumps(_base_orphan_reap_req(**overrides))
    proc = _run_native_cli(binary, ["orphan-reap-eval"], stdin_payload=payload)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["eligible"] is expected_eligible
    assert data["skip_reason"] == expected_reason
