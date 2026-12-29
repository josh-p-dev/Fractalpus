"""Behavioral tests for Issue #4201 (Epic #4081): native-first <5ms hook cutover.

Verifies real execution behavior of `hooks.json` and `.codex/hooks.json`:
1. Both manifests parse as valid JSON and wire native-first `fractalpus-native`
   hot-path entries with clean Python fallback and zero `sys.path.insert`.
2. Live `_check_hooks_registration(REPO_ROOT)` returns PASS.
3. Live `run_stripped_path_hook_canary` returns PASS after stamping.
4. Native-first fallback: when `fractalpus-native` is disabled/absent, hot-path
   hooks cleanly fall back to Python and still deny forbidden paths and allow
   benign commands.
5. When `fractalpus-native` is present on host, direct invocation returns a
   valid JSON decision matching Python.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.doctor_cells.hooks_canary import _check_hooks_registration
from fractalpus.hook_isolation_canary import (
    _collect_hooks_json_commands,
    run_stripped_path_hook_canary,
)
from fractalpus.native_cutover.hooks_rewriter import stamp_hooks_json_python_exe

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"
CODEX_HOOKS_JSON_PATH = REPO_ROOT / ".codex" / "hooks.json"


def _find_host_native_binary() -> Path | None:
    candidates: list[str] = [
        os.environ.get("FRACTALPUS_NATIVE_HOOK_BIN", "").strip(),
        str(REPO_ROOT / ".ops" / "native" / "fractalpus-native.exe"),
        str(REPO_ROOT / ".ops" / "native" / "fractalpus-native"),
        shutil.which("fractalpus-native") or "",
    ]
    for raw in candidates:
        if raw and Path(raw).is_file():
            return Path(raw).resolve()
    return None


def _run_hook_command(
    command: str,
    payload: dict[str, Any],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[bytes]:
    encoded = json.dumps(payload).encode("utf-8")
    if os.name == "nt":
        comspec = env.get("COMSPEC") or os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        return subprocess.run(
            f'"{comspec}" /d /c "{command}"',
            cwd=str(cwd),
            env=env,
            input=encoded,
            shell=False,
            capture_output=True,
            timeout=20.0,
            check=False,
        )
    return subprocess.run(
        ["sh", "-c", command],
        cwd=str(cwd),
        env=env,
        input=encoded,
        shell=False,
        capture_output=True,
        timeout=20.0,
        check=False,
    )


def _extract_decision(stdout_bytes: bytes) -> str:
    data = json.loads(stdout_bytes.decode("utf-8").strip())
    assert isinstance(data, dict)
    hso = data.get("hookSpecificOutput") if isinstance(data.get("hookSpecificOutput"), dict) else {}
    return str(data.get("decision") or hso.get("permissionDecision") or "").strip().lower()


def test_hooks_json_and_codex_hooks_json_wire_native_first_with_fallback() -> None:
    hooks_data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))

    assert isinstance(hooks_data, dict)
    assert "sys.path.insert" not in HOOKS_JSON_PATH.read_text(encoding="utf-8")

    pre_inv_cmds = [
        cmd
        for _entry, event, cmd in _collect_hooks_json_commands(hooks_data)
        if event == "PreInvocation"
    ]
    pre_tool_cmds = [
        cmd
        for _entry, event, cmd in _collect_hooks_json_commands(hooks_data)
        if event == "PreToolUse"
    ]
    assert pre_inv_cmds, "PreInvocation must have an enabled command"
    assert pre_tool_cmds, "PreToolUse must have enabled commands"

    for cmd in pre_inv_cmds:
        assert "fractalpus-native" in cmd
        assert "pre_invocation_dispatcher.py" in cmd
    for cmd in pre_tool_cmds:
        assert "fractalpus-native" in cmd
        assert "pre_tool_use_dispatcher.py" in cmd

    if CODEX_HOOKS_JSON_PATH.is_file():
        codex_raw = CODEX_HOOKS_JSON_PATH.read_text(encoding="utf-8")
        assert "sys.path.insert" not in codex_raw
        codex_data = json.loads(codex_raw)
        assert isinstance(codex_data, dict)
        codex_pre_tool = codex_data["hooks"]["PreToolUse"]
        safety_cmds = [
            h["command"]
            for grp in codex_pre_tool
            for h in grp.get("hooks", [])
            if "guard_universal_safety.py" in h.get("command", "")
        ]
        assert safety_cmds, ".codex/hooks.json must wire guard_universal_safety.py"
        assert all("fractalpus-native" in cmd for cmd in safety_cmds)


def test_live_hooks_registration_passes() -> None:
    result = _check_hooks_registration(REPO_ROOT, {})
    assert result["status"] == "ok", f"hooks.registration failed: {result}"


def test_live_stripped_path_hook_canary_passes_when_stamped(tmp_path: Path) -> None:
    raw_cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    for section in raw_cfg.values():
        if not isinstance(section, dict):
            continue
        for items in section.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if "timeout" in item:
                    item["timeout"] = 60
                for sub in item.get("hooks", []) or []:
                    if isinstance(sub, dict) and "timeout" in sub:
                        sub["timeout"] = 60
    stamped = tmp_path / "hooks.json"
    stamped.write_text(json.dumps(raw_cfg, indent=2) + "\n", encoding="utf-8")
    stamp_res = stamp_hooks_json_python_exe(stamped, python_exe=sys.executable)
    assert stamp_res.ok is True
    assert stamp_res.commands_rewritten > 0

    canary = run_stripped_path_hook_canary(REPO_ROOT, hooks_json_path=stamped, timeout=60.0)
    assert canary["ok"] is True, f"stripped-PATH canary failed: {canary}"
    assert canary["failed_count"] == 0
    assert canary["checked_count"] >= 5


def test_native_disabled_fallback_denies_forbidden_and_allows_benign(tmp_path: Path) -> None:
    stamped = tmp_path / "hooks.json"
    shutil.copy2(HOOKS_JSON_PATH, stamped)
    stamp_hooks_json_python_exe(stamped, python_exe=sys.executable)
    hooks_data = json.loads(stamped.read_text(encoding="utf-8"))
    pre_tool_cmd = next(
        cmd
        for _entry, event, cmd in _collect_hooks_json_commands(hooks_data)
        if event == "PreToolUse"
    )

    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    env = dict(os.environ)
    env.update(
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        FRACTALPUS_DISABLE_NATIVE_HOOKS="1",
        FRACTALPUS_OPS_DIR=str(ws / ".ops"),
        FRACTALPUS_SHIFTS_DIR=str(ws / "shifts"),
    )

    deny_payload = {
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "level": "L3",
        "toolCall": {"name": "write_file", "args": {"file_path": ".env", "content": "SECRET=1"}},
    }
    deny_proc = _run_hook_command(pre_tool_cmd, deny_payload, cwd=REPO_ROOT, env=env)
    assert deny_proc.returncode == 0, deny_proc.stderr.decode("utf-8", errors="replace")
    assert _extract_decision(deny_proc.stdout) == "deny"

    allow_payload = {
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "level": "L3",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}},
    }
    allow_proc = _run_hook_command(pre_tool_cmd, allow_payload, cwd=REPO_ROOT, env=env)
    assert allow_proc.returncode == 0, allow_proc.stderr.decode("utf-8", errors="replace")
    assert _extract_decision(allow_proc.stdout) != "deny"


def test_host_native_binary_direct_decision_matches_python(tmp_path: Path) -> None:
    native_bin = _find_host_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not present on this host")

    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    deny_payload = {
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "level": "L3",
        "toolCall": {"name": "write_file", "args": {"file_path": ".env", "content": "SECRET=1"}},
    }

    native_proc = subprocess.run(
        [str(native_bin), "hooks", "safety"],
        input=json.dumps(deny_payload).encode("utf-8"),
        capture_output=True,
        cwd=str(ws),
        timeout=10.0,
        check=False,
    )
    assert native_proc.returncode == 0, native_proc.stderr.decode("utf-8", errors="replace")
    assert _extract_decision(native_proc.stdout) == "deny"
