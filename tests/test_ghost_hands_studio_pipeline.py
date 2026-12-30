"""Behavioral tests for the app-agnostic Ghost Hands StudioPipeline (#4744)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.studio_pipeline import (
    AssetStagingReceipt,
    CritiqueExhaustedError,
    DeliverableQAReceiptV1,
    FrameSyncSpec,
    PipelineCycleError,
    StudioPipeline,
    StudioStage,
    VisualAudioCritiqueGate,
    compute_onset_sync_delta_ms,
    frame_to_ms,
    run_studio_pipeline,
)


class _StubAdapter:
    def __init__(self, adapter_id: str, role: str, payload: dict[str, Any]) -> None:
        self.adapter_id = adapter_id
        self.role = role
        self._payload = payload
        self.called_stages: list[str] = []

    def execute(self, stage: StudioStage, context: dict[str, Any]) -> dict[str, Any]:
        self.called_stages.append(stage.stage_id)
        return dict(self._payload)


def test_topological_order_respects_dependencies() -> None:
    pipeline = StudioPipeline()
    ordered_ids = [s.stage_id for s in pipeline.topological_order()]

    assert len(ordered_ids) == 7
    assert ordered_ids.index("stage_1_discovery") < ordered_ids.index("stage_2_asset_staging")
    assert ordered_ids.index("stage_2_asset_staging") < ordered_ids.index("stage_3_keyframe_render")
    assert ordered_ids.index("stage_3_keyframe_render") < ordered_ids.index(
        "stage_4_visual_critique_gate"
    )
    assert ordered_ids.index("stage_4_visual_critique_gate") < ordered_ids.index(
        "stage_5_sequence_render"
    )
    assert ordered_ids.index("stage_2_asset_staging") < ordered_ids.index(
        "stage_6_audio_render_and_verify"
    )
    assert ordered_ids.index("stage_5_sequence_render") < ordered_ids.index("stage_7_mux_and_qa")
    assert ordered_ids.index("stage_6_audio_render_and_verify") < ordered_ids.index(
        "stage_7_mux_and_qa"
    )


def test_cycle_detection_rejects_cyclic_dag() -> None:
    cyclic_stages = (
        StudioStage(stage_id="a", tier="S0", kind="x", depends_on=("b",)),
        StudioStage(stage_id="b", tier="S0", kind="y", depends_on=("a",)),
    )
    pipeline = StudioPipeline(stages=cyclic_stages)

    with pytest.raises(PipelineCycleError, match="Cycle detected"):
        pipeline.topological_order()


def test_dynamic_adapter_registration_is_app_agnostic() -> None:
    pipeline = StudioPipeline()
    visual_adapter = _StubAdapter(
        adapter_id="blender-cycles-plugin",
        role="visual_render",
        payload={"renderer": "custom_visual", "frames": 120},
    )
    audio_adapter = _StubAdapter(
        adapter_id="reaper-daw-plugin",
        role="audio_render",
        payload={"integrated_lufs": -12.5, "observed_onsets_ms": {"hit_1": 1000.0}},
    )
    critique_adapter = _StubAdapter(
        adapter_id="jev-critique",
        role="visual_critique",
        payload={"passed": True, "score": 0.92},
    )
    asset_adapter = _StubAdapter(
        adapter_id="chrome-cc0",
        role="asset_staging",
        payload={
            "assets": [
                AssetStagingReceipt(
                    asset_id="hero_1",
                    source_url="https://example.org/cc0.glb",
                    local_path="assets/hero_1.glb",
                    sha256="a" * 64,
                )
            ]
        },
    )
    mux_adapter = _StubAdapter(
        adapter_id="ffmpeg-mux",
        role="mux_and_qa",
        payload={"output_path": "out/final.mp4", "output_sha256": "b" * 64},
    )

    pipeline.register_adapter(visual_adapter)
    pipeline.register_adapter(audio_adapter)
    pipeline.register_adapter(critique_adapter)
    pipeline.register_adapter(asset_adapter)
    pipeline.register_adapter(mux_adapter)

    receipt = run_studio_pipeline(
        initial_context={"sync_specs": [FrameSyncSpec(event_id="hit_1", frame=24, fps=24.0)]},
        pipeline=pipeline,
    )

    assert receipt.passed is True
    assert receipt.lufs_ok is True
    assert receipt.sync_ok is True
    assert visual_adapter.called_stages == ["stage_3_keyframe_render", "stage_5_sequence_render"]
    assert audio_adapter.called_stages == ["stage_6_audio_render_and_verify"]


def test_critique_gate_retry_then_pass() -> None:
    gate = VisualAudioCritiqueGate(max_retries=3, min_score=0.8)
    attempts: list[tuple[int, tuple[str, ...]]] = []

    def render_fn(attempt: int, hints: tuple[str, ...]) -> dict[str, Any]:
        attempts.append((attempt, hints))
        if attempt == 1:
            return {"is_dark": True, "score": 0.4}
        if attempt == 2:
            return {"is_plastic": True, "score": 0.65}
        return {"score": 0.91}

    artifact, history = gate.run_loop(render_fn)

    assert artifact["score"] == 0.91
    assert len(history) == 3
    assert history[0].passed is False
    assert history[1].passed is False
    assert history[2].passed is True
    assert attempts[1][1]  # refinement hints carried into attempt 2


def test_critique_gate_exhaustion_fails_closed() -> None:
    gate = VisualAudioCritiqueGate(max_retries=2, min_score=0.8)

    with pytest.raises(CritiqueExhaustedError, match="exhausted after 2 attempts"):
        gate.run_loop(lambda attempt, hints: {"is_primitive_slop": True, "score": 0.2})


def test_frame_sync_math_and_lufs_gate() -> None:
    assert frame_to_ms(0, 24.0) == 0.0
    assert frame_to_ms(24, 24.0) == pytest.approx(1000.0)
    assert frame_to_ms(15, 30.0) == pytest.approx(500.0)
    assert compute_onset_sync_delta_ms(24, 1012.5, 24.0) == pytest.approx(12.5)

    ok_receipt = DeliverableQAReceiptV1.fail_closed(
        output_path="out/final.mp4",
        integrated_lufs=-12.0,
        sync_specs=[FrameSyncSpec(event_id="cue_a", frame=24, fps=24.0, tolerance_ms=20.0)],
        observed_onsets_ms={"cue_a": 1005.0},
        critique_passed=True,
        assets=[
            AssetStagingReceipt(
                asset_id="a1",
                source_url="https://example.org/a1.wav",
                local_path="assets/a1.wav",
                sha256="c" * 64,
            )
        ],
    )
    assert ok_receipt.passed is True
    assert ok_receipt.lufs_ok is True
    assert ok_receipt.sync_ok is True

    bad_lufs = DeliverableQAReceiptV1.fail_closed(
        output_path="out/final.mp4",
        integrated_lufs=-18.5,
        critique_passed=True,
    )
    assert bad_lufs.passed is False
    assert bad_lufs.lufs_ok is False
    assert any("LUFS" in f for f in bad_lufs.failures)


def test_smartscript_pack_schema_and_entrypoints_importable() -> None:
    pack_path = (
        Path(__file__).resolve().parents[1]
        / "smartscripts"
        / "packs"
        / "universal_studio_pipeline.smartscript.json"
    )
    data = json.loads(pack_path.read_text(encoding="utf-8"))

    assert data["schema"] == "smartscript.v2"
    assert data["standalone_outside_harness"] is True
    assert len(data["stages"]) == 7

    for stage in data["stages"]:
        for key in ("id", "tier", "kind", "entrypoint", "depends_on", "description"):
            assert key in stage
        module_name, attr_name = stage["entrypoint"].split(":", 1)
        module = importlib.import_module(module_name)
        assert callable(getattr(module, attr_name))
