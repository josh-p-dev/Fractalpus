"""Behavioral tests for VY-3 Creative SmartScript v2 Pack & Artifact Proof Verifier."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from fractalpus.smartscripts.cross_app_composer import (
    CanonLawViolationError,
    CrossAppSmartScriptComposer,
    validate_canon_law_1,
)
from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    InputPurityViolationError,
    hw_click,
    hw_drag,
    hw_hotkey,
    hw_move,
    hw_scroll,
    hw_type,
    input_purity_gate,
    verify_motor_node_sequence_purity,
)
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_SPECS,
    build_real_computer_pack_manifest,
    materialize_real_computer_packs,
    verify_creative_studio_artifact_proof,
    verify_sealed_pack_manifest,
)


@dataclass(frozen=True)
class _FakeApp:
    app_id: str
    display_name: str
    domain: str
    channels: tuple[str, ...]


@dataclass(frozen=True)
class _FakeRegistry:
    apps: tuple[_FakeApp, ...]


class TestRealComputerCreativeStudioPack:
    def test_build_seal_and_materialize_idempotent(self, tmp_path: Path) -> None:
        manifest, _script = build_real_computer_pack_manifest("real-computer-creative-studio")
        assert manifest.skill_id == "real-computer-creative-studio"
        assert manifest.schema_version == "2.0"

        first = materialize_real_computer_packs(
            tmp_path, skill_ids=["real-computer-creative-studio"]
        )
        assert first["materialized"] == ["real-computer-creative-studio"]
        assert first["skipped"] == []

        manifest_path = tmp_path / "real-computer-creative-studio" / "v1.manifest.json"
        script_path = tmp_path / "real-computer-creative-studio" / "v1_script.py"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        ok, reason = verify_sealed_pack_manifest(payload, script_path=script_path)
        assert ok is True, reason

        second = materialize_real_computer_packs(
            tmp_path, skill_ids=["real-computer-creative-studio"]
        )
        assert second["materialized"] == []
        assert second["skipped"] == ["real-computer-creative-studio"]

    def test_tampered_seal_rejected(self, tmp_path: Path) -> None:
        materialize_real_computer_packs(tmp_path, skill_ids=["real-computer-creative-studio"])
        manifest_path = tmp_path / "real-computer-creative-studio" / "v1.manifest.json"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["workflow_name"] = "Tampered Name"
        ok, reason = verify_sealed_pack_manifest(payload)
        assert ok is False
        assert "mismatch" in reason.lower()


class TestCreativeStudioArtifactProofVerifier:
    def test_verifies_non_empty_pixel_audio_asset_with_bucket_a_privacy(
        self, tmp_path: Path
    ) -> None:
        pixel_file = tmp_path / "render_frame.png"
        audio_file = tmp_path / "score_mix.wav"
        asset_file = tmp_path / "model_cc0.glb"
        pixel_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixeldata")
        audio_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        asset_file.write_bytes(b"glTF\x02\x00\x00\x00asset")

        spec = REAL_COMPUTER_PACK_SPECS["real-computer-creative-studio"]
        receipt = verify_creative_studio_artifact_proof(
            [
                {"modality": "pixel", "path": str(pixel_file)},
                {"modality": "audio", "path": str(audio_file)},
                {"modality": "asset", "path": str(asset_file)},
            ],
            steps=spec.steps,
        )
        assert receipt["ok"] is True
        assert receipt["verified_count"] == 3
        assert receipt["bucket_a_private"] is True
        assert receipt["stage_b_paused"] is True
        assert receipt["commit_allowed"] is False
        for art in receipt["verified_artifacts"]:
            assert art["size_bytes"] > 0
            assert len(art["sha256"]) == 64
            assert art["local_only"] is True
            assert "/Users/" not in art["path"]
            assert "\\Users\\" not in art["path"]

    def test_rejects_empty_and_missing_artifacts_and_bare_ok(self, tmp_path: Path) -> None:
        empty_res = verify_creative_studio_artifact_proof([])
        assert empty_res["ok"] is False
        assert empty_res["commit_allowed"] is False

        zero_file = tmp_path / "empty.png"
        zero_file.write_bytes(b"")
        res = verify_creative_studio_artifact_proof(
            [
                {"modality": "pixel", "path": str(zero_file)},
                {"modality": "audio", "path": str(tmp_path / "missing.wav")},
                {"modality": "asset"},
            ]
        )
        assert res["ok"] is False
        assert res["verified_count"] == 0
        assert len(res["violations"]) == 3

    def test_rejects_hollowing_steps_even_with_valid_media(self) -> None:
        res = verify_creative_studio_artifact_proof(
            [{"modality": "pixel", "bytes_content": b"\x89PNGdata"}],
            steps=[
                {
                    "step_index": 0,
                    "step_kind": "desktop",
                    "modality": "desktop",
                    "action": "run_bpy_script",
                    "params": {"input_mode": "hardware_input", "cmd": "blender --background"},
                }
            ],
        )
        assert res["ok"] is False
        assert any("hollowing" in v.lower() for v in res["violations"])


class TestMotorNodeSequencePurity:
    def test_accepts_pure_hardware_sequence(self) -> None:
        policy = DeoptPolicy()
        nodes = [
            hw_move(10, 20, deopt_policy=policy),
            hw_click(10, 20, deopt_policy=policy),
            hw_drag(10, 20, 80, 90, deopt_policy=policy),
            hw_scroll(80, 90, dy=-2, deopt_policy=policy),
            hw_type("hello", deopt_policy=policy),
            hw_hotkey(["ctrl", "s"], deopt_policy=policy),
        ]
        actions = verify_motor_node_sequence_purity(nodes)
        assert actions == ["hw_move", "hw_click", "hw_drag", "hw_scroll", "hw_type", "hw_hotkey"]

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"action": "hw_type", "params": {"text": "import bpy; bpy.ops.render.render()"}},
            {"action": "hw_type", "params": {"text": "reaper -renderproject demo.rpp"}},
            {"action": "hw_type", "params": {"text": "Runtime.evaluate('1+1')"}},
            {"action": "hw_type", "params": {"text": "SendMessage WM_SETTEXT"}},
        ],
    )
    def test_rejects_hollowing_shortcuts(self, bad_payload: dict[str, object]) -> None:
        with pytest.raises(InputPurityViolationError):
            input_purity_gate(bad_payload)


class TestCrossAppComposerCanonLaw1:
    @pytest.mark.parametrize(
        "bad_text",
        [
            "render scene using bpy script",
            "launch blender --background --python build.py",
            "call reaper -renderproject score.rpp",
            "use Runtime.evaluate on tab",
            "inject text via WM_SETTEXT",
        ],
    )
    def test_validate_canon_law_1_rejects_hollowing(self, bad_text: str) -> None:
        with pytest.raises(CanonLawViolationError):
            validate_canon_law_1(bad_text, context="test")

    def test_compose_rejects_hollowing_goal_and_action(self) -> None:
        registry = _FakeRegistry(
            apps=(
                _FakeApp("browser_a", "Browser A", "browser", ("uia",)),
                _FakeApp("studio_b", "Studio B", "creative_3d", ("uia",)),
                _FakeApp("daw_c", "DAW C", "audio", ("uia",)),
            )
        )
        composer = CrossAppSmartScriptComposer(registry=registry)
        with pytest.raises(CanonLawViolationError):
            composer.compose("build scene using bpy automation")

        bad_planner = lambda _goal, _apps: {
            "actions": {"studio_b": "reaper -renderproject project.rpp"}
        }
        composer_bad = CrossAppSmartScriptComposer(
            registry=registry, s2_planner_fn=bad_planner
        )
        with pytest.raises(CanonLawViolationError):
            composer_bad.compose("create creative studio scene")

    def test_compose_valid_multi_app_creative_dag_has_proof_gates_and_no_cap(self) -> None:
        registry = _FakeRegistry(
            apps=(
                _FakeApp("browser_a", "Browser A", "browser", ("uia",)),
                _FakeApp("studio_b", "Studio B", "creative_3d", ("uia",)),
                _FakeApp("daw_c", "DAW C", "audio", ("uia",)),
            )
        )
        composer = CrossAppSmartScriptComposer(registry=registry)
        receipt = composer.compose("browser fetch creative studio render and audio score")
        assert len(receipt.lanes) == 3
        assert len(receipt.handoffs) == 2
        assert all(gate.reject_bare_ok_json for gate in receipt.proof_gates)
        parallel_nodes = [n for n in receipt.plan.nodes if n.kind == "parallel"]
        assert len(parallel_nodes) == 1
        assert parallel_nodes[0].spec["max_concurrency"] is None
