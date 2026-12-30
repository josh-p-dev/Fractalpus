"""Behavioral and parity tests for pure-Blood S0 hooks cutover and warm IPC daemon."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib
from fractalpus.hooks_s0_cutover import (
    build_native_command,
    dispatch_post_invocation,
    dispatch_post_tool_use,
    dispatch_pre_invocation,
    dispatch_pre_tool_use,
    resolve_native_hooks_binary,
    run_cutover_benchmark,
)
from hooks.hook_daemon import (
    ensure_daemon_running,
    ping_daemon,
    stop_daemon,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_resolve_native_hooks_binary_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_HOOKS_NATIVE_BIN", str(fake_bin))

    resolved = resolve_native_hooks_binary()
    assert resolved is not None
    assert Path(resolved).resolve() == fake_bin.resolve()

    missing_bin = tmp_path / "does-not-exist"
    monkeypatch.setenv("FRACTALPUS_HOOKS_NATIVE_BIN", str(missing_bin))
    assert resolve_native_hooks_binary() is None


@pytest.mark.parametrize(
    "disable_var",
    ["FRACTALPUS_DISABLE_NATIVE_HOOKS", "FRACTALPUS_DISABLE_NATIVE_BLOOD"],
)
def test_resolve_native_hooks_binary_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disable_var: str
) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_HOOKS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv(disable_var, "1")

    assert resolve_native_hooks_binary() is None


def test_build_native_command_unified_and_standalone() -> None:
    unified_path = Path("/usr/local/bin/fractalpus-native")
    unified = build_native_command(unified_path, "pre_tool_use")
    assert unified == [str(unified_path), "hooks", "pre-tool-use"]

    standalone_path = Path("/usr/local/bin/fractalpus-hooks")
    standalone = build_native_command(standalone_path, "pre_tool_use")
    assert standalone == [str(standalone_path), "pre-tool-use"]


def test_warm_ipc_daemon_fallback_pre_tool_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        benign = dispatch_pre_tool_use(
            {"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}},
            repo_root=tmp_path,
            state_path=state_path,
            daemon_timeout_s=5.0,
        )
        assert benign.ok is True
        assert benign.backend == "ipc_daemon"
        assert benign.response.get("decision") == "allow"

        dangerous = dispatch_pre_tool_use(
            {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push --force origin main"},
            },
            repo_root=tmp_path,
            state_path=state_path,
        )
        assert dangerous.ok is True
        assert dangerous.backend == "ipc_daemon"
        assert dangerous.response.get("decision") == "deny"

        env_read = dispatch_pre_tool_use(
            {"tool_name": "read_file", "tool_input": {"Path": str(tmp_path / ".env")}},
            repo_root=tmp_path,
            state_path=state_path,
        )
        assert env_read.ok is True
        assert env_read.backend == "ipc_daemon"
        assert env_read.response.get("decision") == "deny"
    finally:
        stop_daemon(state_path=state_path)


def test_all_four_events_via_warm_ipc_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        for fn, payload in (
            (
                dispatch_pre_tool_use,
                {"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}},
            ),
            (
                dispatch_post_tool_use,
                {"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}},
            ),
            (dispatch_pre_invocation, {"cwd": str(tmp_path)}),
            (dispatch_post_invocation, {"cwd": str(tmp_path)}),
        ):
            res = fn(payload, repo_root=tmp_path, state_path=state_path, daemon_timeout_s=10.0)
            assert res.ok is True
            assert res.backend == "ipc_daemon"
            assert isinstance(res.response, dict)
    finally:
        stop_daemon(state_path=state_path)


def test_resolve_caller_level_topology_guard_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    l1_cid = "cid-l1-coordinator"
    l3_cid = "cid-l3-worker"
    (shifts_dir / f"{l1_cid}.json").write_text(
        json.dumps({"conversation_id": l1_cid, "level": "L1"}),
        encoding="utf-8",
    )
    (shifts_dir / f"{l3_cid}.json").write_text(
        json.dumps({"conversation_id": l3_cid, "level": "L3"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    monkeypatch.setenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", "1")
    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        l1_res = dispatch_pre_tool_use(
            {
                "conversationId": l1_cid,
                "cwd": str(tmp_path),
                "tool_name": "write_file",
                "tool_input": {"Path": str(tmp_path / "src" / "app.py"), "Content": "x = 1\n"},
            },
            repo_root=tmp_path,
            state_path=state_path,
            daemon_timeout_s=10.0,
        )
        assert l1_res.ok is True
        assert l1_res.backend == "ipc_daemon"
        assert l1_res.response.get("decision") == "deny"
        assert "TOPOLOGY" in str(l1_res.response.get("reason", "")).upper()

        l3_res = dispatch_pre_tool_use(
            {
                "conversationId": l3_cid,
                "cwd": str(tmp_path),
                "tool_name": "write_file",
                "tool_input": {"Path": str(tmp_path / "src" / "app.py"), "Content": "x = 1\n"},
            },
            repo_root=tmp_path,
            state_path=state_path,
            daemon_timeout_s=10.0,
        )
        assert l3_res.ok is True
        assert l3_res.backend == "ipc_daemon"
        assert l3_res.response.get("decision") == "allow"
    finally:
        stop_daemon(state_path=state_path)


def test_memory_cone_injection_via_warm_ipc_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        res = dispatch_pre_tool_use(
            {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git status"},
                "memory_cone": "[MEMORY-CONE] test-digest",
            },
            repo_root=tmp_path,
            state_path=state_path,
            daemon_timeout_s=10.0,
        )
        assert res.ok is True
        assert res.backend == "ipc_daemon"
        assert res.response.get("decision") == "allow"
        haystack = json.dumps(res.response)
        assert "test-digest" in haystack
    finally:
        stop_daemon(state_path=state_path)


def test_stale_endpoint_recovery(tmp_path: Path) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = {"host": "127.0.0.1", "port": 1, "pid": 999999}
    state_path.write_text(json.dumps(stale), encoding="utf-8")

    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        endpoint = json.loads(state_path.read_text(encoding="utf-8"))
        assert endpoint.get("pid") != stale["pid"]
        assert endpoint.get("port") != stale["port"]
        ping = ping_daemon(state_path=state_path)
        assert ping.get("ok") is True
    finally:
        stop_daemon(state_path=state_path)


def test_live_cutover_benchmark_schema(tmp_path: Path) -> None:
    state_path = tmp_path / ".ops" / "hook_daemon.json"
    try:
        result = run_cutover_benchmark(
            iterations=5,
            event_type="PreToolUse",
            repo_root=tmp_path,
        )
        assert isinstance(result, dict)
        assert "native_s0" in result
        assert isinstance(result["native_s0"].get("native_available"), bool)

        ipc = result["ipc_daemon_fallback"]
        assert ipc.get("daemon_available") is True
        for key in ("p50_ms", "p95_ms", "p99_ms"):
            assert isinstance(ipc.get(key), (int, float))
        assert ipc.get("ok_count") == 5
        assert ipc.get("error_count") == 0
    finally:
        stop_daemon(state_path=state_path)


def test_hooks_pure_stdlib_isolation() -> None:
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []


def test_live_dispatcher_entrypoints_route_through_warm_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise live pre/post dispatcher entrypoints wired to `fractalpus.hooks_s0_cutover`."""
    from hooks import post_tool_use_dispatcher, pre_tool_use_dispatcher

    state_path = tmp_path / ".ops" / "hook_daemon.json"
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    monkeypatch.setenv("FRACTALPUS_USE_HOOK_DAEMON", "1")

    ensure_daemon_running(repo_root=tmp_path, state_path=state_path)
    try:
        pre_res = pre_tool_use_dispatcher.dispatch_pre_tool_use(
            {
                "cwd": str(tmp_path),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                "memory_cone": "[MEMORY-CONE] live-entry",
            },
            allow_native=True,
        )
        assert isinstance(pre_res, dict)
        assert pre_res.get("decision") == "allow"

        post_res = post_tool_use_dispatcher.dispatch_post_tool_use(
            {
                "cwd": str(tmp_path),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                "toolResult": {"stdout": "ok"},
            },
            allow_native=True,
        )
        assert isinstance(post_res, dict)
    finally:
        stop_daemon(state_path=state_path)
