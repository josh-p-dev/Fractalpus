"""Behavioral tests for Issue #4957: 3-pane studio hardware proof & CLI."""

from __future__ import annotations

import copy
import json
import shutil
import struct
import uuid
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_studio_3pane_cmd import COMMAND_SPEC, main
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    STUDIO_PANES,
    probe_studio_3pane_host,
    run_studio_3pane_hardware_proof,
    validate_studio_output_path,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

REPO_ROOT = Path(__file__).resolve().parents[1]
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _make_capture_dir() -> Path:
    capture_dir = REPO_ROOT / ".ops" / "captures" / f"test_studio_3pane_{uuid.uuid4().hex}"
    capture_dir.mkdir(parents=True, exist_ok=True)
    return capture_dir


def _read_png_ihdr_dimensions(png_bytes: bytes) -> tuple[int, int]:
    assert png_bytes.startswith(PNG_MAGIC), "Not a valid PNG signature"
    assert png_bytes[12:16] == b"IHDR", "First PNG chunk must be IHDR"
    width, height = struct.unpack(">II", png_bytes[16:24])
    return width, height


def test_studio_panes_contract() -> None:
    assert STUDIO_PANES == ("browser_cc0", "blender_3d", "daw_audio")


def test_concurrent_3pane_orchestration_and_fabric_convergence() -> None:
    capture_dir = _make_capture_dir()
    fabric = SharedWorldStateFabric(prefer_native=False)
    try:
        result = run_studio_3pane_hardware_proof(
            base_display=2,
            capture_dir=capture_dir,
            fabric=fabric,
            repo_root=REPO_ROOT,
        )

        assert result["passed"] is True
        assert result["displays"] == [":2", ":3", ":4"]
        assert result["desktop1_interference_count"] == 0
        assert result["fabric_convergence"]["converged"] is True

        for key in ("studio:asset_ready", "studio:scene_imported", "studio:audio_synced"):
            atlas_res = fabric.get_atlas(key)
            assert atlas_res.ok is True, f"Expected fabric key {key!r} to be ok"
    finally:
        shutil.rmtree(capture_dir, ignore_errors=True)


def test_hud_composite_png_is_valid_3pane_image() -> None:
    capture_dir = _make_capture_dir()
    fabric = SharedWorldStateFabric(prefer_native=False)
    try:
        result = run_studio_3pane_hardware_proof(
            base_display=2,
            capture_dir=capture_dir,
            fabric=fabric,
            repo_root=REPO_ROOT,
        )

        hud_path = Path(result["hud_composite_path"]).resolve()
        assert hud_path.is_file()
        assert (REPO_ROOT / ".ops" / "captures").resolve() in hud_path.parents

        png_bytes = hud_path.read_bytes()
        width, height = _read_png_ihdr_dimensions(png_bytes)
        assert width >= 3 * 160
        assert height >= 120
    finally:
        shutil.rmtree(capture_dir, ignore_errors=True)


def test_purity_receipt_chain_verifies_and_rejects_tamper_or_reorder() -> None:
    capture_dir = _make_capture_dir()
    fabric = SharedWorldStateFabric(prefer_native=False)
    try:
        result = run_studio_3pane_hardware_proof(
            base_display=2,
            capture_dir=capture_dir,
            fabric=fabric,
            repo_root=REPO_ROOT,
        )
        chain = result["purity_receipt_chain"]
        assert len(chain["entries"]) >= 3

        ok, reason = verify_purity_receipt_chain(chain)
        assert ok is True
        assert reason == "verified"

        tampered = copy.deepcopy(chain)
        tampered["entries"][0]["changed_ratio"] = (
            float(tampered["entries"][0]["changed_ratio"]) + 0.1234
        )
        ok_tamper, _ = verify_purity_receipt_chain(tampered)
        assert ok_tamper is False

        tampered_sha = copy.deepcopy(chain)
        tampered_sha["entries"][0]["after_sha256"] = "0" * 64
        ok_sha, _ = verify_purity_receipt_chain(tampered_sha)
        assert ok_sha is False

        reordered = copy.deepcopy(chain)
        reordered["entries"][0], reordered["entries"][1] = (
            reordered["entries"][1],
            reordered["entries"][0],
        )
        ok_reorder, _ = verify_purity_receipt_chain(reordered)
        assert ok_reorder is False
    finally:
        shutil.rmtree(capture_dir, ignore_errors=True)


@pytest.mark.parametrize(
    ("pane", "banned_command"),
    [
        ("browser_cc0", "curl https://example.com/cc0.glb"),
        ("blender_3d", "blender --background --python render.py"),
        ("daw_audio", "fluidsynth -ni song.mid"),
    ],
)
def test_banned_shortcut_injection_fails_closed(pane: str, banned_command: str) -> None:
    capture_dir = _make_capture_dir()
    fabric = SharedWorldStateFabric(prefer_native=False)
    try:
        with pytest.raises(InputPurityViolationError):
            run_studio_3pane_hardware_proof(
                base_display=2,
                capture_dir=capture_dir,
                fabric=fabric,
                injected_command_by_pane={pane: banned_command},
                repo_root=REPO_ROOT,
            )
    finally:
        shutil.rmtree(capture_dir, ignore_errors=True)


@pytest.mark.parametrize("bad_path", ["fractalpus/evil.png", "../outside.png"])
def test_privacy_rail_rejects_paths_outside_ops(bad_path: str) -> None:
    with pytest.raises(PrivatePathViolationError):
        validate_studio_output_path(bad_path, repo_root=REPO_ROOT)

    with pytest.raises(PrivatePathViolationError):
        run_studio_3pane_hardware_proof(
            base_display=2,
            capture_dir=bad_path,
            repo_root=REPO_ROOT,
        )


def test_probe_studio_3pane_host_shape() -> None:
    probe = probe_studio_3pane_host(base_display=2)
    assert isinstance(probe, dict)
    assert probe["planned_displays"] == [":2", ":3", ":4"]
    assert "seat_capacity" in probe


def test_cli_discovery_and_invocation(capsys: pytest.CaptureFixture[str]) -> None:
    discovered = discover_commands()
    assert COMMAND_SPEC.name == "gh-studio-3pane"
    assert "gh-studio-3pane" in discovered

    rc_probe = main(["--probe-only", "--json"])
    assert rc_probe == 0
    payload = json.loads(capsys.readouterr().out)
    assert "planned_displays" in payload
    assert "seat_capacity" in payload

    assert main(["--base-display", "1"]) == 2
    assert main(["--capture-dir", "fractalpus/forbidden_dir"]) == 2
