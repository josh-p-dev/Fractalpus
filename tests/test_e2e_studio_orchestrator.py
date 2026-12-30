"""Behavioral tests for the Autonomous E2E Multi-Seat Studio Composition Orchestrator.

Covers:
1. Full 4-stage pipeline orchestration, SHA-256 artifact handoffs, PurityReceiptChain,
   and Honesty Ladder invariants.
2. Canon Law 1 hard-ban enforcement (fail-closed) across orchestrator and CLI.
3. Tampered, reordered, and truncated PurityReceiptChain fail-closed verification.
4. Dynamic OS headroom seat sizing with zero invented caps.
5. Hard Privacy Rail enforcement rejecting paths inside git worktrees.
6. Live ``fractalpus.commands.gh_e2e_studio_cmd`` CLI entrypoint invocation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import struct
import tempfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import gh_e2e_studio_cmd
from fractalpus.ghost_hands.crucibles.e2e_studio_orchestrator import (
    INPUT_PURITY_EXIT_CODE,
    STAGE_BLENDER_CYCLES,
    STAGE_CC0_BROWSER,
    STAGE_FFMPEG_MUX,
    STAGE_REAPER_SCORE,
    STUDIO_STAGES,
    InputPurityViolationError,
    PrivatePathViolationError,
    StageActionSpec,
    StudioCompositionOrchestrator,
    plan_studio_composition,
    run_e2e_studio_orchestrator,
    verify_studio_orchestration_receipt,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.docker_seat_runtime import HostResourceTelemetry


def _make_minimal_png(rgb: tuple[int, int, int], width: int = 8, height: int = 8) -> bytes:
    """Build a valid minimal RGB PNG using Python stdlib zlib and struct."""
    r, g, b = rgb
    raw_rows = bytearray()
    row_pixels = bytes([r, g, b]) * width
    for _ in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        raw_rows.extend(row_pixels)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@pytest.fixture()
def private_out_dir() -> Path:
    """Provide a temporary directory strictly outside any git repository."""
    with tempfile.TemporaryDirectory(prefix="fractalpus_e2e_studio_test_") as td:
        yield Path(td)


# ---------------------------------------------------------------------------
# 1. Full 4-stage pipeline orchestration & Honesty Ladder
# ---------------------------------------------------------------------------


def test_full_four_stage_pipeline_orchestration(private_out_dir: Path) -> None:
    receipt = run_e2e_studio_orchestrator(output_dir=private_out_dir, base_display=100)

    # All 4 stages must complete
    stages = receipt["stages"]
    assert isinstance(stages, dict)
    required_stages = {
        STAGE_CC0_BROWSER,
        STAGE_BLENDER_CYCLES,
        STAGE_REAPER_SCORE,
        STAGE_FFMPEG_MUX,
    }
    assert required_stages <= set(stages)
    for stage_id in STUDIO_STAGES:
        assert stage_id in stages
    for stage_id, stage in stages.items():
        assert stage["stage_id"] == stage_id
        assert stage["status"] in {"completed", "ok", "passed"}
        assert len(stage["artifacts"]) >= 1

    # Deterministic SHA-256 artifact handoffs exist on disk and match recorded checksums
    for stage in stages.values():
        for art in stage["artifacts"]:
            art_path = Path(art["artifact_path"])
            assert art_path.is_file(), f"Missing artifact on disk: {art_path}"
            assert art["size_bytes"] == art_path.stat().st_size
            assert art["sha256"] == _sha256_file(art_path)

    # Unified PurityReceiptChain passes both low-level and orchestrator-level verifiers
    purity_chain = receipt["purity_receipt_chain"]
    chain_ok, chain_reason = verify_purity_receipt_chain(purity_chain)
    assert chain_ok is True, f"PurityReceiptChain failed: {chain_reason}"

    receipt_ok, receipt_reason = verify_studio_orchestration_receipt(receipt)
    assert receipt_ok is True, f"Receipt verification failed: {receipt_reason}"

    # Persisted receipt JSON file also verifies cleanly
    receipt_file = private_out_dir / "studio_orchestration_receipt.json"
    assert receipt_file.is_file()
    file_ok, file_reason = verify_studio_orchestration_receipt(receipt_file)
    assert file_ok is True, f"Persisted receipt verification failed: {file_reason}"

    # Honesty Ladder invariants
    assert receipt["verification_level"] == "unit_verified"
    assert receipt["live_verified"] is False
    assert receipt["unit_verified"] is True
    assert receipt["purity_chain_verified"] is True


# ---------------------------------------------------------------------------
# 2. Canon Law 1 hard-ban enforcement (fail-closed)
# ---------------------------------------------------------------------------


BANNED_SHORTCUTS: list[str] = [
    "blender --background --python script.py",
    "import bpy",
    "fluidsynth -ni font.sf2",
    "reaper -renderproject proj.rpp",
    "curl https://example.com/a.zip",
    "urllib.request.urlopen('https://example.com/a.zip')",
    "Runtime.evaluate",
    "WM_SETTEXT",
    "osc_bypass",
]


@pytest.mark.parametrize("banned_cmd", BANNED_SHORTCUTS)
def test_canon_law_1_banned_shortcuts_fail_closed(
    private_out_dir: Path,
    banned_cmd: str,
) -> None:
    before_png = _make_minimal_png((16, 32, 48))
    after_png = _make_minimal_png((200, 120, 40))

    bad_action = StageActionSpec(
        action_kind="mouse_click",
        input_backend="win32_sendinput",
        before_png=before_png,
        after_png=after_png,
        command=banned_cmd,
        payload={"target": banned_cmd},
    )

    orchestrator = StudioCompositionOrchestrator(
        output_dir=private_out_dir,
        base_display=100,
    )
    with pytest.raises(InputPurityViolationError):
        orchestrator.run(stage_actions={STAGE_CC0_BROWSER: [bad_action]})


def test_cli_returns_purity_exit_code_on_violation(
    private_out_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before_png = _make_minimal_png((10, 20, 30))
    after_png = _make_minimal_png((210, 220, 230))
    bad_action = StageActionSpec(
        action_kind="key_press",
        input_backend="x11_xtest",
        before_png=before_png,
        after_png=after_png,
        command="blender --background --python script.py",
    )

    def _run_with_banned_shortcut(**kwargs: Any) -> dict[str, Any]:
        orch = StudioCompositionOrchestrator(
            output_dir=kwargs.get("output_dir"),
            base_display=kwargs.get("base_display", 100),
        )
        return orch.run(stage_actions={STAGE_BLENDER_CYCLES: [bad_action]})

    monkeypatch.setattr(
        gh_e2e_studio_cmd,
        "run_e2e_studio_orchestrator",
        _run_with_banned_shortcut,
    )

    rc = gh_e2e_studio_cmd.main(["--run", "--output-dir", str(private_out_dir), "--json"])
    assert rc == INPUT_PURITY_EXIT_CODE == 3
    captured = capsys.readouterr()
    assert captured.out or captured.err


# ---------------------------------------------------------------------------
# 3. Tampered / reordered / truncated PurityReceiptChain fails closed
# ---------------------------------------------------------------------------


def test_tampered_reordered_truncated_purity_chain_fails_closed(
    private_out_dir: Path,
) -> None:
    receipt = run_e2e_studio_orchestrator(output_dir=private_out_dir, base_display=100)
    assert len(receipt["purity_receipt_chain"]["entries"]) >= 2

    # (a) Tamper with changed_ratio
    tampered_ratio = copy.deepcopy(receipt)
    tampered_ratio["purity_receipt_chain"]["entries"][0]["changed_ratio"] = 0.123456
    ok_ratio, reason_ratio = verify_studio_orchestration_receipt(tampered_ratio)
    assert ok_ratio is False
    assert isinstance(reason_ratio, str) and len(reason_ratio) > 0

    # (b) Tamper with after_sha256
    tampered_sha = copy.deepcopy(receipt)
    tampered_sha["purity_receipt_chain"]["entries"][0]["after_sha256"] = "f" * 64
    ok_sha, reason_sha = verify_studio_orchestration_receipt(tampered_sha)
    assert ok_sha is False
    assert isinstance(reason_sha, str) and len(reason_sha) > 0

    # (c) Reorder entries
    reordered = copy.deepcopy(receipt)
    entries = reordered["purity_receipt_chain"]["entries"]
    reordered["purity_receipt_chain"]["entries"] = [entries[-1], *entries[:-1]]
    ok_order, reason_order = verify_studio_orchestration_receipt(reordered)
    assert ok_order is False
    assert isinstance(reason_order, str) and len(reason_order) > 0

    # (d) Truncate entries
    truncated = copy.deepcopy(receipt)
    truncated["purity_receipt_chain"]["entries"] = truncated["purity_receipt_chain"]["entries"][:-1]
    ok_trunc, reason_trunc = verify_studio_orchestration_receipt(truncated)
    assert ok_trunc is False
    assert isinstance(reason_trunc, str) and len(reason_trunc) > 0


# ---------------------------------------------------------------------------
# 4. Dynamic OS headroom seat sizing (zero invented caps)
# ---------------------------------------------------------------------------


def test_dynamic_os_headroom_seat_sizing_scales_with_telemetry(
    private_out_dir: Path,
) -> None:
    small_telemetry = HostResourceTelemetry(
        docker_version="27.0.0",
        cpu_count=2,
        mem_total_bytes=2 * 1024**3,
        mem_available_bytes=512 * 1024**2,
        gpu_available=False,
        gpu_details=None,
    )
    large_telemetry = HostResourceTelemetry(
        docker_version="27.0.0",
        cpu_count=32,
        mem_total_bytes=128 * 1024**3,
        mem_available_bytes=64 * 1024**3,
        gpu_available=True,
        gpu_details="NVIDIA RTX",
    )

    small_plan = plan_studio_composition(
        output_dir=private_out_dir / "small",
        base_display=100,
        telemetry_override=small_telemetry,
    )
    large_plan = plan_studio_composition(
        output_dir=private_out_dir / "large",
        base_display=100,
        telemetry_override=large_telemetry,
    )

    small_seats = small_plan.dynamic_capacity["recommended_seats"]
    large_seats = large_plan.dynamic_capacity["recommended_seats"]
    assert small_seats > 0
    assert large_seats > small_seats
    # Verify no arbitrary low hardcoded cap (32 vCPU * 8 seats/vCPU = 256)
    assert large_seats >= 64


# ---------------------------------------------------------------------------
# 5. Hard Privacy Rail enforcement
# ---------------------------------------------------------------------------


def test_hard_privacy_rail_rejects_git_worktree_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    inside_git_dir = Path(__file__).resolve().parent / "_forbidden_privacy_test_out"

    with pytest.raises(PrivatePathViolationError):
        plan_studio_composition(output_dir=inside_git_dir, base_display=100)

    with pytest.raises(PrivatePathViolationError):
        run_e2e_studio_orchestrator(output_dir=inside_git_dir, base_display=100)

    rc = gh_e2e_studio_cmd.main(["--plan", "--output-dir", str(inside_git_dir), "--json"])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out or captured.err


# ---------------------------------------------------------------------------
# 6. Live fractalpus.commands CLI entrypoint invocation (gh-e2e-studio)
# ---------------------------------------------------------------------------


def test_cli_entrypoint_command_spec_and_live_invocations(
    private_out_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert gh_e2e_studio_cmd.COMMAND_SPEC.name == "gh-e2e-studio"

    # --probe-only --json
    rc_probe = gh_e2e_studio_cmd.main(["--probe-only", "--json"])
    assert rc_probe == 0
    probe_payload = json.loads(capsys.readouterr().out)
    assert isinstance(probe_payload, dict)

    # --plan --output-dir <out> --json
    rc_plan = gh_e2e_studio_cmd.main(
        ["--plan", "--output-dir", str(private_out_dir), "--json"]
    )
    assert rc_plan == 0
    plan_payload = json.loads(capsys.readouterr().out)
    assert isinstance(plan_payload, dict)
    assert "dynamic_capacity" in plan_payload
    assert "seat_allocations" in plan_payload

    # --run --output-dir <out> --json
    rc_run = gh_e2e_studio_cmd.main(
        ["--run", "--output-dir", str(private_out_dir), "--json"]
    )
    assert rc_run == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["purity_chain_verified"] is True
    assert run_payload["verification_level"] == "unit_verified"

    # --verify-chain <receipt_path> --json
    receipt_path = private_out_dir / "studio_orchestration_receipt.json"
    assert receipt_path.is_file()
    rc_verify = gh_e2e_studio_cmd.main(
        ["--verify-chain", str(receipt_path), "--json"]
    )
    assert rc_verify == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True
