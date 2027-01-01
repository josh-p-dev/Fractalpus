"""Tests for BU-2 (#8257): Structured Living Memory Closeout & --auto-enrich-closeout."""

from __future__ import annotations

import json
import pathlib
from unittest.mock import patch

import pytest

from fractalpus.bus.finish import (
    LIVING_MEMORY_FIELDS,
    auto_enrich_closeout,
    build_board_sync_command,
    format_living_memory_markdown,
    validate_living_memory,
)
from fractalpus.bus_cells import packet_validate_cell
from scripts import org_bus as _org_bus  # noqa: F401 - binds bus_cells._shared.get_org_bus()


def _write_bound_packet(
    tmp_path: pathlib.Path,
    *,
    living_memory: object = ...,
    schema_version: str = "1.0",
    no_gh_issue: bool = False,
) -> pathlib.Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# Deliverable\nImplemented living memory closeout.\n", encoding="utf-8")

    card = {
        "conversation_id": "conv-bu2-test",
        "slot": "l3_bu2_test",
        "level": "L3",
        "role": "builder",
        "ticket_issue": 8257,
        "no_gh_issue": no_gh_issue,
    }
    (tmp_path / "pcp_card.json").write_text(json.dumps(card), encoding="utf-8")

    done: dict[str, object] = {
        "schema_version": schema_version,
        "conversation_id": "conv-bu2-test",
        "slot": "l3_bu2_test",
        "level": "L3",
        "role": "builder",
        "model": "gemini-helium-medium",
        "status": "completed",
        "deliverable_path": str(deliv),
        "completed_utc": "2027-01-01T08:00:00Z",
        "gh_issue_updated": True,
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9999",
        "commit_sha": "abcdef1234567",
    }
    if living_memory is not ...:
        done["living_memory"] = living_memory

    done_path = tmp_path / "DONE.json"
    done_path.write_text(json.dumps(done), encoding="utf-8")
    return done_path


def test_build_board_sync_command_emits_living_memory_markdown() -> None:
    lm = {
        "decisions_made": "Structured markdown replaces bare PR/SHA string for durable issue memory",
        "surprises_and_scars": "Windows BOM handling required utf-8-sig when reading sibling packets",
        "behavioral_verification": "pytest -q tests/test_bu2_finish_living_memory.py -> 4 passed (unit_verified)",
        "drift_check": "none",
        "gear_used": "s0_deterministic",
    }
    cmd = build_board_sync_command(
        issue=8257,
        board_status="in-review",
        pr_url="https://github.com/josh-p-dev/Fractalpus/pull/8299",
        commit_sha="1234567abcdef",
        living_memory=lm,
    )
    assert "--comment" in cmd
    comment = cmd[cmd.index("--comment") + 1]
    assert "## Living Memory Update" in comment
    for field in LIVING_MEMORY_FIELDS:
        assert f"**{field}:**" in comment
    assert "https://github.com/josh-p-dev/Fractalpus/pull/8299" in comment
    assert "1234567abcdef" in comment
    assert "s0_deterministic" in comment


def test_strict_done_validation_rejects_bare_pytest_closeout(tmp_path: pathlib.Path) -> None:
    # 1) Missing living_memory on strict bound ticket must fail
    missing_path = _write_bound_packet(tmp_path / "missing")
    errs_missing = packet_validate_cell.validate_json_packet(missing_path, "done", strict=True)
    assert any("missing_living_memory" in e for e in errs_missing)

    # 2) Bare "pytest" / "PR #123" placeholder closeout must fail
    bare_lm = {
        "decisions_made": "PR #123",
        "surprises_and_scars": "none",
        "behavioral_verification": "pytest",
        "drift_check": "none",
    }
    bare_path = _write_bound_packet(tmp_path / "bare", living_memory=bare_lm)
    errs_bare = packet_validate_cell.validate_json_packet(bare_path, "done", strict=True)
    assert any("invalid_living_memory" in e and "decisions_made" in e for e in errs_bare)
    assert any("invalid_living_memory" in e and "surprises_and_scars" in e for e in errs_bare)
    assert any("invalid_living_memory" in e and "behavioral_verification" in e for e in errs_bare)
    assert not any("drift_check" in e for e in errs_bare)

    # 3) Direct validate_living_memory check accepts complete structured payload
    good_lm = {
        "decisions_made": "Kept S0 fallback deterministic and honest",
        "surprises_and_scars": "Existing tests omit living_memory in non-strict mode",
        "behavioral_verification": "pytest -q -> passed (unit_verified)",
        "drift_check": "none",
    }
    assert validate_living_memory(good_lm) == []
    good_path = _write_bound_packet(tmp_path / "good", living_memory=good_lm)
    assert packet_validate_cell.validate_json_packet(good_path, "done", strict=True) == []


def test_non_strict_backward_compatibility(tmp_path: pathlib.Path) -> None:
    # Non-strict mode without living_memory stays valid for legacy callers
    legacy_path = _write_bound_packet(tmp_path / "legacy", schema_version="0.9")
    errs_legacy = packet_validate_cell.validate_json_packet(legacy_path, "done", strict=False)
    assert not any("living_memory" in e for e in errs_legacy)

    # Unbound (no_gh_issue=True) ticket under strict mode also stays valid without living_memory
    unbound_path = _write_bound_packet(tmp_path / "unbound", no_gh_issue=True)
    errs_unbound = packet_validate_cell.validate_json_packet(unbound_path, "done", strict=True)
    assert not any("living_memory" in e for e in errs_unbound)


def test_auto_enrich_closeout_offline_honest_gear(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    tmp_path.mkdir(parents=True, exist_ok=True)
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# BU-2 Deliverable\nAdded structured living memory closeout.\n", encoding="utf-8")

    with patch("fractalpus.bus.finish.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = " 4 files changed, 150 insertions(+), 10 deletions(-)\n"
        result = auto_enrich_closeout(
            repo_root=tmp_path,
            deliverable_path=deliv,
            pr_body="Root cause: bare PR/SHA comment lost context on closeout.",
            receipts={"pytest": "4 passed"},
        )

    assert result["gear_used"] == "s0_deterministic"
    assert validate_living_memory(result) == []
    assert "Root cause:" in result["surprises_and_scars"]
    assert "unit_verified" in result["behavioral_verification"]

    md = format_living_memory_markdown(
        living_memory=result,
        pr_url="https://github.com/josh-p-dev/Fractalpus/pull/9999",
        commit_sha="abcdef1234567",
    )
    assert "## Living Memory Update" in md
    assert "s0_deterministic" in md
