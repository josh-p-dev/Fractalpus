"""Cross-Vocabulary Semantic Applicability Fan-Out Engine (#4068).

Indexes beliefs and rules across multiple repository surfaces (``hooks``,
``guards``, ``tablets``, ``cartridges``, ``skills``, ``pcp``, or custom
surface paths) and computes ranked cross-vocabulary applicability matches
using TF-IDF cosine similarity + concept/synonym equivalence expansion.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.consolidation.invariant_extractor import (
    CausalInvariant,
    extract_concepts,
    normalize_polarity,
)
from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph

SCHEMA_VERSION = "SemanticFanoutPlanV1"

DEFAULT_SURFACE_DIRS: dict[str, tuple[str, ...]] = {
    "hooks": ("hooks",),
    "guards": ("guards",),
    "tablets": ("tablets",),
    "cartridges": ("cartridges",),
    "skills": ("skills",),
    "pcp": ("pcp",),
}

_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {".md", ".txt", ".py", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".cfg"}
)

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")

# Cross-vocabulary semantic equivalence groups so paraphrases across distinct
# surface vocabularies (e.g., hooks vs tablets vs skills) map to shared concepts.
_EQUIVALENCE_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "concurrency_limits",
        frozenset(
            {
                "parallel", "parallelism", "concurrent", "concurrency", "simultaneous",
                "worker", "workers", "tab", "tabs", "fanout", "thread", "threads",
                "unlimited", "unbounded", "cap", "caps", "capped", "limit", "limits",
                "limited", "clamp", "clamped", "throttle", "throttled", "ceiling",
                "quota", "slot", "slots", "maximum", "max", "bounded",
            }
        ),
    ),
    (
        "polling_vs_push",
        frozenset(
            {
                "poll", "polling", "busy", "wait", "sleep", "loop", "watch", "push",
                "reactive", "wakeup", "event", "notify", "notification", "webhook",
                "callback", "timer", "interval",
            }
        ),
    ),
    (
        "secrets_hygiene",
        frozenset(
            {
                "secret", "secrets", "token", "tokens", "credential", "credentials",
                "password", "apikey", "key", "private", "hygiene", "redact", "leak",
                "plaintext", "commit",
            }
        ),
    ),
    (
        "git_branch_safety",
        frozenset(
            {
                "main", "branch", "push", "force", "direct", "merge", "rewrite",
                "history", "verify", "hook", "commit", "pull", "request",
            }
        ),
    ),
    (
        "cache_invalidation",
        frozenset(
            {
                "cache", "cached", "caching", "memoize", "memoized", "stale",
                "fresh", "invalidate", "invalidation", "evict", "eviction", "ttl",
                "expir", "expiry", "expire", "expired", "refresh", "recompute",
                "snapshot", "artifact", "store",
            }
        ),
    ),
    (
        "retry_backoff",
        frozenset(
            {
                "retry", "retries", "backoff", "jitter", "timeout", "transient",
                "fault", "failure", "resilience", "circuit", "breaker", "fallback",
                "rate", "limit", "429",
            }
        ),
    ),
    (
        "atomic_rollback",
        frozenset(
            {
                "atomic", "rollback", "revert", "restore", "transaction", "transactional",
                "snapshot", "integrity", "sha256", "digest", "checksum", "partial",
                "corrupt", "corruption", "undo",
            }
        ),
    ),
)


def _load_extra_concept_clusters() -> tuple[tuple[str, frozenset[str]], ...]:
    """Bridge concept clusters from ``contradiction_detector`` when available."""
    try:
        from fractalpus.consolidation import contradiction_detector

        clusters = getattr(contradiction_detector, "_CONCEPT_CLUSTERS", ())
        if isinstance(clusters, Sequence):
            return tuple((str(name), frozenset(terms)) for name, terms in clusters)
    except (ImportError, AttributeError, TypeError, ValueError):
        return ()


def _build_synonym_index() -> dict[str, set[str]]:
    index: dict[str, set[str]] = {}
    for group_name, terms in (*_EQUIVALENCE_GROUPS, *_load_extra_concept_clusters()):
        canonical = f"concept:{group_name}"
        for term in terms:
            norm = term.lower().strip("_-")
            index.setdefault(norm, set()).add(canonical)
            if len(norm) > 3 and norm.endswith("s") and not norm.endswith("ss"):
                index.setdefault(norm[:-1], set()).add(canonical)
    return index


_SYNONYM_INDEX: dict[str, set[str]] = _build_synonym_index()


def expand_concepts(concepts: Sequence[str], raw_text: str = "") -> frozenset[str]:
    """Expand extracted concepts with canonical equivalence-group tags."""
    expanded: set[str] = set()
    for term in concepts:
        clean = term.lower().strip()
        if not clean:
            continue
        expanded.add(clean)
        expanded.update(_SYNONYM_INDEX.get(clean, ()))
    for tok in _TOKEN_RE.findall(raw_text.lower()):
        expanded.update(_SYNONYM_INDEX.get(tok, ()))
        if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
            expanded.update(_SYNONYM_INDEX.get(tok[:-1], ()))
    return frozenset(expanded)


@dataclass(frozen=True)
class SurfaceEntry:
    """Single indexed belief/rule line from a repository surface."""

    entry_id: str
    surface_type: str
    file_path: str
    line_number: int
    excerpt: str
    concepts: tuple[str, ...]
    expanded_concepts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "surface_type": self.surface_type,
            "file_path": self.file_path,
            "line_number": self.line_number,
            "excerpt": self.excerpt,
            "concepts": list(self.concepts),
            "expanded_concepts": list(self.expanded_concepts),
        }


@dataclass(frozen=True)
class FanoutMatch:
    """Ranked semantic applicability match for a causal invariant."""

    entry: SurfaceEntry
    lexical_score: float
    concept_score: float
    combined_score: float
    shared_concepts: tuple[str, ...]
    suggested_action: str
    contradiction_hint: str = "aligned_or_refinement"

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry.to_dict(),
            "lexical_score": round(self.lexical_score, 4),
            "concept_score": round(self.concept_score, 4),
            "combined_score": round(self.combined_score, 4),
            "shared_concepts": list(self.shared_concepts),
            "suggested_action": self.suggested_action,
            "contradiction_hint": self.contradiction_hint,
        }


@dataclass(frozen=True)
class FanoutPlan:
    """Complete multi-surface fan-out applicability plan."""

    invariant: CausalInvariant
    matches: tuple[FanoutMatch, ...]
    indexed_surfaces: tuple[str, ...]
    total_entries_scanned: int
    threshold: float
    plan_hash: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "invariant": self.invariant.to_dict(),
            "matches": [m.to_dict() for m in self.matches],
            "indexed_surfaces": list(self.indexed_surfaces),
            "total_entries_scanned": self.total_entries_scanned,
            "threshold": self.threshold,
            "plan_hash": self.plan_hash,
        }


class MultiSurfaceBeliefIndexer:
    """Indexes belief/rule lines across configured multi-surface directories."""

    def __init__(
        self,
        root: str | Path,
        surface_map: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self._root = Path(root)
        self._surface_map: dict[str, tuple[str, ...]] = {
            k: tuple(v)
            for k, v in (surface_map if surface_map is not None else DEFAULT_SURFACE_DIRS).items()
        }

    def index(self) -> list[SurfaceEntry]:
        entries: list[SurfaceEntry] = []
        for surface_type in sorted(self._surface_map):
            for rel_path in self._surface_map[surface_type]:
                target = self._root / rel_path
                if not target.exists():
                    continue
                if target.is_file():
                    entries.extend(self._index_file(surface_type, target))
                elif target.is_dir():
                    for path in sorted(target.rglob("*")):
                        if path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES:
                            entries.extend(self._index_file(surface_type, path))
        return entries

    def _index_file(self, surface_type: str, path: Path) -> list[SurfaceEntry]:
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []

        results: list[SurfaceEntry] = []
        rel_str = path.relative_to(self._root).as_posix()
        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            stripped = raw_line.strip()
            if len(stripped) < 12 or stripped.startswith(("```", "---", "===", "{", "}", "[", "]")):
                continue
            concepts = extract_concepts(stripped)
            if not concepts:
                continue
            expanded = tuple(sorted(expand_concepts(concepts, stripped)))
            entry_id = hashlib.sha256(f"{surface_type}:{rel_str}:{line_no}:{stripped}".encode()).hexdigest()[:16]
            results.append(
                SurfaceEntry(
                    entry_id=entry_id,
                    surface_type=surface_type,
                    file_path=str(path),
                    line_number=line_no,
                    excerpt=stripped,
                    concepts=concepts,
                    expanded_concepts=expanded,
                )
            )
        return results


def _tfidf_cosine(query_terms: Sequence[str], doc_terms: Sequence[str], idf: Mapping[str, float]) -> float:
    if not query_terms or not doc_terms:
        return 0.0
    q_counts = Counter(query_terms)
    d_counts = Counter(doc_terms)
    q_vec = {t: (c / len(query_terms)) * idf.get(t, 1.0) for t, c in q_counts.items()}
    d_vec = {t: (c / len(doc_terms)) * idf.get(t, 1.0) for t, c in d_counts.items()}

    dot = sum(q_vec[t] * d_vec[t] for t in q_vec.keys() & d_vec.keys())
    if dot <= 0.0:
        return 0.0
    q_norm = math.sqrt(sum(v * v for v in q_vec.values()))
    d_norm = math.sqrt(sum(v * v for v in d_vec.values()))
    if q_norm == 0.0 or d_norm == 0.0:
        return 0.0
    return dot / (q_norm * d_norm)


def _suggest_action(invariant: CausalInvariant, entry: SurfaceEntry) -> tuple[str, str]:
    entry_polarity = normalize_polarity(None, entry.excerpt)
    opposing = {
        ("forbid", "allow"),
        ("allow", "forbid"),
        ("forbid", "require"),
        ("require", "forbid"),
        ("avoid", "require"),
        ("require", "avoid"),
    }
    if (invariant.polarity, entry_polarity) in opposing:
        return "replace_contradicting_rule", "polarity_conflict"
    return "propagate_refinement", "aligned_or_refinement"


class SemanticFanoutEngine:
    """Computes ranked cross-vocabulary applicability fan-out plans."""

    def __init__(
        self,
        entries: Sequence[SurfaceEntry],
        *,
        supersession_graph: BeliefSupersessionGraph | None = None,
    ) -> None:
        self._entries = list(entries)
        self._supersession_graph = supersession_graph
        self._idf = self._compute_idf(self._entries)

    @staticmethod
    def _compute_idf(entries: Sequence[SurfaceEntry]) -> dict[str, float]:
        doc_count = max(len(entries), 1)
        df: Counter[str] = Counter()
        for entry in entries:
            for term in set(entry.expanded_concepts):
                df[term] += 1
        return {term: math.log((doc_count + 1.0) / (freq + 1.0)) + 1.0 for term, freq in df.items()}

    def plan_fanout(
        self,
        invariant: CausalInvariant,
        *,
        threshold: float = 0.25,
        lexical_weight: float = 0.45,
        concept_weight: float = 0.55,
    ) -> FanoutPlan:
        query_expanded = expand_concepts(invariant.concepts, invariant.statement)
        query_terms = sorted(query_expanded)
        matches: list[FanoutMatch] = []

        for entry in self._entries:
            if self._supersession_graph is not None:
                resolved = self._supersession_graph.resolve_active_belief(entry.entry_id)
                if resolved != entry.entry_id:
                    continue

            entry_expanded = set(entry.expanded_concepts)
            shared = sorted(query_expanded & entry_expanded)
            if not shared:
                continue

            lexical_score = _tfidf_cosine(query_terms, entry.expanded_concepts, self._idf)
            shared_groups = [c for c in shared if c.startswith("concept:")]
            union_size = len(query_expanded | entry_expanded)
            jaccard = len(shared) / union_size if union_size else 0.0
            concept_score = min(1.0, jaccard + (0.45 if shared_groups else 0.0))
            combined = (lexical_weight * lexical_score) + (concept_weight * concept_score)

            if combined >= threshold:
                action, hint = _suggest_action(invariant, entry)
                matches.append(
                    FanoutMatch(
                        entry=entry,
                        lexical_score=lexical_score,
                        concept_score=concept_score,
                        combined_score=combined,
                        shared_concepts=tuple(shared),
                        suggested_action=action,
                        contradiction_hint=hint,
                    )
                )

        matches.sort(
            key=lambda m: (-m.combined_score, m.entry.surface_type, m.entry.file_path, m.entry.line_number)
        )
        indexed_surfaces = tuple(sorted({e.surface_type for e in self._entries}))
        plan_seed = {
            "claim_id": invariant.claim_id,
            "matches": [(m.entry.entry_id, round(m.combined_score, 4)) for m in matches],
            "threshold": threshold,
        }
        plan_hash = hashlib.sha256(
            json.dumps(plan_seed, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        return FanoutPlan(
            invariant=invariant,
            matches=tuple(matches),
            indexed_surfaces=indexed_surfaces,
            total_entries_scanned=len(self._entries),
            threshold=threshold,
            plan_hash=plan_hash,
        )
