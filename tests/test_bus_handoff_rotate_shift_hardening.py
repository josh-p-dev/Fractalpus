"""Real behavioral hardening tests for handoff_verifier and rotate_shift."""

from __future__ import annotations

import json
import pathlib
from datetime import datetime, timezone

import pytest

import fractalpus.bus.directory  # noqa: F401 - prime circular import order before rotate_shift
from fractalpus.bus.handoff_verifier import (
    _check_live_child_cid_accounting,
    _check_polling_and_context_budget,
    verify_shift_handoff,
)
from fractalpus.bus.rotate_shift import _restore_backups, rotate_shift


def _write_json(path: pathlib.Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _setup_minimal_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        ops_dir / "MISSION.json",
        {
            "status": "active",
            "superseded_by": None,
            "scope_repo": tmp_path.name,
        },
    )
    (ops_dir / "CURRENT.md").write_text("# Current state\nOK\n", encoding="utf-8")
    return ops_dir, shifts_dir


def test_handoff_verifier_fails_closed_on_corrupted_json_even_with_md(
    tmp_path: pathlib.Path,
) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.json").write_text("{not valid json", encoding="utf-8")
    (shifts_dir / "SHIFT_HANDOFF.md").write_text(
        "# Shift Handoff\n- child-123\n", encoding="utf-8"
    )
    entries = [{"conversation_id": "child-123", "status": "active", "level": "L2"}]

    result = _check_live_child_cid_accounting(handoff_dir=shifts_dir, entries=entries)

    assert result.passed is False
    assert "invalid" in result.summary.lower()
    assert result.details["handoff_json_error"] is not None
    assert result.details["handoff_json_present"] is False
    assert result.details["handoff_md_present"] is True
    assert result.details["missing_child_cids"] == ["child-123"]


def test_handoff_verifier_fails_closed_on_non_object_json_even_with_md(
    tmp_path: pathlib.Path,
) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.json").write_text('["not", "an", "object"]', encoding="utf-8")
    (shifts_dir / "SHIFT_HANDOFF.md").write_text("child-123\n", encoding="utf-8")

    result = _check_live_child_cid_accounting(
        handoff_dir=shifts_dir,
        entries=[{"conversation_id": "child-123", "status": "active"}],
    )

    assert result.passed is False
    assert result.details["handoff_json_error"] == "not_json_object"


def test_handoff_verifier_allows_md_only_when_json_missing(tmp_path: pathlib.Path) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.md").write_text("Active: child-123\n", encoding="utf-8")

    result = _check_live_child_cid_accounting(
        handoff_dir=shifts_dir,
        entries=[{"conversation_id": "child-123", "status": "active"}],
    )

    assert result.passed is True
    assert result.details["missing_child_cids"] == []


def test_polling_check_handles_corrupted_descriptor_json_fail_closed(
    tmp_path: pathlib.Path,
) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    (shifts_dir / "bus_watch.json").write_text("{corrupt", encoding="utf-8")

    result = _check_polling_and_context_budget(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
    )

    assert result.passed is False
    findings = result.details["polling_findings"]
    assert any(f.get("kind") == "descriptor_invalid" for f in findings)


def test_polling_check_handles_unreadable_pid_file_fail_closed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    pid_file = shifts_dir / "bus_watch.pid"
    pid_file.write_text("12345", encoding="utf-8")

    orig_read_text = pathlib.Path.read_text

    def _boom(self: pathlib.Path, *args: object, **kwargs: object) -> str:
        if self == pid_file:
            raise OSError("permission denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", _boom)

    result = _check_polling_and_context_budget(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
    )

    assert result.passed is False
    findings = result.details["polling_findings"]
    assert any(f.get("kind") == "pid_file_unreadable" for f in findings)


def test_verify_shift_handoff_end_to_end_blocks_corrupted_handoff(
    tmp_path: pathlib.Path,
) -> None:
    _, shifts_dir = _setup_minimal_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.json").write_text("{bad", encoding="utf-8")
    (shifts_dir / "SHIFT_HANDOFF.md").write_text("ok", encoding="utf-8")

    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        now_utc=datetime.now(timezone.utc),
        git_status_fn=lambda _root: (0, "", ""),
    )

    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks


@pytest.mark.parametrize(
    ("old_cid", "new_cid"),
    [
        ("", "new-1"),
        ("   ", "new-1"),
        ("old-1", ""),
        ("old-1", "   "),
        ("../evil", "new-1"),
        ("old-1", "../evil"),
        ("a/b", "new-1"),
        ("old-1", "a\\b"),
        ("old..1", "new-1"),
    ],
)
def test_rotate_shift_rejects_invalid_and_traversal_cids(
    tmp_path: pathlib.Path,
    old_cid: str,
    new_cid: str,
) -> None:
    with pytest.raises(ValueError):
        rotate_shift(tmp_path, old_cid, new_cid)


def test_rotate_shift_strips_whitespace_and_protects_identity_fields(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    old_cid = "shift-old-001"
    new_cid = "shift-new-002"
    _write_json(
        shifts_dir / f"{old_cid}.json",
        {
            "conversation_id": old_cid,
            "role": "builder",
            "level": "L3",
            "slot": "bi1",
            "status": "active",
            "goal_mode": "auto",
        },
    )

    result = rotate_shift(
        shifts_dir,
        f"  {old_cid}  ",
        f"  {new_cid}  ",
        new_card_overrides={
            "conversation_id": "hijacked-id",
            "rotated_from": "fake-origin",
            "custom_tag": "preserved",
        },
    )

    assert result["ok"] is True
    assert result["old_cid"] == old_cid
    assert result["new_cid"] == new_cid

    new_card = json.loads((shifts_dir / f"{new_cid}.json").read_text(encoding="utf-8"))
    assert new_card["conversation_id"] == new_cid
    assert new_card["rotated_from"] == old_cid
    assert new_card["custom_tag"] == "preserved"


def test_restore_backups_continues_after_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text('{"state":"dirty"}', encoding="utf-8")
    second.write_text('{"state":"dirty"}', encoding="utf-8")

    orig_unlink = pathlib.Path.unlink

    def _boom_unlink(self: pathlib.Path, missing_ok: bool = False) -> None:
        if self == first:
            raise RuntimeError("unexpected failure")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(pathlib.Path, "unlink", _boom_unlink)

    _restore_backups({first: None, second: b'{"state":"clean"}'})

    assert second.read_bytes() == b'{"state":"clean"}'
