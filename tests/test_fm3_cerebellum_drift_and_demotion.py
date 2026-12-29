"""Behavioral & acceptance tests for Awakening FM-3 (#2143 + #2144, Epic #2209).

Covers:
1. #2143 Multi-Scale Visual-Anchor Ring ($0, <40ms) local drift self-healing:
   - >= 85% $0 local self-heal rate across 10 compiled playbooks under +/-15%
     layout shifts & DPI scale changes, latency < 40ms, 0 false-positive clicks.
   - Safe rejection of wrong distractors / broken siblings / ambiguous duplicates.
   - Hard Privacy Rail: zero raw frame bytes persisted, sensitive_redacted clears hashes.
   - Default wiring in GroundingCascadeDriftResolver, ProceduralCerebellumEngine,
     and CerebellumDagRunner BEFORE any hosted Jev Vision escalation.
2. #2144 UI-TARS-2 Hybrid GUI+CLI+FS Action-Space Demotion Compiler:
   - Default-ON demotion across 5 realistic multi-app developer workflows
     (IDE + terminal + browser) with zero manual flags.
   - >= 50% median replay latency reduction (reaching < 50ms steady-state).
   - >= 60% visual-drift escalation reduction under injected layout drift.
   - Exact preservation of {{param}} templates & SkillCondition postconditions.
   - Fail-closed Tier-B, destructive CLI/git, shell injection, path traversal,
     and secret-path blocking.
3. Combined #2143 + #2144 Default-Loop Integration via CerebellumAutoCompiler
   + CerebellumDagRunner under live layout drift.

All frames are synthesized in-memory (Hard Privacy Rail: zero real captures).
"""

from __future__ import annotations

import re
import statistics
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_HOSTED_JEV,
    TIER_2_HOSTED_JEV,
    GroundingReceipt,
)
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb
from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.cerebellum_compiler import (
    TIER_LOCAL_CODE,
    ActionSpaceDemotionCompiler,
    CerebellumAutoCompiler,
    CerebellumDagRunner,
    DemotionMatch,
    DemotionRule,
    demote_gui_trajectory,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    ActionTrajectory,
    CompiledPlaybook,
    DesktopAnchor,
    DriftSignal,
    GroundingCascadeDriftResolver,
    ProceduralCerebellumEngine,
    TrajectoryStep,
    compute_anchor_ring_fingerprints,
    match_anchor_ring_candidates,
    normalize_trajectory,
    resolve_local_anchor_ring_drift,
)


# ---------------------------------------------------------------------------
# In-Memory Synthetic Scene Helpers (Hard Privacy Rail: zero real captures)
# ---------------------------------------------------------------------------


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return
    stride = width * 3
    row = bytes(color) * (x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_distinct_glyph(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    pattern_id: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(2, size // 6)
    cell = max(2, (size - 2 * m) // 3)
    base_bits = (
        0b101100011,
        0b011010110,
        0b110001101,
        0b100111010,
        0b010101111,
        0b111010001,
        0b001111100,
        0b101011010,
        0b110110001,
        0b011100111,
    )
    mask = base_bits[pattern_id % len(base_bits)]
    for r in range(3):
        for c in range(3):
            if (mask >> (r * 3 + c)) & 1:
                _draw_rect(
                    buf,
                    width,
                    height,
                    x + m + c * cell,
                    y + m + r * cell,
                    cell,
                    cell,
                    fg,
                )


def _synth_toolbar_scene(
    width: int,
    height: int,
    *,
    target_xy: tuple[int, int],
    target_size: int,
    target_pattern: int,
    target_bg: tuple[int, int, int] = (34, 62, 120),
    target_fg: tuple[int, int, int] = (245, 248, 255),
    scene_bg: tuple[int, int, int] = (232, 236, 242),
    siblings: list[tuple[int, int, int, int]] | None = None,
    distractors: list[tuple[int, int, int, int, tuple[int, int, int], tuple[int, int, int]]] | None = None,
) -> tuple[tuple[int, int, bytes], tuple[int, int, int, int], list[dict[str, Any]]]:
    buf = bytearray(bytes(scene_bg) * (width * height))
    band_y = max(0, target_xy[1] - target_size // 2)
    band_h = min(height - band_y, target_size * 2)
    band_color = (
        max(0, scene_bg[0] - 26),
        max(0, scene_bg[1] - 24),
        max(0, scene_bg[2] - 18),
    )
    _draw_rect(buf, width, height, 0, band_y, width, band_h, band_color)

    sib_meta: list[dict[str, Any]] = []
    for sx, sy, ssize, spat in (siblings or []):
        _draw_distinct_glyph(buf, width, height, sx, sy, ssize, spat, (58, 72, 92), (235, 240, 246))
        sib_meta.append({"bbox": (sx, sy, ssize, ssize), "role": "button", "label": f"sib_{spat}"})

    for dx, dy, dsize, dpat, dbg, dfg in (distractors or []):
        _draw_distinct_glyph(buf, width, height, dx, dy, dsize, dpat, dbg, dfg)

    tx, ty = target_xy
    _draw_distinct_glyph(buf, width, height, tx, ty, target_size, target_pattern, target_bg, target_fg)
    target_bbox = (tx, ty, target_size, target_size)
    return (width, height, bytes(buf)), target_bbox, sib_meta


def _build_desktop_trajectory(
    traj_id: str,
    workflow_name: str,
    *,
    frame_rgb: tuple[int, int, bytes],
    target_bbox: tuple[int, int, int, int],
    siblings: list[dict[str, Any]],
    sensitive_redacted: bool = False,
) -> ActionTrajectory:
    step = TrajectoryStep(
        step_index=0,
        modality="desktop",
        action="click",
        params={"target": workflow_name},
        desktop_anchor=DesktopAnchor(
            window_title_pattern=f"{workflow_name} Window",
            uia_name=workflow_name,
            uia_control_type="button",
        ),
        outputs={"clicked": True},
        sensitive_redacted=sensitive_redacted,
        metadata={
            "frame_rgb": frame_rgb,
            "target_bbox": list(target_bbox),
            "siblings": siblings,
        },
    )
    return ActionTrajectory(
        trajectory_id=traj_id,
        workflow_name=workflow_name,
        steps=[step],
        outputs={"clicked": True},
        verified=True,
        provenance="live_execution",
    )


class _SpyCascade:
    """Fake grounding cascade counting escalations to hosted Jev Vision."""

    def __init__(self, *, escalate_hit: bool = True) -> None:
        self.calls: int = 0
        self.escalate_hit = escalate_hit

    def ground(self, target: Any, **kwargs: Any) -> GroundingReceipt:
        self.calls += 1
        cost = float(estimate_hosted_jev_cost_usd(1200, 0) or 0.0)
        return GroundingReceipt(
            tier_used=TIER_2_HOSTED_JEV,
            latency_ms=145.0,
            hit=self.escalate_hit,
            confidence=0.91 if self.escalate_hit else 0.12,
            bbox=(10, 10, 24, 24) if self.escalate_hit else None,
            center=(22, 22) if self.escalate_hit else None,
            fallback_reason="local_anchor_ring_rejected",
            jev_call_id=f"jev-spy-{self.calls}",
            cost_usd_est=cost,
            execution_kind=EXECUTION_KIND_HOSTED_JEV,
            model_id=HOSTED_JEV_MODEL_ID,
        )


def _dstep(
    idx: int,
    action: str,
    *,
    window: str = "VS Code",
    process: str = "code.exe",
    uia_name: str = "",
    uia_id: str = "",
    params: dict[str, Any] | None = None,
    postconditions: list[SkillCondition] | None = None,
    expected_outputs: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    latency_ms: float = 18.0,
) -> TrajectoryStep:
    return TrajectoryStep(
        step_index=idx,
        modality="desktop",
        action=action,
        params=dict(params or {}),
        desktop_anchor=DesktopAnchor(
            window_title_pattern=window,
            process_name=process,
            uia_name=uia_name,
            uia_automation_id=uia_id,
        ),
        postconditions=list(postconditions or []),
        expected_outputs=dict(expected_outputs or {}),
        latency_ms=latency_ms,
        succeeded=True,
        metadata=dict(metadata or {}),
    )


# ---------------------------------------------------------------------------
# Part 1: #2143 Multi-Scale Visual-Anchor Ring ($0 <40ms Local Self-Healing)
# ---------------------------------------------------------------------------


def test_desktop_anchor_backward_compatible_roundtrip_and_redaction() -> None:
    legacy = {
        "window_title_pattern": "Editor",
        "process_name": "editor.exe",
        "app_id": "editor",
        "uia_automation_id": "btn_save",
        "uia_name": "Save",
        "uia_control_type": "button",
        "uia_path": ["Window", "Toolbar", "Save"],
        "pixel_hash_anchor": "0123456789abcdef",
        "roi_norm_milli": [100, 200, 80, 60],
        "max_pixel_hamming": 8,
    }
    anchor = DesktopAnchor.from_dict(legacy)
    assert anchor.inner_ring_dhash == ""
    assert anchor.outer_ring_dhash == ""
    assert anchor.sibling_offsets == []
    assert anchor.has_anchor_ring() is True

    rich = DesktopAnchor(
        uia_name="Export",
        inner_ring_dhash="aabbccddeeff0011",
        outer_ring_dhash="1122334455667788",
        roi_norm_milli=(120, 150, 90, 90),
        sibling_offsets=[
            {"dx_milli": 110, "dy_milli": 0, "role": "button", "label": "Share", "dhash": "fedcba9876543210"}
        ],
    )
    roundtripped = DesktopAnchor.from_dict(rich.to_dict())
    assert roundtripped.inner_ring_dhash == "aabbccddeeff0011"
    assert roundtripped.outer_ring_dhash == "1122334455667788"
    assert roundtripped.sibling_offsets == rich.sibling_offsets

    # Redaction invariant: sensitive_redacted clears visual hashes.
    traj = ActionTrajectory(
        trajectory_id="t_redacted",
        workflow_name="sensitive_flow",
        steps=[
            TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="click",
                desktop_anchor=rich,
                sensitive_redacted=True,
            )
        ],
    )
    norm = normalize_trajectory(traj)
    assert norm.steps[0].desktop_anchor is not None
    assert norm.steps[0].desktop_anchor.inner_ring_dhash == ""
    assert norm.steps[0].desktop_anchor.outer_ring_dhash == ""
    assert norm.steps[0].desktop_anchor.pixel_hash_anchor == ""
    assert all("dhash" not in entry for entry in norm.steps[0].desktop_anchor.sibling_offsets)


def test_compiler_auto_populates_anchor_rings_and_strips_raw_frames() -> None:
    frame_rgb, target_bbox, sibs = _synth_toolbar_scene(
        320,
        200,
        target_xy=(120, 72),
        target_size=30,
        target_pattern=3,
        siblings=[(64, 72, 28, 1), (178, 72, 28, 5)],
    )
    t1 = _build_desktop_trajectory(
        "compile_ring_1",
        "toolbar_export",
        frame_rgb=frame_rgb,
        target_bbox=target_bbox,
        siblings=sibs,
    )
    t2 = _build_desktop_trajectory(
        "compile_ring_2",
        "toolbar_export",
        frame_rgb=frame_rgb,
        target_bbox=target_bbox,
        siblings=sibs,
    )
    compiler = CerebellumAutoCompiler(min_support=2, factor_motifs=False)
    report = compiler.compile(trajectories=[t1, t2], persist=False)
    assert len(report.compiled_dags) == 1
    step = report.compiled_dags[0].steps[0]
    anchor = step.desktop_anchor
    assert anchor is not None
    assert re.fullmatch(r"[0-9a-f]{16}", anchor.inner_ring_dhash)
    assert re.fullmatch(r"[0-9a-f]{16}", anchor.outer_ring_dhash)
    assert anchor.roi_norm_milli is not None
    assert len(anchor.sibling_offsets) == 2
    # Hard Privacy Rail: transient raw frames are stripped from compiled metadata.
    assert "frame_rgb" not in step.metadata
    assert "image_bytes" not in step.metadata
    assert "frame_bytes" not in step.metadata
    assert "screenshot_bytes" not in step.metadata


def test_ten_compiled_playbooks_drift_self_heal_under_40ms_zero_cost() -> None:
    """Inject +/-15% layout shifts and DPI scale changes across 10 compiled playbooks.

    Proves >= 85% $0 local self-heal rate, tokens_used == 0, latency_ms < 40ms,
    and 0 false-positive clicks on wrong/distractor targets.
    """
    compiler = CerebellumAutoCompiler(min_support=2, factor_motifs=False)
    shifts = [
        (-15, -12, 0.85),
        (+14, +10, 1.15),
        (-10, +14, 1.00),
        (+15, -8, 1.10),
        (-14, -6, 0.90),
        (+12, +15, 0.88),
        (-8, +12, 1.12),
        (+10, -14, 1.05),
        (-12, +8, 0.95),
        (+15, +12, 1.15),
    ]
    healed = 0
    latencies: list[float] = []
    spy_cascade = _SpyCascade()
    resolver = GroundingCascadeDriftResolver(cascade=spy_cascade)

    width, height = 320, 200
    for idx, (dx_pct, dy_pct, dpi_scale) in enumerate(shifts):
        base_x = 120 + (idx % 3) * 14
        base_y = 70 + (idx % 2) * 16
        base_size = 30
        sib_dx_l, sib_dx_r = -54, 54
        base_sibs = [
            (base_x + sib_dx_l, base_y, 26, (idx + 1) % 10),
            (base_x + sib_dx_r, base_y, 26, (idx + 4) % 10),
        ]
        ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
            width,
            height,
            target_xy=(base_x, base_y),
            target_size=base_size,
            target_pattern=idx,
            siblings=base_sibs,
        )
        t1 = _build_desktop_trajectory(
            f"pb_{idx}_a",
            f"playbook_{idx}",
            frame_rgb=ref_frame,
            target_bbox=ref_bbox,
            siblings=ref_sibs,
        )
        t2 = _build_desktop_trajectory(
            f"pb_{idx}_b",
            f"playbook_{idx}",
            frame_rgb=ref_frame,
            target_bbox=ref_bbox,
            siblings=ref_sibs,
        )
        report = compiler.compile(trajectories=[t1, t2], persist=False)
        assert len(report.compiled_dags) == 1
        dag = report.compiled_dags[0]
        step = dag.steps[0]
        assert step.desktop_anchor is not None and step.desktop_anchor.inner_ring_dhash

        shift_x = int(round(width * (dx_pct / 100.0) * 0.6))
        shift_y = int(round(height * (dy_pct / 100.0) * 0.6))
        new_size = max(18, int(round(base_size * dpi_scale)))
        new_tx = max(8, min(width - new_size - 8, base_x + shift_x))
        new_ty = max(8, min(height - new_size - 8, base_y + shift_y))
        new_sib_size = max(14, int(round(26 * dpi_scale)))
        new_sibs = [
            (max(4, new_tx + int(round(sib_dx_l * dpi_scale))), new_ty, new_sib_size, (idx + 1) % 10),
            (min(width - new_sib_size - 4, new_tx + int(round(sib_dx_r * dpi_scale))), new_ty, new_sib_size, (idx + 4) % 10),
        ]
        distractor_pat = (idx + 5) % 10
        shifted_frame, shifted_bbox, shifted_sibs = _synth_toolbar_scene(
            width,
            height,
            target_xy=(new_tx, new_ty),
            target_size=new_size,
            target_pattern=idx,
            siblings=new_sibs,
            distractors=[(base_x, base_y, base_size, distractor_pat, (140, 40, 40), (255, 235, 210))],
        )
        cand_fp_real = compute_anchor_ring_fingerprints(
            shifted_bbox,
            frame_rgb=shifted_frame,
            siblings=shifted_sibs,
        )
        cand_fp_wrong = compute_anchor_ring_fingerprints(
            ref_bbox,
            frame_rgb=shifted_frame,
            siblings=shifted_sibs,
        )
        observed_state: dict[str, Any]
        if idx < 2:
            png_bytes = encode_png_rgb(shifted_frame[0], shifted_frame[1], shifted_frame[2])
            observed_state = {
                "image_bytes": png_bytes,
                "observed_siblings": shifted_sibs,
            }
        else:
            observed_state = {
                "candidate_regions": [
                    {
                        "bbox": list(ref_bbox),
                        "roi_norm_milli": list(cand_fp_wrong["roi_norm_milli"]),
                        "inner_ring_dhash": cand_fp_wrong["inner_ring_dhash"],
                        "outer_ring_dhash": cand_fp_wrong["outer_ring_dhash"],
                        "sibling_offsets": cand_fp_wrong["sibling_offsets"],
                    },
                    {
                        "bbox": list(shifted_bbox),
                        "roi_norm_milli": list(cand_fp_real["roi_norm_milli"]),
                        "inner_ring_dhash": cand_fp_real["inner_ring_dhash"],
                        "outer_ring_dhash": cand_fp_real["outer_ring_dhash"],
                        "sibling_offsets": cand_fp_real["sibling_offsets"],
                    },
                ]
            }

        pb_shim = CompiledPlaybook(
            playbook_id=dag.dag_id,
            workflow_name=dag.workflow_name,
            version=1,
            steps=[step],
            playbook_sha256=dag.dag_sha256,
        )
        signal = DriftSignal(
            playbook_id=dag.dag_id,
            playbook_version=1,
            step_index=0,
            modality="desktop",
            drift_kind="missing_uia_node",
            reason="layout shift simulated",
            expected_anchor=step.desktop_anchor.to_dict(),
            observed_state=observed_state,
        )
        res = resolver(signal, step, pb_shim)
        assert res is not None
        if res.resolved and res.resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND:
            healed += 1
            latencies.append(res.latency_ms)
            assert res.tokens_used == 0
            assert res.estimated_cost_usd == 0.0
            assert res.model_id == ""
            assert res.latency_ms < 40.0
            assert res.patched_step is not None
            recovered = res.patched_step.metadata["recovered_grounding"]
            rcx, rcy = recovered["center"]
            exp_cx = new_tx + new_size // 2
            exp_cy = new_ty + new_size // 2
            assert abs(rcx - exp_cx) <= max(12, new_size // 2)
            assert abs(rcy - exp_cy) <= max(12, new_size // 2)

    heal_rate = healed / len(shifts)
    assert heal_rate >= 0.85, f"expected >= 85% local self-heal rate, got {heal_rate:.2%} ({healed}/10)"
    assert spy_cascade.calls == (len(shifts) - healed)
    assert all(ms < 40.0 for ms in latencies)


def test_false_positive_rejection_and_hosted_jev_escalation() -> None:
    """Wrong/distractor glyphs, broken sibling geometry, and ambiguous duplicates must NOT click locally."""
    width, height = 320, 200
    ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
        width,
        height,
        target_xy=(120, 72),
        target_size=32,
        target_pattern=2,
        siblings=[(60, 72, 28, 7), (182, 72, 28, 8)],
    )
    anchor = DesktopAnchor(uia_name="Save")
    fp_ref = compute_anchor_ring_fingerprints(ref_bbox, frame_rgb=ref_frame, siblings=ref_sibs)
    anchor.inner_ring_dhash = fp_ref["inner_ring_dhash"]
    anchor.outer_ring_dhash = fp_ref["outer_ring_dhash"]
    anchor.pixel_hash_anchor = fp_ref["pixel_hash_anchor"]
    anchor.roi_norm_milli = fp_ref["roi_norm_milli"]
    anchor.sibling_offsets = fp_ref["sibling_offsets"]

    wrong_frame, _, _ = _synth_toolbar_scene(
        width,
        height,
        target_xy=(120, 72),
        target_size=32,
        target_pattern=9,
        target_bg=(180, 32, 32),
        target_fg=(10, 10, 10),
        siblings=[(60, 72, 28, 7), (182, 72, 28, 8)],
    )
    fp_wrong = compute_anchor_ring_fingerprints(ref_bbox, frame_rgb=wrong_frame, siblings=ref_sibs)
    miss_wrong = match_anchor_ring_candidates(
        anchor,
        candidates=[
            {
                "bbox": list(ref_bbox),
                "roi_norm_milli": list(fp_wrong["roi_norm_milli"]),
                "inner_ring_dhash": fp_wrong["inner_ring_dhash"],
                "outer_ring_dhash": fp_wrong["outer_ring_dhash"],
                "sibling_offsets": fp_wrong["sibling_offsets"],
            }
        ],
    )
    assert miss_wrong["hit"] is False

    miss_sib = match_anchor_ring_candidates(
        anchor,
        candidates=[
            {
                "bbox": list(ref_bbox),
                "roi_norm_milli": list(fp_ref["roi_norm_milli"]),
                "inner_ring_dhash": fp_ref["inner_ring_dhash"],
                "outer_ring_dhash": fp_ref["outer_ring_dhash"],
                "sibling_offsets": [
                    {"dx_milli": -420, "dy_milli": 380, "role": "button"},
                    {"dx_milli": 480, "dy_milli": -350, "role": "button"},
                ],
            }
        ],
    )
    assert miss_sib["hit"] is False

    miss_ambig = match_anchor_ring_candidates(
        anchor,
        candidates=[
            {
                "bbox": [40, 72, 32, 32],
                "roi_norm_milli": [125, 360, 100, 160],
                "inner_ring_dhash": fp_ref["inner_ring_dhash"],
                "outer_ring_dhash": fp_ref["outer_ring_dhash"],
                "sibling_offsets": fp_ref["sibling_offsets"],
            },
            {
                "bbox": [220, 72, 32, 32],
                "roi_norm_milli": [687, 360, 100, 160],
                "inner_ring_dhash": fp_ref["inner_ring_dhash"],
                "outer_ring_dhash": fp_ref["outer_ring_dhash"],
                "sibling_offsets": fp_ref["sibling_offsets"],
            },
        ],
    )
    assert miss_ambig["hit"] is False
    assert miss_ambig["reason"] == "ambiguous_distractor_candidate"

    spy = _SpyCascade()
    resolver = GroundingCascadeDriftResolver(cascade=spy)
    step = TrajectoryStep(step_index=0, modality="desktop", action="click", desktop_anchor=anchor)
    pb = CompiledPlaybook(playbook_id="pb_fp", workflow_name="fp", version=1, steps=[step])
    signal = DriftSignal(
        playbook_id="pb_fp",
        playbook_version=1,
        step_index=0,
        modality="desktop",
        drift_kind="pixel_hash_delta",
        reason="wrong glyph",
        expected_anchor=anchor.to_dict(),
        observed_state={
            "candidate_regions": [
                {
                    "bbox": list(ref_bbox),
                    "roi_norm_milli": list(fp_wrong["roi_norm_milli"]),
                    "inner_ring_dhash": fp_wrong["inner_ring_dhash"],
                    "outer_ring_dhash": fp_wrong["outer_ring_dhash"],
                    "sibling_offsets": fp_wrong["sibling_offsets"],
                }
            ]
        },
    )
    res = resolver(signal, step, pb)
    assert spy.calls == 1
    assert res.resolver_kind == EXECUTION_KIND_HOSTED_JEV
    assert res.model_id == HOSTED_JEV_MODEL_ID
    assert res.estimated_cost_usd > 0.0
    assert resolve_local_anchor_ring_drift(signal, step, pb) is None


def test_procedural_cerebellum_engine_runs_local_anchor_ring_before_hosted_jev() -> None:
    """Default ProceduralCerebellumEngine self-heals locally at $0 before invoking hosted Jev."""
    width, height = 320, 200
    ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
        width,
        height,
        target_xy=(120, 72),
        target_size=30,
        target_pattern=4,
        siblings=[(64, 72, 26, 1), (176, 72, 26, 2)],
    )
    shifted_frame, shifted_bbox, shifted_sibs = _synth_toolbar_scene(
        width,
        height,
        target_xy=(148, 86),
        target_size=30,
        target_pattern=4,
        siblings=[(92, 86, 26, 1), (204, 86, 26, 2)],
    )
    fp_ref = compute_anchor_ring_fingerprints(ref_bbox, frame_rgb=ref_frame, siblings=ref_sibs)
    fp_shift = compute_anchor_ring_fingerprints(shifted_bbox, frame_rgb=shifted_frame, siblings=shifted_sibs)

    step = TrajectoryStep(
        step_index=0,
        modality="desktop",
        action="click",
        desktop_anchor=DesktopAnchor(
            uia_name="Run Build",
            inner_ring_dhash=fp_ref["inner_ring_dhash"],
            outer_ring_dhash=fp_ref["outer_ring_dhash"],
            pixel_hash_anchor=fp_ref["pixel_hash_anchor"],
            roi_norm_milli=fp_ref["roi_norm_milli"],
            sibling_offsets=fp_ref["sibling_offsets"],
        ),
    )
    pb = CompiledPlaybook(
        playbook_id="pb_engine_local_ring",
        workflow_name="build_btn",
        version=1,
        steps=[step],
    ).seal()

    hosted_calls = 0

    def _forbidden_hosted_resolver(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal hosted_calls
        hosted_calls += 1
        raise AssertionError("Hosted Jev resolver must not be called when local anchor ring succeeds")

    attempts = 0

    def _executor(s: TrajectoryStep, _inp: Any, _out: Any) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {
                "ok": False,
                "uia_node_found": False,
                "candidate_regions": [
                    {
                        "bbox": list(shifted_bbox),
                        "roi_norm_milli": list(fp_shift["roi_norm_milli"]),
                        "inner_ring_dhash": fp_shift["inner_ring_dhash"],
                        "outer_ring_dhash": fp_shift["outer_ring_dhash"],
                        "sibling_offsets": fp_shift["sibling_offsets"],
                    }
                ],
            }
        assert s.desktop_anchor is not None
        assert s.desktop_anchor.roi_norm_milli == fp_shift["roi_norm_milli"]
        return {"ok": True, "outputs": {"build_started": True}}

    engine = ProceduralCerebellumEngine(default_drift_resolver=_forbidden_hosted_resolver)
    receipt, healed_pb, heal_prov = engine.replay(pb, {}, step_executor=_executor)
    assert hosted_calls == 0
    assert receipt.verified is True
    assert receipt.tokens_used == 0
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.execution_tier == "local_anchor_ring_heal"
    assert receipt.elapsed_ms < 40.0
    assert healed_pb.version == 2
    assert heal_prov is not None
    assert heal_prov.resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND
    assert heal_prov.heal_cost_usd == 0.0


# ---------------------------------------------------------------------------
# Part 2: #2144 UI-TARS-2 Hybrid GUI+CLI+FS Action-Space Demotion Compiler
# ---------------------------------------------------------------------------


def _make_five_realistic_dev_workflows() -> list[tuple[ActionTrajectory, ActionTrajectory]]:
    """Build 5 realistic multi-app developer workflows (IDE + terminal + browser)."""
    workflows: list[tuple[ActionTrajectory, ActionTrajectory]] = []

    # Workflow 1: IDE File Open -> Git Status -> Terminal pytest -> Browser PR check
    def _wf1(tid: str) -> ActionTrajectory:
        steps = [
            _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
            _dstep(1, "type", uia_name="File Path", params={"text": "src/app.py"}),
            _dstep(2, "hotkey", uia_name="Confirm Open", params={"keys": "enter"}),
            _dstep(3, "click", uia_name="Git Status Refresh", uia_id="scm.status"),
            _dstep(4, "click", window="Integrated Terminal", uia_name="Terminal Pane"),
            _dstep(5, "type", window="Integrated Terminal", params={"text": "pytest tests/unit -q"}),
            _dstep(6, "hotkey", window="Integrated Terminal", params={"keys": "enter"}),
            _dstep(7, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "ctrl+l"}),
            _dstep(8, "type", window="Chrome Browser", process="chrome.exe", params={"text": "https://github.com/org/repo/pulls"}),
            _dstep(9, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "enter"}),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="wf1_ide_git_term_pr",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    # Workflow 2: IDE File Save -> Clipboard Copy-Paste Relay -> Git Stage & Commit
    def _wf2(tid: str) -> ActionTrajectory:
        steps = [
            _dstep(0, "hotkey", uia_name="Save File", params={"keys": "ctrl+s", "content": "version=2\n"}),
            _dstep(1, "type", uia_name="Save Path", params={"text": "config/release.ini"}),
            _dstep(2, "hotkey", uia_name="Confirm Save", params={"keys": "enter"}),
            _dstep(3, "focus_window", window="Editor Source", params={"source_path": "notes/changelog.md"}),
            _dstep(4, "hotkey", window="Editor Source", params={"keys": "ctrl+a"}),
            _dstep(5, "hotkey", window="Editor Source", params={"keys": "ctrl+c"}),
            _dstep(6, "focus_window", window="Editor Target", params={"target_path": "docs/release_notes.md"}),
            _dstep(7, "hotkey", window="Editor Target", params={"keys": "ctrl+v", "binding_var": "release_notes"}),
            _dstep(8, "click", uia_name="Source Control Stage File", params={"path": "config/release.ini"}),
            _dstep(9, "click", uia_name="Source Control Commit Input"),
            _dstep(10, "type", uia_name="Commit Message", params={"text": "chore: bump release config"}),
            _dstep(11, "click", uia_name="Commit Button"),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="wf2_save_relay_commit",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    # Workflow 3: Directory Picker -> Terminal ruff -> Browser DOM-annotated pixel click
    def _wf3(tid: str) -> ActionTrajectory:
        steps = [
            _dstep(0, "click", uia_name="Choose Directory", params={"path": "fractalpus/smartscripts"}),
            _dstep(1, "hotkey", uia_name="Confirm Folder", params={"keys": "enter"}),
            _dstep(2, "click", window="PowerShell Terminal", process="wt.exe", uia_name="Terminal"),
            _dstep(3, "type", window="PowerShell Terminal", process="wt.exe", params={"text": "ruff check fractalpus/smartscripts"}),
            _dstep(4, "hotkey", window="PowerShell Terminal", process="wt.exe", params={"keys": "enter"}),
            _dstep(
                5,
                "click",
                window="Edge Browser",
                process="msedge.exe",
                uia_name="Approve PR",
                params={"x": 820, "y": 410},
                metadata={"data_testid": "approve-pr-btn", "url_pattern": "https://github.com/org/repo/pull/42"},
            ),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="wf3_dir_ruff_browser_dom",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    # Workflow 4: IDE File Open -> Git Diff -> Git Branch Checkout -> Terminal git log
    def _wf4(tid: str) -> ActionTrajectory:
        steps = [
            _dstep(0, "click", uia_name="File Menu"),
            _dstep(1, "click", uia_name="Open File"),
            _dstep(2, "type", uia_name="Open Dialog Input", params={"text": "README.md"}),
            _dstep(3, "click", uia_name="Open Confirm Button"),
            _dstep(4, "click", uia_name="Source Control View Diff", params={"path": "README.md"}),
            _dstep(5, "click", uia_name="Git Switch Branch", params={"branch": "feat/clean-docs"}),
            _dstep(6, "click", window="Bash Terminal", uia_name="Terminal Pane"),
            _dstep(7, "type", window="Bash Terminal", params={"text": "git log -n 5 --oneline"}),
            _dstep(8, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="wf4_open_diff_branch_log",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    # Workflow 5: File Stat -> Clipboard Relay -> Terminal mypy -> Browser URL + DOM Click
    def _wf5(tid: str) -> ActionTrajectory:
        steps = [
            _dstep(0, "click", uia_name="File Properties", params={"path": "pyproject.toml"}),
            _dstep(1, "focus_window", window="Build Output", uia_name="BuildSummary"),
            _dstep(2, "hotkey", window="Build Output", params={"keys": "ctrl+c"}),
            _dstep(3, "focus_window", window="PR Description", uia_name="SummaryBox"),
            _dstep(4, "hotkey", window="PR Description", params={"keys": "ctrl+v"}),
            _dstep(5, "click", window="Integrated Terminal", uia_name="Terminal"),
            _dstep(6, "type", window="Integrated Terminal", params={"text": "python -m pytest tests/smoke.py"}),
            _dstep(7, "hotkey", window="Integrated Terminal", params={"keys": "enter"}),
            _dstep(8, "click", window="Firefox Browser", process="firefox.exe", uia_name="Address Bar"),
            _dstep(9, "type", window="Firefox Browser", process="firefox.exe", params={"text": "https://docs.python.org/3/"}),
            _dstep(10, "hotkey", window="Firefox Browser", process="firefox.exe", params={"keys": "enter"}),
            _dstep(
                11,
                "click",
                window="Firefox Browser",
                process="firefox.exe",
                uia_name="Search Docs",
                metadata={"css_selector": "input[name='q']", "ax_role": "searchbox", "ax_name": "Search"},
            ),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="wf5_stat_relay_pytest_docs",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    for maker in (_wf1, _wf2, _wf3, _wf4, _wf5):
        workflows.append((maker(f"{maker.__name__}_run1"), maker(f"{maker.__name__}_run2")))
    return workflows


def test_five_multi_app_dev_workflows_demotion_latency_and_drift_reduction() -> None:
    """Prove default-ON #2144 demotion cuts latency >= 50% (<50ms) and drift escalations >= 60%."""
    workflows = _make_five_realistic_dev_workflows()
    default_compiler = CerebellumAutoCompiler(min_support=2, factor_motifs=False)
    baseline_compiler = CerebellumAutoCompiler(
        min_support=2,
        factor_motifs=False,
        enable_action_demotion=False,
    )
    runner = CerebellumDagRunner()

    baseline_latencies_ms: list[float] = []
    hybrid_latencies_ms: list[float] = []
    baseline_drift_escalations = 0
    hybrid_drift_escalations = 0
    rules_seen: set[str] = set()

    def _realistic_timed_executor(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        # Simulate realistic GUI pixel/window settle cost (~6ms) vs deterministic CLI/FS/DOM (<0.1ms).
        if step.modality == "desktop":
            time.sleep(0.006)
        return {"ok": True, "exit_code": 0, "modality": step.modality, "action": step.action}

    def _drifted_gui_executor(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        # Under injected UI/layout drift, desktop pixel steps drift; demoted fs/cli/dom nodes do not!
        if step.modality == "desktop":
            return {"ok": False, "uia_node_found": False, "error": "injected_ui_layout_drift"}
        return {"ok": True, "exit_code": 0, "modality": step.modality, "action": step.action}

    for t1, t2 in workflows:
        base_rep = baseline_compiler.compile(trajectories=[t1, t2], persist=False)
        hyb_rep = default_compiler.compile(trajectories=[t1, t2], persist=False)
        assert len(base_rep.compiled_dags) == 1
        assert len(hyb_rep.compiled_dags) == 1
        base_dag = base_rep.compiled_dags[0]
        hyb_dag = hyb_rep.compiled_dags[0]

        # Default compiler automatically demoted GUI sequences with zero manual flags.
        assert hyb_dag.demoted_sequences_count >= 3
        assert hyb_dag.demoted_steps_count >= 5
        assert hyb_dag.demotion_ratio >= 0.80
        assert len(hyb_dag.steps) < len(base_dag.steps)
        assert hyb_rep.demoted_sequences_count == hyb_dag.demoted_sequences_count
        rules_seen.update(hyb_dag.demotion_rules_applied)

        # Measure steady-state replay latency: pure-GUI baseline vs hybrid demoted DAG.
        base_rec = runner.replay(base_dag, step_executor=_realistic_timed_executor)
        hyb_rec = runner.replay(hyb_dag, step_executor=_realistic_timed_executor)
        assert base_rec.status == "ok"
        assert hyb_rec.status == "ok"
        assert hyb_rec.tokens_used == 0
        assert hyb_rec.estimated_cost_usd == 0.0
        assert hyb_rec.hosted_jev_used is False
        assert hyb_rec.execution_tier == TIER_LOCAL_CODE
        assert hyb_rec.elapsed_ms < 50.0
        baseline_latencies_ms.append(base_rec.elapsed_ms)
        hybrid_latencies_ms.append(hyb_rec.elapsed_ms)

        # Measure visual-drift escalations under injected UI/layout drift.
        base_drift_rec = runner.replay(base_dag, auto_heal=False, step_executor=_drifted_gui_executor)
        hyb_drift_rec = runner.replay(hyb_dag, auto_heal=False, step_executor=_drifted_gui_executor)
        if base_drift_rec.status == "escalated":
            baseline_drift_escalations += len(base_drift_rec.drift_signals)
        if hyb_drift_rec.status == "escalated":
            hybrid_drift_escalations += len(hyb_drift_rec.drift_signals)

    # All 5 built-in demotion rule families were exercised across the 5 workflows.
    assert rules_seen == {
        "file_dialog_to_fs",
        "git_gui_to_cli",
        "clipboard_relay_to_dataflow",
        "terminal_gui_to_cli",
        "browser_pixel_to_dom",
    }

    median_base_ms = statistics.median(baseline_latencies_ms)
    median_hyb_ms = statistics.median(hybrid_latencies_ms)
    latency_reduction_pct = ((median_base_ms - median_hyb_ms) / max(median_base_ms, 1e-6)) * 100.0
    assert latency_reduction_pct >= 50.0, (
        f"expected >= 50% median latency reduction, got {latency_reduction_pct:.1f}% "
        f"(baseline={median_base_ms:.2f}ms, hybrid={median_hyb_ms:.2f}ms)"
    )
    assert median_hyb_ms < 50.0

    assert baseline_drift_escalations > 0
    drift_reduction_pct = (
        (baseline_drift_escalations - hybrid_drift_escalations) / baseline_drift_escalations
    ) * 100.0
    assert drift_reduction_pct >= 60.0, (
        f"expected >= 60% visual-drift escalation reduction, got {drift_reduction_pct:.1f}% "
        f"(baseline={baseline_drift_escalations}, hybrid={hybrid_drift_escalations})"
    )


def test_demotion_preserves_parameterization_and_postconditions() -> None:
    """Demoted nodes preserve {{var}} templates and SkillCondition postconditions."""
    post = SkillCondition(name="file_loaded", field_path="outputs.loaded", operator="eq", expected=True)
    steps = [
        _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
        _dstep(1, "type", uia_name="Path Input", params={"text": "{{target_file}}"}),
        _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}, postconditions=[post], expected_outputs={"loaded": True}),
    ]
    t1 = ActionTrajectory(
        trajectory_id="param_1",
        workflow_name="param_open",
        steps=steps,
        verified=True,
        provenance="live_execution",
    )
    t2 = ActionTrajectory(
        trajectory_id="param_2",
        workflow_name="param_open",
        steps=steps,
        verified=True,
        provenance="live_execution",
    )
    compiler = CerebellumAutoCompiler(min_support=2, factor_motifs=False)
    rep = compiler.compile(trajectories=[t1, t2], persist=False)
    assert len(rep.compiled_dags) == 1
    dag = rep.compiled_dags[0]
    assert len(dag.steps) == 1
    step = dag.steps[0]
    assert step.modality == "fs"
    assert step.action == "fs_read"
    assert step.params["path"] == "{{target_file}}"
    assert len(step.postconditions) == 1
    assert step.postconditions[0].name == "file_loaded"
    assert dag.demotion_receipts[0]["preserved_params"] == ["target_file"]
    assert dag.demotion_receipts[0]["preserved_postconditions"] == 1

    # Replay with valid postcondition succeeds at $0.
    runner = CerebellumDagRunner()
    ok_rec = runner.replay(
        dag,
        inputs={"target_file": "docs/guide.md"},
        step_executor=lambda s, _inp: {"ok": True, "path": s.params["path"], "outputs": {"loaded": True}},
    )
    assert ok_rec.status == "ok"
    assert ok_rec.outputs["step_0"]["path"] == "docs/guide.md"

    # Replay with violated postcondition triggers drift cleanly!
    fail_rec = runner.replay(
        dag,
        inputs={"target_file": "docs/guide.md"},
        auto_heal=False,
        step_executor=lambda s, _inp: {"ok": True, "path": s.params["path"], "outputs": {"loaded": False}},
    )
    assert fail_rec.status == "escalated"
    assert fail_rec.drift_signals[0]["drift_kind"] == "postcondition_mismatch"


def test_demotion_fail_closed_tier_b_and_security_walls() -> None:
    """Tier-B ops, destructive CLI/git, shell injection, traversal, and secret paths NEVER demote."""
    unsafe_cases: list[tuple[str, list[TrajectoryStep]]] = [
        (
            "destructive_rm_rf",
            [
                _dstep(0, "click", window="Bash Terminal", uia_name="Terminal"),
                _dstep(1, "type", window="Bash Terminal", params={"text": "rm -rf /tmp/workspace"}),
                _dstep(2, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
            ],
        ),
        (
            "destructive_git_force_push",
            [
                _dstep(0, "click", window="Bash Terminal", uia_name="Terminal"),
                _dstep(1, "type", window="Bash Terminal", params={"text": "git push --force origin main"}),
                _dstep(2, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
            ],
        ),
        (
            "destructive_git_reset_hard",
            [
                _dstep(0, "click", window="Bash Terminal", uia_name="Terminal"),
                _dstep(1, "type", window="Bash Terminal", params={"text": "git reset --hard HEAD~3"}),
                _dstep(2, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
            ],
        ),
        (
            "shell_injection_semicolon",
            [
                _dstep(0, "click", window="Bash Terminal", uia_name="Terminal"),
                _dstep(1, "type", window="Bash Terminal", params={"text": "pytest -q; rm -rf ."}),
                _dstep(2, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
            ],
        ),
        (
            "shell_injection_subshell",
            [
                _dstep(0, "click", window="Bash Terminal", uia_name="Terminal"),
                _dstep(1, "type", window="Bash Terminal", params={"text": "echo $(whoami)"}),
                _dstep(2, "hotkey", window="Bash Terminal", params={"keys": "enter"}),
            ],
        ),
        (
            "path_traversal",
            [
                _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
                _dstep(1, "type", uia_name="File Path", params={"text": "../../etc/passwd"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
        ),
        (
            "secret_dotenv",
            [
                _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
                _dstep(1, "type", uia_name="File Path", params={"text": ".env"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
        ),
        (
            "secret_ssh_key",
            [
                _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
                _dstep(1, "type", uia_name="File Path", params={"text": "keys/id_rsa"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
        ),
        (
            "secret_credentials_json",
            [
                _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
                _dstep(1, "type", uia_name="File Path", params={"text": "config/credentials.json"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
        ),
        (
            "tier_b_payment_checkout",
            [
                _dstep(0, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "ctrl+l"}),
                _dstep(1, "type", window="Chrome Browser", process="chrome.exe", params={"text": "https://shop.example.com/checkout/payment"}),
                _dstep(2, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "enter"}),
            ],
        ),
        (
            "tier_b_login_page",
            [
                _dstep(0, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "ctrl+l"}),
                _dstep(1, "type", window="Chrome Browser", process="chrome.exe", params={"text": "https://app.example.com/login"}),
                _dstep(2, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "enter"}),
            ],
        ),
        (
            "tier_b_external_email",
            [
                _dstep(0, "click", window="Mail App", uia_name="Send Email Button", params={"target": "send_email"}),
                _dstep(1, "hotkey", window="Mail App", params={"keys": "ctrl+o"}),
                _dstep(2, "type", window="Mail App", params={"text": "draft.txt"}),
            ],
        ),
    ]

    dem_compiler = ActionSpaceDemotionCompiler()
    for name, steps in unsafe_cases:
        traj = ActionTrajectory(
            trajectory_id=f"unsafe_{name}",
            workflow_name=name,
            steps=steps,
            verified=True,
            provenance="live_execution",
        )
        dem_traj, rep = dem_compiler.demote_trajectory(traj)
        assert rep.demoted_sequences_count == 0, f"case {name} must NOT be demoted!"
        assert len(dem_traj.steps) == len(steps), f"case {name} must leave original steps untouched"
        assert all(s.modality == "desktop" for s in dem_traj.steps), f"case {name} leaked non-desktop step"
        assert len(rep.blocked_unsafe_demotions) >= 1, f"case {name} should record blocked_unsafe_demotions receipt"


def test_demotion_compiler_custom_rule_extensibility() -> None:
    """Cellular Taste: custom DemotionRule cells register cleanly without core edits."""

    def _custom_matcher(
        steps: Any,
        idx: int,
        _blocked: list[dict[str, Any]],
    ) -> DemotionMatch | None:
        s = steps[idx]
        if s.modality == "desktop" and s.params.get("custom_ping") is True:
            dem = TrajectoryStep(
                step_index=idx,
                modality="cli",
                action="exec",
                cli_anchor=None,
                params={"custom_demoted": True},
            )
            return DemotionMatch(
                rule_name="custom_ping_rule",
                start_index=idx,
                end_index=idx + 1,
                demoted_step=dem,
                original_steps_count=1,
                target_modality="cli",
                target_action="exec",
                reason="custom cell demotion",
            )
        return None

    custom_rule = DemotionRule(
        name="custom_ping_rule",
        description="Custom test rule",
        target_modality="cli",
        matcher=_custom_matcher,
        priority=5,
    )
    traj = ActionTrajectory(
        trajectory_id="ext_1",
        workflow_name="ext_wf",
        steps=[_dstep(0, "click", uia_name="Custom Ping", params={"custom_ping": True})],
        verified=True,
        provenance="live_execution",
    )
    dem_traj, rep = demote_gui_trajectory(traj, rules=[custom_rule])
    assert rep.demoted_sequences_count == 1
    assert rep.demotion_rules_applied == ["custom_ping_rule"]
    assert dem_traj.steps[0].modality == "cli"


# ---------------------------------------------------------------------------
# Part 3: Combined #2143 + #2144 Default-Loop Integration
# ---------------------------------------------------------------------------


def test_combined_fm3_default_loop_demotion_plus_local_anchor_ring_drift_heal() -> None:
    """Single multi-app trace compiled with default CerebellumAutoCompiler + replayed via CerebellumDagRunner.

    - Demoted FS/CLI/Browser nodes execute deterministically at $0 <5ms with 0 drift escalations.
    - Remaining un-demotable desktop button self-heals locally via #2143 anchor ring at $0 <40ms
      with 0 hosted Jev Vision calls!
    """
    width, height = 320, 200
    ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
        width,
        height,
        target_xy=(120, 72),
        target_size=30,
        target_pattern=6,
        siblings=[(64, 72, 26, 2), (176, 72, 26, 7)],
    )
    shifted_frame, shifted_bbox, shifted_sibs = _synth_toolbar_scene(
        width,
        height,
        target_xy=(152, 84),
        target_size=30,
        target_pattern=6,
        siblings=[(96, 84, 26, 2), (208, 84, 26, 7)],
    )
    fp_shift = compute_anchor_ring_fingerprints(shifted_bbox, frame_rgb=shifted_frame, siblings=shifted_sibs)

    def _build_mixed_trace(tid: str) -> ActionTrajectory:
        steps = [
            # 1) File dialog -> demoted to fs_read
            _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
            _dstep(1, "type", uia_name="File Path", params={"text": "src/model.py"}),
            _dstep(2, "hotkey", uia_name="Confirm Open", params={"keys": "enter"}),
            # 2) Terminal GUI -> demoted to cli exec
            _dstep(3, "click", window="Integrated Terminal", uia_name="Terminal Pane"),
            _dstep(4, "type", window="Integrated Terminal", params={"text": "pytest tests/model_test.py -q"}),
            _dstep(5, "hotkey", window="Integrated Terminal", params={"keys": "enter"}),
            # 3) Browser URL bar -> demoted to browser navigate
            _dstep(6, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "ctrl+l"}),
            _dstep(7, "type", window="Chrome Browser", process="chrome.exe", params={"text": "https://ci.example.com/builds/latest"}),
            _dstep(8, "hotkey", window="Chrome Browser", process="chrome.exe", params={"keys": "enter"}),
            # 4) Un-demotable custom desktop canvas/toolbar button with visual anchor ring!
            _dstep(
                9,
                "click",
                window="Design Canvas",
                process="canvas.exe",
                uia_name="Export SVG Canvas",
                metadata={
                    "frame_rgb": ref_frame,
                    "target_bbox": list(ref_bbox),
                    "siblings": ref_sibs,
                },
            ),
        ]
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="mixed_dev_and_canvas",
            steps=steps,
            verified=True,
            provenance="live_execution",
        )

    # Default CerebellumAutoCompiler (ZERO manual flags!)
    compiler = CerebellumAutoCompiler(min_support=2, factor_motifs=False)
    compile_report = compiler.compile(
        trajectories=[_build_mixed_trace("mix_1"), _build_mixed_trace("mix_2")],
        persist=False,
    )
    assert len(compile_report.compiled_dags) == 1
    dag = compile_report.compiled_dags[0]

    # 10 GUI steps -> 3 demoted local_code steps (fs, cli, browser) + 1 un-demotable desktop step!
    assert len(dag.steps) == 4
    assert [s.modality for s in dag.steps] == ["fs", "cli", "browser", "desktop"]
    assert dag.demoted_sequences_count == 3
    assert dag.demoted_steps_count == 9
    assert dag.steps[3].desktop_anchor is not None
    assert dag.steps[3].desktop_anchor.has_anchor_ring() is True
    assert "frame_rgb" not in dag.steps[3].metadata

    # Replay under layout drift on the un-demotable desktop step; demoted steps run cleanly at $0!
    desktop_calls = 0

    def _hybrid_executor(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        nonlocal desktop_calls
        if step.modality in {"fs", "cli", "browser"}:
            return {"ok": True, "exit_code": 0, "modality": step.modality}
        desktop_calls += 1
        if desktop_calls == 1:
            return {
                "ok": False,
                "uia_node_found": False,
                "candidate_regions": [
                    {
                        "bbox": list(shifted_bbox),
                        "roi_norm_milli": list(fp_shift["roi_norm_milli"]),
                        "inner_ring_dhash": fp_shift["inner_ring_dhash"],
                        "outer_ring_dhash": fp_shift["outer_ring_dhash"],
                        "sibling_offsets": fp_shift["sibling_offsets"],
                    }
                ],
            }
        assert step.desktop_anchor is not None
        assert step.desktop_anchor.roi_norm_milli == fp_shift["roi_norm_milli"]
        return {"ok": True, "exported": True}

    runner = CerebellumDagRunner()
    receipt = runner.replay(dag, step_executor=_hybrid_executor, auto_heal=True)
    assert receipt.status == "healed"
    assert receipt.execution_tier == TIER_LOCAL_CODE
    assert receipt.tokens_used == 0
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.hosted_jev_used is False
    assert receipt.hosted_jev_calls == 0
    assert receipt.tier1_heals == 1
    assert receipt.heal_strategy == LOCAL_ANCHOR_RING_RESOLVER_KIND
    assert receipt.elapsed_ms < 40.0
    assert desktop_calls == 2
