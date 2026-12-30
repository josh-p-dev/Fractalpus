"""Behavioral tests for Containerized Browser-to-Blender XTest Runner (#5057)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.commands import gh_container_blender_cmd
from fractalpus.ghost_hands.crucibles.container_browser_blender_runner import (
    interpolate_pointer_trajectory,
    plan_container_browser_blender_run,
    run_container_browser_blender_harness,
    validate_blender_output_dir,
    validate_browser_blender_actions,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.docker_seat_runtime import compute_dynamic_seat_capacity
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.purity_auditor import audit_capture_bundle


def test_plan_generates_continuous_xtest_trajectories_and_isolated_display(tmp_path: Path) -> None:
    out_dir = tmp_path / "blender_out"
    plan = plan_container_browser_blender_run(output_dir=out_dir, display=99, frames=8)
    assert plan["display"] == 99
    assert plan["backend"] == "x11_xtest"
    assert plan["desktop1_isolated"] is True
    assert len(plan["actions"]) >= 3
    for act in plan["actions"]:
        assert act["backend"] == "x11_xtest"
        assert len(act["trajectory"]) >= 2

    with pytest.raises(ValueError, match="display"):
        plan_container_browser_blender_run(output_dir=out_dir, display=1, frames=8)


@pytest.mark.parametrize(
    "banned_payload",
    [
        "import bpy",
        "blender --background scene.blend",
        "blender -b scene.blend",
        "blender --python build.py",
        "urllib.request.urlopen('http://example.com')",
        "curl http://example.com",
        "wget http://example.com",
        "requests.get('http://example.com')",
        "Runtime.evaluate('document.title')",
        "--headless",
        "--remote-debugging-port=9222",
        "WM_SETTEXT",
        "fluidsynth song.mid",
        "reaper -renderproject foo.rpp",
    ],
)
def test_canon_law_1_hard_bans_rejected_before_execution(banned_payload: str) -> None:
    bad_actions = [
        {
            "id": "bad",
            "kind": "mouse_move",
            "backend": "x11_xtest",
            "command": banned_payload,
            "trajectory": interpolate_pointer_trajectory((10, 10), (100, 100), steps=4),
        }
    ]
    with pytest.raises(InputPurityViolationError):
        validate_browser_blender_actions(bad_actions)


def test_privacy_rail_accepts_outside_git_and_ignored_captures_rejects_tracked_and_traversal(
    tmp_path: Path,
) -> None:
    # Outside any git repo (pytest tmp_path) -> allowed
    outside = tmp_path / "safe_captures"
    assert validate_blender_output_dir(outside) == outside.resolve(strict=False)

    # Repo-tracked path -> rejected
    repo_root = Path(__file__).resolve().parents[1]
    tracked = repo_root / "fractalpus" / "ghost_hands"
    with pytest.raises(PrivatePathViolationError):
        validate_blender_output_dir(tracked, repo_root=repo_root)

    # Traversal -> rejected
    with pytest.raises(PrivatePathViolationError):
        validate_blender_output_dir(str(tmp_path / ".." / "escape"))

    # Git-ignored .ops/captures/... -> allowed
    ignored_cap = repo_root / ".ops" / "captures" / "p24_2_unit_check"
    assert validate_blender_output_dir(ignored_cap, repo_root=repo_root) == ignored_cap.resolve(strict=False)


def test_unit_run_produces_real_pngs_and_passes_strict_purity_audit(tmp_path: Path) -> None:
    out_dir = tmp_path / "unit_run"
    result = run_container_browser_blender_harness(
        output_dir=out_dir,
        display=99,
        frames=6,
        live=False,
    )
    assert result["verification_level"] == "unit_verified"
    assert result["audit_ok"] is True
    assert result["chain_verified"] is True

    frames_dir = out_dir / "blender_frames"
    pngs = sorted(frames_dir.glob("frame_*.png"))
    assert len(pngs) == 6
    assert (frames_dir / "pre_action.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert (frames_dir / "post_action.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert (frames_dir / "pre_action.png").read_bytes() != (frames_dir / "post_action.png").read_bytes()

    receipt_path = Path(result["receipt_path"])
    report = audit_capture_bundle(receipt_path, strict=True)
    assert report.ok is True
    assert report.chain_verified is True
    assert report.shortcut_bypass_detected is False


def test_headroom_capacity_scales_dynamically_with_ram_and_cpu() -> None:
    small = compute_dynamic_seat_capacity(mem_available_bytes=2 * 1024**3, cpu_count=2)
    large = compute_dynamic_seat_capacity(mem_available_bytes=64 * 1024**3, cpu_count=32)
    assert large["recommended_seats"] > small["recommended_seats"]


def test_cli_plan_run_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "cli_out"

    rc_plan = gh_container_blender_cmd.main(
        ["--plan", "--output-dir", str(out_dir), "--display", "99", "--frames", "4", "--json"]
    )
    assert rc_plan == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert plan_data["display"] == 99

    rc_run = gh_container_blender_cmd.main(
        ["--run", "--output-dir", str(out_dir), "--display", "99", "--frames", "4", "--json"]
    )
    assert rc_run == 0
    run_data = json.loads(capsys.readouterr().out)
    assert run_data["verification_level"] == "unit_verified"
    assert run_data["audit_ok"] is True

    # Invalid display -> exit 2
    assert gh_container_blender_cmd.main(["--plan", "--output-dir", str(out_dir), "--display", "1"]) == 2

    # Privacy rail violation -> exit 2
    repo_root = Path(__file__).resolve().parents[1]
    assert gh_container_blender_cmd.main(["--plan", "--output-dir", str(repo_root / "fractalpus")]) == 2

    # Canon Law 1 violation -> exit 3
    def _boom(**kwargs: object) -> dict[str, object]:
        raise InputPurityViolationError("banned bpy shortcut")

    monkeypatch.setattr(gh_container_blender_cmd, "plan_container_browser_blender_run", _boom)
    assert gh_container_blender_cmd.main(["--plan", "--output-dir", str(out_dir), "--json"]) == INPUT_PURITY_EXIT_CODE
