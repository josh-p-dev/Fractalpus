"""Autonomous recurring-friction clustering for faculty formation.

Pure Python 3.10+ standard library implementation.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MIN_CLUSTER_EPISODES: int = 3

_SEPARATOR_RE = re.compile(r"[\s_\-:/\\.,;]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]+")

__all__ = [
    "DEFAULT_MIN_CLUSTER_EPISODES",
    "FrictionCluster",
    "FrictionEpisode",
    "cluster_friction_episodes",
    "normalize_signature",
]


def normalize_signature(signature: str) -> str:
    """Normalize a friction signature for deterministic clustering.

    Lowercases, strips surrounding whitespace, collapses separators
    (whitespace, underscores, hyphens, slashes, punctuation) into single
    spaces, and drops remaining non-alphanumeric characters.
    """
    lowered = signature.strip().lower()
    if not lowered:
        return ""
    collapsed = _SEPARATOR_RE.sub(" ", lowered)
    cleaned = _NON_ALNUM_RE.sub("", collapsed)
    return " ".join(cleaned.split())


@dataclass(frozen=True)
class FrictionEpisode:
    """Single observed friction episode eligible for clustering."""

    episode_id: str
    signature: str
    domain: str
    summary: str
    verified: bool
    wave_id: str = ""
    evidence_ref: str = ""
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "signature": self.signature,
            "domain": self.domain,
            "summary": self.summary,
            "verified": self.verified,
            "wave_id": self.wave_id,
            "evidence_ref": self.evidence_ref,
            "timestamp_utc": self.timestamp_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FrictionEpisode:
        raw_meta = payload.get("metadata")
        return cls(
            episode_id=str(payload["episode_id"]),
            signature=str(payload["signature"]),
            domain=str(payload["domain"]),
            summary=str(payload["summary"]),
            verified=bool(payload["verified"]),
            wave_id=str(payload.get("wave_id", "")),
            evidence_ref=str(payload.get("evidence_ref", "")),
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )


@dataclass(frozen=True)
class FrictionCluster:
    """Verified cluster of distinct recurring friction episodes."""

    cluster_id: str
    signature: str
    domain: str
    episode_ids: tuple[str, ...]
    wave_ids: tuple[str, ...]
    summary: str
    distinct_count: int
    is_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "signature": self.signature,
            "domain": self.domain,
            "episode_ids": list(self.episode_ids),
            "wave_ids": list(self.wave_ids),
            "summary": self.summary,
            "distinct_count": self.distinct_count,
            "is_verified": self.is_verified,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FrictionCluster:
        raw_ep_ids = payload.get("episode_ids", ())
        raw_wave_ids = payload.get("wave_ids", ())
        return cls(
            cluster_id=str(payload["cluster_id"]),
            signature=str(payload["signature"]),
            domain=str(payload["domain"]),
            episode_ids=tuple(str(item) for item in raw_ep_ids),
            wave_ids=tuple(str(item) for item in raw_wave_ids),
            summary=str(payload["summary"]),
            distinct_count=int(payload["distinct_count"]),
            is_verified=bool(payload["is_verified"]),
        )


def _make_cluster_id(norm_domain: str, norm_signature: str) -> str:
    digest = hashlib.sha256(f"{norm_domain}::{norm_signature}".encode()).hexdigest()[:12]
    return f"fc-{digest}"


def cluster_friction_episodes(
    episodes: Sequence[FrictionEpisode],
    *,
    min_episodes: int = DEFAULT_MIN_CLUSTER_EPISODES,
) -> list[FrictionCluster]:
    """Cluster distinct verified friction episodes by normalized domain + signature.

    - Deduplicates by ``episode_id`` so repeated submissions do not inflate counts.
    - Ignores unverified episodes (``verified=False``).
    - Normalizes signatures and domains so equivalent recurring patterns group together.
    - Returns only clusters with ``distinct_count >= min_episodes``, sorted
      deterministically by ``(-distinct_count, cluster_id)``.
    """
    threshold = max(1, int(min_episodes))
    seen_episode_ids: set[str] = set()
    buckets: dict[tuple[str, str], list[FrictionEpisode]] = {}

    for episode in episodes:
        ep_id = episode.episode_id.strip()
        if not ep_id or ep_id in seen_episode_ids:
            continue
        seen_episode_ids.add(ep_id)
        if not episode.verified:
            continue
        norm_domain = normalize_signature(episode.domain) or "general"
        norm_sig = normalize_signature(episode.signature)
        if not norm_sig:
            continue
        key = (norm_domain, norm_sig)
        buckets.setdefault(key, []).append(episode)

    clusters: list[FrictionCluster] = []
    for (norm_domain, norm_sig), group in buckets.items():
        if len(group) < threshold:
            continue
        episode_ids = tuple(sorted(ep.episode_id.strip() for ep in group))
        wave_ids = tuple(sorted({ep.wave_id.strip() for ep in group if ep.wave_id.strip()}))
        summary = group[0].summary.strip() or norm_sig
        clusters.append(
            FrictionCluster(
                cluster_id=_make_cluster_id(norm_domain, norm_sig),
                signature=norm_sig,
                domain=norm_domain,
                episode_ids=episode_ids,
                wave_ids=wave_ids,
                summary=summary,
                distinct_count=len(episode_ids),
                is_verified=True,
            )
        )

    clusters.sort(key=lambda c: (-c.distinct_count, c.cluster_id))
    return clusters
