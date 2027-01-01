"""Regression tests for AL-1 render provenance evidence_kind honesty."""

from __future__ import annotations

from pathlib import Path

from fractalpus.crucibles.render_provenance_verifier import (
    HardwareInputEvent,
    RenderProvenanceBundle,
    build_render_provenance_bundle,
    verify_render_provenance,
)

_SAMPLE_BYTES = b"fractalpus-al1-honesty-sample-artifact-bytes"


def _make_events() -> tuple[HardwareInputEvent, ...]:
    return (
        HardwareInputEvent(
            seq=1,
            event_kind="mouse_move",
            source="os_hardware",
            timestamp_utc="2027-01-01T00:00:01+00:00",
        ),
        HardwareInputEvent(
            seq=2,
            event_kind="mouse_click",
            source="hid_hardware",
            timestamp_utc="2027-01-01T00:00:02+00:00",
        ),
    )


def _make_bundle(artifact_bytes: bytes = _SAMPLE_BYTES) -> RenderProvenanceBundle:
    return build_render_provenance_bundle(
        artifact_id="art-al1-001",
        media_kind="visual",
        seat_id="seat-al1",
        session_id="sess-al1",
        events=_make_events(),
        artifact_bytes=artifact_bytes,
        created_utc="2027-01-01T00:00:03+00:00",
    )


def test_metadata_only_never_emits_live_verified() -> None:
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_bytes=None,
        artifact_path=None,
    )

    assert result.ok is True
    assert result.evidence_kind == "unit_verified"
    assert result.reasons == ()


def test_verified_artifact_bytes_emits_live_verified() -> None:
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_bytes=_SAMPLE_BYTES,
    )

    assert result.ok is True
    assert result.evidence_kind == "live_verified"
    assert result.reasons == ()


def test_verified_artifact_path_emits_live_verified(tmp_path: Path) -> None:
    artifact_file = tmp_path / "rendered.bin"
    artifact_file.write_bytes(_SAMPLE_BYTES)
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_path=artifact_file,
    )

    assert result.ok is True
    assert result.evidence_kind == "live_verified"
    assert result.reasons == ()


def test_tampered_artifact_bytes_fails_closed_as_unit_verified() -> None:
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_bytes=b"tampered-artifact-bytes",
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert result.reasons


def test_tampered_artifact_path_fails_closed_as_unit_verified(tmp_path: Path) -> None:
    artifact_file = tmp_path / "tampered.bin"
    artifact_file.write_bytes(b"tampered-file-bytes")
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_path=artifact_file,
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert result.reasons


def test_missing_artifact_path_fails_closed_as_unit_verified(tmp_path: Path) -> None:
    missing_file = tmp_path / "does-not-exist.bin"
    bundle = _make_bundle()

    result = verify_render_provenance(
        bundle,
        artifact_path=missing_file,
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert result.reasons


def test_bundle_and_dict_metadata_only_behave_identically() -> None:
    bundle = _make_bundle()

    bundle_result = verify_render_provenance(bundle)
    dict_result = verify_render_provenance(bundle.to_dict())

    assert bundle_result.ok is True
    assert dict_result.ok is True
    assert bundle_result.evidence_kind == "unit_verified"
    assert dict_result.evidence_kind == "unit_verified"
    assert bundle_result.reasons == dict_result.reasons
