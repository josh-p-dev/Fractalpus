"""Behavioral tests for Lane P7-4: Motor Crystallizer & gh-crystallize CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_crystallize_cmd import (
    COMMAND_SPEC,
    cmd_gh_crystallize,
    register_parser,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.motor_crystallizer import (
    SMARTSCRIPT_SCHEMA_VERSION,
    TrajectoryRecorder,
    verify_skill_seal,
)
from scripts import fractalpus_cli
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _sha256_tag(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_valid_trajectory(
    *,
    skill_id: str = "click_save_button",
    task_signature: str = "save_dialog_v1",
    nonce: int = 1,
) -> dict[str, Any]:
    return {
        "skill_id": skill_id,
        "task_signature": task_signature,
        "backend": "win32_sendinput",
        "pre_capture_sha256": _sha256_tag(f"pre-{nonce}"),
        "post_capture_sha256": _sha256_tag(f"post-{nonce}"),
        "pixel_delta": 0.14,
        "hardware_input_events": [
            {"action": "mouse_move", "backend": "win32_sendinput", "x": 640, "y": 360},
            {"action": "mouse_click", "backend": "win32_sendinput", "button": "left", "x": 640, "y": 360},
        ],
        "landmarks": [
            {"label": "toolbar", "roi_norm_milli": [100, 100, 200, 150]},
            {"label": "save_btn", "roi_norm_milli": [620, 340, 660, 380]},
        ],
    }


def _parse_cli_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    register_parser(sub)
    return parser.parse_args(["gh-crystallize", *argv])


def test_command_spec_registered() -> None:
    assert COMMAND_SPEC.name == "gh-crystallize"
    assert COMMAND_SPEC.handler is cmd_gh_crystallize


def test_live_cli_entrypoint_discovers_and_runs_gh_crystallize(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = discover_commands()
    assert "gh-crystallize" in registry
    assert registry["gh-crystallize"].handler is cmd_gh_crystallize

    wal = tmp_path / ".ops" / "trajectory_wal.jsonl"
    out_dir = tmp_path / ".ops" / "smartscripts"
    recorder = TrajectoryRecorder(wal)
    recorder.record(_make_valid_trajectory(nonce=10))
    recorder.record(_make_valid_trajectory(nonce=11))

    rc = fractalpus_cli.main(
        ["gh-crystallize", "--wal", str(wal), "--out-dir", str(out_dir), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["graduated_count"] == 1
    assert payload["vision_model"] == MODEL_SLUG_JEV_1_16_0

    skill_path = Path(payload["skill_paths"][0])
    assert skill_path.is_file()
    skill = json.loads(skill_path.read_text(encoding="utf-8"))
    assert verify_skill_seal(skill) is True

    verify_rc = fractalpus_cli.main(
        ["gh-crystallize", "--verify-seal", str(skill_path), "--json"]
    )
    assert verify_rc == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True


def test_cli_graduates_sealed_smartscript_v2_and_verifies_seal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wal = tmp_path / ".ops" / "trajectory_wal.jsonl"
    out_dir = tmp_path / ".ops" / "smartscripts"
    recorder = TrajectoryRecorder(wal)
    recorder.record(_make_valid_trajectory(nonce=1))
    recorder.record(_make_valid_trajectory(nonce=2))

    args = _parse_cli_args(["--wal", str(wal), "--out-dir", str(out_dir), "--json"])
    rc = cmd_gh_crystallize(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["graduated_count"] == 1
    assert payload["vision_model"] == MODEL_SLUG_JEV_1_16_0

    skill_path = Path(payload["skill_paths"][0])
    assert skill_path.is_file()
    skill = json.loads(skill_path.read_text(encoding="utf-8"))
    assert skill["schema_version"] == SMARTSCRIPT_SCHEMA_VERSION
    assert skill["vision_model"] == MODEL_SLUG_JEV_1_16_0
    assert skill["source_trajectory_count"] == 2
    assert skill["deopt_policy"]["on_landmark_miss"] == "deopt_to_vision_loop"
    assert skill["deopt_policy"]["vision_model"] == MODEL_SLUG_JEV_1_16_0
    assert skill["purity_receipt"]["canon_law_1_verified"] is True
    assert skill["purity_receipt"]["verified_trajectory_count"] == 2
    assert verify_skill_seal(skill) is True

    # Verify --verify-seal passes on valid file
    verify_args = _parse_cli_args(["--verify-seal", str(skill_path), "--json"])
    assert cmd_gh_crystallize(verify_args) == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True

    # Tamper with content_sha256 -> seal check must fail
    tampered = dict(skill)
    tampered["content_sha256"] = "0" * 64
    assert verify_skill_seal(tampered) is False
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    tamper_args = _parse_cli_args(["--verify-seal", str(tampered_path), "--json"])
    assert cmd_gh_crystallize(tamper_args) != 0


def test_below_min_occurrences_does_not_graduate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wal = tmp_path / "wal.jsonl"
    out_dir = tmp_path / "out"
    TrajectoryRecorder(wal).record(_make_valid_trajectory(nonce=1))

    args = _parse_cli_args(["--wal", str(wal), "--out-dir", str(out_dir), "--min-occurrences", "2", "--json"])
    rc = cmd_gh_crystallize(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["graduated_count"] == 0
    assert len(payload["skipped_signatures"]) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("command", "blender --background scene.blend"),
        ("driver", "import bpy"),
        ("command", "fluidsynth -ni soundfont.sf2"),
        ("command", "reaper -renderproject song.rpp"),
        ("method", "Runtime.evaluate"),
        ("win_msg", "WM_SETTEXT"),
        ("driver", "osc_bypass"),
        ("backend", "mock"),
    ],
)
def test_banned_shortcuts_rejected_at_record_and_crystallize_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: str,
) -> None:
    bad_entry = _make_valid_trajectory(nonce=99)
    bad_entry[field] = value
    if field == "backend":
        bad_entry["hardware_input_events"][0]["backend"] = value

    # 1) Rejected fail-closed at record time
    wal_rec = tmp_path / "rec.jsonl"
    with pytest.raises(InputPurityViolation) as exc_info:
        TrajectoryRecorder(wal_rec).record(bad_entry)
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE
    assert not wal_rec.exists()

    # 2) Rejected fail-closed at crystallize CLI time even if injected directly into WAL
    wal_tampered = tmp_path / "tampered.jsonl"
    wal_tampered.write_text(json.dumps(bad_entry) + "\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    args = _parse_cli_args(["--wal", str(wal_tampered), "--out-dir", str(out_dir), "--json"])
    rc = cmd_gh_crystallize(args)
    assert rc == INPUT_PURITY_EXIT_CODE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == INPUT_PURITY_EXIT_CODE
    assert not out_dir.exists()
