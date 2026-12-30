"""Behavioral tests for Ghost Hands visual recovery loop & gh-recovery CLI."""

from __future__ import annotations

import argparse
import inspect
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import gh_recovery_cmd
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
    verify_input_purity,
)
from fractalpus.ghost_hands.visual_recovery import (
    DeoptRecoveryLoop,
    ModalInterruptDetector,
    PixelAssertionGate,
    RecoveryPolicy,
)
from fractalpus.ghost_hands.visual_recovery import modal_interrupt_detector as mid_mod
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _encode_png_rgb(width: int, height: int, pixels: list[list[tuple[int, int, int]]]) -> bytes:
    """Pure-stdlib RGB PNG encoder for deterministic behavioral screenshots."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        row = pixels[y]
        for x in range(width):
            r, g, b = row[x]
            raw.extend((r & 0xFF, g & 0xFF, b & 0xFF))

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_gui_frame(
    *,
    width: int = 160,
    height: int = 100,
    bg: tuple[int, int, int] = (24, 28, 36),
    rects: list[tuple[tuple[int, int, int, int], tuple[int, int, int]]] = (),
) -> bytes:
    pixels = [[bg for _ in range(width)] for _ in range(height)]
    for (rx, ry, rw, rh), color in rects:
        for y in range(max(0, ry), min(height, ry + rh)):
            for x in range(max(0, rx), min(width, rx + rw)):
                pixels[y][x] = color
    return _encode_png_rgb(width, height, pixels)


def test_end_to_end_modal_dismiss_reground_and_hardware_click() -> None:
    """Induce unexpected modal + displaced target; verify hardware-only recovery passes purity."""
    orig_roi = (16, 16, 36, 18)
    displaced_roi = (108, 68, 36, 18)
    modal_rect = (60, 14, 72, 46)
    dismiss_box = (118, 18, 10, 10)

    # Pre-action frame: target button at orig_roi.
    pre_png = _make_gui_frame(
        rects=[(orig_roi, (45, 110, 225))],
    )
    # Post-action frame: unexpected modal popped up; target was displaced to displaced_roi
    # while orig_roi still has the stale background/control unchanged enough to trigger anomaly.
    post_modal_png = _make_gui_frame(
        rects=[
            (orig_roi, (45, 110, 225)),
            (displaced_roi, (45, 110, 225)),
            (modal_rect, (220, 220, 225)),
            (dismiss_box, (215, 45, 45)),
        ],
    )
    # Frame after hardware click on modal dismiss button: modal gone, displaced target visible.
    after_dismiss_png = _make_gui_frame(
        rects=[
            (displaced_roi, (45, 110, 225)),
        ],
    )
    # Frame after hardware click on regrounded displaced target: button turns active green.
    after_click_png = _make_gui_frame(
        rects=[
            (displaced_roi, (35, 205, 90)),
        ],
    )

    state = {"modal_open": True, "clicked_displaced": False}
    executed_actions: list[dict[str, Any]] = []

    def fake_jev_transport(
        state_payload: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        model: str = MODEL_SLUG_JEV_1_16_0,
    ) -> dict[str, Any]:
        assert model == MODEL_SLUG_JEV_1_16_0
        assert "post_image_b64" in state_payload or "image_b64" in state_payload or len(state_payload) > 0
        if state["modal_open"]:
            return {
                "ok": True,
                "interrupted": True,
                "modal_kind": "error_modal",
                "confidence": 0.94,
                "dismiss_box_px": list(dismiss_box),
                "cost_usd": 0.0004,
                "reason": "Blocking error modal detected over workspace.",
            }
        return {
            "ok": True,
            "interrupted": False,
            "modal_kind": "none",
            "confidence": 0.98,
            "dismiss_box_px": None,
            "cost_usd": 0.0002,
            "reason": "No blocking modal present.",
        }

    def capture_frame() -> bytes:
        if state["modal_open"]:
            return post_modal_png
        if state["clicked_displaced"]:
            return after_click_png
        return after_dismiss_png

    def hardware_executor(action_spec: dict[str, Any]) -> dict[str, Any]:
        executed_actions.append(dict(action_spec))
        kind = action_spec.get("kind") or action_spec.get("action")
        if kind == "mouse_click":
            x, y = int(action_spec["x"]), int(action_spec["y"])
            dx, dy, dw, dh = dismiss_box
            if dx <= x <= dx + dw and dy <= y <= dy + dh:
                state["modal_open"] = False
            tx, ty, tw, th = displaced_roi
            if not state["modal_open"] and tx <= x <= tx + tw and ty <= y <= ty + th:
                state["clicked_displaced"] = True
            return {
                "hardware_events": [
                    {
                        "action": "mouse_move",
                        "backend": "win32_sendinput",
                        "x": x,
                        "y": y,
                    },
                    {
                        "action": "mouse_click",
                        "backend": "win32_sendinput",
                        "x": x,
                        "y": y,
                        "button": "left",
                    },
                ]
            }
        return {
            "hardware_events": [
                {
                    "action": "key_press",
                    "backend": "win32_sendinput",
                    "key": "Escape",
                }
            ]
        }

    def reground_target(frame_bytes: bytes, query: str) -> dict[str, Any]:
        assert query == "Submit Order button"
        tx, ty, tw, th = displaced_roi
        return {
            "click_xy": (tx + tw // 2, ty + th // 2),
            "roi": displaced_roi,
        }

    gate = PixelAssertionGate()
    detector = ModalInterruptDetector(jev_transport=fake_jev_transport)
    loop = DeoptRecoveryLoop(
        pixel_gate=gate,
        modal_detector=detector,
        policy=RecoveryPolicy(
            max_recovery_cycles=3,
            enable_modal_dismiss=True,
            enable_reground=True,
            escape_key_fallback=True,
            verify_input_purity=True,
        ),
    )

    result = loop.recover(
        pre_png=pre_png,
        post_png=post_modal_png,
        capture_frame=capture_frame,
        hardware_executor=hardware_executor,
        reground_target=reground_target,
        target_query="Submit Order button",
        target_roi=orig_roi,
    )

    assert result.recovered is True
    assert result.initial_verdict.ok is False
    assert result.final_verdict.ok is True
    assert result.cycles_used >= 1
    assert len(result.steps) >= 2
    assert state["modal_open"] is False
    assert state["clicked_displaced"] is True
    assert result.input_purity_verdict is not None
    assert result.input_purity_verdict.ok is True
    assert result.input_purity_verdict.exit_code == 0

    # Double-check the emitted receipt directly through Canon Law 1 gate.
    direct_verdict = verify_input_purity(result.receipt)
    assert direct_verdict.ok is True
    assert direct_verdict.exit_code == 0


def test_cli_gh_recovery_live_entrypoint_visual_and_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke gh_recovery_cmd CLI parser & handler end-to-end with real PNGs and receipts."""
    pre_path = tmp_path / "pre.png"
    post_path = tmp_path / "post.png"
    out_receipt_path = tmp_path / "out_verdict.json"

    roi = (20, 20, 40, 20)
    pre_path.write_bytes(_make_gui_frame(rects=[(roi, (40, 90, 210))]))
    post_path.write_bytes(_make_gui_frame(rects=[(roi, (40, 210, 90))]))

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    gh_recovery_cmd.COMMAND_SPEC.register_parser(subparsers)

    # 1) Visual assertion + modal check + JSON + out-receipt
    args = parser.parse_args(
        [
            "gh-recovery",
            "--pre-image",
            str(pre_path),
            "--post-image",
            str(post_path),
            "--roi",
            "20,20,40,20",
            "--redact",
            "0,0,16,16",
            "--check-modal",
            "--target-query",
            "Confirm button",
            "--out-receipt",
            str(out_receipt_path),
            "--json",
        ]
    )
    rc = gh_recovery_cmd.COMMAND_SPEC.handler(args)
    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["mode"] == "visual_assertion"
    assert payload["pixel_assertion"]["anomaly_state"] == "passed"
    assert payload["pixel_assertion"]["target_roi_changed_ratio"] > 0.0
    assert payload["modal_interrupt"] is not None
    assert payload["modal_interrupt"]["model_id"] == MODEL_SLUG_JEV_1_16_0
    assert payload["modal_interrupt"]["execution_kind"] == "hosted_jev"
    assert out_receipt_path.is_file()

    # 2) Valid hardware receipt verification -> exit code 0
    valid_receipt = tmp_path / "valid_receipt.json"
    valid_receipt.write_text(
        json.dumps(
            {
                "ok": True,
                "hardware_input_events": [
                    {"action": "mouse_move", "backend": "win32_sendinput", "x": 40, "y": 30},
                    {"action": "mouse_click", "backend": "win32_sendinput", "x": 40, "y": 30},
                ],
                "pre_capture_sha256": payload["pixel_assertion"]["pre_capture_sha256"],
                "post_capture_sha256": payload["pixel_assertion"]["post_capture_sha256"],
                "pixel_delta": payload["pixel_assertion"]["full_frame_changed_ratio"],
            }
        ),
        encoding="utf-8",
    )
    args_valid = parser.parse_args(["gh-recovery", "--receipt", str(valid_receipt), "--json"])
    rc_valid = gh_recovery_cmd.COMMAND_SPEC.handler(args_valid)
    out_valid = json.loads(capsys.readouterr().out)
    assert rc_valid == 0
    assert out_valid["ok"] is True
    assert out_valid["exit_code"] == 0

    # 3) Banned shortcut receipt verification -> exit code 3
    bad_receipt = tmp_path / "bad_receipt.json"
    bad_receipt.write_text(
        json.dumps(
            {
                "ok": True,
                "command": "blender --background scene.blend",
                "hardware_input_events": [
                    {"action": "mouse_click", "backend": "cli", "x": 10, "y": 10},
                ],
                "pre_capture_sha256": "aaa",
                "post_capture_sha256": "bbb",
                "pixel_delta": 0.1,
            }
        ),
        encoding="utf-8",
    )
    args_bad = parser.parse_args(["gh-recovery", "--receipt", str(bad_receipt), "--json"])
    rc_bad = gh_recovery_cmd.COMMAND_SPEC.handler(args_bad)
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == INPUT_PURITY_EXIT_CODE
    assert out_bad["ok"] is False
    assert out_bad["exit_code"] == INPUT_PURITY_EXIT_CODE


@pytest.mark.parametrize(
    "bad_exec_payload",
    [
        {
            "hardware_events": [{"action": "mouse_click", "backend": "win32_sendinput", "x": 50, "y": 50}],
            "shortcut": "WM_SETTEXT",
        },
        {
            "hardware_events": [{"action": "mouse_click", "backend": "win32_sendinput", "x": 50, "y": 50}],
            "cdp_call": "Runtime.evaluate",
        },
        {
            "hardware_events": [{"action": "mouse_click", "backend": "win32_sendinput", "x": 50, "y": 50}],
            "command": "blender --background render.blend",
        },
        {
            "hardware_events": [{"action": "mouse_click", "backend": "cli", "x": 50, "y": 50}],
        },
        {
            "hardware_events": [{"action": "mouse_click", "backend": "mock", "x": 50, "y": 50}],
        },
    ],
)
def test_canon_law_1_banned_shortcut_or_backend_raises_exit_3(
    bad_exec_payload: dict[str, Any],
) -> None:
    """Any banned shortcut or non-hardware backend must fail closed with InputPurityViolation (exit 3)."""
    roi = (20, 20, 40, 20)
    pre_png = _make_gui_frame(rects=[(roi, (40, 100, 220))])
    # Zero delta initially so recovery loop triggers.
    post_png = pre_png
    after_png = _make_gui_frame(rects=[(roi, (40, 220, 90))])

    def no_modal_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "interrupted": False,
            "modal_kind": "none",
            "confidence": 0.99,
            "dismiss_box_px": None,
            "cost_usd": 0.0001,
        }

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(),
        modal_detector=ModalInterruptDetector(jev_transport=no_modal_transport),
        policy=RecoveryPolicy(max_recovery_cycles=1, verify_input_purity=True),
    )

    with pytest.raises(InputPurityViolation) as exc_info:
        loop.recover(
            pre_png=pre_png,
            post_png=post_png,
            capture_frame=lambda: after_png,
            hardware_executor=lambda _spec: bad_exec_payload,
            reground_target=lambda _frame, _q: {"click_xy": (40, 30), "roi": roi},
            target_query="Save",
            target_roi=roi,
        )
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE


def test_canon_law_1_zero_pixel_delta_after_recovery_raises_exit_3() -> None:
    """If recovery hardware action produces zero pixel delta, Canon Law 1 fails closed (exit 3)."""
    roi = (20, 20, 40, 20)
    static_png = _make_gui_frame(rects=[(roi, (40, 100, 220))])

    def no_modal_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "interrupted": False,
            "modal_kind": "none",
            "confidence": 0.99,
            "dismiss_box_px": None,
            "cost_usd": 0.0001,
        }

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(),
        modal_detector=ModalInterruptDetector(jev_transport=no_modal_transport),
        policy=RecoveryPolicy(max_recovery_cycles=1, verify_input_purity=True),
    )

    with pytest.raises(InputPurityViolation) as exc_info:
        loop.recover(
            pre_png=static_png,
            post_png=static_png,
            capture_frame=lambda: static_png,
            hardware_executor=lambda _spec: {
                "hardware_events": [
                    {"action": "mouse_click", "backend": "win32_sendinput", "x": 40, "y": 30}
                ]
            },
            reground_target=lambda _frame, _q: {"click_xy": (40, 30), "roi": roi},
            target_query="Save",
            target_roi=roi,
        )
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE


def test_hosted_jev_honesty_and_canonical_slug_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify modal_interrupt_detector uses MODEL_SLUG_JEV_1_16_0 and fails closed honestly."""
    source = inspect.getsource(mid_mod)
    assert "MODEL_SLUG_JEV_1_16_0" in source
    assert '"jev-1.16.0"' not in source
    assert "'jev-1.16.0'" not in source

    # Simulate unconfigured hosted Jev by clearing API keys and forcing ask_s1_pack error/unavailable.
    for env_key in ("JEV_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    def unconfigured_s1_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "JEV_API_KEY not configured",
            "hosted_jev_available": False,
            "cost_usd": 0.0,
        }

    monkeypatch.setattr(mid_mod, "ask_s1_pack", unconfigured_s1_pack)

    frame = _make_gui_frame(rects=[((20, 20, 40, 20), (100, 120, 140))])
    detector = ModalInterruptDetector()
    verdict = detector.detect(frame, sensitive_regions=[(0, 0, 12, 12)], context_hint="Save dialog")

    assert verdict.hosted_jev_available is False
    assert verdict.execution_kind == "hosted_jev"
    assert verdict.model_id == MODEL_SLUG_JEV_1_16_0
    assert verdict.interrupted is False
    assert verdict.modal_kind == "none"
    assert verdict.cost_usd == 0.0


def test_live_fractalpus_cli_main_and_discover_commands_gh_recovery(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke scripts.fractalpus_cli.main(['gh-recovery', ...]) and discover_commands()."""
    from fractalpus.commands import discover_commands
    from scripts.fractalpus_cli import main as cli_main

    discovered = discover_commands()
    assert "gh-recovery" in discovered
    assert discovered["gh-recovery"].group == "ghost-hands"

    pre_path = tmp_path / "cli_pre.png"
    post_path = tmp_path / "cli_post.png"
    roi = (24, 24, 32, 16)
    pre_path.write_bytes(_make_gui_frame(rects=[(roi, (45, 95, 220))]))
    post_path.write_bytes(_make_gui_frame(rects=[(roi, (45, 220, 95))]))

    rc = cli_main(
        [
            "gh-recovery",
            "--pre-image",
            str(pre_path),
            "--post-image",
            str(post_path),
            "--roi",
            "24,24,32,16",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    assert out["mode"] == "visual_assertion"
    assert out["pixel_assertion"]["anomaly_state"] == "passed"
    assert out["pixel_assertion"]["target_roi_changed_ratio"] > 0.0

