"""Behavioral tests for onboarding consent-flow and stack-profiler adapters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.onboarding_cells.auto_consent_flow import (
    ONBOARDING_STATE_REL,
    record_auto_upgrade_decision,
    record_deferred_decisions,
    run_interactive_consent_switchboard,
    stamp_repo_onboarding_version,
)
from fractalpus.stack_profiler.adapters import (
    RepoSnapshot,
    detect_registered_stacks,
    register_stack_adapter,
    unregister_stack_adapter,
)


def _make_snapshot(repo_root: Path, rel_files: list[str]) -> RepoSnapshot:
    ext_counts: dict[str, int] = {}
    top_dirs: set[str] = set()
    for rel in rel_files:
        if "/" in rel:
            top_dirs.add(rel.split("/", 1)[0])
        suffix = Path(rel).suffix.lower()
        if suffix:
            ext_counts[suffix] = ext_counts.get(suffix, 0) + 1
    return RepoSnapshot(
        repo_root=repo_root,
        rel_files=tuple(rel_files),
        top_dirs=tuple(sorted(top_dirs)),
        ext_counts=ext_counts,
    )


def test_stamp_repo_onboarding_version_rejects_corrupt_json(tmp_path: Path) -> None:
    state_path = tmp_path / ONBOARDING_STATE_REL
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(ValueError, match="malformed JSON"):
        stamp_repo_onboarding_version(tmp_path, version="1.2.3")


def test_stamp_repo_onboarding_version_rejects_non_object_repo_decisions(tmp_path: Path) -> None:
    state_path = tmp_path / ONBOARDING_STATE_REL
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"repo_decisions": ["bad"]}), encoding="utf-8")

    with pytest.raises(ValueError, match="non-object 'repo_decisions'"):
        stamp_repo_onboarding_version(
            tmp_path,
            version="1.2.3",
            repo_decisions={"autopilot": "granted"},
        )


def test_stamp_repo_onboarding_version_rejects_invalid_state(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid consent state"):
        stamp_repo_onboarding_version(
            tmp_path,
            version="1.2.3",
            repo_decisions={"autopilot": "maybe"},
        )


def test_record_auto_upgrade_decision_rejects_corrupt_user_config(tmp_path: Path) -> None:
    u_cfg = tmp_path / "user_config.json"
    u_cfg.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(ValueError, match="non-object JSON"):
        record_auto_upgrade_decision(True, tmp_path, user_config_path=u_cfg, apply_to_repo=False)


def test_record_deferred_decisions_rejects_corrupt_user_config(tmp_path: Path) -> None:
    u_cfg = tmp_path / "user_config.json"
    u_cfg.write_text("{corrupt", encoding="utf-8")

    with pytest.raises(ValueError, match="malformed JSON"):
        record_deferred_decisions(["autopilot"], user_config_path=u_cfg)


def test_interactive_switchboard_defers_on_ambiguous_input(tmp_path: Path) -> None:
    u_cfg = tmp_path / "user_config.json"
    res = run_interactive_consent_switchboard(
        tmp_path,
        reason="test",
        user_config_path=u_cfg,
        input_fn=lambda _prompt: "hmm-not-sure",
        print_fn=lambda _msg: None,
        env={},
    )
    assert res["prompted"] is True
    assert res["decided_organs"] == {}
    assert len(res["deferred_organs"]) >= 1
    assert res["auto_upgrade_set"] is None


def test_interactive_switchboard_grants_only_on_explicit_yes(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    u_cfg = tmp_path / "user_config.json"
    answers = iter(["all", "y"])
    res = run_interactive_consent_switchboard(
        repo_dir,
        reason="test",
        user_config_path=u_cfg,
        input_fn=lambda _prompt: next(answers),
        print_fn=lambda _msg: None,
        env={},
    )
    assert res["prompted"] is True
    assert len(res["decided_organs"]) >= 1
    assert all(v == "granted" for v in res["decided_organs"].values())
    assert res["auto_upgrade_set"] is True


def test_repo_snapshot_read_manifest_blocks_path_traversal(tmp_path: Path) -> None:
    secret = tmp_path.parent / f"{tmp_path.name}_outside.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    try:
        snap = _make_snapshot(tmp_path, ["pyproject.toml"])
        assert snap.read_manifest("../" + secret.name) == ""
    finally:
        secret.unlink(missing_ok=True)


def test_detect_registered_stacks_python_and_malformed_package_json(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (tmp_path / "package.json").write_text("{not valid json", encoding="utf-8")
    snap = _make_snapshot(tmp_path, ["pyproject.toml", "package.json"])

    detections = detect_registered_stacks(snap, allow_blood_s0=False)
    ids = {d.stack_id for d in detections}
    assert "python" in ids
    assert "typescript" in ids
    assert "nextjs" not in ids


def test_custom_stack_adapter_registration_lifecycle(tmp_path: Path) -> None:
    stack_id = "_test_on2_custom_stack"

    @register_stack_adapter(stack_id, display_name="Custom Test", priority=999)
    def _detect_custom(snapshot: RepoSnapshot):
        if snapshot.has_file("custom.marker"):
            from fractalpus.stack_profiler.adapters import StackDetection

            return StackDetection(
                stack_id=stack_id,
                display_name="Custom Test",
                confidence=1.0,
                evidence_files=["custom.marker"],
            )
        return None

    try:
        (tmp_path / "custom.marker").write_text("ok", encoding="utf-8")
        snap = _make_snapshot(tmp_path, ["custom.marker"])
        detections = detect_registered_stacks(snap, allow_blood_s0=False)
        assert any(d.stack_id == stack_id for d in detections)
    finally:
        assert unregister_stack_adapter(stack_id) is True
