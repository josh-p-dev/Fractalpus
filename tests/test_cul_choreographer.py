"""Behavioral tests for fractalpus.ghost_hands.choreographer."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.choreographer import (
    ALLOWED_CAPTURE_JPEG_QUALITIES,
    HUMAN_HANDOFF_REQUIRED,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    ChoreographyLaneSpec,
    ChoreographyPlan,
    GhostTraceStep,
    GhostTraceV2,
    MultiAppChoreographer,
    compute_dynamic_concurrency,
    read_private_artifact,
    validate_capture_spec,
    validate_native_executable_path,
    validate_private_dir,
    write_ghost_trace_v2,
    write_private_artifact,
)
from fractalpus.ghost_hands.errors import PermissionDeniedError
from fractalpus.ghost_hands.grounding_cascade import (
    AXNode,
    EXECUTION_KIND_HOSTED_JEV,
    EXECUTION_KIND_LOCAL,
    GroundingReceipt,
    GroundingTarget,
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    TieredGroundingCascade,
    decode_image_rgb,
    parse_dense_ui_regions,
    redact_sensitive_regions,
    resolve_tier0_axtree,
    resolve_tier1_visual_local,
    resolve_tier2_hosted_jev,
    run_grounding_benchmark,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    encode_png_rgb,
    load_png_rgb,
    redact_png_regions,
)
from fractalpus.ghost_hands.pool_scheduler import (
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    probe_live_host_headroom,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ProceduralCerebellumCompiler,
)


def test_dag_ordering_and_sha256_private_artifact_handoff(tmp_path: Path) -> None:
    """DAG executes producer before consumer and verifies SHA-256 without clipboard."""
    order: list[str] = []
    received_payload: dict[str, object] = {}

    plan = ChoreographyPlan(
        plan_id="dag-handoff",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="producer",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="read_text",
                target="draft.txt",
                produces_artifact="handoff.json",
            ),
            ChoreographyLaneSpec(
                lane_id="consumer",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://example.test",
                action="read_text",
                target="#result",
                depends_on=("producer",),
                consumes_artifacts=("handoff.json",),
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def producer_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, object]:
        order.append(lane.lane_id)
        return {"text": "verified-handoff", "seq": 42}

    def consumer_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, object]:
        order.append(lane.lane_id)
        received_payload.update(consumed)
        return {"ok": True, "seen": consumed["handoff.json"]}

    report = choreographer.run(
        plan,
        executors={"producer": producer_exec, "consumer": consumer_exec},
    )

    assert report.clipboard_used is False
    assert report.status == "SUCCEEDED"
    assert order == ["producer", "consumer"]
    assert received_payload["handoff.json"] == {"text": "verified-handoff", "seq": 42}

    meta = report.artifacts["handoff.json"]
    verified = read_private_artifact(
        tmp_path / ".ops" / "artifacts",
        "handoff.json",
        expected_sha256=meta["sha256"],
    )
    assert verified == {"text": "verified-handoff", "seq": 42}

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        read_private_artifact(
            tmp_path / ".ops" / "artifacts",
            "handoff.json",
            expected_sha256="0" * 64,
        )


def test_parallel_independent_heterogeneous_lanes_barrier(tmp_path: Path) -> None:
    """Independent desktop_hdesk and browser_tab_group lanes run concurrently."""
    barrier = threading.Barrier(2, timeout=5.0)
    entered: list[str] = []
    lock = threading.Lock()

    plan = ChoreographyPlan(
        plan_id="parallel-lanes",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="desktop_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/calc",
                action="read_text",
                target="Calc",
            ),
            ChoreographyLaneSpec(
                lane_id="browser_lane",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://example.test",
                action="read_text",
                target="body",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def barrier_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, str]:
        with lock:
            entered.append(lane.lane_id)
        barrier.wait()
        return {"lane": lane.lane_id}

    report = choreographer.run(plan, default_executor=barrier_exec)

    assert report.status == "SUCCEEDED"
    assert set(entered) == {"desktop_lane", "browser_lane"}
    assert report.lane_results["desktop_lane"].status == "SUCCEEDED"
    assert report.lane_results["browser_lane"].status == "SUCCEEDED"


def test_tier_b_single_lane_pause_isolates_sibling_and_skips_dependent(
    tmp_path: Path,
) -> None:
    """Tier-B lane pauses with HUMAN_HANDOFF_REQUIRED; sibling succeeds; dependent skips."""
    ran: list[str] = []

    plan = ChoreographyPlan(
        plan_id="tier-b-pause",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="tier_b_lane",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://shop.example.test",
                action="submit_payment",
                target="https://shop.example.test/checkout",
            ),
            ChoreographyLaneSpec(
                lane_id="dependent_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/receipt",
                action="read_text",
                target="receipt.txt",
                depends_on=("tier_b_lane",),
            ),
            ChoreographyLaneSpec(
                lane_id="sibling_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/notes",
                action="read_text",
                target="notes.txt",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def record_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, str]:
        ran.append(lane.lane_id)
        return {"ran": lane.lane_id}

    report = choreographer.run(plan, default_executor=record_exec)

    assert report.lane_results["tier_b_lane"].status == HUMAN_HANDOFF_REQUIRED
    assert report.lane_results["dependent_lane"].status == "SKIPPED"
    assert report.lane_results["sibling_lane"].status == "SUCCEEDED"
    assert ran == ["sibling_lane"]


def test_msix_and_symlink_executable_guard_fails_closed(tmp_path: Path) -> None:
    """MSIX/WindowsApps paths and symlinks/junctions are rejected fail-closed."""
    with pytest.raises(PermissionDeniedError):
        validate_native_executable_path(
            r"C:\Program Files\WindowsApps\Example.App_1.0\app.exe"
        )

    real_exe = tmp_path / "real_tool.exe"
    real_exe.write_bytes(b"MZ")
    assert validate_native_executable_path(real_exe) == real_exe.resolve()

    link_exe = tmp_path / "link_tool.exe"
    try:
        os.symlink(real_exe, link_exe)
    except OSError:
        pytest.skip("OS does not permit creating symlinks without elevation")

    with pytest.raises(PermissionDeniedError):
        validate_native_executable_path(link_exe)


def test_kill_switch_halts_fail_closed_with_zero_lane_execution(
    tmp_path: Path,
) -> None:
    """Engaged .ops/ghost_hands_kill_switch halts before executing any lane."""
    kill_switch = tmp_path / ".ops" / "ghost_hands_kill_switch"
    kill_switch.parent.mkdir(parents=True, exist_ok=True)
    kill_switch.write_text("STOP\n", encoding="utf-8")

    called = False

    def fail_if_called(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> None:
        nonlocal called
        called = True

    plan = ChoreographyPlan(
        plan_id="kill-switch-test",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="only_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="read_text",
                target="file.txt",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        kill_switch_path=kill_switch,
    )
    report = choreographer.run(plan, default_executor=fail_if_called)

    assert report.status == "HALTED_KILL_SWITCH"
    assert report.kill_switch_engaged is True
    assert called is False
    assert report.lane_results == {}


def test_ghost_trace_v2_provenance_separation_and_compiler_integration() -> None:
    """Synthetic traces are rejected when require_live_provenance=True; live accepted."""
    compiler = ProceduralCerebellumCompiler(min_support=1)

    synthetic_trace = GhostTraceV2(
        trace_id="trace-synth",
        plan_id="plan-1",
        provenance=PROVENANCE_SYNTHETIC,
    )
    synthetic_trace.record_step(
        lane_id="desk",
        modality="desktop",
        action="invoke",
        target="Save",
    )

    with pytest.raises(ValueError, match="provenance"):
        synthetic_trace.export_for_cerebellum_compiler(
            compiler,
            require_live_provenance=True,
        )

    live_trace = GhostTraceV2(
        trace_id="trace-live",
        plan_id="plan-1",
        provenance=PROVENANCE_LIVE,
    )
    live_trace.record_step(
        lane_id="desk",
        modality="desktop",
        action="invoke",
        target="Save",
    )
    live_trace.record_step(
        lane_id="web",
        modality="browser",
        action="assert_dom",
        target="https://example.test/done",
        params={"selector": "#ok"},
    )

    trajectory = live_trace.export_for_cerebellum_compiler(
        compiler,
        require_live_provenance=True,
    )
    assert trajectory.provenance == PROVENANCE_LIVE
    assert trajectory.verified is True
    assert len(trajectory.steps) == 2

    compiled = compiler.compile_trajectories([trajectory])
    assert compiled is not None


def test_privacy_rail_and_jpeg_capture_policy(tmp_path: Path) -> None:
    """Privacy rail rejects tracked public dirs and bad format/quality; accepts private JPEG q75/q80."""
    for quality in ALLOWED_CAPTURE_JPEG_QUALITIES:
        resolved = validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=quality,
        )
        assert resolved == (tmp_path / ".ops" / "captures").resolve()

    with pytest.raises(PermissionDeniedError):
        validate_capture_spec(
            tmp_path / "assets" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=80,
        )

    with pytest.raises(ValueError, match="JPEG"):
        validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="png",
            quality=80,
        )

    with pytest.raises(ValueError, match="quality"):
        validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=95,
        )


def test_dynamic_concurrency_reads_live_host_headroom() -> None:
    """Dynamic concurrency derives from live host headroom without hardcoded caps."""
    live = probe_live_host_headroom()
    result = compute_dynamic_concurrency(live)
    assert result["recommended_lanes"] >= 1
    assert result["headroom"] == live

    # High synthetic headroom scales freely without hitting MAX_DESKTOPS/MAX_TABS caps.
    huge = compute_dynamic_concurrency(
        {"cpu_count": 64, "ram_available_bytes": 64 * 1024 * 1024 * 1024}
    )
    assert huge["recommended_lanes"] == 64


def test_cli_verify_plan_json() -> None:
    """CLI self-probe exits 0 with valid JSON and honesty_label == 'unit_verified'."""
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.ghost_hands.choreographer", "--verify-plan", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["honesty_label"] == "unit_verified"


def test_artifact_dir_privacy_rail_blocks_tracked_public_dirs(tmp_path: Path) -> None:
    """Hard privacy rail refuses artifact_dir inside tracked public dirs."""
    with pytest.raises(PermissionDeniedError):
        validate_private_dir(tmp_path / "docs" / "artifacts", repo_root=tmp_path)

    with pytest.raises(PermissionDeniedError):
        write_private_artifact(
            tmp_path / "fractalpus" / "artifacts",
            "leak.json",
            {"secret": "nope"},
            repo_root=tmp_path,
        )

    plan = ChoreographyPlan(
        plan_id="bad-artifact-dir",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="only",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="inspect",
            ),
        ),
    )
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "tests" / "artifacts",
    )
    with pytest.raises(PermissionDeniedError):
        choreographer.run(plan)


def test_cli_modality_preserved_and_atomic_trace_writer(tmp_path: Path) -> None:
    """CLI lanes emit modality='cli' and write_ghost_trace_v2 round-trips cleanly."""
    plan = ChoreographyPlan(
        plan_id="cli-modality",
        provenance=PROVENANCE_LIVE,
        lanes=(
            ChoreographyLaneSpec(
                lane_id="cli_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="cli://local/status",
                action="inspect",
                target="status",
            ),
            ChoreographyLaneSpec(
                lane_id="meta_cli_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/tool",
                action="inspect",
                target="check",
                metadata={"modality": "cli"},
            ),
        ),
    )
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )
    report = choreographer.run(plan)
    assert report.status == "SUCCEEDED"
    assert {step.modality for step in report.trace.steps} == {"cli"}

    trace_path = tmp_path / ".ops" / "ghost_trace_v2_live.json"
    meta = write_ghost_trace_v2(report.trace, trace_path, repo_root=tmp_path)
    assert meta["provenance"] == PROVENANCE_LIVE
    assert meta["step_count"] == 2
    loaded = GhostTraceV2.from_dict(json.loads(trace_path.read_text(encoding="utf-8")))
    traj = loaded.export_for_cerebellum_compiler(require_live_provenance=True)
    assert traj.provenance == PROVENANCE_LIVE
    assert len(traj.steps) == 2

    with pytest.raises(PermissionDeniedError):
        write_ghost_trace_v2(
            report.trace,
            tmp_path / "docs" / "ghost_trace.json",
            repo_root=tmp_path,
        )


# ---------------------------------------------------------------------------
# Synthetic image helpers (strictly programmatic in-memory buffers)
# ---------------------------------------------------------------------------


def _make_solid_rgb(
    width: int,
    height: int,
    color: tuple[int, int, int] = (230, 234, 240),
) -> bytearray:
    return bytearray(bytes(color) * (width * height))


def _paint_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    stride = width * 3
    row = bytes(color) * max(0, min(width, x + w) - max(0, x))
    for py in range(max(0, y), min(height, y + h)):
        off = py * stride + max(0, x) * 3
        buf[off : off + len(row)] = row


def _pixel_at(rgb: bytes, width: int, x: int, y: int) -> tuple[int, int, int]:
    off = (y * width + x) * 3
    return (rgb[off], rgb[off + 1], rgb[off + 2])


def _encode_bmp_rgb(
    width: int,
    height: int,
    rgb: bytes,
    *,
    bit_count: int = 24,
    top_down: bool = False,
) -> bytes:
    """Encode packed RGB into an uncompressed 24-bit or 32-bit BMP in pure stdlib."""
    bpp = bit_count // 8
    row_stride = ((width * bpp) + 3) & ~3
    pad_len = row_stride - width * bpp
    pixel_data = bytearray()
    for out_row in range(height):
        src_y = out_row if top_down else (height - 1 - out_row)
        src_off = src_y * width * 3
        for x in range(width):
            r = rgb[src_off + x * 3]
            g = rgb[src_off + x * 3 + 1]
            b = rgb[src_off + x * 3 + 2]
            if bpp == 3:
                pixel_data.extend((b, g, r))
            else:
                pixel_data.extend((b, g, r, 255))
        if pad_len:
            pixel_data.extend(b"\x00" * pad_len)

    dib_header = struct.pack(
        "<IiiHHIIIIII",
        40,
        width,
        -height if top_down else height,
        1,
        bit_count,
        0,
        len(pixel_data),
        2835,
        2835,
        0,
        0,
    )
    pixel_offset = 14 + len(dib_header)
    file_size = pixel_offset + len(pixel_data)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, pixel_offset)
    return file_header + dib_header + bytes(pixel_data)


def _draw_synthetic_icon(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int = 24,
) -> None:
    """Draw a high-contrast asymmetric icon whose dHash survives translation."""
    _paint_rect(buf, width, height, x, y, size, size, (38, 82, 164))
    _paint_rect(buf, width, height, x + 4, y + 4, 6, size - 8, (248, 250, 255))
    _paint_rect(buf, width, height, x + 13, y + 4, 7, 6, (250, 196, 64))


# ---------------------------------------------------------------------------
# 1. GhostTraceStep.grounding_receipt roundtrip & legacy compatibility
# ---------------------------------------------------------------------------


def test_ghost_trace_step_grounding_receipt_roundtrip_and_legacy_compat() -> None:
    receipt = GroundingReceipt(
        tier_used=TIER_1_VISUAL_LOCAL,
        latency_ms=4.25,
        hit=True,
        confidence=0.88,
        bbox=(12, 24, 32, 32),
        center=(28, 40),
        fallback_reason="axtree_empty",
        cost_usd_est=0.0,
        execution_kind=EXECUTION_KIND_LOCAL,
        candidate_count=5,
    )

    step = GhostTraceStep(
        step_id="step-1",
        lane_id="desktop_lane",
        modality="desktop",
        action="invoke",
        target="Save",
        timestamp=1234.5,
        grounding_receipt=receipt.to_dict(),
    )
    serialized = step.to_dict()
    restored = GhostTraceStep.from_dict(serialized)
    assert restored.grounding_receipt == receipt.to_dict()
    assert GroundingReceipt.from_dict(restored.grounding_receipt) == receipt

    traj_step = restored.to_trajectory_step(step_index=3)
    assert traj_step.metadata["grounding_receipt"] == receipt.to_dict()

    # Legacy JSON dict without "grounding_receipt" stays backwards-compatible.
    legacy = {
        "step_id": "legacy-1",
        "lane_id": "browser_lane",
        "modality": "browser",
        "action": "assert_dom",
        "target": "https://example.test",
        "params": {"selector": "#ok"},
        "timestamp": 100.0,
        "status": "SUCCEEDED",
        "provenance": PROVENANCE_SYNTHETIC,
    }
    legacy_step = GhostTraceStep.from_dict(legacy)
    assert legacy_step.grounding_receipt is None
    legacy_traj = legacy_step.to_trajectory_step(step_index=0)
    assert "grounding_receipt" not in legacy_traj.metadata


# ---------------------------------------------------------------------------
# 2. MultiAppChoreographer grounding cascade wiring
# ---------------------------------------------------------------------------


def test_choreographer_resolve_step_grounding_and_run_receipt_recording(
    tmp_path: Path,
) -> None:
    width, height = 160, 100
    buf = _make_solid_rgb(width, height)
    _draw_synthetic_icon(buf, width, height, 80, 40, size=24)
    _paint_rect(buf, width, height, 4, 4, 24, 16, (210, 40, 40))
    canvas_png = encode_png_rgb(width, height, bytes(buf))

    captured_images: list[bytes] = []

    def fake_hosted_vision(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, object]:
        captured_images.append(image_bytes)
        return {
            "hit": True,
            "bbox": (80, 40, 24, 24),
            "confidence": 0.93,
            "jev_call_id": "jev_test_choreo_01",
            "input_tokens": 250,
            "output_tokens": 0,
            "model_id": model_id,
        }

    cascade = TieredGroundingCascade(vision_handler=fake_hosted_vision)
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        grounding_cascade=cascade,
    )

    # Direct resolve_step_grounding executes Tier 0 -> Tier 1 -> Tier 2.
    ax_target = GroundingTarget(
        target_id="btn-save",
        role="button",
        name="Save",
        structural_path="window/toolbar/save",
    )
    r0 = choreographer.resolve_step_grounding(
        ax_target,
        ax_nodes=[
            AXNode(
                node_id="n1",
                role="button",
                name="Save",
                structural_path="window/toolbar/save",
                bbox=(10, 12, 60, 24),
            )
        ],
    )
    assert r0.tier_used == TIER_0_AXTREE
    assert r0.hit is True
    assert r0.cost_usd_est == 0.0

    # Tier 0 miss + no visual signature -> escalates through Tier 1 to Tier 2.
    drift_target = GroundingTarget(
        target_id="drift-target",
        role="button",
        name="MissingButton",
        visual_hint="blue icon",
        sensitive_regions=((4, 4, 24, 16),),
    )
    r2 = choreographer.resolve_step_grounding(
        drift_target,
        ax_nodes=[],
        image_bytes=canvas_png,
    )
    assert r2.tier_used == TIER_2_HOSTED_JEV
    assert r2.hit is True
    assert r2.execution_kind == EXECUTION_KIND_HOSTED_JEV
    assert r2.model_id == HOSTED_JEV_MODEL_ID
    assert r2.redacted_regions_count == 1
    assert captured_images

    # run() records grounding_receipt from lane.context["grounding_target"] and executor output.
    exec_receipt = GroundingReceipt(
        tier_used=TIER_0_AXTREE,
        latency_ms=0.5,
        hit=True,
        confidence=1.0,
        bbox=(1, 2, 30, 20),
        center=(16, 12),
    ).to_dict()

    plan = ChoreographyPlan(
        plan_id="grounding-run",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="context_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/canvas",
                action="inspect",
                target="Save",
                context={
                    "grounding_target": ax_target,
                    "ax_nodes": [
                        AXNode(
                            node_id="n1",
                            role="button",
                            name="Save",
                            structural_path="window/toolbar/save",
                            bbox=(10, 12, 60, 24),
                        )
                    ],
                },
            ),
            ChoreographyLaneSpec(
                lane_id="executor_lane",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://example.test",
                action="read_dom",
                target="#submit",
            ),
        ),
    )

    report = choreographer.run(
        plan,
        executors={
            "executor_lane": lambda _lane, _consumed: {
                "ok": True,
                "grounding_receipt": exec_receipt,
            }
        },
    )
    assert report.status == "SUCCEEDED"
    steps_by_lane = {s.lane_id: s for s in report.trace.steps}
    assert steps_by_lane["context_lane"].grounding_receipt is not None
    assert steps_by_lane["context_lane"].grounding_receipt["tier_used"] == TIER_0_AXTREE
    assert steps_by_lane["context_lane"].grounding_receipt["hit"] is True
    assert steps_by_lane["executor_lane"].grounding_receipt == exec_receipt


# ---------------------------------------------------------------------------
# 3. fractalpus.ghost_hands.grounding_cascade core behaviors
# ---------------------------------------------------------------------------


def test_decode_image_rgb_png_and_bmp_variants() -> None:
    width, height = 7, 5  # Odd width exercises 4-byte BMP row padding.
    buf = _make_solid_rgb(width, height, (120, 130, 140))
    _paint_rect(buf, width, height, 0, 0, 2, 2, (255, 10, 20))
    _paint_rect(buf, width, height, 5, 3, 2, 2, (15, 220, 80))
    expected = bytes(buf)

    png_bytes = encode_png_rgb(width, height, expected)
    bmp24_bottom_up = _encode_bmp_rgb(width, height, expected, bit_count=24, top_down=False)
    bmp32_top_down = _encode_bmp_rgb(width, height, expected, bit_count=32, top_down=True)

    for label, payload in (
        ("png", png_bytes),
        ("bmp24_bottom_up", bmp24_bottom_up),
        ("bmp32_top_down", bmp32_top_down),
    ):
        dec_w, dec_h, dec_rgb = decode_image_rgb(payload)
        assert (dec_w, dec_h) == (width, height), label
        assert dec_rgb == expected, label


def test_redact_sensitive_regions_masks_rgb_pixels_png_and_bmp() -> None:
    width, height = 24, 16
    buf = _make_solid_rgb(width, height, (100, 160, 210))
    _paint_rect(buf, width, height, 4, 3, 8, 6, (250, 50, 40))
    raw_rgb = bytes(buf)

    for payload in (
        encode_png_rgb(width, height, raw_rgb),
        _encode_bmp_rgb(width, height, raw_rgb, bit_count=24, top_down=False),
    ):
        redacted_png, count = redact_sensitive_regions(payload, [(4, 3, 8, 6)])
        assert count == 1
        out_w, out_h, out_rgb = load_png_rgb(redacted_png, force_stdlib=True)
        assert (out_w, out_h) == (width, height)
        for y in range(3, 9):
            for x in range(4, 12):
                assert _pixel_at(out_rgb, width, x, y) == (0, 0, 0)
        assert _pixel_at(out_rgb, width, 0, 0) == (100, 160, 210)
        assert _pixel_at(out_rgb, width, 20, 12) == (100, 160, 210)


def test_resolve_tier0_axtree_hits_skips_disabled_and_explains_misses() -> None:
    target = GroundingTarget(
        target_id="apply-btn",
        role="button",
        name="Apply",
        structural_path="dialog/footer/apply",
    )

    empty_receipt = resolve_tier0_axtree(target, [])
    assert empty_receipt.hit is False
    assert empty_receipt.fallback_reason == "axtree_empty"
    assert empty_receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert empty_receipt.cost_usd_est == 0.0

    disabled_only = [
        AXNode(
            node_id="d1",
            role="button",
            name="Apply",
            structural_path="dialog/footer/apply",
            bbox=(10, 20, 50, 24),
            enabled=False,
        )
    ]
    miss_receipt = resolve_tier0_axtree(target, disabled_only)
    assert miss_receipt.hit is False
    assert miss_receipt.fallback_reason == "axtree_selector_miss"
    assert miss_receipt.cost_usd_est == 0.0

    mixed_nodes = disabled_only + [
        AXNode(
            node_id="e1",
            role="button",
            name="Apply",
            structural_path="dialog/footer/apply",
            bbox=(80, 120, 64, 28),
            enabled=True,
        )
    ]
    hit_receipt = resolve_tier0_axtree(target, mixed_nodes)
    assert hit_receipt.hit is True
    assert hit_receipt.tier_used == TIER_0_AXTREE
    assert hit_receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert hit_receipt.cost_usd_est == 0.0
    assert hit_receipt.latency_ms < 15.0
    assert hit_receipt.bbox == (80, 120, 64, 28)
    assert hit_receipt.center == (112, 134)


def test_tier1_visual_local_matches_shifted_synthetic_icon_at_zero_cost() -> None:
    width, height = 240, 140
    base_buf = _make_solid_rgb(width, height)
    _draw_synthetic_icon(base_buf, width, height, 20, 20, size=24)
    base_png = encode_png_rgb(width, height, bytes(base_buf))

    base_candidates = parse_dense_ui_regions(base_png)
    assert base_candidates, "Expected synthetic icon to produce at least one candidate"
    ref_cand = base_candidates[0]

    # Translate the icon significantly (positional drift) with a distractor.
    shifted_x, shifted_y = 148, 86
    shifted_buf = _make_solid_rgb(width, height)
    _draw_synthetic_icon(shifted_buf, width, height, shifted_x, shifted_y, size=24)
    _paint_rect(shifted_buf, width, height, 30, 86, 24, 24, (190, 60, 60))
    shifted_png = encode_png_rgb(width, height, bytes(shifted_buf))

    target = GroundingTarget(
        target_id="shifted-icon",
        expected_bbox=(20, 20, 24, 24),
        expected_dhash=ref_cand.dhash_64,
        relative_anchor=(32 / width, 32 / height),
    )
    receipt = resolve_tier1_visual_local(target, shifted_png)
    assert receipt.hit is True
    assert receipt.tier_used == TIER_1_VISUAL_LOCAL
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert receipt.cost_usd_est == 0.0
    assert receipt.center is not None
    assert shifted_x <= receipt.center[0] <= shifted_x + 24
    assert shifted_y <= receipt.center[1] <= shifted_y + 24


def test_tier2_hosted_jev_redacts_before_handler_and_uses_ssot_pricing() -> None:
    width, height = 100, 60
    buf = _make_solid_rgb(width, height, (200, 210, 220))
    sensitive = (10, 12, 30, 14)
    _paint_rect(buf, width, height, *sensitive, (255, 0, 128))
    src_png = encode_png_rgb(width, height, bytes(buf))

    seen_payloads: list[bytes] = []
    in_tok = 400
    out_tok = 25

    def handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, object]:
        seen_payloads.append(image_bytes)
        return {
            "hit": True,
            "bbox": (55, 20, 24, 24),
            "confidence": 0.94,
            "jev_call_id": "jev_verified_call_42",
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "model_id": model_id,
        }

    target = GroundingTarget(
        target_id="secret-form-btn",
        visual_hint="submit button",
        sensitive_regions=(sensitive,),
    )
    receipt = resolve_tier2_hosted_jev(target, src_png, vision_handler=handler)

    assert len(seen_payloads) == 1
    sent_w, sent_h, sent_rgb = load_png_rgb(seen_payloads[0], force_stdlib=True)
    assert (sent_w, sent_h) == (width, height)
    assert _pixel_at(sent_rgb, width, 15, 16) == (0, 0, 0)
    assert _pixel_at(sent_rgb, width, 0, 0) == (200, 210, 220)

    assert receipt.tier_used == TIER_2_HOSTED_JEV
    assert receipt.execution_kind == EXECUTION_KIND_HOSTED_JEV
    assert receipt.model_id == HOSTED_JEV_MODEL_ID
    assert receipt.jev_call_id == "jev_verified_call_42"
    assert receipt.redacted_regions_count == 1
    expected_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
    assert expected_cost is not None
    assert receipt.cost_usd_est == pytest.approx(expected_cost)


def test_run_grounding_benchmark_proves_cascade_beats_single_tier_baselines() -> None:
    report = run_grounding_benchmark()
    pure_ax = report["pure_axtree"]
    pure_vis = report["pure_vision"]
    tiered = report["tiered_cascade"]

    assert tiered["hit_rate"] > pure_ax["hit_rate"]
    assert tiered["total_cost_usd_est"] < pure_vis["total_cost_usd_est"]
    assert tiered["avg_latency_ms"] < pure_vis["avg_latency_ms"]
    assert all(report["proof"].values())


# ---------------------------------------------------------------------------
# 4. fractalpus.ghost_hands.jev_vision_pyramid redaction & locate()
# ---------------------------------------------------------------------------


def test_redact_png_regions_and_pyramid_locate_mask_before_ask_pack() -> None:
    width, height = 64, 48
    buf = _make_solid_rgb(width, height, (90, 140, 200))
    secret_box = (8, 8, 20, 16)
    _paint_rect(buf, width, height, *secret_box, (240, 30, 30))
    raw_png = encode_png_rgb(width, height, bytes(buf))

    unchanged, zero_count = redact_png_regions(raw_png, None)
    assert unchanged == raw_png
    assert zero_count == 0

    redacted, red_count = redact_png_regions(raw_png, [secret_box], force_stdlib=True)
    assert red_count == 1
    rw, rh, r_rgb = load_png_rgb(redacted, force_stdlib=True)
    assert (rw, rh) == (width, height)
    assert _pixel_at(r_rgb, width, 12, 12) == (0, 0, 0)
    assert _pixel_at(r_rgb, width, 50, 36) == (90, 140, 200)

    seen_assets: list[bytes] = []

    def fake_ask_pack(
        state: dict[str, object],
        questions: list[dict[str, object]],
        **kwargs: object,
    ) -> dict[str, object]:
        assets = kwargs.get("assets") or {}
        assert isinstance(assets, dict)
        for asset in assets.values():
            seen_assets.append(base64.b64decode(asset["data_base64"]))
        answers = {q["id"]: 0.1 for q in questions}
        return {"answers": answers, "model": HOSTED_JEV_MODEL_ID}

    pyramid = JevVisualPyramid(
        ask_pack_fn=fake_ask_pack,
        coarse_grid=(1, 1),
        min_tile_side=0,
        default_budget=VisionSearchBudget(max_requests=4, max_tiles=4, max_cost_usd=0.10),
    )
    pyramid.locate(
        raw_png,
        "submit button",
        sensitive_regions=[secret_box],
        force_stdlib=True,
    )

    assert len(seen_assets) == 1
    aw, ah, a_rgb = load_png_rgb(seen_assets[0], force_stdlib=True)
    assert (aw, ah) == (width, height)
    assert _pixel_at(a_rgb, width, 12, 12) == (0, 0, 0)
    assert _pixel_at(a_rgb, width, 50, 36) == (90, 140, 200)
