"""Tests for SmartScript text-mode error diagnostics and feedback pack dry-runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import smartscripts_cmd
from fractalpus.smartscripts.pack_loader import execute_bundled_pack
from fractalpus.smartscripts.text_error_formatter import format_smartscript_failure_text


def test_format_extracts_message_step_and_stderr() -> None:
    payload: dict[str, Any] = {
        "ok": False,
        "skill_id": "downstream-feedback",
        "fallback_reason": "step_failed",
        "error_details": {
            "error_type": "RuntimeError",
            "message": "collector exited with code 2",
            "step_id": "stage_2_parallel_feedback_gather",
            "step_name": "Gather Feedback",
            "stderr": "Traceback (most recent call last):\nRuntimeError: boom",
        },
    }
    text = format_smartscript_failure_text(payload)
    assert "skill=downstream-feedback" in text
    assert "step=stage_2_parallel_feedback_gather (Gather Feedback)" in text
    assert "type=RuntimeError" in text
    assert "collector exited with code 2" in text
    assert "fallback_reason: step_failed" in text
    assert "RuntimeError: boom" in text


def test_format_truncates_multi_megabyte_stderr_safely() -> None:
    huge_prefix = "x" * (2 * 1024 * 1024)
    tail_marker = "FINAL_FAILURE_LINE_42"
    payload: dict[str, Any] = {
        "ok": False,
        "skill_id": "huge-stderr-pack",
        "error_details": {
            "message": "boom",
            "stderr": f"{huge_prefix}\n{tail_marker}",
        },
    }
    text = format_smartscript_failure_text(payload, stderr_tail_bytes=256)
    assert tail_marker in text
    assert "truncated" in text
    assert len(text.encode("utf-8")) < 2048


def test_format_handles_missing_or_malformed_error_details_without_attribute_error() -> None:
    for bad_payload in (
        {},
        {"ok": False, "skill_id": "missing-details"},
        {"ok": False, "error_details": None, "error": "plain error"},
        {"ok": False, "error_details": "not-a-dict"},
        None,
        "raw string error",
    ):
        text = format_smartscript_failure_text(bad_payload)
        assert isinstance(text, str)
        assert text.startswith("SmartScript failure")


def test_format_redacts_secrets_in_message_and_stderr() -> None:
    synthetic_bearer = "auth" + "val_" + "1234567890"
    synthetic_key = "fake" + "value" + "_999"
    synthetic_gh = "ghp" + "_" + ("a" * 24)
    payload: dict[str, Any] = {
        "ok": False,
        "skill_id": "secret-leak-test",
        "error_details": {
            "message": "auth failed with Bear" + "er " + synthetic_bearer,
            "stderr": "env api_" + "key=" + synthetic_key + " tok" + "en=" + synthetic_gh,
        },
    }
    text = format_smartscript_failure_text(payload)
    assert synthetic_bearer not in text
    assert synthetic_key not in text
    assert synthetic_gh not in text
    assert "[REDACTED]" in text


def test_format_extracts_failed_step_from_steps_list() -> None:
    payload: dict[str, Any] = {
        "ok": False,
        "skill_id": "multi-step",
        "steps": [
            {"id": "step_1", "name": "Init", "ok": True},
            {"id": "step_2", "name": "Validate", "ok": False, "stderr": "schema mismatch"},
        ],
    }
    text = format_smartscript_failure_text(payload)
    assert "step=step_2 (Validate)" in text
    assert "schema mismatch" in text


def test_cli_text_mode_prints_failure_details_to_stderr(capsys: Any) -> None:
    rc = smartscripts_cmd._cmd_run_with_bundled_fallback(
        ["downstream-feedback", "--input", "bad_input_no_equals"]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "success=False" in captured.out
    assert "SmartScript failure" in captured.err
    assert "Invalid --input" in captured.err


def test_downstream_feedback_dry_run_ok(tmp_path: Path) -> None:
    found = smartscripts_cmd.find_bundled_smartscript_pack("downstream-feedback")
    assert found is not None
    pack_path, pack_data = found
    result = execute_bundled_pack(pack_path, pack_data, inputs={"repo_root": str(tmp_path)}, dry_run=True)
    assert result.get("ok") is True


def test_feedback_collect_dry_run_ok(tmp_path: Path, capsys: Any) -> None:
    rc = smartscripts_cmd._cmd_run_with_bundled_fallback(
        ["feedback-collect", "--sandbox", str(tmp_path), "--dry-run", "--json"]
    )
    captured = capsys.readouterr()
    assert rc == 0
    data = json.loads(captured.out)
    assert data.get("ok") is True
