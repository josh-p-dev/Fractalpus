"""Behavioral and adversarial tests for Discussion #9117 telemetry schema normalizer (GK-1 #9123)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.feedback.deep_synthesizer import synthesize_deep_feedback
from fractalpus.feedback.telemetry_schema_normalizer import (
    classify_friction_category,
    classify_rsi_event_type,
    count_valid_shift_handoffs,
    normalize_friction_candidate,
    normalize_rotation_journal_entry,
    normalize_rsi_event,
    normalize_tool_telemetry_row,
    normalize_tool_telemetry_status,
)
from fractalpus.immune.friction_harvester import harvest_verified_friction


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def test_classify_friction_category_eliminates_unknown_deterministically() -> None:
    cases = [
        ({"category": "unknown", "reason": "PreInvocation L1-EXEC guard denied"}, "hook_guard_denial"),
        ({"category": "unknown", "error": "sqlite database is locked"}, "lock_contention"),
        ({"category": "", "message": "canary probe timed out after 30s"}, "timeout_stall"),
        ({"category": None, "symptom": "PowerShell 5.1 quoting && failure"}, "shell_quoting_encoding"),
        ({"category": "unknown", "summary": "git worktree dirty branch"}, "worktree_git_hygiene"),
        ({"category": "N/A", "detail": "DONE.json gh_issue_updated drift"}, "board_done_sync"),
        ({"category": "unknown", "error": "pytest AssertionError exit_code=1"}, "test_ci_failure"),
        ({"category": "unknown", "error": "ModuleNotFoundError: no module"}, "import_dependency_error"),
        ({"category": "unknown", "error": "HTTP 429 rate limit retry-after"}, "network_api_error"),
        ({"category": "unknown", "error": "FileNotFoundError ENOENT"}, "filesystem_io_error"),
        ({"category": "unknown", "tool_name": "run_command"}, "tool_execution_friction"),
        ({"category": "unknown"}, "runtime_unclassified_friction"),
        ({"category": "Custom-Category"}, "custom_category"),
    ]
    for row, expected in cases:
        cat = classify_friction_category(row)
        assert cat == expected
        assert cat != "unknown"
        assert normalize_friction_candidate(row)["category"] == expected


def test_normalize_tool_telemetry_status_maps_unknown_to_ok_error_denied() -> None:
    assert normalize_tool_telemetry_status({"status": "unknown", "denied": True}) == "denied"
    assert normalize_tool_telemetry_status({"status": "unknown", "reason": "guard_denied L1-EXEC"}) == "denied"
    assert normalize_tool_telemetry_status({"status": "unknown", "exit_code": 1}) == "error"
    assert normalize_tool_telemetry_status({"status": "unknown", "ok": False}) == "error"
    assert normalize_tool_telemetry_status({"status": "unknown", "error": "Traceback: boom"}) == "error"
    assert normalize_tool_telemetry_status({"status": "unknown", "exit_code": 0, "tool_name": "read_file"}) == "ok"
    assert normalize_tool_telemetry_status({"status": "unknown", "tool_name": "edit_file"}) == "ok"
    assert normalize_tool_telemetry_status({"status": "blocked"}) == "denied"
    assert normalize_tool_telemetry_status({"status": "failed"}) == "error"
    assert normalize_tool_telemetry_status({"status": "success"}) == "ok"

    normalized = normalize_tool_telemetry_row({"status": "unknown", "exit_code": 2})
    assert normalized["status"] in {"ok", "error", "denied"}
    assert normalized["status"] == "error"


def test_classify_rsi_event_type_eliminates_unknown() -> None:
    cases = [
        ({"type": "unknown", "scar_id": "scar-123"}, "scar_recorded"),
        ({"type": "unknown", "action": "harvest_friction_candidates"}, "friction_harvested"),
        ({"type": "", "reason": "preinvocation guard blocked"}, "guard_denial"),
        ({"type": "unknown", "proposal_id": "prop-9", "verdict": "pass"}, "proposal_evaluated"),
        ({"type": "unknown", "pr_number": 9123, "status": "in-review"}, "pr_lifecycle"),
        ({"type": "unknown", "reason": "shift compaction handoff"}, "shift_rotation"),
        ({"type": "unknown", "organ": "watchdog", "status": "degraded"}, "organ_health_transition"),
        ({"type": "unknown", "summary": "telemetry ledger snapshot"}, "telemetry_snapshot"),
        ({"type": "unknown"}, "rsi_general_event"),
        ({"type": "custom_event"}, "custom_event"),
    ]
    for row, expected in cases:
        etype = classify_rsi_event_type(row)
        assert etype == expected
        assert etype != "unknown"
        assert normalize_rsi_event(row)["type"] == expected


def test_normalize_rotation_journal_entry_flags_empty_and_counts_valid_handoffs() -> None:
    empty_norm = normalize_rotation_journal_entry({}, default_timestamp_utc="2027-01-01T00:00:00+00:00")
    assert set(empty_norm.keys()) >= {
        "from_cid",
        "to_cid",
        "level",
        "slot",
        "reason",
        "timestamp_utc",
        "is_empty_placeholder",
        "is_valid_handoff",
    }
    assert empty_norm["is_empty_placeholder"] is True
    assert empty_norm["is_valid_handoff"] is False
    assert empty_norm["reason"] == "empty_rotation_record"
    assert empty_norm["timestamp_utc"] == "2027-01-01T00:00:00+00:00"

    valid_row = {
        "from_cid": "cid-shift-1",
        "to_cid": "cid-shift-2",
        "level": "L2",
        "slot": "gk-1",
        "reason": "compaction_budget_reached",
        "timestamp_utc": "2027-01-01T12:00:00+00:00",
    }
    valid_norm = normalize_rotation_journal_entry(valid_row)
    assert valid_norm["is_empty_placeholder"] is False
    assert valid_norm["is_valid_handoff"] is True
    assert valid_norm["from_cid"] == "cid-shift-1"
    assert valid_norm["to_cid"] == "cid-shift-2"

    self_handoff = {"from_cid": "cid-same", "to_cid": "cid-same", "level": "L1"}
    partial_row = {"from_cid": "cid-only-from", "level": "L1"}

    rows = [{}, valid_row, self_handoff, partial_row, {**valid_row, "to_cid": "cid-shift-3"}]
    assert count_valid_shift_handoffs(rows) == 2


def test_deep_synthesizer_wires_normalizers_and_shift_handoffs_count(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_jsonl(
        ops / "runtime" / "friction_candidates.jsonl",
        [
            {"category": "unknown", "reason": "sqlite database is locked"},
            {"category": "unknown", "reason": "PreInvocation guard denied"},
            {"category": "unknown"},
        ],
    )
    _write_jsonl(
        ops / "post_tool_use_telemetry.jsonl",
        [
            {"status": "unknown", "tool_name": "read_file", "exit_code": 0},
            {"status": "unknown", "tool_name": "run_command", "exit_code": 1},
            {"status": "unknown", "tool_name": "edit_file", "denied": True},
        ],
    )
    _write_jsonl(
        ops / "rsi" / "events.jsonl",
        [
            {"type": "unknown", "scar_id": "scar-1"},
            {"type": "unknown", "pr_number": 9123},
        ],
    )
    _write_jsonl(
        ops / "bus_inbox" / "_rotation_journal.jsonl",
        [
            {},
            {},
            {
                "from_cid": "cid-a",
                "to_cid": "cid-b",
                "level": "L1",
                "slot": "cos-2d",
                "reason": "shift_rotation",
                "timestamp_utc": "2027-01-01T10:00:00+00:00",
            },
        ],
    )

    result = synthesize_deep_feedback(tmp_path)
    assert result["shift_handoffs_count"] == 1

    norm = result["telemetry_normalization"]
    assert "unknown" not in norm["friction_categories"]
    assert norm["friction_categories"]["lock_contention"] == 1
    assert norm["friction_categories"]["hook_guard_denial"] == 1
    assert norm["friction_categories"]["runtime_unclassified_friction"] == 1

    assert norm["tool_status_counts"] == {"ok": 1, "error": 1, "denied": 1}
    assert "unknown" not in norm["rsi_event_types"]
    assert norm["rsi_event_types"]["scar_recorded"] == 1
    assert norm["rsi_event_types"]["pr_lifecycle"] == 1
    assert norm["rotation_journal"] == {
        "total_records": 3,
        "valid_handoffs": 1,
        "empty_placeholders": 2,
    }


def test_friction_harvester_normalizes_unknown_friction_candidates(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_jsonl(
        ops / "runtime" / "friction_candidates.jsonl",
        [
            {
                "candidate_id": "fc-1",
                "category": "unknown",
                "title": "Database lock contention on sqlite store",
                "symptom": "sqlite database is locked during parallel write",
                "file_scope": ["fractalpus/feedback/deep_synthesizer.py"],
                "severity": "high",
            },
            {
                "candidate_id": "fc-2",
                "category": "unknown",
                "title": "Opaque runtime hiccup",
                "symptom": "opaque hiccup without keywords",
                "file_scope": ["fractalpus/feedback/deep_synthesizer.py"],
                "severity": "medium",
            },
        ],
    )

    harvested = harvest_verified_friction(tmp_path, ops_dir=ops)
    by_id = {item.friction_id: item for item in harvested.active_frictions}
    assert set(by_id.keys()) >= {"fc-1", "fc-2"}

    assert by_id["fc-1"].raw_context["category"] == "lock_contention"
    assert "lock_contention" in by_id["fc-1"].tags

    assert by_id["fc-2"].raw_context["category"] == "runtime_unclassified_friction"
    assert by_id["fc-2"].raw_context["category"] != "unknown"
    assert "runtime_unclassified_friction" in by_id["fc-2"].tags
