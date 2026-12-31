"""Behavioral tests for L2 launch-sniper scoped exemptions in hooks/guards/l2_delegation.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation


def _make_ctx(
    ws_root: Path,
    target_path: Path,
    *,
    sniper: bool,
    sniper_files: list[str] | None = None,
    owned_globs: list[str] | None = None,
    forbid_edit_levels: list[str] | None = None,
    l2_mode: str = "strict",
    soft_limit: int = 0,
) -> GuardContext:
    payload: dict[str, Any] = {
        "conversation_id": "conv-l2-sniper-test",
        "workspace_roots": [str(ws_root)],
        "sniper": sniper,
    }
    if sniper_files is not None:
        payload["sniper_files"] = sniper_files
    if owned_globs is not None:
        payload["owned_globs"] = owned_globs

    topo: dict[str, Any] = {
        "forbid_edit_levels": forbid_edit_levels if forbid_edit_levels is not None else [],
        "l2_direct_edit_soft_limit": soft_limit,
        "allowed_coordinator_edit_globs": [],
        "sniper_max_files": 10,
    }

    return GuardContext(
        payload=payload,
        ws_root=ws_root,
        topo=topo,
        tool_name="edit_file",
        args={"Path": str(target_path)},
        harness="antigravity",
        level="L2",
        velocity_tier="A",
        forbid_edit_levels=set(forbid_edit_levels or []),
        law_val="strict",
        l2_mode=l2_mode,
        sniper_max_files=10,
        is_direct_edit=True,
        extracted_targets=[str(target_path)],
        allowed_globs=[],
        allowed_dirs=[],
        is_sniper_ctx=sniper,
    )


def _is_allowed(resp: dict[str, Any] | None) -> bool:
    if resp is None:
        return True
    hook_out = resp.get("hookSpecificOutput") or {}
    decision = hook_out.get("permissionDecision") or resp.get("decision")
    return decision == "allow"


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if resp is None:
        return False
    hook_out = resp.get("hookSpecificOutput") or {}
    decision = hook_out.get("permissionDecision") or resp.get("decision")
    return decision == "deny"


@pytest.mark.parametrize("forbid_mode", [True, False], ids=["forbid_edit_levels", "l2_mode_strict"])
def test_sniper_l2_allows_in_scope_sniper_files(tmp_path: Path, forbid_mode: bool) -> None:
    target = tmp_path / "src" / "app.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    ctx = _make_ctx(
        tmp_path,
        target,
        sniper=True,
        sniper_files=["src/app.py"],
        owned_globs=[],
        forbid_edit_levels=["L2"] if forbid_mode else [],
        l2_mode="off" if forbid_mode else "strict",
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert _is_allowed(resp), f"Expected allow for in-scope sniper_files, got: {resp}"


@pytest.mark.parametrize("forbid_mode", [True, False], ids=["forbid_edit_levels", "l2_mode_strict"])
def test_sniper_l2_allows_in_scope_owned_globs(tmp_path: Path, forbid_mode: bool) -> None:
    target = tmp_path / "hooks" / "guards" / "example.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    ctx = _make_ctx(
        tmp_path,
        target,
        sniper=True,
        sniper_files=[],
        owned_globs=["hooks/guards/*.py"],
        forbid_edit_levels=["L2"] if forbid_mode else [],
        l2_mode="off" if forbid_mode else "strict",
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert _is_allowed(resp), f"Expected allow for in-scope owned_globs, got: {resp}"


@pytest.mark.parametrize("forbid_mode", [True, False], ids=["forbid_edit_levels", "l2_mode_strict"])
def test_sniper_l2_denies_out_of_scope_edit(tmp_path: Path, forbid_mode: bool) -> None:
    target = tmp_path / "src" / "other.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    ctx = _make_ctx(
        tmp_path,
        target,
        sniper=True,
        sniper_files=["src/app.py"],
        owned_globs=["tests/test_app.py"],
        forbid_edit_levels=["L2"] if forbid_mode else [],
        l2_mode="off" if forbid_mode else "strict",
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert _is_denied(resp), f"Expected deny for out-of-scope edit, got: {resp}"


@pytest.mark.parametrize("forbid_mode", [True, False], ids=["forbid_edit_levels", "l2_mode_strict"])
def test_sniper_l2_denies_empty_scope(tmp_path: Path, forbid_mode: bool) -> None:
    target = tmp_path / "src" / "app.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    ctx = _make_ctx(
        tmp_path,
        target,
        sniper=True,
        sniper_files=[],
        owned_globs=[],
        forbid_edit_levels=["L2"] if forbid_mode else [],
        l2_mode="off" if forbid_mode else "strict",
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert _is_denied(resp), f"Expected deny for empty sniper scope, got: {resp}"


def test_non_sniper_l2_denied_under_strict_mode(tmp_path: Path) -> None:
    target = tmp_path / "src" / "app.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")

    ctx = _make_ctx(
        tmp_path,
        target,
        sniper=False,
        sniper_files=["src/app.py"],
        owned_globs=["src/*.py"],
        forbid_edit_levels=[],
        l2_mode="strict",
        soft_limit=0,
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert _is_denied(resp), f"Expected deny for non-sniper L2 under strict mode, got: {resp}"
