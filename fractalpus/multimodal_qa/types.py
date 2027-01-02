"""Core types, privacy rails, path scrubbing, and result envelopes for multimodal QA."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

QADecision = Literal["act", "escalate", "hold"]
QAStatus = Literal["PASS", "FAIL", "ESCALATE", "HOLD"]

ALLOWED_PROVENANCES: tuple[str, ...] = (
    "repo_static_asset",
    "synthetic_render",
    "local_ephemeral_only",
)
HOSTED_JEV_ALLOWED_PROVENANCES: frozenset[str] = frozenset(
    {"repo_static_asset", "synthetic_render"}
)
LEDGER_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)

_FORBIDDEN_CAPTURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\.gh-capture\."),
    re.compile(r"(?i)\.cul-capture\."),
    re.compile(r"(?i)(?:^|[\\/])\.ops[\\/]+captures(?:[\\/]|$)"),
    re.compile(r"(?i)gh-capture"),
    re.compile(r"(?i)gh_capture"),
    re.compile(r"(?i)cul-capture"),
    re.compile(r"(?i)cul_capture"),
    re.compile(r"(?i)desktop_1"),
    re.compile(r"(?i)full_monitor"),
    re.compile(r"(?i)full_screen"),
)

_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"'&,;\])]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:home|Users)/)([^/\\\s\"'&,;\])]+)")


def validate_capture_provenance(provenance: str) -> str:
    """Validate capture provenance against ``ALLOWED_PROVENANCES``.

    Raises ``ValueError`` if ``provenance`` is empty, not a ``str``, or disallowed.
    """
    if not isinstance(provenance, str) or not provenance.strip():
        raise ValueError(f"Invalid capture provenance: {provenance!r} (must be non-empty string)")
    normalized = provenance.strip()
    if normalized not in ALLOWED_PROVENANCES:
        raise ValueError(
            f"Disallowed capture provenance: {normalized!r} "
            f"(allowed: {', '.join(ALLOWED_PROVENANCES)})"
        )
    return normalized


def assert_privacy_safe_path(path: str | Path) -> None:
    """Enforce the Hard Privacy Rail against forbidden real desktop capture paths.

    Raises ``ValueError`` if ``path`` (or its resolved symlink target) matches any
    forbidden capture pattern.
    """
    raw = str(path)
    candidates: list[str] = [raw, raw.replace("\\", "/")]
    try:
        resolved = str(Path(path).expanduser().resolve(strict=False))
        candidates.extend((resolved, resolved.replace("\\", "/")))
    except (OSError, ValueError, RuntimeError):
        pass
    for candidate in candidates:
        for pattern in _FORBIDDEN_CAPTURE_PATTERNS:
            if pattern.search(candidate):
                raise ValueError(
                    "Privacy rail blocked forbidden desktop capture path pattern "
                    f"({pattern.pattern!r})"
                )


def _known_home_prefixes() -> list[str]:
    prefixes: list[str] = []
    for env_name in ("USERPROFILE", "HOME"):
        val = (os.environ.get(env_name) or "").strip()
        if val and len(val) > 3:
            prefixes.append(val)
    try:
        home_str = str(Path.home()).strip()
        if home_str and len(home_str) > 3:
            prefixes.append(home_str)
    except Exception:
        pass
    deduped: list[str] = []
    seen: set[str] = set()
    for p in prefixes:
        for variant in (p, p.replace("\\", "/"), p.replace("/", "\\")):
            if variant and variant not in seen and len(variant) > 3:
                seen.add(variant)
                deduped.append(variant)
    deduped.sort(key=len, reverse=True)
    return deduped


def scrub_local_path(value: str) -> str:
    """Scrub Windows, Unix, and macOS user home paths and usernames from a string."""
    if not isinstance(value, str) or not value:
        return value
    out = value
    for prefix in _known_home_prefixes():
        if prefix in out:
            out = out.replace(prefix, "<USER_HOME>")
        elif prefix.lower() in out.lower():
            out = re.sub(re.escape(prefix), "<USER_HOME>", out, flags=re.IGNORECASE)
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)
    return out


def scrub_value(value: Any) -> Any:
    """Recursively scrub local user paths from strings inside dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_local_path(value)
    if isinstance(value, dict):
        return {
            (scrub_local_path(k) if isinstance(k, str) else k): scrub_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_value(item) for item in value)
    return value


@dataclass(frozen=True)
class VisualQAResult:
    """Structured result envelope for deterministic + optional hosted-Jev visual QA."""

    status: QAStatus
    decision: QADecision
    asset_type: str
    provenance: str
    checks: dict[str, Any]
    contrast_ratio: float | None
    dimensions: tuple[int, int] | None
    jev_used: bool
    jev_provenance: str
    jev_confidence: float | None
    issues: tuple[str, ...] | list[str]
    summary: str
    latency_ms: float
    asset_ref: str = ""
    jev_model: str | None = None
    jev_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "asset_type": self.asset_type,
                "provenance": self.provenance,
                "checks": dict(self.checks),
                "contrast_ratio": self.contrast_ratio,
                "dimensions": list(self.dimensions) if self.dimensions is not None else None,
                "jev_used": bool(self.jev_used),
                "jev_provenance": self.jev_provenance,
                "jev_confidence": self.jev_confidence,
                "issues": list(self.issues),
                "summary": self.summary,
                "latency_ms": float(self.latency_ms),
                "asset_ref": self.asset_ref,
                "jev_model": self.jev_model,
                "jev_call_id": self.jev_call_id,
            }
        )


@dataclass(frozen=True)
class AudioQAResult:
    """Structured result envelope for deterministic audio QA."""

    status: QAStatus
    decision: QADecision
    format: str
    duration_s: float | None
    peak_dbfs: float | None
    clipped_sample_ratio: float | None
    silence_gaps: tuple[dict[str, float | str], ...] | list[dict[str, float | str]]
    integrated_lufs: float | None
    backend: str
    blood_verified: bool
    issues: tuple[str, ...] | list[str]
    summary: str
    latency_ms: float
    sample_rate: int | None = None
    channels: int | None = None
    checks: dict[str, Any] = field(default_factory=dict)
    asset_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "format": self.format,
                "duration_s": self.duration_s,
                "peak_dbfs": self.peak_dbfs,
                "clipped_sample_ratio": self.clipped_sample_ratio,
                "silence_gaps": [dict(gap) for gap in self.silence_gaps],
                "integrated_lufs": self.integrated_lufs,
                "backend": self.backend,
                "blood_verified": bool(self.blood_verified),
                "issues": list(self.issues),
                "summary": self.summary,
                "latency_ms": float(self.latency_ms),
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "checks": dict(self.checks),
                "asset_ref": self.asset_ref,
            }
        )


@dataclass(frozen=True)
class MultimodalQAReceipt:
    """Combined multimodal QA receipt with capability events and provenance."""

    status: QAStatus
    decision: QADecision
    execution_id: str
    provenance: str
    visual: VisualQAResult | None
    audio: AudioQAResult | None
    capability_events: tuple[dict[str, Any], ...] | list[dict[str, Any]]
    summary: str
    timestamp_utc: str
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "execution_id": self.execution_id,
                "provenance": self.provenance,
                "visual": self.visual.to_dict() if self.visual is not None else None,
                "audio": self.audio.to_dict() if self.audio is not None else None,
                "capability_events": [dict(ev) for ev in self.capability_events],
                "summary": self.summary,
                "timestamp_utc": self.timestamp_utc,
                "schema_version": self.schema_version,
            }
        )


PROOF_BUNDLE_SCHEMA_VERSION = "1.0"
PROOF_BUNDLE_MODALITIES: tuple[str, ...] = ("visual", "audio", "visual_audio")
PROOF_ARTIFACT_KINDS: tuple[str, ...] = (
    "screenshot",
    "video",
    "audio",
    "frame",
    "spectrogram",
    "metadata",
)
PERCEPTION_MODES: tuple[str, ...] = (
    "uia_readonly",
    "ax_readonly",
    "wgc_pixels",
    "dxgi_pixels",
    "jev_vision",
    "audio_capture",
)
HARDWARE_WRITE_MODES: tuple[str, ...] = (
    "os_mouse",
    "os_keyboard",
    "os_drag",
    "os_scroll",
    "os_hotkey",
    "none_read_only",
)
CANON_LAW1_BYPASS_MARKERS: tuple[str, ...] = (
    "blender --background",
    "bpy",
    "fluidsynth",
    "reaper -renderproject",
    "wm_settext",
    "runtime.evaluate",
    "cdp_eval",
    "osc_bypass",
    "curl ",
    "urllib",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ARTIFACT_MODALITIES: frozenset[str] = frozenset({"visual", "audio"})


def _iter_strings(value: Any, prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(value, str):
        items.append((prefix, value))
    elif isinstance(value, dict):
        for k, v in value.items():
            key_str = str(k)
            child_prefix = f"{prefix}.{key_str}" if prefix else key_str
            items.extend(_iter_strings(v, child_prefix))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            child_prefix = f"{prefix}[{idx}]"
            items.extend(_iter_strings(item, child_prefix))
    return items


@dataclass(frozen=True)
class ProofArtifact:
    """Single visual or audio artifact entry inside a Canon Law 1 proof bundle."""

    path: str
    kind: str
    sha256: str
    modality: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "path": self.path,
                "kind": self.kind,
                "sha256": self.sha256,
                "modality": self.modality,
                "notes": self.notes,
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProofArtifact:
        if not isinstance(data, dict):
            raise TypeError("ProofArtifact must be a JSON object")
        return cls(
            path=str(data.get("path", "")),
            kind=str(data.get("kind", "")),
            sha256=str(data.get("sha256", "")),
            modality=str(data.get("modality", "")),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class ActionProvenance:
    """Separates read-only perception modes from OS hardware-write action modes."""

    perception_modes: tuple[str, ...]
    action_modes: tuple[str, ...]
    target_app: str = ""
    raw_command_or_driver: str = ""

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "perception_modes": list(self.perception_modes),
                "action_modes": list(self.action_modes),
                "target_app": self.target_app,
                "raw_command_or_driver": self.raw_command_or_driver,
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionProvenance:
        if not isinstance(data, dict):
            raise TypeError("ActionProvenance must be a JSON object")
        raw_perception = data.get("perception_modes", ())
        raw_actions = data.get("action_modes", ())
        if not isinstance(raw_perception, (list, tuple)):
            raise TypeError("ActionProvenance.perception_modes must be a list or tuple")
        if not isinstance(raw_actions, (list, tuple)):
            raise TypeError("ActionProvenance.action_modes must be a list or tuple")
        return cls(
            perception_modes=tuple(str(item) for item in raw_perception),
            action_modes=tuple(str(item) for item in raw_actions),
            target_app=str(data.get("target_app", "")),
            raw_command_or_driver=str(data.get("raw_command_or_driver", "")),
        )


@dataclass(frozen=True)
class ProofBundleIssue:
    """Structured validation issue returned by ``validate_proof_bundle``."""

    code: str
    message: str
    field: str = ""
    severity: Literal["error", "warning"] = "error"

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "code": self.code,
                "message": self.message,
                "field": self.field,
                "severity": self.severity,
            }
        )


@dataclass(frozen=True)
class ProofBundleValidationResult:
    """Result envelope for Canon Law 1 proof bundle validation."""

    valid: bool
    schema_version: str
    bundle_id: str
    modality: str
    issues: tuple[ProofBundleIssue, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "valid": bool(self.valid),
                "schema_version": self.schema_version,
                "bundle_id": self.bundle_id,
                "modality": self.modality,
                "issues": [issue.to_dict() for issue in self.issues],
                "summary": self.summary,
            }
        )


@dataclass(frozen=True)
class ProofBundle:
    """Canon Law 1 visual/audio proof bundle with artifact digests and provenance."""

    bundle_id: str
    label: str
    modality: str
    artifacts: tuple[ProofArtifact, ...]
    provenance: ActionProvenance
    schema_version: str = PROOF_BUNDLE_SCHEMA_VERSION
    created_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "bundle_id": self.bundle_id,
                "label": self.label,
                "modality": self.modality,
                "artifacts": [artifact.to_dict() for artifact in self.artifacts],
                "provenance": self.provenance.to_dict(),
                "created_utc": self.created_utc,
                "metadata": dict(self.metadata),
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProofBundle:
        if not isinstance(data, dict):
            raise TypeError("ProofBundle must be a JSON object")
        raw_artifacts = data.get("artifacts")
        if not isinstance(raw_artifacts, (list, tuple)):
            raise TypeError("ProofBundle.artifacts must be a list or tuple")
        raw_provenance = data.get("provenance")
        if not isinstance(raw_provenance, dict):
            raise TypeError("ProofBundle.provenance must be a JSON object")
        raw_metadata = data.get("metadata", {})
        if not isinstance(raw_metadata, dict):
            raise TypeError("ProofBundle.metadata must be a JSON object")
        return cls(
            schema_version=str(data.get("schema_version", PROOF_BUNDLE_SCHEMA_VERSION)),
            bundle_id=str(data.get("bundle_id", "")),
            label=str(data.get("label", "")),
            modality=str(data.get("modality", "")),
            artifacts=tuple(ProofArtifact.from_dict(item) for item in raw_artifacts),
            provenance=ActionProvenance.from_dict(raw_provenance),
            created_utc=str(data.get("created_utc", "")),
            metadata=dict(raw_metadata),
        )


def _check_bypass_markers(
    text: str,
    field_name: str,
    issues: list[ProofBundleIssue],
) -> None:
    if not text:
        return
    lowered = text.lower()
    for marker in CANON_LAW1_BYPASS_MARKERS:
        if marker in lowered:
            issues.append(
                ProofBundleIssue(
                    code="CANON_LAW1_BYPASS",
                    message=f"Disallowed hollowing bypass marker detected: {marker!r}",
                    field=field_name,
                    severity="error",
                )
            )


def validate_proof_bundle(bundle: ProofBundle | dict[str, Any]) -> ProofBundleValidationResult:
    """Validate a Canon Law 1 proof bundle and return explicit structured issues."""
    issues: list[ProofBundleIssue] = []

    if isinstance(bundle, ProofBundle):
        data = bundle.to_dict()
    elif isinstance(bundle, dict):
        data = bundle
    else:
        return ProofBundleValidationResult(
            valid=False,
            schema_version="",
            bundle_id="",
            modality="",
            issues=(
                ProofBundleIssue(
                    code="INVALID_TYPE",
                    message="Proof bundle must be a ProofBundle instance or dict",
                    field="",
                ),
            ),
            summary="Proof bundle validation failed: invalid root type.",
        )

    schema_version = str(data.get("schema_version", "") or "").strip()
    bundle_id = str(data.get("bundle_id", "") or "").strip()
    label = str(data.get("label", "") or "").strip()
    modality = str(data.get("modality", "") or "").strip()

    for req_field in ("schema_version", "bundle_id", "label", "modality", "artifacts", "provenance"):
        if req_field not in data or data.get(req_field) is None:
            issues.append(
                ProofBundleIssue(
                    code="MISSING_FIELD",
                    message=f"Missing required field: {req_field!r}",
                    field=req_field,
                )
            )

    if schema_version and schema_version != PROOF_BUNDLE_SCHEMA_VERSION:
        issues.append(
            ProofBundleIssue(
                code="INVALID_SCHEMA_VERSION",
                message=(
                    f"Unsupported schema_version {schema_version!r} "
                    f"(expected {PROOF_BUNDLE_SCHEMA_VERSION!r})"
                ),
                field="schema_version",
            )
        )

    if "bundle_id" in data and not bundle_id:
        issues.append(
            ProofBundleIssue(
                code="EMPTY_FIELD",
                message="Field 'bundle_id' must be a non-empty string",
                field="bundle_id",
            )
        )

    if "label" in data and not label:
        issues.append(
            ProofBundleIssue(
                code="EMPTY_FIELD",
                message="Field 'label' must be a non-empty string",
                field="label",
            )
        )

    if modality and modality not in PROOF_BUNDLE_MODALITIES:
        issues.append(
            ProofBundleIssue(
                code="INVALID_MODALITY",
                message=(
                    f"Invalid modality {modality!r} "
                    f"(allowed: {', '.join(PROOF_BUNDLE_MODALITIES)})"
                ),
                field="modality",
            )
        )

    artifacts_raw = data.get("artifacts")
    has_visual = False
    has_audio = False
    if "artifacts" in data and data.get("artifacts") is not None:
        if not isinstance(artifacts_raw, (list, tuple)):
            issues.append(
                ProofBundleIssue(
                    code="INVALID_ARTIFACTS",
                    message="Field 'artifacts' must be a list or tuple",
                    field="artifacts",
                )
            )
        elif len(artifacts_raw) == 0:
            issues.append(
                ProofBundleIssue(
                    code="EMPTY_ARTIFACTS",
                    message="Field 'artifacts' must contain at least one artifact",
                    field="artifacts",
                )
            )
        else:
            for idx, item in enumerate(artifacts_raw):
                prefix = f"artifacts[{idx}]"
                if not isinstance(item, dict):
                    issues.append(
                        ProofBundleIssue(
                            code="INVALID_ARTIFACT",
                            message="Each artifact must be an object",
                            field=prefix,
                        )
                    )
                    continue
                path_val = str(item.get("path", "") or "").strip()
                kind_val = str(item.get("kind", "") or "").strip()
                sha_val = str(item.get("sha256", "") or "").strip()
                mod_val = str(item.get("modality", "") or "").strip()
                notes_val = str(item.get("notes", "") or "")

                if not path_val:
                    issues.append(
                        ProofBundleIssue(
                            code="EMPTY_ARTIFACT_PATH",
                            message="Artifact 'path' must be a non-empty string",
                            field=f"{prefix}.path",
                        )
                    )
                else:
                    try:
                        assert_privacy_safe_path(path_val)
                    except ValueError as exc:
                        issues.append(
                            ProofBundleIssue(
                                code="PRIVACY_RAIL_BLOCKED",
                                message=str(exc),
                                field=f"{prefix}.path",
                            )
                        )
                    _check_bypass_markers(path_val, f"{prefix}.path", issues)

                if kind_val not in PROOF_ARTIFACT_KINDS:
                    issues.append(
                        ProofBundleIssue(
                            code="INVALID_ARTIFACT_KIND",
                            message=(
                                f"Invalid artifact kind {kind_val!r} "
                                f"(allowed: {', '.join(PROOF_ARTIFACT_KINDS)})"
                            ),
                            field=f"{prefix}.kind",
                        )
                    )

                if not _SHA256_HEX_RE.match(sha_val):
                    issues.append(
                        ProofBundleIssue(
                            code="INVALID_SHA256",
                            message="Artifact 'sha256' must be a 64-character hexadecimal digest",
                            field=f"{prefix}.sha256",
                        )
                    )

                if mod_val not in _ARTIFACT_MODALITIES:
                    issues.append(
                        ProofBundleIssue(
                            code="INVALID_ARTIFACT_MODALITY",
                            message=(
                                f"Invalid artifact modality {mod_val!r} "
                                "(allowed: audio, visual)"
                            ),
                            field=f"{prefix}.modality",
                        )
                    )
                elif mod_val == "visual":
                    has_visual = True
                elif mod_val == "audio":
                    has_audio = True

                _check_bypass_markers(notes_val, f"{prefix}.notes", issues)

    if modality == "visual" and not has_visual:
        issues.append(
            ProofBundleIssue(
                code="MODALITY_COVERAGE_MISMATCH",
                message="Bundle modality 'visual' requires at least one visual artifact",
                field="artifacts",
            )
        )
    elif modality == "audio" and not has_audio:
        issues.append(
            ProofBundleIssue(
                code="MODALITY_COVERAGE_MISMATCH",
                message="Bundle modality 'audio' requires at least one audio artifact",
                field="artifacts",
            )
        )
    elif modality == "visual_audio" and not (has_visual and has_audio):
        issues.append(
            ProofBundleIssue(
                code="MODALITY_COVERAGE_MISMATCH",
                message=(
                    "Bundle modality 'visual_audio' requires at least one visual "
                    "and at least one audio artifact"
                ),
                field="artifacts",
            )
        )

    provenance_raw = data.get("provenance")
    if "provenance" in data and data.get("provenance") is not None:
        if not isinstance(provenance_raw, dict):
            issues.append(
                ProofBundleIssue(
                    code="INVALID_PROVENANCE",
                    message="Field 'provenance' must be an object",
                    field="provenance",
                )
            )
        else:
            perception_raw = provenance_raw.get("perception_modes")
            action_raw = provenance_raw.get("action_modes")
            if not isinstance(perception_raw, (list, tuple)) or len(perception_raw) == 0:
                issues.append(
                    ProofBundleIssue(
                        code="INVALID_PERCEPTION_MODES",
                        message="provenance.perception_modes must be a non-empty list",
                        field="provenance.perception_modes",
                    )
                )
            else:
                for idx, mode in enumerate(perception_raw):
                    mode_str = str(mode)
                    if mode_str not in PERCEPTION_MODES:
                        issues.append(
                            ProofBundleIssue(
                                code="INVALID_PERCEPTION_MODE",
                                message=(
                                    f"Invalid perception mode {mode_str!r} "
                                    f"(allowed: {', '.join(PERCEPTION_MODES)})"
                                ),
                                field=f"provenance.perception_modes[{idx}]",
                            )
                        )

            if not isinstance(action_raw, (list, tuple)) or len(action_raw) == 0:
                issues.append(
                    ProofBundleIssue(
                        code="INVALID_ACTION_MODES",
                        message="provenance.action_modes must be a non-empty list",
                        field="provenance.action_modes",
                    )
                )
            else:
                for idx, mode in enumerate(action_raw):
                    mode_str = str(mode)
                    if mode_str not in HARDWARE_WRITE_MODES:
                        issues.append(
                            ProofBundleIssue(
                                code="INVALID_ACTION_MODE",
                                message=(
                                    f"Invalid hardware-write action mode {mode_str!r} "
                                    f"(allowed: {', '.join(HARDWARE_WRITE_MODES)})"
                                ),
                                field=f"provenance.action_modes[{idx}]",
                            )
                        )

            target_app = str(provenance_raw.get("target_app", "") or "")
            raw_driver = str(provenance_raw.get("raw_command_or_driver", "") or "")
            _check_bypass_markers(target_app, "provenance.target_app", issues)
            _check_bypass_markers(raw_driver, "provenance.raw_command_or_driver", issues)

    metadata_raw = data.get("metadata")
    if isinstance(metadata_raw, dict):
        for meta_field, meta_str in _iter_strings(metadata_raw, "metadata"):
            _check_bypass_markers(meta_str, meta_field, issues)

    error_count = sum(1 for issue in issues if issue.severity == "error")
    valid = error_count == 0
    if valid:
        summary = f"Proof bundle {bundle_id!r} ({modality}) passed Canon Law 1 validation."
    else:
        summary = f"Proof bundle validation failed with {error_count} error(s)."

    return ProofBundleValidationResult(
        valid=valid,
        schema_version=schema_version,
        bundle_id=bundle_id,
        modality=modality,
        issues=tuple(issues),
        summary=summary,
    )


__all__ = [
    "ALLOWED_PROVENANCES",
    "CANON_LAW1_BYPASS_MARKERS",
    "HARDWARE_WRITE_MODES",
    "HOSTED_JEV_ALLOWED_PROVENANCES",
    "LEDGER_PROVENANCES",
    "PERCEPTION_MODES",
    "PROOF_ARTIFACT_KINDS",
    "PROOF_BUNDLE_MODALITIES",
    "PROOF_BUNDLE_SCHEMA_VERSION",
    "ActionProvenance",
    "AudioQAResult",
    "MultimodalQAReceipt",
    "ProofArtifact",
    "ProofBundle",
    "ProofBundleIssue",
    "ProofBundleValidationResult",
    "QADecision",
    "QAStatus",
    "VisualQAResult",
    "assert_privacy_safe_path",
    "scrub_local_path",
    "scrub_value",
    "validate_capture_provenance",
    "validate_proof_bundle",
]
