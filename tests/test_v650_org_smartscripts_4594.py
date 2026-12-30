"""Behavioral tests for #4594 (v6.5.0) core org-loop SmartScripts and JIT noise filter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts._primitives import VerificationReceipt, WorkflowTrajectory
from fractalpus.smartscripts.compiler import (
    CompilationGateError,
    SmartScriptCompiler,
    SmartScriptStep,
)
from fractalpus.smartscripts.fleet_ops import (
    FLEET_SKILL_IDS,
    get_fleet_callable_registry,
    run_fleet_script,
)
from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts
from fractalpus.smartscripts.miner import MOTIFS_FILENAME, compile_motif_to_store
from fractalpus.smartscripts.runtime_cells.store import SmartScriptStore

CORE_ORG_SKILLS = (
    "worktree-and-bus-hygiene",
    "roadmap-replenish",
    "live-dogfood-crucible",
    "release-verify-upgrade",
)


def _make_verified_trajectories(workflow_name: str, actions: list[str], count: int = 3) -> list[WorkflowTrajectory]:
    trajectories: list[WorkflowTrajectory] = []
    for idx in range(count):
        steps = [
            SmartScriptStep(
                step_index=step_i,
                step_kind="cli",
                modality="cli",
                action=action,
                params={"command": action},
                expected_exit_code=0,
            )
            for step_i, action in enumerate(actions)
        ]
        trajectories.append(
            WorkflowTrajectory(
                trajectory_id=f"traj-{idx}",
                workflow_name=workflow_name,
                inputs={"repo_root": "/tmp/repo"},
                steps=steps,
                outputs={"exit_code": 0, "ok": True},
                verification=VerificationReceipt(
                    verified=True,
                    exit_code=0,
                    assertions_passed=1,
                    assertions_total=1,
                ),
                provenance="live_execution",
            )
        )
    return trajectories


def test_seed_and_validate_four_core_org_smartscripts(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    summary = seed_default_smartscripts(
        tmp_path,
        store_dir=store_dir,
        include_stack_packs=False,
        record_ledger=False,
    )
    assert summary["ok"] is True

    registry = get_fleet_callable_registry()
    store = SmartScriptStore(store_dir)

    for skill_id in CORE_ORG_SKILLS:
        assert skill_id in FLEET_SKILL_IDS
        manifest, _manifest_path, script_path = store.load_manifest(skill_id)
        assert manifest.skill_id == skill_id
        assert manifest.compiler_abi == "smartscripts.v2"
        assert manifest.enabled is True
        ok_integrity, reason = manifest.verify_integrity(script_path)
        assert ok_integrity is True, f"{skill_id} failed integrity: {reason}"
        assert len(manifest.steps) >= 1
        assert manifest.steps[0].action in registry


@pytest.mark.parametrize(
    ("skill_id", "expected_token"),
    [
        ("worktree-and-bus-hygiene", "worktree"),
        ("roadmap-replenish", "reopen-radar"),
        ("live-dogfood-crucible", "smartscripts"),
        ("release-verify-upgrade", "RuntimeWarning"),
    ],
)
def test_core_org_smartscripts_dry_run_execution(
    tmp_path: Path,
    skill_id: str,
    expected_token: str,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    seed_default_smartscripts(
        tmp_path,
        store_dir=store_dir,
        include_stack_packs=False,
        record_ledger=False,
    )
    receipt = run_fleet_script(
        skill_id,
        inputs={"repo_root": str(tmp_path), "dry_run": True},
        store_dir=store_dir,
    )
    assert receipt.success is True, f"{skill_id} dry-run failed: {receipt.error_details}"
    outputs = receipt.outputs
    assert outputs.get("dry_run") is True
    planned_steps = outputs.get("planned_steps") or []
    assert len(planned_steps) >= 1

    # Also verify the underlying fleet callable dry-run plan directly.
    store = SmartScriptStore(store_dir)
    manifest, _, _ = store.load_manifest(skill_id)
    callable_fn = get_fleet_callable_registry()[manifest.steps[0].action]
    direct_out = callable_fn(repo_root=str(tmp_path), dry_run=True)
    assert direct_out.get("ok") is True
    assert direct_out.get("dry_run") is True
    planned = direct_out.get("planned_actions") or []
    assert any(expected_token in action for action in planned), (
        f"Expected {expected_token!r} in planned actions for {skill_id}: {planned}"
    )


@pytest.mark.parametrize(
    "spam_workflow_name",
    [
        "jit-git-git-abc123",
        "jit-if-deadbeef",
        "jit-gh-gh-1234abcd",
    ],
)
def test_compiler_rejects_jit_noise_spam_at_creation_time(
    tmp_path: Path,
    spam_workflow_name: str,
) -> None:
    compiler = SmartScriptCompiler(min_verified_runs=3)
    trajectories = _make_verified_trajectories(
        spam_workflow_name,
        ["git status", "git diff --stat"],
        count=3,
    )
    with pytest.raises(CompilationGateError, match="JIT noise filter rejected"):
        compiler.compile(spam_workflow_name, trajectories, out_dir=tmp_path / "store")


def test_compiler_preserves_real_multi_step_jit_workflow(tmp_path: Path) -> None:
    compiler = SmartScriptCompiler(min_verified_runs=3)
    workflow_name = "jit-build-and-verify"
    trajectories = _make_verified_trajectories(
        workflow_name,
        ["pytest -q", "ruff check ."],
        count=3,
    )
    manifest, script_source = compiler.compile(
        workflow_name,
        trajectories,
        out_dir=tmp_path / "store",
    )
    assert manifest.skill_id == "jit-build-and-verify"
    assert len(manifest.steps) == 2
    assert "def run(" in script_source


def test_miner_compile_motif_rejects_jit_noise_and_allows_real_motif(tmp_path: Path) -> None:
    store_dir = tmp_path / "miner_store"
    store_dir.mkdir(parents=True, exist_ok=True)
    motifs_payload = {
        "motifs": {
            "motif-deadbeef": {
                "motif_id": "motif-deadbeef",
                "label": "jit-git-git",
                "steps": [
                    {"tool_name": "run_command", "command": "git status"},
                    {"tool_name": "run_command", "command": "git diff"},
                ],
                "support": 5,
                "success_rate": 1.0,
                "behavior_freedom": 0.1,
            },
            "motif-cafebabe": {
                "motif_id": "motif-cafebabe",
                "label": "jit-test-and-lint",
                "steps": [
                    {"tool_name": "run_command", "command": "pytest -q"},
                    {"tool_name": "run_command", "command": "ruff check ."},
                ],
                "support": 5,
                "success_rate": 1.0,
                "behavior_freedom": 0.1,
            },
        }
    }
    (store_dir / MOTIFS_FILENAME).write_text(
        json.dumps(motifs_payload, indent=2),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="JIT noise filter rejected"):
        compile_motif_to_store("motif-deadbeef", store_dir=store_dir)

    compiled = compile_motif_to_store("motif-cafebabe", store_dir=store_dir)
    assert compiled["skill_id"] == "jit-test-and-lint-cafebabe"
    assert Path(compiled["manifest_path"]).is_file()
