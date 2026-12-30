"""Live 3-OS Ghost Hands functional smoke suite and CI workflow contract tests (issue #4601)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import downstream_transfer_gate as dtg

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ghost-hands-3os-smoke.yml"

EXPECTED_OS_PLATFORM: dict[str, str] = {
    "win32": "windows",
    "darwin": "macos",
    "linux": "linux",
}

REQUIRED_PUSH_PATHS: tuple[str, ...] = (
    "crates/fractalpus-ghost-hands/**",
    "fractalpus/ghost_hands/**",
    ".github/workflows/ghost-hands-3os-smoke.yml",
)

REQUIRED_MATRIX_OSES: tuple[str, ...] = (
    "windows-latest",
    "macos-latest",
    "ubuntu-latest",
)

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

INTERNAL_HANDLE_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+-])@(cos|l0|l1|l2|l3|skeptic)\b", re.IGNORECASE)
LISTENING_PATTERN = re.compile(r"ghost-handsd listening on (\S+):(\d+)")


def _load_workflow() -> tuple[str, list[str]]:
    assert WORKFLOW_PATH.is_file(), f"Missing workflow file: {WORKFLOW_PATH}"
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "\t" not in raw, "Workflow YAML must not contain literal tab characters"
    return raw, raw.splitlines()


def _resolve_binary(env_var: str, exe_base: str) -> Path | None:
    env_val = os.environ.get(env_var)
    if env_val:
        candidate = Path(env_val)
        if not candidate.is_file():
            raise AssertionError(f"{env_var} is set to {env_val!r}, but no file exists there")
        return candidate

    found = shutil.which(exe_base)
    if found:
        return Path(found)

    suffix = ".exe" if sys.platform == "win32" else ""
    target_root = REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "target"
    for profile in ("release", "debug"):
        candidate = target_root / profile / f"{exe_base}{suffix}"
        if candidate.is_file():
            return candidate

    return None


def _require_binary(env_var: str, exe_base: str) -> Path:
    path = _resolve_binary(env_var, exe_base)
    if path is not None:
        return path

    msg = f"Binary {exe_base!r} not found (checked {env_var}, PATH, and crates/fractalpus-ghost-hands/target)"
    if os.environ.get("GHOST_HANDS_REQUIRE_LIVE") == "1":
        pytest.fail(f"GHOST_HANDS_REQUIRE_LIVE=1: {msg}")
    pytest.skip(msg)


def _run_json(cmd: list[str], timeout: float = 30.0) -> dict[str, Any]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    assert proc.returncode == 0, f"Command {cmd!r} exited {proc.returncode}: stderr={proc.stderr!r}"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Invalid JSON from {cmd!r}: stdout={proc.stdout!r}") from exc
    assert isinstance(payload, dict), f"Expected JSON object from {cmd!r}, got {type(payload).__name__}"
    return payload


def _send_tcp_line(sock: socket.socket, command: str) -> str:
    sock.sendall(f"{command}\n".encode())
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    line = b"".join(chunks).decode("utf-8", errors="replace").splitlines()
    assert line, f"Empty reply for TCP command {command!r}"
    return line[0].strip()


# ---------------------------------------------------------------------------
# 1. Workflow contract tests
# ---------------------------------------------------------------------------


def test_workflow_structure_and_triggers() -> None:
    raw, lines = _load_workflow()
    for key in ("name", "on", "permissions", "jobs"):
        assert re.search(rf"^{re.escape(key)}:", raw, re.MULTILINE), (
            f"Workflow missing top-level key {key!r}"
        )

    on_block = dtg._extract_yaml_section(lines, "on", expected_indent=0)
    assert on_block, "Workflow `on:` section must be non-empty"
    on_lines = on_block.splitlines()

    assert not re.search(r"^  pull_request:", on_block, re.MULTILINE), (
        "Workflow must not trigger on pull_request"
    )
    assert not re.search(r"^  pull_request_target:", on_block, re.MULTILINE), (
        "Workflow must not trigger on pull_request_target"
    )

    assert re.search(r"^  workflow_dispatch:", on_block, re.MULTILINE), (
        "Workflow must include workflow_dispatch trigger"
    )

    schedule_block = dtg._extract_yaml_section(on_lines, "schedule", expected_indent=2)
    assert schedule_block, "Workflow must define a non-empty schedule section"
    assert re.search(r"^\s+-\s+cron:\s+\S+", schedule_block, re.MULTILINE), (
        "Workflow schedule must contain at least one cron entry"
    )

    push_block = dtg._extract_yaml_section(on_lines, "push", expected_indent=2)
    assert push_block, "Workflow must include push trigger mapping"
    paths_block = dtg._extract_yaml_section(push_block.splitlines(), "paths", expected_indent=4)
    assert paths_block, "Workflow push trigger must scope paths"
    for required_path in REQUIRED_PUSH_PATHS:
        assert required_path in paths_block, f"Workflow push.paths missing {required_path!r}"


def test_workflow_matrix_and_required_references() -> None:
    raw, lines = _load_workflow()
    jobs_block = dtg._extract_yaml_section(lines, "jobs", expected_indent=0)
    assert jobs_block, "Workflow must define at least one job"
    jobs_lines = jobs_block.splitlines()

    strategy_block = dtg._extract_yaml_section(jobs_lines, "strategy", expected_indent=4)
    assert strategy_block, "Workflow must define a job strategy section"
    assert re.search(r"^\s+fail-fast:\s*false\b", strategy_block, re.MULTILINE), (
        "Matrix job must set fail-fast: false"
    )

    matrix_block = dtg._extract_yaml_section(strategy_block.splitlines(), "matrix", expected_indent=6)
    assert matrix_block, "Workflow strategy must define a matrix section"
    matrix_lines = matrix_block.splitlines()
    os_section = dtg._extract_yaml_section(matrix_lines, "os", expected_indent=8)
    include_section = dtg._extract_yaml_section(matrix_lines, "include", expected_indent=8)
    matrix_targets = f"{os_section}\n{include_section}"
    for os_name in REQUIRED_MATRIX_OSES:
        assert os_name in matrix_targets, (
            f"Workflow matrix must cover {os_name!r} in os or include entries"
        )

    for token in (
        "ghost-hands-cli",
        "ghost-handsd",
        "xvfb-run",
        "upload-artifact",
        "pytest tests/test_ghost_hands_3os_smoke.py",
    ):
        assert token in raw, f"Workflow missing required reference: {token!r}"


def test_workflow_hygiene_and_honesty() -> None:
    raw, _ = _load_workflow()
    for pattern in SECRET_PATTERNS:
        assert pattern.search(raw) is None, f"Workflow matched forbidden secret pattern: {pattern.pattern}"
    assert INTERNAL_HANDLE_PATTERN.search(raw) is None, "Workflow must not contain internal handles"

    lowered = raw.lower()
    assert "mocked" in lowered, "Workflow must verify mocked is false in smoke receipt"
    assert "skipped" in lowered, "Workflow must verify skipped is false in smoke receipt"


# ---------------------------------------------------------------------------
# 2. Live binary & daemon behavioral smoke tests
# ---------------------------------------------------------------------------


def test_cli_version_json_live() -> None:
    cli = _require_binary("GHOST_HANDS_CLI_BIN", "ghost-hands-cli")
    payload = _run_json([str(cli), "--version", "--json"])
    assert payload.get("binary") == "ghost-hands-cli"
    rpc_version = payload.get("rpc_version")
    assert isinstance(rpc_version, int) and not isinstance(rpc_version, bool) and rpc_version >= 1


def test_cli_status_json_live() -> None:
    cli = _require_binary("GHOST_HANDS_CLI_BIN", "ghost-hands-cli")
    payload = _run_json([str(cli), "status", "--json"])
    assert payload.get("command") == "status"
    assert payload.get("ok") is True
    assert payload.get("abstained") is False

    expected_platform = EXPECTED_OS_PLATFORM.get(sys.platform)
    if expected_platform is not None:
        assert payload.get("platform") == expected_platform
    else:
        assert isinstance(payload.get("platform"), str) and payload["platform"]

    backends = payload.get("backends")
    assert isinstance(backends, list) and backends and all(isinstance(b, str) for b in backends)
    assert isinstance(payload.get("kill_switch_engaged"), bool)


def test_daemon_version_json_live() -> None:
    daemon = _require_binary("GHOST_HANDS_DAEMON_BIN", "ghost-handsd")
    payload = _run_json([str(daemon), "--version", "--json"])
    assert payload.get("binary") == "ghost-handsd"
    rpc_version = payload.get("rpc_version")
    assert isinstance(rpc_version, int) and not isinstance(rpc_version, bool) and rpc_version >= 1


def test_daemon_tcp_lifecycle_live() -> None:
    daemon = _require_binary("GHOST_HANDS_DAEMON_BIN", "ghost-handsd")
    proc = subprocess.Popen(
        [str(daemon), "--bind", "127.0.0.1:0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = LISTENING_PATTERN.search(line)
        assert match is not None, f"Failed to parse listening address from ghost-handsd stdout: {line!r}"
        host, port = match.group(1), int(match.group(2))

        with socket.create_connection((host, port), timeout=10.0) as sock:
            sock.settimeout(10.0)
            assert _send_tcp_line(sock, "PING") == "PONG"
            assert _send_tcp_line(sock, "STATUS").startswith("OK rev=")
            assert _send_tcp_line(sock, "SNAPSHOT").startswith("OK ")
            assert _send_tcp_line(sock, "UPSERT_SURFACE 1 10 20 800 600 true").startswith("OK rev=")
            assert _send_tcp_line(sock, "SHUTDOWN") == "OK BYE"

        exit_code = proc.wait(timeout=10.0)
        assert exit_code == 0, f"ghost-handsd exited with {exit_code} after SHUTDOWN"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)


def test_smoke_receipt_schema_if_present() -> None:
    receipt_env = os.environ.get("GHOST_HANDS_RECEIPT_PATH")
    require_live = os.environ.get("GHOST_HANDS_REQUIRE_LIVE") == "1"
    if not receipt_env:
        if require_live:
            pytest.fail("GHOST_HANDS_REQUIRE_LIVE=1 requires GHOST_HANDS_RECEIPT_PATH to be set")
        pytest.skip("GHOST_HANDS_RECEIPT_PATH not set")

    receipt_path = Path(receipt_env)
    assert receipt_path.is_file(), f"Receipt file does not exist: {receipt_path}"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert isinstance(receipt, dict), "Smoke receipt must be a JSON object"

    assert isinstance(receipt.get("platform"), str) and receipt["platform"]
    assert receipt.get("overall_ok") is True
    assert receipt.get("mocked") is False
    assert receipt.get("skipped") is False
    assert receipt.get("live_binary_executed") is True

    cli_status = receipt.get("cli_status")
    assert isinstance(cli_status, dict) and cli_status.get("ok") is True

    daemon_lifecycle = receipt.get("daemon_lifecycle")
    assert isinstance(daemon_lifecycle, dict)
    assert daemon_lifecycle.get("shutdown_reply") == "OK BYE"
    assert daemon_lifecycle.get("exit_code") == 0
