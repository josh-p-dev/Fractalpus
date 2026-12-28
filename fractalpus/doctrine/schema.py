"""Schema definitions and fail-closed validation for Fractalpus Living Doctrine.

Semantic judgment lives in System-1/System-2 intelligence—never in regex or
keyword blacklists. Any occurrence of ``FORBIDDEN_PRINCIPLE_FIELDS`` anywhere
in a doctrine registry or principle payload raises ``DoctrineValidationError``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

DOCTRINE_SCHEMA_VERSION = "DoctrineRegistryV1"

VALID_PRINCIPLE_STATUSES: frozenset[str] = frozenset(
    {"active", "deprecated", "candidate"}
)

FORBIDDEN_PRINCIPLE_FIELDS: frozenset[str] = frozenset(
    {"regex_patterns", "keyword_blacklist", "keywords"}
)


class DoctrineValidationError(ValueError):
    """Raised when a doctrine registry or principle violates schema invariants."""


def _reject_forbidden_fields(value: Any, *, path: str) -> None:
    """Recursively reject forbidden regex/keyword fields anywhere in a payload."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            if key_str in FORBIDDEN_PRINCIPLE_FIELDS:
                raise DoctrineValidationError(
                    f"Forbidden field {key_str!r} found at {path}.{key_str}; "
                    "semantic judgment must never be encoded as regex or keyword lists."
                )
            _reject_forbidden_fields(item, path=f"{path}.{key_str}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_forbidden_fields(item, path=f"{path}[{idx}]")


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise DoctrineValidationError(
            f"{name} must be a JSON object/mapping, got {type(value).__name__}."
        )
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DoctrineValidationError(f"{name} must be a non-empty string.")
    return value


def _require_optional_str(value: Any, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DoctrineValidationError(
            f"{name} must be a string, got {type(value).__name__}."
        )
    return value


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DoctrineValidationError(
            f"{name} must be an integer, got {type(value).__name__}."
        )
    if min_value is not None and value < min_value:
        raise DoctrineValidationError(
            f"{name} must be >= {min_value}, got {value}."
        )
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise DoctrineValidationError(
            f"{name} must be a boolean, got {type(value).__name__}."
        )
    return value


def _require_str_list(
    value: Any, name: str, *, allow_missing: bool = False
) -> list[str]:
    if value is None and allow_missing:
        return []
    if not isinstance(value, list):
        raise DoctrineValidationError(
            f"{name} must be a list of strings, got {type(value).__name__}."
        )
    result: list[str] = []
    for idx, item in enumerate(value):
        result.append(_require_non_empty_str(item, f"{name}[{idx}]"))
    return result


@dataclass
class ThreeGearDivisionV1:
    """System-0 / System-1 / System-2 responsibility split for a principle."""

    system_0: str
    system_1: str
    system_2: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ThreeGearDivisionV1:
        mapping = _require_mapping(data, "three_gear_division")
        _reject_forbidden_fields(mapping, path="three_gear_division")
        return cls(
            system_0=_require_non_empty_str(
                mapping.get("system_0"), "three_gear_division.system_0"
            ),
            system_1=_require_non_empty_str(
                mapping.get("system_1"), "three_gear_division.system_1"
            ),
            system_2=_require_non_empty_str(
                mapping.get("system_2"), "three_gear_division.system_2"
            ),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "system_0": self.system_0,
            "system_1": self.system_1,
            "system_2": self.system_2,
        }


@dataclass
class DoctrineRubricV1:
    """Three-way calibrated rubric used by System-1/System-2 audits."""

    aligned: str
    violation: str
    escalate: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DoctrineRubricV1:
        mapping = _require_mapping(data, "rubric")
        _reject_forbidden_fields(mapping, path="rubric")
        return cls(
            aligned=_require_non_empty_str(mapping.get("aligned"), "rubric.aligned"),
            violation=_require_non_empty_str(
                mapping.get("violation"), "rubric.violation"
            ),
            escalate=_require_non_empty_str(mapping.get("escalate"), "rubric.escalate"),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "aligned": self.aligned,
            "violation": self.violation,
            "escalate": self.escalate,
        }


@dataclass
class CoverageReceiptV1:
    """Verifiable provenance and coverage receipt for a doctrine registry."""

    records_read: int
    total_records: int
    truncated_bytes: int
    sources: list[str]
    airgap_ok: bool
    s1_model: str
    s2_model: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CoverageReceiptV1:
        mapping = _require_mapping(data, "coverage_receipt")
        _reject_forbidden_fields(mapping, path="coverage_receipt")
        records_read = _require_int(
            mapping.get("records_read"), "coverage_receipt.records_read", min_value=0
        )
        total_records = _require_int(
            mapping.get("total_records"), "coverage_receipt.total_records", min_value=0
        )
        if records_read > total_records:
            raise DoctrineValidationError(
                f"coverage_receipt.records_read ({records_read}) cannot exceed "
                f"total_records ({total_records})."
            )
        truncated_bytes = _require_int(
            mapping.get("truncated_bytes"),
            "coverage_receipt.truncated_bytes",
            min_value=0,
        )
        return cls(
            records_read=records_read,
            total_records=total_records,
            truncated_bytes=truncated_bytes,
            sources=_require_str_list(
                mapping.get("sources"), "coverage_receipt.sources"
            ),
            airgap_ok=_require_bool(
                mapping.get("airgap_ok"), "coverage_receipt.airgap_ok"
            ),
            s1_model=_require_non_empty_str(
                mapping.get("s1_model"), "coverage_receipt.s1_model"
            ),
            s2_model=_require_non_empty_str(
                mapping.get("s2_model"), "coverage_receipt.s2_model"
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "records_read": self.records_read,
            "total_records": self.total_records,
            "truncated_bytes": self.truncated_bytes,
            "sources": list(self.sources),
            "airgap_ok": self.airgap_ok,
            "s1_model": self.s1_model,
            "s2_model": self.s2_model,
        }


@dataclass
class DoctrinePrincipleV1:
    """Single living doctrine principle with ARMOR anti-flattening metadata."""

    doctrine_id: str
    slug: str
    title: str
    principle: str
    anti_pattern: str
    three_gear_division: ThreeGearDivisionV1
    audit_question: str
    rubric: DoctrineRubricV1
    repetition_rank: int
    repetition_count: int
    status: str
    generator_reasoning: str = ""
    known_flattening_modes: list[str] = field(default_factory=list)
    constituent_channel: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DoctrinePrincipleV1:
        mapping = _require_mapping(data, "principle")
        _reject_forbidden_fields(mapping, path="principle")

        status = _require_non_empty_str(mapping.get("status"), "principle.status")
        if status not in VALID_PRINCIPLE_STATUSES:
            allowed = ", ".join(sorted(VALID_PRINCIPLE_STATUSES))
            raise DoctrineValidationError(
                f"principle.status must be one of {{{allowed}}}, got {status!r}."
            )

        return cls(
            doctrine_id=_require_non_empty_str(
                mapping.get("doctrine_id"), "principle.doctrine_id"
            ),
            slug=_require_non_empty_str(mapping.get("slug"), "principle.slug"),
            title=_require_non_empty_str(mapping.get("title"), "principle.title"),
            principle=_require_non_empty_str(
                mapping.get("principle"), "principle.principle"
            ),
            anti_pattern=_require_non_empty_str(
                mapping.get("anti_pattern"), "principle.anti_pattern"
            ),
            generator_reasoning=_require_optional_str(
                mapping.get("generator_reasoning"), "principle.generator_reasoning"
            ),
            known_flattening_modes=_require_str_list(
                mapping.get("known_flattening_modes"),
                "principle.known_flattening_modes",
                allow_missing=True,
            ),
            constituent_channel=_require_optional_str(
                mapping.get("constituent_channel"), "principle.constituent_channel"
            ),
            three_gear_division=ThreeGearDivisionV1.from_dict(
                mapping.get("three_gear_division")
            ),
            audit_question=_require_non_empty_str(
                mapping.get("audit_question"), "principle.audit_question"
            ),
            rubric=DoctrineRubricV1.from_dict(mapping.get("rubric")),
            repetition_rank=_require_int(
                mapping.get("repetition_rank"),
                "principle.repetition_rank",
                min_value=1,
            ),
            repetition_count=_require_int(
                mapping.get("repetition_count"),
                "principle.repetition_count",
                min_value=0,
            ),
            status=status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "doctrine_id": self.doctrine_id,
            "slug": self.slug,
            "title": self.title,
            "principle": self.principle,
            "anti_pattern": self.anti_pattern,
            "generator_reasoning": self.generator_reasoning,
            "known_flattening_modes": list(self.known_flattening_modes),
            "constituent_channel": self.constituent_channel,
            "three_gear_division": self.three_gear_division.to_dict(),
            "audit_question": self.audit_question,
            "rubric": self.rubric.to_dict(),
            "repetition_rank": self.repetition_rank,
            "repetition_count": self.repetition_count,
            "status": self.status,
        }


@dataclass
class DoctrineRegistryV1:
    """Top-level Fractalpus Living Doctrine registry."""

    schema_version: str
    generated_utc: str
    repo: str
    coverage_receipt: CoverageReceiptV1
    principles: list[DoctrinePrincipleV1]
    temporal_constitution_version: str = ""
    axioms: list[dict[str, Any]] = field(default_factory=list)
    mechanism_bindings: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DoctrineRegistryV1:
        mapping = _require_mapping(data, "registry")
        _reject_forbidden_fields(mapping, path="registry")

        schema_version = _require_non_empty_str(
            mapping.get("schema_version"), "registry.schema_version"
        )
        if schema_version != DOCTRINE_SCHEMA_VERSION:
            raise DoctrineValidationError(
                f"registry.schema_version must be {DOCTRINE_SCHEMA_VERSION!r}, "
                f"got {schema_version!r}."
            )

        raw_principles = mapping.get("principles")
        if not isinstance(raw_principles, list):
            raise DoctrineValidationError(
                f"registry.principles must be a list, got {type(raw_principles).__name__}."
            )

        principles: list[DoctrinePrincipleV1] = []
        seen_ids: set[str] = set()
        seen_slugs: set[str] = set()
        for idx, raw_principle in enumerate(raw_principles):
            try:
                principle = DoctrinePrincipleV1.from_dict(raw_principle)
            except DoctrineValidationError as exc:
                raise DoctrineValidationError(
                    f"Invalid registry.principles[{idx}]: {exc}"
                ) from exc
            if principle.doctrine_id in seen_ids:
                raise DoctrineValidationError(
                    f"Duplicate doctrine_id {principle.doctrine_id!r} in registry.principles."
                )
            if principle.slug in seen_slugs:
                raise DoctrineValidationError(
                    f"Duplicate slug {principle.slug!r} in registry.principles."
                )
            seen_ids.add(principle.doctrine_id)
            seen_slugs.add(principle.slug)
            principles.append(principle)

        temporal_version = _require_optional_str(
            mapping.get("temporal_constitution_version"),
            "registry.temporal_constitution_version",
        )
        raw_axioms = mapping.get("axioms")
        axioms: list[dict[str, Any]] = (
            [dict(a) for a in raw_axioms if isinstance(a, Mapping)]
            if isinstance(raw_axioms, list)
            else []
        )
        raw_bindings = mapping.get("mechanism_bindings")
        mechanism_bindings: list[dict[str, Any]] = (
            [dict(b) for b in raw_bindings if isinstance(b, Mapping)]
            if isinstance(raw_bindings, list)
            else []
        )

        return cls(
            schema_version=schema_version,
            generated_utc=_require_non_empty_str(
                mapping.get("generated_utc"), "registry.generated_utc"
            ),
            repo=_require_non_empty_str(mapping.get("repo"), "registry.repo"),
            coverage_receipt=CoverageReceiptV1.from_dict(
                mapping.get("coverage_receipt")
            ),
            principles=principles,
            temporal_constitution_version=temporal_version,
            axioms=axioms,
            mechanism_bindings=mechanism_bindings,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo": self.repo,
            "coverage_receipt": self.coverage_receipt.to_dict(),
            "principles": [principle.to_dict() for principle in self.principles],
        }
        if self.temporal_constitution_version:
            payload["temporal_constitution_version"] = self.temporal_constitution_version
        if self.axioms:
            payload["axioms"] = [dict(a) for a in self.axioms]
        if self.mechanism_bindings:
            payload["mechanism_bindings"] = [dict(b) for b in self.mechanism_bindings]
        return payload


def validate_doctrine_principle(data: Mapping[str, Any]) -> DoctrinePrincipleV1:
    """Validate and parse a single doctrine principle mapping."""
    return DoctrinePrincipleV1.from_dict(data)


def validate_doctrine_registry(data: Mapping[str, Any]) -> DoctrineRegistryV1:
    """Validate and parse a full doctrine registry mapping."""
    return DoctrineRegistryV1.from_dict(data)


__all__ = [
    "DOCTRINE_SCHEMA_VERSION",
    "FORBIDDEN_PRINCIPLE_FIELDS",
    "VALID_PRINCIPLE_STATUSES",
    "CoverageReceiptV1",
    "DoctrinePrincipleV1",
    "DoctrineRegistryV1",
    "DoctrineRubricV1",
    "DoctrineValidationError",
    "ThreeGearDivisionV1",
    "validate_doctrine_principle",
    "validate_doctrine_registry",
]
