"""Behavioral edge-case tests for taste_sauce_compiler and fleet_pack_healer (#6484)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from fractalpus.smartscripts.fleet_pack_healer import (
    _FLEET_RECOMPILE_STATE_FILENAME,
    _filter_drifted_packs_with_guard,
    sanitize_worktree_for_merge_closeout,
)
from fractalpus.smartscripts.taste_sauce_compiler import (
    compile_taste_sauce_trajectory,
    scan_and_compile_taste_sauce,
)


@dataclass(frozen=True)
class _FakeDriftReport:
    skill_id: str
    drift_reason: str = "sha_mismatch"

    def to_dict(self) -> dict[str, str]:
        return {"skill_id": self.skill_id, "drift_reason": self.drift_reason}


def _affirm_judge(_payload: dict) -> dict:
    return {"verdict": "act", "covers_goal": True}


def test_compile_rejects_non_sequence_steps_fail_closed() -> None:
    for bad_steps in ("not-a-list", 42, {"cmd": "echo hi"}, b"bytes"):
        result = compile_taste_sauce_trajectory(
            {"trajectory_id": "bad-steps", "steps": bad_steps},
            judge_fn=_affirm_judge,
        )
        assert result["decision"] == "escalate"
        assert result["reason"] == "invalid_trajectory_steps"
        assert result["prep_steps"] == []
        assert result["taste_checkpoints"] == []


def test_compile_escalates_on_malformed_step_entries_no_silent_drop() -> None:
    result = compile_taste_sauce_trajectory(
        {
            "trajectory_id": "mixed-steps",
            "steps": [{"command": "git status"}, "corrupt-entry", 123],
        },
        judge_fn=_affirm_judge,
    )
    assert result["decision"] == "escalate"
    assert result["reason"] == "malformed_step_entries:2"


def test_scan_tracks_malformed_jsonl_lines_and_non_mapping_trajectories(
    tmp_path: Path,
) -> None:
    traces_file = tmp_path / "traces.jsonl"
    valid = json.dumps({"trajectory_id": "ok-1", "steps": [{"command": "git status"}]})
    no_steps = json.dumps({"trajectory_id": "bad-shape", "steps": "oops"})
    traces_file.write_text(f"{valid}\n{{bad json\n{no_steps}\n", encoding="utf-8")

    scan = scan_and_compile_taste_sauce(
        tmp_path,
        traces_path=traces_file,
        judge_fn=_affirm_judge,
    )
    assert scan["trajectories_scanned"] == 1
    assert scan["compiled_count"] == 1
    assert scan["skipped_malformed_lines"] == 2
    assert scan["read_errors"] == []

    mem_scan = scan_and_compile_taste_sauce(
        tmp_path,
        trajectories=[{"trajectory_id": "ok-2", "steps": []}, "not-a-mapping"],  # type: ignore[list-item]
        judge_fn=_affirm_judge,
    )
    assert mem_scan["trajectories_scanned"] == 1
    assert mem_scan["skipped_malformed_lines"] == 1


def test_filter_drifted_packs_handles_bool_nan_inf_state_and_cooldown(
    tmp_path: Path,
) -> None:
    report = _FakeDriftReport(skill_id="py-test")
    from fractalpus.smartscripts.fleet_pack_healer import _report_content_hash

    chash = _report_content_hash(report)
    guard_path = tmp_path / _FLEET_RECOMPILE_STATE_FILENAME

    # +inf last_ts must NOT permanently suppress recompilation.
    guard_path.write_text(
        json.dumps({"py-test": {"content_hash": chash, "last_ts": float("inf")}}),
        encoding="utf-8",
    )
    allowed, skipped = _filter_drifted_packs_with_guard(
        [report], tmp_path, cooldown_sec=300.0, now_ts=1000.0
    )
    assert len(allowed) == 1
    assert skipped == []

    # bool last_ts must NOT be coerced to int 1.0.
    guard_path.write_text(
        json.dumps({"py-test": {"content_hash": chash, "last_ts": True}}),
        encoding="utf-8",
    )
    allowed, skipped = _filter_drifted_packs_with_guard(
        [report], tmp_path, cooldown_sec=300.0, now_ts=10.0
    )
    assert len(allowed) == 1
    assert skipped == []

    # NaN / negative / bool cooldown_sec falls back safely to default cooldown.
    guard_path.write_text(
        json.dumps({"py-test": {"content_hash": chash, "last_ts": 990.0}}),
        encoding="utf-8",
    )
    for bad_cooldown in (math.nan, -10.0, True):
        allowed, skipped = _filter_drifted_packs_with_guard(
            [report], tmp_path, cooldown_sec=bad_cooldown, now_ts=1000.0  # type: ignore[arg-type]
        )
        assert allowed == []
        assert skipped == ["py-test"]

    # Future timestamp (clock skew) must NOT suppress recompilation.
    guard_path.write_text(
        json.dumps({"py-test": {"content_hash": chash, "last_ts": 2000.0}}),
        encoding="utf-8",
    )
    allowed, skipped = _filter_drifted_packs_with_guard(
        [report], tmp_path, cooldown_sec=300.0, now_ts=1000.0
    )
    assert len(allowed) == 1
    assert skipped == []


def test_sanitize_worktree_refuses_invalid_stale_lock_age(tmp_path: Path) -> None:
    for bad_age in (math.nan, math.inf, -1.0, True):
        res = sanitize_worktree_for_merge_closeout(
            tmp_path,
            stale_lock_age_seconds=bad_age,  # type: ignore[arg-type]
        )
        assert res.refused is True
        assert res.clean is False
        assert "stale_lock_age_seconds" in res.refusal_reason
