"""Behavioral tests for pure-native quarantine scripts and hooks/hook_daemon.py wiring."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
QUARANTINE_PS1 = REPO_ROOT / "fractalpus-native" / "ci" / "quarantine.ps1"
QUARANTINE_SH = REPO_ROOT / "fractalpus-native" / "ci" / "quarantine.sh"
HOOKS_JSON = REPO_ROOT / "hooks.json"
HOOK_DAEMON_PY = REPO_ROOT / "hooks" / "hook_daemon.py"

EXPECTED_POST_TOOL_MATCHERS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
}


def _load_hook_daemon() -> Any:
    spec = importlib.util.spec_from_file_location("hooks.hook_daemon_test", str(HOOK_DAEMON_PY))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _strip_comments_and_find_python_invocations(text: str) -> list[tuple[int, str]]:
    """Find non-comment lines that appear to invoke python/python3 as a command."""
    hits: list[tuple[int, str]] = []
    # Matches python / python3 / python.exe / python3.exe as a command token
    # (at line start, after shell/PS operators, or inside & / command substitution).
    cmd_re = re.compile(
        r"(?:^|[;&|(`]|command\s+|exec\s+)\s*[\"']?(?:[A-Za-z0-9_./\\-]*[\\/])?python3?(?:\.exe)?[\"']?(?=\s|$)",
        re.IGNORECASE,
    )
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if cmd_re.search(line):
            hits.append((lineno, line))
    return hits


def _extract_python_c_snippet(command: str) -> str:
    match = re.search(r'python -B -c "(.*)" \|\| python3 -B -c "\1"$', command)
    assert match is not None, f"Command missing python/python3 -B -c parity: {command[:120]!r}"
    return match.group(1)


class TestPureNativeQuarantineScripts:
    def test_quarantine_ps1_has_zero_python_invocations(self) -> None:
        text = QUARANTINE_PS1.read_text(encoding="utf-8")
        hits = _strip_comments_and_find_python_invocations(text)
        assert hits == [], f"Found python invocations in quarantine.ps1: {hits}"

    def test_quarantine_sh_has_zero_python_invocations(self) -> None:
        text = QUARANTINE_SH.read_text(encoding="utf-8")
        hits = _strip_comments_and_find_python_invocations(text)
        assert hits == [], f"Found python invocations in quarantine.sh: {hits}"

    @pytest.mark.skipif(os.name != "nt", reason="PowerShell quarantine live test runs on Windows")
    def test_quarantine_ps1_self_test_exits_zero(self) -> None:
        pwsh = shutil.which("powershell.exe") or shutil.which("powershell")
        assert pwsh is not None, "powershell executable not found on Windows"
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(QUARANTINE_PS1), "--self-test-only"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"quarantine.ps1 --self-test-only failed: {proc.stdout}\n{proc.stderr}"
        assert "Quarantine self-test passed" in proc.stdout

    @pytest.mark.skipif(os.name != "nt", reason="PowerShell quarantine live test runs on Windows")
    def test_quarantine_ps1_full_scan_exits_zero(self) -> None:
        pwsh = shutil.which("powershell.exe") or shutil.which("powershell")
        assert pwsh is not None, "powershell executable not found on Windows"
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(QUARANTINE_PS1)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"quarantine.ps1 failed: {proc.stdout}\n{proc.stderr}"
        assert "Quarantine scan passed: 0 violations." in proc.stdout


class TestHooksJsonDaemonWiring:
    def _load_hooks(self) -> dict[str, Any]:
        return json.loads(HOOKS_JSON.read_text(encoding="utf-8"))

    def _assert_wired_command(self, cmd: str, daemon_event: str, dispatcher_path: str) -> None:
        snippet = _extract_python_c_snippet(cmd)
        # Ensure valid Python syntax
        compile(snippet, f"<hooks.json:{daemon_event}>", "exec")

        # Fast-path: hooks/hook_daemon.py (.ops/hook_daemon.json)
        assert "FRACTALPUS_DISABLE_HOOK_DAEMON" in snippet
        assert "./hooks/hook_daemon.py" in snippet
        assert ".ops/hook_daemon.json" in snippet
        assert f"'dispatch','{daemon_event}'" in snippet

        # Existing native_cutover daemon and binary fast-paths stay intact
        assert "fractalpus/native_cutover/hook_daemon.py" in snippet
        assert ".ops/native_hook_daemon.json" in snippet
        assert "fractalpus-native" in snippet

        # Fail-safe fallback to direct dispatcher
        assert f"runpy.run_path('{dispatcher_path}'" in snippet

    def test_hooks_json_is_valid_json_and_wired_for_pre_invocation(self) -> None:
        data = self._load_hooks()
        entries = data["fractalpus-pre-invocation"]["PreInvocation"]
        assert len(entries) >= 1
        for entry in entries:
            self._assert_wired_command(
                entry["command"],
                daemon_event="PreInvocation",
                dispatcher_path="./hooks/pre_invocation_dispatcher.py",
            )

    def test_hooks_json_wired_for_all_pre_tool_use_matchers_including_schedule(self) -> None:
        data = self._load_hooks()
        groups = data["fractalpus-pre-tool-use"]["PreToolUse"]
        matchers = {g["matcher"] for g in groups}
        assert "schedule" in matchers
        for group in groups:
            for entry in group["hooks"]:
                self._assert_wired_command(
                    entry["command"],
                    daemon_event="PreToolUse",
                    dispatcher_path="./hooks/pre_tool_use_dispatcher.py",
                )

    def test_hooks_json_wired_for_all_post_tool_use_matchers(self) -> None:
        data = self._load_hooks()
        groups = data["fractalpus-post-tool-use"]["PostToolUse"]
        matchers = {g["matcher"] for g in groups}
        assert EXPECTED_POST_TOOL_MATCHERS.issubset(matchers)
        for group in groups:
            for entry in group["hooks"]:
                self._assert_wired_command(
                    entry["command"],
                    daemon_event="PostToolUse",
                    dispatcher_path="./hooks/post_tool_use_dispatcher.py",
                )


class TestHookDaemonWarmDispatchLatency:
    def test_live_warm_dispatch_loopback_rtt(self, tmp_path: Path) -> None:
        hd = _load_hook_daemon()
        state_path = tmp_path / "hook_daemon.json"
        status = hd.start_daemon(
            repo_root=REPO_ROOT,
            state_path=state_path,
            host="127.0.0.1",
            port=0,
            startup_timeout_s=30.0,
        )
        try:
            assert status.get("ok") is True
            assert status.get("running") is True
            payload = {"tool_name": "read_file", "tool_input": {"Path": "README.md"}}

            # Warmup call
            hd.dispatch_via_daemon("PreToolUse", payload, state_path=state_path)

            samples: list[float] = []
            for _ in range(5):
                response, rtt_ms = hd.dispatch_via_daemon("PreToolUse", payload, state_path=state_path)
                assert isinstance(response, dict)
                samples.append(rtt_ms)

            best_ms = min(samples)
            median_ms = sorted(samples)[len(samples) // 2]
            assert best_ms > 0.0
            assert best_ms < 250.0, f"Warm loopback RTT too high: best={best_ms:.3f}ms median={median_ms:.3f}ms samples={samples}"
        finally:
            hd.stop_daemon(state_path=state_path, timeout_s=3.0)
