"""Behavioral tests for YY-1 (#7708): True Lossless 3-Gear Handoff Engine."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation.full_session_handoff_organ import (
    _S2_MAP_REDUCE_CHAR_THRESHOLD,
    _build_s1_state_payload,
    harvest_session_s0,
    synthesize_lossless_shift_handoff,
)
from fractalpus.consolidation.handoff_ground_truth import (
    SCHEMA_VERSION as GROUND_TRUTH_SCHEMA,
)
from fractalpus.consolidation.handoff_ground_truth import collect_handoff_ground_truth
from fractalpus.consolidation.lossless_handoff_compressor import DEFAULT_MAX_BYTES
from fractalpus.epistemic.handoff_fidelity_verifier import HandoffFidelityVerifier


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_lossless_compressor_default_max_bytes_is_32768() -> None:
    assert DEFAULT_MAX_BYTES == 32768


def test_harvest_captures_user_explicit_user_bus_messages_and_tools(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>First explicit directive</USER_REQUEST>",
                "created_at": "2026-12-31T00:00:01Z",
            },
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER",
                "content": "<USER_REQUEST>Second USER source directive</USER_REQUEST>",
                "created_at": "2026-12-31T00:00:02Z",
            },
            {
                "step_index": 3,
                "type": "MESSAGE",
                "source": "BUS",
                "content": "[Message] child 11111111-2222-3333-4444-555555555555 completed",
                "created_at": "2026-12-31T00:00:03Z",
            },
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [
                    {"name": "edit_file"},
                    {"name": "run_command"},
                ],
                "content": "Applied edit and ran tests.",
                "created_at": "2026-12-31T00:00:04Z",
            },
        ],
    )

    s0 = harvest_session_s0("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", transcript_dir=logs_dir)
    turn_texts = [t["text"] for t in s0["verbatim_user_turns"]]
    assert "First explicit directive" in turn_texts
    assert "Second USER source directive" in turn_texts
    assert len(s0["bus_messages"]) >= 1
    assert any("11111111-2222-3333-4444-555555555555" in m["text"] for m in s0["bus_messages"])
    assert len(s0["tool_edits"]) >= 1
    assert any(e["tool"] == "edit_file" for e in s0["tool_edits"])
    assert len(s0["tool_commands"]) >= 1
    assert any(c["tool"] == "run_command" for c in s0["tool_commands"])


def test_collect_handoff_ground_truth_filters_retired_and_reads_ops(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True)

    (shifts / "active_card.json").write_text(
        json.dumps({"conversation_id": "active-cid-1", "slot": "l2-a", "status": "active"}),
        encoding="utf-8",
    )
    (shifts / "retired_card.json").write_text(
        json.dumps({"conversation_id": "retired-cid-2", "slot": "l2-b", "status": "retired"}),
        encoding="utf-8",
    )
    (ops / "bus_directory.json").write_text(
        json.dumps({"entries": [{"cid": "active-cid-1"}]}),
        encoding="utf-8",
    )
    (ops / "MISSION.json").write_text(
        json.dumps({"status": "active", "scope_repo": "repo", "superseded_by": None}),
        encoding="utf-8",
    )
    current_content = "# Current State\n" + ("Line detail\n" * 50)
    (ops / "CURRENT.md").write_text(current_content, encoding="utf-8")

    gt = collect_handoff_ground_truth(repo, shifts_dir=shifts, ops_dir=ops)
    assert gt["schema_version"] == GROUND_TRUTH_SCHEMA
    assert gt["active_shift_cids"] == ["active-cid-1"]
    assert gt["bus_directory"]["data"]["entries"][0]["cid"] == "active-cid-1"
    assert gt["mission"]["data"]["status"] == "active"
    assert gt["current_md"]["content"] == current_content
    assert gt["current_md"]["length_chars"] == len(current_content)
    assert "head_sha" in gt["git"]
    assert "worktrees" in gt["git"]


def test_synthesize_writes_shift_handoff_index_sidecar(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    logs_dir.mkdir(parents=True)
    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {
                "step_index": 10,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>Keep index sidecar</USER_REQUEST>",
                "created_at": "2026-12-31T01:00:00Z",
            }
        ],
    )

    result = synthesize_lossless_shift_handoff(
        "cid-index-test",
        out_dir,
        transcript_dir=logs_dir,
        live_s2=False,
        live_s1=False,
    )
    index_path = Path(result["handoff_index_path"])
    assert index_path.name == "SHIFT_HANDOFF_INDEX.json"
    assert index_path.is_file()
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    assert index_data["outgoing_cid"] == "cid-index-test"
    assert index_data["total_steps"] == 1
    assert index_data["step_index_map"][0]["step_index"] == 10


def test_s2_map_reduce_triggers_above_450k_chars(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    logs_dir.mkdir(parents=True)
    big_text = "directive_payload " * ((_S2_MAP_REDUCE_CHAR_THRESHOLD // 16) + 2000)
    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": f"<USER_REQUEST>{big_text}</USER_REQUEST>",
                "created_at": "2026-12-31T02:00:00Z",
            }
        ],
    )

    calls: list[str] = []

    def fake_openrouter(*, prompt: str, messages: Any, model: str, provider: Any) -> str:
        calls.append(prompt[:40])
        return json.dumps(
            {
                "executive_summary": "Merged handoff summary",
                "behavioral_post_mortem": [
                    {
                        "failure_mode": "none",
                        "evidence": "ok",
                        "turn_1_upgrade": "continue",
                    }
                ],
                "architectural_decisions": [],
                "rejected_dead_ends": [],
                "live_state_and_checklist": ["Verify PR"],
            }
        )

    result = synthesize_lossless_shift_handoff(
        "cid-map-reduce",
        out_dir,
        transcript_dir=logs_dir,
        live_s2=True,
        live_s1=False,
        openrouter_fn=fake_openrouter,
    )
    assert result["receipt"]["s2_status"] == "ok_map_reduce"
    assert any(c.startswith("MAP STAGE") for c in calls)
    assert any(c.startswith("REDUCE STAGE") for c in calls)


def test_empirical_fidelity_verifier_and_s1_payload_not_hardcoded() -> None:
    s0 = {
        "outgoing_cid": "cid-emp",
        "verbatim_user_turns": [{"step_index": 1, "text": "Must stay verbatim"}],
        "active_child_cids": ["child-uuid-999"],
        "tool_errors": [],
        "hook_denials": [],
        "escaped_detections": [],
    }
    s2 = {
        "executive_summary": "Summary",
        "behavioral_post_mortem": [],
        "architectural_decisions": [],
        "rejected_dead_ends": [],
        "live_state_and_checklist": [],
    }

    verifier = HandoffFidelityVerifier()
    fail_report = verifier.verify(
        s0=s0,
        handoff_markdown="No directives here",
        expected_child_cids=["child-uuid-999"],
        expected_prs=["#7708"],
    )
    assert fail_report.passed is False
    assert fail_report.missing_verbatim_steps == [1]
    assert fail_report.missing_child_cids == ["child-uuid-999"]
    assert fail_report.missing_prs == ["#7708"]

    pass_md = "Must stay verbatim\nActive child: child-uuid-999\nPR #7708 open"
    pass_report = verifier.verify(
        s0=s0,
        handoff_markdown=pass_md,
        expected_child_cids=["child-uuid-999"],
        expected_prs=["#7708"],
    )
    assert pass_report.passed is True

    # Verify _build_s1_state_payload reports empirical truth (no hardcoded True lie)
    payload_missing = _build_s1_state_payload(s0, s2, handoff_markdown="missing text")
    assert payload_missing["verbatim_directives_embedded_in_section_1"] is False

    payload_present = _build_s1_state_payload(s0, s2, handoff_markdown=pass_md)
    assert payload_present["verbatim_directives_embedded_in_section_1"] is True
