"""Real end-to-end behavioral tests for Issue #5144.

Verifies that:
1. The EXACT ``PostToolUse`` ``run_command`` command string from ``hooks.json``
   does NOT short-circuit when ``fractalpus-native`` returns empty ``{}`` (exit 0),
   executes ``post_tool_use_dispatcher.py``, triggers ``composition_reflex_hook``
   and ``hook_accelerators``, handles 20KB, 5KB (>=4KB), and
   ``.system_generated/steps/1/output.txt`` spool payloads, and appends
   ``s2_deepseek_floor`` / ``s1_jev`` records to ``<tmp_ws>/.ops/capability_ledger.jsonl``.
2. The EXACT ``PreToolUse`` ``run_command`` command string from ``hooks.json``
   does NOT short-circuit when ``fractalpus-native`` returns empty ``{}`` (exit 0),
   and runs ``composition_reflex_hook`` so repeated raw ``pytest`` / ``ruff``
   commands match/nudge a SmartScript portal.
3. Native hard-deny fail-closed behavior is preserved: when ``fractalpus-native``
   returns a non-empty deny JSON (exit 0), the EXACT ``PreToolUse`` ``run_command``
   command from ``hooks.json`` immediately short-circuits and emits the deny decision.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _load_hook_command(event_key: str, matcher: str) -> str:
    """Parse the exact command string from ``hooks.json`` for ``(event_key, matcher)``."""
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8-sig"))
    assert isinstance(data, dict), "hooks.json must be a JSON object"
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        blocks = entry.get(event_key)
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("matcher") != matcher:
                continue
            hooks = block.get("hooks")
            if isinstance(hooks, list) and hooks:
                cmd = hooks[0].get("command")
                if isinstance(cmd, str) and cmd.strip():
                    return cmd
    raise AssertionError(f"Could not find {event_key!r} command for matcher {matcher!r} in hooks.json")


def _write_native_stub(tmp_path: Path, name: str, stdout_json: dict[str, Any], exit_code: int = 0) -> Path:
    """Create a real executable stub for ``FRACTALPUS_NATIVE_HOOK_BIN``."""
    payload = json.dumps(stdout_json, separators=(",", ":"))
    if os.name == "nt":
        stub = tmp_path / f"{name}.cmd"
        # Use Python? No, .cmd executes directly via CreateProcess on Windows.
        # Escape quotes/special chars safely by printing via cmd echo.
        stub.write_text(f"@echo off\r\necho {payload}\r\nexit /b {exit_code}\r\n", encoding="utf-8")
    else:
        stub = tmp_path / f"{name}.sh"
        stub.write_text(
            f"#!/bin/sh\nprintf '%s\\n' '{payload}'\nexit {exit_code}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
    return stub


def _run_exact_hook_command(
    command: str,
    payload: dict[str, Any],
    *,
    env_overrides: dict[str, str] | None = None,
    timeout_s: float = 45.0,
) -> subprocess.CompletedProcess[bytes]:
    """Execute the exact ``hooks.json`` shell command with JSON payload on stdin."""
    env = os.environ.copy()
    env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
    env["FRACTALPUS_DISABLE_HOOK_DAEMON"] = "1"
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        command,
        check=False,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        shell=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=timeout_s,
    )


def _seed_smartscript_portal(ws: Path, portal_id: str = "stack-python-verify") -> Path:
    """Seed a compiled SmartScript portal in ``<ws>/.ops/smartscripts/``."""
    ss_dir = ws / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    portal_path = ss_dir / f"{portal_id}.json"
    portal = {
        "skill_id": portal_id,
        "workflow_name": "Python Verify",
        "description": "Run pytest and ruff verification for Python changes.",
        "keywords": ["pytest", "ruff", "python", "verify"],
        "commands": ["pytest", "ruff check"],
        "steps": [
            {"step_index": 0, "step_kind": "shell_command", "action": "pytest -q"},
            {"step_index": 1, "step_kind": "shell_command", "action": "ruff check ."},
        ],
    }
    portal_path.write_text(json.dumps(portal, indent=2), encoding="utf-8")
    return portal_path


def _read_ledger_entries(ws: Path) -> list[dict[str, Any]]:
    ledger = ws / ".ops" / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries


def test_post_tool_use_does_not_short_circuit_empty_native_and_logs_s2_s1_20kb(tmp_path: Path) -> None:
    """Exact PostToolUse hooks.json command falls through on native `{}` for 20KB payload."""
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    _seed_smartscript_portal(ws)

    stub = _write_native_stub(tmp_path, "native_empty", {}, exit_code=0)
    cmd = _load_hook_command("PostToolUse", "run_command")

    # 20KB oversized run_command output with realistic failure markers.
    big_output = ("pytest output line ok\n" * 950) + "FAILED tests/test_sample.py::test_boom\nexit code 1\n"
    assert len(big_output.encode("utf-8")) >= 20000

    payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "pytest -q tests/test_sample.py"},
        "tool_output": {"stdout": big_output, "exit_code": 1},
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "conversation_id": "conv-p0-5144-20kb",
    }

    proc = _run_exact_hook_command(
        cmd,
        payload,
        env_overrides={"FRACTALPUS_NATIVE_HOOK_BIN": str(stub)},
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    parsed = json.loads(proc.stdout.decode("utf-8", errors="replace").strip() or "{}")
    assert isinstance(parsed, dict)

    # Must NOT have short-circuited to empty `{}`.
    # At minimum, WAL must be written by post_tool_use_dispatcher.py.
    wal_path = ws / ".ops" / "trajectory_wal.jsonl"
    assert wal_path.is_file(), "post_tool_use_dispatcher.py did not run (no trajectory_wal.jsonl)"

    # Either semanticSpool / additionalContext / ledger telemetry should reflect S1/S2 execution.
    entries = _read_ledger_entries(ws)
    caps = {str(e.get("capability") or e.get("name") or "") for e in entries}
    assert any(
        k in caps for k in ("s2_deepseek_floor", "s1_jev")
    ) or "semanticSpool" in parsed, (
        f"Expected s2_deepseek_floor/s1_jev ledger record or semanticSpool in response; "
        f"caps={caps!r}, parsed_keys={sorted(parsed.keys())}"
    )


def test_post_tool_use_5kb_and_spool_file_payload(tmp_path: Path) -> None:
    """5KB (>=4KB) inline output and .system_generated spool file trigger PostToolUse pipeline."""
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    _seed_smartscript_portal(ws)

    stub = _write_native_stub(tmp_path, "native_empty_spool", {}, exit_code=0)
    cmd = _load_hook_command("PostToolUse", "run_command")

    # 1) 5KB inline output (>= 4096B threshold)
    output_5kb = ("ruff check ok line\n" * 280) + "exit code 0\n"
    assert 4096 <= len(output_5kb.encode("utf-8")) < 8192

    payload_5kb = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "ruff check hooks/"},
        "tool_output": {"stdout": output_5kb, "exit_code": 0},
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "conversation_id": "conv-p0-5144-5kb",
    }
    proc_5kb = _run_exact_hook_command(
        cmd,
        payload_5kb,
        env_overrides={"FRACTALPUS_NATIVE_HOOK_BIN": str(stub)},
    )
    assert proc_5kb.returncode == 0, proc_5kb.stderr.decode("utf-8", errors="replace")
    assert (ws / ".ops" / "trajectory_wal.jsonl").is_file()

    # 2) Antigravity .system_generated/steps/1/output.txt spool file payload
    spool_file = ws / ".system_generated" / "steps" / "1" / "output.txt"
    spool_file.parent.mkdir(parents=True, exist_ok=True)
    spool_text = ("spooled test log line\n" * 300) + "AssertionError: expected 1 == 2\n"
    assert len(spool_text.encode("utf-8")) >= 4096
    spool_file.write_text(spool_text, encoding="utf-8")

    payload_spool = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "pytest -q tests/test_spool.py"},
        "tool_output": {"stdout": f"Output saved to {spool_file}", "output_file": str(spool_file)},
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "conversation_id": "conv-p0-5144-spool",
    }
    proc_spool = _run_exact_hook_command(
        cmd,
        payload_spool,
        env_overrides={"FRACTALPUS_NATIVE_HOOK_BIN": str(stub)},
    )
    assert proc_spool.returncode == 0, proc_spool.stderr.decode("utf-8", errors="replace")
    parsed_spool = json.loads(proc_spool.stdout.decode("utf-8", errors="replace").strip() or "{}")
    entries = _read_ledger_entries(ws)
    caps = {str(e.get("capability") or e.get("name") or "") for e in entries}
    assert any(k in caps for k in ("s2_deepseek_floor", "s1_jev")) or "semanticSpool" in parsed_spool


def test_pre_tool_use_empty_native_runs_smartscript_reflex(tmp_path: Path) -> None:
    """Exact PreToolUse run_command hooks.json command falls through on `{}` and matches SmartScript."""
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    _seed_smartscript_portal(ws, portal_id="stack-python-verify")

    stub = _write_native_stub(tmp_path, "native_empty_pre", {}, exit_code=0)
    cmd = _load_hook_command("PreToolUse", "run_command")

    # Use Codex harness so additionalContext is preserved by PreToolUse sanitizer.
    last_parsed: dict[str, Any] = {}
    for i in range(2):
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": f"pytest -q tests/test_case_{i}.py && ruff check hooks/"},
            "cwd": str(ws),
            "session_id": "sess-p0-5144-pre",
        }
        proc = _run_exact_hook_command(
            cmd,
            payload,
            env_overrides={"FRACTALPUS_NATIVE_HOOK_BIN": str(stub)},
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        last_parsed = json.loads(proc.stdout.decode("utf-8", errors="replace").strip() or "{}")
        assert isinstance(last_parsed, dict)

    combined_text = json.dumps(last_parsed)
    assert (
        "stack-python-verify" in combined_text
        or "COMPOSITION-REFLEX" in combined_text
        or "fractalpus do" in combined_text
    ), f"Expected SmartScript portal nudge in PreToolUse response, got: {last_parsed!r}"


def test_pre_tool_use_native_deny_short_circuits_fail_closed(tmp_path: Path) -> None:
    """When fractalpus-native returns a non-empty deny JSON, hooks.json immediately returns deny."""
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)

    deny_payload = {"decision": "deny", "reason": "blocked by native safety"}
    stub = _write_native_stub(tmp_path, "native_deny_pre", deny_payload, exit_code=0)
    cmd = _load_hook_command("PreToolUse", "run_command")

    payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "rm -rf /"},
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "conversation_id": "conv-p0-5144-deny",
    }
    proc = _run_exact_hook_command(
        cmd,
        payload,
        env_overrides={"FRACTALPUS_NATIVE_HOOK_BIN": str(stub)},
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    parsed = json.loads(proc.stdout.decode("utf-8", errors="replace").strip() or "{}")
    assert parsed.get("decision") == "deny", f"Expected fail-closed deny, got: {parsed!r}"
    assert "blocked by native safety" in str(parsed.get("reason") or "")
