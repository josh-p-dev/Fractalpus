"""Living-Memory Compression Quality & Verbatim Fact-Preservation Scorer (FS-2 #9013).

Pure Python 3.10+ stdlib module that scores compressed living-memory text
against its source text by extracting mandatory verbatim anchors (issue IDs,
commit SHAs, repo-relative file paths, and explicit safety invariants) and
failing closed whenever even a single mandatory anchor is dropped or mutated.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.selective_budget_packer import (
    MemoryPackItem,
    PackedContextReceipt,
    format_packed_context,
    pack_selective_context_budget,
)

__all__ = [
    "COMPRESSION_FIDELITY_SCHEMA_VERSION",
    "DEFAULT_ANCHOR_CATEGORIES",
    "CompressionFidelityInput",
    "CompressionFidelityReport",
    "extract_mandatory_anchors",
    "pack_and_score_context_budget",
    "score_compression_fidelity",
]

COMPRESSION_FIDELITY_SCHEMA_VERSION = "fs2.compression_fidelity_scorer.v1"
DEFAULT_ANCHOR_CATEGORIES: tuple[str, ...] = (
    "issue_id",
    "commit_sha",
    "file_path",
    "safety_invariant",
)

# Issue IDs such as #8902, #9013, #89 (avoiding identifiers like foo#12).
_ISSUE_ID_RE = re.compile(r"(?<![A-Za-z0-9_])#\d{2,}\b")

# Commit SHAs: 7..40 hex chars containing at least one digit and one hex letter
# (rejects pure decimal numbers such as timestamps and hex-like words such as "decade").
_COMMIT_SHA_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?=[0-9a-fA-F]*[0-9])"
    r"(?=[0-9a-fA-F]*[a-fA-F])"
    r"[0-9a-fA-F]{7,40}"
    r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"
)

# Strip HTTP(S) URLs before matching repo-relative file paths.
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Repo-relative file paths with at least one directory separator and an extension.
_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\])"
    r"(?:[A-Za-z0-9_.-]+[\\/])+"
    r"[A-Za-z0-9_.-]+\.[A-Za-z][A-Za-z0-9]{0,9}"
    r"(?![A-Za-z0-9_])"
)


def _dedupe_preserve_order(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        ordered.append(cleaned)
    return tuple(ordered)


def extract_mandatory_anchors(
    text: str,
    extra_anchors: Iterable[str] = (),
) -> dict[str, tuple[str, ...]]:
    """Extract deterministic, deduplicated, order-preserving verbatim anchors.

    Categories returned:
    - ``issue_id``: GitHub-style issue references (e.g., ``#9013``).
    - ``commit_sha``: 7-40 character hex commit hashes containing both digits and letters.
    - ``file_path``: Repo-relative paths containing a separator and file extension.
    - ``safety_invariant``: Explicit mandatory verbatim anchors passed in ``extra_anchors``.
    """
    raw_text = text if isinstance(text, str) else ""
    text_without_urls = _URL_RE.sub(" ", raw_text)

    issue_ids = _dedupe_preserve_order(_ISSUE_ID_RE.findall(text_without_urls))
    commit_shas = _dedupe_preserve_order(_COMMIT_SHA_RE.findall(text_without_urls))
    file_paths = _dedupe_preserve_order(_FILE_PATH_RE.findall(text_without_urls))
    safety_invariants = _dedupe_preserve_order(extra_anchors)

    return {
        "issue_id": issue_ids,
        "commit_sha": commit_shas,
        "file_path": file_paths,
        "safety_invariant": safety_invariants,
    }


@dataclass(frozen=True)
class CompressionFidelityInput:
    """Input payload for verbatim compression fidelity scoring."""

    original_text: str
    compressed_text: str
    mandatory_anchors: tuple[str, ...] = ()
    anchor_categories: tuple[str, ...] = DEFAULT_ANCHOR_CATEGORIES
    source_id: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this input to a JSON-compatible dictionary."""
        return {
            "original_text": self.original_text,
            "compressed_text": self.compressed_text,
            "mandatory_anchors": list(self.mandatory_anchors),
            "anchor_categories": list(self.anchor_categories),
            "source_id": self.source_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CompressionFidelityReport:
    """Result payload produced by ``score_compression_fidelity``.

    ``compression_ratio`` is ``compressed_bytes / original_bytes``, or ``0.0``
    when ``original_bytes == 0`` (keeping JSON output strictly finite).
    ``bytes_saved`` is ``original_bytes - compressed_bytes`` (negative when
    compressed text is larger than original text).
    """

    schema_version: str
    source_id: str
    original_chars: int
    compressed_chars: int
    original_bytes: int
    compressed_bytes: int
    compression_ratio: float
    bytes_saved: int
    reduction_pct: float
    mandatory_anchor_count: int
    preserved_anchors: tuple[str, ...]
    missing_anchors: tuple[str, ...]
    missing_by_category: Mapping[str, tuple[str, ...]]
    anchor_recall: float
    fidelity_ok: bool
    diagnostics: tuple[str, ...]
    scored_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "source_id": self.source_id,
            "original_chars": self.original_chars,
            "compressed_chars": self.compressed_chars,
            "original_bytes": self.original_bytes,
            "compressed_bytes": self.compressed_bytes,
            "compression_ratio": self.compression_ratio,
            "bytes_saved": self.bytes_saved,
            "reduction_pct": self.reduction_pct,
            "mandatory_anchor_count": self.mandatory_anchor_count,
            "preserved_anchors": list(self.preserved_anchors),
            "missing_anchors": list(self.missing_anchors),
            "missing_by_category": {
                category: list(anchors)
                for category, anchors in self.missing_by_category.items()
            },
            "anchor_recall": self.anchor_recall,
            "fidelity_ok": self.fidelity_ok,
            "diagnostics": list(self.diagnostics),
            "scored_at_utc": self.scored_at_utc,
        }


def _coerce_input(
    inp: CompressionFidelityInput | Mapping[str, Any] | None,
    *,
    original_text: str | None,
    compressed_text: str | None,
    mandatory_anchors: Iterable[str],
    anchor_categories: Iterable[str],
    source_id: str,
    metadata: Mapping[str, Any] | None,
) -> CompressionFidelityInput:
    if isinstance(inp, CompressionFidelityInput):
        return inp
    if isinstance(inp, Mapping):
        raw_orig = inp.get("original_text", "")
        raw_comp = inp.get("compressed_text", "")
        raw_mandatory = inp.get("mandatory_anchors", ())
        mandatory_seq = (
            (raw_mandatory,)
            if isinstance(raw_mandatory, str)
            else raw_mandatory
            if isinstance(raw_mandatory, Iterable) and not isinstance(raw_mandatory, bytes)
            else ()
        )
        raw_categories = inp.get("anchor_categories", DEFAULT_ANCHOR_CATEGORIES)
        raw_source_id = inp.get("source_id", "")
        raw_meta = inp.get("metadata")
        return CompressionFidelityInput(
            original_text=raw_orig if isinstance(raw_orig, str) else "",
            compressed_text=raw_comp if isinstance(raw_comp, str) else "",
            mandatory_anchors=_dedupe_preserve_order(mandatory_seq),
            anchor_categories=tuple(raw_categories)
            if raw_categories is not None
            else DEFAULT_ANCHOR_CATEGORIES,
            source_id=raw_source_id if isinstance(raw_source_id, str) else "",
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )
    return CompressionFidelityInput(
        original_text=original_text if isinstance(original_text, str) else "",
        compressed_text=compressed_text if isinstance(compressed_text, str) else "",
        mandatory_anchors=_dedupe_preserve_order(mandatory_anchors),
        anchor_categories=tuple(anchor_categories),
        source_id=source_id if isinstance(source_id, str) else "",
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def score_compression_fidelity(
    inp: CompressionFidelityInput | Mapping[str, Any] | None = None,
    *,
    original_text: str | None = None,
    compressed_text: str | None = None,
    mandatory_anchors: Iterable[str] = (),
    anchor_categories: Iterable[str] = DEFAULT_ANCHOR_CATEGORIES,
    source_id: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> CompressionFidelityReport:
    """Score verbatim fact preservation between original and compressed text.

    Matching is exact and case-sensitive so renamed paths, mutated SHAs, or
    paraphrased safety invariants fail closed.
    """
    payload = _coerce_input(
        inp,
        original_text=original_text,
        compressed_text=compressed_text,
        mandatory_anchors=mandatory_anchors,
        anchor_categories=anchor_categories,
        source_id=source_id,
        metadata=metadata,
    )

    orig_text = payload.original_text if isinstance(payload.original_text, str) else ""
    comp_text = payload.compressed_text if isinstance(payload.compressed_text, str) else ""

    original_chars = len(orig_text)
    compressed_chars = len(comp_text)
    original_bytes = len(orig_text.encode("utf-8"))
    compressed_bytes = len(comp_text.encode("utf-8"))
    bytes_saved = original_bytes - compressed_bytes

    if original_bytes > 0:
        compression_ratio = round(compressed_bytes / original_bytes, 6)
        reduction_pct = round((bytes_saved / original_bytes) * 100.0, 2)
    else:
        compression_ratio = 0.0
        reduction_pct = 0.0

    extracted = extract_mandatory_anchors(
        orig_text,
        extra_anchors=payload.mandatory_anchors,
    )
    active_categories = _dedupe_preserve_order(payload.anchor_categories)

    seen_anchors: set[str] = set()
    preserved: list[str] = []
    missing: list[str] = []
    missing_by_category: dict[str, tuple[str, ...]] = {}
    diagnostics: list[str] = []

    for category in active_categories:
        cat_anchors = extracted.get(category, ())
        cat_missing: list[str] = []
        for anchor in cat_anchors:
            is_present = anchor in comp_text
            if not is_present:
                cat_missing.append(anchor)
                diagnostics.append(f"missing mandatory {category} anchor: {anchor!r}")
            if anchor not in seen_anchors:
                seen_anchors.add(anchor)
                if is_present:
                    preserved.append(anchor)
                else:
                    missing.append(anchor)
        if cat_missing:
            missing_by_category[category] = tuple(cat_missing)

    mandatory_count = len(seen_anchors)
    anchor_recall = (
        1.0 if mandatory_count == 0 else len(preserved) / mandatory_count
    )
    fidelity_ok = len(missing) == 0 and anchor_recall == 1.0

    return CompressionFidelityReport(
        schema_version=COMPRESSION_FIDELITY_SCHEMA_VERSION,
        source_id=payload.source_id,
        original_chars=original_chars,
        compressed_chars=compressed_chars,
        original_bytes=original_bytes,
        compressed_bytes=compressed_bytes,
        compression_ratio=compression_ratio,
        bytes_saved=bytes_saved,
        reduction_pct=reduction_pct,
        mandatory_anchor_count=mandatory_count,
        preserved_anchors=tuple(preserved),
        missing_anchors=tuple(missing),
        missing_by_category=missing_by_category,
        anchor_recall=anchor_recall,
        fidelity_ok=fidelity_ok,
        diagnostics=tuple(diagnostics),
        scored_at_utc=datetime.now(timezone.utc).isoformat(),
    )


def pack_and_score_context_budget(
    items: Iterable[MemoryPackItem],
    budget: int,
    *,
    target_role: str | None = None,
    include_unscoped: bool = True,
    mandatory_anchors: Iterable[str] = (),
    anchor_categories: Iterable[str] = DEFAULT_ANCHOR_CATEGORIES,
    source_id: str = "",
    separator: str = "\n\n",
    metadata: Mapping[str, Any] | None = None,
) -> tuple[PackedContextReceipt, CompressionFidelityReport]:
    """Pack role-scoped memory items within ``budget`` and score anchor fidelity."""
    materialized = tuple(items)
    receipt = pack_selective_context_budget(
        materialized,
        budget,
        target_role=target_role,
        include_unscoped=include_unscoped,
    )
    packed_text = format_packed_context(receipt, separator=separator)

    source_parts: list[str] = []
    if receipt.ok:
        filtered = set(receipt.role_filtered_ids)
        source_parts = [
            item.content
            for item in materialized
            if isinstance(item, MemoryPackItem)
            and item.id not in filtered
            and item.content
        ]
    else:
        source_parts = [
            item.content
            for item in materialized
            if isinstance(item, MemoryPackItem) and item.content
        ]

    report = score_compression_fidelity(
        original_text=separator.join(source_parts),
        compressed_text=packed_text,
        mandatory_anchors=mandatory_anchors,
        anchor_categories=anchor_categories,
        source_id=source_id,
        metadata=metadata,
    )
    return receipt, report
