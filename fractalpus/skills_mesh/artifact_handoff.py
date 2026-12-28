"""Versioned cross-capability JSON handoff envelopes and fail-closed validator.

Defines the core Skills Reflex Mesh envelope schemas (#3497 / Mega-Epic #3492)
plus a dynamic registration API so future envelope types can register at runtime
without modifying central lookup tables.

Zero hardcoded skill name registries live here — only versioned artifact contracts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any
import uuid

TypeToken = str | tuple[str, ...]

_TYPE_CHECKERS: dict[str, str] = {
    "str": "str",
    "int": "int",
    "float": "float",
    "number": "number",
    "bool": "bool",
    "list": "list",
    "dict": "dict",
    "null": "null",
    "any": "any",
}

_ENVELOPE_REQUIRED_TOP_LEVEL: dict[str, TypeToken] = {
    "schema_type": "str",
    "schema_version": "str",
    "envelope_id": "str",
    "root_id": "str",
    "producer": "str",
    "created_utc": "str",
    "payload_sha256": "str",
    "payload": "dict",
}

_ENVELOPE_OPTIONAL_TOP_LEVEL: dict[str, TypeToken] = {
    "parent_envelope_id": ("str", "null"),
}


@dataclass(frozen=True)
class EnvelopeSchema:
    """Descriptor for a versioned cross-capability artifact envelope."""

    schema_type: str
    schema_version: str
    required_fields: dict[str, TypeToken]
    optional_fields: dict[str, TypeToken] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        if not self.schema_type or not isinstance(self.schema_type, str):
            raise ValueError("schema_type must be a non-empty string")
        if not self.schema_version or not isinstance(self.schema_version, str):
            raise ValueError("schema_version must be a non-empty string")
        for mapping in (self.required_fields, self.optional_fields):
            for field_name, spec in mapping.items():
                if not field_name or not isinstance(field_name, str):
                    raise ValueError("field names must be non-empty strings")
                _normalize_type_tokens(spec)

    def to_descriptor(self) -> dict[str, Any]:
        """Return a JSON-serializable descriptor for discovery and tooling."""
        return {
            "schema_type": self.schema_type,
            "schema_version": self.schema_version,
            "description": self.description,
            "required_fields": {
                name: _format_type_spec(spec)
                for name, spec in sorted(self.required_fields.items())
            },
            "optional_fields": {
                name: _format_type_spec(spec)
                for name, spec in sorted(self.optional_fields.items())
            },
            "envelope_required_fields": {
                name: _format_type_spec(spec)
                for name, spec in sorted(_ENVELOPE_REQUIRED_TOP_LEVEL.items())
            },
            "envelope_optional_fields": {
                name: _format_type_spec(spec)
                for name, spec in sorted(_ENVELOPE_OPTIONAL_TOP_LEVEL.items())
            },
        }


@dataclass(frozen=True)
class EnvelopeValidationResult:
    """Structured fail-closed validation result with actionable schema diffs."""

    ok: bool
    schema_type: str | None
    schema_version: str | None
    missing_fields: tuple[str, ...] = ()
    type_mismatches: tuple[dict[str, str], ...] = ()
    version_mismatch: dict[str, str] | None = None
    extra_info: dict[str, Any] = field(default_factory=dict)
    diffs: tuple[str, ...] = ()

    def format_diffs(self) -> str:
        """Format actionable diff lines for logs and exception messages."""
        if self.ok:
            return f"VALID {self.schema_type}@{self.schema_version}"
        header = (
            f"INVALID envelope "
            f"(schema_type={self.schema_type!r}, schema_version={self.schema_version!r})"
        )
        if not self.diffs:
            return header
        return "\n".join([header, *(f"  - {line}" for line in self.diffs)])

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this validation result."""
        return {
            "ok": self.ok,
            "schema_type": self.schema_type,
            "schema_version": self.schema_version,
            "missing_fields": list(self.missing_fields),
            "type_mismatches": [dict(item) for item in self.type_mismatches],
            "version_mismatch": dict(self.version_mismatch) if self.version_mismatch else None,
            "extra_info": dict(self.extra_info),
            "diffs": list(self.diffs),
        }


class EnvelopeValidationError(ValueError):
    """Raised by assert_valid_envelope when validation fails closed."""

    def __init__(self, result: EnvelopeValidationResult) -> None:
        self.result = result
        super().__init__(result.format_diffs())


def _normalize_type_tokens(spec: TypeToken) -> tuple[str, ...]:
    tokens = (spec,) if isinstance(spec, str) else tuple(spec)
    if not tokens:
        raise ValueError("type specification cannot be empty")
    for token in tokens:
        if token not in _TYPE_CHECKERS:
            raise ValueError(
                f"Unknown type token {token!r}; supported: {sorted(_TYPE_CHECKERS)}"
            )
    return tokens


def _format_type_spec(spec: TypeToken) -> str:
    return "|".join(_normalize_type_tokens(spec))


def _actual_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, Mapping):
        return "dict"
    return type(value).__name__


def _matches_token(value: Any, token: str) -> bool:
    if token == "any":
        return True
    if token == "null":
        return value is None
    if token == "bool":
        return isinstance(value, bool)
    if token == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if token == "float":
        return isinstance(value, float)
    if token == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if token == "str":
        return isinstance(value, str)
    if token == "list":
        return isinstance(value, list)
    if token == "dict":
        return isinstance(value, Mapping)
    return False


def _matches_type_spec(value: Any, spec: TypeToken) -> bool:
    tokens = _normalize_type_tokens(spec)
    return any(_matches_token(value, token) for token in tokens)


def compute_payload_sha256(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a JSON-compatible payload."""
    if not isinstance(payload, Mapping):
        raise TypeError(f"payload must be a mapping, got {_actual_type_name(payload)}")
    canonical = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


_SCHEMA_REGISTRY: dict[str, EnvelopeSchema] = {}


def register_envelope_schema(
    schema: EnvelopeSchema,
    *,
    replace: bool = False,
) -> EnvelopeSchema:
    """Dynamically register an envelope schema without editing central registries."""
    if not isinstance(schema, EnvelopeSchema):
        raise TypeError(f"schema must be an EnvelopeSchema, got {type(schema).__name__}")
    if schema.schema_type in _SCHEMA_REGISTRY and not replace:
        raise ValueError(
            f"Envelope schema {schema.schema_type!r} is already registered "
            "(pass replace=True to override)"
        )
    _SCHEMA_REGISTRY[schema.schema_type] = schema
    return schema


def unregister_envelope_schema(schema_type: str) -> bool:
    """Remove a registered envelope schema; returns True if it existed."""
    return _SCHEMA_REGISTRY.pop(schema_type, None) is not None


def get_envelope_schema(schema_type: str) -> EnvelopeSchema | None:
    """Look up a registered envelope schema by type name."""
    return _SCHEMA_REGISTRY.get(schema_type)


def list_envelope_schemas() -> list[dict[str, Any]]:
    """Return JSON-serializable descriptors for all currently registered schemas."""
    return [
        _SCHEMA_REGISTRY[name].to_descriptor()
        for name in sorted(_SCHEMA_REGISTRY)
    ]


def _default_schemas() -> tuple[EnvelopeSchema, ...]:
    return (
        EnvelopeSchema(
            schema_type="IntentGapBundleV1",
            schema_version="V1",
            description="Structured intent-gap findings handed off from intent recovery.",
            required_fields={
                "repo_root": "str",
                "intent_summary": "str",
                "gaps": "list",
            },
            optional_fields={
                "source_prompts": "list",
                "evidence_paths": "list",
                "confidence": "number",
            },
        ),
        EnvelopeSchema(
            schema_type="UnhollowPlanV1",
            schema_version="V1",
            description="Remediation plan replacing hollow stubs with real behavior.",
            required_fields={
                "target_scope": "str",
                "findings": "list",
                "steps": "list",
            },
            optional_fields={
                "risk_level": "str",
                "estimated_files": "int",
                "source_envelope_id": "str",
            },
        ),
        EnvelopeSchema(
            schema_type="SquadForgeManifestV1",
            schema_version="V1",
            description="Manifest defining a forged squad, its roles, and ownership scope.",
            required_fields={
                "squad_id": "str",
                "roles": "list",
                "mission": "str",
            },
            optional_fields={
                "owned_globs": "list",
                "topology": "str",
                "constraints": "dict",
            },
        ),
        EnvelopeSchema(
            schema_type="ShatterSlicePlanV1",
            schema_version="V1",
            description="AST-disjoint parallel slice plan emitted before wave dispatch.",
            required_fields={
                "slices": "list",
                "base_sha": "str",
                "disjoint_verified": "bool",
            },
            optional_fields={
                "epic_number": "int",
                "conflict_edges": "list",
                "wave_id": "str",
            },
        ),
        EnvelopeSchema(
            schema_type="TruthCheckReceiptV1",
            schema_version="V1",
            description="Verification receipt attesting to a checked claim and its evidence.",
            required_fields={
                "claim": "str",
                "verdict": "str",
                "evidence": "list",
                "checked_utc": "str",
            },
            optional_fields={
                "exit_code": "int",
                "command": "str",
                "notes": "str",
            },
        ),
        EnvelopeSchema(
            schema_type="HuntedToolManifestV1",
            schema_version="V1",
            description="Discovered tool descriptor emitted by tool-hunting reflexes.",
            required_fields={
                "tool_name": "str",
                "entrypoint": "str",
                "capabilities": "list",
            },
            optional_fields={
                "source_repo": "str",
                "version": "str",
                "install_hint": "str",
            },
        ),
        EnvelopeSchema(
            schema_type="TrialBriefV1",
            schema_version="V1",
            description="Hypothesis-driven evaluation brief handed to trial runners.",
            required_fields={
                "hypothesis": "str",
                "metrics": "list",
                "pass_criteria": "str",
            },
            optional_fields={
                "baseline_ref": "str",
                "candidate_ref": "str",
                "timeout_seconds": "int",
            },
        ),
        EnvelopeSchema(
            schema_type="MicroMindBlueprintV1",
            schema_version="V1",
            description="Blueprint describing a specialist micro-model objective and I/O contract.",
            required_fields={
                "model_id": "str",
                "objective": "str",
                "input_schema": "dict",
                "output_schema": "dict",
            },
            optional_fields={
                "dataset_ref": "str",
                "eval_thresholds": "dict",
                "notes": "str",
            },
        ),
    )


for _builtin_schema in _default_schemas():
    register_envelope_schema(_builtin_schema)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_envelope(
    schema_type: str,
    *,
    producer: str,
    payload: Mapping[str, Any],
    envelope_id: str | None = None,
    parent_envelope_id: str | None = None,
    root_id: str | None = None,
    created_utc: str | None = None,
    schema_version: str | None = None,
) -> dict[str, Any]:
    """Build and fail-closed validate a versioned cross-capability handoff envelope."""
    schema = get_envelope_schema(schema_type)
    if schema is None:
        result = EnvelopeValidationResult(
            ok=False,
            schema_type=schema_type,
            schema_version=schema_version,
            extra_info={"unknown_schema_type": schema_type},
            diffs=(
                f"unknown schema_type {schema_type!r}; "
                f"registered schemas: {sorted(_SCHEMA_REGISTRY)}",
            ),
        )
        raise EnvelopeValidationError(result)

    resolved_envelope_id = envelope_id if envelope_id is not None else f"env-{uuid.uuid4().hex[:16]}"
    resolved_root_id = root_id if root_id is not None else resolved_envelope_id
    resolved_created_utc = created_utc if created_utc is not None else _utc_now_iso()
    resolved_version = schema_version if schema_version is not None else schema.schema_version

    if not isinstance(payload, Mapping):
        result = EnvelopeValidationResult(
            ok=False,
            schema_type=schema_type,
            schema_version=resolved_version,
            type_mismatches=(
                {
                    "field": "payload",
                    "expected": "dict",
                    "actual": _actual_type_name(payload),
                },
            ),
            diffs=(
                f"type mismatch on 'payload': expected dict, got {_actual_type_name(payload)}",
            ),
        )
        raise EnvelopeValidationError(result)

    payload_copy = dict(payload)
    envelope: dict[str, Any] = {
        "schema_type": schema_type,
        "schema_version": resolved_version,
        "envelope_id": resolved_envelope_id,
        "root_id": resolved_root_id,
        "parent_envelope_id": parent_envelope_id,
        "producer": producer,
        "created_utc": resolved_created_utc,
        "payload_sha256": compute_payload_sha256(payload_copy),
        "payload": payload_copy,
    }
    assert_valid_envelope(envelope, expected_type=schema_type, verify_sha256=True)
    return envelope


def validate_envelope(
    envelope: Any,
    expected_type: str | None = None,
    *,
    verify_sha256: bool = True,
) -> EnvelopeValidationResult:
    """Validate an envelope fail-closed, returning exact actionable schema diffs."""
    if not isinstance(envelope, Mapping):
        actual = _actual_type_name(envelope)
        return EnvelopeValidationResult(
            ok=False,
            schema_type=expected_type,
            schema_version=None,
            extra_info={"envelope_not_mapping": actual},
            diffs=(f"envelope must be a dict/mapping, got {actual}",),
        )

    missing_fields: list[str] = []
    type_mismatches: list[dict[str, str]] = []
    diffs: list[str] = []
    extra_info: dict[str, Any] = {}
    version_mismatch: dict[str, str] | None = None

    raw_type = envelope.get("schema_type")
    raw_version = envelope.get("schema_version")
    schema_type = raw_type if isinstance(raw_type, str) else None
    schema_version = raw_version if isinstance(raw_version, str) else None

    for field_name, spec in _ENVELOPE_REQUIRED_TOP_LEVEL.items():
        if field_name not in envelope or envelope[field_name] is None:
            missing_fields.append(field_name)
            diffs.append(f"missing required field '{field_name}'")
        elif not _matches_type_spec(envelope[field_name], spec):
            expected_desc = _format_type_spec(spec)
            actual_desc = _actual_type_name(envelope[field_name])
            type_mismatches.append(
                {
                    "field": field_name,
                    "expected": expected_desc,
                    "actual": actual_desc,
                }
            )
            diffs.append(
                f"type mismatch on '{field_name}': expected {expected_desc}, got {actual_desc}"
            )

    for field_name, spec in _ENVELOPE_OPTIONAL_TOP_LEVEL.items():
        if field_name in envelope and not _matches_type_spec(envelope[field_name], spec):
            expected_desc = _format_type_spec(spec)
            actual_desc = _actual_type_name(envelope[field_name])
            type_mismatches.append(
                {
                    "field": field_name,
                    "expected": expected_desc,
                    "actual": actual_desc,
                }
            )
            diffs.append(
                f"type mismatch on '{field_name}': expected {expected_desc}, got {actual_desc}"
            )

    if expected_type is not None and schema_type is not None and schema_type != expected_type:
        extra_info["expected_type"] = expected_type
        extra_info["actual_type"] = schema_type
        diffs.append(
            f"schema_type mismatch: expected {expected_type!r}, got {schema_type!r}"
        )

    lookup_type = expected_type if expected_type is not None else schema_type
    schema = get_envelope_schema(lookup_type) if lookup_type is not None else None
    if lookup_type is not None and schema is None:
        extra_info["unknown_schema_type"] = lookup_type
        diffs.append(
            f"unknown schema_type {lookup_type!r}; "
            f"registered schemas: {sorted(_SCHEMA_REGISTRY)}"
        )

    if schema is not None:
        if schema_version is not None and schema_version != schema.schema_version:
            version_mismatch = {
                "expected": schema.schema_version,
                "actual": schema_version,
            }
            diffs.append(
                f"schema_version mismatch for {schema.schema_type}: "
                f"expected {schema.schema_version!r}, got {schema_version!r}"
            )

        payload = envelope.get("payload")
        if isinstance(payload, Mapping):
            for field_name, spec in schema.required_fields.items():
                field_path = f"payload.{field_name}"
                if field_name not in payload or payload[field_name] is None:
                    missing_fields.append(field_path)
                    diffs.append(f"missing required field '{field_path}'")
                elif not _matches_type_spec(payload[field_name], spec):
                    expected_desc = _format_type_spec(spec)
                    actual_desc = _actual_type_name(payload[field_name])
                    type_mismatches.append(
                        {
                            "field": field_path,
                            "expected": expected_desc,
                            "actual": actual_desc,
                        }
                    )
                    diffs.append(
                        f"type mismatch on '{field_path}': "
                        f"expected {expected_desc}, got {actual_desc}"
                    )

            for field_name, spec in schema.optional_fields.items():
                if field_name in payload and not _matches_type_spec(payload[field_name], spec):
                    field_path = f"payload.{field_name}"
                    expected_desc = _format_type_spec(spec)
                    actual_desc = _actual_type_name(payload[field_name])
                    type_mismatches.append(
                        {
                            "field": field_path,
                            "expected": expected_desc,
                            "actual": actual_desc,
                        }
                    )
                    diffs.append(
                        f"type mismatch on '{field_path}': "
                        f"expected {expected_desc}, got {actual_desc}"
                    )

            if verify_sha256 and isinstance(envelope.get("payload_sha256"), str):
                expected_sha = compute_payload_sha256(payload)
                actual_sha = envelope["payload_sha256"]
                if actual_sha != expected_sha:
                    extra_info["payload_sha256_mismatch"] = {
                        "expected": expected_sha,
                        "actual": actual_sha,
                    }
                    diffs.append(
                        f"payload_sha256 mismatch: expected {expected_sha}, got {actual_sha}"
                    )

    ok = not diffs
    return EnvelopeValidationResult(
        ok=ok,
        schema_type=schema_type,
        schema_version=schema_version,
        missing_fields=tuple(missing_fields),
        type_mismatches=tuple(type_mismatches),
        version_mismatch=version_mismatch,
        extra_info=extra_info,
        diffs=tuple(diffs),
    )


def assert_valid_envelope(
    envelope: Any,
    expected_type: str | None = None,
    *,
    verify_sha256: bool = True,
) -> EnvelopeValidationResult:
    """Validate an envelope and raise EnvelopeValidationError on any failure."""
    result = validate_envelope(
        envelope,
        expected_type=expected_type,
        verify_sha256=verify_sha256,
    )
    if not result.ok:
        raise EnvelopeValidationError(result)
    return result
