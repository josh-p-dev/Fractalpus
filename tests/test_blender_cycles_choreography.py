"""Behavioral tests for P18-2 (#4998): Blender Cycles Fight Choreography & CLI.

Covers:
1. Hardware-only action sequence across all 3 storyboard shots.
2. Canon Law 1 Hard-Ban Gate (fail-closed on banned commands/payloads/backends/zero delta).
3. OS Headroom Concurrency (zero invented caps, throttles on low RAM/VRAM/high CPU/rate-limit).
4. Hard Privacy Rail (captures strictly inside .ops/captures/, rejects escapes).
5. Packed Jev Grounding + Shot-to-Shot Coherence + PurityReceiptChain (dry_run honesty).
6. Live CLI Command Entrypoint (`gh-blender-choreography` discovery, --probe-headroom, --dry-run).
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.commands import discover_commands
from fractalpus.commands import gh_blender_choreography_cmd as cli_mod
from fractalpus.ghost_hands.crucibles.blender_cycles_choreography import (
    BlenderChoreographyReceipt,
    ChoreographyShot,
    HardwareActionStep,
    OSHeadroomBudget,
    ShotCoherenceReceipt,
    build_hardware_action_plan,
    compute_os_headroom_concurrency,
    default_fight_choreography_shots,
    enforce_canon_law_1_blender_gate,
    resolve_blender_capture_dir,
    run_blender_cycles_choreography,
    verify_shot_coherence,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    VALID_HARDWARE_ACTIONS,
    VALID_OS_HARDWARE_BACKENDS,
    InputPurityViolationError,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _make_png(rgb: tuple[int, int, int], width: int = 8, height: int = 8) -> bytes:
    """Create a valid minimal RGB PNG byte buffer."""
    r, g, b = rgb
    raw_row = b"\x00" + bytes([r, g, b]) * width
    raw = raw_row * height

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# 1. Hardware-only action sequence
# ---------------------------------------------------------------------------


def test_default_fight_choreography_shots_returns_three_shots() -> None:
    shots = default_fight_choreography_shots()
    assert len(shots) == 3
    assert all(isinstance(s, ChoreographyShot) for s in shots)
    shot_ids = [s.shot_id for s in shots]
    assert len(set(shot_ids)) == 3


def test_build_hardware_action_plan_only_uses_valid_backends_and_actions() -> None:
    shots = default_fight_choreography_shots()
    plan = build_hardware_action_plan(shots, input_backend="win32_sendinput")
    assert len(plan) >= len(shots)
    assert all(isinstance(step, HardwareActionStep) for step in plan)
    for step in plan:
        assert step.input_backend in VALID_OS_HARDWARE_BACKENDS
        assert step.action_kind in VALID_HARDWARE_ACTIONS
    covered_shots = {step.shot_id for step in plan}
    assert {s.shot_id for s in shots}.issubset(covered_shots)


# ---------------------------------------------------------------------------
# 2. Canon Law 1 Hard-Ban Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"command": "blender --background --python render.py"},
        {"command": "--python script.py"},
        {"payload": "import bpy; bpy.ops.render.render()"},
        {"payload": "WM_SETTEXT payload injection"},
        {"input_backend": "cdp_eval"},
        {"input_backend": "bpy_script"},
    ],
)
def test_enforce_canon_law_1_blender_gate_blocks_banned_inputs(kwargs: dict[str, object]) -> None:
    before = _make_png((10, 20, 30))
    after = _make_png((200, 100, 50))
    base: dict[str, object] = {
        "input_backend": "win32_sendinput",
        "action_kind": next(iter(VALID_HARDWARE_ACTIONS)),
        "before_png": before,
        "after_png": after,
    }
    base.update(kwargs)
    with pytest.raises(InputPurityViolationError):
        enforce_canon_law_1_blender_gate(**base)  # type: ignore[arg-type]


def test_enforce_canon_law_1_blender_gate_blocks_zero_pixel_delta() -> None:
    same = _make_png((42, 42, 42))
    with pytest.raises(InputPurityViolationError):
        enforce_canon_law_1_blender_gate(
            input_backend="win32_sendinput",
            action_kind=next(iter(VALID_HARDWARE_ACTIONS)),
            before_png=same,
            after_png=same,
        )


def test_enforce_canon_law_1_blender_gate_passes_valid_hardware_action() -> None:
    before = _make_png((0, 0, 0))
    after = _make_png((255, 255, 255))
    res = enforce_canon_law_1_blender_gate(
        input_backend="win32_sendinput",
        action_kind=next(iter(VALID_HARDWARE_ACTIONS)),
        before_png=before,
        after_png=after,
    )
    assert res.passed is True


# ---------------------------------------------------------------------------
# 3. OS Headroom Concurrency (Zero Invented Caps)
# ---------------------------------------------------------------------------


def test_compute_os_headroom_concurrency_scales_without_invented_cap() -> None:
    budget = compute_os_headroom_concurrency(
        64,
        ram_available_mb=65536.0,
        cpu_load_pct=0.0,
        gpu_vram_available_mb=32768.0,
    )
    assert isinstance(budget, OSHeadroomBudget)
    assert budget.effective_concurrency == 64


def test_compute_os_headroom_concurrency_throttles_on_resource_pressure() -> None:
    low_ram = compute_os_headroom_concurrency(
        16,
        ram_available_mb=512.0,
        cpu_load_pct=10.0,
        gpu_vram_available_mb=8192.0,
    )
    assert low_ram.effective_concurrency < 16

    low_vram = compute_os_headroom_concurrency(
        16,
        ram_available_mb=32768.0,
        cpu_load_pct=10.0,
        gpu_vram_available_mb=256.0,
    )
    assert low_vram.effective_concurrency < 16

    high_cpu = compute_os_headroom_concurrency(
        16,
        ram_available_mb=32768.0,
        cpu_load_pct=98.0,
        gpu_vram_available_mb=16384.0,
    )
    assert high_cpu.effective_concurrency < 16

    rate_limited = compute_os_headroom_concurrency(
        16,
        ram_available_mb=32768.0,
        cpu_load_pct=10.0,
        gpu_vram_available_mb=16384.0,
        rate_limited=True,
    )
    assert rate_limited.effective_concurrency < 16

    retry_after = compute_os_headroom_concurrency(
        16,
        ram_available_mb=32768.0,
        cpu_load_pct=10.0,
        gpu_vram_available_mb=16384.0,
        retry_after_s=5.0,
    )
    assert retry_after.effective_concurrency < 16


# ---------------------------------------------------------------------------
# 4. Hard Privacy Rail
# ---------------------------------------------------------------------------


def test_resolve_blender_capture_dir_stays_inside_ops_captures(tmp_path: Path) -> None:
    capture_dir = resolve_blender_capture_dir(repo_root=tmp_path, run_id="unit-run-1")
    expected_root = (tmp_path / ".ops" / "captures").resolve()
    assert expected_root in capture_dir.resolve().parents or capture_dir.resolve() == expected_root


def test_resolve_blender_capture_dir_rejects_path_escape(tmp_path: Path) -> None:
    with pytest.raises((PrivatePathViolationError, ValueError)):
        resolve_blender_capture_dir(repo_root=tmp_path, run_id="../../escape")


# ---------------------------------------------------------------------------
# 5. Packed Jev Grounding + Shot-to-Shot Coherence + PurityReceiptChain
# ---------------------------------------------------------------------------


def test_run_blender_cycles_choreography_dry_run_receipts_and_honesty(tmp_path: Path) -> None:
    receipt = run_blender_cycles_choreography(
        repo_root=tmp_path,
        run_id="dry-run-test",
        dry_run=True,
        ram_available_mb=32768.0,
        cpu_load_pct=10.0,
        gpu_vram_available_mb=16384.0,
    )
    assert isinstance(receipt, BlenderChoreographyReceipt)
    assert receipt.purity_chain_verified is True
    assert receipt.live_verified is False
    assert receipt.jev_model_id == HOSTED_JEV_MODEL_ID

    captures_root = (tmp_path / ".ops" / "captures").resolve()
    assert len(receipt.coherence_receipts) == len(default_fight_choreography_shots())
    for scr in receipt.coherence_receipts:
        assert isinstance(scr, ShotCoherenceReceipt)
        render_path = Path(scr.render_path).resolve()
        assert render_path.exists()
        assert captures_root in render_path.parents


def test_verify_shot_coherence_returns_receipt(tmp_path: Path) -> None:
    prev_png = _make_png((10, 10, 10))
    curr_png = _make_png((200, 120, 60))
    render_file = tmp_path / "shot_02.png"
    render_file.write_bytes(curr_png)

    coherence = verify_shot_coherence(
        prev_png,
        curr_png,
        shot_id="shot_02",
        prev_shot_id="shot_01",
        render_path=render_file,
    )
    assert isinstance(coherence, ShotCoherenceReceipt)
    assert coherence.shot_id == "shot_02"
    assert coherence.prev_shot_id == "shot_01"


# ---------------------------------------------------------------------------
# 6. Live CLI Command Entrypoint
# ---------------------------------------------------------------------------


def test_cli_discovers_gh_blender_choreography() -> None:
    commands = discover_commands()
    assert "gh-blender-choreography" in commands
    assert cli_mod.COMMAND_SPEC.name == "gh-blender-choreography"


def test_cli_probe_headroom_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli_mod.main(["--probe-headroom", "--json"])
    assert code == 0
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert isinstance(payload, dict)
    assert "effective_concurrency" in payload


def test_cli_dry_run_json(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    out_file = tmp_path / "receipt.json"
    code = cli_mod.main(
        ["--dry-run", "--shots", "3", "--output", str(out_file), "--json"]
    )
    assert code == 0
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert payload.get("purity_chain_verified") is True
