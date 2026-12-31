"""Behavioral tests for SmartScripts shadow-vs-baseline canary & deopt auto-healer."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.smartscripts.canary import (
    ShadowDiffReceipt,
    compare_shadow_vs_baseline,
    quarantine_on_repeated_divergence,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    CAUSE_DIRTY_DONE_JSON,
    CAUSE_STALE_WORKTREE_LOCK,
    CAUSE_UNKNOWN_UNSAFE,
    auto_heal_smartscript,
    detect_degraded_smartscripts,
    diagnose_deopt,
    record_shadow_failure_and_maybe_quarantine,
    synthesize_repair_plan,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def _seed_degraded_skill(store_dir: Path, skill_id: str) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "degraded": True,
                "deopt_code": "POST_COMMIT_DEOPT",
            }
        ),
        encoding="utf-8",
    )
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "degraded": True,
                "active_version": 1,
            }
        ),
        encoding="utf-8",
    )
    return sdir


def test_shadow_vs_baseline_clean_match_and_key_order_invariant() -> None:
    baseline = {"b": 2, "a": {"y": [1, 2], "x": True}}
    shadow = {"a": {"x": True, "y": [1, 2]}, "b": 2}
    receipt = compare_shadow_vs_baseline(
        "demo-skill", baseline, shadow, required_keys=["a", "b"]
    )
    assert isinstance(receipt, ShadowDiffReceipt)
    assert receipt.matched is True
    assert receipt.divergence_kind == "none"
    assert receipt.diffs == ()
    assert receipt.baseline_sha256 == receipt.shadow_sha256


def test_shadow_vs_baseline_detects_output_schema_and_type_divergence() -> None:
    # Output mismatch
    out_r = compare_shadow_vs_baseline(
        "demo-skill", {"status": "ok", "count": 3}, {"status": "ok", "count": 4}
    )
    assert out_r.matched is False
    assert out_r.divergence_kind == "output_mismatch"
    assert any(d["path"] == "$.count" and d["kind"] == "value_mismatch" for d in out_r.diffs)

    # Schema mismatch (missing required key)
    schema_r = compare_shadow_vs_baseline(
        "demo-skill",
        {"status": "ok", "items": [1]},
        {"status": "ok"},
        required_keys=["items"],
    )
    assert schema_r.matched is False
    assert schema_r.divergence_kind == "schema_mismatch"
    assert any(d["path"] == "$.items" and d["kind"] == "schema_mismatch" for d in schema_r.diffs)

    # Bool vs int must be flagged as type_mismatch
    type_r = compare_shadow_vs_baseline("demo-skill", {"flag": True}, {"flag": 1})
    assert type_r.matched is False
    assert type_r.divergence_kind == "type_mismatch"
    assert type_r.diffs[0]["kind"] == "type_mismatch"


def test_quarantine_on_repeated_divergence_and_receipt_emission(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    skill_id = "shadow-skill"
    sdir = _seed_degraded_skill(store_dir, skill_id)

    mismatch = compare_shadow_vs_baseline(skill_id, {"v": 1}, {"v": 2})
    first = quarantine_on_repeated_divergence(
        skill_id, mismatch, store_dir=store_dir, divergence_threshold=2
    )
    assert first["quarantined"] is False
    assert first["divergence_count"] == 1
    assert first["receipt_path"] is not None
    assert Path(first["receipt_path"]).is_file()

    # Clean match resets counter
    match = compare_shadow_vs_baseline(skill_id, {"v": 1}, {"v": 1})
    reset = quarantine_on_repeated_divergence(
        skill_id, match, store_dir=store_dir, divergence_threshold=2
    )
    assert reset["quarantined"] is False
    assert reset["divergence_count"] == 0

    # Two consecutive mismatches trigger fail-closed quarantine
    quarantine_on_repeated_divergence(
        skill_id, mismatch, store_dir=store_dir, divergence_threshold=2
    )
    second = quarantine_on_repeated_divergence(
        skill_id, mismatch, store_dir=store_dir, divergence_threshold=2
    )
    assert second["quarantined"] is True
    assert second["divergence_count"] == 2

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "quarantined"
    assert health["quarantined"] is True
    assert active["health_state"] == "quarantined"
    assert active["quarantined"] is True

    drift_data = json.loads(Path(second["receipt_path"]).read_text(encoding="utf-8"))
    assert drift_data["drift_kind"] == "shadow_divergence"
    assert drift_data["recommended_action"] == "quarantine"
    assert drift_data["severity"] == "critical"
    # Quarantined skill is excluded from degraded auto-heal scan
    assert skill_id not in detect_degraded_smartscripts(store_dir)


def test_auto_heal_repairs_dirty_done_json_and_stale_lock(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store_dir = tmp_path / "store"
    skill_id = "heal-done"
    sdir = _seed_degraded_skill(store_dir, skill_id)

    (repo / "DONE.json").write_text('{"status":"completed"}\n', encoding="utf-8")
    diag = diagnose_deopt(skill_id, store_dir=store_dir, worktree=repo)
    assert diag.cause_class == CAUSE_DIRTY_DONE_JSON
    assert diag.safe_to_repair is True

    outcome = auto_heal_smartscript(skill_id, store_dir=store_dir, worktree=repo)
    assert outcome.healed is True
    assert outcome.promoted is True
    assert outcome.shadow_verified is True
    assert not (repo / "DONE.json").exists()
    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "healthy"
    assert health["degraded"] is False

    # Stale index.lock repair
    lock_skill = "heal-lock"
    _seed_degraded_skill(store_dir, lock_skill)
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text("", encoding="utf-8")
    diag_lock = diagnose_deopt(lock_skill, store_dir=store_dir, worktree=repo)
    assert diag_lock.cause_class == CAUSE_STALE_WORKTREE_LOCK
    lock_outcome = auto_heal_smartscript(lock_skill, store_dir=store_dir, worktree=repo)
    assert lock_outcome.healed is True
    assert not lock_path.exists()


def test_auto_heal_refuses_tracked_modification_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store_dir = tmp_path / "store"
    skill_id = "unsafe-skill"
    _seed_degraded_skill(store_dir, skill_id)

    (repo / "README.md").write_text("modified tracked file\n", encoding="utf-8")
    diag = diagnose_deopt(skill_id, store_dir=store_dir, worktree=repo)
    assert diag.cause_class == CAUSE_UNKNOWN_UNSAFE
    assert diag.safe_to_repair is False

    plan = synthesize_repair_plan(diag, worktree=repo)
    assert plan.refused is True

    outcome = auto_heal_smartscript(skill_id, store_dir=store_dir, worktree=repo)
    assert outcome.healed is False
    assert outcome.promoted is False
    assert outcome.status == "rejected_unsafe"
    assert (repo / "README.md").read_text(encoding="utf-8") == "modified tracked file\n"


def test_record_shadow_failure_quarantines_after_threshold(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    skill_id = "shadow-fail"
    sdir = _seed_degraded_skill(store_dir, skill_id)

    r1 = record_shadow_failure_and_maybe_quarantine(
        store_dir,
        skill_id,
        shadow_details={"error": "mismatch_1"},
        failure_threshold=2,
    )
    assert r1["quarantined"] is False
    assert r1["shadow_failure_count"] == 1

    r2 = record_shadow_failure_and_maybe_quarantine(
        store_dir,
        skill_id,
        shadow_details={"error": "mismatch_2"},
        failure_threshold=2,
    )
    assert r2["quarantined"] is True
    assert r2["shadow_failure_count"] == 2

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "quarantined"
    assert health["quarantined"] is True

    lines = [
        json.loads(line)
        for line in (sdir / "exec_receipts.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines[0]["event"] == "smartscript.shadow_verification_failed"
    assert lines[1]["event"] == "smartscript.quarantined_fail_closed"
