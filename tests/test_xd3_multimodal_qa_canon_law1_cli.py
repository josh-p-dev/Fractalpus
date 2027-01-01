"""Tests for XD-3 (#7374) Canon Law 1 proof bundle schema and CLI validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.multimodal_qa.__main__ import main
from fractalpus.multimodal_qa.types import (
    PROOF_BUNDLE_SCHEMA_VERSION,
    ActionProvenance,
    ProofArtifact,
    ProofBundle,
    validate_proof_bundle,
)

_FAKE_SHA_A = "a" * 64
_FAKE_SHA_B = "b" * 64


def _make_bundle(
    *,
    bundle_id: str = "bundle-001",
    label: str = "Synthetic Canon Law 1 proof",
    modality: str = "visual",
    artifacts: tuple[ProofArtifact, ...] | None = None,
    provenance: ActionProvenance | None = None,
    metadata: dict[str, object] | None = None,
) -> ProofBundle:
    if artifacts is None:
        if modality == "visual":
            artifacts = (
                ProofArtifact(
                    path="proofs/frame_01.png",
                    kind="screenshot",
                    sha256=_FAKE_SHA_A,
                    modality="visual",
                    notes="synthetic frame",
                ),
            )
        elif modality == "audio":
            artifacts = (
                ProofArtifact(
                    path="proofs/clip_01.wav",
                    kind="audio",
                    sha256=_FAKE_SHA_B,
                    modality="audio",
                    notes="synthetic audio",
                ),
            )
        else:
            artifacts = (
                ProofArtifact(
                    path="proofs/frame_01.png",
                    kind="screenshot",
                    sha256=_FAKE_SHA_A,
                    modality="visual",
                ),
                ProofArtifact(
                    path="proofs/clip_01.wav",
                    kind="audio",
                    sha256=_FAKE_SHA_B,
                    modality="audio",
                ),
            )
    if provenance is None:
        provenance = ActionProvenance(
            perception_modes=("wgc_pixels", "jev_vision"),
            action_modes=("os_mouse", "os_keyboard"),
            target_app="synthetic-app",
            raw_command_or_driver="ghost-hands-hardware",
        )
    return ProofBundle(
        bundle_id=bundle_id,
        label=label,
        modality=modality,
        artifacts=artifacts,
        provenance=provenance,
        schema_version=PROOF_BUNDLE_SCHEMA_VERSION,
        created_utc="2026-12-31T00:00:00Z",
        metadata={} if metadata is None else metadata,
    )


@pytest.mark.parametrize("modality", ["visual", "audio", "visual_audio"])
def test_valid_proof_bundles_round_trip_and_validate(modality: str) -> None:
    bundle = _make_bundle(modality=modality)
    as_dict = bundle.to_dict()
    rebuilt = ProofBundle.from_dict(as_dict)
    assert rebuilt == bundle
    result = validate_proof_bundle(rebuilt)
    assert result.valid is True
    assert result.issues == ()
    assert result.modality == modality
    assert result.schema_version == PROOF_BUNDLE_SCHEMA_VERSION


def test_invalid_bundles_missing_and_mismatched_fields() -> None:
    missing = validate_proof_bundle({"bundle_id": "only-id"})
    assert missing.valid is False
    codes = {issue.code for issue in missing.issues}
    assert "MISSING_FIELD" in codes

    bad_mod = _make_bundle(modality="visual").to_dict()
    bad_mod["modality"] = "hologram"
    assert any(i.code == "INVALID_MODALITY" for i in validate_proof_bundle(bad_mod).issues)

    empty_artifacts = _make_bundle(modality="visual").to_dict()
    empty_artifacts["artifacts"] = []
    assert any(i.code == "EMPTY_ARTIFACTS" for i in validate_proof_bundle(empty_artifacts).issues)

    mismatch = _make_bundle(
        modality="visual_audio",
        artifacts=(
            ProofArtifact(
                path="proofs/only_visual.png",
                kind="screenshot",
                sha256=_FAKE_SHA_A,
                modality="visual",
            ),
        ),
    )
    assert any(i.code == "MODALITY_COVERAGE_MISMATCH" for i in validate_proof_bundle(mismatch).issues)

    bad_sha = _make_bundle(
        artifacts=(
            ProofArtifact(
                path="proofs/frame_01.png",
                kind="screenshot",
                sha256="not-a-sha256",
                modality="visual",
            ),
        ),
    )
    assert any(i.code == "INVALID_SHA256" for i in validate_proof_bundle(bad_sha).issues)

    bad_modes = _make_bundle(
        provenance=ActionProvenance(
            perception_modes=("uia_write_hack",),
            action_modes=("cdp_eval_hack",),
        )
    )
    mode_codes = {i.code for i in validate_proof_bundle(bad_modes).issues}
    assert "INVALID_PERCEPTION_MODE" in mode_codes
    assert "INVALID_ACTION_MODE" in mode_codes


@pytest.mark.parametrize(
    "marker",
    [
        "blender --background",
        "bpy",
        "fluidsynth",
        "reaper -renderproject",
        "WM_SETTEXT",
        "Runtime.evaluate",
    ],
)
def test_canon_law1_bypass_markers_rejected(marker: str) -> None:
    bundle = _make_bundle(
        provenance=ActionProvenance(
            perception_modes=("wgc_pixels",),
            action_modes=("os_mouse",),
            target_app="creative-app",
            raw_command_or_driver=f"invoked via {marker} shortcut",
        )
    )
    result = validate_proof_bundle(bundle)
    assert result.valid is False
    assert any(issue.code == "CANON_LAW1_BYPASS" for issue in result.issues)


def test_cli_validate_proof_bundle_valid_and_invalid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    valid_file = tmp_path / "valid_bundle.json"
    valid_file.write_text(json.dumps(_make_bundle(modality="visual_audio").to_dict()), encoding="utf-8")

    rc_text = main(["validate-proof-bundle", str(valid_file)])
    assert rc_text == 0
    assert "[PASS]" in capsys.readouterr().out

    rc_json = main(["validate-proof-bundle", str(valid_file), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["valid"] is True
    assert parsed["modality"] == "visual_audio"

    missing_rc = main(["validate-proof-bundle", str(tmp_path / "missing.json"), "--json"])
    assert missing_rc == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    bad_json_file = tmp_path / "bad.json"
    bad_json_file.write_text("{not valid json", encoding="utf-8")
    assert main(["validate-proof-bundle", str(bad_json_file)]) == 1
    capsys.readouterr()

    bypass_file = tmp_path / "bypass.json"
    bypass_bundle = _make_bundle(
        metadata={"note": "used blender --background to fake render"}
    )
    bypass_file.write_text(json.dumps(bypass_bundle.to_dict()), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.multimodal_qa", "validate-proof-bundle", str(bypass_file), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    bypass_out = json.loads(proc.stdout)
    assert bypass_out["valid"] is False
    assert any(issue["code"] == "CANON_LAW1_BYPASS" for issue in bypass_out["issues"])
