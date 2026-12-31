"""Edge-case behavioral tests for bus handoff verifier and shift rotation hardening."""

from __future__ import annotations

import json
import pathlib
from datetime import datetime, timezone
from typing import Any

import pytest

from fractalpus.bus import directory as _bus_directory  # noqa: F401 - break import cycle
from fractalpus.bus.handoff_verifier import (
    _check_polling_and_context_budget,
    _load_shift_entries_with_errors,
    verify_shift_handoff,
)
from fractalpus.bus.rotate_shift import _restore_backups, rotate_shift


def _seed_healthy_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": None,
                "scope_repo": repo_root.name,
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text("# Current\nAll green.\n", encoding="utf-8")
    (shifts_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"active_children": []}),
        encoding="utf-8",
    )
    (shifts_dir / "SHIFT_HANDOFF.md").write_text("# Handoff\n", encoding="utf-8")
    return repo_root, shifts_dir


def test_corrupt_shift_card_surfaces_in_verifier(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _seed_healthy_repo(tmp_path)
    (shifts_dir / "corrupt-card.json").write_text("{not valid json", encoding="utf-8")

    entries, errors = _load_shift_entries_with_errors(shifts_dir)
    assert entries == []
    assert len(errors) == 1
    assert errors[0]["kind"] == "invalid_json"

    report = verify_shift_handoff(
        repo_root=repo_root,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        now_utc=datetime.now(timezone.utc),
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks
    assert "zero_zombie_l3_workers" in report.failing_checks


def test_corrupt_manifest_conversations_surfaces_error(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _seed_healthy_repo(tmp_path)
    (shifts_dir / "manifest.json").write_text(
        json.dumps({"conversations": "not-a-list"}),
        encoding="utf-8",
    )

    _entries, errors = _load_shift_entries_with_errors(shifts_dir)
    assert any(err["kind"] == "invalid_manifest" for err in errors)

    report = verify_shift_handoff(
        repo_root=repo_root,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        now_utc=datetime.now(timezone.utc),
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks


def test_corrupt_handoff_json_fails_polling_and_context_budget(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _seed_healthy_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.json").write_text("{bad json", encoding="utf-8")

    res = _check_polling_and_context_budget(
        repo_root=repo_root,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
    )
    assert res.passed is False
    assert any("SHIFT_HANDOFF.json" in issue for issue in res.details["budget_issues"])


def test_malformed_poller_and_budget_types_fail_closed(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _seed_healthy_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps(
            {
                "active_pollers": "oops-not-a-list",
                "polling_loops": 123,
                "watch_pids": {"pid": 1},
                "context_budget": "not-a-dict",
            }
        ),
        encoding="utf-8",
    )

    res = _check_polling_and_context_budget(
        repo_root=repo_root,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
    )
    assert res.passed is False
    kinds = {f["kind"] for f in res.details["polling_findings"]}
    assert "active_pollers_invalid_type" in kinds
    assert "polling_loops_invalid_type" in kinds
    assert "watch_pids_invalid_type" in kinds
    assert any("context_budget" in issue for issue in res.details["budget_issues"])


def test_malformed_arrival_json_fails_fidelity_closed(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _seed_healthy_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF_ARRIVAL.json").write_text("{corrupt", encoding="utf-8")

    report = verify_shift_handoff(
        repo_root=repo_root,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        now_utc=datetime.now(timezone.utc),
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "shift_handoff_fidelity" in report.failing_checks


def test_rotate_shift_rejects_invalid_capsule_and_overrides_types(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "old-1.json").write_text(
        json.dumps({"conversation_id": "old-1", "status": "active", "role": "builder"}),
        encoding="utf-8",
    )

    with pytest.raises(TypeError, match="handoff_capsule"):
        rotate_shift(shifts_dir, "old-1", "new-1", handoff_capsule="bad")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="new_card_overrides"):
        rotate_shift(shifts_dir, "old-1", "new-1", new_card_overrides=["bad"])  # type: ignore[arg-type]


def test_rotate_shift_refuses_to_overwrite_existing_new_card(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "old-1.json").write_text(
        json.dumps({"conversation_id": "old-1", "status": "active", "role": "builder"}),
        encoding="utf-8",
    )
    existing_new: dict[str, Any] = {
        "conversation_id": "new-1",
        "status": "active",
        "role": "unrelated",
    }
    (shifts_dir / "new-1.json").write_text(json.dumps(existing_new), encoding="utf-8")

    with pytest.raises(FileExistsError, match="new-1"):
        rotate_shift(shifts_dir, "old-1", "new-1")

    assert json.loads((shifts_dir / "new-1.json").read_text(encoding="utf-8")) == existing_new


def test_restore_backups_returns_errors_instead_of_swallowing(tmp_path: pathlib.Path) -> None:
    directory_target = tmp_path / "is_a_dir"
    directory_target.mkdir()
    errors = _restore_backups({directory_target: None})
    assert len(errors) == 1
    assert errors[0][0] == directory_target
