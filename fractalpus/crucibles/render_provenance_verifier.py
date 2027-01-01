"""Cryptographic provenance verification for rendered media artifacts.

Pure Python standard-library module that binds rendered audio, visual, or
audiovisual artifacts to a tamper-evident hash chain of real hardware input
events, failing closed on missing metadata, bypass/shortcut tags, non-hardware
event sources, broken hash chains, or mismatched artifact bytes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "1.0"
GENESIS_CHAIN_SEED: str = "fractalpus:render-provenance:v1:genesis"
VALID_MEDIA_KINDS: frozenset[str] = frozenset({"audio", "visual", "audiovisual"})
VALID_HARDWARE_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_down",
        "key_up",
        "key_press",
    }
)
VALID_HARDWARE_SOURCES: frozenset[str] = frozenset(
    {
        "os_hardware",
        "hid_hardware",
        "hardware_mouse",
        "hardware_keyboard",
    }
)
GENERIC_BANNED_SHORTCUT_TOKENS: frozenset[str] = frozenset(
    {
        "cli_render",
        "headless_render",
        "script_bypass",
        "mock_only",
        "synthetic_bypass",
        "api_bypass",
        "rpc_bypass",
        "eval_bypass",
        "direct_file_write",
        "background_render",
        "unattributed",
        "simulated_input",
    }
)
BANNED_SHORTCUT_SUBSTRINGS: tuple[str, ...] = (
    "mock",
    "bypass",
    "headless",
    "synthetic",
)

_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdef")
_SHA256_HEX_LEN: int = 64
_FILE_READ_CHUNK_BYTES: int = 65536


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _is_valid_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == _SHA256_HEX_LEN
        and all(ch in _HEX_DIGITS for ch in value)
    )


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_banned_shortcut(tag: str, extra_banned: frozenset[str]) -> bool:
    normalized = tag.strip().lower()
    if not normalized:
        return False
    if normalized in GENERIC_BANNED_SHORTCUT_TOKENS or normalized in extra_banned:
        return True
    return any(sub in normalized for sub in BANNED_SHORTCUT_SUBSTRINGS)


@dataclass(frozen=True)
class HardwareInputEvent:
    """Single attributed hardware input event in a provenance trace."""

    seq: int
    event_kind: str
    source: str
    timestamp_utc: str
    payload_sha256: str = ""
    shortcut_tag: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_kind": self.event_kind,
            "source": self.source,
            "timestamp_utc": self.timestamp_utc,
            "payload_sha256": self.payload_sha256,
            "shortcut_tag": self.shortcut_tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareInputEvent:
        if not isinstance(data, Mapping):
            raise TypeError("HardwareInputEvent data must be a mapping")
        for key in ("seq", "event_kind", "source", "timestamp_utc"):
            if key not in data:
                raise ValueError(f"HardwareInputEvent missing required field: {key}")
        seq = data["seq"]
        if not _is_non_bool_int(seq):
            raise ValueError("HardwareInputEvent.seq must be an int")
        event_kind = data["event_kind"]
        source = data["source"]
        timestamp_utc = data["timestamp_utc"]
        payload_sha256 = data.get("payload_sha256", "")
        shortcut_tag = data.get("shortcut_tag", "")
        if not all(
            isinstance(v, str)
            for v in (event_kind, source, timestamp_utc, payload_sha256, shortcut_tag)
        ):
            raise ValueError("HardwareInputEvent string fields must be str")
        return cls(
            seq=seq,
            event_kind=event_kind,
            source=source,
            timestamp_utc=timestamp_utc,
            payload_sha256=payload_sha256,
            shortcut_tag=shortcut_tag,
        )


@dataclass(frozen=True)
class RenderArtifactMeta:
    """Metadata describing a rendered media artifact."""

    artifact_id: str
    media_kind: str
    sha256: str
    size_bytes: int
    created_utc: str
    seat_id: str
    session_id: str
    shortcut_tag: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "media_kind": self.media_kind,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "created_utc": self.created_utc,
            "seat_id": self.seat_id,
            "session_id": self.session_id,
            "shortcut_tag": self.shortcut_tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RenderArtifactMeta:
        if not isinstance(data, Mapping):
            raise TypeError("RenderArtifactMeta data must be a mapping")
        for key in (
            "artifact_id",
            "media_kind",
            "sha256",
            "size_bytes",
            "created_utc",
            "seat_id",
            "session_id",
        ):
            if key not in data:
                raise ValueError(f"RenderArtifactMeta missing required field: {key}")
        size_bytes = data["size_bytes"]
        if not _is_non_bool_int(size_bytes):
            raise ValueError("RenderArtifactMeta.size_bytes must be an int")
        artifact_id = data["artifact_id"]
        media_kind = data["media_kind"]
        sha256 = data["sha256"]
        created_utc = data["created_utc"]
        seat_id = data["seat_id"]
        session_id = data["session_id"]
        shortcut_tag = data.get("shortcut_tag", "")
        if not all(
            isinstance(v, str)
            for v in (
                artifact_id,
                media_kind,
                sha256,
                created_utc,
                seat_id,
                session_id,
                shortcut_tag,
            )
        ):
            raise ValueError("RenderArtifactMeta string fields must be str")
        return cls(
            artifact_id=artifact_id,
            media_kind=media_kind,
            sha256=sha256,
            size_bytes=size_bytes,
            created_utc=created_utc,
            seat_id=seat_id,
            session_id=session_id,
            shortcut_tag=shortcut_tag,
        )


@dataclass(frozen=True)
class RenderProvenanceBundle:
    """Tamper-evident bundle binding a rendered artifact to its input trace."""

    schema_version: str
    artifact: RenderArtifactMeta
    events: tuple[HardwareInputEvent, ...]
    trace_chain_sha256: str
    binding_sha256: str
    shortcut_tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "artifact": self.artifact.to_dict(),
            "events": [event.to_dict() for event in self.events],
            "trace_chain_sha256": self.trace_chain_sha256,
            "binding_sha256": self.binding_sha256,
            "shortcut_tags": list(self.shortcut_tags),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RenderProvenanceBundle:
        if not isinstance(data, Mapping):
            raise TypeError("RenderProvenanceBundle data must be a mapping")
        for key in (
            "schema_version",
            "artifact",
            "events",
            "trace_chain_sha256",
            "binding_sha256",
        ):
            if key not in data:
                raise ValueError(f"RenderProvenanceBundle missing required field: {key}")
        schema_version = data["schema_version"]
        trace_chain_sha256 = data["trace_chain_sha256"]
        binding_sha256 = data["binding_sha256"]
        if not all(
            isinstance(v, str)
            for v in (schema_version, trace_chain_sha256, binding_sha256)
        ):
            raise ValueError("RenderProvenanceBundle string fields must be str")
        artifact_raw = data["artifact"]
        if isinstance(artifact_raw, RenderArtifactMeta):
            artifact = artifact_raw
        elif isinstance(artifact_raw, Mapping):
            artifact = RenderArtifactMeta.from_dict(artifact_raw)
        else:
            raise TypeError("RenderProvenanceBundle.artifact must be a mapping")
        events_raw = data["events"]
        if isinstance(events_raw, (str, bytes)) or not isinstance(events_raw, Sequence):
            raise TypeError("RenderProvenanceBundle.events must be a sequence")
        events_list: list[HardwareInputEvent] = []
        for item in events_raw:
            if isinstance(item, HardwareInputEvent):
                events_list.append(item)
            elif isinstance(item, Mapping):
                events_list.append(HardwareInputEvent.from_dict(item))
            else:
                raise TypeError("Each event must be a HardwareInputEvent or mapping")
        shortcut_tags_raw = data.get("shortcut_tags", ())
        if isinstance(shortcut_tags_raw, (str, bytes)) or not isinstance(
            shortcut_tags_raw, Sequence
        ):
            raise TypeError("RenderProvenanceBundle.shortcut_tags must be a sequence")
        shortcut_tags: list[str] = []
        for tag in shortcut_tags_raw:
            if not isinstance(tag, str):
                raise TypeError("Each shortcut_tag must be a str")
            shortcut_tags.append(tag)
        return cls(
            schema_version=schema_version,
            artifact=artifact,
            events=tuple(events_list),
            trace_chain_sha256=trace_chain_sha256,
            binding_sha256=binding_sha256,
            shortcut_tags=tuple(shortcut_tags),
        )


@dataclass(frozen=True)
class ProvenanceVerificationResult:
    """Result of fail-closed render provenance verification."""

    ok: bool
    evidence_kind: str
    artifact_id: str
    media_kind: str
    session_id: str
    seat_id: str
    trace_event_count: int
    trace_chain_sha256: str
    binding_sha256: str
    reasons: tuple[str, ...]
    rejected_shortcuts: tuple[str, ...]
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "evidence_kind": self.evidence_kind,
            "artifact_id": self.artifact_id,
            "media_kind": self.media_kind,
            "session_id": self.session_id,
            "seat_id": self.seat_id,
            "trace_event_count": self.trace_event_count,
            "trace_chain_sha256": self.trace_chain_sha256,
            "binding_sha256": self.binding_sha256,
            "reasons": list(self.reasons),
            "rejected_shortcuts": list(self.rejected_shortcuts),
            "verified_utc": self.verified_utc,
        }


def compute_bytes_sha256(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: str | Path) -> tuple[str, int]:
    """Return ``(hex_digest, size_bytes)`` for the file at ``path``."""
    digest = hashlib.sha256()
    size_bytes = 0
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(_FILE_READ_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            size_bytes += len(chunk)
    return digest.hexdigest(), size_bytes


def compute_trace_chain_sha256(events: Sequence[HardwareInputEvent]) -> str:
    """Compute a SHA-256 hash chain over ``events`` from ``GENESIS_CHAIN_SEED``."""
    current = hashlib.sha256(GENESIS_CHAIN_SEED.encode("utf-8")).hexdigest()
    for event in events:
        step_payload = _canonical_json(
            {
                "seq": event.seq,
                "event_kind": event.event_kind,
                "source": event.source,
                "timestamp_utc": event.timestamp_utc,
                "payload_sha256": event.payload_sha256,
                "shortcut_tag": event.shortcut_tag,
            }
        )
        hasher = hashlib.sha256()
        hasher.update(current.encode("utf-8"))
        hasher.update(step_payload)
        current = hasher.hexdigest()
    return current


def compute_provenance_binding_sha256(
    *,
    artifact_sha256: str,
    trace_chain_sha256: str,
    session_id: str,
    seat_id: str,
    media_kind: str,
) -> str:
    """Compute the canonical JSON SHA-256 binding digest."""
    payload = _canonical_json(
        {
            "artifact_sha256": artifact_sha256,
            "trace_chain_sha256": trace_chain_sha256,
            "session_id": session_id,
            "seat_id": seat_id,
            "media_kind": media_kind,
        }
    )
    return hashlib.sha256(payload).hexdigest()


def build_render_provenance_bundle(
    *,
    artifact_id: str,
    media_kind: str,
    seat_id: str,
    session_id: str,
    events: Sequence[HardwareInputEvent],
    artifact_bytes: bytes | None = None,
    artifact_path: str | Path | None = None,
    created_utc: str = "",
    shortcut_tag: str = "",
    shortcut_tags: Sequence[str] = (),
) -> RenderProvenanceBundle:
    """Build a ``RenderProvenanceBundle`` from artifact bytes or path and events."""
    if (artifact_bytes is None) == (artifact_path is None):
        raise ValueError("Provide exactly one of artifact_bytes or artifact_path")

    if artifact_bytes is not None:
        artifact_sha256 = compute_bytes_sha256(artifact_bytes)
        size_bytes = len(artifact_bytes)
    else:
        assert artifact_path is not None
        artifact_sha256, size_bytes = compute_file_sha256(artifact_path)

    events_tuple = tuple(events)
    trace_chain_sha256 = compute_trace_chain_sha256(events_tuple)
    binding_sha256 = compute_provenance_binding_sha256(
        artifact_sha256=artifact_sha256,
        trace_chain_sha256=trace_chain_sha256,
        session_id=session_id,
        seat_id=seat_id,
        media_kind=media_kind,
    )
    artifact = RenderArtifactMeta(
        artifact_id=artifact_id,
        media_kind=media_kind,
        sha256=artifact_sha256,
        size_bytes=size_bytes,
        created_utc=created_utc or _utc_now_iso(),
        seat_id=seat_id,
        session_id=session_id,
        shortcut_tag=shortcut_tag,
    )
    return RenderProvenanceBundle(
        schema_version=SCHEMA_VERSION,
        artifact=artifact,
        events=events_tuple,
        trace_chain_sha256=trace_chain_sha256,
        binding_sha256=binding_sha256,
        shortcut_tags=tuple(shortcut_tags),
    )


def _fail_result(
    reasons: Sequence[str],
    *,
    artifact_id: str = "",
    media_kind: str = "",
    session_id: str = "",
    seat_id: str = "",
    trace_event_count: int = 0,
    trace_chain_sha256: str = "",
    binding_sha256: str = "",
    rejected_shortcuts: Sequence[str] = (),
) -> ProvenanceVerificationResult:
    return ProvenanceVerificationResult(
        ok=False,
        evidence_kind="unit_verified",
        artifact_id=artifact_id,
        media_kind=media_kind,
        session_id=session_id,
        seat_id=seat_id,
        trace_event_count=trace_event_count,
        trace_chain_sha256=trace_chain_sha256,
        binding_sha256=binding_sha256,
        reasons=tuple(reasons),
        rejected_shortcuts=tuple(rejected_shortcuts),
        verified_utc=_utc_now_iso(),
    )


def verify_render_provenance(
    bundle: RenderProvenanceBundle | Mapping[str, Any],
    *,
    artifact_bytes: bytes | None = None,
    artifact_path: str | Path | None = None,
    expected_session_id: str = "",
    expected_seat_id: str = "",
    extra_banned_shortcuts: frozenset[str] | set[str] | Sequence[str] = frozenset(),
) -> ProvenanceVerificationResult:
    """Verify a render provenance bundle fail-closed."""
    if isinstance(bundle, RenderProvenanceBundle):
        parsed = bundle
    elif isinstance(bundle, Mapping):
        try:
            parsed = RenderProvenanceBundle.from_dict(bundle)
        except (TypeError, ValueError) as exc:
            return _fail_result([f"malformed bundle: {exc}"])
    else:
        return _fail_result(["bundle must be a RenderProvenanceBundle or mapping"])

    reasons: list[str] = []
    rejected_shortcuts: list[str] = []
    extra_banned = frozenset(
        tok.strip().lower()
        for tok in extra_banned_shortcuts
        if isinstance(tok, str) and tok.strip()
    )

    artifact = parsed.artifact
    if not isinstance(artifact, RenderArtifactMeta):
        return _fail_result(["bundle artifact metadata is invalid"])

    if parsed.schema_version != SCHEMA_VERSION:
        reasons.append(
            f"unsupported schema_version: {parsed.schema_version!r} (expected {SCHEMA_VERSION!r})"
        )

    if not _is_non_empty_str(artifact.artifact_id):
        reasons.append("missing artifact_id")
    if not _is_non_empty_str(artifact.media_kind):
        reasons.append("missing media_kind")
    elif artifact.media_kind not in VALID_MEDIA_KINDS:
        reasons.append(f"invalid media_kind: {artifact.media_kind!r}")
    if not _is_valid_sha256_hex(artifact.sha256):
        reasons.append("invalid artifact sha256 (must be 64-char lowercase hex)")
    if not _is_non_bool_int(artifact.size_bytes) or artifact.size_bytes <= 0:
        reasons.append("invalid artifact size_bytes (must be positive int)")
    if not _is_non_empty_str(artifact.created_utc):
        reasons.append("missing created_utc")
    if not _is_non_empty_str(artifact.seat_id):
        reasons.append("missing seat_id")
    if not _is_non_empty_str(artifact.session_id):
        reasons.append("missing session_id")

    if expected_session_id and artifact.session_id != expected_session_id:
        reasons.append("session_id mismatch")
    if expected_seat_id and artifact.seat_id != expected_seat_id:
        reasons.append("seat_id mismatch")

    def _check_shortcut(tag: str, label: str) -> None:
        if _is_banned_shortcut(tag, extra_banned):
            lowered = tag.strip().lower()
            if lowered not in rejected_shortcuts:
                rejected_shortcuts.append(lowered)
            reasons.append(f"banned shortcut tag in {label}: {lowered!r}")

    _check_shortcut(artifact.shortcut_tag, "artifact.shortcut_tag")
    for idx, tag in enumerate(parsed.shortcut_tags):
        _check_shortcut(tag, f"bundle.shortcut_tags[{idx}]")

    events = parsed.events
    if not events:
        reasons.append("empty events trace")
    else:
        prev_seq: int | None = None
        for idx, event in enumerate(events):
            if not isinstance(event, HardwareInputEvent):
                reasons.append(f"event[{idx}] is not a HardwareInputEvent")
                continue
            if not _is_non_bool_int(event.seq):
                reasons.append(f"event[{idx}] has non-int seq")
            elif prev_seq is not None and event.seq <= prev_seq:
                reasons.append(
                    f"event[{idx}] seq is non-monotonic or duplicate ({event.seq} <= {prev_seq})"
                )
            else:
                prev_seq = event.seq

            if event.source not in VALID_HARDWARE_SOURCES:
                reasons.append(
                    f"event[{idx}] has non-hardware source: {event.source!r}"
                )
            if event.event_kind not in VALID_HARDWARE_EVENT_KINDS:
                reasons.append(
                    f"event[{idx}] has invalid event_kind: {event.event_kind!r}"
                )
            if not _is_non_empty_str(event.timestamp_utc):
                reasons.append(f"event[{idx}] missing timestamp_utc")
            _check_shortcut(event.shortcut_tag, f"events[{idx}].shortcut_tag")

    computed_trace_chain = compute_trace_chain_sha256(events)
    if not _is_valid_sha256_hex(parsed.trace_chain_sha256) or not hmac.compare_digest(
        parsed.trace_chain_sha256, computed_trace_chain
    ):
        reasons.append("trace_chain_sha256 mismatch")

    computed_binding = compute_provenance_binding_sha256(
        artifact_sha256=artifact.sha256,
        trace_chain_sha256=computed_trace_chain,
        session_id=artifact.session_id,
        seat_id=artifact.seat_id,
        media_kind=artifact.media_kind,
    )
    if not _is_valid_sha256_hex(parsed.binding_sha256) or not hmac.compare_digest(
        parsed.binding_sha256, computed_binding
    ):
        reasons.append("binding_sha256 mismatch")

    if artifact_bytes is not None:
        actual_sha = compute_bytes_sha256(artifact_bytes)
        actual_size = len(artifact_bytes)
        if not hmac.compare_digest(actual_sha, artifact.sha256):
            reasons.append("artifact_bytes sha256 mismatch")
        if actual_size != artifact.size_bytes:
            reasons.append("artifact_bytes size_bytes mismatch")

    if artifact_path is not None:
        try:
            actual_sha, actual_size = compute_file_sha256(artifact_path)
        except OSError as exc:
            reasons.append(f"artifact_path unreadable: {exc}")
        else:
            if not hmac.compare_digest(actual_sha, artifact.sha256):
                reasons.append("artifact_path sha256 mismatch")
            if actual_size != artifact.size_bytes:
                reasons.append("artifact_path size_bytes mismatch")

    has_verified_artifact = artifact_bytes is not None or artifact_path is not None
    ok = not reasons
    return ProvenanceVerificationResult(
        ok=ok,
        evidence_kind="live_verified" if (ok and has_verified_artifact) else "unit_verified",
        artifact_id=artifact.artifact_id,
        media_kind=artifact.media_kind,
        session_id=artifact.session_id,
        seat_id=artifact.seat_id,
        trace_event_count=len(events),
        trace_chain_sha256=parsed.trace_chain_sha256,
        binding_sha256=parsed.binding_sha256,
        reasons=tuple(reasons),
        rejected_shortcuts=tuple(rejected_shortcuts),
        verified_utc=_utc_now_iso(),
    )


__all__ = [
    "BANNED_SHORTCUT_SUBSTRINGS",
    "GENERIC_BANNED_SHORTCUT_TOKENS",
    "GENESIS_CHAIN_SEED",
    "SCHEMA_VERSION",
    "VALID_HARDWARE_EVENT_KINDS",
    "VALID_HARDWARE_SOURCES",
    "VALID_MEDIA_KINDS",
    "HardwareInputEvent",
    "ProvenanceVerificationResult",
    "RenderArtifactMeta",
    "RenderProvenanceBundle",
    "build_render_provenance_bundle",
    "compute_bytes_sha256",
    "compute_file_sha256",
    "compute_provenance_binding_sha256",
    "compute_trace_chain_sha256",
    "verify_render_provenance",
]
