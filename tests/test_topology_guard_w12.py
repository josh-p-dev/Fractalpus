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
        {"callerType": "invoke_subagent", "parentConversationId": "missing-parent-cid"},
        {"agentType": "self", "parentConversationId": "missing-parent-cid"},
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
