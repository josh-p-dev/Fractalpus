"""Behavioral tests for real-Blender + real-Chromium Canon Law 1 driver and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.browser_hardware_proof import (
    PurityChainTamperError,
    PurityReceiptChain,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.jev_verifier import (
    JevVisualEffectVerifier,
    VisualVerificationReceipt,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    AntiTkinterViolationError,
    WindowClassViolationError,
    enforce_canon_law_1,
    plan_real_blender_chromium_run,
    run_real_blender_chromium_driver,
    validate_output_dir,
    validate_wm_class,
    verify_real_window_classes,
)

# ---------------------------------------------------------------------------
# 1. Real-binary & Anti-Tkinter WM_CLASS gate
# ---------------------------------------------------------------------------


def test_wm_class_accepts_real_chromium_and_blender() -> None:
    parsed = verify_real_window_classes(
        'WM_CLASS(STRING) = "Chromium", "Chromium"',
        ["Blender"],
    )
    assert "browser" in parsed
    assert "blender" in parsed
    assert any(tok.lower() == "chromium" for tok in parsed["browser"])
    assert any(tok.lower() == "blender" for tok in parsed["blender"])


@pytest.mark.parametrize(
    "bad_class",
    ["Tk", "tkinter", "Toplevel", "Wish", "mock", "stub", "python3"],
)
def test_wm_class_rejects_tkinter_and_standins(bad_class: str) -> None:
    with pytest.raises(AntiTkinterViolationError) as exc_info:
        validate_wm_class("blender", [bad_class])
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


def test_wm_class_rejects_missing_expected_real_binary_class() -> None:
    with pytest.raises(WindowClassViolationError) as exc_info:
        validate_wm_class("browser", ["xterm"])
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


# ---------------------------------------------------------------------------
# 2. Canon Law 1 hard-ban enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "blender --background scene.blend",
        "blender -b scene.blend",
        "blender --python foo.py",
        "import bpy",
        "urllib.request.urlopen('https://example.com')",
        "curl -s https://example.com",
        "Runtime.evaluate('1+1')",
        "WM_SETTEXT",
        "chromium --remote-debugging-port=9222",
        "chromium --headless",
    ],
)
def test_canon_law_1_rejects_banned_shortcuts(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolation) as exc_info:
        enforce_canon_law_1([banned_cmd])
    assert getattr(exc_info.value, "exit_code", INPUT_PURITY_EXIT_CODE) == 3


# ---------------------------------------------------------------------------
# 3. Git-ignored output path enforcement
# ---------------------------------------------------------------------------


def test_validate_output_dir_accepts_tmp_path_and_ops_captures(tmp_path: Path) -> None:
    resolved_tmp = validate_output_dir(tmp_path / "proof_out")
    assert resolved_tmp == (tmp_path / "proof_out").resolve()

    repo_root = Path.cwd()
    ops_dir = repo_root / ".ops" / "captures" / "real_studio_proof"
    resolved_ops = validate_output_dir(ops_dir, repo_root=repo_root)
    assert ".ops" in resolved_ops.parts
    assert "captures" in resolved_ops.parts


def test_validate_output_dir_rejects_tracked_repo_path_and_traversal() -> None:
    tracked_dir = Path.cwd() / "fractalpus" / "ghost_hands" / "bad_out"
    with pytest.raises(PrivatePathViolationError):
        validate_output_dir(tracked_dir, repo_root=Path.cwd())

    with pytest.raises(PrivatePathViolationError):
        validate_output_dir("../escape_out", repo_root=Path.cwd())


# ---------------------------------------------------------------------------
# 4. Signed PurityReceiptChain integrity
# ---------------------------------------------------------------------------


def test_purity_receipt_chain_verifies_and_detects_tamper(tmp_path: Path) -> None:
    receipt = run_real_blender_chromium_driver(output_dir=tmp_path, live=False)
    assert receipt.get("chain_verified") is True

    chain = PurityReceiptChain()
    chain.record_step(
        action="mouse_click",
        backend="xdotool_xtest",
        x=640,
        y=360,
    )
    assert chain.verify_chain() is True

    # Tamper the immutable step's backend inside the chain list to verify detection.
    original = chain._steps[0]
    tampered = type(original)(
        step_index=original.step_index,
        action=original.action,
        backend="tampered_backend",
        x=original.x,
        y=original.y,
        text=original.text,
        delta_y=original.delta_y,
        timestamp_utc=original.timestamp_utc,
        prev_hash=original.prev_hash,
        step_hash=original.step_hash,
    )
    chain._steps[0] = tampered
    with pytest.raises(PurityChainTamperError):
        chain.verify_chain()


# ---------------------------------------------------------------------------
# 5. Jev Vision grounding integration
# ---------------------------------------------------------------------------


def test_jev_verifier_mocked_verified_and_unconfigured_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_verifier = MagicMock(spec=JevVisualEffectVerifier)
    mock_verifier.verify_effect.return_value = VisualVerificationReceipt(
        state="verified",
        status="ok",
        verified=True,
        hosted_jev_available=True,
        confidence=0.95,
    )
    receipt = run_real_blender_chromium_driver(
        output_dir=tmp_path / "mocked",
        live=False,
        jev_verifier=mock_verifier,
    )
    jev_receipts = receipt.get("jev_grounding_receipts", [])
    assert isinstance(jev_receipts, list)
    assert len(jev_receipts) >= 1
    assert jev_receipts[0]["verified"] is True

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)
    unconfigured = JevVisualEffectVerifier()
    unconfigured_receipt = unconfigured.verify_effect(
        {"before_image": b"", "after_image": b""},
        "viewport rotates",
    )
    assert unconfigured_receipt.verified is False
    assert unconfigured_receipt.hosted_jev_available is False


# ---------------------------------------------------------------------------
# 6. Honest unit_verified vs live_verified receipts
# ---------------------------------------------------------------------------


def test_plan_and_unit_run_are_honestly_unit_verified(tmp_path: Path) -> None:
    plan = plan_real_blender_chromium_run(output_dir=tmp_path / "plan")
    assert plan["verification_level"] == "unit_verified"
    assert plan["verification_level"] != "live_verified"

    unit_run = run_real_blender_chromium_driver(output_dir=tmp_path / "unit", live=False)
    assert unit_run["verification_level"] == "unit_verified"
    assert unit_run["verification_level"] != "live_verified"
    assert unit_run.get("wm_classes_verified") is None


# ---------------------------------------------------------------------------
# 7. Live CLI entrypoint dispatch (ORGAN_WIRING_GATE)
# ---------------------------------------------------------------------------


def test_cli_discovery_and_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = discover_commands()
    assert "gh-real-blender" in commands

    rc = cli_main(
        [
            "gh-real-blender",
            "--plan",
            "--output-dir",
            str(tmp_path / "cli_plan"),
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["verification_level"] == "unit_verified"
    assert payload["mode"] == "plan"


def test_cli_rejects_tracked_repo_output_dir(capsys: pytest.CaptureFixture[str]) -> None:
    bad_out = Path.cwd() / "fractalpus" / "ghost_hands" / "bad_out"
    rc = cli_main(["gh-real-blender", "--plan", "--output-dir", str(bad_out)])
    assert rc == 2
    _ = capsys.readouterr()
