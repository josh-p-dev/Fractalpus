"""Zero-mock E2E tests for Ghost Hands + Temporal A/V + SmartScript v2 loop."""

from __future__ import annotations

import json
import math
import re
import sys
import types
from pathlib import Path

import pytest

from fractalpus.ghost_hands.smartscript_compiler import (
    GhostHandsSmartScriptCompiler,
    extract_temporal_av_evidence,
)
from fractalpus.ghost_hands.temporal_ring import TemporalAVRingBuffer
from fractalpus.ghost_hands.trajectory_recorder import TrajectoryRecorder
from fractalpus.smartscripts.capability_index import (
    CapabilityIndex,
    CapabilityIntegrityError,
)
from fractalpus.smartscripts.s2_providers.base import (
    MultimodalS2Request,
    S2PolicyViolationError,
    _matches_forbidden_pattern,
    enforce_pre_dispatch_guards,
    resolve_forbidden_patterns_safe,
)


def _build_synthetic_av_ring() -> TemporalAVRingBuffer:
    """Create a real in-RAM TemporalAVRingBuffer with synthetic BGRA frames & PCM audio."""
    ring = TemporalAVRingBuffer(max_ram_bytes=8 * 1024 * 1024, window_seconds=10.0)
    width, height = 16, 16
    dark_frame = bytes([10, 10, 10, 255] * (width * height))
    bright_frame = bytes([240, 240, 240, 255] * (width * height))

    ring.push_video_frame(dark_frame, width, height, timestamp_us=0, pixel_format="bgra")
    ring.push_video_frame(dark_frame, width, height, timestamp_us=100_000, pixel_format="bgra")
    ring.push_video_frame(bright_frame, width, height, timestamp_us=200_000, pixel_format="bgra")

    sample_rate = 8000
    channels = 1
    silence = [0.0] * 800  # 100 ms silence
    tone = [0.5 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate) for i in range(800)]  # 100 ms tone
    ring.push_audio_chunk(silence, sample_rate_hz=sample_rate, channels=channels, timestamp_us=0)
    ring.push_audio_chunk(tone, sample_rate_hz=sample_rate, channels=channels, timestamp_us=100_000)
    return ring


def _build_synthetic_trajectory():
    """Create a real multi-step Ghost Hands TrajectoryRecord."""
    recorder = TrajectoryRecorder(name="export_weekly_revenue_report", source="agent_verified")
    recorder.record_step(
        phase="observe",
        action="navigate",
        url="https://dashboard.internal.example/reports/weekly",
        selector="main#reports-root",
        expected_post_state={"page_ready": True, "visual_checksum": "sha256:frame_001"},
        verified_delta={"page_ready": True},
    )
    recorder.record_step(
        phase="act",
        action="fill",
        selector="input[name='report_quarter']",
        input_name="report_quarter",
        value="2026-Q4",
        expected_post_state={"input_value": "2026-Q4", "visual_checksum": "sha256:frame_002"},
        verified_delta={"input_value": "2026-Q4"},
    )
    recorder.record_step(
        phase="act",
        action="click",
        selector="button[data-testid='export-csv']",
        expected_post_state={"export_started": True, "visual_checksum": "sha256:frame_003"},
        verified_delta={"export_started": True},
    )
    return recorder.build_record()


def test_e2e_ghost_hands_av_compile_promote_query_and_tamper_detection(tmp_path: Path) -> None:
    """Full loop: temporal A/V ring -> trajectory -> smartscript.v2 -> capability_index -> tamper check."""
    ring = _build_synthetic_av_ring()
    trajectory = _build_synthetic_trajectory()
    compiler = GhostHandsSmartScriptCompiler()

    artifacts_dir = tmp_path / "artifacts"
    index_path = tmp_path / "capability_index.json"

    result = compiler.compile_workflow(
        trajectory,
        av_ring=ring,
        intent="Export weekly revenue report as CSV",
        capability_id="export_weekly_revenue_report",
        output_dir=artifacts_dir,
        index_path=index_path,
        tags=("finance", "browser", "csv"),
    )

    assert result.pack["schema_version"] == "smartscript.v2"
    assert result.compiler_mode == "deterministic_offline_fallback"
    assert result.av_evidence.frame_count == 3
    assert result.av_evidence.audio_chunk_count == 2
    assert result.av_evidence.rms_dbfs > -120.0
    assert result.av_evidence.peak_dbfs > -120.0
    assert len(result.av_evidence.t_motion_onset_ms) >= 1
    assert len(result.av_evidence.t_onset_ms) >= 1
    assert result.artifact_path is not None and result.artifact_path.is_file()
    assert result.promoted_entry is not None
    assert result.promoted_entry.sha256 == result.sha256
    assert result.promoted_entry.version == 1

    # Reload index from disk and query by intent and capability_id.
    reloaded = CapabilityIndex(index_path)
    reloaded.load()
    by_id = reloaded.get("export_weekly_revenue_report")
    assert by_id is not None
    assert by_id.sha256 == result.sha256
    assert reloaded.verify_entry("export_weekly_revenue_report") is True

    matches = reloaded.query(intent="weekly revenue", tags=("finance",), verify=True)
    assert len(matches) == 1
    assert matches[0].capability_id == "export_weekly_revenue_report"

    # Tamper with the on-disk artifact and verify fail-closed SHA-256 integrity detection.
    tampered = json.loads(result.artifact_path.read_text(encoding="utf-8"))
    tampered["metadata"]["intent"] = "TAMPERED_INTENT"
    result.artifact_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    assert reloaded.verify_entry("export_weekly_revenue_report") is False
    with pytest.raises(CapabilityIntegrityError):
        reloaded.promote(
            result.pack,
            capability_id="export_weekly_revenue_report",
            artifact_path=result.artifact_path,
        )


def test_e2e_deterministic_replay_latency_receipt(tmp_path: Path) -> None:
    """Replay promoted smartscript.v2 pack and verify < 50ms per-step latency budget."""
    ring = _build_synthetic_av_ring()
    trajectory = _build_synthetic_trajectory()
    compiler = GhostHandsSmartScriptCompiler()

    result = compiler.compile_workflow(
        trajectory,
        av_ring=ring,
        intent="Export weekly revenue report",
        capability_id="export_weekly_revenue_report",
        output_dir=tmp_path / "artifacts",
        index_path=tmp_path / "capability_index.json",
    )

    # Provide matching runtime state (selectors + visual checksums).
    selectors_state = {
        node["id"]: node["spec"]["selector"]
        for node in result.pack["nodes"]
        if node.get("spec", {}).get("selector")
    }
    visuals_state = {
        node["id"]: node["spec"]["expected_post_state"]["visual_checksum"]
        for node in result.pack["nodes"]
        if "visual_checksum" in node.get("spec", {}).get("expected_post_state", {})
    }

    replay = compiler.replay_smartscript(
        result.pack,
        runtime_state={"selectors": selectors_state, "visual_checksums": visuals_state},
        step_budget_ms=50.0,
    )

    assert replay.status == "ok"
    assert replay.within_budget is True
    assert replay.deopt_bailout is None
    assert replay.steps_executed == len(result.pack["topo_order"])
    assert len(replay.step_latencies_ms) == len(result.pack["topo_order"])
    assert all(ms < 50.0 for ms in replay.step_latencies_ms)
    assert replay.max_step_ms < 50.0


def test_e2e_drift_triggers_fail_closed_deopt_bailout(tmp_path: Path) -> None:
    """Selector drift and visual checksum drift both halt fail-closed with deopt_bailout."""
    trajectory = _build_synthetic_trajectory()
    compiler = GhostHandsSmartScriptCompiler()
    result = compiler.compile_workflow(
        trajectory,
        av_evidence=extract_temporal_av_evidence(None),
        intent="Export weekly revenue report",
        capability_id="export_weekly_revenue_report",
    )

    target_node = result.pack["nodes"][1]
    target_node_id = target_node["id"]
    expected_policy = target_node["spec"]["deopt_policy"]["on_selector_drift"]

    # 1. Selector drift on node 1.
    selector_drift_replay = compiler.replay_smartscript(
        result.pack,
        runtime_state={
            "selectors": {
                result.pack["nodes"][0]["id"]: result.pack["nodes"][0]["spec"]["selector"],
                target_node_id: "input[name='renamed_quarter_field']",
            }
        },
    )
    assert selector_drift_replay.status == "deopt_bailout"
    assert selector_drift_replay.steps_executed == 2
    assert selector_drift_replay.deopt_bailout is not None
    assert selector_drift_replay.deopt_bailout["fail_closed"] is True
    assert selector_drift_replay.deopt_bailout["drifted_node_id"] == target_node_id
    assert selector_drift_replay.deopt_bailout["reason"] == "selector_drift"
    assert selector_drift_replay.deopt_bailout["escalated_to"] == expected_policy

    # 2. Visual checksum drift on node 2.
    visual_node = result.pack["nodes"][2]
    visual_node_id = visual_node["id"]
    visual_drift_replay = compiler.replay_smartscript(
        result.pack,
        runtime_state={
            "visual_checksums": {
                visual_node_id: "sha256:drifted_layout_checksum",
            }
        },
    )
    assert visual_drift_replay.status == "deopt_bailout"
    assert visual_drift_replay.deopt_bailout is not None
    assert visual_drift_replay.deopt_bailout["fail_closed"] is True
    assert visual_drift_replay.deopt_bailout["drifted_node_id"] == visual_node_id
    assert visual_drift_replay.deopt_bailout["reason"] == "visual_checksum_drift"
    assert visual_drift_replay.deopt_bailout["escalated_to"] == expected_policy


def test_resolve_forbidden_patterns_safe_extracts_compiled_regex_patterns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: compiled re.Pattern entries must extract .pattern instead of 're.compile(...)'."""
    fake_scripts = types.ModuleType("scripts")
    fake_loader = types.ModuleType("scripts.config_loader")

    def _fake_resolve_forbidden_patterns(*, cwd=None):
        return (
            re.compile("secrets.json"),
            re.compile("credentials.json"),
            ".env",
        )

    fake_loader.resolve_forbidden_patterns = _fake_resolve_forbidden_patterns  # type: ignore[attr-defined]
    fake_scripts.config_loader = fake_loader  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "scripts", fake_scripts)
    monkeypatch.setitem(sys.modules, "scripts.config_loader", fake_loader)

    resolved = resolve_forbidden_patterns_safe()
    assert resolved == ("secrets.json", "credentials.json", ".env")
    assert all("re.compile(" not in pat for pat in resolved)
    assert _matches_forbidden_pattern("please read secrets.json now", resolved[0]) is True
    assert _matches_forbidden_pattern("/tmp/credentials.json", resolved[1]) is True

    req = MultimodalS2Request(prompt="Summarize /etc/app/secrets.json for me")
    with pytest.raises(S2PolicyViolationError):
        enforce_pre_dispatch_guards(
            req,
            provider_id="test_provider",
            model="gemini-2.5-pro",
            supported_modalities=frozenset({"text"}),
        )
