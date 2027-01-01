"""Cross-shift memory-cone compression fidelity verifier (BJ-3 #8181).

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Verifies that cross-shift memory-cone compression preserves:
  - founder_rulings (non-negotiable directives and stop conditions)
  - tensions_and_hedges (explicit uncertainties, caveats, blockers, dissent)
  - required anchor tokens (caller-supplied tokens and irreducible anchor sets)

Fails closed whenever any founder ruling, hedge/uncertainty, or required anchor
token is dropped during compression. Writes fidelity receipts atomically via
``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.fs_atomic import atomic_write_json
from fractalpus.memory_cells.pcp_fidelity_auditor import (
    DEFAULT_MAX_PCP_CHARS,
    PcpFidelityAuditError,
    PcpFidelityAuditReport,
    audit_pcp_fidelity,
)

SCHEMA_VERSION = "MemoryConeFidelityReportV1"
ORGAN_ID = "fractalpus.consolidation.memory_cone_fidelity"

CRITICAL_CATEGORIES: tuple[str, ...] = (
    "founder_rulings",
    "tensions_and_hedges",
)

CASE_INSENSITIVE_CATEGORIES: frozenset[str] = frozenset(
    {"uuids", "commit_shas"}
)


class MemoryConeFidelityError(ValueError):
    """Raised when fail-closed memory-cone fidelity verification fails."""

    def __init__(
        self,
        message: str,
        *,
        report: MemoryConeFidelityReport,
    ) -> None:
        super().__init__(message)
        self.report = report


@dataclass
class MemoryConeFidelityReport:
    """Structured receipt for cross-shift memory-cone compression fidelity."""

    schema_version: str = SCHEMA_VERSION
    passed: bool = False
    label: str = ""
    checked_utc: str = ""
    source_anchor_digest: str = ""
    capsule_anchor_digest: str = ""
    digest_match: bool = False
    source_anchor_count: int = 0
    retained_anchor_count: int = 0
    dropped_founder_rulings: list[str] = field(default_factory=list)
    dropped_hedges: list[str] = field(default_factory=list)
    dropped_required_tokens: list[str] = field(default_factory=list)
    missing_by_category: dict[str, list[str]] = field(default_factory=dict)
    failure_reasons: list[str] = field(default_factory=list)
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": bool(self.passed),
            "label": self.label,
            "checked_utc": self.checked_utc,
            "source_anchor_digest": self.source_anchor_digest,
            "capsule_anchor_digest": self.capsule_anchor_digest,
            "digest_match": bool(self.digest_match),
            "source_anchor_count": int(self.source_anchor_count),
            "retained_anchor_count": int(self.retained_anchor_count),
            "dropped_founder_rulings": list(self.dropped_founder_rulings),
            "dropped_hedges": list(self.dropped_hedges),
            "dropped_required_tokens": list(self.dropped_required_tokens),
            "missing_by_category": {
                k: list(v) for k, v in self.missing_by_category.items()
            },
            "failure_reasons": list(self.failure_reasons),
            "receipt_path": self.receipt_path,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


def _normalize_anchor_map(anchors: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    for key in sorted(anchors.keys()):
        raw = anchors.get(key, ())
        if isinstance(raw, (str, bytes)):
            normalized[str(key)] = [str(raw)]
        else:
            normalized[str(key)] = [str(item) for item in raw]
    return normalized


def _digest_anchor_map(anchors: Mapping[str, Sequence[str]]) -> str:
    canonical = json.dumps(
        _normalize_anchor_map(anchors),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _flatten_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.append(str(k))
            _flatten_strings(v, out)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            _flatten_strings(item, out)
    elif obj is not None:
        out.append(str(obj))


def _coerce_anchors(
    payload: Mapping[str, Sequence[str]] | Any,
) -> dict[str, list[str]]:
    if hasattr(payload, "anchors") and isinstance(payload.anchors, Mapping):
        return _normalize_anchor_map(payload.anchors)
    if isinstance(payload, Mapping):
        nested = payload.get("anchors")
        if isinstance(nested, Mapping):
            return _normalize_anchor_map(nested)
        return _normalize_anchor_map(payload)
    raise TypeError(
        f"Expected anchor mapping or capsule with .anchors, got {type(payload).__name__}"
    )


def write_fidelity_receipt(
    report: MemoryConeFidelityReport,
    receipt_path: Path | str,
) -> Path:
    """Atomically write a ``MemoryConeFidelityReport`` JSON receipt."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    report.receipt_path = str(target)
    atomic_write_json(target, report.to_dict(), indent=2)
    return target


def verify_memory_cone_fidelity(
    source_anchors: Mapping[str, Sequence[str]] | Any,
    capsule_anchors: Mapping[str, Sequence[str]] | Any,
    *,
    required_tokens: Sequence[str] | None = None,
    capsule_text: str | None = None,
    receipt_path: Path | str | None = None,
    strict: bool = False,
    label: str = "",
) -> MemoryConeFidelityReport:
    """Verify cross-shift memory-cone compression fidelity (fail-closed).

    Checks that every anchor in ``source_anchors``—with explicit tracking for
    ``founder_rulings``, ``tensions_and_hedges`` (hedges/uncertainties), and
    caller-supplied ``required_tokens``—is preserved in ``capsule_anchors``.
    Optionally writes the receipt atomically to ``receipt_path`` via
    ``fractalpus.fs_atomic.atomic_write_json``.
    """
    src_map = _coerce_anchors(source_anchors)
    cap_map = _coerce_anchors(capsule_anchors)

    src_digest = _digest_anchor_map(src_map)
    cap_digest = _digest_anchor_map(cap_map)

    all_categories = sorted(set(src_map.keys()) | set(cap_map.keys()))
    missing_by_category: dict[str, list[str]] = {}
    source_count = 0
    retained_count = 0

    for cat in all_categories:
        src_items = src_map.get(cat, [])
        cap_items = cap_map.get(cat, [])
        if cat in CASE_INSENSITIVE_CATEGORIES:
            cap_lookup = {item.lower() for item in cap_items}
            for item in src_items:
                source_count += 1
                if item.lower() in cap_lookup:
                    retained_count += 1
                else:
                    missing_by_category.setdefault(cat, []).append(item)
        else:
            cap_lookup = set(cap_items)
            for item in src_items:
                source_count += 1
                if item in cap_lookup:
                    retained_count += 1
                else:
                    missing_by_category.setdefault(cat, []).append(item)

    dropped_founder = list(missing_by_category.get("founder_rulings", []))
    dropped_hedges = list(missing_by_category.get("tensions_and_hedges", []))

    dropped_required: list[str] = []
    if required_tokens:
        haystack_parts: list[str] = []
        _flatten_strings(cap_map, haystack_parts)
        if capsule_text:
            haystack_parts.append(str(capsule_text))
        haystack = "\n".join(haystack_parts)
        for token in required_tokens:
            tok = str(token)
            if tok and tok not in haystack:
                dropped_required.append(tok)

    digest_match = (src_digest == cap_digest) if source_count > 0 else True
    failure_reasons: list[str] = []
    if dropped_founder:
        failure_reasons.append(
            f"dropped {len(dropped_founder)} founder_ruling anchor(s)"
        )
    if dropped_hedges:
        failure_reasons.append(
            f"dropped {len(dropped_hedges)} tension/hedge anchor(s)"
        )
    if dropped_required:
        failure_reasons.append(
            f"dropped {len(dropped_required)} required anchor token(s)"
        )
    other_missing = {
        k: v
        for k, v in missing_by_category.items()
        if k not in CRITICAL_CATEGORIES
    }
    if other_missing:
        total_other = sum(len(v) for v in other_missing.values())
        failure_reasons.append(
            f"dropped {total_other} anchor(s) across {sorted(other_missing.keys())}"
        )
    if not digest_match:
        failure_reasons.append("source/capsule anchor digest mismatch")

    passed = not failure_reasons
    report = MemoryConeFidelityReport(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        label=label,
        checked_utc=datetime.now(timezone.utc).isoformat(),
        source_anchor_digest=src_digest,
        capsule_anchor_digest=cap_digest,
        digest_match=digest_match,
        source_anchor_count=source_count,
        retained_anchor_count=retained_count,
        dropped_founder_rulings=dropped_founder,
        dropped_hedges=dropped_hedges,
        dropped_required_tokens=dropped_required,
        missing_by_category=missing_by_category,
        failure_reasons=failure_reasons,
    )

    if receipt_path is not None:
        write_fidelity_receipt(report, receipt_path)

    if strict and not report.passed:
        detail = "; ".join(report.failure_reasons) or "unknown fidelity failure"
        raise MemoryConeFidelityError(
            f"Memory-cone compression fidelity failed: {detail}",
            report=report,
        )

    return report


def verify_pcp_fidelity(
    pcp_text: str,
    *,
    required_directives: Sequence[str] = (),
    required_anchors: Sequence[str] = (),
    required_hard_walls: Sequence[str] = IMMUTABLE_HARD_WALLS,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
    receipt_path: Path | str | None = None,
    strict: bool = False,
) -> PcpFidelityAuditReport:
    """Verify PCP fidelity via ``audit_pcp_fidelity`` with optional atomic receipt."""
    report = audit_pcp_fidelity(
        pcp_text,
        required_directives=required_directives,
        required_anchors=required_anchors,
        required_hard_walls=required_hard_walls,
        max_pcp_chars=max_pcp_chars,
        strict=False,
    )

    if receipt_path is not None:
        target = Path(receipt_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(target, report.to_dict(), indent=2)

    if strict and not report.passed:
        raise PcpFidelityAuditError(
            f"PCP fidelity audit failed: {'; '.join(report.failure_reasons) or 'unknown fidelity failure'}",
            report=report,
        )

    return report


__all__ = [
    "CRITICAL_CATEGORIES",
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "MemoryConeFidelityError",
    "MemoryConeFidelityReport",
    "PcpFidelityAuditError",
    "PcpFidelityAuditReport",
    "audit_pcp_fidelity",
    "verify_memory_cone_fidelity",
    "verify_pcp_fidelity",
    "write_fidelity_receipt",
]
