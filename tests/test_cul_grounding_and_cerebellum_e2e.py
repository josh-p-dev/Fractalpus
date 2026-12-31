"""Behavioral E2E tests for the 3-tier Ghost Hands grounding cascade & cerebellum loop.

All imagery is synthesized programmatically in-memory / inside ``tmp_path``.
No real desktop captures, usernames, machine-local paths, hardcoded endpoints,
pricing literals, model slugs, or release version strings appear in this file.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.choreographer import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    GhostTraceV2,
    MultiAppChoreographer,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_HOSTED_JEV,
    EXECUTION_KIND_LOCAL,
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    AXNode,
    GroundingTarget,
    TieredGroundingCascade,
    decode_image_rgb,
    parse_dense_ui_regions,
    resolve_tier0_axtree,
    resolve_tier1_visual_local,
    resolve_tier2_hosted_jev,
    run_grounding_benchmark,
)
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb
from fractalpus.smartscripts.cerebellum_compiler import (
    GroundingCascadeDriftResolver,
    compile_from_ghost_traces,
    replay_compiled_cerebellum,
)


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
    stride = width * 3
    row = bytes(color) * max(0, x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_glyph(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    variant: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(2, size // 5)
    inner = size - 2 * m
    if variant % 3 == 0:
        _draw_rect(buf, width, height, x + m, y + m, max(2, inner // 3), inner, fg)
        _draw_rect(
            buf,
            width,
            height,
            x + m + inner // 2,
            y + m,
            max(2, inner // 3),
            max(2, inner // 3),
            fg,
        )
    elif variant % 3 == 1:
        _draw_rect(buf, width, height, x + m, y + m, inner, max(2, inner // 3), fg)
        _draw_rect(
            buf,
            width,
            height,
            x + size - m - inner // 2,
            y + size - m - inner // 2,
            max(2, inner // 2),
            max(2, inner // 2),
            fg,
        )
    else:
        half = max(2, inner // 2)
        _draw_rect(buf, width, height, x + m, y + m, half, half, fg)
        _draw_rect(buf, width, height, x + m + half, y + m + half, half, half, fg)


def _synth_canvas_png(
    width: int = 320,
    height: int = 200,
    *,
    icons: list[tuple[int, int, int, int, tuple[int, int, int], tuple[int, int, int]]] | None = None,
    secret_banner: tuple[int, int, int, int] | None = None,
) -> bytes:
    buf = bytearray(bytes((240, 242, 245)) * (width * height))
    for x, y, size, variant, bg, fg in (icons or []):
        _draw_glyph(buf, width, height, x, y, size, variant, bg, fg)
    if secret_banner is not None:
        sx, sy, sw, sh = secret_banner
        # Bright non-black pixels that must be redacted to #000000 before upload.
        _draw_rect(buf, width, height, sx, sy, sw, sh, (220, 48, 36))
    return encode_png_rgb(width, height, bytes(buf))


def _nearest_candidate_dhash(
    png_bytes: bytes,
    icon_x: int,
    icon_y: int,
    size: int,
) -> tuple[int, int]:
    candidates = parse_dense_ui_regions(png_bytes)
    assert candidates, "expected dense UI parser to discover synthetic icons"
    cx, cy = icon_x + size // 2, icon_y + size // 2
    nearest = min(
        candidates,
        key=lambda cand: math.hypot(cand.center[0] - cx, cand.center[1] - cy),
    )
    return nearest.dhash_64, len(candidates)


def _build_live_trace(
    trace_id: str,
    target_arg: str,
    *,
    provenance: str = PROVENANCE_LIVE,
) -> GhostTraceV2:
    trace = GhostTraceV2(
        trace_id=trace_id,
        plan_id="cul_status_check",
        provenance=provenance,
    )
    trace.record_step(
        lane_id="cli_lane",
        modality="cli",
        action="cli.exec",
        target="ghost_hands_cli",
        params={"cmd": f"ghost_hands_cli status --target {target_arg} --json"},
        status="SUCCEEDED",
    )
    trace.record_step(
        lane_id="cli_lane",
        modality="cli",
        action="cli.exec",
        target="ghost_hands_cli",
        params={"cmd": f"ghost_hands_cli topology --target {target_arg} --json"},
        status="SUCCEEDED",
    )
    return trace


# ---------------------------------------------------------------------------
# Box A-2: Three-Tier Grounding Cascade Behavioral Tests
# ---------------------------------------------------------------------------


def test_tier0_axtree_hit_under_15ms_and_clean_misses() -> None:
    target = GroundingTarget(
        target_id="save_btn",
        role="button",
        name="Save",
        structural_path="window/toolbar/save",
    )
    nodes = [
        AXNode(
            node_id="n_save",
            role="button",
            name="Save",
            structural_path="window/toolbar/save",
            bbox=(24, 18, 64, 24),
        )
    ]

    hit_receipt = resolve_tier0_axtree(target, nodes)
    assert hit_receipt.hit is True
    assert hit_receipt.tier_used == TIER_0_AXTREE
    assert hit_receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert hit_receipt.cost_usd_est == 0.0
    assert hit_receipt.latency_ms < 15.0
    assert hit_receipt.bbox == (24, 18, 64, 24)
    assert hit_receipt.center == (56, 30)

    empty_miss = resolve_tier0_axtree(target, [])
    assert empty_miss.hit is False
    assert empty_miss.tier_used == TIER_0_AXTREE
    assert empty_miss.fallback_reason == "axtree_empty"
    assert empty_miss.cost_usd_est == 0.0

    other_nodes = [
        AXNode(
            node_id="n_cancel",
            role="button",
            name="Cancel",
            structural_path="window/toolbar/cancel",
            bbox=(100, 18, 64, 24),
        )
    ]
    selector_miss = resolve_tier0_axtree(target, other_nodes)
    assert selector_miss.hit is False
    assert selector_miss.tier_used == TIER_0_AXTREE
    assert selector_miss.fallback_reason == "axtree_selector_miss"
    assert selector_miss.cost_usd_est == 0.0


def test_tier1_local_visual_parser_recovers_shifted_icon_zero_cost() -> None:
    base_icons = [
        (20, 20, 24, 0, (42, 85, 160), (245, 248, 255)),
        (72, 20, 24, 1, (36, 130, 92), (245, 255, 248)),
        (124, 20, 24, 2, (168, 66, 52), (255, 245, 242)),
    ]
    base_png = _synth_canvas_png(icons=base_icons)
    ref_dhash, base_count = _nearest_candidate_dhash(base_png, 72, 20, 24)
    assert base_count >= 3

    # Shift every icon to simulate layout drift on a zero-AXTree canvas.
    shift_x, shift_y = 64, 42
    shifted_icons = [
        (x + shift_x, y + shift_y, sz, var, bg, fg)
        for x, y, sz, var, bg, fg in base_icons
    ]
    shifted_png = _synth_canvas_png(icons=shifted_icons)

    target = GroundingTarget(
        target_id="shifted_green_icon",
        role="button",
        name="Sync",
        expected_bbox=(72, 20, 24, 24),
        expected_dhash=ref_dhash,
        relative_anchor=((72 + shift_x + 12) / 320.0, (20 + shift_y + 12) / 200.0),
    )

    receipt = resolve_tier1_visual_local(target, shifted_png)
    assert receipt.hit is True
    assert receipt.tier_used == TIER_1_VISUAL_LOCAL
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert receipt.cost_usd_est == 0.0
    assert receipt.center is not None
    expected_cx = 72 + shift_x + 12
    expected_cy = 20 + shift_y + 12
    assert abs(receipt.center[0] - expected_cx) <= 4
    assert abs(receipt.center[1] - expected_cy) <= 4


def test_tier2_hosted_jev_redacts_sensitive_regions_to_black_before_upload(
    tmp_path: Path,
) -> None:
    secret_box = (12, 160, 88, 24)
    png_bytes = _synth_canvas_png(
        icons=[(20, 20, 24, 0, (42, 85, 160), (245, 248, 255))],
        secret_banner=secret_box,
    )
    # Persist only inside pytest tmp_path (synthetic image).
    canvas_path = tmp_path / "synthetic_canvas.png"
    canvas_path.write_bytes(png_bytes)
    disk_bytes = canvas_path.read_bytes()

    captured_calls: list[dict[str, Any]] = []

    def _recording_vision_handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        width, height, rgb = decode_image_rgb(image_bytes)
        sx, sy, sw, sh = secret_box
        stride = width * 3
        for py in range(sy, min(height, sy + sh)):
            for px in range(sx, min(width, sx + sw)):
                idx = py * stride + px * 3
                assert rgb[idx : idx + 3] == b"\x00\x00\x00", (
                    f"sensitive pixel ({px},{py}) was not redacted to #000000"
                )
        in_tok = 512
        out_tok = 32
        est_cost = float(estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0)
        captured_calls.append(
            {
                "endpoint": endpoint,
                "model_id": model_id,
                "query": query,
                "jpeg_quality": jpeg_quality,
                "target_id": target.target_id,
            }
        )
        return {
            "hit": True,
            "bbox": (210, 110, 32, 24),
            "confidence": 0.93,
            "jev_call_id": "jev-test-call-001",
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd_est": est_cost,
            "model_id": model_id,
        }

    target = GroundingTarget(
        target_id="ambiguous_control",
        role="button",
        name="Publish",
        visual_hint="obscured publish control",
        sensitive_regions=(secret_box,),
    )
    receipt = resolve_tier2_hosted_jev(
        target,
        disk_bytes,
        vision_handler=_recording_vision_handler,
    )

    assert len(captured_calls) == 1
    assert captured_calls[0]["endpoint"] == HOSTED_JEV_ENDPOINT
    assert captured_calls[0]["model_id"] == HOSTED_JEV_MODEL_ID
    assert receipt.hit is True
    assert receipt.tier_used == TIER_2_HOSTED_JEV
    assert receipt.execution_kind == EXECUTION_KIND_HOSTED_JEV
    assert receipt.model_id == HOSTED_JEV_MODEL_ID
    assert receipt.jev_call_id == "jev-test-call-001"
    assert receipt.redacted_regions_count == 1
    expected_cost = float(estimate_hosted_jev_cost_usd(512, 32) or 0.0)
    assert receipt.cost_usd_est > 0.0
    assert math.isclose(receipt.cost_usd_est, expected_cost, rel_tol=1e-9)


def test_screenspot_pro_inspired_benchmark_proves_tiered_cascade_advantage() -> None:
    report = run_grounding_benchmark()
    assert report["pricing_ssot"]["endpoint"] == HOSTED_JEV_ENDPOINT
    assert report["pricing_ssot"]["model_id"] == HOSTED_JEV_MODEL_ID
    assert (
        report["pricing_ssot"]["input_usd_per_1m"]
        == TYPESAFE_STD_2027_INPUT_USD_PER_1M
    )
    assert (
        report["pricing_ssot"]["output_usd_per_1m"]
        == TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
    )

    pure_ax = report["pure_axtree"]
    pure_vis = report["pure_vision"]
    tiered = report["tiered_cascade"]

    assert tiered["hit_rate"] > pure_ax["hit_rate"]
    assert tiered["total_cost_usd_est"] < pure_vis["total_cost_usd_est"]
    assert tiered["avg_latency_ms"] < pure_vis["avg_latency_ms"]
    assert report["proof"]["hit_rate_beats_pure_axtree"] is True
    assert report["proof"]["cost_below_pure_vision"] is True
    assert report["proof"]["latency_below_pure_vision"] is True


# ---------------------------------------------------------------------------
# Box A-3: Cerebellum Compilation & Drift-Aware Replay E2E Tests
# ---------------------------------------------------------------------------


def test_cerebellum_rejects_synthetic_and_compiles_live_ghost_traces(
    tmp_path: Path,
) -> None:
    synthetic_trace = _build_live_trace(
        "syn-1",
        "alpha",
        provenance=PROVENANCE_SYNTHETIC,
    )
    live_a = _build_live_trace("live-1", "alpha", provenance=PROVENANCE_LIVE)
    live_b = _build_live_trace("live-2", "beta", provenance=PROVENANCE_LIVE)

    # Purely synthetic traces must be rejected when require_live_provenance=True.
    rejected_report = compile_from_ghost_traces(
        [synthetic_trace, synthetic_trace],
        require_live_provenance=True,
        min_repetitions=2,
        store_dir=tmp_path / "rejected_store",
    )
    assert len(rejected_report.compiled_dags) == 0
    assert len(rejected_report.rejected_unverified) >= 1

    # Mixing a synthetic trace with 2 live traces compiles ONLY the live pair.
    mixed_report = compile_from_ghost_traces(
        [synthetic_trace, live_a, live_b],
        require_live_provenance=True,
        min_repetitions=2,
        store_dir=tmp_path / "compiled_store",
    )
    assert len(mixed_report.compiled_dags) == 1
    assert isinstance(mixed_report.drift_resolver, GroundingCascadeDriftResolver)
    compiled_dag = mixed_report.compiled_dags[0]
    assert compiled_dag.verify_seal()[0] is True

    # Un-drifted deterministic replay: 100% pass, 0 Jev calls, $0 cost, speedup > 1.
    compiled_inputs = {
        spec.name: f"ghost_hands_cli status --target gamma --json"
        for spec in compiled_dag.input_schema
    }
    assert "step0_cmd" in compiled_inputs
    receipt = replay_compiled_cerebellum(
        compiled_dag,
        inputs=compiled_inputs,
        step_executor=lambda step, _inputs: {
            "ok": True,
            "exit_code": 0,
            "modality": step.modality,
            "action": step.action,
        },
        baseline_open_loop_ms=250.0,
        baseline_llm_calls=len(compiled_dag.steps),
    )
    assert receipt.step_pass_rate == 1.0
    assert receipt.hosted_jev_calls == 0
    assert receipt.total_cost_usd_est == 0.0
    assert receipt.llm_call_reduction_pct == 100.0
    assert receipt.speedup_vs_open_loop is not None
    assert receipt.speedup_vs_open_loop > 1.0


def test_cerebellum_drift_fallback_tier1_local_and_tier2_hosted_jev(
    tmp_path: Path,
) -> None:
    live_a = _build_live_trace("live-d1", "alpha", provenance=PROVENANCE_LIVE)
    live_b = _build_live_trace("live-d2", "beta", provenance=PROVENANCE_LIVE)

    base_icons = [(20, 20, 24, 0, (42, 85, 160), (245, 248, 255))]
    base_png = _synth_canvas_png(icons=base_icons)
    ref_dhash, _ = _nearest_candidate_dhash(base_png, 20, 20, 24)
    shifted_png = _synth_canvas_png(
        icons=[(84, 62, 24, 0, (42, 85, 160), (245, 248, 255))],
        secret_banner=(8, 168, 72, 20),
    )

    vision_calls = 0

    def _hosted_jev_stub(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        nonlocal vision_calls
        vision_calls += 1
        assert endpoint == HOSTED_JEV_ENDPOINT
        assert model_id == HOSTED_JEV_MODEL_ID
        cost = float(estimate_hosted_jev_cost_usd(400, 24) or 0.0)
        return {
            "hit": True,
            "bbox": (210, 100, 28, 24),
            "confidence": 0.92,
            "jev_call_id": f"jev-drift-heal-{vision_calls}",
            "input_tokens": 400,
            "output_tokens": 24,
            "cost_usd_est": cost,
            "model_id": model_id,
        }

    cascade = TieredGroundingCascade(vision_handler=_hosted_jev_stub)
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "artifacts",
        grounding_cascade=cascade,
    )
    assert choreographer.grounding_cascade is cascade

    report = compile_from_ghost_traces(
        [live_a, live_b],
        require_live_provenance=True,
        min_repetitions=2,
        grounding_cascade=cascade,
        store_dir=tmp_path / "drift_store",
    )
    assert len(report.compiled_dags) == 1
    dag = report.compiled_dags[0]

    # Step 0 triggers Tier 1 local visual recovery ($0, local_zero_cost).
    tier1_inputs = {
        spec.name: "ghost_hands_cli status --target delta --json"
        for spec in dag.input_schema
    }
    tier1_receipt = replay_compiled_cerebellum(
        dag,
        inputs=tier1_inputs,
        grounding_cascade=cascade,
        step_executor=lambda step, _inputs: {"ok": True, "exit_code": 0},
        drift_injector={
            0: {
                "drift_kind": "missing_selector",
                "reason": "icon shifted on zero-axtree toolbar",
                "expected_anchor": {
                    "target_id": "shifted_toolbar_icon",
                    "name": "Sync",
                    "role": "button",
                    "expected_dhash": ref_dhash,
                    "expected_bbox": (20, 20, 24, 24),
                },
                "observed_state": {
                    "ax_nodes": [],
                    "image_bytes": shifted_png,
                },
            }
        },
    )
    assert tier1_receipt.step_pass_rate == 1.0
    assert tier1_receipt.tier1_heals == 1
    assert tier1_receipt.tier2_heals == 0
    assert tier1_receipt.hosted_jev_calls == 0
    assert tier1_receipt.total_cost_usd_est == 0.0
    assert vision_calls == 0
    assert len(tier1_receipt.heal_provenance_receipts) == 1
    assert tier1_receipt.heal_provenance_receipts[0]["resolver_kind"] == EXECUTION_KIND_LOCAL

    # Step 1 triggers Tier 2 hosted Jev Vision escalation (Tier 0+1 miss).
    tier2_inputs = {
        spec.name: "ghost_hands_cli status --target epsilon --json"
        for spec in dag.input_schema
    }
    tier2_receipt = replay_compiled_cerebellum(
        dag,
        inputs=tier2_inputs,
        grounding_cascade=cascade,
        step_executor=lambda step, _inputs: {"ok": True, "exit_code": 0},
        drift_injector={
            1: {
                "drift_kind": "missing_selector",
                "reason": "ambiguous control requires hosted jev vision",
                "observed_state": {
                    "ax_nodes": [],
                    "image_bytes": shifted_png,
                    "expected_dhash": None,
                    "expected_bbox": None,
                    "sensitive_regions": ((8, 168, 72, 20),),
                },
            }
        },
    )
    assert tier2_receipt.step_pass_rate == 1.0
    assert tier2_receipt.tier2_heals == 1
    assert tier2_receipt.hosted_jev_calls == 1
    assert tier2_receipt.jev_model_id == HOSTED_JEV_MODEL_ID
    assert tier2_receipt.total_cost_usd_est > 0.0
    assert vision_calls == 1
    assert len(tier2_receipt.heal_provenance_receipts) == 1
    prov = tier2_receipt.heal_provenance_receipts[0]
    assert prov["resolver_kind"] == EXECUTION_KIND_HOSTED_JEV
    assert prov["model_id"] == HOSTED_JEV_MODEL_ID
    assert prov["jev_call_id"] == "jev-drift-heal-1"
    assert prov["heal_cost_usd"] > 0.0
