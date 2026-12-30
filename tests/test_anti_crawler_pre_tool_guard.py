"""Behavioral acceptance tests for anti_crawler_guard wired into pre_tool_use_dispatcher."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from hooks.anti_crawler_guard import evaluate as evaluate_anti_crawler
from hooks.pre_tool_use_dispatcher import dispatch_pre_tool_use


@pytest.fixture(autouse=True)
def _clear_managed_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid shift_staleness_guard blocking synthetic test payloads."""
    monkeypatch.setenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", "1")
    for var in (
        "FRACTALPUS_CONVERSATION_ID",
        "FRACTALPUS_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(var, raising=False)


def _is_denied(resp: dict[str, Any]) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() in {"deny", "block"}:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
            return True
        if str(hso.get("decision") or "").strip().lower() in {"deny", "block"}:
            return True
    return False


def _extract_reason(resp: dict[str, Any]) -> str:
    if not isinstance(resp, dict):
        return ""
    direct = str(resp.get("reason") or "").strip()
    if direct:
        return direct
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        for key in ("permissionDecisionReason", "reason", "additionalContext"):
            val = str(hso.get(key) or "").strip()
            if val:
                return val
    return ""


def _extract_additional_context(resp: dict[str, Any]) -> str:
    if not isinstance(resp, dict):
        return ""
    parts: list[str] = []
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac.strip():
        parts.append(ac.strip())
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac.strip() and hac.strip() not in parts:
            parts.append(hac.strip())
    return "\n".join(parts)


def _antigravity_payload(
    command: str,
    *,
    tool_name: str = "run_command",
    cwd: str,
) -> dict[str, Any]:
    input_key = "CommandLine" if tool_name == "run_command" else "command"
    return {
        "tool_name": tool_name,
        "tool_input": {input_key: command},
        "cwd": cwd,
    }


def _codex_payload(
    command: str,
    *,
    tool_name: str = "Bash",
    cwd: str,
) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "cwd": cwd,
    }


UNBOUNDED_CRAWL_COMMANDS: list[str] = [
    r"Get-ChildItem -Recurse C:\Us" + r"ers\foo\AppData",
    "gci -Recurse node_modules",
    "find / -name foo",
    "Get-ChildItem -Recurse target",
    "du -a /",
    "tree /",
    "grep -r foo /",
]

BOUNDED_SCOPED_COMMANDS: list[str] = [
    "Get-ChildItem -Depth 2 fractalpus/",
    'find tests -maxdepth 2 -name "*.py"',
    'rg "def foo" fractalpus/',
    "Get-ChildItem -Recurse -Depth 3 fractalpus/",
]

ACTIONABLE_ALTERNATIVE_TOKENS: tuple[str, ...] = (
    "-depth",
    "-maxdepth",
    "-d 2",
    "-l 2",
    "rg",
)


@pytest.mark.parametrize("command", UNBOUNDED_CRAWL_COMMANDS)
def test_unbounded_crawl_denied_with_actionable_alternative(
    command: str,
    tmp_path: Path,
) -> None:
    payload = _antigravity_payload(command, tool_name="run_command", cwd=str(tmp_path))
    resp = dispatch_pre_tool_use(payload, allow_native=False)

    assert resp.get("decision") == "deny", f"Expected deny for {command!r}, got {resp!r}"
    reason = _extract_reason(resp)
    assert reason, f"Expected non-empty deny reason for {command!r}"
    reason_lower = reason.lower()
    assert any(tok in reason_lower for tok in ACTIONABLE_ALTERNATIVE_TOKENS), (
        f"Expected actionable scoped alternative (-Depth / -maxdepth / -d 2 / -L 2 / rg) "
        f"in reason for {command!r}, got: {reason!r}"
    )


@pytest.mark.parametrize("tool_name", ["bash", "powershell", "run_command"])
def test_unbounded_crawl_denied_across_shell_aliases(
    tool_name: str,
    tmp_path: Path,
) -> None:
    payload = _antigravity_payload("find / -name foo", tool_name=tool_name, cwd=str(tmp_path))
    resp = dispatch_pre_tool_use(payload, allow_native=False)

    assert _is_denied(resp), f"Expected deny for tool_name={tool_name!r}, got {resp!r}"
    reason = _extract_reason(resp).lower()
    assert any(tok in reason for tok in ACTIONABLE_ALTERNATIVE_TOKENS), (
        f"Expected actionable alternative in reason for tool_name={tool_name!r}, got: {reason!r}"
    )


def test_unbounded_crawl_latency_under_5ms(tmp_path: Path) -> None:
    payloads = [
        _antigravity_payload(cmd, cwd=str(tmp_path)) for cmd in UNBOUNDED_CRAWL_COMMANDS
    ]

    # Warm up module/regex caches before measuring.
    for payload in payloads:
        res = evaluate_anti_crawler(payload)
        assert _is_denied(res)

    iterations = 50
    t0 = time.perf_counter()
    for _ in range(iterations):
        for payload in payloads:
            res = evaluate_anti_crawler(payload)
            assert _is_denied(res)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    avg_ms = elapsed_ms / (iterations * len(payloads))
    assert avg_ms < 5.0, f"Expected <5ms average latency per call, got {avg_ms:.3f}ms"


@pytest.mark.parametrize("command", BOUNDED_SCOPED_COMMANDS)
def test_bounded_and_scoped_scans_not_denied(command: str, tmp_path: Path) -> None:
    payload = _antigravity_payload(command, tool_name="run_command", cwd=str(tmp_path))
    resp = dispatch_pre_tool_use(payload, allow_native=False)

    assert not _is_denied(resp), f"False positive deny on bounded/scoped command {command!r}: {resp!r}"
    assert resp.get("decision") != "deny"


def test_worktree_cargo_advisories_codex_and_antigravity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    wt_dir = tmp_path / "repo-wt-4813"
    wt_dir.mkdir(parents=True, exist_ok=True)
    wt_cwd = str(wt_dir)

    # Codex/Claude harness: non-deny + additionalContext mentions CARGO_TARGET_DIR and BelowNormal.
    codex_payload = _codex_payload("cargo test", tool_name="Bash", cwd=wt_cwd)
    codex_resp = dispatch_pre_tool_use(codex_payload, allow_native=False)
    assert not _is_denied(codex_resp), f"Unexpected deny on cargo test (Codex): {codex_resp!r}"
    ctx = _extract_additional_context(codex_resp)
    assert "CARGO_TARGET_DIR" in ctx, (
        f"Expected CARGO_TARGET_DIR advisory in additionalContext, got: {ctx!r}"
    )
    assert "BelowNormal" in ctx, (
        f"Expected BelowNormal advisory in additionalContext, got: {ctx!r}"
    )

    # Antigravity harness: non-deny (strict protojson strips additionalContext cleanly).
    ag_payload = _antigravity_payload("cargo test", tool_name="run_command", cwd=wt_cwd)
    ag_resp = dispatch_pre_tool_use(ag_payload, allow_native=False)
    assert not _is_denied(ag_resp), f"Unexpected deny on cargo test (Antigravity): {ag_resp!r}"


def test_cargo_target_dir_suppresses_shared_cache_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    wt_dir = tmp_path / "repo-wt-4813"
    wt_dir.mkdir(parents=True, exist_ok=True)
    wt_cwd = str(wt_dir)

    # Case 1: CARGO_TARGET_DIR set inline in the command string.
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    inline_payload = _codex_payload(
        "CARGO_TARGET_DIR=D:/shared-target cargo test",
        tool_name="Bash",
        cwd=wt_cwd,
    )
    inline_resp = dispatch_pre_tool_use(inline_payload, allow_native=False)
    assert not _is_denied(inline_resp), f"Unexpected deny on inline CARGO_TARGET_DIR: {inline_resp!r}"
    inline_ctx = _extract_additional_context(inline_resp)
    assert "CARGO_TARGET_DIR" not in inline_ctx, (
        f"Should not emit missing CARGO_TARGET_DIR hint when set inline, got: {inline_ctx!r}"
    )

    # Case 2: CARGO_TARGET_DIR set in process environment.
    monkeypatch.setenv("CARGO_TARGET_DIR", "D:/shared-target")
    env_payload = _codex_payload("cargo test", tool_name="Bash", cwd=wt_cwd)
    env_resp = dispatch_pre_tool_use(env_payload, allow_native=False)
    assert not _is_denied(env_resp), f"Unexpected deny when CARGO_TARGET_DIR in env: {env_resp!r}"
    env_ctx = _extract_additional_context(env_resp)
    assert "CARGO_TARGET_DIR" not in env_ctx, (
        f"Should not emit missing CARGO_TARGET_DIR hint when set in env, got: {env_ctx!r}"
    )
