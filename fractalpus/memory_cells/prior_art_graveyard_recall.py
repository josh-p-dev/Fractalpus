"""Semantic Prior-Art & Graveyard Recall Deduplicator (FC-1 #8902).

Pure Python 3.10+ stdlib module that clusters semantically similar prior-art
and graveyard recall records, selects the freshest canonical entry per cluster,
and preserves every distinct failure reason across collapsed duplicates.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.compression_fidelity_scorer import (
    CompressionFidelityInput,
    CompressionFidelityReport,
    score_compression_fidelity,
)

__all__ = [
    "DEFAULT_SIMILARITY_THRESHOLD",
    "RECALL_SCHEMA_VERSION",
    "DeduplicatedRecallPayload",
    "RecallCluster",
    "RecallEntry",
    "deduplicate_recall_records",
    "normalize_signature",
    "score_deduplicated_recall_fidelity",
    "token_similarity",
    "tokenize_recall_text",
]

RECALL_SCHEMA_VERSION = "fc1.prior_art_graveyard_recall.v1"
DEFAULT_SIMILARITY_THRESHOLD = 0.55

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_MULTISPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "with",
    }
)


def normalize_signature(text: str) -> str:
    """Normalize arbitrary text into a canonical lowercase signature string."""
    if not isinstance(text, str):
        return ""
    lowered = text.strip().lower()
    if not lowered:
        return ""
    cleaned = _NON_ALNUM_RE.sub(" ", lowered)
    return _MULTISPACE_RE.sub(" ", cleaned).strip()


def tokenize_recall_text(text: str) -> frozenset[str]:
    """Extract normalized, stopword-filtered tokens from recall text."""
    if not isinstance(text, str):
        return frozenset()
    tokens = _TOKEN_RE.findall(text.lower())
    return frozenset(tok for tok in tokens if tok and tok not in _STOPWORDS)


def token_similarity(
    tokens_a: frozenset[str],
    tokens_b: frozenset[str],
    idf: Mapping[str, float] | None = None,
) -> float:
    """Compute weighted Jaccard similarity between two token sets."""
    if not tokens_a or not tokens_b:
        return 0.0
    union = tokens_a | tokens_b
    intersection = tokens_a & tokens_b
    if not intersection:
        return 0.0
    if idf is None:
        return len(intersection) / len(union)
    inter_weight = sum(idf.get(tok, 1.0) for tok in intersection)
    union_weight = sum(idf.get(tok, 1.0) for tok in union)
    if union_weight <= 0.0:
        return 0.0
    return inter_weight / union_weight


def _first_nonempty_str(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""


def _parse_utc_epoch(raw: Any) -> tuple[str | None, float | None]:
    """Parse a timestamp value into (iso_utc_string, epoch_seconds)."""
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        epoch = float(raw)
        if not math.isfinite(epoch):
            return None, None
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        return dt.isoformat(), epoch
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return dt_utc.isoformat(), dt_utc.timestamp()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None, None
        candidate = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return None, None
        dt_utc = (
            dt.astimezone(timezone.utc)
            if dt.tzinfo is not None
            else dt.replace(tzinfo=timezone.utc)
        )
        return dt_utc.isoformat(), dt_utc.timestamp()
    return None, None


@dataclass(frozen=True)
class RecallEntry:
    """Normalized representation of a single prior-art or graveyard recall record."""

    entry_id: str
    kind: str
    title: str
    summary: str
    failure_reason: str
    signature: str
    updated_at_utc: str | None = None
    epoch: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this entry to a plain JSON-compatible dictionary."""
        return {
            "entry_id": self.entry_id,
            "kind": self.kind,
            "title": self.title,
            "summary": self.summary,
            "failure_reason": self.failure_reason,
            "signature": self.signature,
            "updated_at_utc": self.updated_at_utc,
            "epoch": self.epoch,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RecallCluster:
    """A cluster of duplicate recall entries collapsed onto one canonical entry."""

    cluster_id: str
    canonical: RecallEntry
    duplicate_ids: tuple[str, ...]
    preserved_failure_reasons: tuple[str, ...]
    member_count: int
    max_similarity: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize this cluster to a plain JSON-compatible dictionary."""
        return {
            "cluster_id": self.cluster_id,
            "canonical": self.canonical.to_dict(),
            "duplicate_ids": list(self.duplicate_ids),
            "preserved_failure_reasons": list(self.preserved_failure_reasons),
            "member_count": self.member_count,
            "max_similarity": self.max_similarity,
        }


@dataclass(frozen=True)
class DeduplicatedRecallPayload:
    """Result payload returned by ``deduplicate_recall_records``."""

    schema_version: str
    input_count: int
    canonical_count: int
    collapsed_duplicate_count: int
    clusters: tuple[RecallCluster, ...]
    canonical_entries: tuple[Mapping[str, Any], ...]
    preserved_failure_reasons: tuple[str, ...]
    cluster_map: Mapping[str, list[str]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this payload to a plain JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "input_count": self.input_count,
            "canonical_count": self.canonical_count,
            "collapsed_duplicate_count": self.collapsed_duplicate_count,
            "clusters": [cluster.to_dict() for cluster in self.clusters],
            "canonical_entries": [dict(entry) for entry in self.canonical_entries],
            "preserved_failure_reasons": list(self.preserved_failure_reasons),
            "cluster_map": {k: list(v) for k, v in self.cluster_map.items()},
        }


def _coerce_entry(record: Mapping[str, Any] | RecallEntry, index: int) -> RecallEntry:
    if isinstance(record, RecallEntry):
        return record
    entry_id = _first_nonempty_str(record, ("entry_id", "issue_id", "id")) or f"recall-{index}"
    kind = _first_nonempty_str(record, ("kind", "record_type", "type")).lower()
    title = _first_nonempty_str(record, ("title", "heading"))
    summary = _first_nonempty_str(record, ("summary", "body", "content", "text", "snippet"))
    failure_reason = _first_nonempty_str(
        record, ("failure_reason", "failure_mode", "reason", "error")
    )
    raw_signature = _first_nonempty_str(record, ("signature",))
    signature = (
        normalize_signature(raw_signature)
        if raw_signature
        else normalize_signature(f"{title} {summary}")
    )
    raw_ts = None
    for key in ("updated_at_utc", "updated_at", "timestamp"):
        if key in record and record[key] is not None:
            raw_ts = record[key]
            break
    updated_at_utc, epoch = _parse_utc_epoch(raw_ts)
    raw_meta = record.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return RecallEntry(
        entry_id=entry_id,
        kind=kind,
        title=title,
        summary=summary,
        failure_reason=failure_reason,
        signature=signature,
        updated_at_utc=updated_at_utc,
        epoch=epoch,
        metadata=metadata,
    )


def _compute_idf(token_sets: list[frozenset[str]]) -> dict[str, float]:
    doc_count = len(token_sets)
    if doc_count == 0:
        return {}
    df: Counter[str] = Counter()
    for tokens in token_sets:
        for tok in tokens:
            df[tok] += 1
    return {
        tok: math.log((doc_count + 1.0) / (freq + 1.0)) + 1.0
        for tok, freq in df.items()
    }


def _kinds_compatible(kind_a: str, kind_b: str) -> bool:
    if not kind_a or not kind_b:
        return True
    return kind_a == kind_b


def _canonical_sort_key(entry: RecallEntry) -> tuple[int, float, str]:
    # Highest epoch wins; None < any finite float; tie-break deterministically by entry_id.
    if entry.epoch is None or not math.isfinite(entry.epoch):
        return (1, 0.0, entry.entry_id)
    return (0, -entry.epoch, entry.entry_id)


def deduplicate_recall_records(
    records: Iterable[Mapping[str, Any] | RecallEntry],
    *,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> DeduplicatedRecallPayload:
    """Cluster semantically similar recall records and collapse duplicates."""
    entries: list[RecallEntry] = []
    for idx, record in enumerate(records):
        if isinstance(record, (RecallEntry, Mapping)):
            entries.append(_coerce_entry(record, idx))

    if not entries:
        return DeduplicatedRecallPayload(
            schema_version=RECALL_SCHEMA_VERSION,
            input_count=0,
            canonical_count=0,
            collapsed_duplicate_count=0,
            clusters=(),
            canonical_entries=(),
            preserved_failure_reasons=(),
            cluster_map={},
        )

    token_sets = [
        tokenize_recall_text(f"{entry.title} {entry.summary}")
        for entry in entries
    ]
    idf = _compute_idf(token_sets)

    n = len(entries)
    parent = list(range(n))
    max_sim_by_root: dict[int, float] = {i: 0.0 for i in range(n)}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int, sim: float) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            max_sim_by_root[ra] = max(max_sim_by_root[ra], sim)
            return
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        max_sim_by_root[ra] = max(max_sim_by_root[ra], max_sim_by_root[rb], sim)

    for i in range(n):
        entry_i = entries[i]
        tokens_i = token_sets[i]
        for j in range(i + 1, n):
            entry_j = entries[j]
            if not _kinds_compatible(entry_i.kind, entry_j.kind):
                continue
            exact_sig = (
                bool(entry_i.signature)
                and entry_i.signature == entry_j.signature
            )
            if exact_sig:
                union(i, j, 1.0)
                continue
            sim = token_similarity(tokens_i, token_sets[j], idf=idf)
            if sim >= similarity_threshold:
                union(i, j, sim)

    groups: dict[int, list[int]] = {}
    for idx in range(n):
        root = find(idx)
        groups.setdefault(root, []).append(idx)

    clusters: list[RecallCluster] = []
    canonical_entries: list[dict[str, Any]] = []
    cluster_map: dict[str, list[str]] = {}
    all_reasons: set[str] = set()

    for root in sorted(groups):
        member_entries = [entries[idx] for idx in groups[root]]
        canonical = min(member_entries, key=_canonical_sort_key)
        duplicate_ids = tuple(
            sorted(
                entry.entry_id
                for entry in member_entries
                if entry is not canonical
            )
        )
        preserved_reasons = tuple(
            sorted(
                {
                    entry.failure_reason
                    for entry in member_entries
                    if entry.failure_reason
                }
            )
        )
        all_reasons.update(preserved_reasons)
        max_sim = max_sim_by_root[root] if len(member_entries) > 1 else 0.0
        cluster = RecallCluster(
            cluster_id=f"cluster-{canonical.entry_id}",
            canonical=canonical,
            duplicate_ids=duplicate_ids,
            preserved_failure_reasons=preserved_reasons,
            member_count=len(member_entries),
            max_similarity=round(max_sim, 6),
        )
        clusters.append(cluster)

        canonical_dict = canonical.to_dict()
        canonical_dict["preserved_failure_reasons"] = list(preserved_reasons)
        canonical_dict["duplicate_ids"] = list(duplicate_ids)
        canonical_entries.append(canonical_dict)
        cluster_map[canonical.entry_id] = list(duplicate_ids)

    input_count = len(entries)
    canonical_count = len(clusters)
    return DeduplicatedRecallPayload(
        schema_version=RECALL_SCHEMA_VERSION,
        input_count=input_count,
        canonical_count=canonical_count,
        collapsed_duplicate_count=input_count - canonical_count,
        clusters=tuple(clusters),
        canonical_entries=tuple(canonical_entries),
        preserved_failure_reasons=tuple(sorted(all_reasons)),
        cluster_map=cluster_map,
    )


def _format_recall_record_text(record: Mapping[str, Any] | RecallEntry) -> str:
    if isinstance(record, RecallEntry):
        parts = [
            record.entry_id,
            record.title,
            record.summary,
            record.failure_reason,
        ]
    elif isinstance(record, Mapping):
        parts = [
            _first_nonempty_str(record, ("entry_id", "issue_id", "id")),
            _first_nonempty_str(record, ("title", "heading")),
            _first_nonempty_str(record, ("summary", "body", "content", "text", "snippet")),
            _first_nonempty_str(record, ("failure_reason", "failure_mode", "reason", "error")),
        ]
        dup_ids = record.get("duplicate_ids")
        if isinstance(dup_ids, Iterable) and not isinstance(dup_ids, (str, bytes)):
            parts.extend(str(item) for item in dup_ids if str(item).strip())
        preserved_reasons = record.get("preserved_failure_reasons")
        if isinstance(preserved_reasons, Iterable) and not isinstance(
            preserved_reasons, (str, bytes)
        ):
            parts.extend(str(item) for item in preserved_reasons if str(item).strip())
    else:
        return ""
    return "\n".join(part for part in parts if part)


def score_deduplicated_recall_fidelity(
    original_records: Iterable[Mapping[str, Any] | RecallEntry],
    deduplicated_payload: DeduplicatedRecallPayload,
    *,
    mandatory_anchors: Iterable[str] = (),
    source_id: str = "",
) -> CompressionFidelityReport:
    """Score verbatim fact preservation across recall deduplication."""
    original_text = "\n\n".join(
        text
        for record in original_records
        if (text := _format_recall_record_text(record))
    )
    compressed_text = "\n\n".join(
        text
        for entry in deduplicated_payload.canonical_entries
        if (text := _format_recall_record_text(entry))
    )
    return score_compression_fidelity(
        CompressionFidelityInput(
            original_text=original_text,
            compressed_text=compressed_text,
            mandatory_anchors=tuple(mandatory_anchors),
            source_id=source_id,
        )
    )
