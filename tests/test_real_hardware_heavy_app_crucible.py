"""Behavioral tests for the Real Hardware-Input Heavy-App Crucible (#4847).

Verifies:
1. Fake inline Python Win32 fixture theater is completely removed from app_crucible.py.
2. input_purity_gate rejects all banned shortcuts and non-hardware backends fail-closed.
3. Pixel-delta verification fails closed when before/after pixels are identical.
4. Signed Hardware-Input Purity Receipts verify cryptographically and fail closed on any tamper.
5. Visible Cursor/Keystroke HUD proof frames are written strictly under .ops/captures/
   and reject outside/traversal paths.
6. run_hardware_heavy_app_crucible reports missing binaries honestly with zero fake fallbacks.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import app_crucible
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    HeavyAppBinaryInfo,
    HudAnnotation,
    InputPurityViolationError,
    PurityReceiptChain,
    _encode_rgb_png,
    detect_heavy_app_binaries,
    input_purity_gate,
    render_hud_proof_frame,
    run_hardware_heavy_app_crucible,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _solid_png(r: int, g: int, b: int, width: int = 32, height: int = 32) -> bytes:
    return _encode_rgb_png(width, height, bytes([r, g, b] * (width * height)))


def test_fake_inline_python_fixture_removed_from_app_crucible() -> None:
    """Canon Law 1: _NATIVE_CRUCIBLE_HOST_SCRIPT and synthetic fixture spawning are gone."""
    src_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "ghost_hands"
        / "app_crucible.py"
    )
    source = src_path.read_text(encoding="utf-8")
    assert "_NATIVE_CRUCIBLE_HOST_SCRIPT" not in source
    assert not hasattr(app_crucible, "_NATIVE_CRUCIBLE_HOST_SCRIPT")
    assert "FractalpusCrucibleSurface" not in source


@pytest.mark.parametrize(
    ("command", "payload"),
    [
        ("blender --background --python render.py", None),
        ("fluidsynth -ni soundfont.sf2 song.mid", None),
        ("reaper -renderproject track.rpp", None),
        ("curl -s https://example.com/click", None),
        ("python -c 'import urllib.request'", None),
        (None, {"method": "Runtime.evaluate", "expression": "document.querySelector('a').click()"}),
        (None, {"win32_msg": "WM_SETTEXT", "text": "hello"}),
        (None, {"script": "import bpy; bpy.ops.mesh.primitive_cube_add()"}),
        (None, {"transport": "osc_client", "address": "/track/1/volume"}),
    ],
)
def test_input_purity_gate_rejects_all_banned_shortcuts_fail_closed(
    command: str | None,
    payload: dict[str, Any] | None,
) -> None:
    """Every Canon Law 1 banned shortcut must be rejected fail-closed."""
    before = _solid_png(10, 20, 30)
    after = _solid_png(200, 120, 40)
    with pytest.raises(InputPurityViolationError) as exc_info:
        input_purity_gate(
            input_backend="win32_sendinput",
            action_kind="mouse_click",
            before_png=before,
            after_png=after,
            command=command,
            payload=payload,
        )
    assert exc_info.value.violation_code == "BANNED_SHORTCUT_DETECTED"


@pytest.mark.parametrize(
    "bad_backend",
    ["window_message", "cdp_eval", "wm_settext", "synthetic_fixture", "subprocess_headless", ""],
)
def test_input_purity_gate_rejects_non_hardware_backends(bad_backend: str) -> None:
    before = _solid_png(10, 20, 30)
    after = _solid_png(200, 120, 40)
    with pytest.raises(InputPurityViolationError) as exc_info:
        input_purity_gate(
            input_backend=bad_backend,
            action_kind="mouse_click",
            before_png=before,
            after_png=after,
        )
    assert exc_info.value.violation_code == "NON_HARDWARE_BACKEND"


def test_input_purity_gate_fails_closed_on_zero_pixel_delta() -> None:
    """Identical before/after frames must fail closed."""
    frame = _solid_png(40, 80, 120)
    with pytest.raises(InputPurityViolationError) as exc_info:
        input_purity_gate(
            input_backend="win32_sendinput",
            action_kind="mouse_click",
            before_png=frame,
            after_png=frame,
        )
    assert exc_info.value.violation_code == "ZERO_PIXEL_DELTA"


def test_purity_receipt_chain_verifies_and_fails_closed_on_tamper() -> None:
    """Signed SHA-256 chain verifies cleanly and fails closed on any tamper."""
    chain = PurityReceiptChain(run_id="test-chain-4847")
    p1 = input_purity_gate(
        input_backend="win32_sendinput",
        action_kind="mouse_click",
        before_png=_solid_png(10, 10, 10),
        after_png=_solid_png(240, 240, 240),
    )
    p2 = input_purity_gate(
        input_backend="win32_sendinput",
        action_kind="key_chord",
        before_png=_solid_png(240, 240, 240),
        after_png=_solid_png(30, 180, 60),
    )
    chain.append(app_id="chrome", purity_result=p1, hud_frame_path=".ops/captures/hud1.png")
    chain.append(app_id="reaper", purity_result=p2, hud_frame_path=".ops/captures/hud2.png")

    doc = chain.to_dict()
    ok, reason = verify_purity_receipt_chain(doc)
    assert ok is True, reason
    assert reason == "verified"

    # Tamper 1: mutate an entry field
    tampered_entry = copy.deepcopy(doc)
    tampered_entry["entries"][0]["app_id"] = "fake_app"
    ok_t1, reason_t1 = verify_purity_receipt_chain(tampered_entry)
    assert ok_t1 is False
    assert "tampered" in reason_t1

    # Tamper 2: mutate chain_hash
    tampered_chain = copy.deepcopy(doc)
    tampered_chain["chain_hash"] = "a" * 64
    ok_t2, reason_t2 = verify_purity_receipt_chain(tampered_chain)
    assert ok_t2 is False
    assert reason_t2 == "chain_hash_mismatch"

    # Tamper 3: remove chain_hash (must NEVER fail open)
    missing_hash = copy.deepcopy(doc)
    del missing_hash["chain_hash"]
    ok_t3, _ = verify_purity_receipt_chain(missing_hash)
    assert ok_t3 is False


def test_hud_proof_frame_enforces_ops_captures_privacy_rail(tmp_path: Path) -> None:
    """HUD proof frames must stay strictly inside .ops/captures/ and reject escapes."""
    ann = HudAnnotation(
        app_id="chrome",
        action_kind="mouse_drag",
        cursor_xy=(80, 60),
        trajectory=((20, 20), (50, 40), (80, 60)),
        keystroke_label="Ctrl+L",
        timestamp_utc="2026-12-30T00:00:00Z",
    )
    out_path, sha = render_hud_proof_frame(
        annotation=ann,
        repo_root=tmp_path,
        base_png=_solid_png(25, 35, 45, width=120, height=90),
    )
    captures_root = (tmp_path / ".ops" / "captures").resolve()
    assert out_path.is_file()
    assert out_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(sha) == 64
    out_path.relative_to(captures_root)

    with pytest.raises(PrivatePathViolationError):
        render_hud_proof_frame(annotation=ann, repo_root=tmp_path, output_dir="tracked/hud")

    with pytest.raises(PrivatePathViolationError):
        render_hud_proof_frame(annotation=ann, repo_root=tmp_path, output_dir=".ops/captures/../../escape")


def test_hardware_crucible_honest_missing_binary_and_verified_execution(tmp_path: Path) -> None:
    """Missing binaries fail closed honestly; verified actions emit signed receipts + HUD frames."""
    binaries = {
        "chrome": HeavyAppBinaryInfo("chrome", True, "/usr/bin/chrome", "INSTALLED"),
        "blender": HeavyAppBinaryInfo("blender", False, None, "MISSING_BINARY"),
        "reaper": HeavyAppBinaryInfo("reaper", True, "/usr/bin/reaper", "INSTALLED"),
    }

    def _executor(app_id: str, _info: HeavyAppBinaryInfo) -> list[dict[str, Any]]:
        return [
            {
                "input_backend": "win32_sendinput",
                "action_kind": "mouse_click",
                "before_png": _solid_png(15, 25, 35, width=64, height=64),
                "after_png": _solid_png(220, 180, 40, width=64, height=64),
                "cursor_xy": (32, 32),
                "trajectory": ((8, 8), (32, 32)),
                "keystroke_label": "Click",
                "preemption_state": {"preempted": False, "focus_stolen": False, "cursor_stolen": False},
            }
        ]

    report = run_hardware_heavy_app_crucible(
        apps=("chrome", "blender", "reaper"),
        repo_root=tmp_path,
        binary_detector=lambda _apps: binaries,
        display_probe=lambda: (True, None),
        action_executor=_executor,
    )
    assert report["ok"] is True
    assert report["purity_chain_verified"] is True
    assert report["live_verified"] is False  # injected executor never claims live_verified
    assert report["summary"]["passed"] == 2
    assert report["summary"]["failed"] == 1

    app_map = {a["app_id"]: a for a in report["apps"]}
    assert app_map["blender"]["status"] == "UNAVAILABLE_MISSING_BINARY"
    assert app_map["chrome"]["ok"] is True
    assert app_map["reaper"]["ok"] is True
    assert len(app_map["chrome"]["hud_frame_paths"]) == 1

    receipt_file = tmp_path / report["purity_receipt_path"]
    assert receipt_file.is_file()
    loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert verify_purity_receipt_chain(loaded) == (True, "verified")


def test_detect_heavy_app_binaries_reports_honestly() -> None:
    """Binary detection returns structured HeavyAppBinaryInfo for all requested apps."""
    detected = detect_heavy_app_binaries(("chrome", "blender", "reaper"))
    assert {"chrome", "blender", "reaper"}.issubset(set(detected))
    for app_id, info in detected.items():
        assert info.app_id == app_id
        assert info.status in ("INSTALLED", "MISSING_BINARY")
        if info.installed:
            assert info.binary_path is not None
        else:
            assert info.binary_path is None
