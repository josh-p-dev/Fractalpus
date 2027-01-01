"""Tests for ZS-2 shift-rotation E2E crucible and organ wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation import full_session_handoff_organ as handoff_organ
from fractalpus.crucibles.shift_rotation_e2e_crucible import (
    ORGAN_ID,
    SCHEMA_VERSION,
    run_shift_rotation_e2e_crucible,
    verify_hydrated_handoff_dir,
)


def _write_realistic_transcript(transcript_dir: Path) -> None:
    transcript_dir.mkdir(parents=True, exist_ok=True)
    compact_records: list[dict[str, Any]] = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2027-01-01T01:00:00Z",
            "content": "<USER_REQUEST>Implement the shift rotation E2E crucible with zero silent fallbacks.</USER_REQUEST>",
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2027-01-01T01:00:05Z",
            "tool_calls": [{"name": "run_command"}],
            "content": "Running initial unit test suite for shift rotation verification.",
        },
        {
            "step_index": 3,
            "type": "TOOL_RESULT",
            "source": "TOOL",
            "created_at": "2027-01-01T01:00:10Z",
            "status": "ERROR",
            "content": "Command exited with code 1\nAssertionError: anchor_digest mismatch",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2027-01-01T01:01:00Z",
            "content": "<USER_REQUEST>Verify all 5 mandatory sections and anchor digest equality.</USER_REQUEST>",
            "truncated_fields": ["content"],
        },
    ]
    full_records: list[dict[str, Any]] = [
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2027-01-01T01:01:00Z",
            "content": (
                "<USER_REQUEST>Verify all 5 mandatory sections and anchor digest equality "
                "across successor hydration with zero silent fallback.</USER_REQUEST>"
            ),
        },
    ]
    (transcript_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r) for r in compact_records) + "\n",
        encoding="utf-8",
    )
    (transcript_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r) for r in full_records) + "\n",
        encoding="utf-8",
    )


def test_shift_rotation_e2e_crucible_happy_path(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    _write_realistic_transcript(transcript_dir)

    result = run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=transcript_dir,
        outgoing_cid="zs2-out-happy",
        successor_cid="zs2-succ-happy",
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )

    assert result["ok"] is True
    assert result["zero_fallback_verified"] is True
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["organ_id"] == ORGAN_ID
    assert result["anchor_digest"] != ""
    assert result["errors"] == []
    assert result["outgoing_cid"] == "zs2-out-happy"
    assert result["successor_cid"] == "zs2-succ-happy"

    for stage_name in (
        "handoff_prewarm",
        "s0_harvest_and_synthesis",
        "shift_rotation_artifacts",
        "successor_hydration",
    ):
        assert result["stages"][stage_name]["ok"] is True
        assert stage_name in result["stage_timings_ms"]


def test_crucible_missing_explicit_transcript_dir_fails_loudly(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    missing_dir = tmp_path / "does-not-exist"
    out_dir = tmp_path / "out"

    result = run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=missing_dir,
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )

    assert result["ok"] is False
    assert result["zero_fallback_verified"] is False
    assert len(result["errors"]) > 0
    assert result["stages"]["handoff_prewarm"]["ok"] is False


def test_verify_hydrated_handoff_dir_detects_corrupt_json(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    _write_realistic_transcript(transcript_dir)

    result = run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=transcript_dir,
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )
    assert result["ok"] is True

    (out_dir / "SHIFT_HANDOFF.json").write_text("{corrupt json", encoding="utf-8")
    check = verify_hydrated_handoff_dir(out_dir)
    assert check["ok"] is False
    assert any("SHIFT_HANDOFF.json" in err for err in check["errors"])


def test_verify_hydrated_handoff_dir_detects_tampered_anchor_digest(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    _write_realistic_transcript(transcript_dir)

    result = run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=transcript_dir,
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )
    assert result["ok"] is True
    original_digest = result["anchor_digest"]

    json_path = out_dir / "SHIFT_HANDOFF.json"
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    payload["s0"]["anchor_digest"] = "0" * 64
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    check = verify_hydrated_handoff_dir(out_dir, expected_anchor_digest=original_digest)
    assert check["ok"] is False
    assert any("anchor_digest mismatch" in err for err in check["errors"])


def test_verify_hydrated_handoff_dir_detects_missing_mandatory_section(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "out"
    _write_realistic_transcript(transcript_dir)

    result = run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=transcript_dir,
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )
    assert result["ok"] is True

    md_path = out_dir / "SHIFT_HANDOFF.md"
    md_text = md_path.read_text(encoding="utf-8")
    target_section = handoff_organ._MANDATORY_SECTIONS[-1]
    assert target_section in md_text
    md_path.write_text(md_text.replace(target_section, "## Removed Section"), encoding="utf-8")

    check = verify_hydrated_handoff_dir(out_dir)
    assert check["ok"] is False
    assert target_section in check["missing_sections"]


def test_organ_runtime_wiring_and_cli_run_crucible(tmp_path: Path, capsys: Any) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "out_organ"
    _write_realistic_transcript(transcript_dir)

    assert "run_shift_rotation_e2e_crucible" in handoff_organ.__all__

    res = handoff_organ.run_shift_rotation_e2e_crucible(
        ws_root=ws_root,
        transcript_dir=transcript_dir,
        output_dir=out_dir,
        live_s2=False,
        live_s1=False,
    )
    assert res["ok"] is True
    assert res["zero_fallback_verified"] is True

    cli_out = tmp_path / "out_cli"
    rc = handoff_organ.main(
        [
            "--run-crucible",
            "--transcript-dir",
            str(transcript_dir),
            "--out-dir",
            str(cli_out),
            "--no-live-s2",
            "--no-live-s1",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    cli_payload = json.loads(captured.out.strip())
    assert cli_payload["ok"] is True
    assert cli_payload["zero_fallback_verified"] is True
