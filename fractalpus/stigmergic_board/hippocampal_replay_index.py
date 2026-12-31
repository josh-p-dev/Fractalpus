"""Hippocampal Sleep-Replay Stigmergic Index (Frontier F11).

Pure Python 3.10+ stdlib module implementing:
- TD + cross-entropy prediction-error surprise scoring (boosting unexpected failures).
- Temporal half-life priority decay with deterministic tie-breaking.
- Fail-closed privacy airlock delegating to ``fractalpus.stigmergic_board.privacy``
  plus recursive machine-local path rejection across metadata dicts/sequences.
- Deterministic motif deduplication and SHA-256 provenance hashing.
- Live integration with ``StigmergicBoard`` and ``MemoRAGClueIndex``.
- Atomic save/load with schema validation and privacy re-validation on load.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from fractalpus.stigmergic_board.privacy import (
    DRIVE_LOCAL_PATH_RE,
    POSIX_HOME_PATH_RE,
    PrivacyViolationError,
    WINDOWS_USER_PATH_RE,
    validate_no_secrets,
)

__all__ = [
    "ConsolidatedMotifV1",
    "HippocampalReplayIndex",
    "PrivacyAirlockError",
    "ReplayEpisode",
    "SCHEMA_VERSION_MOTIF",
    "SCHEMA_VERSION_REPLAY",
    "compute_priority",
    "compute_surprise",
    "validate_episode_privacy",
]

SCHEMA_VERSION_MOTIF = "ConsolidatedMotifV1"
SCHEMA_VERSION_REPLAY = "HippocampalReplayResultV1"

_FAILURE_OUTCOMES: frozenset[str] = frozenset(
    {"failure", "error", "incident", "regression", "violation", "retracted"}
)
_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", WINDOWS_USER_PATH_RE),
    ("posix_home_path", POSIX_HOME_PATH_RE),
    ("drive_local_path", DRIVE_LOCAL_PATH_RE),
)
_NORM_KEY_RE = re.compile(r"[^a-z0-9_./:-]+")
_EPS = 1e-6


class PrivacyAirlockError(ValueError):
    """Raised fail-closed when an episode contains secrets or machine-local paths."""


def _sha256_hex(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _normalize_motif_key(key: str) -> str:
    cleaned = str(key).strip().lower().replace("\\", "/")
    cleaned = _NORM_KEY_RE.sub("_", cleaned).strip("_")
    return cleaned or "unknown_motif"


def _collect_strings(value: Any, out: list[str]) -> None:
    if value is None:
        return
    if isinstance(value, str):
        if value:
            out.append(value)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _collect_strings(k, out)
            _collect_strings(v, out)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect_strings(item, out)
        return
    out.append(str(value))


@dataclass(frozen=True)
class ReplayEpisode:
    """A single episodic observation eligible for hippocampal sleep replay."""

    episode_id: str
    motif_key: str
    summary: str
    outcome: str = "routine"
    expected_prob: float = 0.5
    observed_outcome: float = 0.5
    surprise_override: float | None = None
    timestamp_epoch: float = 0.0
    wave_id: str = "wave-0"
    source: str = "stigmergic_board"
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": str(self.episode_id),
            "motif_key": str(self.motif_key),
            "summary": str(self.summary),
            "outcome": str(self.outcome),
            "expected_prob": float(self.expected_prob),
            "observed_outcome": float(self.observed_outcome),
            "surprise_override": (
                None if self.surprise_override is None else float(self.surprise_override)
            ),
            "timestamp_epoch": float(self.timestamp_epoch),
            "wave_id": str(self.wave_id),
            "source": str(self.source),
            "tags": [str(t) for t in self.tags],
            "metadata": dict(self.metadata) if isinstance(self.metadata, Mapping) else {},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReplayEpisode:
        raw_tags = data.get("tags", ())
        tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, str) else ()
        raw_meta = data.get("metadata", {})
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        raw_override = data.get("surprise_override")
        return cls(
            episode_id=str(data["episode_id"]),
            motif_key=str(data["motif_key"]),
            summary=str(data["summary"]),
            outcome=str(data.get("outcome", "routine")),
            expected_prob=_validate_finite(data.get("expected_prob", 0.5), "expected_prob"),
            observed_outcome=_validate_finite(data.get("observed_outcome", 0.5), "observed_outcome"),
            surprise_override=(
                None if raw_override is None else _validate_finite(raw_override, "surprise_override")
            ),
            timestamp_epoch=_validate_finite(data.get("timestamp_epoch", 0.0), "timestamp_epoch"),
            wave_id=str(data.get("wave_id", "wave-0")),
            source=str(data.get("source", "stigmergic_board")),
            tags=tags,
            metadata=meta,
        )


@dataclass(frozen=True)
class ConsolidatedMotifV1:
    """Deterministic distilled motif produced by hippocampal sleep replay."""

    schema_version: str = SCHEMA_VERSION_MOTIF
    motif_id: str = ""
    motif_key: str = ""
    signature: str = ""
    support_count: int = 0
    mean_surprise: float = 0.0
    max_priority: float = 0.0
    wave_ids: tuple[str, ...] = ()
    episode_ids: tuple[str, ...] = ()
    provenance_hash: str = ""
    consolidated_at_epoch: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "motif_id": str(self.motif_id),
            "motif_key": str(self.motif_key),
            "signature": str(self.signature),
            "support_count": int(self.support_count),
            "mean_surprise": float(self.mean_surprise),
            "max_priority": float(self.max_priority),
            "wave_ids": [str(w) for w in self.wave_ids],
            "episode_ids": [str(e) for e in self.episode_ids],
            "provenance_hash": str(self.provenance_hash),
            "consolidated_at_epoch": float(self.consolidated_at_epoch),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConsolidatedMotifV1:
        schema_version = str(data.get("schema_version", SCHEMA_VERSION_MOTIF))
        if schema_version != SCHEMA_VERSION_MOTIF:
            raise ValueError(
                f"Expected schema_version {SCHEMA_VERSION_MOTIF!r}, got {schema_version!r}"
            )
        raw_waves = data.get("wave_ids", ())
        raw_eps = data.get("episode_ids", ())
        raw_support_count = data.get("support_count", 0)
        if isinstance(raw_support_count, bool) or not isinstance(raw_support_count, int):
            raise ValueError(f"support_count must be an integer, got {raw_support_count!r}")
        if raw_support_count < 0:
            raise ValueError(f"support_count must be >= 0, got {raw_support_count!r}")
        return cls(
            schema_version=schema_version,
            motif_id=str(data.get("motif_id", "")),
            motif_key=str(data.get("motif_key", "")),
            signature=str(data.get("signature", "")),
            support_count=raw_support_count,
            mean_surprise=_validate_finite(data.get("mean_surprise", 0.0), "mean_surprise"),
            max_priority=_validate_finite(data.get("max_priority", 0.0), "max_priority"),
            wave_ids=tuple(str(w) for w in raw_waves),
            episode_ids=tuple(str(e) for e in raw_eps),
            provenance_hash=str(data.get("provenance_hash", "")),
            consolidated_at_epoch=_validate_finite(
                data.get("consolidated_at_epoch", 0.0), "consolidated_at_epoch"
            ),
        )


def compute_surprise(
    expected_prob: float,
    observed_outcome: float,
    *,
    outcome: str = "routine",
    surprise_override: float | None = None,
) -> float:
    """Compute non-negative finite TD + cross-entropy prediction-error surprise.

    Unexpected failures (``outcome`` in failure classes) receive a boost so
    salient regressions strictly outrank routine noise during sleep replay.
    """
    if surprise_override is not None:
        override = _validate_finite(surprise_override, "surprise_override")
        if override < 0.0:
            raise ValueError(f"surprise_override must be >= 0, got {surprise_override!r}")
        return override

    exp_raw = _validate_finite(expected_prob, "expected_prob")
    obs_raw = _validate_finite(observed_outcome, "observed_outcome")
    p = max(_EPS, min(1.0 - _EPS, exp_raw))
    y = max(0.0, min(1.0, obs_raw))

    td_error = abs(y - p)
    cross_entropy = -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    # Subtract the binary entropy floor at p=y=0.5? Keep pure TD + CE shifted minimally
    # so routine (0.5, 0.5) stays strictly lower than unexpected failure (0.95, 0.0).
    base = td_error + 0.5 * max(0.0, cross_entropy)

    if str(outcome).strip().lower() in _FAILURE_OUTCOMES:
        base = base * 1.5 + 0.5 * td_error

    result = max(0.0, base)
    if not math.isfinite(result):
        raise ValueError("Computed surprise is not finite")
    return result


def compute_priority(
    surprise: float,
    age_seconds: float,
    *,
    half_life_hours: float = 24.0,
) -> float:
    """Compute exponentially time-decayed replay priority."""
    s = _validate_finite(surprise, "surprise")
    if s < 0.0:
        raise ValueError(f"surprise must be >= 0, got {surprise!r}")
    age = _validate_finite(age_seconds, "age_seconds")
    if age < 0.0:
        raise ValueError(f"age_seconds must be >= 0, got {age_seconds!r}")
    half_life = _validate_finite(half_life_hours, "half_life_hours")
    if half_life <= 0.0:
        raise ValueError(f"half_life_hours must be > 0, got {half_life_hours!r}")
    half_life_seconds = half_life * 3600.0
    exponent = age / half_life_seconds
    if exponent > 1000.0:
        return 0.0
    return s * (0.5 ** exponent)


def validate_episode_privacy(episode: ReplayEpisode) -> None:
    """Fail-closed privacy airlock scanning all fields and nested metadata."""
    strings: list[str] = []
    for field_val in (
        episode.episode_id,
        episode.motif_key,
        episode.summary,
        episode.outcome,
        episode.wave_id,
        episode.source,
    ):
        _collect_strings(field_val, strings)
    _collect_strings(episode.tags, strings)
    _collect_strings(episode.metadata, strings)

    try:
        validate_no_secrets(*strings)
    except PrivacyViolationError as exc:
        raise PrivacyAirlockError(str(exc)) from exc

    for text in strings:
        for label, pattern in _LOCAL_PATH_PATTERNS:
            if pattern.search(text):
                raise PrivacyAirlockError(
                    f"Refusing to persist episode containing machine-local path ({label})."
                )


class HippocampalReplayIndex:
    """Episodic surprise-priority replay index with deterministic motif distillation."""

    def __init__(
        self,
        *,
        half_life_hours: float = 24.0,
        now_fn: Callable[[], float] | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        hl = _validate_finite(half_life_hours, "half_life_hours")
        if hl <= 0.0:
            raise ValueError(f"half_life_hours must be > 0, got {half_life_hours!r}")
        self.half_life_hours: float = hl
        self._now_fn: Callable[[], float] = now_fn if now_fn is not None else time.time
        self.state_path: Path | None = Path(state_path) if state_path is not None else None
        self._episodes: dict[str, ReplayEpisode] = {}
        self.rejected_count: int = 0

    def ingest_episode(self, episode: ReplayEpisode) -> dict[str, Any]:
        """Validate privacy fail-closed and store ``episode`` with ID deduplication."""
        try:
            validate_episode_privacy(episode)
        except PrivacyAirlockError:
            self.rejected_count += 1
            raise

        ep_id = str(episode.episode_id).strip()
        if not ep_id:
            raise ValueError("episode_id must be non-empty")

        if ep_id in self._episodes:
            return {
                "accepted": False,
                "duplicate": True,
                "episode_id": ep_id,
                "episode_count": len(self._episodes),
            }

        _validate_finite(episode.timestamp_epoch, "timestamp_epoch")
        surprise = compute_surprise(
            episode.expected_prob,
            episode.observed_outcome,
            outcome=episode.outcome,
            surprise_override=episode.surprise_override,
        )
        self._episodes[ep_id] = episode
        return {
            "accepted": True,
            "duplicate": False,
            "episode_id": ep_id,
            "surprise": surprise,
            "episode_count": len(self._episodes),
        }

    def ingest_from_board(self, board: Any, *, wave_id: str = "wave-0") -> int:
        """Ingest active pheromones from a live ``StigmergicBoard``."""
        now = float(self._now_fn())
        pheromones = board.recall(prefix="", min_strength=0.0, now=now)
        ingested = 0
        for ph in pheromones:
            is_repel = getattr(ph, "kind", "") == "repel"
            strength = float(getattr(ph, "strength", 0.5))
            episode = ReplayEpisode(
                episode_id=f"board:{ph.pheromone_id}",
                motif_key=str(ph.scope),
                summary=str(ph.summary),
                outcome="failure" if is_repel else "routine",
                expected_prob=0.85 if is_repel else 0.5,
                observed_outcome=0.0 if is_repel else max(0.0, min(1.0, strength)),
                timestamp_epoch=float(getattr(ph, "created_at", now)),
                wave_id=wave_id,
                source="stigmergic_board",
                tags=tuple(getattr(ph, "tags", ())),
                metadata={
                    "kind": str(getattr(ph, "kind", "")),
                    "pheromone_id": str(ph.pheromone_id),
                    "strength": strength,
                },
            )
            receipt = self.ingest_episode(episode)
            if receipt["accepted"]:
                ingested += 1
        return ingested

    def ingest_from_memorag(
        self,
        clue_index: Any,
        *,
        query: str = "",
        top_k: int = 50,
        wave_id: str = "wave-0",
    ) -> int:
        """Ingest active dead-end clues from a live ``MemoRAGClueIndex``."""
        now = float(self._now_fn())
        scopes: str | tuple[str, ...] = query if query else ()
        clues = clue_index.active_clues(scopes=scopes, now=now)
        if top_k is not None:
            clues = list(clues)[: max(0, int(top_k))]
        ingested = 0
        for clue in clues:
            episode = ReplayEpisode(
                episode_id=f"memorag:{clue.clue_id}",
                motif_key=str(clue.scope),
                summary=f"{clue.hypothesis} — {clue.reason}",
                outcome="failure",
                expected_prob=0.85,
                observed_outcome=0.0,
                timestamp_epoch=float(getattr(clue, "created_at", now)),
                wave_id=wave_id,
                source="memorag_clue_index",
                tags=tuple(getattr(clue, "tags", ())),
                metadata={
                    "clue_id": str(clue.clue_id),
                    "coupled_scopes": list(getattr(clue, "coupled_scopes", ())),
                    "hypothesis": str(getattr(clue, "hypothesis", "")),
                    "reason": str(getattr(clue, "reason", "")),
                },
            )
            receipt = self.ingest_episode(episode)
            if receipt["accepted"]:
                ingested += 1
        return ingested

    def ranked_episodes(
        self,
        *,
        top_k: int | None = None,
        now_epoch: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return episodes ranked descending by ``(-priority, -surprise, -timestamp_epoch, episode_id)``."""
        now = _validate_finite(self._now_fn() if now_epoch is None else now_epoch, "now_epoch")
        scored: list[tuple[tuple[float, float, float, str], dict[str, Any]]] = []
        for ep in self._episodes.values():
            surprise = compute_surprise(
                ep.expected_prob,
                ep.observed_outcome,
                outcome=ep.outcome,
                surprise_override=ep.surprise_override,
            )
            ep_ts = _validate_finite(ep.timestamp_epoch, "timestamp_epoch")
            age_seconds = max(0.0, now - ep_ts)
            priority = compute_priority(
                surprise,
                age_seconds,
                half_life_hours=self.half_life_hours,
            )
            entry = ep.to_dict()
            entry["surprise"] = surprise
            entry["priority"] = priority
            entry["age_seconds"] = age_seconds
            sort_key = (-priority, -surprise, -float(ep.timestamp_epoch), ep.episode_id)
            scored.append((sort_key, entry))

        scored.sort(key=lambda pair: pair[0])
        entries = [entry for _, entry in scored]
        if top_k is not None:
            return entries[: max(0, int(top_k))]
        return entries

    def consolidate_motifs(
        self,
        *,
        min_support: int = 1,
        top_k: int | None = None,
        now_epoch: float | None = None,
    ) -> list[ConsolidatedMotifV1]:
        """Deduplicate and distill episodes into deterministic ``ConsolidatedMotifV1`` records."""
        now = _validate_finite(self._now_fn() if now_epoch is None else now_epoch, "now_epoch")
        min_sup = max(1, int(min_support))

        groups: dict[str, list[tuple[ReplayEpisode, float, float]]] = {}
        for ep in self._episodes.values():
            norm_key = _normalize_motif_key(ep.motif_key)
            surprise = compute_surprise(
                ep.expected_prob,
                ep.observed_outcome,
                outcome=ep.outcome,
                surprise_override=ep.surprise_override,
            )
            ep_ts = _validate_finite(ep.timestamp_epoch, "timestamp_epoch")
            age_seconds = max(0.0, now - ep_ts)
            priority = compute_priority(
                surprise,
                age_seconds,
                half_life_hours=self.half_life_hours,
            )
            groups.setdefault(norm_key, []).append((ep, surprise, priority))

        motifs: list[ConsolidatedMotifV1] = []
        for norm_key, items in groups.items():
            if len(items) < min_sup:
                continue
            outcomes_sig = ",".join(sorted({str(ep.outcome).strip().lower() for ep, _, _ in items}))
            signature = f"{norm_key}|{outcomes_sig}"
            motif_id = f"motif-{_sha256_hex(signature)[:16]}"
            wave_ids = tuple(sorted({str(ep.wave_id) for ep, _, _ in items}))
            episode_ids = tuple(sorted({str(ep.episode_id) for ep, _, _ in items}))
            mean_surprise = sum(s for _, s, _ in items) / len(items)
            max_priority = max(p for _, _, p in items)
            provenance_hash = _sha256_hex(
                {
                    "motif_id": motif_id,
                    "motif_key": norm_key,
                    "signature": signature,
                    "episode_ids": list(episode_ids),
                    "wave_ids": list(wave_ids),
                    "mean_surprise": round(mean_surprise, 12),
                }
            )
            motifs.append(
                ConsolidatedMotifV1(
                    schema_version=SCHEMA_VERSION_MOTIF,
                    motif_id=motif_id,
                    motif_key=norm_key,
                    signature=signature,
                    support_count=len(items),
                    mean_surprise=mean_surprise,
                    max_priority=max_priority,
                    wave_ids=wave_ids,
                    episode_ids=episode_ids,
                    provenance_hash=provenance_hash,
                    consolidated_at_epoch=now,
                )
            )

        motifs.sort(
            key=lambda m: (
                -m.max_priority,
                -m.mean_surprise,
                -m.support_count,
                m.motif_key,
                m.motif_id,
            )
        )
        if top_k is not None:
            return motifs[: max(0, int(top_k))]
        return motifs

    def run_sleep_replay(
        self,
        *,
        top_k: int = 20,
        min_support: int = 1,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Execute a full sleep-replay cycle and return ``HippocampalReplayResultV1``."""
        now = _validate_finite(self._now_fn() if now_epoch is None else now_epoch, "now_epoch")
        ranked = self.ranked_episodes(top_k=top_k, now_epoch=now)
        motifs = self.consolidate_motifs(
            min_support=min_support,
            top_k=top_k,
            now_epoch=now,
        )
        motif_dicts = [m.to_dict() for m in motifs]
        provenance_digest = _sha256_hex(
            {
                "schema_version": SCHEMA_VERSION_REPLAY,
                "half_life_hours": round(self.half_life_hours, 12),
                "episode_ids": sorted(self._episodes.keys()),
                "motif_hashes": [m.provenance_hash for m in motifs],
            }
        )
        return {
            "schema_version": SCHEMA_VERSION_REPLAY,
            "episode_count": len(self._episodes),
            "ranked_episodes": ranked,
            "motifs": motif_dicts,
            "rejected_count": self.rejected_count,
            "half_life_hours": self.half_life_hours,
            "provenance_digest": provenance_digest,
        }

    def evict_expired(
        self,
        *,
        max_age_seconds: float,
        now_epoch: float | None = None,
    ) -> int:
        """Evict episodes strictly older than ``max_age_seconds`` and return evicted count."""
        max_age = _validate_finite(max_age_seconds, "max_age_seconds")
        if max_age < 0.0:
            raise ValueError(f"max_age_seconds must be >= 0, got {max_age_seconds!r}")
        now = _validate_finite(self._now_fn() if now_epoch is None else now_epoch, "now_epoch")
        expired_ids = [
            ep_id
            for ep_id, ep in self._episodes.items()
            if (now - float(ep.timestamp_epoch)) > max_age
        ]
        for ep_id in expired_ids:
            del self._episodes[ep_id]
        return len(expired_ids)

    def evict_lowest_salience(
        self,
        *,
        keep_count: int,
        now_epoch: float | None = None,
    ) -> int:
        """Retain the top ``keep_count`` episodes by salience and evict the rest."""
        if isinstance(keep_count, bool) or not isinstance(keep_count, int):
            raise ValueError(f"keep_count must be an integer, got {keep_count!r}")
        if keep_count < 0:
            raise ValueError(f"keep_count must be >= 0, got {keep_count!r}")
        now = _validate_finite(self._now_fn() if now_epoch is None else now_epoch, "now_epoch")
        if len(self._episodes) <= keep_count:
            return 0
        ranked = self.ranked_episodes(top_k=None, now_epoch=now)
        keep_ids = {entry["episode_id"] for entry in ranked[:keep_count]}
        to_evict = [ep_id for ep_id in self._episodes if ep_id not in keep_ids]
        for ep_id in to_evict:
            del self._episodes[ep_id]
        return len(to_evict)

    def status(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of index state."""
        return {
            "schema_version": SCHEMA_VERSION_REPLAY,
            "episode_count": len(self._episodes),
            "rejected_count": self.rejected_count,
            "half_life_hours": self.half_life_hours,
            "state_path": str(self.state_path) if self.state_path is not None else None,
        }

    def save(self, path: str | Path | None = None) -> Path:
        """Atomically persist index state as UTF-8 JSON."""
        target = Path(path) if path is not None else self.state_path
        if target is None:
            raise ValueError("No target path provided for HippocampalReplayIndex.save()")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION_REPLAY,
            "half_life_hours": self.half_life_hours,
            "rejected_count": self.rejected_count,
            "episodes": [
                self._episodes[ep_id].to_dict() for ep_id in sorted(self._episodes.keys())
            ],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self.state_path = target
        return target

    @classmethod
    def load(cls, path: str | Path, **kwargs: Any) -> HippocampalReplayIndex:
        """Load index state from JSON, enforcing schema version and privacy airlock."""
        src = Path(path)
        raw = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"Expected JSON object in replay index state file: {src}")
        schema_version = raw.get("schema_version")
        if schema_version != SCHEMA_VERSION_REPLAY:
            raise ValueError(
                f"Expected schema_version {SCHEMA_VERSION_REPLAY!r}, got {schema_version!r}"
            )
        half_life_hours = float(kwargs.pop("half_life_hours", raw.get("half_life_hours", 24.0)))
        index = cls(half_life_hours=half_life_hours, state_path=src, **kwargs)
        episodes_raw = raw.get("episodes", [])
        if not isinstance(episodes_raw, list):
            raise ValueError("episodes field must be a list")
        for item in episodes_raw:
            if not isinstance(item, Mapping):
                raise ValueError("each episode entry must be a JSON object")
            episode = ReplayEpisode.from_dict(item)
            # Re-validate privacy fail-closed on load.
            index.ingest_episode(episode)
        stored_rejected = raw.get("rejected_count", 0)
        if isinstance(stored_rejected, bool) or not isinstance(stored_rejected, int):
            raise ValueError(f"rejected_count must be an integer, got {stored_rejected!r}")
        if stored_rejected < 0:
            raise ValueError(f"rejected_count must be >= 0, got {stored_rejected!r}")
        if stored_rejected > index.rejected_count:
            index.rejected_count = stored_rejected
        return index
