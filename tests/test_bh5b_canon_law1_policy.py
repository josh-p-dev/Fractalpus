"""Tests for BH-5B (#9473): Single Runtime Canon Law 1 Policy Kernel wired into safety_walls.py."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.ghost_hands.canon_law1_policy import (
    CanonLaw1Receipt,
    evaluate_canon_law1_action,
    scan_banned_bypasses,
)
from fractalpus.ghost_hands.safety_walls import (
    ActionTier,
    PermissionDeniedError,
    SafetyWallGate,
    verify_input_purity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
KERNEL_PATH = REPO_ROOT / "fractalpus" / "ghost_hands" / "canon_law1_policy.py"


@pytest.mark.parametrize(
    ("action", "target", "context", "expected_category"),
    [
        ("run_command", "blender --background --python render.py", None, "dcc_headless_bypass"),
        ("execute", "import bpy; bpy.ops.render.render()", None, "dcc_headless_bypass"),
        ("run_command", "fluidsynth -ni soundfont.sf2 song.mid -F out.wav", None, "daw_cli_bypass"),
        ("run_command", "reaper -renderproject session.rpp", None, "daw_cli_bypass"),
        ("download", "urllib.request.urlretrieve('https://example.test/a.png')", None, "http_api_download_bypass"),
        ("download", "curl -sL https://example.test/asset.zip -o asset.zip", None, "http_api_download_bypass"),
        ("download", "wget https://example.test/asset.zip", None, "http_api_download_bypass"),
        ("cdp_action", "Runtime.evaluate", {"expression": "document.click()"}, "cdp_js_injection"),
        (
            "cdp_action",
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "window.__hack = 1"},
            "cdp_js_injection",
        ),
        ("win32_input", "WM_SETTEXT", {"hwnd": 1234, "text": "bypass"}, "win32_message_injection"),
        ("win32_input", "SendMessageW", {"hwnd": 1234}, "win32_message_injection"),
        ("daw_control", "private_osc", {"driver": "osc_bypass"}, "private_osc_rpc_bypass"),
        ("app_control", "private_rpc", {"driver": "rpc_bypass"}, "private_osc_rpc_bypass"),
    ],
)
def test_banned_bypass_categories_emit_structured_rejection_receipt(
    action: str,
    target: str,
    context: dict[str, object] | None,
    expected_category: str,
) -> None:
    receipt = evaluate_canon_law1_action(action, target, context)
    assert isinstance(receipt, CanonLaw1Receipt)
    assert receipt.allowed is False
    assert receipt.verdict == "BLOCKED"
    assert receipt.rule_code.startswith("CANON_LAW1_")
    assert receipt.category == expected_category
    assert receipt.matched_pattern != ""
    assert receipt.reason != ""
    parsed_ts = datetime.fromisoformat(receipt.timestamp_utc)
    assert parsed_ts.tzinfo is not None


@pytest.mark.parametrize(
    ("action", "target", "expected_category"),
    [
        ("uia_probe", "Blender", "read_only_perception"),
        ("axtree_snapshot", "Chrome", "read_only_perception"),
        ("wgc_capture", "REAPER", "read_only_perception"),
        ("dxgi_capture", "Desktop", "read_only_perception"),
        ("bounds_read", "MainWindow", "read_only_perception"),
        ("mouse_move", "x=120,y=340", "hardware_input"),
        ("mouse_click", "button=left", "hardware_input"),
        ("mouse_drag", "x1=10,y1=10,x2=90,y2=90", "hardware_input"),
        ("mouse_scroll", "dy=-120", "hardware_input"),
        ("key_press", "Enter", "hardware_input"),
        ("key_chord", "Ctrl+S", "hardware_input"),
    ],
)
def test_legitimate_perception_and_hardware_input_allowed(
    action: str,
    target: str,
    expected_category: str,
) -> None:
    receipt = evaluate_canon_law1_action(action, target)
    assert receipt.allowed is True
    assert receipt.verdict == "ALLOWED"
    assert receipt.category == expected_category
    assert receipt.matched_pattern == ""
    assert datetime.fromisoformat(receipt.timestamp_utc).tzinfo is not None


def test_safety_wall_gate_live_dispatch_enforces_canon_law1(tmp_path: Path) -> None:
    gate = SafetyWallGate(repo_root=tmp_path)

    blocked = gate.evaluate(
        "launch_app",
        "blender --background --python script.py",
        surface="desktop",
    )
    assert blocked.allowed is False
    assert blocked.tier == ActionTier.BLOCKED.value
    assert blocked.rule_id.startswith("CANON_LAW1_")
    assert blocked.canon_law1_receipt is not None
    assert blocked.canon_law1_receipt["allowed"] is False
    assert blocked.canon_law1_receipt["verdict"] == "BLOCKED"
    assert blocked.canon_law1_receipt["category"] == "dcc_headless_bypass"

    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.enforce(
            "click",
            "fluidsynth -ni font.sf2 track.mid",
            surface="desktop",
            raise_on_tier_b=True,
        )
    assert exc_info.value.details["canon_law1_receipt"]["category"] == "daw_cli_bypass"

    allowed = gate.evaluate("click", "Blender", surface="desktop")
    assert allowed.allowed is True
    assert allowed.canon_law1_receipt is None

    direct_receipt = gate.check_canon_law1("dxgi_capture", "Blender")
    assert direct_receipt.allowed is True
    assert direct_receipt.category == "read_only_perception"


def test_verify_input_purity_uses_canon_law1_kernel() -> None:
    verdict = verify_input_purity(
        {
            "ok": True,
            "command": "reaper -renderproject mix.rpp",
            "hardware_input_events": [{"action": "mouse_click", "backend": "sendinput"}],
            "pre_capture_sha256": "aaa",
            "post_capture_sha256": "bbb",
            "pixel_delta": 0.25,
        }
    )
    assert verdict.ok is False
    assert any(v.startswith("CANON_LAW1_") for v in verdict.violations)
    assert scan_banned_bypasses({"cmd": "fluidsynth out.mid"}) != []


def test_canon_law1_policy_kernel_loc_and_py310_utc_compliance() -> None:
    source = KERNEL_PATH.read_text(encoding="utf-8")
    lines = source.splitlines()
    assert len(lines) < 200, f"canon_law1_policy.py must be <200 LOC, got {len(lines)}"
    assert "from datetime import UTC" not in source
    assert "timezone.utc" in source
