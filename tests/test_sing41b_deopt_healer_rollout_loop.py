"""Closed-loop tests for Deopt Auto-Healer -> Pack Canary Rollout Controller (SING-41B)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.smartscripts.deopt_auto_healer import (
    CAUSE_DIRTY_DONE_JSON,
    CAUSE_UNKNOWN_UNSAFE,
    _compute_heal_content_hash,
    heal_and_evaluate_canary_rollout,
)
from fractalpus.smartscripts.pack_rollout_controller import (
    STATE_PROMOTED,
    STATE_ROLLED_BACK,
    PackRolloutController,
    PackRolloutError,
    PackRolloutRecord,
    compute_rollback_cooldown_s,
)

PREV_SHA256 = "1" * 64
CAND_SHA256 = "2" * 64
OTHER_SHA256 = "3" * 64


def _init_git_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init"], cwd=wt, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=wt,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=wt,
        check=True,
        capture_output=True,
    )
    tracked = wt / "tracked.txt"
    tracked.write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=wt, check=True, capture_output=True)
    return wt


def _seed_degraded_skill(store_dir: Path, skill_id: str) -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "status": "degraded",
                "deopt_code": "POST_COMMIT_DEOPT",
                "last_error": "dirty worktree DONE.json",
            }
        ),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "status": "degraded",
                "deopt_code": "POST_COMMIT_DEOPT",
            }
        ),
        encoding="utf-8",
    )
    return skill_dir


def _write_lockfile(path: Path, packs: dict[str, object]) -> Path:
    path.write_text(json.dumps({"packs": packs}, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_clean_heal_stages_canary_promotes_and_links_diagnosis(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path)
    (wt / "DONE.json").write_text('{"ok": true}\n', encoding="utf-8")

    store_dir = tmp_path / "store"
    skill_dir = _seed_degraded_skill(store_dir, "demo-skill")
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {
            "demo-pack": {"sha256": PREV_SHA256, "version": "1.0.0"},
            "untouched-pack": {"sha256": OTHER_SHA256, "version": "9.0.0"},
        },
    )
    state_dir = tmp_path / "rollouts"

    outcome = heal_and_evaluate_canary_rollout(
        "demo-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="demo-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[True, True, True, True, True],
        state_dir=state_dir,
        worktree=wt,
        min_samples=5,
        failure_rate_threshold=0.5,
        now_ts=1000.0,
    )

    assert outcome.status == "promoted"
    assert outcome.heal_outcome.healed is True
    assert outcome.heal_outcome.promoted is True
    assert outcome.heal_outcome.diagnosis.cause_class == CAUSE_DIRTY_DONE_JSON
    assert not (wt / "DONE.json").exists()
    assert outcome.consecutive_rollbacks == 0
    assert outcome.cooldown_until_ts == 0.0
    assert outcome.quarantined is False

    lock_after = _read_json(lockfile)
    assert lock_after["packs"]["demo-pack"]["sha256"] == CAND_SHA256
    assert lock_after["packs"]["untouched-pack"]["sha256"] == OTHER_SHA256

    assert outcome.receipt_path is not None
    receipt = _read_json(Path(outcome.receipt_path))
    assert receipt["action"] == "promote"
    assert receipt["state"] == STATE_PROMOTED
    assert receipt["active_sha256"] == CAND_SHA256
    assert receipt["diagnosis"]["skill_id"] == "demo-skill"
    assert receipt["diagnosis"]["cause_class"] == CAUSE_DIRTY_DONE_JSON
    assert receipt["diagnosis"]["deopt_code"] == "POST_COMMIT_DEOPT"
    assert receipt["diagnosis_hash"] == _compute_heal_content_hash(outcome.heal_outcome.diagnosis)
    assert outcome.diagnosis_hash == receipt["diagnosis_hash"]

    health_after = _read_json(skill_dir / "health.json")
    assert health_after["health_state"] == "healthy"


def test_repeated_canary_failures_rollback_exponential_backoff_and_quarantine(
    tmp_path: Path,
) -> None:
    wt = _init_git_worktree(tmp_path)
    store_dir = tmp_path / "store"
    skill_dir = _seed_degraded_skill(store_dir, "flaky-skill")
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"flaky-pack": {"sha256": PREV_SHA256, "version": "1.0.0"}},
    )
    state_dir = tmp_path / "rollouts"

    # Attempt 1 at t=1000 -> rollback #1 -> cooldown = 60s (until 1060)
    (wt / "DONE.json").write_text('{"attempt": 1}\n', encoding="utf-8")
    r1 = heal_and_evaluate_canary_rollout(
        "flaky-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="flaky-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[True, False, False, False, True],
        state_dir=state_dir,
        worktree=wt,
        min_samples=5,
        failure_rate_threshold=0.5,
        base_rollback_cooldown_s=60.0,
        quarantine_after_rollbacks=3,
        now_ts=1000.0,
    )
    assert r1.status == "rolled_back"
    assert r1.consecutive_rollbacks == 1
    assert r1.cooldown_until_ts == pytest.approx(1060.0)
    assert r1.quarantined is False
    assert _read_json(lockfile)["packs"]["flaky-pack"]["sha256"] == PREV_SHA256
    assert r1.receipt_path is not None
    receipt1 = _read_json(Path(r1.receipt_path))
    assert receipt1["action"] == "rollback"
    assert receipt1["state"] == STATE_ROLLED_BACK
    assert receipt1["active_sha256"] == PREV_SHA256
    assert receipt1["diagnosis"]["cause_class"] == CAUSE_DIRTY_DONE_JSON
    assert receipt1["diagnosis_hash"] == r1.diagnosis_hash
    assert receipt1["consecutive_rollbacks"] == 1
    assert receipt1["cooldown_until_ts"] == pytest.approx(1060.0)
    assert receipt1["quarantined"] is False
    assert _read_json(skill_dir / "health.json")["heal_cooldown_until_ts"] == pytest.approx(1060.0)

    # Immediate retry during cooldown (t=1030) must skip without mutating lockfile
    (wt / "DONE.json").write_text('{"attempt": "blocked"}\n', encoding="utf-8")
    blocked = heal_and_evaluate_canary_rollout(
        "flaky-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="flaky-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[True, True, True, True, True],
        state_dir=state_dir,
        worktree=wt,
        base_rollback_cooldown_s=60.0,
        quarantine_after_rollbacks=3,
        now_ts=1030.0,
    )
    assert blocked.status == "cooldown_skipped"
    assert blocked.consecutive_rollbacks == 1
    assert blocked.cooldown_until_ts == pytest.approx(1060.0)
    assert _read_json(lockfile)["packs"]["flaky-pack"]["sha256"] == PREV_SHA256
    assert (wt / "DONE.json").exists()

    # Attempt 2 at t=1061 -> rollback #2 -> cooldown = 120s (until 1181)
    r2 = heal_and_evaluate_canary_rollout(
        "flaky-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="flaky-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[False, False, False, True, True],
        state_dir=state_dir,
        worktree=wt,
        base_rollback_cooldown_s=60.0,
        quarantine_after_rollbacks=3,
        now_ts=1061.0,
    )
    assert r2.status == "rolled_back"
    assert r2.consecutive_rollbacks == 2
    assert r2.cooldown_until_ts == pytest.approx(1181.0)
    assert r2.quarantined is False
    assert _read_json(lockfile)["packs"]["flaky-pack"]["sha256"] == PREV_SHA256

    # Attempt 3 at t=1182 -> rollback #3 -> cooldown = 240s (until 1422) + QUARANTINED
    (wt / "DONE.json").write_text('{"attempt": 3}\n', encoding="utf-8")
    r3 = heal_and_evaluate_canary_rollout(
        "flaky-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="flaky-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[False, False, False, False, False],
        state_dir=state_dir,
        worktree=wt,
        base_rollback_cooldown_s=60.0,
        quarantine_after_rollbacks=3,
        now_ts=1182.0,
    )
    assert r3.status == "rolled_back"
    assert r3.consecutive_rollbacks == 3
    assert r3.cooldown_until_ts == pytest.approx(1422.0)
    assert r3.quarantined is True
    assert _read_json(lockfile)["packs"]["flaky-pack"]["sha256"] == PREV_SHA256

    health_q = _read_json(skill_dir / "health.json")
    active_q = _read_json(skill_dir / "active.json")
    assert health_q["health_state"] == "quarantined"
    assert active_q["health_state"] == "quarantined"
    assert health_q["consecutive_rollbacks"] == 3

    # Attempt 4 long after cooldown expires must remain quarantined fail-closed
    (wt / "DONE.json").write_text('{"attempt": 4}\n', encoding="utf-8")
    r4 = heal_and_evaluate_canary_rollout(
        "flaky-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="flaky-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[True, True, True, True, True],
        state_dir=state_dir,
        worktree=wt,
        base_rollback_cooldown_s=60.0,
        quarantine_after_rollbacks=3,
        now_ts=99999.0,
    )
    assert r4.status == "quarantined"
    assert r4.quarantined is True
    assert _read_json(lockfile)["packs"]["flaky-pack"]["sha256"] == PREV_SHA256
    assert (wt / "DONE.json").exists()


def test_unsafe_tracked_modification_fails_closed_without_touching_lockfile(
    tmp_path: Path,
) -> None:
    wt = _init_git_worktree(tmp_path)
    (wt / "tracked.txt").write_text("modified\n", encoding="utf-8")

    store_dir = tmp_path / "store"
    _seed_degraded_skill(store_dir, "unsafe-skill")
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"unsafe-pack": {"sha256": PREV_SHA256}},
    )
    before_bytes = lockfile.read_bytes()

    outcome = heal_and_evaluate_canary_rollout(
        "unsafe-skill",
        store_dir=store_dir,
        lockfile_path=lockfile,
        pack_id="unsafe-pack",
        candidate_sha256=CAND_SHA256,
        canary_outcomes=[True, True, True, True, True],
        state_dir=tmp_path / "rollouts",
        worktree=wt,
        now_ts=1000.0,
    )

    assert outcome.status == "rejected_unsafe"
    assert outcome.heal_outcome.healed is False
    assert outcome.heal_outcome.diagnosis.cause_class == CAUSE_UNKNOWN_UNSAFE
    assert lockfile.read_bytes() == before_bytes


def test_exponential_cooldown_formula_and_legacy_record_compat(tmp_path: Path) -> None:
    assert compute_rollback_cooldown_s(0, base_cooldown_s=30.0) == 0.0
    assert compute_rollback_cooldown_s(1, base_cooldown_s=30.0) == 30.0
    assert compute_rollback_cooldown_s(2, base_cooldown_s=30.0) == 60.0
    assert compute_rollback_cooldown_s(3, base_cooldown_s=30.0) == 120.0
    assert compute_rollback_cooldown_s(4, base_cooldown_s=30.0) == 240.0

    with pytest.raises(PackRolloutError):
        compute_rollback_cooldown_s(1, base_cooldown_s=-1.0)

    legacy = PackRolloutRecord.from_dict(
        {
            "pack_id": "legacy-pack",
            "state": "CANARY",
            "previous_sha256": PREV_SHA256,
            "candidate_sha256": CAND_SHA256,
        }
    )
    assert legacy.diagnosis is None
    assert legacy.diagnosis_hash == ""
    assert legacy.consecutive_rollbacks == 0
    assert legacy.cooldown_until_ts == 0.0
    assert legacy.quarantined is False

    # Diagnosis hash is deterministic independent of artifact ordering
    lockfile = _write_lockfile(tmp_path / "depot.lock.json", {"p": PREV_SHA256})
    ctrl = PackRolloutController(lockfile_path=lockfile, state_dir=tmp_path / "rollouts")
    rec_a = ctrl.stage_rollout(
        "p",
        candidate_sha256=CAND_SHA256,
        diagnosis={
            "skill_id": "s",
            "cause_class": CAUSE_DIRTY_DONE_JSON,
            "deopt_code": "POST_COMMIT_DEOPT",
            "reason": "r",
            "artifacts": ["b", "a"],
        },
    )
    rec_b = ctrl.stage_rollout(
        "p",
        candidate_sha256=CAND_SHA256,
        diagnosis={
            "skill_id": "s",
            "cause_class": CAUSE_DIRTY_DONE_JSON,
            "deopt_code": "POST_COMMIT_DEOPT",
            "reason": "r",
            "artifacts": ["a", "b"],
        },
    )
    assert rec_a.diagnosis_hash == rec_b.diagnosis_hash
    assert len(rec_a.diagnosis_hash) == 64
