"""Unit and concurrency stress tests for W12 adaptive topology guard changes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import fractal_topology_guard as guard  # noqa: E402


def _write_ops_config(repo: Path, topology: dict) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": topology}),
        encoding="utf-8",
    )


def _edit_payload(
    repo: Path,
    art_dir: Path,
    rel_path: str,
    **extra,
) -> dict:
    payload = {
        "cwd": str(repo),
        "level": "L2",
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel_path)}},
    }
    payload.update(extra)
    return payload


def _swarm_add_payload(repo: Path, art_dir: Path, **extra) -> dict:
    payload = {
        "cwd": str(repo),
        "level": "L2",
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-a", "brief": "do work"}},
    }
    payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# 1. 50-thread concurrent _l2_state_lock / _modify_l2_state stress test
# ---------------------------------------------------------------------------

def test_l2_state_lock_50_threads_no_permission_error_and_exact_count(tmp_path: Path) -> None:
    art_dir = tmp_path / "art_stress"
    art_dir.mkdir(parents=True, exist_ok=True)
    lock_path = tmp_path / "stress.lock"
    payload = {"artifactDirectoryPath": str(art_dir), "cwd": str(tmp_path)}

    num_threads = 50
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []

    def _hammer_lock(idx: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            with guard._l2_state_lock(lock_path, timeout_s=5.0):
                pass

            def _inc(st: dict) -> tuple[bool, int]:
                count = int(st.get("l3_delegations") or 0) + 1
                st["l3_delegations"] = count
                return True, count

            guard._modify_l2_state(payload, _inc)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(_hammer_lock, i) for i in range(num_threads)]
        for fut in futures:
            fut.result()

    assert errors == [], f"Unexpected errors under 50-thread contention: {errors}"
    final_state = guard._load_l2_state(payload)
    assert final_state["l3_delegations"] == num_threads


# ---------------------------------------------------------------------------
# 2. Sniper precedence under strict + l2_direct_edit_soft_limit == 0
# ---------------------------------------------------------------------------

def test_sniper_valid_up_to_3_low_risk_files_allowed(tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / "art_sniper_ok"

    for name in ("scripts/a.py", "scripts/b.py", "scripts/c.py"):
        res = guard.handle_payload(_edit_payload(tmp_path, art, name, sniper=True))
        assert res.get("decision") == "allow", (name, res)

    # 4th file exceeds cap -> deny
    fourth = guard.handle_payload(_edit_payload(tmp_path, art, "scripts/d.py", sniper=True))
    assert fourth.get("decision") == "deny", fourth
    assert "cap exceeded" in fourth["reason"].lower()


def test_sniper_files_explicit_critical_allowed_and_undeclared_denied(tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / "art_sniper_files"
    declared = ["hooks/fractal_topology_guard.py", "scripts/helper.py"]

    ok_crit = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            "hooks/fractal_topology_guard.py",
            sniper=True,
            sniper_files=declared,
        )
    )
    assert ok_crit.get("decision") == "allow", ok_crit

    ok_helper = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            "scripts/helper.py",
            sniper=True,
            sniper_files=declared,
        )
    )
    assert ok_helper.get("decision") == "allow", ok_helper

    undeclared = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            "scripts/other.py",
            sniper=True,
            sniper_files=declared,
        )
    )
    assert undeclared.get("decision") == "deny", undeclared
    assert "sniper_files" in undeclared["reason"]


def test_legacy_sniper_without_sniper_files_denies_critical_file(tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / "art_sniper_legacy_crit"

    for crit in (
        "hooks/fractal_topology_guard.py",
        "fractalpus.config.json",
        ".ops/fractalpus.json",
        "scripts/org_bus.py",
        "scripts/pcp_engine.py",
        "scripts/config_loader.py",
    ):
        res = guard.handle_payload(_edit_payload(tmp_path, art, crit, sniper=True))
        # Note: .ops/fractalpus.json matches allowed_coordinator_edit_globs so it is exempt earlier
        if crit == ".ops/fractalpus.json":
            continue
        assert res.get("decision") == "deny", (crit, res)
        assert "critical" in res["reason"].lower()


def test_non_sniper_l2_still_denied_under_strict_soft_limit_zero(tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / "art_non_sniper"

    res = guard.handle_payload(_edit_payload(tmp_path, art, "scripts/foo.py"))
    assert res.get("decision") == "deny", res
    assert "l2_direct_edit_soft_limit=0" in res["reason"]
    assert "fractalpus bus launch-one --level L3" in res["reason"]


# ---------------------------------------------------------------------------
# 3. Scope-proportional adaptive execution depth (topology.adaptive_depth)
# ---------------------------------------------------------------------------

def test_adaptive_depth_default_false_denies_sprint(tmp_path: Path) -> None:
    _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    assert guard._load_topology(tmp_path)["adaptive_depth"] is False
    art = tmp_path / "art_ad_default"

    edit_res = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            "pkg/mod.py",
            execution_tier="sprint",
            owned_globs=["pkg/*.py"],
        )
    )
    assert edit_res.get("decision") == "deny", edit_res

    swarm_res = guard.handle_payload(
        _swarm_add_payload(
            tmp_path,
            art,
            execution_tier="sprint",
            owned_globs=["pkg/*.py"],
        )
    )
    assert swarm_res.get("decision") == "deny", swarm_res


def test_adaptive_depth_true_allows_safe_single_pkg_sprint(tmp_path: Path) -> None:
    _write_ops_config(
        tmp_path,
        {
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "adaptive_depth": True,
        },
    )
    art = tmp_path / "art_ad_ok"

    edit_res = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            "pkg/sub/mod.py",
            execution_tier="sprint",
            owned_globs=["pkg/**/*.py"],
        )
    )
    assert edit_res.get("decision") == "allow", edit_res

    swarm_res = guard.handle_payload(
        _swarm_add_payload(
            tmp_path,
            art,
            execution_tier="sprint",
            owned_globs=["pkg/**/*.py"],
        )
    )
    assert swarm_res.get("decision") == "allow", swarm_res


@pytest.mark.parametrize(
    "owned_globs,target",
    [
        (["hooks/*.py"], "hooks/foo.py"),
        (["pkg/*.py", "hooks/bar.py"], "pkg/a.py"),
        (["scripts/org_bus.py"], "scripts/org_bus.py"),
        ([f"pkg/f{i}.py" for i in range(16)], "pkg/f0.py"),
        (["pkg/*.py", "other/*.py"], "pkg/a.py"),
        (["**/*.py"], "pkg/a.py"),
        (["pkg/*.py"], "other/a.py"),
    ],
)
def test_adaptive_depth_true_denies_unsafe_sprint_scopes(
    tmp_path: Path,
    owned_globs: list[str],
    target: str,
) -> None:
    _write_ops_config(
        tmp_path,
        {
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "adaptive_depth": True,
        },
    )
    art = tmp_path / "art_ad_deny"

    res = guard.handle_payload(
        _edit_payload(
            tmp_path,
            art,
            target,
            execution_tier="sprint",
            owned_globs=owned_globs,
        )
    )
    assert res.get("decision") == "deny", (owned_globs, target, res)


# ---------------------------------------------------------------------------
# 4. Issue #866: L3 invoke_subagent leaf worker edit_file resolution
# ---------------------------------------------------------------------------

def test_l3_invoke_subagent_caller_type_without_parent_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    art = tmp_path / "art_w51a_subagent"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.setattr(
        guard.pcp_engine,
        "resolve_shift_card",
        lambda **kwargs: (None, "interactive_default"),
    )

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "sub-leaf-1",
        "callerType": "invoke_subagent",
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "worker"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


def test_l3_invoke_subagent_parent_card_found_in_artifact_dir_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    art = tmp_path / "art_w51a_parent"
    parent_cid = "l3-parent-cid"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    def _fake_resolve_shift_card(conversation_id="", artifact_dir=None, cwd=None, workspace_paths=None):
        if conversation_id == parent_cid and artifact_dir == art:
            return ({"level": "L3", "conversation_id": parent_cid}, "artifact_dir")
        return (None, "interactive_default")

    monkeypatch.setattr(guard.pcp_engine, "resolve_shift_card", _fake_resolve_shift_card)

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "sub-leaf-2",
        "parentConversationId": parent_cid,
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "worker"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


def test_genuine_l0_edit_file_still_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    art = tmp_path / "art_w51a_l0"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.setattr(
        guard.pcp_engine,
        "resolve_shift_card",
        lambda **kwargs: ({"level": "L0", "conversation_id": "l0-root"}, "shift_card"),
    )

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "l0-root",
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "L0"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", res


# ---------------------------------------------------------------------------
# 5. Issue #921: Mode A L3 invoke_subagent with conversationId / conversation_id
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cid_key", ["conversationId", "conversation_id"])
@pytest.mark.parametrize("sub_type", ["l3-impl", "l3-test"])
def test_mode_a_l3_invoke_subagent_allowed_for_camel_and_snake_case_cid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cid_key: str,
    sub_type: str,
) -> None:
    art = tmp_path / "art_w60_l3"
    l3_cid = "l3-mode-a-cid"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    def _fake_resolve_shift_card(conversation_id="", artifact_dir=None, cwd=None, workspace_paths=None):
        if conversation_id == l3_cid:
            return ({"level": "L3", "conversation_id": l3_cid}, "shift_card")
        return (None, "interactive_default")

    monkeypatch.setattr(guard.pcp_engine, "resolve_shift_card", _fake_resolve_shift_card)

    payload = {
        "cwd": str(tmp_path),
        cid_key: l3_cid,
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": sub_type, "Prompt": "do slice"}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "L3"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
@pytest.mark.parametrize("sub_type", ["l3-impl", "self"])
def test_coordinators_still_blocked_from_disallowed_invoke_subagent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    sub_type: str,
) -> None:
    art = tmp_path / f"art_w60_{level.lower()}"
    cid = f"{level.lower()}-cid"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.setattr(
        guard.pcp_engine,
        "resolve_shift_card",
        lambda **kwargs: ({"level": level, "conversation_id": cid}, "shift_card"),
    )

    payload = {
        "cwd": str(tmp_path),
        "conversation_id": cid,
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": sub_type, "Prompt": "do slice"}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == level
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", (level, sub_type, res)
    assert "HARD BLOCK" in res["reason"]


# ---------------------------------------------------------------------------
# 6. Issue #1012: Nested Mode A L3 worker sibling artifact dir & parent aliases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "parent_key",
    ["parentConversationId", "parent_conversation_id", "parent_cid", "parentId"],
)
def test_nested_l3_worker_parent_card_in_sibling_artifact_dir_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_key: str,
) -> None:
    brain_dir = tmp_path / "brain"
    parent_cid = "w74b-l3-cid"
    worker_cid = "w74b-l3-worker-cid"
    parent_art = brain_dir / parent_cid
    worker_art = brain_dir / worker_cid
    parent_art.mkdir(parents=True, exist_ok=True)
    worker_art.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    def _fake_resolve_shift_card(conversation_id="", artifact_dir=None, cwd=None, workspace_paths=None):
        if conversation_id == parent_cid and artifact_dir == parent_art:
            return ({"level": "L3", "conversation_id": parent_cid}, "artifact_dir")
        return (None, "interactive_default")

    monkeypatch.setattr(guard.pcp_engine, "resolve_shift_card", _fake_resolve_shift_card)

    payload = {
        "cwd": str(tmp_path),
        "conversationId": worker_cid,
        parent_key: parent_cid,
        "artifactDirectoryPath": str(worker_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "worker"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


# ---------------------------------------------------------------------------
# 7. Issue #1103: L3 invoke_subagent(TypeName="self") leaf subagent write_file
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "extra",
    [
        {"agentType": "self"},
        {"agent_type": "self"},
        {"subagentType": "self"},
        {"subagent_type": "self"},
    ],
)
def test_l3_leaf_self_subagent_without_shift_card_allowed_write_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict,
) -> None:
    art = tmp_path / "art_w90c_self_subagent"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.setattr(
        guard.pcp_engine,
        "resolve_shift_card",
        lambda **kwargs: (None, "interactive_default"),
    )

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "sub-self-leaf-1",
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    payload.update(extra)
    assert guard.resolve_caller_level(payload, tmp_path) == "worker"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


def test_l0_parent_with_self_subagent_still_fails_closed_to_l0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    art = tmp_path / "art_w90c_l0_parent"
    parent_cid = "l0-parent-cid"
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    def _fake_resolve_shift_card(conversation_id="", artifact_dir=None, cwd=None, workspace_paths=None):
        if conversation_id == parent_cid:
            return ({"level": "L0", "conversation_id": parent_cid}, "shift_card")
        return (None, "interactive_default")

    monkeypatch.setattr(guard.pcp_engine, "resolve_shift_card", _fake_resolve_shift_card)

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "sub-self-under-l0",
        "parentConversationId": parent_cid,
        "agentType": "self",
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / "scripts" / "leaf.py")}},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "L0"
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", res


# ---------------------------------------------------------------------------
# 8. PowerShell call operator & quoted flag bypasses (TG-P0-001, TG-P0-002)
# ---------------------------------------------------------------------------

def _cmd_payload(
    repo: Path,
    art_dir: Path,
    command: str,
    level: str = "L1",
    **extra,
) -> dict:
    payload = {
        "cwd": str(repo),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
    }
    payload.update(extra)
    return payload


def _write_ops_config_full(repo: Path, data: dict) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(data),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "command",
    [
        '& "fractalpus" bus launch-one --level L4',
        "& 'fractalpus' bus launch-one --level L4",
        "fractalpus bus launch-one '--level' 'L4'",
        'fractalpus bus launch-one "--level" "L4"',
        "fractalpus bus launch-one --level='L4'",
        'powershell -Command "fractalpus bus launch-one --level L4"',
        'cmd /c "fractalpus bus launch-one --level L4"',
    ],
)
def test_powershell_call_operator_and_quoted_flag_bypasses_denied(
    tmp_path: Path,
    command: str,
) -> None:
    art = tmp_path / "art_ps_bypass"
    res = guard.handle_payload(_cmd_payload(tmp_path, art, command, level="L1"))
    assert res.get("decision") == "deny", (command, res)


# ---------------------------------------------------------------------------
# 9. Inline Python write after semicolon & wrapper bypass (TG-P0-003)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
def test_inline_python_write_after_semicolon_denied(tmp_path: Path, level: str) -> None:
    if level == "L2":
        _write_ops_config(tmp_path, {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0})
    art = tmp_path / f"art_py_semi_{level.lower()}"
    cmd = """echo ok; python -c "from pathlib import Path; Path('src/x.py').write_text('hi')" """.strip()
    res = guard.handle_payload(_cmd_payload(tmp_path, art, cmd, level=level))
    assert res.get("decision") == "deny", (level, res)


@pytest.mark.parametrize("level", ["L0", "L1"])
def test_bash_wrapper_redirect_write_denied(tmp_path: Path, level: str) -> None:
    art = tmp_path / f"art_bash_wrap_{level.lower()}"
    cmd = 'bash -c "echo hi > src/x.py"'
    res = guard.handle_payload(_cmd_payload(tmp_path, art, cmd, level=level))
    assert res.get("decision") == "deny", (level, res)


# ---------------------------------------------------------------------------
# 10. Quote-aware splitting & L0 ops quoted string false positives (TG-P1-001, TG-P1-006)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "command",
    [
        'Write-Output "example; fractalpus bus launch-one --level L4"',
        'echo "note & fractalpus bus launch-one --level L4"',
    ],
)
def test_quote_aware_splitting_allows_literal_quoted_strings(
    tmp_path: Path,
    command: str,
) -> None:
    art = tmp_path / "art_quote_split"
    res = guard.handle_payload(_cmd_payload(tmp_path, art, command, level="L1"))
    assert res.get("decision") == "allow", (command, res)


def test_l0_ops_quoted_git_commit_string_allowed_without_guard_message(tmp_path: Path) -> None:
    art = tmp_path / "art_l0_ops_quote"
    res = guard.handle_payload(_cmd_payload(tmp_path, art, 'echo "do not git commit"', level="L0"))
    assert res.get("decision") == "allow", res
    assert "[L0-OPS GUARD]" not in json.dumps(res)


def test_l0_ops_powershell_wrapped_git_commit_triggers_guard(tmp_path: Path) -> None:
    art = tmp_path / "art_l0_ops_ps"
    res = guard.handle_payload(
        _cmd_payload(tmp_path, art, 'powershell -Command "git commit"', level="L0")
    )
    assert "[L0-OPS GUARD]" in json.dumps(res), res


# ---------------------------------------------------------------------------
# 11. Live dogfood false positives & matching negative tests
# ---------------------------------------------------------------------------

def test_python_comparison_ge_not_treated_as_redirect(tmp_path: Path) -> None:
    art = tmp_path / "art_py_ge"
    allowed = guard.handle_payload(
        _cmd_payload(tmp_path, art, 'python -c "i=1; print(i>=0)"', level="L1")
    )
    assert allowed.get("decision") == "allow", allowed

    denied = guard.handle_payload(
        _cmd_payload(tmp_path, art, 'python -c "print(1>=0)" > src/foo.py', level="L1")
    )
    assert denied.get("decision") == "deny", denied


def test_set_content_encoding_utf8_false_positive_and_real_denials(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ops_runtime = tmp_path / "external_ops"
    ops_runtime.mkdir(parents=True, exist_ok=True)
    _write_ops_config_full(
        repo,
        {
            "topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0},
            "paths": {"ops_runtime_dir": str(ops_runtime)},
        },
    )
    art = tmp_path / "art_set_content"

    # Allowed: target inside configured ops_runtime_dir with -Encoding UTF8
    ok_ops = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            f'Set-Content -Path {ops_runtime / "notes.md"} -Value "ok" -Encoding UTF8',
            level="L1",
        )
    )
    assert ok_ops.get("decision") == "allow", ok_ops

    # Allowed / not denied as editing UTF8 when no target path is given
    ok_no_path = guard.handle_payload(
        _cmd_payload(repo, art, 'Set-Content -Encoding UTF8 -Value "ok"', level="L1")
    )
    assert ok_no_path.get("decision") == "allow", ok_no_path

    # Denied for L1 and strict L2: real repo files
    for level in ("L1", "L2"):
        for cmd in (
            'Set-Content -Path src/foo.py -Value "bad" -Encoding UTF8',
            'Set-Content src/foo.py -Value "bad" -Encoding UTF8',
            "Out-File -FilePath src/foo.py -Encoding UTF8",
        ):
            res = guard.handle_payload(_cmd_payload(repo, art, cmd, level=level))
            assert res.get("decision") == "deny", (level, cmd, res)


def test_inline_python_write_ops_runtime_dir_allow_and_repo_or_mixed_deny(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    ops_runtime = tmp_path / "external_ops"
    ops_runtime.mkdir(parents=True, exist_ok=True)
    _write_ops_config_full(
        repo,
        {
            "topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0},
            "paths": {"ops_runtime_dir": str(ops_runtime)},
        },
    )
    art = tmp_path / "art_py_ops_dir"
    ops_note = (ops_runtime / "notes.md").as_posix()
    repo_file = (repo / "src" / "foo.py").as_posix()

    # Allowed for L1 and strict L2: Path().write_text strictly inside ops_runtime_dir
    for level in ("L1", "L2"):
        ok_path = guard.handle_payload(
            _cmd_payload(
                repo,
                art,
                f"python -c \"from pathlib import Path; Path('{ops_note}').write_text('ok')\"",
                level=level,
            )
        )
        assert ok_path.get("decision") == "allow", (level, ok_path)

    # Allowed for L1: open(..., 'w').write strictly inside ops_runtime_dir
    ok_open = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            f"python -c \"open('{ops_note}', 'w').write('ok')\"",
            level="L1",
        )
    )
    assert ok_open.get("decision") == "allow", ok_open

    # Denied: repo file
    deny_repo = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            f"python -c \"from pathlib import Path; Path('{repo_file}').write_text('bad')\"",
            level="L1",
        )
    )
    assert deny_repo.get("decision") == "deny", deny_repo

    # Denied: mixed write (ops dir + repo file)
    deny_mixed = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            f"python -c \"from pathlib import Path; Path('{ops_note}').write_text('ok'); Path('{repo_file}').write_text('bad')\"",
            level="L1",
        )
    )
    assert deny_mixed.get("decision") == "deny", deny_mixed

    # Denied: relative path
    deny_rel = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            "python -c \"from pathlib import Path; Path('notes.md').write_text('x')\"",
            level="L1",
        )
    )
    assert deny_rel.get("decision") == "deny", deny_rel

    # Denied: dynamic path
    deny_dyn = guard.handle_payload(
        _cmd_payload(
            repo,
            art,
            "python -c \"p = get_p(); p.write_text('x')\"",
            level="L1",
        )
    )
    assert deny_dyn.get("decision") == "deny", deny_dyn


# ---------------------------------------------------------------------------
# 12. Codex/Claude schema & CID / event routing (TG-P1-002..TG-P1-005)
# ---------------------------------------------------------------------------

def test_codex_pre_tool_use_impulse_edit_no_inject_steps_emits_advisory(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "hook_event_name": "PreToolUse",
        "session_id": "codex-1",
        "level": "worker",
        "tool_name": "Write",
        "tool_input": {"file_path": str(tmp_path / "src" / "a.py"), "content": "time.sleep(1)"},
    }
    res = guard.handle_payload(payload)
    assert "injectSteps" not in res, res
    assert "hookSpecificOutput" in res or "systemMessage" in res, res


def test_codex_pre_invocation_no_inject_steps(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "hook_event_name": "PreInvocation",
        "session_id": "codex-l0",
        "invocationNum": 0,
        "level": "L0",
    }
    res = guard.handle_payload(payload)
    assert "injectSteps" not in res, res


def test_codex_l0_ops_guard_whisper_no_inject_steps(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "hook_event_name": "PreToolUse",
        "session_id": "codex-l0-ops",
        "level": "L0",
        "tool_name": "Bash",
        "tool_input": {"command": "git commit"},
    }
    res = guard.handle_payload(payload)
    assert "injectSteps" not in res, res
    assert "[L0-OPS GUARD]" in json.dumps(res), res


def test_session_id_only_resolves_l3_shift_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    def _fake_resolve_shift_card(conversation_id="", artifact_dir=None, cwd=None, workspace_paths=None):
        if conversation_id == "codex-l3-only":
            return ({"level": "L3", "conversation_id": "codex-l3-only"}, "shift_card")
        return (None, "interactive_default")

    monkeypatch.setattr(guard.pcp_engine, "resolve_shift_card", _fake_resolve_shift_card)

    payload = {
        "cwd": str(tmp_path),
        "session_id": "codex-l3-only",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "echo hi"},
    }
    assert guard.resolve_caller_level(payload, tmp_path) == "L3"


def test_pre_tool_use_without_tool_call_or_tool_name_returns_allow(tmp_path: Path) -> None:
    codex_res = guard.handle_payload({
        "cwd": str(tmp_path),
        "hook_event_name": "PreToolUse",
        "level": "L0",
    })
    assert "injectSteps" not in codex_res, codex_res
    assert codex_res == {} or codex_res.get("decision") == "allow", codex_res

    ag_res = guard.handle_payload({
        "cwd": str(tmp_path),
        "conversationId": "ag-pre-tool-no-name",
        "hook_event_name": "PreToolUse",
        "level": "L0",
    })
    assert "injectSteps" not in ag_res, ag_res
    assert ag_res.get("decision") == "allow", ag_res


def test_tool_call_args_null_does_not_crash(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": "L1",
        "toolCall": {"name": "edit_file", "args": None},
    }
    res = guard.handle_payload(payload)
    assert isinstance(res, dict), res


# ---------------------------------------------------------------------------
# 13. main() fail-closed diagnostics (TG-P0-005)
# ---------------------------------------------------------------------------

def _run_guard_subprocess(stdin_text: str):
    import os
    import subprocess

    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, str(_HOOKS_DIR / "fractal_topology_guard.py")],
        input=stdin_text,
        text=True,
        capture_output=True,
        cwd=str(_REPO_ROOT),
        env=env,
        timeout=15,
    )


def test_main_empty_stdin_returns_empty_json_and_zero_exit() -> None:
    proc = _run_guard_subprocess("")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert json.loads(proc.stdout) == {}


def test_main_malformed_json_denies_with_stderr_diagnostic() -> None:
    proc = _run_guard_subprocess("{not-json")
    assert proc.stderr.strip() != ""
    data = json.loads(proc.stdout)
    assert data.get("decision") == "deny", data
    assert data.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", data


def test_main_non_dict_json_denies_with_stderr_diagnostic() -> None:
    proc = _run_guard_subprocess("[1, 2, 3]")
    assert proc.stderr.strip() != ""
    data = json.loads(proc.stdout)
    assert data.get("decision") == "deny", data


def test_main_malformed_json_redacts_secret_from_stderr() -> None:
    secret = "ghp_" + "123456789012345678901234567890"
    proc = _run_guard_subprocess("{bad " + secret)
    assert secret not in proc.stderr, proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("decision") == "deny", data


def test_main_forced_exception_emits_deny_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    def _boom(_payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(guard, "handle_payload", _boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"level": "L1"}'))

    guard.main()
    captured = capsys.readouterr()
    assert captured.err.strip() != ""
    data = json.loads(captured.out)
    assert data.get("decision") == "deny", data


# ---------------------------------------------------------------------------
# 14. Lock fail-closed check (TG-P2-001)
# ---------------------------------------------------------------------------

def test_l2_state_lock_raises_timeout_error_when_contended(tmp_path: Path) -> None:
    lock_path = tmp_path / "contended.lock"
    with guard._l2_state_lock(lock_path, timeout_s=1.0):
        with pytest.raises(TimeoutError):
            with guard._l2_state_lock(lock_path, timeout_s=0.05):
                pass
