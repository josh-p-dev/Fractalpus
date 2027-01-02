"""Vectorless BM25+Metadata hybrid living-memory index (EL-1 #8773).

Pure Python 3.10+ standard-library inverted index combining Okapi BM25+
scoring with metadata boosts (role, epic, glob overlap, exponential recency
decay), strict role scoping, exact issue-ID priority ranking, and atomic JSON
persistence via :func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import fnmatch
import heapq
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
    load_compiled_scar_guards,
    merge_compiled_guards_and_decisions_for_cone,
)
from fractalpus.memory_cells.memory_index_freshness_verifier import (
    IndexFreshnessReceipt,
    compute_record_sha384,
    verify_memory_index_freshness,
)
from fractalpus.memory_cells.prior_art_graveyard_recall import (
    DEFAULT_SIMILARITY_THRESHOLD,
    DeduplicatedRecallPayload,
    deduplicate_recall_records,
)

INDEX_SCHEMA_VERSION: str = "el1.living_memory_index.v1"
DEFAULT_K1: float = 1.5
DEFAULT_B: float = 0.75
DEFAULT_ROLE_BOOST: float = 2.0
DEFAULT_EPIC_BOOST: float = 1.5
DEFAULT_GLOB_BOOST: float = 1.0
DEFAULT_RECENCY_WEIGHT: float = 1.0
DEFAULT_HALF_LIFE_DAYS: float = 30.0
_SECONDS_PER_DAY: float = 86400.0
_WILDCARD_ROLES: frozenset[str] = frozenset({"*", "all", "any"})

_TOKEN_RE: re.Pattern[str] = re.compile(r"#?([a-z0-9][a-z0-9_-]*)")
_HASH_ISSUE_RE: re.Pattern[str] = re.compile(r"#(\d+)")
_NUM_ISSUE_RE: re.Pattern[str] = re.compile(r"\b(\d{2,})\b")
_GLOB_META_CHARS: frozenset[str] = frozenset({"*", "?", "["})


def _normalize_issue_id(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value).strip()
    if raw.startswith("#"):
        raw = raw[1:].strip()
    return raw.lower()


def _normalize_string_tuple(value: Any, *, slash: bool = False) -> tuple[str, ...]:
    if value is None:
        return ()
    items: list[str] = []
    seen: set[str] = set()
    if isinstance(value, str):
        raw_iter: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_iter = value
    else:
        return ()
    for item in raw_iter:
        if not isinstance(item, str):
            continue
        norm = item.strip().lower()
        if slash:
            norm = norm.replace("\\", "/")
        if norm and norm not in seen:
            seen.add(norm)
            items.append(norm)
    return tuple(items)


def _extract_roles(
    *,
    role_id: Any = None,
    roles: Any = None,
    data: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    sources: list[Any] = [role_id, roles]
    if data is not None:
        for key in ("role_id", "role", "roles"):
            sources.append(data.get(key))
    for src in sources:
        for token in _normalize_string_tuple(src):
            if token not in seen:
                seen.add(token)
                merged.append(token)
    return tuple(merged)


def _extract_globs(
    *,
    owned_globs: Any = None,
    globs: Any = None,
    data: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    sources: list[Any] = [owned_globs, globs]
    if data is not None:
        for key in ("owned_globs", "globs", "paths", "file_globs"):
            sources.append(data.get(key))
    for src in sources:
        for token in _normalize_string_tuple(src, slash=True):
            if token not in seen:
                seen.add(token)
                merged.append(token)
    return tuple(merged)


def _parse_timestamp_epoch(value: datetime | float | str | None) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            try:
                fval = float(text)
                return fval if math.isfinite(fval) else None
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokenizer preserving underscores, hyphens, and issue IDs."""
    if not text:
        return []
    return _TOKEN_RE.findall(text.lower())


def _extract_query_issue_ids(query_text: str, explicit_issue_id: str | int | None = None) -> set[str]:
    targets: set[str] = set()
    norm_explicit = _normalize_issue_id(explicit_issue_id)
    if norm_explicit:
        targets.add(norm_explicit)
    if query_text:
        for match in _HASH_ISSUE_RE.findall(query_text):
            targets.add(match.lower())
        for match in _NUM_ISSUE_RE.findall(query_text):
            targets.add(match.lower())
    return targets


def _glob_pair_matches(pattern_a: str, pattern_b: str) -> bool:
    if pattern_a == pattern_b:
        return True
    prefix_a = pattern_a.rstrip("*")
    prefix_b = pattern_b.rstrip("*")
    if prefix_a and pattern_b.startswith(prefix_a):
        return True
    if prefix_b and pattern_a.startswith(prefix_b):
        return True
    if any(ch in pattern_a for ch in _GLOB_META_CHARS) and fnmatch.fnmatchcase(pattern_b, pattern_a):
        return True
    return any(ch in pattern_b for ch in _GLOB_META_CHARS) and fnmatch.fnmatchcase(pattern_a, pattern_b)


def _count_glob_overlap(query_globs: tuple[str, ...], doc_globs: tuple[str, ...]) -> int:
    if not query_globs or not doc_globs:
        return 0
    matches = 0
    for dg in doc_globs:
        if any(_glob_pair_matches(qg, dg) for qg in query_globs):
            matches += 1
    return matches


@dataclass(frozen=True)
class LivingMemoryDocument:
    """Structured living-memory record stored inside :class:`LivingMemoryIndex`."""

    issue_id: str
    title: str
    body: str = ""
    roles: tuple[str, ...] = ()
    epic_id: str = ""
    owned_globs: tuple[str, ...] = ()
    updated_at_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "title": self.title,
            "body": self.body,
            "roles": list(self.roles),
            "epic_id": self.epic_id,
            "owned_globs": list(self.owned_globs),
            "updated_at_utc": self.updated_at_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LivingMemoryDocument:
        issue_id = _normalize_issue_id(data.get("issue_id") or data.get("id"))
        if not issue_id:
            raise ValueError("LivingMemoryDocument requires a non-empty issue_id")
        raw_meta = data.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            issue_id=issue_id,
            title=str(data.get("title") or data.get("heading") or "").strip(),
            body=str(data.get("body") or data.get("content") or data.get("text") or "").strip(),
            roles=_extract_roles(data=data),
            epic_id=_normalize_issue_id(data.get("epic_id") or data.get("epic")),
            owned_globs=_extract_globs(data=data),
            updated_at_utc=str(data.get("updated_at_utc") or data.get("updated_at") or "").strip(),
            metadata=meta,
        )


@dataclass(frozen=True)
class LivingMemoryHit:
    """Ranked result returned by :meth:`LivingMemoryIndex.query`."""

    issue_id: str
    title: str
    score: float
    bm25_score: float
    metadata_boost: float
    exact_issue_match: bool
    roles: tuple[str, ...]
    epic_id: str
    owned_globs: tuple[str, ...]
    updated_at_utc: str
    metadata: dict[str, Any]
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "title": self.title,
            "score": round(self.score, 6),
            "bm25_score": round(self.bm25_score, 6),
            "metadata_boost": round(self.metadata_boost, 6),
            "exact_issue_match": self.exact_issue_match,
            "roles": list(self.roles),
            "epic_id": self.epic_id,
            "owned_globs": list(self.owned_globs),
            "updated_at_utc": self.updated_at_utc,
            "metadata": dict(self.metadata),
            "snippet": self.snippet,
        }


class LivingMemoryIndex:
    """Fast vectorless BM25+Metadata hybrid inverted index for living-memory issues."""

    def __init__(
        self,
        *,
        k1: float = DEFAULT_K1,
        b: float = DEFAULT_B,
        role_boost: float = DEFAULT_ROLE_BOOST,
        epic_boost: float = DEFAULT_EPIC_BOOST,
        glob_boost: float = DEFAULT_GLOB_BOOST,
        recency_weight: float = DEFAULT_RECENCY_WEIGHT,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    ) -> None:
        self.k1 = max(0.0, float(k1))
        self.b = max(0.0, min(1.0, float(b)))
        self.role_boost = float(role_boost)
        self.epic_boost = float(epic_boost)
        self.glob_boost = float(glob_boost)
        self.recency_weight = float(recency_weight)
        self.half_life_days = max(1e-6, float(half_life_days))

        self._docs: list[LivingMemoryDocument | None] = []
        self._id_to_idx: dict[str, int] = {}
        self._doc_lens: list[int] = []
        self._doc_timestamps: list[float | None] = []
        self._doc_roles: list[frozenset[str]] = []
        self._doc_role_wild: list[bool] = []
        self._doc_epics: list[str] = []
        self._doc_globs: list[tuple[str, ...]] = []
        self._doc_terms: dict[int, tuple[str, ...]] = {}
        self._postings: dict[str, dict[int, int]] = {}
        self._active_count: int = 0
        self._total_doc_len: int = 0
        self._avgdl: float = 0.0

    def __len__(self) -> int:
        return self._active_count

    @property
    def avgdl(self) -> float:
        return self._avgdl

    def _update_avgdl(self) -> None:
        self._avgdl = (self._total_doc_len / self._active_count) if self._active_count > 0 else 0.0

    def clear(self) -> None:
        """Remove all indexed documents and reset postings."""
        self._docs.clear()
        self._id_to_idx.clear()
        self._doc_lens.clear()
        self._doc_timestamps.clear()
        self._doc_roles.clear()
        self._doc_role_wild.clear()
        self._doc_epics.clear()
        self._doc_globs.clear()
        self._doc_terms.clear()
        self._postings.clear()
        self._active_count = 0
        self._total_doc_len = 0
        self._avgdl = 0.0

    def remove_document(self, issue_id: str | int) -> bool:
        """Remove a document by ``issue_id`` from the index. Returns True if removed."""
        norm_id = _normalize_issue_id(issue_id)
        doc_idx = self._id_to_idx.pop(norm_id, None)
        if doc_idx is None:
            return False
        self._docs[doc_idx] = None
        dl = self._doc_lens[doc_idx]
        self._doc_lens[doc_idx] = 0
        self._doc_timestamps[doc_idx] = None
        self._doc_roles[doc_idx] = frozenset()
        self._doc_role_wild[doc_idx] = True
        self._doc_epics[doc_idx] = ""
        self._doc_globs[doc_idx] = ()
        terms = self._doc_terms.pop(doc_idx, ())
        for term in terms:
            posting = self._postings.get(term)
            if posting is not None:
                posting.pop(doc_idx, None)
                if not posting:
                    del self._postings[term]
        self._active_count = max(0, self._active_count - 1)
        self._total_doc_len = max(0, self._total_doc_len - dl)
        self._update_avgdl()
        return True

    def add_document(
        self,
        doc: LivingMemoryDocument | Mapping[str, Any],
    ) -> str:
        """Insert or replace a single living-memory document in the inverted index."""
        record = doc if isinstance(doc, LivingMemoryDocument) else LivingMemoryDocument.from_dict(doc)
        if record.issue_id in self._id_to_idx:
            self.remove_document(record.issue_id)

        doc_idx = len(self._docs)
        self._docs.append(record)
        self._id_to_idx[record.issue_id] = doc_idx

        tokens = tokenize(f"{record.issue_id} {record.title} {record.body}")
        dl = len(tokens)
        self._doc_lens.append(dl)
        self._doc_timestamps.append(_parse_timestamp_epoch(record.updated_at_utc))
        role_set = frozenset(record.roles)
        self._doc_roles.append(role_set)
        self._doc_role_wild.append(not role_set or bool(role_set & _WILDCARD_ROLES))
        self._doc_epics.append(record.epic_id)
        self._doc_globs.append(record.owned_globs)

        counts = Counter(tokens)
        self._doc_terms[doc_idx] = tuple(counts.keys())
        postings = self._postings
        for term, tf in counts.items():
            bucket = postings.get(term)
            if bucket is None:
                postings[term] = {doc_idx: tf}
            else:
                bucket[doc_idx] = tf

        self._active_count += 1
        self._total_doc_len += dl
        self._update_avgdl()
        return record.issue_id

    def add_documents(self, docs: Iterable[LivingMemoryDocument | Mapping[str, Any]]) -> int:
        """Batch-index multiple documents. Returns the number indexed."""
        count = 0
        for doc in docs:
            self.add_document(doc)
            count += 1
        return count

    def index_issue(
        self,
        issue_id: str | int,
        title: str,
        body: str = "",
        *,
        role_id: str | None = None,
        roles: Sequence[str] = (),
        epic_id: str | int = "",
        owned_globs: Sequence[str] = (),
        updated_at_utc: datetime | float | str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Convenience wrapper to index an issue record without constructing a dataclass."""
        norm_id = _normalize_issue_id(issue_id)
        if not norm_id:
            raise ValueError("issue_id must be non-empty")
        if isinstance(updated_at_utc, datetime):
            dt = (
                updated_at_utc
                if updated_at_utc.tzinfo is not None
                else updated_at_utc.replace(tzinfo=timezone.utc)
            )
            ts_str = dt.isoformat()
        elif updated_at_utc == "" or updated_at_utc is None:
            ts_str = ""
        else:
            ts_str = str(updated_at_utc).strip()
        doc = LivingMemoryDocument(
            issue_id=norm_id,
            title=str(title).strip(),
            body=str(body).strip(),
            roles=_extract_roles(role_id=role_id, roles=roles),
            epic_id=_normalize_issue_id(epic_id),
            owned_globs=_extract_globs(owned_globs=owned_globs),
            updated_at_utc=ts_str,
            metadata=dict(metadata) if metadata else {},
        )
        return self.add_document(doc)

    def _compute_recency_boost(self, doc_epoch: float | None, now_epoch: float | None) -> float:
        if doc_epoch is None or now_epoch is None or self.recency_weight == 0.0:
            return 0.0
        age_seconds = max(0.0, now_epoch - doc_epoch)
        age_days = age_seconds / _SECONDS_PER_DAY
        return self.recency_weight * math.pow(0.5, age_days / self.half_life_days)

    def query(
        self,
        query_text: str = "",
        *,
        top_k: int = 10,
        issue_id: str | int | None = None,
        role_id: str | None = None,
        strict_role: bool = False,
        epic_id: str | int | None = None,
        owned_globs: Sequence[str] = (),
        now_utc: datetime | float | str | None = None,
    ) -> list[LivingMemoryHit]:
        """Run a BM25+metadata hybrid query returning up to ``top_k`` ranked hits."""
        limit = max(0, int(top_k))
        if limit == 0 or self._active_count == 0:
            return []

        caller_role = (role_id or "").strip().lower()
        role_filter_active = bool(strict_role and caller_role and caller_role not in _WILDCARD_ROLES)
        role_boost_active = bool(caller_role and caller_role not in _WILDCARD_ROLES and self.role_boost != 0.0)
        caller_epic = _normalize_issue_id(epic_id)
        caller_globs = _normalize_string_tuple(owned_globs, slash=True)
        now_epoch = _parse_timestamp_epoch(now_utc)
        recency_weight = self.recency_weight
        if now_epoch is None and recency_weight != 0.0:
            now_epoch = datetime.now(timezone.utc).timestamp()

        exact_targets = _extract_query_issue_ids(query_text, explicit_issue_id=issue_id)
        q_tokens = set(tokenize(query_text))
        for target in exact_targets:
            q_tokens.add(target)

        n_docs = self._active_count
        avgdl = self._avgdl if self._avgdl > 0.0 else 1.0
        k1 = self.k1
        b = self.b
        one_minus_b = 1.0 - b
        b_over_avgdl = b / avgdl
        k1_plus_1 = k1 + 1.0
        doc_lens = self._doc_lens
        postings = self._postings

        bm25_scores: dict[int, float] = {}
        bm25_get = bm25_scores.get
        log = math.log
        for token in q_tokens:
            bucket = postings.get(token)
            if not bucket:
                continue
            df = len(bucket)
            idf = log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            idf_k1p1 = idf * k1_plus_1
            for doc_idx, tf in bucket.items():
                denom = tf + k1 * (one_minus_b + b_over_avgdl * doc_lens[doc_idx])
                bm25_scores[doc_idx] = bm25_get(doc_idx, 0.0) + (tf * idf_k1p1) / denom

        exact_doc_indices: set[int] = set()
        for target in exact_targets:
            idx = self._id_to_idx.get(target)
            if idx is not None:
                exact_doc_indices.add(idx)
                bm25_scores.setdefault(idx, 0.0)

        if not bm25_scores:
            return []

        doc_roles = self._doc_roles
        doc_role_wild = self._doc_role_wild
        doc_epics = self._doc_epics
        doc_globs = self._doc_globs
        doc_timestamps = self._doc_timestamps
        role_boost_val = self.role_boost
        epic_boost_val = self.epic_boost
        glob_boost_val = self.glob_boost
        recency_active = bool(recency_weight != 0.0 and now_epoch is not None)
        neg_inv_half_life_sec = -1.0 / (self.half_life_days * _SECONDS_PER_DAY)
        has_exact = bool(exact_doc_indices)

        scored_entries: list[tuple[int, float, float, int, int, float]] = []
        append_entry = scored_entries.append
        # Tuple: (exact_flag, total_score, bm25_score, neg_doc_idx, doc_idx, metadata_boost)
        for doc_idx, bm25 in bm25_scores.items():
            if role_filter_active and not doc_role_wild[doc_idx] and caller_role not in doc_roles[doc_idx]:
                continue
            meta_boost = 0.0
            if role_boost_active and caller_role in doc_roles[doc_idx]:
                meta_boost += role_boost_val
            if caller_epic and doc_epics[doc_idx] == caller_epic:
                meta_boost += epic_boost_val
            if caller_globs and doc_globs[doc_idx]:
                overlap = _count_glob_overlap(caller_globs, doc_globs[doc_idx])
                if overlap:
                    meta_boost += glob_boost_val * overlap
            if recency_active:
                doc_ts = doc_timestamps[doc_idx]
                if doc_ts is not None:
                    age_sec = now_epoch - doc_ts
                    if age_sec <= 0.0:
                        meta_boost += recency_weight
                    else:
                        meta_boost += recency_weight * (2.0 ** (age_sec * neg_inv_half_life_sec))
            exact_flag = 1 if (has_exact and doc_idx in exact_doc_indices) else 0
            append_entry((exact_flag, bm25 + meta_boost, bm25, -doc_idx, doc_idx, meta_boost))

        if not scored_entries:
            return []

        top_entries = heapq.nlargest(limit, scored_entries)
        hits: list[LivingMemoryHit] = []
        for exact_flag, total, bm25, _neg_idx, doc_idx, meta_boost in top_entries:
            doc = self._docs[doc_idx]
            if doc is None:
                continue
            snippet = doc.body[:200] if len(doc.body) > 200 else doc.body
            hits.append(
                LivingMemoryHit(
                    issue_id=doc.issue_id,
                    title=doc.title,
                    score=total,
                    bm25_score=bm25,
                    metadata_boost=meta_boost,
                    exact_issue_match=bool(exact_flag),
                    roles=doc.roles,
                    epic_id=doc.epic_id,
                    owned_globs=doc.owned_globs,
                    updated_at_utc=doc.updated_at_utc,
                    metadata=dict(doc.metadata),
                    snippet=snippet,
                )
            )
        return hits

    def search(
        self,
        query_text: str = "",
        *,
        top_k: int = 10,
        issue_id: str | int | None = None,
        role_id: str | None = None,
        strict_role: bool = False,
        epic_id: str | int | None = None,
        owned_globs: Sequence[str] = (),
        now_utc: datetime | float | str | None = None,
    ) -> list[LivingMemoryHit]:
        """Alias for :meth:`query`."""
        return self.query(
            query_text,
            top_k=top_k,
            issue_id=issue_id,
            role_id=role_id,
            strict_role=strict_role,
            epic_id=epic_id,
            owned_globs=owned_globs,
            now_utc=now_utc,
        )

    def query_deduplicated(
        self,
        query_text: str = "",
        *,
        top_k: int = 10,
        issue_id: str | int | None = None,
        role_id: str | None = None,
        strict_role: bool = False,
        epic_id: str | int | None = None,
        owned_globs: Sequence[str] = (),
        now_utc: datetime | float | str | None = None,
        similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ) -> DeduplicatedRecallPayload:
        """Query the index and deduplicate near-duplicate prior-art/graveyard hits."""
        hits = self.query(
            query_text,
            top_k=top_k,
            issue_id=issue_id,
            role_id=role_id,
            strict_role=strict_role,
            epic_id=epic_id,
            owned_globs=owned_globs,
            now_utc=now_utc,
        )
        records = [
            {
                "entry_id": hit.issue_id,
                "kind": str(hit.metadata.get("kind", "") or ""),
                "title": hit.title,
                "summary": hit.snippet,
                "failure_reason": str(
                    hit.metadata.get("failure_reason", "")
                    or hit.metadata.get("failure_mode", "")
                    or ""
                ),
                "signature": str(hit.metadata.get("signature", "") or ""),
                "updated_at_utc": hit.updated_at_utc,
                "metadata": dict(hit.metadata),
            }
            for hit in hits
        ]
        return deduplicate_recall_records(records, similarity_threshold=similarity_threshold)

    def record_digests(self) -> dict[str, str]:
        """Return a mapping of ``issue_id`` to canonical SHA-384 content digest."""
        return {
            doc.issue_id: compute_record_sha384(doc)
            for doc in self._docs
            if doc is not None
        }

    def merge_compiled_scar_guards(
        self,
        guards_path_or_root: Path | str | None = None,
        *,
        include_inactive: bool = False,
    ) -> dict[str, Any]:
        """Fail-open merge of compiled scar guards into the index with SHA-384 provenance."""
        guards = load_compiled_scar_guards(
            guards_path_or_root,
            include_inactive=include_inactive,
        )
        digests: dict[str, str] = {}
        loaded = 0
        for entry in guards:
            raw_id = (
                entry.get("guard_id")
                or entry.get("id")
                or entry.get("issue_id")
                or ""
            )
            guard_id = _normalize_issue_id(raw_id) or str(entry.get("sha384", ""))[:12]
            if not guard_id:
                continue
            doc_id = guard_id if guard_id.startswith("guard:") else f"guard:{guard_id}"
            title = str(
                entry.get("title")
                or entry.get("name")
                or entry.get("rule_id")
                or guard_id
            ).strip()
            body_parts: list[str] = []
            for key in ("summary", "message", "rule", "pattern", "antibody_advice", "do_instead"):
                val = entry.get(key)
                if isinstance(val, str) and val.strip():
                    body_parts.append(val.strip())
            body = " | ".join(body_parts)
            sha384 = str(entry.get("sha384") or compute_record_sha384(entry))
            prov = entry.get("provenance")
            trust_tier = (
                str(prov.get("trust_tier", ""))
                if isinstance(prov, Mapping)
                else str(entry.get("trust_tier", "receipt_verified"))
            )
            source_path = (
                str(prov.get("source_path", DEFAULT_COMPILED_SCAR_GUARDS_RELPATH))
                if isinstance(prov, Mapping)
                else DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
            )
            meta = dict(entry)
            meta.update({
                "kind": "compiled_scar_guard",
                "source_kind": "compiled_scar_guard",
                "guard_id": guard_id,
                "sha384": sha384,
                "provenance": {
                    "source": source_path,
                    "sha384": sha384,
                    "trust_tier": trust_tier,
                },
            })
            doc = LivingMemoryDocument(
                issue_id=doc_id,
                title=title,
                body=body,
                roles=_extract_roles(data=entry),
                epic_id=_normalize_issue_id(entry.get("epic_id") or entry.get("epic")),
                owned_globs=_extract_globs(data=entry),
                updated_at_utc=str(
                    entry.get("updated_at_utc") or entry.get("updated_utc") or ""
                ).strip(),
                metadata=meta,
            )
            self.add_document(doc)
            digests[doc_id] = sha384
            loaded += 1
        return {
            "loaded": loaded,
            "source": DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
            "sha384_digests": digests,
            "fail_open": True,
        }

    def merge_living_decisions(
        self,
        decisions: Iterable[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Merge fresh living decision records into the index with SHA-384 provenance."""
        digests: dict[str, str] = {}
        loaded = 0
        for raw in decisions:
            if not isinstance(raw, Mapping):
                continue
            entry = dict(raw)
            raw_id = (
                entry.get("issue_id")
                or entry.get("decision_id")
                or entry.get("id")
                or ""
            )
            decision_id = _normalize_issue_id(raw_id)
            if not decision_id:
                continue
            sha384 = compute_record_sha384(entry)
            title = str(entry.get("title") or entry.get("heading") or decision_id).strip()
            body = str(
                entry.get("body")
                or entry.get("summary")
                or entry.get("content")
                or entry.get("text")
                or ""
            ).strip()
            meta = dict(entry.get("metadata")) if isinstance(entry.get("metadata"), Mapping) else {}
            meta.update({
                "kind": "living_decision",
                "source_kind": "living_decision",
                "sha384": sha384,
                "provenance": {
                    "source": "living_decision",
                    "sha384": sha384,
                },
            })
            doc = LivingMemoryDocument(
                issue_id=decision_id,
                title=title,
                body=body,
                roles=_extract_roles(data=entry),
                epic_id=_normalize_issue_id(entry.get("epic_id") or entry.get("epic")),
                owned_globs=_extract_globs(data=entry),
                updated_at_utc=str(
                    entry.get("updated_at_utc") or entry.get("updated_at") or ""
                ).strip(),
                metadata=meta,
            )
            self.add_document(doc)
            digests[decision_id] = sha384
            loaded += 1
        return {
            "loaded": loaded,
            "sha384_digests": digests,
        }

    def recall_cone_with_guards(
        self,
        query_text: str = "",
        *,
        guards_path_or_root: Path | str | None = None,
        living_decisions: Sequence[Mapping[str, Any]] = (),
        top_k: int = 10,
        role_id: str | None = None,
        strict_role: bool = False,
        epic_id: str | int | None = None,
        owned_globs: Sequence[str] = (),
        now_utc: datetime | float | str | None = None,
    ) -> dict[str, Any]:
        """Merge compiled scar guards and living decisions with SHA-384 provenance and query."""
        raw_guards = load_compiled_scar_guards(guards_path_or_root)
        merged_entries = merge_compiled_guards_and_decisions_for_cone(
            raw_guards,
            living_decisions,
        )
        guard_entries = [e for e in merged_entries if e.get("source_kind") == "compiled_scar_guard"]
        decision_entries = [e for e in merged_entries if e.get("source_kind") != "compiled_scar_guard"]

        guard_receipt = self.merge_compiled_scar_guards(guards_path_or_root) if raw_guards else {
            "loaded": 0,
            "source": DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
            "sha384_digests": {},
            "fail_open": True,
        }
        decision_receipt = self.merge_living_decisions(decision_entries) if decision_entries else {
            "loaded": 0,
            "sha384_digests": {},
        }
        provenance_index: dict[str, str] = {}
        provenance_index.update(guard_receipt["sha384_digests"])
        provenance_index.update(decision_receipt["sha384_digests"])

        hits = self.query(
            query_text,
            top_k=top_k,
            role_id=role_id,
            strict_role=strict_role,
            epic_id=epic_id,
            owned_globs=owned_globs,
            now_utc=now_utc,
        )
        return {
            "hits": hits,
            "compiled_guards_loaded": len(guard_entries),
            "living_decisions_loaded": decision_receipt["loaded"],
            "provenance_index": provenance_index,
            "fail_open": bool(guard_receipt["fail_open"]),
        }

    def verify_freshness(
        self,
        live_records: Mapping[Any, Any] | Iterable[Any],
        *,
        checked_at: str | None = None,
    ) -> IndexFreshnessReceipt:
        """Verify indexed SHA-384 digests against ``live_records``."""
        return verify_memory_index_freshness(
            self.record_digests(),
            live_records,
            checked_at=checked_at,
        )

    def to_payload(self) -> dict[str, Any]:
        """Serialize index settings and active documents into a JSON-compatible dict."""
        return {
            "schema_version": INDEX_SCHEMA_VERSION,
            "k1": self.k1,
            "b": self.b,
            "role_boost": self.role_boost,
            "epic_boost": self.epic_boost,
            "glob_boost": self.glob_boost,
            "recency_weight": self.recency_weight,
            "half_life_days": self.half_life_days,
            "documents": [doc.to_dict() for doc in self._docs if doc is not None],
        }

    def save(self, path: Path | str) -> Path:
        """Atomically persist the index to ``path`` using ``atomic_write_json``."""
        target = Path(path)
        atomic_write_json(target, self.to_payload(), indent=2, sort_keys=True)
        return target

    @classmethod
    def load(cls, path: Path | str) -> LivingMemoryIndex:
        """Load an index from ``path`` and reconstruct its inverted postings."""
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, Mapping):
            raise TypeError(f"Invalid living-memory index payload in {target}")
        index = cls(
            k1=float(raw.get("k1", DEFAULT_K1)),
            b=float(raw.get("b", DEFAULT_B)),
            role_boost=float(raw.get("role_boost", DEFAULT_ROLE_BOOST)),
            epic_boost=float(raw.get("epic_boost", DEFAULT_EPIC_BOOST)),
            glob_boost=float(raw.get("glob_boost", DEFAULT_GLOB_BOOST)),
            recency_weight=float(raw.get("recency_weight", DEFAULT_RECENCY_WEIGHT)),
            half_life_days=float(raw.get("half_life_days", DEFAULT_HALF_LIFE_DAYS)),
        )
        raw_docs = raw.get("documents", ())
        if isinstance(raw_docs, list):
            for entry in raw_docs:
                if isinstance(entry, Mapping):
                    index.add_document(entry)
        return index


__all__ = [
    "DEFAULT_B",
    "DEFAULT_EPIC_BOOST",
    "DEFAULT_GLOB_BOOST",
    "DEFAULT_HALF_LIFE_DAYS",
    "DEFAULT_K1",
    "DEFAULT_RECENCY_WEIGHT",
    "DEFAULT_ROLE_BOOST",
    "INDEX_SCHEMA_VERSION",
    "LivingMemoryDocument",
    "LivingMemoryHit",
    "LivingMemoryIndex",
    "tokenize",
]
