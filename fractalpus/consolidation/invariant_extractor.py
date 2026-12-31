"""Conceptual Root-Cause & Causal Invariant Extractor (#4068).

Parses structured correction events into normalized causal invariants with
deterministic ``claim_id`` and SHA-256 ``evidence_hash``, structural concept
extraction, normalized polarity, and optional TTL expiry computation.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.consolidation.supersession_graph import (
    format_utc_iso,
    parse_iso8601_utc,
)

SCHEMA_VERSION = "CausalInvariantV1"

VALID_POLARITIES: frozenset[str] = frozenset({"allow", "forbid", "require", "avoid"})

_POLARITY_ALIASES: dict[str, str] = {
    "allow": "allow",
    "permit": "allow",
    "enable": "allow",
    "approve": "allow",
    "positive": "allow",
    "forbid": "forbid",
    "prohibit": "forbid",
    "ban": "forbid",
    "deny": "forbid",
    "block": "forbid",
    "never": "forbid",
    "disallow": "forbid",
    "negative": "forbid",
    "require": "require",
    "enforce": "require",
    "mandate": "require",
    "must": "require",
    "always": "require",
    "avoid": "avoid",
    "discourage": "avoid",
    "deprecate": "avoid",
    "prefer_not": "avoid",
}

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when",
        "then", "must", "should", "shall", "have", "been", "were", "only",
        "also", "very", "more", "most", "some", "such", "than", "they", "them",
        "their", "there", "these", "those", "will", "would", "could", "about",
        "after", "before", "under", "over", "each", "every", "both", "all",
        "any", "not", "are", "was", "but", "can", "may", "might", "use",
        "used", "using", "via", "per", "its", "our", "your", "you", "new",
        "never", "always", "avoid", "forbid", "allow", "require", "rule",
        "policy", "belief", "invariant", "correction", "event",
    }
)

_FORBID_CUES: frozenset[str] = frozenset(
    {"never", "forbid", "forbidden", "prohibit", "prohibited", "ban", "banned", "disallow", "block", "cannot", "must_not"}
)
_AVOID_CUES: frozenset[str] = frozenset(
    {"avoid", "discourage", "discouraged", "deprecate", "deprecated", "minimize"}
)
_REQUIRE_CUES: frozenset[str] = frozenset(
    {"must", "require", "required", "always", "enforce", "enforced", "mandate", "mandatory"}
)
_ALLOW_CUES: frozenset[str] = frozenset(
    {"allow", "allowed", "permit", "permitted", "enable", "enabled", "may", "can"}
)


class InvariantValidationError(ValueError):
    """Raised when a correction event or invariant fails validation."""


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_token(token: str) -> str:
    clean = token.lower().strip("_-")
    if len(clean) > 4 and clean.endswith("ies"):
        return clean[:-3] + "y"
    if len(clean) > 4 and clean.endswith("ing"):
        return clean[:-3]
    if len(clean) > 4 and clean.endswith("ed"):
        return clean[:-2]
    if len(clean) > 3 and clean.endswith("s") and not clean.endswith("ss"):
        return clean[:-1]
    return clean


def extract_concepts(text: str, extra_terms: Sequence[str] = ()) -> tuple[str, ...]:
    """Extract normalized conceptual terms structurally from text and fields."""
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(term: str) -> None:
        norm = _normalize_token(term)
        if len(norm) < 3 or norm in _STOPWORDS or norm in seen:
            return
        seen.add(norm)
        ordered.append(norm)

    for raw_extra in extra_terms:
        for tok in _TOKEN_RE.findall(str(raw_extra).lower()):
            _add(tok)

    tokens = _TOKEN_RE.findall(str(text).lower())
    for tok in tokens:
        _add(tok)
        if "_" in tok or "-" in tok:
            for part in re.split(r"[_-]+", tok):
                _add(part)

    return tuple(ordered)


def normalize_polarity(raw_polarity: Any, statement: str = "") -> str:
    """Normalize explicit or inferred polarity to one of ``VALID_POLARITIES``."""
    if raw_polarity is not None and str(raw_polarity).strip() != "":
        if isinstance(raw_polarity, bool):
            raise InvariantValidationError("polarity cannot be a boolean")
        if isinstance(raw_polarity, (int, float)):
            if raw_polarity > 0:
                return "require"
            if raw_polarity < 0:
                return "forbid"
            raise InvariantValidationError("numeric polarity must be non-zero")
        key = str(raw_polarity).strip().lower().replace(" ", "_").replace("-", "_")
        if key in _POLARITY_ALIASES:
            return _POLARITY_ALIASES[key]
        raise InvariantValidationError(
            f"Invalid polarity {raw_polarity!r}; expected one of {sorted(VALID_POLARITIES)}"
        )

    lowered = statement.lower()
    if "do not" in lowered or "don't" in lowered or "must not" in lowered or "should not" in lowered:
        return "forbid"
    raw_tokens = set(_TOKEN_RE.findall(lowered))
    if raw_tokens & _FORBID_CUES:
        return "forbid"
    if raw_tokens & _AVOID_CUES:
        return "avoid"
    if raw_tokens & _REQUIRE_CUES:
        return "require"
    if raw_tokens & _ALLOW_CUES:
        return "allow"
    return "require"


def _infer_scope(event: Mapping[str, Any], statement: str) -> str:
    explicit = event.get("scope")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    for field_name in ("domain", "surface", "subsystem", "module"):
        val = event.get(field_name)
        if val is not None and str(val).strip():
            return str(val).strip()
    match = re.search(r"\b(?:in|for|across|within)\s+([a-z0-9_./-]{3,40})", statement.lower())
    if match:
        return match.group(1).strip(".,;:")
    return "global"


def _parse_ttl_sec(raw_ttl: Any) -> int | None:
    if raw_ttl is None or raw_ttl == "":
        return None
    if isinstance(raw_ttl, bool):
        raise InvariantValidationError("ttl_sec must be a positive integer")
    try:
        ttl = int(raw_ttl)
    except (TypeError, ValueError) as exc:
        raise InvariantValidationError(f"ttl_sec must be an integer, got {raw_ttl!r}") from exc
    if ttl <= 0:
        raise InvariantValidationError(f"ttl_sec must be > 0, got {ttl}")
    return ttl


@dataclass(frozen=True)
class CausalInvariant:
    """Normalized causal invariant extracted from a correction event."""

    claim_id: str
    statement: str
    scope: str
    polarity: str
    ttl_sec: int | None
    evidence_hash: str
    concepts: tuple[str, ...] = ()
    created_at_utc: str = ""
    expiry_utc: str | None = None
    source_event_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "claim_id": self.claim_id,
            "statement": self.statement,
            "scope": self.scope,
            "polarity": self.polarity,
            "ttl_sec": self.ttl_sec,
            "evidence_hash": self.evidence_hash,
            "concepts": list(self.concepts),
            "created_at_utc": self.created_at_utc,
            "expiry_utc": self.expiry_utc,
            "source_event_id": self.source_event_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalInvariant:
        if not isinstance(data, Mapping):
            raise InvariantValidationError("CausalInvariant record must be a mapping")
        statement = str(data.get("statement") or "").strip()
        if not statement:
            raise InvariantValidationError("statement must be a non-empty string")
        claim_id = str(data.get("claim_id") or "").strip()
        if not claim_id:
            raise InvariantValidationError("claim_id must be a non-empty string")
        scope = str(data.get("scope") or "global").strip() or "global"
        polarity = normalize_polarity(data.get("polarity"), statement)
        ttl_sec = _parse_ttl_sec(data.get("ttl_sec"))
        evidence_hash = str(data.get("evidence_hash") or "").strip()
        if not evidence_hash:
            raise InvariantValidationError("evidence_hash must be a non-empty string")
        raw_concepts = data.get("concepts", ())
        if isinstance(raw_concepts, (str, bytes)) or not isinstance(raw_concepts, Sequence):
            raise InvariantValidationError("concepts must be a sequence of strings")
        concepts = tuple(str(c).strip() for c in raw_concepts if str(c).strip())
        created_at_utc = str(data.get("created_at_utc") or "").strip()
        if created_at_utc:
            created_at_utc = format_utc_iso(parse_iso8601_utc(created_at_utc, field_name="created_at_utc"))
        raw_expiry = data.get("expiry_utc")
        expiry_utc = (
            format_utc_iso(parse_iso8601_utc(str(raw_expiry), field_name="expiry_utc"))
            if raw_expiry is not None and str(raw_expiry).strip()
            else None
        )
        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            claim_id=claim_id,
            statement=statement,
            scope=scope,
            polarity=polarity,
            ttl_sec=ttl_sec,
            evidence_hash=evidence_hash,
            concepts=concepts,
            created_at_utc=created_at_utc,
            expiry_utc=expiry_utc,
            source_event_id=str(data.get("source_event_id") or "").strip(),
            metadata=metadata,
            schema_version=str(data.get("schema_version") or SCHEMA_VERSION),
        )


def extract_invariant(event: Mapping[str, Any]) -> CausalInvariant:
    """Parse a structured correction event into a normalized ``CausalInvariant``."""
    if not isinstance(event, Mapping):
        raise InvariantValidationError("Correction event must be a mapping")

    statement = str(
        event.get("statement")
        or event.get("correction")
        or event.get("rule")
        or event.get("invariant")
        or event.get("message")
        or ""
    ).strip()
    if not statement:
        raise InvariantValidationError("Correction event must include a non-empty statement")

    polarity = normalize_polarity(event.get("polarity"), statement)
    scope = _infer_scope(event, statement)
    ttl_sec = _parse_ttl_sec(event.get("ttl_sec"))

    raw_created = event.get("created_at_utc") or event.get("timestamp_utc")
    created_dt = (
        parse_iso8601_utc(raw_created, field_name="created_at_utc")
        if raw_created is not None and str(raw_created).strip()
        else datetime.now(timezone.utc)
    )
    created_at_utc = format_utc_iso(created_dt)

    raw_expiry = event.get("expiry_utc")
    if raw_expiry is not None and str(raw_expiry).strip():
        expiry_utc: str | None = format_utc_iso(parse_iso8601_utc(raw_expiry, field_name="expiry_utc"))
    elif ttl_sec is not None:
        expiry_utc = format_utc_iso(created_dt + timedelta(seconds=ttl_sec))
    else:
        expiry_utc = None

    extra_terms: list[str] = []
    for key in ("concepts", "tags", "topics", "keywords"):
        val = event.get(key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            extra_terms.extend(str(item) for item in val)
        elif isinstance(val, str) and val.strip():
            extra_terms.append(val)
    if scope != "global":
        extra_terms.append(scope)

    concepts = extract_concepts(statement, extra_terms=extra_terms)
    source_event_id = str(event.get("event_id") or event.get("source_event_id") or "").strip()

    canonical_claim_seed = {
        "scope": scope,
        "polarity": polarity,
        "statement": " ".join(statement.lower().split()),
    }
    explicit_claim_id = str(event.get("claim_id") or "").strip()
    claim_id = explicit_claim_id or f"inv-{_sha256_hex(_canonical_json(canonical_claim_seed))[:16]}"

    evidence_payload = {
        "claim_id": claim_id,
        "statement": statement,
        "scope": scope,
        "polarity": polarity,
        "ttl_sec": ttl_sec,
        "source_event_id": source_event_id,
        "evidence": event.get("evidence", ""),
    }
    evidence_hash = _sha256_hex(_canonical_json(evidence_payload))

    raw_meta = event.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    if "root_cause" in event and "root_cause" not in metadata:
        metadata["root_cause"] = str(event["root_cause"])

    return CausalInvariant(
        claim_id=claim_id,
        statement=statement,
        scope=scope,
        polarity=polarity,
        ttl_sec=ttl_sec,
        evidence_hash=evidence_hash,
        concepts=concepts,
        created_at_utc=created_at_utc,
        expiry_utc=expiry_utc,
        source_event_id=source_event_id,
        metadata=metadata,
    )


def extract_invariants_batch(events: Sequence[Mapping[str, Any]]) -> list[CausalInvariant]:
    """Extract and validate a batch of correction events."""
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise InvariantValidationError("events must be a sequence of event mappings")
    return [extract_invariant(event) for event in events]


def _merge_reason_values(existing: Any, incoming: Any) -> str | None:
    """Merge ``reason`` / ``root_cause`` values deterministically without dropping any."""
    unique: list[str] = []
    seen: set[str] = set()
    for raw in (existing, incoming):
        if raw is None:
            continue
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            for part in str(item).split(" | "):
                clean = part.strip()
                if clean and clean not in seen:
                    seen.add(clean)
                    unique.append(clean)
    if not unique:
        return None
    return " | ".join(sorted(unique))


def _merge_expiry_utc(existing: str | None, incoming: str | None) -> str | None:
    """Keep the earliest (most conservative) valid UTC expiry across duplicates."""
    candidates: list[datetime] = []
    for raw in (existing, incoming):
        if raw is not None and str(raw).strip():
            candidates.append(parse_iso8601_utc(str(raw), field_name="expiry_utc"))
    if not candidates:
        return None
    return format_utc_iso(min(candidates))


def deduplicate_invariants(invariants: Sequence[CausalInvariant]) -> list[CausalInvariant]:
    """Deduplicate equivalent wave invariants while preserving Reason+Expiry metadata.

    Groups records by normalized ``(scope, polarity, normalized_statement)``
    (or ``claim_id`` if it already matched a prior record). When merging
    duplicates:

    - Keeps the earliest (most conservative) valid ``expiry_utc`` when multiple
      exist, or the sole non-null expiry when one record omits it.
    - Preserves all unique non-empty ``reason`` and ``root_cause`` metadata
      values deterministically (sorted and joined with ``" | "``).
    - Unions ``concepts`` deterministically.
    """
    if isinstance(invariants, (str, bytes)) or not isinstance(invariants, Sequence):
        raise InvariantValidationError("invariants must be a sequence of CausalInvariant records")

    merged_by_key: dict[tuple[str, str, str], CausalInvariant] = {}
    key_by_claim_id: dict[str, tuple[str, str, str]] = {}
    order: list[tuple[str, str, str]] = []

    for inv in invariants:
        if not isinstance(inv, CausalInvariant):
            raise InvariantValidationError(
                f"Expected CausalInvariant instance, got {type(inv).__name__}"
            )
        norm_stmt = " ".join(inv.statement.lower().split())
        norm_key = (inv.scope.strip().lower(), inv.polarity.strip().lower(), norm_stmt)
        canonical_key = key_by_claim_id.get(inv.claim_id, norm_key)

        if canonical_key not in merged_by_key:
            merged_by_key[canonical_key] = inv
            key_by_claim_id[inv.claim_id] = canonical_key
            order.append(canonical_key)
            continue

        prev = merged_by_key[canonical_key]
        merged_meta = dict(prev.metadata)
        for k, v in inv.metadata.items():
            if k in {"reason", "root_cause"}:
                merged_val = _merge_reason_values(merged_meta.get(k), v)
                if merged_val is not None:
                    merged_meta[k] = merged_val
            elif k not in merged_meta or merged_meta[k] in (None, ""):
                merged_meta[k] = v

        for field_name in ("reason", "root_cause"):
            if field_name in prev.metadata and field_name not in inv.metadata:
                merged_val = _merge_reason_values(prev.metadata.get(field_name), None)
                if merged_val is not None:
                    merged_meta[field_name] = merged_val

        merged_expiry = _merge_expiry_utc(prev.expiry_utc, inv.expiry_utc)
        merged_concepts = tuple(dict.fromkeys((*prev.concepts, *inv.concepts)))

        merged_by_key[canonical_key] = CausalInvariant(
            claim_id=prev.claim_id,
            statement=prev.statement,
            scope=prev.scope,
            polarity=prev.polarity,
            ttl_sec=prev.ttl_sec if prev.ttl_sec is not None else inv.ttl_sec,
            evidence_hash=prev.evidence_hash,
            concepts=merged_concepts,
            created_at_utc=prev.created_at_utc or inv.created_at_utc,
            expiry_utc=merged_expiry,
            source_event_id=prev.source_event_id or inv.source_event_id,
            metadata=merged_meta,
            schema_version=prev.schema_version,
        )
        key_by_claim_id[inv.claim_id] = canonical_key

    return [merged_by_key[k] for k in order]
