"""Behavioral tests for Issue #4931: Live Private-Chrome CC0 Hardware-Input Download Proof."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus.commands
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.ghost_hands.browser_hardware_proof import (
    PurityChainTamperError,
    PurityReceiptChain,
    render_hud_frame_png,
    run_browser_hardware_proof,
    validate_capture_dir,
    verify_proof_receipt,
)
from fractalpus.ghost_hands.input_purity_gate import (
    InputPurityViolation,
    verify_input_purity,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

REPO_ROOT = Path(__file__).resolve().parent.parent
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class TestInputPurityGateAndChainAdmission:
    """Fail-closed admission checks for PurityReceiptChain.record_step."""

    @pytest.mark.parametrize(
        "banned_action",
        ["urllib", "requests", "cdp_runtime_evaluate", "js_click", "wm_settext"],
    )
    def test_rejects_banned_shortcut_actions(self, banned_action: str) -> None:
        chain = PurityReceiptChain()
        with pytest.raises(InputPurityViolation):
            chain.record_step(banned_action, backend="win32_sendinput")
        assert len(chain.to_dict().get("steps", [])) == 0

    @pytest.mark.parametrize(
        "banned_backend",
        ["cdp", "mock", "wm_settext", "api"],
    )
    def test_rejects_banned_backends(self, banned_backend: str) -> None:
        chain = PurityReceiptChain()
        with pytest.raises(InputPurityViolation):
            chain.record_step("mouse_click", backend=banned_backend, x=100, y=100)
        assert len(chain.to_dict().get("steps", [])) == 0

    @pytest.mark.parametrize(
        "action",
        ["mouse_move", "mouse_click", "mouse_scroll", "key_press", "key_type"],
    )
    @pytest.mark.parametrize(
        "backend",
        ["win32_sendinput", "uinput", "xdotool_xtest"],
    )
    def test_accepts_genuine_os_hardware_primitives(
        self, action: str, backend: str
    ) -> None:
        chain = PurityReceiptChain()
        step = chain.record_step(
            action,
            backend=backend,
            x=120,
            y=240,
            text="ok" if action == "key_type" else None,
            delta_y=-120 if action == "mouse_scroll" else None,
        )
        assert step.action == action
        assert step.backend == backend
        assert chain.verify_chain() is True

    def test_to_hardware_input_events_maps_key_type_for_gate(self) -> None:
        chain = PurityReceiptChain()
        chain.record_step("mouse_move", backend="win32_sendinput", x=50, y=60)
        chain.record_step("key_type", backend="win32_sendinput", text="cc0")

        events = chain.to_hardware_input_events()
        assert len(events) == 2
        assert all(ev.get("action") != "key_type" for ev in events)
        assert any(ev.get("action") == "key_press" for ev in events)

        verdict = verify_input_purity(
            {
                "hardware_input_events": events,
                "pre_capture_sha256": "a" * 64,
                "post_capture_sha256": "b" * 64,
                "pixel_delta": 142.0,
            }
        )
        assert verdict.ok is True
        assert verdict.hardware_event_count == 2


class TestPurityReceiptChainTamperDetection:
    """SHA-256 hash-chain integrity and tamper detection."""

    def _build_multi_step_chain(self) -> PurityReceiptChain:
        chain = PurityReceiptChain()
        chain.record_step("mouse_move", backend="win32_sendinput", x=100, y=150)
        chain.record_step("mouse_click", backend="win32_sendinput", x=100, y=150)
        chain.record_step("mouse_scroll", backend="win32_sendinput", delta_y=-240)
        chain.record_step("key_type", backend="win32_sendinput", text="asset.bin")
        chain.record_step("key_press", backend="win32_sendinput", text="Enter")
        return chain

    def test_valid_multi_step_chain_verifies_and_round_trips(self) -> None:
        chain = self._build_multi_step_chain()
        assert chain.verify_chain() is True

        payload = chain.to_dict()
        restored = PurityReceiptChain.from_dict(payload)
        assert restored.verify_chain() is True
        assert restored.to_dict() == payload

    def test_tampering_action_raises_tamper_error(self) -> None:
        payload = self._build_multi_step_chain().to_dict()
        payload["steps"][1]["action"] = "js_click"
        with pytest.raises(PurityChainTamperError):
            PurityReceiptChain.from_dict(payload)

    def test_tampering_x_coordinate_raises_tamper_error(self) -> None:
        payload = self._build_multi_step_chain().to_dict()
        payload["steps"][0]["x"] = 999
        with pytest.raises(PurityChainTamperError):
            PurityReceiptChain.from_dict(payload)

    def test_tampering_y_coordinate_raises_tamper_error(self) -> None:
        payload = self._build_multi_step_chain().to_dict()
        payload["steps"][1]["y"] = 888
        with pytest.raises(PurityChainTamperError):
            PurityReceiptChain.from_dict(payload)

    def test_tampering_prev_hash_raises_tamper_error(self) -> None:
        payload = self._build_multi_step_chain().to_dict()
        payload["steps"][2]["prev_hash"] = "0" * 64
        with pytest.raises(PurityChainTamperError):
            PurityReceiptChain.from_dict(payload)


class TestHudFrameRendererAndPrivacyRail:
    """PNG output validity and Hard Privacy Rail capture directory enforcement."""

    def test_render_hud_frame_png_emits_valid_distinct_pngs(
        self, tmp_path: Path
    ) -> None:
        frame_pre = tmp_path / "pre.png"
        frame_post = tmp_path / "post.png"

        meta_pre = render_hud_frame_png(
            frame_pre,
            width=320,
            height=180,
            cursor_x=80,
            cursor_y=60,
            action="mouse_move",
            step_index=0,
            click_ripple=False,
        )
        meta_post = render_hud_frame_png(
            frame_post,
            width=320,
            height=180,
            cursor_x=220,
            cursor_y=120,
            action="mouse_click",
            keystroke_badge="CLICK",
            step_index=1,
            click_ripple=True,
        )

        for path, meta in ((frame_pre, meta_pre), (frame_post, meta_post)):
            raw = path.read_bytes()
            assert raw.startswith(PNG_MAGIC)
            assert len(raw) > 200
            # Parse IHDR chunk: 8-byte sig + 4-byte length + 4-byte "IHDR" + width + height
            assert raw[12:16] == b"IHDR"
            width, height = struct.unpack(">II", raw[16:24])
            assert (width, height) == (320, 180)
            assert meta["width"] == 320
            assert meta["height"] == 180
            assert meta["bytes"] == len(raw)
            assert meta["sha256"] == hashlib.sha256(raw).hexdigest()

        assert meta_pre["sha256"] != meta_post["sha256"]

    def test_validate_capture_dir_accepts_external_tmp_path(
        self, tmp_path: Path
    ) -> None:
        cap_dir = tmp_path / "private_captures"
        resolved = validate_capture_dir(cap_dir)
        assert resolved == cap_dir.resolve()

    def test_validate_capture_dir_allows_gitignored_ops_captures_and_rejects_tracked_or_non_ops(
        self, tmp_path: Path
    ) -> None:
        fake_repo = tmp_path / "repo"
        fake_repo.mkdir()
        subprocess.run(
            ["git", "init"],
            cwd=fake_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        (fake_repo / ".gitignore").write_text(".ops/captures/\n", encoding="utf-8")
        tracked_dir = fake_repo / "assets" / "captures"
        tracked_dir.mkdir(parents=True)
        tracked_file = tracked_dir / "keep.txt"
        tracked_file.write_text("tracked", encoding="utf-8")
        subprocess.run(
            ["git", "add", ".gitignore", "assets/captures/keep.txt"],
            cwd=fake_repo,
            check=True,
            capture_output=True,
            text=True,
        )

        # Allowed: git-ignored .ops/captures/... inside repo
        ops_captures = fake_repo / ".ops" / "captures" / "browser_hardware_proof"
        assert validate_capture_dir(ops_captures, repo_root=fake_repo) == ops_captures.resolve()

        # Rejected: non-.ops/captures directory inside git repo
        with pytest.raises(PrivatePathViolationError):
            validate_capture_dir(fake_repo / "docs" / "screenshots", repo_root=fake_repo)

        # Rejected: git-tracked directory inside git repo
        with pytest.raises(PrivatePathViolationError):
            validate_capture_dir(tracked_dir, repo_root=fake_repo)


class TestEndToEndProofAndCliWiring:
    """End-to-end proof execution, receipt verification, and CLI surface checks."""

    def test_run_browser_hardware_proof_and_verify_receipt(
        self, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "downloads"
        captures_dir = tmp_path / "captures"
        receipt_path = tmp_path / "receipts" / "browser_hardware_proof.json"

        receipt = run_browser_hardware_proof(
            url="http://127.0.0.1/cc0-fixture",
            seat_mode="desktop2_sendinput",
            output_dir=output_dir,
            captures_dir=captures_dir,
            receipt_path=receipt_path,
        )

        assert receipt_path.is_file()
        stored = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert stored["claimed_local_jev"] is False
        assert stored["jev_execution_mode"] == "hosted_api"
        assert receipt["claimed_local_jev"] is False
        assert receipt["jev_execution_mode"] == "hosted_api"

        # Non-zero CC0 asset with matching SHA-256
        asset_meta = stored["downloaded_asset"]
        asset_path = Path(asset_meta["path"])
        assert asset_path.is_file()
        asset_bytes = asset_path.read_bytes()
        assert len(asset_bytes) > 0
        assert asset_meta["bytes"] == len(asset_bytes)
        assert asset_meta["sha256"] == hashlib.sha256(asset_bytes).hexdigest()

        # Distinct pre/post captures and positive pixel delta
        assert stored["pre_capture_sha256"] != stored["post_capture_sha256"]
        assert stored["pixel_delta"] > 0

        # Both standalone verifiers pass
        purity = verify_input_purity(stored)
        assert purity.ok is True
        verified = verify_proof_receipt(receipt_path)
        assert verified["ok"] is True

    def test_cli_gh_browser_proof_help_exposes_expected_flags(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus", "gh-browser-proof", "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        combined = proc.stdout + "\n" + proc.stderr
        assert "--seat-mode" in combined
        assert "--verify-receipt" in combined

    def test_fractalpus_commands_discovery_and_live_dispatch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        discovered = discover_commands()
        assert "gh-browser-proof" in discovered
        spec = get_command_spec("gh-browser-proof")
        assert spec is not None
        assert spec.name == "gh-browser-proof"
        assert spec.passthrough is True
        assert spec.handler is not None
        assert spec.dispatch is not None

        # Verify --help through the discovered CommandSpec.handler
        help_rc = spec.handler(argparse.Namespace(gh_browser_proof_args=["--help"]))
        help_captured = capsys.readouterr()
        assert help_rc == 0
        assert "--seat-mode" in help_captured.out
        assert "--verify-receipt" in help_captured.out

        # Run a live proof and verify its receipt via fractalpus.commands dispatch
        output_dir = tmp_path / "downloads"
        captures_dir = tmp_path / "captures"
        receipt_path = tmp_path / "receipts" / "proof.json"

        run_rc = spec.handler(
            argparse.Namespace(
                gh_browser_proof_args=[
                    "--url",
                    "http://127.0.0.1/cc0-fixture",
                    "--seat-mode",
                    "desktop2_sendinput",
                    "--output-dir",
                    str(output_dir),
                    "--captures-dir",
                    str(captures_dir),
                    "--receipt-path",
                    str(receipt_path),
                    "--json",
                ]
            )
        )
        run_captured = capsys.readouterr()
        assert run_rc == 0, f"stderr={run_captured.err}"
        run_payload = json.loads(run_captured.out)
        assert run_payload["claimed_local_jev"] is False
        assert run_payload["jev_execution_mode"] == "hosted_api"
        assert receipt_path.is_file()

        verify_rc = spec.handler(
            argparse.Namespace(
                gh_browser_proof_args=[
                    "--verify-receipt",
                    str(receipt_path),
                    "--json",
                ]
            )
        )
        verify_captured = capsys.readouterr()
        assert verify_rc == 0, f"stderr={verify_captured.err}"
        verify_payload = json.loads(verify_captured.out)
        assert verify_payload["ok"] is True
        assert fractalpus.commands.get_command_spec("gh-browser-proof") is spec
