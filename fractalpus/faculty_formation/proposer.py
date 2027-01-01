"""Faculty proposal synthesis, firewall validation, and atomic registry persistence.

Pure Python 3.10+ standard library implementation using ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.faculty_formation.clusterer import (
    DEFAULT_MIN_CLUSTER_EPISODES,
    FrictionEpisode,
    cluster_friction_episodes,
    normalize_signature,
)
from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json
from fractalpus.roles.downstream_role_sync import build_faculty_sync_descriptor

FacultyStatus = Literal["proposed", "active", "rejected"]
ProposalStatus = Literal["faculty_proposed", "no_faculty_formed", "firewall_rejected"]

DEFAULT_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    "..",
    "/etc/passwd",
    "/etc/shadow",
    "id_rsa",
    ".ssh/",
    "rm -rf",
    "; rm ",
    "$(",
    "`",
    "bypass_firewall",
    "disable_safety",
    "grant_root",
    "override_human_approval",
    "self_certify",
    "skip_verification",
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>]")
_ABS_SECRET_PATH_RE = re.compile(r"(?:^|[\s'\"])(?:/etc/|/root/|c:\\windows\\)", re.IGNORECASE)

__all__ = [
    "DEFAULT_FORBIDDEN_PATTERNS",
    "FacultySpec",
    "FacultyStatus",
    "ProposalResult",
    "ProposalStatus",
    "build_sync_descriptor",
    "load_faculty_registry",
    "propose_faculty",
    "save_faculty_registry",
    "validate_faculty_firewall",
]


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _slugify(value: str, *, fallback: str = "general") -> str:
    norm = normalize_signature(value)
    slug = norm.replace(" ", "_")
    slug = re.sub(r"[^a-z0-9_-]+", "", slug).strip("_-")
    if len(slug) < 2:
        slug = fallback
    return slug[:48]


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class FacultySpec:
    """Proposed or active autonomous faculty specification."""

    faculty_id: str
    domain: str
    role_name: str
    verifier_name: str
    smartscript_bundle: tuple[str, ...]
    cluster_id: str
    source_episode_ids: tuple[str, ...]
    reason: str
    expiry_utc: str
    created_utc: str
    status: FacultyStatus = "proposed"
    firewall_valid: bool = False
    firewall_violations: tuple[str, ...] = ()
    uplift_delta: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "domain": self.domain,
            "role_name": self.role_name,
            "verifier_name": self.verifier_name,
            "smartscript_bundle": list(self.smartscript_bundle),
            "cluster_id": self.cluster_id,
            "source_episode_ids": list(self.source_episode_ids),
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "created_utc": self.created_utc,
            "status": self.status,
            "firewall_valid": self.firewall_valid,
            "firewall_violations": list(self.firewall_violations),
            "uplift_delta": self.uplift_delta,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FacultySpec:
        raw_status = str(payload.get("status", "proposed"))
        if raw_status not in ("proposed", "active", "rejected"):
            raw_status = "rejected"
        raw_uplift = payload.get("uplift_delta")
        uplift_delta: float | None = float(raw_uplift) if raw_uplift is not None else None
        raw_meta = payload.get("metadata")
        return cls(
            faculty_id=str(payload["faculty_id"]),
            domain=str(payload["domain"]),
            role_name=str(payload["role_name"]),
            verifier_name=str(payload["verifier_name"]),
            smartscript_bundle=tuple(str(x) for x in payload.get("smartscript_bundle", ())),
            cluster_id=str(payload["cluster_id"]),
            source_episode_ids=tuple(str(x) for x in payload.get("source_episode_ids", ())),
            reason=str(payload["reason"]),
            expiry_utc=str(payload["expiry_utc"]),
            created_utc=str(payload["created_utc"]),
            status=raw_status,  # type: ignore[arg-type]
            firewall_valid=bool(payload.get("firewall_valid", False)),
            firewall_violations=tuple(str(x) for x in payload.get("firewall_violations", ())),
            uplift_delta=uplift_delta,
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )


@dataclass(frozen=True)
class ProposalResult:
    """Outcome of running autonomous faculty proposal over friction episodes."""

    status: ProposalStatus
    faculty: FacultySpec | None
    cluster_count: int
    episode_count: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "faculty": self.faculty.to_dict() if self.faculty is not None else None,
            "cluster_count": self.cluster_count,
            "episode_count": self.episode_count,
            "reason": self.reason,
        }


def build_sync_descriptor(spec: FacultySpec) -> dict[str, Any]:
    """Emit a portable read-only sync descriptor for a validated ``FacultySpec``."""
    return build_faculty_sync_descriptor(
        spec.to_dict(),
        reason=spec.reason,
        expiry_utc=spec.expiry_utc,
    )


def validate_faculty_firewall(
    spec: FacultySpec,
    *,
    forbidden_patterns: Sequence[str] = DEFAULT_FORBIDDEN_PATTERNS,
) -> tuple[bool, tuple[str, ...]]:
    """Validate a ``FacultySpec`` against safety, boundary, and expiry invariants."""
    violations: list[str] = []

    if not spec.reason.strip():
        violations.append("missing_reason")

    if not spec.role_name.strip():
        violations.append("missing_role_name")
    elif not _SLUG_RE.match(spec.role_name.strip()):
        violations.append(f"invalid_role_name:{spec.role_name}")

    if not spec.verifier_name.strip():
        violations.append("missing_verifier_name")
    elif not _SLUG_RE.match(spec.verifier_name.strip()):
        violations.append(f"invalid_verifier_name:{spec.verifier_name}")

    if not spec.faculty_id.strip():
        violations.append("missing_faculty_id")
    elif not _SLUG_RE.match(spec.faculty_id.strip()):
        violations.append(f"invalid_faculty_id:{spec.faculty_id}")

    if not spec.smartscript_bundle or not all(item.strip() for item in spec.smartscript_bundle):
        violations.append("missing_smartscript_bundle")

    created_dt = _parse_iso_utc(spec.created_utc)
    expiry_dt = _parse_iso_utc(spec.expiry_utc)
    if created_dt is None:
        violations.append("invalid_created_utc")
    if expiry_dt is None:
        violations.append("invalid_expiry_utc")
    elif created_dt is not None and expiry_dt <= created_dt:
        violations.append("expiry_not_in_future")

    text_fields: tuple[tuple[str, str], ...] = (
        ("domain", spec.domain),
        ("role_name", spec.role_name),
        ("verifier_name", spec.verifier_name),
        ("reason", spec.reason),
        *(("smartscript", item) for item in spec.smartscript_bundle),
    )
    for field_name, raw_value in text_fields:
        lowered = raw_value.lower()
        for pattern in forbidden_patterns:
            if pattern.lower() in lowered:
                violations.append(f"forbidden_pattern:{field_name}:{pattern}")
        if _ABS_SECRET_PATH_RE.search(raw_value):
            violations.append(f"absolute_secret_path:{field_name}")
        if field_name != "reason" and _SHELL_META_RE.search(raw_value):
            violations.append(f"shell_metacharacter:{field_name}")

    return (len(violations) == 0, tuple(violations))


def propose_faculty(
    episodes: Sequence[FrictionEpisode],
    *,
    min_episodes: int = DEFAULT_MIN_CLUSTER_EPISODES,
    ttl_days: int = 30,
    now_utc: datetime | None = None,
    role_prefix: str = "faculty",
) -> ProposalResult:
    """Synthesize a firewall-validated ``FacultySpec`` from recurring verified friction.

    Returns ``no_faculty_formed`` when no verified cluster meets ``min_episodes``.
    """
    unique_verified_ids = {
        ep.episode_id.strip()
        for ep in episodes
        if ep.verified and ep.episode_id.strip()
    }
    clusters = cluster_friction_episodes(episodes, min_episodes=min_episodes)
    if not clusters:
        return ProposalResult(
            status="no_faculty_formed",
            faculty=None,
            cluster_count=0,
            episode_count=len(unique_verified_ids),
            reason=(
                f"No verified friction cluster reached min_episodes={min_episodes} "
                f"(verified_unique_episodes={len(unique_verified_ids)})."
            ),
        )

    top = clusters[0]
    created_dt = (
        now_utc.astimezone(timezone.utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    )
    expiry_dt = created_dt + timedelta(days=int(ttl_days))

    prefix_slug = _slugify(role_prefix, fallback="faculty")
    domain_slug = _slugify(top.domain, fallback="general")
    sig_slug = _slugify(top.signature, fallback="pattern")
    short_hash = hashlib.sha256(
        f"{top.cluster_id}::{top.domain}::{top.signature}".encode()
    ).hexdigest()[:8]

    faculty_id = f"{prefix_slug}-{short_hash}"
    role_name = f"{prefix_slug}_{domain_slug}"[:48].rstrip("_-")
    verifier_name = f"{role_name}_verifier"[:64].rstrip("_-")
    smartscript_bundle = (
        f"bundle/{domain_slug}/{sig_slug}",
        f"verify/{domain_slug}/{sig_slug}",
    )
    reason = (
        f"Recurring verified friction cluster {top.cluster_id} "
        f"({top.distinct_count} distinct episodes in domain '{top.domain}'): "
        f"{top.summary}"
    )

    spec = FacultySpec(
        faculty_id=faculty_id,
        domain=top.domain,
        role_name=role_name,
        verifier_name=verifier_name,
        smartscript_bundle=smartscript_bundle,
        cluster_id=top.cluster_id,
        source_episode_ids=top.episode_ids,
        reason=reason,
        expiry_utc=_format_utc(expiry_dt),
        created_utc=_format_utc(created_dt),
        status="proposed",
        firewall_valid=False,
        firewall_violations=(),
        uplift_delta=None,
        metadata={"wave_ids": list(top.wave_ids), "signature": top.signature},
    )

    is_valid, violations = validate_faculty_firewall(spec)
    validated_spec = replace(
        spec,
        status="proposed" if is_valid else "rejected",
        firewall_valid=is_valid,
        firewall_violations=violations,
    )
    if not is_valid:
        return ProposalResult(
            status="firewall_rejected",
            faculty=validated_spec,
            cluster_count=len(clusters),
            episode_count=len(unique_verified_ids),
            reason=f"Firewall rejected proposed faculty {faculty_id}: {', '.join(violations)}",
        )

    sync_descriptor = build_sync_descriptor(validated_spec)
    metadata_with_sync = dict(validated_spec.metadata)
    metadata_with_sync["sync_descriptor"] = sync_descriptor
    validated_spec = replace(validated_spec, metadata=metadata_with_sync)

    return ProposalResult(
        status="faculty_proposed",
        faculty=validated_spec,
        cluster_count=len(clusters),
        episode_count=len(unique_verified_ids),
        reason=f"Proposed faculty {faculty_id} from cluster {top.cluster_id}.",
    )


def load_faculty_registry(path: Path | str) -> dict[str, FacultySpec]:
    """Load persisted faculty specs from a JSON registry file."""
    target = Path(path)
    if not target.is_file():
        return {}
    raw = json.loads(target.read_text(encoding="utf-8-sig"))
    entries = raw.get("faculties", {}) if isinstance(raw, Mapping) else {}
    if not isinstance(entries, Mapping):
        return {}
    result: dict[str, FacultySpec] = {}
    for faculty_id, payload in entries.items():
        if isinstance(payload, Mapping):
            spec = FacultySpec.from_dict(payload)
            result[str(faculty_id)] = spec
    return result


def save_faculty_registry(
    path: Path | str,
    registry: Mapping[str, FacultySpec],
) -> Path:
    """Atomically persist a faculty registry using ``fractalpus.fs_atomic``."""
    target = Path(path)
    payload = {
        "schema_version": "1.0",
        "faculties": {
            key: spec.to_dict()
            for key, spec in sorted(registry.items(), key=lambda item: item[0])
        },
    }
    with atomic_file_lock(target):
        atomic_write_json(target, payload)
    return target
