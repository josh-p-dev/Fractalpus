"""Behavioral tests for EI-5: downstream transmission, un-trapped escalation & hook merge."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import done_honesty_cell
from fractalpus.mcp_server.tool_cells import registry as mcp_registry
from fractalpus.mcp_server.tool_cells import smartscript_do
from fractalpus.native_cutover import harness_hook_compiler as hhc
from fractalpus.smartscripts import adhoc_interceptor
from hooks import stop_truth_check_hook
from hooks.guards import smartscript_adhoc_guard

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_ws(ws_root: Path, *, autonomy_profile: str | None = None) -> Path:
    ss_dir = ws_root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    skills: list[dict[str, Any]] = []
    for sid in ("merge-closeout", "pre-pr-verify"):
        skills.append({"skill_id": sid, "active_version": "v1", "health_state": "healthy"})
        sdir = ss_dir / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "active.json").write_text(json.dumps({"active_version": "v1"}) + "\n", encoding="utf-8")
        (sdir / "v1.manifest.json").write_text(
            json.dumps(
                {
                    "skill_id": sid,
                    "version": "v1",
                    "enabled": True,
                    "degraded": False,
                    "rollback_disabled": False,
                    "health_state": "healthy",
                }
            )
            + "\n",
            encoding="utf-8",
        )
    (ss_dir / "capability_index.json").write_text(
        json.dumps({"schema_version": "1.0", "skills": skills}) + "\n",
        encoding="utf-8",
    )
    if autonomy_profile is not None:
        (ws_root / ".ops" / "fractalpus.json").write_text(
            json.dumps({"autonomy_profile": autonomy_profile}) + "\n",
            encoding="utf-8",
        )
    return ws_root


# ---------------------------------------------------------------------------
# 1. Un-Trapped Escalation: advisory by default across ALL profiles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", [None, "careful", "balanced", "high", "ultra-aggro"])
def test_adhoc_interceptor_defaults_to_advisory_across_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
) -> None:
    monkeypatch.delenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", raising=False)
    adhoc_interceptor.clear_health_cache()
    ws = _seed_ws(tmp_path / f"ws_{profile or 'none'}", autonomy_profile=profile)

    decision = adhoc_interceptor.evaluate_shell_command(
        "gh pr merge 42 --squash; git worktree remove ../wt-42; git worktree prune",
        ws_root=ws,
        write_ledger=False,
    )
    assert decision.mode == "advisory"
    assert decision.action != "deny"
    assert decision.action == "advisory"


def test_route_command_3gear_s1_never_hard_denies(tmp_path: Path) -> None:
    adhoc_interceptor.clear_health_cache()
    ws = _seed_ws(tmp_path / "ws_s1", autonomy_profile="high")

    receipt = adhoc_interceptor.route_command_3gear(
        "python scripts/custom_domain_step.py --verify",
        ws_root=ws,
        mode="enforce",
        enable_s1=True,
        enable_s2=False,
        s1_runner=lambda *_: {
            "ok": True,
            "jev_choice": "pre-pr-verify",
            "is_operational": True,
            "jev_confidence": 0.92,
        },
        _skip_s0=True,
    )
    assert receipt.action == "advisory"
    assert receipt.action != "deny"


def test_smartscript_adhoc_guard_softens_deny_after_smartscript_or_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", "enforce")
    adhoc_interceptor.clear_health_cache()
    ws = _seed_ws(tmp_path / "ws_guard", autonomy_profile="ultra-aggro")

    payload = {
        "tool_name": "run_command",
        "tool_input": {
            "CommandLine": "gh pr merge 42 --squash; git worktree remove ../wt-42; git worktree prune",
            "Cwd": str(ws),
        },
        "cwd": str(ws),
        "smartscript_ran": True,
    }
    resp = smartscript_adhoc_guard.evaluate_pre_tool_use(payload)
    assert resp.get("decision") != "deny"
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        assert hso.get("permissionDecision") != "deny"


# ---------------------------------------------------------------------------
# 2. Custom-Hook Preservation across all 6 harness formats (idempotent!)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", hhc.SUPPORTED_TARGETS)
def test_harness_hook_compiler_preserves_user_custom_hooks_and_is_idempotent(
    tmp_path: Path,
    target: str,
) -> None:
    spec = hhc.default_canonical_spec()
    rel = hhc.TARGET_RELATIVE_PATHS[target]
    target_path = tmp_path / rel
    target_path.parent.mkdir(parents=True, exist_ok=True)

    event_map = hhc._CANONICAL_EVENT_MAP[target]
    pre_event = event_map["pre_tool_use"]
    custom_only_event = "CustomUserOnlyEvent"
    user_cmd = "python scripts/my_custom_user_guard.py"
    old_managed_cmd = "python hooks/pre_tool_use_dispatcher.py"

    if target in {"claude-code", "codex", "gemini-cli"}:
        existing: dict[str, Any] = {
            "permissions": {"allow": ["Bash"]},
            "hooks": {
                pre_event: [
                    {"matcher": "*.py", "hooks": [{"type": "command", "command": user_cmd}]},
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "command", "command": old_managed_cmd},
                            {"type": "command", "command": "echo keep-me"},
                        ],
                    },
                ],
                custom_only_event: [
                    {"matcher": "*", "hooks": [{"type": "command", "command": "echo user-only"}]}
                ],
            },
        }
    else:
        existing = {
            "user_setting": "preserve-me",
            "hooks": {
                pre_event: [
                    {"matcher": "*.py", "command": user_cmd},
                    {"matcher": "*", "command": old_managed_cmd},
                ],
                custom_only_event: [{"command": "echo user-only"}],
            },
        }

    target_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")

    r1 = hhc.sync_harnesses(spec, tmp_path, targets=(target,))
    assert r1.ok is True
    after1 = json.loads(target_path.read_text(encoding="utf-8"))
    serialized1 = json.dumps(after1)

    # User custom hooks and top-level keys are 100% preserved.
    assert user_cmd in serialized1
    assert "echo user-only" in serialized1
    assert custom_only_event in after1["hooks"]
    if target in {"claude-code", "codex", "gemini-cli"}:
        assert after1["permissions"] == {"allow": ["Bash"]}
        assert "echo keep-me" in serialized1
    else:
        assert after1["user_setting"] == "preserve-me"

    # Managed Fractalpus hook is present once (not duplicated) and idempotent on repeat sync.
    assert serialized1.count("hooks/pre_tool_use_dispatcher.py") == 1

    r2 = hhc.sync_harnesses(spec, tmp_path, targets=(target,))
    assert r2.ok is True
    assert r2.unchanged == (target,)
    after2 = json.loads(target_path.read_text(encoding="utf-8"))
    assert after2 == after1


# ---------------------------------------------------------------------------
# 3. MCP Registry descriptions & smartscript_do receipt distinction
# ---------------------------------------------------------------------------


def test_registry_descriptions_distinguish_operational_ok_from_objective() -> None:
    descs = {entry[0]: entry[1] for entry in mcp_registry.BUILTIN_TOOL_DEFS}
    for tool_name in ("fractalpus_smartscript_run", "fractalpus_do"):
        text = descs[tool_name]
        assert "operational_ok" in text
        assert "objective" in text


def test_smartscript_do_receipt_includes_scope_note_when_not_outcome_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.smartscripts.runtime as ss_runtime

    class _FakeRuntime:
        def __init__(self, store_dir: Path) -> None:
            self.store_dir = store_dir

        def run(self, skill_id: str, inputs: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "exit_code": 0, "skill_id": skill_id}

    monkeypatch.setattr(ss_runtime, "SmartScriptRuntime", _FakeRuntime)
    monkeypatch.setattr(ss_runtime, "get_skill_status", lambda **_: {"healthy": True})

    out = smartscript_do.tool_fractalpus_smartscript_run(
        {"skill_id": "pre-pr-verify", "mode": "execute", "params": {}},
        tmp_path,
    )
    assert out["operational_ok"] is True
    assert out["outcome_verified"] is False
    assert "scope_note" in out
    assert "operational_ok" in out["scope_note"]


# ---------------------------------------------------------------------------
# 4. done_honesty_cell & stop_truth_check_hook enforce objective_status
# ---------------------------------------------------------------------------


def test_done_honesty_cell_rejects_complete_with_unverified_remaining_or_preflight_only() -> None:
    errs1 = done_honesty_cell._validate_honesty_fields(
        {
            "objective_status": "complete",
            "unverified_remaining": ["end-to-end live check"],
        }
    )
    assert any("objective_complete_with_unverified_remaining" in e for e in errs1)

    errs2 = done_honesty_cell._validate_honesty_fields(
        {
            "objective_status": "complete",
            "receipts": {"kind": "smartscript_preflight", "exit_code": 0, "outcome_verified": False},
        }
    )
    assert "objective_complete_operational_preflight_only" in errs2

    # Partial status with unverified remaining is honest and allowed.
    errs3 = done_honesty_cell._validate_honesty_fields(
        {
            "objective_status": "partial",
            "unverified_remaining": ["end-to-end live check"],
        }
    )
    assert errs3 == []


def test_stop_truth_check_hook_flags_complete_with_unverified_remaining_and_preflight_only() -> None:
    v1 = stop_truth_check_hook.handle_event(
        {
            "objective_status": "complete",
            "unverified_remaining": ["downstream behavioral proof"],
        }
    )
    assert v1["ok"] is False
    assert "objective_complete_with_unverified_remaining" in v1["violations"]

    v2 = stop_truth_check_hook.handle_event(
        {
            "objective_status": "complete",
            "receipts": {"kind": "smartscript_preflight", "exit_code": 0, "outcome_verified": False},
        }
    )
    assert v2["ok"] is False
    assert "objective_complete_operational_preflight_only" in v2["violations"]


# ---------------------------------------------------------------------------
# 5. Teaching at the source is concise & domain-agnostic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "pcp/base.md",
        "skills/smartscripts/SKILL.md",
    ],
)
def test_docs_contain_domain_agnostic_completion_invariant(rel_path: str) -> None:
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    low = text.lower()
    assert "operational_ok" in low
    assert "objective_status" in low
    for forbidden in ("lithic life", "josh-twin", "voice call"):
        assert forbidden not in low
