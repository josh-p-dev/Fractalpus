"""Structured ingestor normalizing cross-harness peer-review / Astra findings into scars.

Normalizes raw findings into durable deduplicated ``ScarRecord`` objects with
mandatory ``reason``, ``expiry``, and AST-checkable invariant rules. Rejects
scars missing ``reason`` or ``expiry`` fail-closed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


class ScarValidationError(ValueError):
    """Raised fail-closed when a scar finding is missing required fields."""


@dataclass(frozen=True)
class AstInvariantRule:
    """AST-checkable invariant rule attached to a normalized scar record."""

    kind: str  # forbid_node | forbid_call | require_guard | pattern_check
    target_pattern: str
    forbidden_nodes: tuple[str, ...] = field(default_factory=tuple)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target_pattern": self.target_pattern,
            "forbidden_nodes": list(self.forbidden_nodes),
            "description": self.description,
        }


@dataclass(frozen=True)
class ScarRecord:
    """Durable, deduplicated scar record with mandatory reason and expiry."""

    scar_id: str
    fingerprint: str
    title: str
    category: str
    reason: str
    expiry: str
    invariant_rule: AstInvariantRule
    sources: tuple[str, ...] = field(default_factory=tuple)
    occurrences: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "fingerprint": self.fingerprint,
            "title": self.title,
            "category": self.category,
            "reason": self.reason,
            "expiry": self.expiry,
            "invariant_rule": self.invariant_rule.to_dict(),
            "sources": list(self.sources),
            "occurrences": self.occurrences,
        }


@dataclass
class ScarIngestionReport:
    """Result of ingesting a batch of raw findings."""

    accepted: list[ScarRecord] = field(default_factory=list)
    deduplicated_count: int = 0
    rejected: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": [r.to_dict() for r in self.accepted],
            "deduplicated_count": self.deduplicated_count,
            "rejected": list(self.rejected),
        }


_WHITESPACE_RE = re.compile(r"\s+")


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value).strip())


def _build_invariant_rule(raw: Mapping[str, Any], category: str, title: str) -> AstInvariantRule:
    raw_rule = raw.get("invariant_rule")
    if isinstance(raw_rule, Mapping):
        kind = _norm_text(raw_rule.get("kind")) or "forbid_call"
        target_pattern = _norm_text(raw_rule.get("target_pattern")) or "*.py"
        raw_nodes = raw_rule.get("forbidden_nodes") or ()
        nodes = tuple(str(n).strip() for n in raw_nodes if str(n).strip())
        desc = _norm_text(raw_rule.get("description")) or title
        return AstInvariantRule(
            kind=kind,
            target_pattern=target_pattern,
            forbidden_nodes=nodes,
            description=desc,
        )

    target_pattern = _norm_text(raw.get("target_pattern") or raw.get("file_path")) or "*.py"
    if "stub" in category.lower() or "hollow" in title.lower():
        return AstInvariantRule(
            kind="forbid_node",
            target_pattern=target_pattern,
            forbidden_nodes=("Pass", "Raise:NotImplementedError"),
            description=title,
        )
    return AstInvariantRule(
        kind="pattern_check",
        target_pattern=target_pattern,
        forbidden_nodes=(),
        description=title,
    )


def _compute_fingerprint(category: str, title: str, target_pattern: str) -> str:
    canonical = f"{category.lower()}|{title.lower()}|{target_pattern.lower()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class AstraScarIngestor:
    """Normalizes and deduplicates cross-harness peer-review / Astra findings."""

    def ingest(
        self,
        findings: Sequence[Mapping[str, Any]],
        *,
        strict: bool = True,
    ) -> ScarIngestionReport:
        """Ingest raw findings into deduplicated scars; fail-closed on missing reason/expiry."""
        by_fp: dict[str, ScarRecord] = {}
        dedup_count = 0
        rejected: list[dict[str, str]] = []

        for idx, raw in enumerate(findings):
            if not isinstance(raw, Mapping):
                msg = f"Finding[{idx}] must be a mapping"
                if strict:
                    raise ScarValidationError(msg)
                rejected.append({"index": str(idx), "error": msg})
                continue

            title = _norm_text(raw.get("title") or raw.get("summary") or raw.get("message"))
            category = _norm_text(raw.get("category") or raw.get("kind")) or "general"
            reason = _norm_text(raw.get("reason"))
            expiry = _norm_text(raw.get("expiry"))
            source = _norm_text(raw.get("source") or raw.get("reviewer")) or "astra"

            missing: list[str] = []
            if not title:
                missing.append("title")
            if not reason:
                missing.append("reason")
            if not expiry:
                missing.append("expiry")

            if missing:
                msg = f"Finding[{idx}] missing mandatory field(s): {', '.join(missing)}"
                if strict:
                    raise ScarValidationError(msg)
                rejected.append({"index": str(idx), "error": msg})
                continue

            rule = _build_invariant_rule(raw, category, title)
            fp = _compute_fingerprint(category, title, rule.target_pattern)
            if fp in by_fp:
                existing = by_fp[fp]
                merged_sources = tuple(sorted(set(existing.sources) | {source}))
                by_fp[fp] = ScarRecord(
                    scar_id=existing.scar_id,
                    fingerprint=existing.fingerprint,
                    title=existing.title,
                    category=existing.category,
                    reason=existing.reason,
                    expiry=existing.expiry,
                    invariant_rule=existing.invariant_rule,
                    sources=merged_sources,
                    occurrences=existing.occurrences + 1,
                )
                dedup_count += 1
            else:
                scar_id = f"scar-astra-{fp[:12]}"
                by_fp[fp] = ScarRecord(
                    scar_id=scar_id,
                    fingerprint=fp,
                    title=title,
                    category=category,
                    reason=reason,
                    expiry=expiry,
                    invariant_rule=rule,
                    sources=(source,),
                    occurrences=1,
                )

        accepted = sorted(by_fp.values(), key=lambda r: (-r.occurrences, r.scar_id))
        return ScarIngestionReport(
            accepted=accepted,
            deduplicated_count=dedup_count,
            rejected=rejected,
        )


def ingest_astra_scars(
    findings: Sequence[Mapping[str, Any]],
    *,
    strict: bool = True,
) -> ScarIngestionReport:
    """Convenience entrypoint for ingesting and deduplicating Astra findings."""
    return AstraScarIngestor().ingest(findings, strict=strict)
