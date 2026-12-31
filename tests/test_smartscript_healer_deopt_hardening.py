"""Behavioral fail-closed hardening tests for SmartScript healer & deopt auto-healer (#6293)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.deopt_auto_healer import (
    CAUSE_STALE_WORKTREE_LOCK,
    CAUSE_UNKNOWN_UNSAFE,
    DeoptDiagnosis,
    RepairPlan,
    apply_repair_plan,
    auto_heal_smartscript,
    diagnose_deopt,
    promote_smartscript_active,
)
from fractalpus.smartscripts.healer import (
    RepairProposal,
    SelfHealingEngine,
    StepFailureContext,
    _validate_proposal_safety,
)


def _write_skill_state(
    store_dir: Path,
    skill_id: str,
    *,
    health: dict[str, object] | None = None,
    active: dict[str, object] | None = None,
) -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    if health is not None:
        (skill_dir / "health.json").write_text(json.dumps(health), encoding="utf-8")
    if active is not None:
        (skill_dir / "active.json").write_text(json.dumps(active), encoding="utf-8")
    return skill_dir


@pytest.mark.parametrize(
    "health_payload,active_payload",
    [
        ({"health_state": "retired"}, {}),
        ({}, {"status": "quarantined"}),
        ({"state": "quarantined"}, {}),
        ({"quarantined": True}, {}),
        ({}, {"retired": True}),
    ],
)
def test_diagnose_and_auto_heal_refuse_vetoed_skills(
    tmp_path: Path,
    health_payload: dict[str, object],
    active_payload: dict[str, object],
) -> None:
    store_dir = tmp_path / "store"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_skill_state(store_dir, "vetoed-skill", health=health_payload, active=active_payload)

    diag = diagnose_deopt("vetoed-skill", store_dir=store_dir, worktree=worktree)
    assert diag.cause_class == CAUSE_UNKNOWN_UNSAFE
    assert diag.deopt_code == "VETOED_SKILL"
    assert diag.safe_to_repair is False

    outcome = auto_heal_smartscript("vetoed-skill", store_dir=store_dir, worktree=worktree)
    assert outcome.healed is False
    assert outcome.promoted is False
    assert outcome.status == "rejected_unsafe"


def test_promote_smartscript_active_refuses_vetoed_skill(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    skill_dir = _write_skill_state(
        store_dir,
        "quarantined-skill",
        health={"health_state": "quarantined", "quarantined": True},
        active={"health_state": "quarantined", "status": "quarantined", "quarantined": True},
    )
    diag = DeoptDiagnosis(
        skill_id="quarantined-skill",
        cause_class=CAUSE_STALE_WORKTREE_LOCK,
        deopt_code="STALE_INDEX_LOCK",
        reason="test",
        safe_to_repair=True,
    )
    with pytest.raises(ValueError, match="Refusing to promote vetoed skill"):
        promote_smartscript_active(
            store_dir,
            "quarantined-skill",
            diagnosis=diag,
            shadow_details={"clean_worktree": True},
        )
    # State must remain quarantined.
    health_after = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    assert health_after["health_state"] == "quarantined"


def test_apply_repair_plan_rejects_non_index_lock_target(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    important_file = worktree / "important.txt"
    important_file.write_text("do not delete", encoding="utf-8")

    plan = RepairPlan(
        skill_id="s1",
        cause_class=CAUSE_STALE_WORKTREE_LOCK,
        actions=({"action": "remove_stale_lock", "target": str(important_file)},),
        target_paths=(str(important_file),),
        refused=False,
    )
    ok, applied, err = apply_repair_plan(plan, worktree=worktree)
    assert ok is False
    assert applied == []
    assert "index.lock" in err
    assert important_file.exists()


def test_validate_proposal_safety_rejects_empty_argv0() -> None:
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="shell",
        action="run_cmd",
        params={"argv": ["   ", "--version"]},
    )
    ok, reason = _validate_proposal_safety(step)
    assert ok is False
    assert "argv[0]" in reason


def test_heal_and_resume_handles_non_dict_step_result(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    skill_dir = store_dir / "sample-skill"
    skill_dir.mkdir(parents=True)

    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="shell",
        action="run_cmd",
        params={"argv": ["python", "--version"]},
    )
    manifest = SmartScriptManifest(
        skill_id="sample-skill",
        workflow_name="sample",
        version=1,
        steps=[step],
    )
    failure_ctx = StepFailureContext(
        skill_id="sample-skill",
        version=1,
        failed_step_index=0,
        failed_step=step,
        resolved_params=dict(step.params),
        inputs={},
        prior_step_outputs=[],
        error_message="boom",
    )

    runtime = SimpleNamespace(
        store=SimpleNamespace(store_dir=store_dir, skill_dir=lambda _sid: skill_dir),
        render_step_params=lambda params, _inputs, _outs: params,
        execute_step=lambda *_args, **_kwargs: None,
    )
    engine = SelfHealingEngine(
        repair_callback=lambda _ctx, _m: RepairProposal(
            patched_step=step,
            reason="retry",
            patch_diff={"noop": True},
        )
    )
    res = engine.heal_and_resume(runtime, manifest, failure_ctx, {})
    assert res.healed is False
    assert "failed during heal re-execution" in res.error_message
