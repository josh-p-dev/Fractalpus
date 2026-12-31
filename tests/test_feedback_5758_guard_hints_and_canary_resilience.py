"""Tests for FL-2 (#5768): actionable S0 deny hints & stripped_path_canary timeout retry resilience."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.hook_isolation_canary import (
    audit_hooks_pure_stdlib,
    run_stripped_path_hook_canary,
)
from fractalpus.local_self_upgrade import (
    _format_stripped_path_failure_note,
    _verify_plugin_slot,
)
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import (
    check_edits_swarm_and_l2_delegation,
    check_invoke_subagent_allowlist,
)
from hooks.guards.ops_guards import (
    _format_l0_ops_guard,
    _format_l1_execution_guard,
)
from hooks.guards.schedule_guard import (
    _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON,
    check_bus_child_wait_schedule,
)
from hooks.guards.topology_ceiling import _detect_illegal_tier_launch


def _ctx(
    *,
    tool_name: str,
    args: dict[str, Any],
    level: str = "L0",
    harness: str = "antigravity",
    l2_mode: str = "strict",
    law_val: str = "org_bus:L1",
    ws_root: Path | None = None,
) -> GuardContext:
    return GuardContext(
        payload={"level": level, "toolCall": {"name": tool_name, "args": args}},
        tool_name=tool_name,
        args=args,
        harness=harness,
        ws_root=ws_root,
        level=level,
        topo={"fanout_law": {"L0": "org_bus:L1", "L1": "org_bus:L2", "L2": "org_bus:L3"}},
        law_val=law_val,
        l2_mode=l2_mode,
        velocity_tier="L",
        forbid_edit_levels=frozenset({"L0", "L1"}),
        sniper_max_files=None,
    )


def _extract_deny_reason(resp: dict[str, Any] | None) -> str:
    assert isinstance(resp, dict)
    decision = str(
        resp.get("decision")
        or (resp.get("hookSpecificOutput") or {}).get("permissionDecision")
        or ""
    ).strip().lower()
    assert decision in {"deny", "block"}
    return str(
        resp.get("reason")
        or (resp.get("hookSpecificOutput") or {}).get("permissionDecisionReason")
        or ""
    )


# ---------------------------------------------------------------------------
# 1. Actionable 1-line copy-pasteable S0 deny hints
# ---------------------------------------------------------------------------


def test_schedule_guard_deny_includes_actionable_fix_hint() -> None:
    resp = check_bus_child_wait_schedule(
        _ctx(tool_name="schedule", args={"DurationSeconds": 60, "Prompt": "check child"})
    )
    reason = _extract_deny_reason(resp)
    assert reason == _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON
    assert "Fix (1 line):" in reason
    assert "zero polling tasks" in reason
    assert "send_message" in reason
    assert "fractalpus autopilot start --background --subsystems heartbeat" in reason


@pytest.mark.parametrize("reason_label", ["polling loop", "gh pr checks loop"])
def test_ops_guards_polling_reasons_include_actionable_fix_hint(reason_label: str) -> None:
    l0_msg = _format_l0_ops_guard(reason_label, escalation_level="block", count=3)
    assert "[L0-OPS GUARD]" in l0_msg
    assert "chief_of_staff" in l0_msg
    assert "fractalpus bus launch-one --level L1 --role chief_of_staff" in l0_msg
    assert "Fix (1 line):" in l0_msg
    assert "fractalpus bus status" in l0_msg
    assert "fractalpus autopilot start --background --subsystems heartbeat" in l0_msg

    l1_msg = _format_l1_execution_guard(reason_label, escalation_level="block", count=3)
    assert "[L1-EXEC GUARD]" in l1_msg
    assert "fractalpus bus launch" in l1_msg
    assert "Fix (1 line):" in l1_msg
    assert "fractalpus bus status" in l1_msg
    assert "fractalpus autopilot start --background --subsystems heartbeat" in l1_msg


def test_ops_guards_non_polling_reason_stays_concise() -> None:
    l0_msg = _format_l0_ops_guard("git push", escalation_level="block", count=3)
    assert "[L0-OPS GUARD]" in l0_msg
    assert "Fix (1 line):" not in l0_msg

    l1_msg = _format_l1_execution_guard("pytest", escalation_level="block", count=3)
    assert "[L1-EXEC GUARD]" in l1_msg
    assert "Fix (1 line):" not in l1_msg


@pytest.mark.parametrize(
    ("level", "expected_next"),
    [("L0", "L1"), ("L1", "L2"), ("L2", "L3")],
)
def test_invoke_subagent_allowlist_deny_includes_tier_matched_fix_hint(
    level: str, expected_next: str
) -> None:
    resp = check_invoke_subagent_allowlist(
        _ctx(
            tool_name="invoke_subagent",
            args={"TypeName": "research", "Prompt": "investigate"},
            level=level,
            law_val=f"org_bus:{expected_next}",
        )
    )
    reason = _extract_deny_reason(resp)
    assert "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK:" in reason
    assert f"Fix (1 line): `fractalpus bus launch-one --level {expected_next} --role researcher" in reason
    assert "fractalpus bus launch --manifest <MANIFEST.json>" in reason


@pytest.mark.parametrize(
    ("level", "expected_next", "law_val"),
    [
        ("L0", "L1", "org_bus:L1"),
        ("L1", "L2", "org_bus:L2"),
        ("L2", "L3", "org_bus:L3"),
    ],
)
def test_swarm_add_deny_includes_tier_matched_fix_hint(
    level: str, expected_next: str, law_val: str
) -> None:
    resp = check_edits_swarm_and_l2_delegation(
        _ctx(
            tool_name="swarm",
            args={"action": "add", "name": "worker-1", "brief": "do work"},
            level=level,
            law_val=law_val,
            l2_mode="strict",
        )
    )
    reason = _extract_deny_reason(resp)
    assert f"Fix (1 line): `fractalpus bus launch-one --level {expected_next} --role builder" in reason
    assert "fractalpus bus launch --manifest <MANIFEST.json>" in reason


def test_swarm_add_l2_strict_mode_without_strict_law_includes_fix_hint() -> None:
    resp = check_edits_swarm_and_l2_delegation(
        _ctx(
            tool_name="swarm",
            args={"action": "add", "name": "worker-1", "brief": "do work"},
            level="L2",
            law_val="org_bus:L3 | swarm:worker",
            l2_mode="strict",
        )
    )
    reason = _extract_deny_reason(resp)
    assert "STRICT L2->L3 BLOCK:" in reason
    assert "Fix (1 line): `fractalpus bus launch-one --level L3 --role builder" in reason
    assert "fractalpus bus launch --manifest <MANIFEST.json>" in reason


@pytest.mark.parametrize(
    ("caller", "cmd", "expected_code", "expected_next"),
    [
        ("L0", "fractalpus bus launch-sniper --slot s --brief-file b.md", "L0_SNIPER_FORBIDDEN", "L1"),
        ("L0", "fractalpus bus launch-one --level L2 --slot s", "TIER_SKIP_L0", "L1"),
        ("L1", "fractalpus bus launch-one --level L3 --slot s", "TIER_ADJACENCY_L1", "L2"),
        ("L1", "fractalpus bus launch-one --level L1 --slot s", "TIER_ADJACENCY_L1", "L2"),
        ("L2", "fractalpus bus launch-one --level L1 --slot s", "TIER_ADJACENCY_L2", "L3"),
        ("L2", "fractalpus bus launch-one --level L2 --slot s", "TIER_ADJACENCY_L2", "L3"),
    ],
)
def test_topology_ceiling_illegal_tier_launch_includes_fix_hint(
    caller: str, cmd: str, expected_code: str, expected_next: str
) -> None:
    res = _detect_illegal_tier_launch(caller, cmd)
    assert res is not None
    code, msg = res
    assert code == expected_code
    assert "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK:" in msg
    assert "Replace with:" in msg
    assert f"Fix (1 line): `fractalpus bus launch-one --level {expected_next} --role builder" in msg
    assert "fractalpus bus launch --manifest <MANIFEST.json>" in msg


def test_hooks_pure_stdlib_audit_passes() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    violations = audit_hooks_pure_stdlib(repo_root / "hooks")
    assert violations == []


# ---------------------------------------------------------------------------
# 2. stripped_path_canary CPU-load timeout retry resilience
# ---------------------------------------------------------------------------


def _write_hooks_manifest(
    tmp_path: Path,
    command: str,
    *,
    event: str = "PreToolUse",
    entry: str = "test_hook",
) -> Path:
    manifest = tmp_path / "hooks.json"
    manifest.write_text(
        json.dumps(
            {
                entry: {
                    "enabled": True,
                    event: [{"command": command, "timeout": 10}],
                }
            }
        ),
        encoding="utf-8",
    )
    return manifest


def _abs_python_cmd() -> str:
    return f'"{sys.executable}" -I -S -B -c "pass"'


def test_stripped_path_canary_early_return_error_telemetry(tmp_path: Path) -> None:
    res_missing = run_stripped_path_hook_canary(tmp_path, hooks_json_path=tmp_path / "nope.json")
    assert res_missing["ok"] is False
    assert res_missing["transient_timeout_retries"] == 0
    assert res_missing["all_failures_transient_timeout"] is False
    assert res_missing["failure_classification"] == "genuine_breakage"

    bad = tmp_path / "hooks.json"
    bad.write_text("{not-json", encoding="utf-8")
    res_invalid = run_stripped_path_hook_canary(tmp_path, hooks_json_path=bad)
    assert res_invalid["ok"] is False
    assert res_invalid["transient_timeout_retries"] == 0
    assert res_invalid["all_failures_transient_timeout"] is False
    assert res_invalid["failure_classification"] == "genuine_breakage"


def test_stripped_path_canary_recovers_after_transient_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_hooks_manifest(tmp_path, _abs_python_cmd())
    calls = {"n": 0}

    def _fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls["n"] += 1
        if calls["n"] < 3:
            raise subprocess.TimeoutExpired(cmd="hook", timeout=10)
        return subprocess.CompletedProcess(
            args=["hook"],
            returncode=0,
            stdout=json.dumps({"decision": "allow"}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(
        "fractalpus.hook_isolation_canary._run_shell_command_under_stripped_path",
        _fake_run,
    )
    res = run_stripped_path_hook_canary(
        tmp_path,
        hooks_json_path=manifest,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )
    assert res["ok"] is True
    assert res["failed_count"] == 0
    assert res["transient_timeout_retries"] == 2
    assert res["all_failures_transient_timeout"] is False
    assert res["failure_classification"] == "ok"
    row = res["results"][0]
    assert row["ok"] is True
    assert row["attempts"] == 3
    assert row["retried_after_timeout"] is True
    assert row["failure_kind"] is None


def test_stripped_path_canary_exhausted_timeouts_fail_closed_and_classify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_hooks_manifest(tmp_path, _abs_python_cmd())

    def _always_timeout(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd="hook", timeout=10)

    monkeypatch.setattr(
        "fractalpus.hook_isolation_canary._run_shell_command_under_stripped_path",
        _always_timeout,
    )
    res = run_stripped_path_hook_canary(
        tmp_path,
        hooks_json_path=manifest,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )
    assert res["ok"] is False
    assert res["failed_count"] == 1
    assert res["transient_timeout_retries"] == 2
    assert res["all_failures_transient_timeout"] is True
    assert res["failure_classification"] == "transient_cpu_load_timeout"
    row = res["results"][0]
    assert row["ok"] is False
    assert row["attempts"] == 3
    assert row["retried_after_timeout"] is True
    assert row["failure_kind"] == "transient_cpu_load_timeout"


@pytest.mark.parametrize(
    ("case", "command", "expected_kind"),
    [
        ("bare_python", "python hooks/pre_tool_use_dispatcher.py", "bare_python_executable"),
        ("nonzero_exit", _abs_python_cmd(), "nonzero_exit"),
        ("invalid_stdout", _abs_python_cmd(), "invalid_pre_tool_use_stdout"),
        ("os_error", _abs_python_cmd(), "os_error"),
    ],
)
def test_stripped_path_canary_genuine_breakage_never_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    command: str,
    expected_kind: str,
) -> None:
    manifest = _write_hooks_manifest(tmp_path, command)
    calls = {"n": 0}

    def _fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls["n"] += 1
        if case == "nonzero_exit":
            return subprocess.CompletedProcess(args=["hook"], returncode=2, stdout=b"", stderr=b"boom")
        if case == "invalid_stdout":
            return subprocess.CompletedProcess(args=["hook"], returncode=0, stdout=b"not-json", stderr=b"")
        if case == "os_error":
            raise OSError("exec failed")
        raise AssertionError("bare_python must not spawn subprocess")

    monkeypatch.setattr(
        "fractalpus.hook_isolation_canary._run_shell_command_under_stripped_path",
        _fake_run,
    )
    res = run_stripped_path_hook_canary(
        tmp_path,
        hooks_json_path=manifest,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )
    assert res["ok"] is False
    assert res["failed_count"] == 1
    assert res["transient_timeout_retries"] == 0
    assert res["all_failures_transient_timeout"] is False
    assert res["failure_classification"] == "genuine_breakage"
    row = res["results"][0]
    assert row["ok"] is False
    assert row["attempts"] == 1
    assert row["retried_after_timeout"] is False
    assert row["failure_kind"] == expected_kind
    if case == "bare_python":
        assert calls["n"] == 0
    else:
        assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 3. local_self_upgrade.py surfaces stripped_path_failure_kind clearly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stripped_ok", "failure_kind", "expect_transient_hint"),
    [
        (True, "ok", False),
        (False, "transient_cpu_load_timeout", True),
        (False, "genuine_breakage", False),
    ],
)
def test_verify_plugin_slot_surfaces_stripped_path_failure_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripped_ok: bool,
    failure_kind: str,
    expect_transient_hint: bool,
) -> None:
    captured_kwargs: dict[str, Any] = {}

    monkeypatch.setattr("fractalpus.local_self_upgrade._tree_has_nul_text_files", lambda _root: [])
    monkeypatch.setattr("fractalpus.local_self_upgrade.audit_hooks_pure_stdlib", lambda _hooks: [])
    monkeypatch.setattr(
        "fractalpus.local_self_upgrade.run_hook_isolation_canary",
        lambda *_args, **_kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "fractalpus.local_self_upgrade.run_native_deny_parity_canary",
        lambda *_args, **_kwargs: {"ok": True},
    )

    def _fake_stripped(_root: Path, **kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return {
            "ok": stripped_ok,
            "failure_classification": failure_kind,
            "results": [] if stripped_ok else [{"entry": "hook_a", "error": "TimeoutExpired"}],
        }

    monkeypatch.setattr(
        "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
        _fake_stripped,
    )

    info = _verify_plugin_slot(tmp_path, [sys.executable])
    assert captured_kwargs.get("timeout_retries") == 2
    assert info["ok"] is stripped_ok
    assert info["stripped_path_canary_ok"] is stripped_ok
    assert info["stripped_path_failure_kind"] == failure_kind

    note = _format_stripped_path_failure_note(info)
    if stripped_ok:
        assert note == ""
    elif expect_transient_hint:
        assert "transient_cpu_load_timeout" in note
        assert "retry upgrade when CPU load settles" in note
    else:
        assert "genuine_breakage" in note
        assert "retry upgrade when CPU load settles" not in note
