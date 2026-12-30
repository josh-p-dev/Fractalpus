"""Real behavioral tests for live visual-motor self-correction & gh-visual-heal CLI."""

from __future__ import annotations

import argparse
import json
import struct
import zlib
from pathlib import Path

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT
from fractalpus.commands.gh_visual_heal_cmd import cmd_gh_visual_heal, register_parser
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.layout_drift_healer import WindowGeometry
from fractalpus.ghost_hands.live_visual_self_correction import (
    Box,
    InputPurityViolation,
    LiveVisualSelfCorrector,
    compute_live_headroom_batch_budget,
    diagnose_visual_mismatch,
    validate_hardware_backend,
)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png_bytes(
    width: int = 100,
    height: int = 80,
    fill_rgb: tuple[int, int, int] = (200, 200, 200),
    rects: tuple[tuple[int, int, int, int, tuple[int, int, int]], ...] = (),
) -> bytes:
    """Create a real RGB PNG byte buffer using only stdlib zlib + struct."""
    pixels = [[list(fill_rgb) for _ in range(width)] for _ in range(height)]
    for rx, ry, rw, rh, color in rects:
        for y in range(max(0, ry), min(height, ry + rh)):
            for x in range(max(0, rx), min(width, rx + rw)):
                pixels[y][x] = list(color)

    raw_rows = bytearray()
    for row in pixels:
        raw_rows.append(0)  # filter type 0 (None)
        for r, g, b in row:
            raw_rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def test_pixel_delta_diagnosis_modes() -> None:
    target = Box(10, 10, 24, 18)
    base = _make_png_bytes(100, 80, (210, 210, 210), ((10, 10, 24, 18, (40, 120, 220)),))

    # 1. Unchanged frame -> no_delta_stall
    diag_stall = diagnose_visual_mismatch(base, base, target)
    assert diag_stall.failure_mode == "no_delta_stall"

    # 2. Modal overlay covering center/UI -> unexpected_modal
    modal = _make_png_bytes(
        100,
        80,
        (210, 210, 210),
        ((15, 10, 70, 60, (20, 20, 30)),),
    )
    diag_modal = diagnose_visual_mismatch(base, modal, target)
    assert diag_modal.failure_mode == "unexpected_modal"

    # 3. Target ROI occluded (darkened) -> occlusion
    occluded = _make_png_bytes(100, 80, (210, 210, 210), ((10, 10, 24, 18, (5, 5, 5)),))
    diag_occ = diagnose_visual_mismatch(base, occluded, target, context_signals={"occluded": True})
    assert diag_occ.failure_mode == "occlusion"

    # 4. DPI shift -> dpi_shift
    w_pre = WindowGeometry(x=0, y=0, width=100, height=80, dpi_scale=1.0)
    w_post = WindowGeometry(x=0, y=0, width=100, height=80, dpi_scale=1.5)
    diag_dpi = diagnose_visual_mismatch(base, base, target, pre_window=w_pre, post_window=w_post)
    assert diag_dpi.failure_mode == "dpi_shift"
    assert diag_dpi.dpi_changed is True

    # 5. Window shifted -> layout_drift
    w_shift = WindowGeometry(x=20, y=15, width=100, height=80, dpi_scale=1.0)
    diag_shift = diagnose_visual_mismatch(base, base, target, pre_window=w_pre, post_window=w_shift)
    assert diag_shift.failure_mode == "layout_drift"
    assert diag_shift.window_shifted is True

    # 6. Genuine expected ROI change -> healthy
    changed = _make_png_bytes(100, 80, (210, 210, 210), ((10, 10, 24, 18, (220, 180, 40)),))
    diag_ok = diagnose_visual_mismatch(base, changed, target)
    assert diag_ok.failure_mode == "healthy"


def test_stage1_s0_deterministic_dpi_shift_convergence() -> None:
    target = Box(10, 10, 20, 16)
    pre_png = _make_png_bytes(100, 80, (220, 220, 220), ((10, 10, 20, 16, (30, 100, 200)),))
    converged_png = _make_png_bytes(100, 80, (220, 220, 220), ((15, 15, 25, 20, (50, 200, 90)),))

    w_pre = WindowGeometry(x=0, y=0, width=100, height=80, dpi_scale=1.0)
    w_post = WindowGeometry(x=0, y=0, width=100, height=80, dpi_scale=1.25)

    vision_called = False

    def fail_if_vision_called(**_kwargs):
        nonlocal vision_called
        vision_called = True
        raise AssertionError("Stage 1 S0 should not invoke hosted Vision")

    corrector = LiveVisualSelfCorrector(
        backend="sendinput",
        vision_transport=fail_if_vision_called,
        hardware_executor=lambda _ev: converged_png,
    )
    result = corrector.heal(
        pre_png=pre_png,
        post_png=pre_png,
        expected_box=target,
        pre_window=w_pre,
        post_window=w_post,
    )

    assert not vision_called
    assert result.status == "converged_s0"
    assert result.stage_used == "s0_deterministic"
    assert result.hosted_jev_reground is False
    assert result.cost_usd == 0.0
    assert result.exit_code == 0
    assert len(result.hardware_events) >= 2
    assert result.receipt_chain_head
    assert any(len(ev.trajectory) >= 2 for ev in result.hardware_events)


def test_stage2_hosted_jev_vision_modal_dismiss_and_reground() -> None:
    target = Box(10, 10, 20, 16)
    pre_png = _make_png_bytes(100, 80, (220, 220, 220), ((10, 10, 20, 16, (30, 100, 200)),))
    modal_png = _make_png_bytes(100, 80, (220, 220, 220), ((15, 10, 70, 60, (15, 15, 25)),))
    # Simulate genuine layout restructure (no modal) with a real pixel change on the re-grounded button
    healed_png = _make_png_bytes(100, 80, (220, 220, 220), ((15, 10, 70, 60, (15, 15, 25)), (55, 45, 20, 16, (40, 210, 80))))

    seen_calls: list[dict] = []

    def fake_vision(**kwargs):
        seen_calls.append(kwargs)
        return {
            "box": [55, 45, 20, 16],
            "dismiss_modal": True,
            "jev_receipt_id": "rcpt-test-jev-001",
            "input_tokens": 320,
            "output_tokens": 64,
        }

    corrector = LiveVisualSelfCorrector(
        backend="sendinput",
        vision_transport=fake_vision,
        hardware_executor=lambda _ev: healed_png,
        redaction_boxes=((0, 0, 10, 10),),
        live_vision=False,
    )
    result = corrector.heal(
        pre_png=pre_png,
        post_png=modal_png,
        expected_box=target,
        target_query="submit button",
    )

    assert len(seen_calls) == 1
    assert result.status == "converged_jev_vision"
    assert result.stage_used == "hosted_jev_vision"
    assert result.hosted_jev_reground is True
    assert result.cost_usd > 0.0
    assert result.exit_code == 0
    assert result.jev_provenance is not None
    assert result.jev_provenance.model_id == MODEL_SLUG_JEV_1_16_0
    assert result.jev_provenance.endpoint == HOSTED_JEV_ENDPOINT
    assert result.jev_provenance.execution_kind == "hosted_api"
    assert result.jev_provenance.hosted_jev_reground is True
    assert result.jev_provenance.jev_receipt_id == "rcpt-test-jev-001"
    assert result.jev_provenance.verification_level == "unit_verified"
    assert result.jev_provenance.redacted_regions_count == 1
    assert any(ev.action == "key_press" for ev in result.hardware_events)


@pytest.mark.parametrize("banned_backend", ["cdp", "wm_settext", "bpy"])
def test_banned_backends_rejected_fail_closed(banned_backend: str) -> None:
    with pytest.raises(InputPurityViolation) as exc_info:
        validate_hardware_backend(banned_backend)
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3

    pre_png = _make_png_bytes(64, 64, (180, 180, 180))
    with pytest.raises(InputPurityViolation) as heal_exc:
        corrector = LiveVisualSelfCorrector(backend=banned_backend)
        corrector.heal(pre_png=pre_png, post_png=pre_png, expected_box=Box(5, 5, 16, 16))
    assert heal_exc.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


@pytest.mark.parametrize("wall_text", ["Please solve CAPTCHA", "Enter MFA verification code", "Confirm payment of $49"])
def test_standing_authority_hard_wall_halts_with_zero_events_and_zero_vision(wall_text: str) -> None:
    pre_png = _make_png_bytes(64, 64, (180, 180, 180))
    vision_called = False

    def no_vision(**_kwargs):
        nonlocal vision_called
        vision_called = True
        raise AssertionError("Must not call Vision on hard wall")

    corrector = LiveVisualSelfCorrector(backend="sendinput", vision_transport=no_vision)
    result = corrector.heal(
        pre_png=pre_png,
        post_png=pre_png,
        expected_box=Box(5, 5, 16, 16),
        context_text=wall_text,
    )

    assert not vision_called
    assert result.status == "escalated_hard_wall"
    assert result.exit_code == 1
    assert result.hardware_events == ()
    assert result.hosted_jev_reground is False
    assert result.cost_usd == 0.0
    assert result.diagnosis.hard_wall_triggered is not None


def test_bounded_retries_fail_closed_on_persistent_drift() -> None:
    pre_png = _make_png_bytes(80, 60, (200, 200, 200), ((10, 10, 20, 15, (50, 100, 200)),))

    corrector = LiveVisualSelfCorrector(
        backend="sendinput",
        max_attempts_per_action=2,
        vision_transport=lambda **_kwargs: {"box": [10, 10, 20, 15], "jev_receipt_id": "rcpt-retry"},
        hardware_executor=lambda _ev: pre_png,  # pixel frame never changes
    )
    result = corrector.heal(
        pre_png=pre_png,
        post_png=pre_png,
        expected_box=Box(10, 10, 20, 15),
    )

    assert result.status == "escalated_max_retries"
    assert result.exit_code == 1
    assert result.attempts == 2


def test_cli_command_cell_invocation_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pre_path = tmp_path / "pre.png"
    post_path = tmp_path / "post.png"
    pre_path.write_bytes(_make_png_bytes(80, 60, (210, 210, 210), ((10, 10, 20, 16, (30, 80, 200)),)))
    post_path.write_bytes(_make_png_bytes(80, 60, (210, 210, 210), ((10, 10, 20, 16, (220, 190, 40)),)))

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # Healthy pre/post pair -> exit 0
    args_ok = parser.parse_args(
        [
            "gh-visual-heal",
            "--pre",
            str(pre_path),
            "--post",
            str(post_path),
            "--expected-box",
            "10,10,20,16",
            "--json",
        ]
    )
    assert cmd_gh_visual_heal(args_ok) == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["status"] == "healthy"

    # Banned backend -> exit 3
    args_bad = parser.parse_args(
        [
            "gh-visual-heal",
            "--pre",
            str(pre_path),
            "--post",
            str(post_path),
            "--expected-box",
            "10,10,20,16",
            "--backend",
            "cdp",
            "--json",
        ]
    )
    assert cmd_gh_visual_heal(args_bad) == INPUT_PURITY_EXIT_CODE == 3
    payload_bad = json.loads(capsys.readouterr().out)
    assert payload_bad["status"] == "rejected_purity_violation"

    # Scenario JSON -> exit 0
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(
        json.dumps(
            {
                "pre_png": str(pre_path),
                "post_png": str(post_path),
                "expected_box": [10, 10, 20, 16],
                "backend": "sendinput",
            }
        ),
        encoding="utf-8",
    )
    args_sc = parser.parse_args(["gh-visual-heal", "--scenario", str(scenario_path), "--json"])
    assert cmd_gh_visual_heal(args_sc) == 0
    payload_sc = json.loads(capsys.readouterr().out)
    assert payload_sc["status"] == "healthy"


def test_live_headroom_batch_budget_returns_positive_int() -> None:
    budget = compute_live_headroom_batch_budget(requested=4, per_item_ram_mb=16)
    assert isinstance(budget, int)
    assert budget >= 1
    assert budget <= 4


def test_live_commands_registry_discovers_and_executes_gh_visual_heal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.commands import discover_commands, register_all_commands

    registry = discover_commands()
    assert "gh-visual-heal" in registry

    pre = _make_png_bytes(80, 60, (210, 210, 210), ((10, 10, 20, 16, (30, 80, 200)),))
    post = _make_png_bytes(80, 60, (210, 210, 210), ((10, 10, 20, 16, (220, 190, 40)),))
    pre_path = tmp_path / "live_pre.png"
    post_path = tmp_path / "live_post.png"
    pre_path.write_bytes(pre)
    post_path.write_bytes(post)

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_all_commands(subparsers)

    args = parser.parse_args(
        [
            "gh-visual-heal",
            "--pre",
            str(pre_path),
            "--post",
            str(post_path),
            "--expected-box",
            "10,10,20,16",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "healthy"
    assert payload["exit_code"] == 0
