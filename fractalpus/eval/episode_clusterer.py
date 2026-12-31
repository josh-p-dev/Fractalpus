"""Semantic failure-episode clusterer using pure Python 3.10+ stdlib.

Computes TF-IDF token unigram, token bigram, character n-gram (3/4-gram), and
structural fault-signature vectors, then runs deterministic agglomerative
clustering with cosine similarity merges. Surface ``family_label`` strings are
deliberately excluded from similarity vectors so paraphrased failure episodes
with zero overlapping surface family names still cluster cleanly.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset(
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
        "has",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "was",
        "were",
        "when",
        "while",
        "with",
    }
)
_SUFFIXES = ("ingly", "edly", "tion", "sion", "ment", "ness", "ing", "ied", "ies", "ed", "es", "s")


@dataclass(frozen=True)
class FailureEpisode:
    """Single failure episode with free-text description and structural fault signature."""

    episode_id: str
    description: str
    error_class: str = ""
    phase: str = ""
    symptom_tags: tuple[str, ...] = ()
    invariant_category: str = ""
    family_label: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FailureEpisode:
        tags_raw = data.get("symptom_tags", ())
        tags = tuple(str(t).strip() for t in tags_raw if str(t).strip()) if isinstance(tags_raw, (list, tuple)) else ()
        meta_raw = data.get("metadata", {})
        meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
        return cls(
            episode_id=str(data.get("episode_id", "")).strip(),
            description=str(data.get("description", "")).strip(),
            error_class=str(data.get("error_class", "")).strip(),
            phase=str(data.get("phase", "")).strip(),
            symptom_tags=tags,
            invariant_category=str(data.get("invariant_category", "")).strip(),
            family_label=str(data.get("family_label", "")).strip(),
            metadata=meta,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "description": self.description,
            "error_class": self.error_class,
            "phase": self.phase,
            "symptom_tags": list(self.symptom_tags),
            "invariant_category": self.invariant_category,
            "family_label": self.family_label,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EpisodeCluster:
    """Deterministic cluster of semantically related failure episodes."""

    cluster_id: str
    episode_ids: tuple[str, ...]
    centroid_terms: tuple[str, ...]
    dominant_error_class: str
    dominant_phase: str
    dominant_invariant: str
    cohesion_score: float
    episodes: tuple[FailureEpisode, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "episode_ids": list(self.episode_ids),
            "centroid_terms": list(self.centroid_terms),
            "dominant_error_class": self.dominant_error_class,
            "dominant_phase": self.dominant_phase,
            "dominant_invariant": self.dominant_invariant,
            "cohesion_score": round(self.cohesion_score, 6),
            "episode_count": len(self.episodes),
        }


@dataclass(frozen=True)
class ClusteringResult:
    """Result of deterministic agglomerative semantic episode clustering."""

    clusters: tuple[EpisodeCluster, ...]
    similarity_threshold: float
    episode_count: int
    cluster_count: int
    merge_history: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "similarity_threshold": round(self.similarity_threshold, 6),
            "episode_count": self.episode_count,
            "cluster_count": self.cluster_count,
            "clusters": [c.to_dict() for c in self.clusters],
            "merge_history": list(self.merge_history),
        }


def _stem_token(token: str) -> str:
    if len(token) <= 4:
        return token
    for suffix in _SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def _extract_raw_features(episode: FailureEpisode) -> dict[str, float]:
    """Extract token unigrams, bigrams, char 3/4-grams, and structural fault signatures."""
    features: dict[str, float] = {}
    normalized = " ".join(_TOKEN_RE.findall(episode.description.lower()))
    raw_tokens = [t for t in normalized.split() if t and t not in _STOP_WORDS]
    stems = [_stem_token(t) for t in raw_tokens]

    for stem in stems:
        key = f"tok:{stem}"
        features[key] = features.get(key, 0.0) + 1.5

    for idx in range(len(stems) - 1):
        key = f"bi:{stems[idx]}_{stems[idx + 1]}"
        features[key] = features.get(key, 0.0) + 1.25

    compact = f" {normalized} "
    for n in (3, 4):
        if len(compact) >= n:
            for idx in range(len(compact) - n + 1):
                gram = compact[idx : idx + n]
                if gram.strip():
                    key = f"c{n}:{gram}"
                    features[key] = features.get(key, 0.0) + 0.35

    if episode.error_class:
        err_key = f"struct:err:{episode.error_class.lower().strip()}"
        features[err_key] = features.get(err_key, 0.0) + 3.0

    if episode.phase:
        phase_key = f"struct:phase:{episode.phase.lower().strip()}"
        features[phase_key] = features.get(phase_key, 0.0) + 2.5

    if episode.invariant_category:
        inv_key = f"struct:inv:{episode.invariant_category.lower().strip()}"
        features[inv_key] = features.get(inv_key, 0.0) + 3.0

    for tag in episode.symptom_tags:
        cleaned = tag.lower().strip()
        if cleaned:
            tag_key = f"struct:sym:{cleaned}"
            features[tag_key] = features.get(tag_key, 0.0) + 2.5

    return features


def _require_finite_float(value: Any, *, name: str) -> float:
    """Validate that *value* is a finite real number (rejects bool, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _l2_normalize(vec: Mapping[str, float]) -> dict[str, float]:
    norm_sq = 0.0
    for key, val in vec.items():
        fval = _require_finite_float(val, name=f"feature[{key!r}]")
        norm_sq += fval * fval
    if not math.isfinite(norm_sq):
        raise ValueError("feature vector L2 norm overflowed to non-finite value")
    if norm_sq <= 0.0:
        return {}
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return {k: float(v) * inv_norm for k, v in vec.items()}


def _build_tfidf_vectors(episodes: Sequence[FailureEpisode]) -> list[dict[str, float]]:
    raw_list = [_extract_raw_features(ep) for ep in episodes]
    doc_count = len(raw_list)
    if doc_count == 0:
        return []

    df: dict[str, int] = {}
    for raw in raw_list:
        for term in raw:
            df[term] = df.get(term, 0) + 1

    vectors: list[dict[str, float]] = []
    for raw in raw_list:
        weighted: dict[str, float] = {}
        for term, tf in raw.items():
            idf = math.log((doc_count + 1.0) / (df[term] + 1.0)) + 1.0
            weighted[term] = tf * idf
        vectors.append(_l2_normalize(weighted))
    return vectors


def _cosine(vec_a: Mapping[str, float], vec_b: Mapping[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    dot = 0.0
    for key, val in vec_a.items():
        fval = _require_finite_float(val, name=f"vec_a[{key!r}]")
        other = vec_b.get(key)
        if other is not None:
            fother = _require_finite_float(other, name=f"vec_b[{key!r}]")
            dot += fval * fother
    if not math.isfinite(dot):
        raise ValueError("cosine similarity overflowed to non-finite value")
    return max(0.0, min(1.0, dot))


def cluster_similarity(
    left: FailureEpisode | Mapping[str, float],
    right: FailureEpisode | Mapping[str, float],
) -> float:
    """Compute cosine similarity between two failure episodes or TF-IDF feature vectors."""
    if isinstance(left, FailureEpisode) and isinstance(right, FailureEpisode):
        vecs = _build_tfidf_vectors([left, right])
        return _cosine(vecs[0], vecs[1])
    if isinstance(left, FailureEpisode):
        left_vec = _l2_normalize(_extract_raw_features(left))
    else:
        left_vec = _l2_normalize(left)
    if isinstance(right, FailureEpisode):
        right_vec = _l2_normalize(_extract_raw_features(right))
    else:
        right_vec = _l2_normalize(right)
    return _cosine(left_vec, right_vec)


def _dominant_value(values: Sequence[str]) -> str:
    counts: dict[str, int] = {}
    for val in values:
        cleaned = val.strip()
        if cleaned:
            counts[cleaned] = counts.get(cleaned, 0) + 1
    if not counts:
        return "unknown"
    return min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _centroid_terms(vectors: Sequence[Mapping[str, float]], top_k: int = 8) -> tuple[str, ...]:
    accum: dict[str, float] = {}
    for vec in vectors:
        for term, weight in vec.items():
            if term.startswith(("tok:", "struct:")):
                accum[term] = accum.get(term, 0.0) + weight
    ranked = sorted(accum.items(), key=lambda kv: (-kv[1], kv[0]))
    return tuple(term for term, _ in ranked[:top_k])


def _average_linkage(
    indices_a: Sequence[int],
    indices_b: Sequence[int],
    sim_matrix: Sequence[Sequence[float]],
) -> float:
    total = 0.0
    count = 0
    for i in indices_a:
        row = sim_matrix[i]
        for j in indices_b:
            total += row[j]
            count += 1
    return total / count if count else 0.0


def _cluster_cohesion(indices: Sequence[int], sim_matrix: Sequence[Sequence[float]]) -> float:
    if len(indices) <= 1:
        return 1.0
    total = 0.0
    pairs = 0
    for pos, i in enumerate(indices):
        for j in indices[pos + 1 :]:
            total += sim_matrix[i][j]
            pairs += 1
    return total / pairs if pairs else 1.0


def cluster_episodes(
    episodes: Sequence[FailureEpisode],
    *,
    similarity_threshold: float = 0.22,
) -> ClusteringResult:
    """Cluster failure episodes via deterministic average-linkage agglomerative clustering."""
    threshold = _require_finite_float(similarity_threshold, name="similarity_threshold")
    if not (0.0 <= threshold <= 1.0):
        raise ValueError(f"similarity_threshold must be in [0.0, 1.0], got {threshold!r}")
    for idx, ep in enumerate(episodes):
        if not isinstance(ep, FailureEpisode):
            raise TypeError(f"episodes[{idx}] must be FailureEpisode, got {type(ep).__name__}")
    ordered = sorted(episodes, key=lambda ep: ep.episode_id)
    count = len(ordered)
    if count == 0:
        return ClusteringResult(
            clusters=(),
            similarity_threshold=threshold,
            episode_count=0,
            cluster_count=0,
            merge_history=(),
        )

    vectors = _build_tfidf_vectors(ordered)
    sim_matrix: list[list[float]] = [[0.0] * count for _ in range(count)]
    for i in range(count):
        sim_matrix[i][i] = 1.0
        for j in range(i + 1, count):
            score = _cosine(vectors[i], vectors[j])
            sim_matrix[i][j] = score
            sim_matrix[j][i] = score

    active: list[list[int]] = [[i] for i in range(count)]
    merge_history: list[dict[str, Any]] = []

    while len(active) > 1:
        best_sim = -1.0
        best_pair: tuple[int, int] | None = None
        for a_idx in range(len(active)):
            for b_idx in range(a_idx + 1, len(active)):
                sim = _average_linkage(active[a_idx], active[b_idx], sim_matrix)
                if sim > best_sim + 1e-12:
                    best_sim = sim
                    best_pair = (a_idx, b_idx)

        if best_pair is None or best_sim < threshold:
            break

        i_a, i_b = best_pair
        merged = sorted(active[i_a] + active[i_b])
        merge_history.append(
            {
                "left_ids": [ordered[k].episode_id for k in active[i_a]],
                "right_ids": [ordered[k].episode_id for k in active[i_b]],
                "similarity": round(best_sim, 6),
            }
        )
        active[i_a] = merged
        del active[i_b]

    active.sort(key=lambda idxs: tuple(ordered[k].episode_id for k in idxs))
    clusters: list[EpisodeCluster] = []
    for cluster_num, idxs in enumerate(active, start=1):
        ep_tuple = tuple(ordered[k] for k in idxs)
        vec_tuple = [vectors[k] for k in idxs]
        clusters.append(
            EpisodeCluster(
                cluster_id=f"cluster-{cluster_num:03d}",
                episode_ids=tuple(ep.episode_id for ep in ep_tuple),
                centroid_terms=_centroid_terms(vec_tuple),
                dominant_error_class=_dominant_value([ep.error_class for ep in ep_tuple]),
                dominant_phase=_dominant_value([ep.phase for ep in ep_tuple]),
                dominant_invariant=_dominant_value([ep.invariant_category for ep in ep_tuple]),
                cohesion_score=_cluster_cohesion(idxs, sim_matrix),
                episodes=ep_tuple,
            )
        )

    return ClusteringResult(
        clusters=tuple(clusters),
        similarity_threshold=threshold,
        episode_count=count,
        cluster_count=len(clusters),
        merge_history=tuple(merge_history),
    )
