"""Behavioral tests for fail-closed render provenance verification and E2E integration."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucibles.render_provenance_verifier import (
    GENERIC_BANNED_SHORTCUT_TOKENS,
    SCHEMA_VERSION,
    VALID_HARDWARE_EVENT_KINDS,
    VALID_HARDWARE_SOURCES,
    VALID_MEDIA_KINDS,
    HardwareInputEvent,
    ProvenanceVerificationResult,
    RenderArtifactMeta,
    RenderProvenanceBundle,
    build_render_provenance_bundle,
    compute_bytes_sha256,
    compute_file_sha256,
    compute_provenance_binding_sha256,
    compute_trace_chain_sha256,
    verify_render_provenance,
)
from fractalpus.crucibles.studio_e2e_orchestrator import (
    GearStep,
    StudioSeatSpec,
    orchestrate_studio_e2e,
)

_FIXED_TS = "2027-01-01T00:00:00Z"
_SESSION_ID = "sess-provenance-001"
_SEAT_ID = "seat-alpha"


def _make_events(
    *,
    count: int = 2,
    source: str | None = None,
    event_kind: str | None = None,
    timestamp_utc: str = _FIXED_TS,
    shortcut_tag: str = "",
) -> tuple[HardwareInputEvent, ...]:
    valid_source = source if source is not None else min(VALID_HARDWARE_SOURCES)
    valid_kind = event_kind if event_kind is not None else min(VALID_HARDWARE_EVENT_KINDS)
    return tuple(
        HardwareInputEvent(
            seq=i,
            event_kind=valid_kind,
            source=valid_source,
            timestamp_utc=timestamp_utc,
            payload_sha256=compute_bytes_sha256(f"ev-{i}".encode()),
            shortcut_tag=shortcut_tag,
        )
        for i in range(1, count + 1)
    )


def _make_bundle(
    *,
    artifact_id: str = "art-001",
    media_kind: str = "audio",
    seat_id: str = _SEAT_ID,
    session_id: str = _SESSION_ID,
    artifact_bytes: bytes | None = b"synthetic-render-payload-bytes",
    artifact_path: Path | None = None,
    events: tuple[HardwareInputEvent, ...] | None = None,
    shortcut_tag: str = "",
    shortcut_tags: tuple[str, ...] = (),
) -> RenderProvenanceBundle:
    ev = _make_events() if events is None else events
    return build_render_provenance_bundle(
        artifact_id=artifact_id,
        media_kind=media_kind,
        seat_id=seat_id,
        session_id=session_id,
        events=ev,
        artifact_bytes=artifact_bytes if artifact_path is None else None,
        artifact_path=artifact_path,
        created_utc=_FIXED_TS,
        shortcut_tag=shortcut_tag,
        shortcut_tags=shortcut_tags,
    )


def _make_seat(seat_id: str = _SEAT_ID) -> StudioSeatSpec:
    return StudioSeatSpec(
        seat_id=seat_id,
        role="operator",
        app_name="studio_a",
        desktop_id=f"desktop-{seat_id}",
        isolated=True,
    )


def _make_step(step_id: str = "step-1", seat_id: str = _SEAT_ID) -> GearStep:
    return GearStep(
        step_id=step_id,
        gear="S1",
        seat_id=seat_id,
        action="render_artifact",
        evidence_kind="live_verified",
        used_hardware_input=True,
    )


# ---------------------------------------------------------------------------
# 1. Valid provenance verification (bytes & file) across all media kinds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("media_kind", sorted(VALID_MEDIA_KINDS))
def test_valid_provenance_bytes_all_media_kinds(media_kind: str) -> None:
    payload = f"valid-{media_kind}-stream-data".encode()
    bundle = _make_bundle(media_kind=media_kind, artifact_bytes=payload)

    result = verify_render_provenance(
        bundle,
        artifact_bytes=payload,
        expected_session_id=_SESSION_ID,
        expected_seat_id=_SEAT_ID,
    )

    assert isinstance(result, ProvenanceVerificationResult)
    assert result.ok is True
    assert result.evidence_kind == "live_verified"
    assert not result.rejected_shortcuts


@pytest.mark.parametrize("media_kind", sorted(VALID_MEDIA_KINDS))
def test_valid_provenance_file_all_media_kinds(tmp_path: Path, media_kind: str) -> None:
    payload = f"valid-file-{media_kind}-stream-data".encode()
    artifact_file = tmp_path / f"render_{media_kind}.bin"
    artifact_file.write_bytes(payload)

    bundle = _make_bundle(media_kind=media_kind, artifact_path=artifact_file)
    file_sha, file_size = compute_file_sha256(artifact_file)
    assert bundle.artifact.sha256 == file_sha
    assert bundle.artifact.size_bytes == file_size

    result = verify_render_provenance(
        bundle,
        artifact_path=artifact_file,
        expected_session_id=_SESSION_ID,
        expected_seat_id=_SEAT_ID,
    )

    assert result.ok is True
    assert result.evidence_kind == "live_verified"
    assert not result.rejected_shortcuts


# ---------------------------------------------------------------------------
# 2. Serialization round-trip
# ---------------------------------------------------------------------------


def test_bundle_serialization_roundtrip_dict_and_from_dict() -> None:
    payload = b"roundtrip-render-bytes"
    bundle = _make_bundle(media_kind="audiovisual", artifact_bytes=payload)
    as_dict = bundle.to_dict()

    rehydrated = RenderProvenanceBundle.from_dict(as_dict)
    assert rehydrated == bundle

    res_dict = verify_render_provenance(
        as_dict,
        artifact_bytes=payload,
        expected_session_id=_SESSION_ID,
        expected_seat_id=_SEAT_ID,
    )
    res_obj = verify_render_provenance(
        rehydrated,
        artifact_bytes=payload,
        expected_session_id=_SESSION_ID,
        expected_seat_id=_SEAT_ID,
    )

    assert res_dict.ok is True
    assert res_dict.evidence_kind == "live_verified"
    assert res_obj.ok is True
    assert res_obj.evidence_kind == "live_verified"


# ---------------------------------------------------------------------------
# 3. Hollowing / bypass shortcuts rejected
# ---------------------------------------------------------------------------


def test_generic_banned_shortcut_token_rejected() -> None:
    banned_token = min(GENERIC_BANNED_SHORTCUT_TOKENS)
    payload = b"shortcut-generic-payload"
    bundle = _make_bundle(artifact_bytes=payload, shortcut_tag=banned_token)

    result = verify_render_provenance(bundle, artifact_bytes=payload)

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert banned_token in result.rejected_shortcuts


@pytest.mark.parametrize("substr", ["mock", "bypass", "headless", "synthetic"])
def test_substring_banned_shortcut_rejected(substr: str) -> None:
    tag = f"custom_{substr}_path"
    payload = b"shortcut-substring-payload"
    bundle = _make_bundle(artifact_bytes=payload, shortcut_tags=(tag,))

    result = verify_render_provenance(bundle, artifact_bytes=payload)

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert tag in result.rejected_shortcuts


def test_extra_banned_shortcuts_rejected_in_all_locations() -> None:
    extra = frozenset({"disallowed_cli_route"})
    payload = b"extra-banned-payload"

    b_art = _make_bundle(artifact_bytes=payload, shortcut_tag="disallowed_cli_route")
    r_art = verify_render_provenance(
        b_art, artifact_bytes=payload, extra_banned_shortcuts=extra
    )
    assert r_art.ok is False
    assert r_art.evidence_kind == "unit_verified"
    assert "disallowed_cli_route" in r_art.rejected_shortcuts

    b_tags = _make_bundle(artifact_bytes=payload, shortcut_tags=("disallowed_cli_route",))
    r_tags = verify_render_provenance(
        b_tags, artifact_bytes=payload, extra_banned_shortcuts=extra
    )
    assert r_tags.ok is False
    assert r_tags.evidence_kind == "unit_verified"
    assert "disallowed_cli_route" in r_tags.rejected_shortcuts

    ev = _make_events(shortcut_tag="disallowed_cli_route")
    b_ev = _make_bundle(artifact_bytes=payload, events=ev)
    r_ev = verify_render_provenance(
        b_ev, artifact_bytes=payload, extra_banned_shortcuts=extra
    )
    assert r_ev.ok is False
    assert r_ev.evidence_kind == "unit_verified"
    assert "disallowed_cli_route" in r_ev.rejected_shortcuts


# ---------------------------------------------------------------------------
# 4. Trace integrity failures
# ---------------------------------------------------------------------------


def test_trace_empty_events_rejected() -> None:
    payload = b"empty-events-payload"
    bundle = _make_bundle(artifact_bytes=payload, events=())
    result = verify_render_provenance(bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_trace_unattributed_source_rejected() -> None:
    payload = b"bad-source-payload"
    ev = _make_events(source="unknown_script_source")
    bundle = _make_bundle(artifact_bytes=payload, events=ev)
    result = verify_render_provenance(bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_trace_invalid_event_kind_rejected() -> None:
    payload = b"bad-kind-payload"
    ev = _make_events(event_kind="rpc_call")
    bundle = _make_bundle(artifact_bytes=payload, events=ev)
    result = verify_render_provenance(bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_trace_missing_timestamp_rejected() -> None:
    payload = b"missing-ts-payload"
    ev = _make_events(timestamp_utc="")
    bundle = _make_bundle(artifact_bytes=payload, events=ev)
    result = verify_render_provenance(bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_trace_non_monotonic_and_duplicate_seq_rejected() -> None:
    payload = b"bad-seq-payload"
    src = min(VALID_HARDWARE_SOURCES)
    kind = min(VALID_HARDWARE_EVENT_KINDS)

    dup_events = (
        HardwareInputEvent(seq=1, event_kind=kind, source=src, timestamp_utc=_FIXED_TS),
        HardwareInputEvent(seq=1, event_kind=kind, source=src, timestamp_utc=_FIXED_TS),
    )
    b_dup = _make_bundle(artifact_bytes=payload, events=dup_events)
    r_dup = verify_render_provenance(b_dup, artifact_bytes=payload)
    assert r_dup.ok is False
    assert r_dup.evidence_kind == "unit_verified"

    non_mono_events = (
        HardwareInputEvent(seq=5, event_kind=kind, source=src, timestamp_utc=_FIXED_TS),
        HardwareInputEvent(seq=2, event_kind=kind, source=src, timestamp_utc=_FIXED_TS),
    )
    b_nm = _make_bundle(artifact_bytes=payload, events=non_mono_events)
    r_nm = verify_render_provenance(b_nm, artifact_bytes=payload)
    assert r_nm.ok is False
    assert r_nm.evidence_kind == "unit_verified"


# ---------------------------------------------------------------------------
# 5. Tamper & binding failures
# ---------------------------------------------------------------------------


def test_tampered_artifact_bytes_rejected() -> None:
    payload = b"original-bytes"
    bundle = _make_bundle(artifact_bytes=payload)
    result = verify_render_provenance(bundle, artifact_bytes=b"tampered-bytes")
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_tampered_file_on_disk_rejected(tmp_path: Path) -> None:
    artifact_file = tmp_path / "disk_render.bin"
    artifact_file.write_bytes(b"original-disk-bytes")
    bundle = _make_bundle(artifact_path=artifact_file)

    artifact_file.write_bytes(b"tampered-disk-bytes")
    result = verify_render_provenance(bundle, artifact_path=artifact_file)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_missing_file_on_disk_rejected(tmp_path: Path) -> None:
    artifact_file = tmp_path / "missing_render.bin"
    artifact_file.write_bytes(b"temporary-disk-bytes")
    bundle = _make_bundle(artifact_path=artifact_file)
    artifact_file.unlink()

    result = verify_render_provenance(bundle, artifact_path=artifact_file)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_tampered_size_bytes_rejected() -> None:
    payload = b"size-check-payload"
    bundle = _make_bundle(artifact_bytes=payload)
    bad_art = replace(bundle.artifact, size_bytes=bundle.artifact.size_bytes + 1)
    bad_bundle = replace(bundle, artifact=bad_art)
    result = verify_render_provenance(bad_bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_tampered_trace_chain_sha256_rejected() -> None:
    payload = b"trace-chain-payload"
    bundle = _make_bundle(artifact_bytes=payload)
    bad_chain = "0" * 64
    assert bad_chain != compute_trace_chain_sha256(bundle.events)
    bad_bundle = replace(bundle, trace_chain_sha256=bad_chain)
    result = verify_render_provenance(bad_bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_tampered_binding_sha256_rejected() -> None:
    payload = b"binding-payload"
    bundle = _make_bundle(artifact_bytes=payload)
    bad_binding = "f" * 64
    assert bad_binding != compute_provenance_binding_sha256(
        artifact_sha256=bundle.artifact.sha256,
        trace_chain_sha256=bundle.trace_chain_sha256,
        session_id=bundle.artifact.session_id,
        seat_id=bundle.artifact.seat_id,
        media_kind=bundle.artifact.media_kind,
    )
    bad_bundle = replace(bundle, binding_sha256=bad_binding)
    result = verify_render_provenance(bad_bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_mismatched_session_and_seat_rejected() -> None:
    payload = b"session-seat-payload"
    bundle = _make_bundle(artifact_bytes=payload)

    r_sess = verify_render_provenance(
        bundle, artifact_bytes=payload, expected_session_id="other-session"
    )
    assert r_sess.ok is False
    assert r_sess.evidence_kind == "unit_verified"

    r_seat = verify_render_provenance(
        bundle, artifact_bytes=payload, expected_seat_id="other-seat"
    )
    assert r_seat.ok is False
    assert r_seat.evidence_kind == "unit_verified"


# ---------------------------------------------------------------------------
# 6. Metadata & malformed input failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["artifact_id", "created_utc", "seat_id", "session_id"])
def test_missing_required_metadata_fields_rejected(field: str) -> None:
    payload = b"metadata-payload"
    bundle = _make_bundle(artifact_bytes=payload)
    bad_art = replace(bundle.artifact, **{field: ""})
    bad_bundle = replace(bundle, artifact=bad_art)
    result = verify_render_provenance(bad_bundle, artifact_bytes=payload)
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_invalid_media_kind_sha256_size_and_schema_version_rejected() -> None:
    payload = b"bad-meta-values"
    bundle = _make_bundle(artifact_bytes=payload)

    r_media = verify_render_provenance(
        replace(bundle, artifact=replace(bundle.artifact, media_kind="hologram")),
        artifact_bytes=payload,
    )
    assert r_media.ok is False

    r_sha = verify_render_provenance(
        replace(bundle, artifact=replace(bundle.artifact, sha256="not-a-hex-sha")),
        artifact_bytes=payload,
    )
    assert r_sha.ok is False

    r_size = verify_render_provenance(
        replace(bundle, artifact=replace(bundle.artifact, size_bytes=0)),
        artifact_bytes=payload,
    )
    assert r_size.ok is False

    r_schema = verify_render_provenance(
        replace(bundle, schema_version=f"{SCHEMA_VERSION}-bad"),
        artifact_bytes=payload,
    )
    assert r_schema.ok is False


@pytest.mark.parametrize(
    "malformed",
    [
        "not-a-bundle",
        12345,
        {},
        {"schema_version": SCHEMA_VERSION},
        {"schema_version": SCHEMA_VERSION, "artifact": {}, "events": "not-a-list"},
        {
            "schema_version": SCHEMA_VERSION,
            "artifact": RenderArtifactMeta(
                artifact_id="a",
                media_kind="audio",
                sha256="a" * 64,
                size_bytes=1,
                created_utc=_FIXED_TS,
                seat_id=_SEAT_ID,
                session_id=_SESSION_ID,
            ).to_dict(),
            "events": ["not-an-event-dict"],
            "trace_chain_sha256": "0" * 64,
            "binding_sha256": "0" * 64,
        },
    ],
)
def test_malformed_bundle_input_rejected_fail_closed(malformed: Any) -> None:
    result = verify_render_provenance(malformed, artifact_bytes=b"x")
    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


# ---------------------------------------------------------------------------
# 7. studio_e2e_orchestrator integration
# ---------------------------------------------------------------------------


def test_orchestrator_valid_render_provenance_passes_live_verified() -> None:
    payload = b"studio-live-render-bytes"
    bundle = _make_bundle(artifact_bytes=payload)
    seat = _make_seat()
    step = _make_step()

    def runner(_seat: StudioSeatSpec, _step: GearStep) -> dict[str, Any]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "render_provenance": bundle.to_dict(),
            "artifact_bytes": payload,
            "detail": "rendered with hardware input",
        }

    result = orchestrate_studio_e2e(
        [seat],
        [step],
        runner=runner,
        session_id=_SESSION_ID,
        require_render_provenance=True,
    )

    assert result.ok is True
    assert result.evidence_kind == "live_verified"
    assert not result.rejected_shortcuts


def test_orchestrator_tampered_render_provenance_fails_closed() -> None:
    payload = b"studio-original-bytes"
    bundle = _make_bundle(artifact_bytes=payload)
    seat = _make_seat()
    step = _make_step()

    def runner(_seat: StudioSeatSpec, _step: GearStep) -> dict[str, Any]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "render_provenance": bundle.to_dict(),
            "artifact_bytes": b"studio-tampered-bytes",
        }

    result = orchestrate_studio_e2e(
        [seat],
        [step],
        runner=runner,
        session_id=_SESSION_ID,
        require_render_provenance=True,
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_orchestrator_hollowing_shortcut_in_provenance_fails_closed() -> None:
    payload = b"studio-shortcut-bytes"
    banned = min(GENERIC_BANNED_SHORTCUT_TOKENS)
    bundle = _make_bundle(artifact_bytes=payload, shortcut_tag=banned)
    seat = _make_seat()
    step = _make_step()

    def runner(_seat: StudioSeatSpec, _step: GearStep) -> dict[str, Any]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "render_provenance": bundle.to_dict(),
            "artifact_bytes": payload,
        }

    result = orchestrate_studio_e2e(
        [seat],
        [step],
        runner=runner,
        session_id=_SESSION_ID,
        require_render_provenance=True,
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"
    assert banned in result.rejected_shortcuts


def test_orchestrator_require_render_provenance_missing_fails_closed() -> None:
    seat = _make_seat()
    step = _make_step()

    def runner(_seat: StudioSeatSpec, _step: GearStep) -> dict[str, Any]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
        }

    result = orchestrate_studio_e2e(
        [seat],
        [step],
        runner=runner,
        session_id=_SESSION_ID,
        require_render_provenance=True,
    )

    assert result.ok is False
    assert result.evidence_kind == "unit_verified"


def test_orchestrator_backwards_compat_without_require_render_provenance() -> None:
    seat = _make_seat()
    step = _make_step()

    def runner(_seat: StudioSeatSpec, _step: GearStep) -> dict[str, Any]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "detail": "legacy step without provenance",
        }

    result = orchestrate_studio_e2e(
        [seat],
        [step],
        runner=runner,
        session_id=_SESSION_ID,
    )

    assert result.ok is True
    assert result.evidence_kind == "live_verified"
