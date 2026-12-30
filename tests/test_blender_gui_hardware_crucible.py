"""Behavioral tests for the Canon Law 1 Hardware-Input Blender GUI Crucible (#4955)."""

from __future__ import annotations

import copy
import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, gh_blender_gui_cmd
from fractalpus.ghost_hands.crucibles import blender_gui_hardware_crucible as crucible
from fractalpus.ghost_hands.crucibles.blender_gui_hardware_crucible import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    generate_continuous_trajectory,
    run_blender_gui_hardware_crucible,
    validate_isolated_display,
    validate_ops_private_path,
    validate_rendered_image,
    validate_trajectory_kinematics,
    verify_blender_command_purity,
    verify_jev_vision_hosted,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    PurityReceiptChain,
    input_purity_gate,
    verify_purity_receipt_chain,
)


def _make_png(
    width: int,
    height: int,
    pixel_fn: Any,
) -> bytes:
    """Build a valid RGB PNG using pure Python stdlib (zlib + struct)."""
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw_rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_viewport_before_png(width: int = 32, height: int = 24) -> bytes:
    return _make_png(width, height, lambda x, y: ((x * 7) % 256, (y * 9) % 256, 40))


def _make_viewport_after_png(width: int = 32, height: int = 24) -> bytes:
    return _make_png(
        width,
        height,
        lambda x, y: (220 if (8 <= x <= 24 and 6 <= y <= 18) else (x * 5) % 256, 90, 180),
    )


def _make_uniform_solid_png(width: int = 16, height: int = 16) -> bytes:
    return _make_png(width, height, lambda _x, _y: (64, 64, 64))


# ---------------------------------------------------------------------------
# 1. Banned Blender shortcut rejection (fail-closed with exit code 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "blender --background",
        "blender -b",
        "blender --python script.py",
        "bpy.ops.render.render()",
        "import bpy",
    ],
)
def test_verify_blender_command_purity_rejects_banned_shortcuts(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolationError) as exc_info:
        verify_blender_command_purity(banned_cmd, input_backend="x11_xtest", action_kind="mouse_move")
    assert getattr(exc_info.value, "exit_code", None) == INPUT_PURITY_EXIT_CODE == 3


@pytest.mark.parametrize("bad_backend", ["mock", "synthetic"])
def test_verify_blender_command_purity_rejects_non_hardware_backends(bad_backend: str) -> None:
    with pytest.raises(InputPurityViolationError) as exc_info:
        verify_blender_command_purity(
            "blender --display :2",
            input_backend=bad_backend,
            action_kind="mouse_move",
        )
    assert getattr(exc_info.value, "exit_code", None) == INPUT_PURITY_EXIT_CODE == 3


@pytest.mark.parametrize(
    ("action_override",),
    [
        ({"command": "blender --background --python render.py", "input_backend": "x11_xtest"},),
        ({"command": "blender --display :2", "input_backend": "mock"},),
        ({"command": "blender --display :2", "input_backend": "synthetic"},),
    ],
)
def test_run_crucible_fails_closed_exit_3_on_banned_shortcut_or_backend(
    tmp_path: Path,
    action_override: dict[str, Any],
) -> None:
    before_png = _make_viewport_before_png()
    after_png = _make_viewport_after_png()

    def _bad_seat_executor(**_kwargs: Any) -> dict[str, Any]:
        action = {
            "command": "blender --display :2",
            "input_backend": "x11_xtest",
            "action_kind": "mouse_move",
            "before_png": before_png,
            "after_png": after_png,
            "cursor_xy": (120, 120),
        }
        action.update(action_override)
        return {
            "actions": [action],
            "before_png": before_png,
            "after_png": after_png,
            "rendered_png": after_png,
        }

    result = run_blender_gui_hardware_crucible(
        display=2,
        output_path=tmp_path / ".ops" / "receipts" / "purity_fail.json",
        capture_dir=tmp_path / ".ops" / "captures" / "purity_fail",
        seat_executor=_bad_seat_executor,
        jev_callable=lambda **_kw: {"verified": True, "reason": "ok"},
        repo_root=tmp_path,
    )
    assert result["passed"] is False
    assert result["exit_code"] == INPUT_PURITY_EXIT_CODE == 3


# ---------------------------------------------------------------------------
# 2. SHA-256 PurityReceiptChain tampering / reordering / empty-hash fails closed
# ---------------------------------------------------------------------------


def test_purity_receipt_chain_valid_and_tamper_detection() -> None:
    frame_a = _make_viewport_before_png()
    frame_b = _make_viewport_after_png()
    frame_c = _make_png(32, 24, lambda x, y: (30, (x * 11) % 256, (y * 13) % 256))

    purity_1 = input_purity_gate(
        input_backend="x11_xtest",
        action_kind="mouse_move",
        before_png=frame_a,
        after_png=frame_b,
        command="blender --display :2",
    )
    purity_2 = input_purity_gate(
        input_backend="x11_xtest",
        action_kind="key_press",
        before_png=frame_b,
        after_png=frame_c,
        command="blender --display :2",
    )

    chain = PurityReceiptChain(run_id="blender-crucible-test")
    chain.append(app_id="blender", purity_result=purity_1)
    chain.append(app_id="blender", purity_result=purity_2)
    valid_receipt = chain.to_dict()

    ok, reason = verify_purity_receipt_chain(valid_receipt)
    assert ok is True
    assert reason == "verified"

    # Tamper with an entry hash
    tampered_hash = copy.deepcopy(valid_receipt)
    tampered_hash["entries"][0]["entry_hash"] = "f" * 64
    ok_t, _ = verify_purity_receipt_chain(tampered_hash)
    assert ok_t is False

    # Swap / reorder two entries
    reordered = copy.deepcopy(valid_receipt)
    reordered["entries"][0], reordered["entries"][1] = (
        reordered["entries"][1],
        reordered["entries"][0],
    )
    ok_r, _ = verify_purity_receipt_chain(reordered)
    assert ok_r is False

    # Empty or non-hex hash
    for bad_hash in ("", "not-a-valid-hex-hash", "ABCDEF" + "0" * 58):
        bad_entry = copy.deepcopy(valid_receipt)
        bad_entry["entries"][0]["entry_hash"] = bad_hash
        ok_b, _ = verify_purity_receipt_chain(bad_entry)
        assert ok_b is False


# ---------------------------------------------------------------------------
# 3. Desktop-1 isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_display", [0, 1, ":0", ":1"])
def test_validate_isolated_display_rejects_host_displays(bad_display: int | str) -> None:
    with pytest.raises(ValueError):
        validate_isolated_display(bad_display)


@pytest.mark.parametrize("good_display", [2, ":2"])
def test_validate_isolated_display_accepts_isolated_display_2(good_display: int | str) -> None:
    assert validate_isolated_display(good_display) == 2


def test_run_crucible_fails_closed_when_host_cursor_moves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_png = _make_viewport_before_png()
    after_png = _make_viewport_after_png()

    # Probe calls get_host_cursor_pos once; crucible calls it before and after seat execution.
    positions = iter([(100, 100), (100, 100), (260, 190)])
    monkeypatch.setattr(crucible, "get_host_cursor_pos", lambda: next(positions, (260, 190)))

    def _seat_executor(**_kwargs: Any) -> dict[str, Any]:
        return {
            "actions": [
                {
                    "command": "blender --display :2",
                    "input_backend": "x11_xtest",
                    "action_kind": "mouse_move",
                    "before_png": before_png,
                    "after_png": after_png,
                    "cursor_xy": (140, 130),
                }
            ],
            "trajectory": generate_continuous_trajectory((100, 100), (220, 160), steps=8),
            "before_png": before_png,
            "after_png": after_png,
            "rendered_png": after_png,
        }

    result = run_blender_gui_hardware_crucible(
        display=2,
        output_path=tmp_path / ".ops" / "receipts" / "cursor_moved.json",
        capture_dir=tmp_path / ".ops" / "captures" / "cursor_moved",
        seat_executor=_seat_executor,
        jev_callable=lambda **_kw: {"verified": True, "reason": "ok"},
        repo_root=tmp_path,
    )
    assert result["passed"] is False
    assert result["host_cursor_delta"] > 0.0
    assert result["exit_code"] != 0


# ---------------------------------------------------------------------------
# 4. Continuous trajectory kinematics
# ---------------------------------------------------------------------------


def test_continuous_trajectory_passes_kinematics() -> None:
    waypoints = generate_continuous_trajectory((100, 100), (300, 220), steps=10)
    assert len(waypoints) == 10
    assert waypoints[0] == (100, 100)
    assert waypoints[-1] == (300, 220)

    check = validate_trajectory_kinematics(waypoints)
    assert check["valid"] is True
    assert check["step_count"] == 9
    assert check["total_distance_px"] > 0.0


def test_teleport_jump_fails_trajectory_kinematics() -> None:
    check = validate_trajectory_kinematics([(0, 0), (1200, 900)])
    assert check["valid"] is False
    assert check["max_step_px"] > 120.0


# ---------------------------------------------------------------------------
# 5. Pre/post viewport pixel delta & rendered image validation + E2E + Jev Vision
# ---------------------------------------------------------------------------


def test_validate_rendered_image_accepts_non_uniform_and_rejects_uniform_or_invalid() -> None:
    valid_png = _make_viewport_after_png(32, 24)
    res_valid = validate_rendered_image(valid_png)
    assert res_valid["valid"] is True
    assert res_valid["non_uniform"] is True
    assert res_valid["width"] == 32
    assert res_valid["height"] == 24
    assert res_valid["sha256"] == hashlib.sha256(valid_png).hexdigest()

    solid_png = _make_uniform_solid_png(16, 16)
    res_solid = validate_rendered_image(solid_png)
    assert res_solid["valid"] is False
    assert res_solid["non_uniform"] is False

    res_invalid = validate_rendered_image(b"NOT_A_PNG_HEADER_BYTES_1234567890")
    assert res_invalid["valid"] is False


def test_run_blender_gui_hardware_crucible_end_to_end_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_png = _make_viewport_before_png(32, 24)
    after_png = _make_viewport_after_png(32, 24)

    monkeypatch.setattr(crucible, "get_host_cursor_pos", lambda: (320, 240))

    def _deterministic_seat_executor(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["display"] == 2
        return {
            "actions": [
                {
                    "command": "blender --display :2",
                    "input_backend": "x11_xtest",
                    "action_kind": "mouse_move",
                    "before_png": before_png,
                    "after_png": after_png,
                    "cursor_xy": (180, 140),
                    "hotkey": "G",
                },
            ],
            "trajectory": generate_continuous_trajectory((100, 100), (300, 220), steps=10),
            "before_png": before_png,
            "after_png": after_png,
            "rendered_png": after_png,
        }

    def _deterministic_jev_callable(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["before_png"] == before_png
        assert kwargs["after_png"] == after_png
        return {"verified": True, "reason": "viewport_change_confirmed", "confidence": 0.99}

    receipt_file = tmp_path / ".ops" / "receipts" / "blender_e2e_receipt.json"
    capture_dir = tmp_path / ".ops" / "captures" / "blender_e2e"

    result = run_blender_gui_hardware_crucible(
        display=2,
        output_path=receipt_file,
        capture_dir=capture_dir,
        seat_executor=_deterministic_seat_executor,
        jev_callable=_deterministic_jev_callable,
        repo_root=tmp_path,
    )

    assert result["passed"] is True
    assert result["exit_code"] == 0
    assert result["purity_chain_verified"] is True
    assert result["host_cursor_delta"] == 0.0
    assert result["jev_vision"]["verified"] is True
    assert result["jev_vision"]["hosted_api"] is True
    assert result["jev_vision"]["local_only"] is False
    assert receipt_file.is_file()

    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["passed"] is True
    assert persisted["purity_chain_verified"] is True


def test_verify_jev_vision_hosted_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    before_png = _make_viewport_before_png()
    after_png = _make_viewport_after_png()

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    res_no_key = verify_jev_vision_hosted(before_png, after_png, api_callable=None)
    assert res_no_key["verified"] is False
    assert res_no_key["hosted_api"] is True
    assert res_no_key["local_only"] is False

    res_rejected = verify_jev_vision_hosted(
        before_png,
        after_png,
        api_callable=lambda **_kw: {"verified": False, "reason": "no_visual_change"},
    )
    assert res_rejected["verified"] is False
    assert res_rejected["hosted_api"] is True
    assert res_rejected["local_only"] is False


# ---------------------------------------------------------------------------
# 6. Privacy rail enforcement
# ---------------------------------------------------------------------------


def test_validate_ops_private_path_enforces_captures_and_receipts_rails(tmp_path: Path) -> None:
    cap_ok = validate_ops_private_path(
        tmp_path / ".ops" / "captures" / "frame.png",
        allowed_subdir="captures",
        repo_root=tmp_path,
    )
    assert cap_ok == (tmp_path / ".ops" / "captures" / "frame.png").resolve()

    rec_ok = validate_ops_private_path(
        tmp_path / ".ops" / "receipts" / "receipt.json",
        allowed_subdir="receipts",
        repo_root=tmp_path,
    )
    assert rec_ok == (tmp_path / ".ops" / "receipts" / "receipt.json").resolve()

    # Outside .ops/captures/ or .ops/receipts/
    with pytest.raises(PrivatePathViolationError):
        validate_ops_private_path(
            tmp_path / "public" / "leak.png",
            allowed_subdir="captures",
            repo_root=tmp_path,
        )

    with pytest.raises(PrivatePathViolationError):
        validate_ops_private_path(
            tmp_path / ".ops" / "captures" / "wrong_bucket.json",
            allowed_subdir="receipts",
            repo_root=tmp_path,
        )

    # Path traversal '..'
    with pytest.raises(PrivatePathViolationError):
        validate_ops_private_path(
            ".ops/captures/../../outside.png",
            allowed_subdir="captures",
            repo_root=tmp_path,
        )


# ---------------------------------------------------------------------------
# 7. Live CLI gh-blender-gui invocation
# ---------------------------------------------------------------------------


def test_gh_blender_gui_command_is_registered() -> None:
    assert gh_blender_gui_cmd.COMMAND_SPEC.name == "gh-blender-gui"
    assert gh_blender_gui_cmd.COMMAND_SPEC.group == "ghost_hands"

    registry = discover_commands()
    assert "gh-blender-gui" in registry
    assert registry["gh-blender-gui"].name == "gh-blender-gui"


def test_gh_blender_gui_cli_probe_only_json(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = gh_blender_gui_cmd.main(["--probe-only", "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "seat_capacity" in payload
    assert isinstance(payload["seat_capacity"], dict)
    for forbidden_cap in ("MAX_SEATS", "MAX_WORKERS", "HARD_CAP"):
        assert forbidden_cap not in payload
        assert forbidden_cap not in payload["seat_capacity"]


def test_gh_blender_gui_cli_rejects_desktop_1() -> None:
    exit_code = gh_blender_gui_cmd.main(["--display", "1", "--probe-only"])
    assert exit_code == 2
