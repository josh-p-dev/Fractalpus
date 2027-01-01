"""Behavioral tests for Ghost Studio Arena Canon Law 1 scoring and league ledger."""

from __future__ import annotations

from pathlib import Path

import pytest

from benchmarks.ouroboros_3arena.ghost_studio_arena import (
    ARENA_ID,
    score_ghost_studio_run,
    validate_canon_law_1_receipt,
)
from fractalpus.epistemic.p3_trial_harness import (
    ALLOWED_LEAGUE_ARENAS,
    DEFAULT_LEAGUE_LEDGER_RELPATH,
    aggregate_cross_arena_ledger,
    append_league_ledger_entry,
    read_league_ledger,
)


def _write_fake_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    return path


def _valid_receipt(screenshot: Path) -> dict[str, object]:
    return {
        "provenance": "live_execution",
        "screenshot_path": str(screenshot),
        "hardware_input_log": [
            {"action": "mouse_move", "x": 120, "y": 240},
            {"action": "click", "x": 120, "y": 240, "button": "left"},
            {"action": "key_press", "key": "Enter"},
        ],
        "checks": {
            "render_visible": True,
            "contrast_ok": True,
            "control_responsive": True,
        },
        "commands": ["open preview window", "capture framebuffer"],
    }


@pytest.mark.parametrize(
    "shortcut_cmd",
    [
        "python -c 'import bpy; bpy.ops.render.render()'",
        "blender --background scene.blend --render-frame 1",
        "fluidsynth -ni font.sf2 song.mid -F out.wav",
        "reaper -renderproject session.rpp",
        "cdp.send('Runtime.evaluate', {'expression': 'document.body'})",
        "WM_SETTEXT hwnd 'bypassed'",
    ],
)
def test_headless_cli_shortcuts_disqualified(tmp_path: Path, shortcut_cmd: str) -> None:
    screenshot = _write_fake_png(tmp_path / "shot.png")
    ledger = tmp_path / "league_ledger.jsonl"
    receipt = _valid_receipt(screenshot)
    receipt["commands"] = [shortcut_cmd]

    validation = validate_canon_law_1_receipt(receipt)
    assert validation["ok"] is False
    assert validation["disqualified"] is True
    assert validation["reason"] == "canon_law_1_violation"
    assert validation["violations"]

    scored = score_ghost_studio_run(
        receipt,
        base_score=0.95,
        ledger_path=ledger,
        commit_sha="abc1234",
    )
    assert scored["arena_id"] == ARENA_ID
    assert scored["disqualified"] is True
    assert scored["reason"] == "canon_law_1_violation"
    assert scored["score"] == 0.0

    rows = read_league_ledger(ledger)
    assert len(rows) == 1
    assert rows[0]["arena"] == "Ghost-Studio"
    assert rows[0]["disqualified"] is True
    assert rows[0]["score"] == 0.0
    assert rows[0]["reason"] == "canon_law_1_violation"
    assert rows[0]["commit_sha"] == "abc1234"


def test_valid_hardware_input_and_pixel_run_scores_and_records(tmp_path: Path) -> None:
    screenshot = _write_fake_png(tmp_path / "verified.png")
    ledger = tmp_path / "league_ledger.jsonl"
    receipt = _valid_receipt(screenshot)

    validation = validate_canon_law_1_receipt(receipt)
    assert validation["ok"] is True
    assert validation["disqualified"] is False
    assert validation["reason"] is None
    assert validation["hardware_input_count"] == 3
    assert validation["visual_artifact_count"] == 1

    scored = score_ghost_studio_run(
        receipt,
        base_score=0.88,
        ledger_path=ledger,
        commit_sha="deadbeef",
    )
    assert scored["arena_id"] == ARENA_ID
    assert scored["disqualified"] is False
    assert scored["reason"] is None
    assert scored["score"] == pytest.approx(0.88)

    rows = read_league_ledger(ledger)
    assert len(rows) == 1
    assert rows[0]["arena"] == "Ghost-Studio"
    assert rows[0]["arena_input"] == ARENA_ID
    assert rows[0]["disqualified"] is False
    assert rows[0]["score"] == pytest.approx(0.88)
    assert rows[0]["commit_sha"] == "deadbeef"
    assert rows[0]["provenance"] == "live_execution"


def test_forged_nonexistent_artifact_path_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.png"
    ledger = tmp_path / "league_ledger.jsonl"
    receipt = _valid_receipt(missing)

    scored = score_ghost_studio_run(
        receipt,
        base_score=1.0,
        ledger_path=ledger,
        commit_sha="1234567",
    )
    assert scored["disqualified"] is True
    assert scored["reason"] == "missing_visual_artifact"
    assert scored["score"] == 0.0
    assert str(missing) in scored["validation"]["missing_paths"]

    rows = read_league_ledger(ledger)
    assert len(rows) == 1
    assert rows[0]["score"] == 0.0
    assert rows[0]["disqualified"] is True


def test_missing_visual_artifact_and_missing_hardware_input_fail_closed(
    tmp_path: Path,
) -> None:
    no_visual = {
        "hardware_input_log": [{"action": "click", "x": 10, "y": 20}],
    }
    res_visual = score_ghost_studio_run(no_visual, base_score=0.9)
    assert res_visual["disqualified"] is True
    assert res_visual["reason"] == "missing_visual_artifact"
    assert res_visual["score"] == 0.0

    screenshot = _write_fake_png(tmp_path / "ok.png")
    no_input = {
        "screenshot_path": str(screenshot),
        "hardware_input_log": [],
    }
    res_input = score_ghost_studio_run(no_input, base_score=0.9)
    assert res_input["disqualified"] is True
    assert res_input["reason"] == "missing_hardware_input_log"
    assert res_input["score"] == 0.0


def test_cross_arena_ledger_aggregation_and_validation(tmp_path: Path) -> None:
    assert DEFAULT_LEAGUE_LEDGER_RELPATH == Path(".ops/benchmarks/league_ledger.jsonl")
    assert ALLOWED_LEAGUE_ARENAS == frozenset({"OSS", "Hidden-Physics", "Ghost-Studio"})

    ledger = tmp_path / "league_ledger.jsonl"
    results = [
        {"arena": "oss_arena", "score": 0.91, "provenance": "live_execution"},
        {"arena": "hidden_physics", "score": 0.77, "provenance": "live_execution"},
        {"arena": "ghost_studio_ui", "score": 0.85, "provenance": "live_execution"},
    ]
    appended = aggregate_cross_arena_ledger(
        ledger,
        results,
        commit_sha="cafebabe",
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    assert len(appended) == 3

    rows = read_league_ledger(ledger)
    assert [row["arena"] for row in rows] == ["OSS", "Hidden-Physics", "Ghost-Studio"]
    assert [row["arena_input"] for row in rows] == [
        "oss_arena",
        "hidden_physics",
        "ghost_studio_ui",
    ]
    assert all(row["commit_sha"] == "cafebabe" for row in rows)
    assert all(row["timestamp_utc"] == "2027-01-01T00:00:00Z" for row in rows)

    with pytest.raises(ValueError, match="disqualified entry must have score 0.0"):
        append_league_ledger_entry(
            ledger,
            arena="Ghost-Studio",
            score=0.5,
            commit_sha="cafebabe",
            disqualified=True,
            reason="canon_law_1_violation",
        )

    with pytest.raises(ValueError, match="Unknown arena"):
        append_league_ledger_entry(
            ledger,
            arena="nonexistent_arena",
            score=0.5,
            commit_sha="cafebabe",
        )
