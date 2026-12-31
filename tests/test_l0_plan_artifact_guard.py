"""Tests for L0 markdown plan artifact exceptions and strict source-code blocking."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hooks.guards import GuardContext
from hooks.guards._paths import (
    _is_allowed_l0_plan_artifact,
    _is_l0_restricted_plan_non_md,
)
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation


def _load_shipped_allowed_globs() -> list[str]:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = json.loads((repo_root / "fractalpus.config.json").read_text(encoding="utf-8"))
    return list(cfg["topology"]["allowed_coordinator_edit_globs"])


def _make_ctx(
    ws_root: Path,
    targets: list[str],
    *,
    level: str = "L0",
    allowed_globs: list[str] | None = None,
    velocity_tier: str = "L",
    payload: dict[str, Any] | None = None,
) -> GuardContext:
    globs = _load_shipped_allowed_globs() if allowed_globs is None else allowed_globs
    return GuardContext(
        payload=dict(payload or {}),
        ws_root=ws_root,
        topo={
            "enforce_topology_hook": True,
            "forbid_direct_code_edits_at": ["L0", "L1"],
            "allowed_coordinator_edit_globs": globs,
            "fanout_law": {"L0": "org_bus:L1", "L1": "org_bus:L2", "L2": "org_bus:L3"},
            "l2_enforce_mode": "strict",
        },
        tool_name="write_file",
        args={"Path": targets[0], "Content": "x"} if targets else {},
        harness="antigravity",
        level=level,
        velocity_tier=velocity_tier,
        forbid_edit_levels={"L0", "L1"},
        law_val="org_bus:L1",
        l2_mode="strict",
        sniper_max_files=10,
        is_direct_edit=True,
        extracted_targets=targets,
    )


def _is_denied(res: dict[str, Any] | None) -> bool:
    if res is None:
        return False
    hso = res.get("hookSpecificOutput")
    if isinstance(hso, dict) and hso.get("permissionDecision") == "deny":
        return True
    return res.get("decision") in ("deny", "block")


def test_l0_allows_markdown_plan_under_brain_and_ops_plans(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    brain_plan = tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-123" / "plan.md"
    brain_nested = (
        tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-123" / "plans" / "sub.md"
    )
    ops_plan = ws_root / ".ops" / "plans" / "my_plan.md"
    ops_nested = ws_root / ".ops" / "plans" / "wave-1" / "nested_plan.md"

    for allowed_globs in (_load_shipped_allowed_globs(), []):
        for target in (brain_plan, brain_nested, ops_plan, ops_nested):
            assert _is_allowed_l0_plan_artifact(str(target), ws_root, level="L0") is True
            assert _is_l0_restricted_plan_non_md(str(target), ws_root) is False
            res = check_edits_swarm_and_l2_delegation(
                _make_ctx(ws_root, [str(target)], level="L0", allowed_globs=allowed_globs)
            )
            assert not _is_denied(res), f"Expected L0 allow for {target} (globs={allowed_globs}): {res}"


@pytest.mark.parametrize(
    "filename",
    ["evil.py", "policy.blood", "helper.ts", "index.js", "lib.rs", "main.go", "notes.txt", "data.json"],
)
def test_l0_strictly_denies_non_md_in_brain_and_ops_plans_and_repo(
    tmp_path: Path,
    filename: str,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    shipped = _load_shipped_allowed_globs()
    targets = [
        ws_root / "src" / filename,
        ws_root / ".ops" / "plans" / filename,
        tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-123" / filename,
        tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-123" / "scratch" / filename,
    ]
    for target in targets:
        if filename == "data.json" and target == ws_root / ".ops" / "plans" / filename:
            # #6034 allows .json/.yaml/.yml launch manifests inside safe repo .ops/plans/.
            assert _is_allowed_l0_plan_artifact(str(target), ws_root, level="L0") is True
            continue
        assert _is_allowed_l0_plan_artifact(str(target), ws_root, level="L0") is False
        res = check_edits_swarm_and_l2_delegation(
            _make_ctx(ws_root, [str(target)], level="L0", allowed_globs=shipped)
        )
        assert _is_denied(res), f"Expected L0 deny for {target}: {res}"

    # Even in velocity_tier="S" with broad owned_globs, non-.md files inside
    # .ops/plans/ (except .json/.yaml/.yml manifests) or brain/<cid>/ (including scratch/) stay strictly denied at L0.
    for plan_target in targets[1:]:
        if filename == "data.json" and plan_target == ws_root / ".ops" / "plans" / filename:
            continue
        tier_s_res = check_edits_swarm_and_l2_delegation(
            _make_ctx(
                ws_root,
                [str(plan_target)],
                level="L0",
                allowed_globs=shipped,
                velocity_tier="S",
                payload={"owned_globs": ["src/**", ".ops/**"]},
            )
        )
        assert _is_denied(tier_s_res), f"Expected L0 tier-S deny for {plan_target}: {tier_s_res}"


def test_l0_plan_artifact_blocks_traversal_and_brain_scratch_md_without_globs(
    tmp_path: Path,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    escaped_md = str(ws_root / ".ops" / "plans" / ".." / ".." / "hooks" / "evil.md")
    escaped_py = str(ws_root / ".ops" / "plans" / ".." / ".." / "hooks" / "evil.py")
    brain_scratch_md = (
        tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-123" / "scratch" / "notes.md"
    )

    assert _is_allowed_l0_plan_artifact(escaped_md, ws_root, level="L0") is False
    assert _is_allowed_l0_plan_artifact(escaped_py, ws_root, level="L0") is False
    assert _is_allowed_l0_plan_artifact(str(brain_scratch_md), ws_root, level="L0") is False
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [escaped_md], level="L0"))
    )
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(_make_ctx(ws_root, [escaped_py], level="L0"))
    )
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(
            _make_ctx(ws_root, [str(brain_scratch_md)], level="L0", allowed_globs=[])
        )
    )


def test_l0_plan_artifact_rejects_symlinked_ops_plans_and_non_l0(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    outside = tmp_path / "outside"
    (ws_root / ".ops").mkdir(parents=True)
    outside.mkdir(parents=True)
    link_path = ws_root / ".ops" / "plans"
    try:
        os.symlink(outside, link_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    target = link_path / "escape.md"
    assert _is_allowed_l0_plan_artifact(str(target), ws_root, level="L0") is False
    assert _is_denied(
        check_edits_swarm_and_l2_delegation(
            _make_ctx(ws_root, [str(target)], level="L0", allowed_globs=[])
        )
    )

    real_brain_md = tmp_path / "home" / ".gemini" / "antigravity" / "brain" / "cid-1" / "plan.md"
    assert _is_allowed_l0_plan_artifact(str(real_brain_md), ws_root, level="L1") is False
    assert _is_allowed_l0_plan_artifact(str(real_brain_md), ws_root, level="L2") is False
