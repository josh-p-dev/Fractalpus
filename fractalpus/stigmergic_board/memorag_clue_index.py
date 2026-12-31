"""Compact MemoRAG System-1 Clue Header and Cross-Lane Repel-Pheromone Index.

Pure Python 3.10+ stdlib module integrating with ``fractalpus.stigmergic_board``
to record falsified dead-end hypotheses as ``repel`` pheromones across primary
and coupled scopes, recall them bidirectionally across lanes, and assemble a
strictly bounded (``< 2048`` bytes UTF-8) deterministic System-1 clue header.

When instantiated with ``ops_dir=None`` and ``board=None``, the index operates
purely in memory with zero filesystem writes and never creates an implicit
``.ops/`` directory or SQLite database.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import re
import time
from typing import Any
import uuid

from fractalpus.rsi._io import suppress_rsi_telemetry
from fractalpus.stigmergic_board.board import StigmergicBoard
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_TTL_SECONDS,
    Pheromone,
    PheromoneKind,
    VALID_PHEROMONE_KINDS,
    normalize_scope,
)
from fractalpus.stigmergic_board.privacy import (
    LeakageError,
    PrivacyViolationError,
    sanitize_public_text,
)

__all__ = [
    "DEFAULT_CLUE_HEADER_MAX_BYTES",
    "DEFAULT_CLUE_TTL_SECONDS",
    "DeadEndClue",
    "LeakageError",
    "MemoRAGClueHeader",
    "MemoRAGClueIndex",
    "PrivacyViolationError",
    "SCHEMA_VERSION",
]

SCHEMA_VERSION = "1.0"
DEFAULT_CLUE_HEADER_MAX_BYTES = 2048
DEFAULT_CLUE_TTL_SECONDS = DEFAULT_TTL_SECONDS

_MIN_HEADER_BYTES = 128
_BASE_CLUE_TAGS: tuple[str, ...] = ("memorag", "dead_end", "falsified")
_OPS_PATH_LEAK_RE = re.compile(
    r"(?:\.ops[/\\]|(?<![A-Za-z0-9_])\.ops(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_HEADER_PREFIX = f"[MemoRAG-Clues v{SCHEMA_VERSION} | mode=deterministic_offline]"


def _validate_max_header_bytes(max_bytes: int) -> int:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise ValueError(
            f"max_header_bytes must be an int between {_MIN_HEADER_BYTES} and "
            f"{DEFAULT_CLUE_HEADER_MAX_BYTES}, got {max_bytes!r}"
        )
    if max_bytes < _MIN_HEADER_BYTES or max_bytes > DEFAULT_CLUE_HEADER_MAX_BYTES:
        raise ValueError(
            f"max_header_bytes must be in [{_MIN_HEADER_BYTES}, "
            f"{DEFAULT_CLUE_HEADER_MAX_BYTES}], got {max_bytes}"
        )
    return max_bytes


def _validate_strict_text(value: str, *, field_name: str) -> str:
    """Validate and strictly sanitize text against secrets, local paths, and .ops/ leakage."""
    cleaned = sanitize_public_text(value, strict=True)
    if _OPS_PATH_LEAK_RE.search(cleaned):
        raise LeakageError(f"Leakage detected: .ops path reference in {field_name}")
    return cleaned


def _collapse_inline(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _normalize_scope_inputs(scopes: str | Sequence[str]) -> list[str]:
    if isinstance(scopes, str):
        raw_items: Sequence[str] = (scopes,)
    else:
        raw_items = scopes
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        norm = normalize_scope(item)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _scopes_match(candidate: str, query_scope: str) -> bool:
    if not query_scope:
        return True
    return (
        candidate == query_scope
        or candidate.startswith(f"{query_scope}/")
        or query_scope.startswith(f"{candidate}/")
    )


def _validate_finite_float(
    value: float,
    *,
    field_name: str,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if positive and numeric <= 0:
        raise ValueError(f"{field_name} must be positive, got {value!r}")
    return numeric


def _resolve_now(now: float | None) -> float:
    if now is None:
        return time.time()
    return _validate_finite_float(now, field_name="now")


def _parse_clue_evidence(evidence: str | None) -> dict[str, Any] | None:
    if not evidence:
        return None
    try:
        payload = json.loads(evidence)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    clue_id = payload.get("clue_id")
    scope = payload.get("scope")
    hypothesis = payload.get("hypothesis")
    reason = payload.get("reason")
    if not (
        isinstance(clue_id, str)
        and clue_id.strip()
        and isinstance(scope, str)
        and scope.strip()
        and isinstance(hypothesis, str)
        and hypothesis.strip()
        and isinstance(reason, str)
        and reason.strip()
    ):
        return None
    return payload


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class DeadEndClue:
    """A falsified dead-end hypothesis indexed across primary and coupled scopes."""

    clue_id: str
    scope: str
    coupled_scopes: tuple[str, ...]
    hypothesis: str
    reason: str
    author_cid: str = ""
    pheromone_id: str = ""
    created_at: float = 0.0
    superseded_by: str | None = None
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "clue_id": self.clue_id,
            "scope": self.scope,
            "coupled_scopes": list(self.coupled_scopes),
            "hypothesis": self.hypothesis,
            "reason": self.reason,
            "author_cid": self.author_cid,
            "pheromone_id": self.pheromone_id,
            "created_at": self.created_at,
            "superseded_by": self.superseded_by,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeadEndClue:
        superseded_raw = data.get("superseded_by")
        return cls(
            clue_id=str(data["clue_id"]),
            scope=str(data["scope"]),
            coupled_scopes=tuple(str(item) for item in data.get("coupled_scopes", ())),
            hypothesis=str(data["hypothesis"]),
            reason=str(data["reason"]),
            author_cid=str(data.get("author_cid", "")),
            pheromone_id=str(data.get("pheromone_id", "")),
            created_at=_validate_finite_float(
                data.get("created_at", 0.0),
                field_name="created_at",
            ),
            superseded_by=None if superseded_raw is None else str(superseded_raw),
            tags=tuple(str(item) for item in data.get("tags", ())),
        )


@dataclass(frozen=True, slots=True)
class MemoRAGClueHeader:
    """Compact bounded System-1 clue header ready for cross-wave injection."""

    text: str
    byte_size: int
    max_bytes: int
    clue_count: int
    total_matching_clues: int
    truncated: bool
    included_clue_ids: tuple[str, ...]
    coupled_scopes: tuple[str, ...]
    mode: str = "deterministic_offline"

    def __post_init__(self) -> None:
        actual = _utf8_len(self.text)
        if self.byte_size != actual:
            raise ValueError(
                f"byte_size ({self.byte_size}) does not match UTF-8 length ({actual})"
            )
        if self.max_bytes <= 0 or actual >= self.max_bytes:
            raise ValueError(
                f"header UTF-8 byte_size ({actual}) must be strictly less than "
                f"max_bytes ({self.max_bytes})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "byte_size": self.byte_size,
            "max_bytes": self.max_bytes,
            "clue_count": self.clue_count,
            "total_matching_clues": self.total_matching_clues,
            "truncated": self.truncated,
            "included_clue_ids": list(self.included_clue_ids),
            "coupled_scopes": list(self.coupled_scopes),
            "mode": self.mode,
        }


class MemoRAGClueIndex:
    """Cross-lane dead-end clue index backed by ``StigmergicBoard`` or pure memory."""

    def __init__(
        self,
        *,
        ops_dir: Path | str | None = None,
        board: StigmergicBoard | None = None,
        max_header_bytes: int = DEFAULT_CLUE_HEADER_MAX_BYTES,
    ) -> None:
        self.max_header_bytes: int = _validate_max_header_bytes(max_header_bytes)
        self._board: StigmergicBoard | None
        self._owns_board: bool
        if board is not None:
            self._board = board
            self._owns_board = False
        elif ops_dir is not None:
            self._board = StigmergicBoard(board_dir=Path(ops_dir) / "fractalpus_stigmergy")
            self._owns_board = True
        else:
            self._board = None
            self._owns_board = False

        self._memory_pheromones: dict[str, Pheromone] = {}
        self._clues: dict[str, DeadEndClue] = {}
        self._clue_pheromone_ids: dict[str, tuple[str, ...]] = {}

    def _telemetry_guard(self):
        return suppress_rsi_telemetry() if self._board is None else nullcontext()

    def record_dead_end(
        self,
        *,
        scope: str,
        hypothesis: str,
        reason: str,
        coupled_scopes: Sequence[str] = (),
        author_cid: str = "",
        worktree_id: str = "",
        ttl_seconds: float = DEFAULT_CLUE_TTL_SECONDS,
        strength: float = 1.0,
        tags: Sequence[str] = (),
        now: float | None = None,
    ) -> tuple[DeadEndClue, tuple[Pheromone, ...]]:
        """Validate, sanitize, and emit ``repel`` pheromones across primary and coupled scopes."""
        with self._telemetry_guard():
            return self._record_dead_end_impl(
                scope=scope,
                hypothesis=hypothesis,
                reason=reason,
                coupled_scopes=coupled_scopes,
                author_cid=author_cid,
                worktree_id=worktree_id,
                ttl_seconds=ttl_seconds,
                strength=strength,
                tags=tags,
                now=now,
            )

    def _record_dead_end_impl(
        self,
        *,
        scope: str,
        hypothesis: str,
        reason: str,
        coupled_scopes: Sequence[str] = (),
        author_cid: str = "",
        worktree_id: str = "",
        ttl_seconds: float = DEFAULT_CLUE_TTL_SECONDS,
        strength: float = 1.0,
        tags: Sequence[str] = (),
        now: float | None = None,
    ) -> tuple[DeadEndClue, tuple[Pheromone, ...]]:
        safe_scope_raw = _validate_strict_text(scope, field_name="scope")
        norm_scope = normalize_scope(safe_scope_raw)
        if not norm_scope:
            raise ValueError("scope must be a non-empty hierarchical key")

        if isinstance(coupled_scopes, str):
            raise TypeError("coupled_scopes must be a sequence of scope strings, not str")
        norm_coupled_list: list[str] = []
        seen_coupled: set[str] = {norm_scope}
        for raw_coupled in coupled_scopes:
            safe_coupled = _validate_strict_text(raw_coupled, field_name="coupled_scopes")
            norm_coupled_item = normalize_scope(safe_coupled)
            if norm_coupled_item and norm_coupled_item not in seen_coupled:
                seen_coupled.add(norm_coupled_item)
                norm_coupled_list.append(norm_coupled_item)
        norm_coupled = tuple(norm_coupled_list)

        safe_hypothesis = _validate_strict_text(hypothesis, field_name="hypothesis").strip()
        if not safe_hypothesis:
            raise ValueError("hypothesis must be non-empty")
        safe_reason = _validate_strict_text(reason, field_name="reason").strip()
        if not safe_reason:
            raise ValueError("reason must be non-empty")
        safe_author = _validate_strict_text(author_cid, field_name="author_cid").strip()
        safe_worktree = _validate_strict_text(worktree_id, field_name="worktree_id").strip()

        if isinstance(tags, str):
            raise TypeError("tags must be a sequence of strings, not str")
        merged_tags_list: list[str] = list(_BASE_CLUE_TAGS)
        seen_tags: set[str] = set(merged_tags_list)
        for raw_tag in tags:
            safe_tag = _validate_strict_text(raw_tag, field_name="tags").strip()
            if safe_tag and safe_tag not in seen_tags:
                seen_tags.add(safe_tag)
                merged_tags_list.append(safe_tag)
        merged_tags = tuple(merged_tags_list)

        ttl_val = _validate_finite_float(ttl_seconds, field_name="ttl_seconds", positive=True)
        strength_val = _validate_finite_float(strength, field_name="strength")
        if strength_val < 0.0:
            raise ValueError(f"strength must be >= 0.0, got {strength!r}")
        ts = _resolve_now(now)
        clue_id = f"clue-{uuid.uuid4().hex[:16]}"
        summary = f"Dead end [{clue_id}]: {_collapse_inline(safe_hypothesis)} | Reason: {_collapse_inline(safe_reason)}"
        evidence = json.dumps(
            {
                "clue_id": clue_id,
                "schema_version": SCHEMA_VERSION,
                "scope": norm_scope,
                "coupled_scopes": list(norm_coupled),
                "hypothesis": safe_hypothesis,
                "reason": safe_reason,
            },
            ensure_ascii=False,
        )

        emitted: list[Pheromone] = []
        target_scopes = (norm_scope, *norm_coupled)
        for target_scope in target_scopes:
            if self._board is not None:
                ph = self._board.post(
                    kind="repel",
                    scope=target_scope,
                    summary=summary,
                    evidence=evidence,
                    author_cid=safe_author,
                    worktree_id=safe_worktree,
                    ttl_seconds=ttl_val,
                    strength=strength_val,
                    tags=merged_tags,
                    created_at=ts,
                )
            else:
                ph = Pheromone.create(
                    kind="repel",
                    scope=target_scope,
                    summary=summary,
                    evidence=evidence,
                    author_cid=safe_author,
                    worktree_id=safe_worktree,
                    ttl_seconds=ttl_val,
                    strength=strength_val,
                    tags=merged_tags,
                    created_at=ts,
                )
                self._memory_pheromones[ph.pheromone_id] = ph
            emitted.append(ph)

        emitted_tuple = tuple(emitted)
        clue = DeadEndClue(
            clue_id=clue_id,
            scope=norm_scope,
            coupled_scopes=norm_coupled,
            hypothesis=safe_hypothesis,
            reason=safe_reason,
            author_cid=safe_author,
            pheromone_id=emitted_tuple[0].pheromone_id,
            created_at=ts,
            superseded_by=None,
            tags=merged_tags,
        )
        self._clues[clue_id] = clue
        self._clue_pheromone_ids[clue_id] = tuple(p.pheromone_id for p in emitted_tuple)
        return clue, emitted_tuple

    def _hydrate_from_board(self, *, now: float) -> None:
        """Merge active MemoRAG ``repel`` clues persisted on ``self._board`` into memory."""
        if self._board is None:
            return
        hits = self._board.recall(
            prefix="",
            kind="repel",
            tags=_BASE_CLUE_TAGS,
            min_strength=0.0,
            now=now,
        )
        grouped: dict[str, list[tuple[dict[str, Any], tuple[str, ...], str, str, str, str, Pheromone]]] = {}
        for ph in hits:
            meta = _parse_clue_evidence(ph.evidence)
            if meta is None:
                continue
            try:
                clue_id = _validate_strict_text(meta["clue_id"], field_name="clue_id").strip()
                safe_scope = _validate_strict_text(meta["scope"], field_name="scope")
                norm_scope = normalize_scope(safe_scope)
                if not clue_id or not norm_scope:
                    continue
                _validate_strict_text(ph.scope, field_name="pheromone_scope")
                safe_hypothesis = _validate_strict_text(
                    meta["hypothesis"],
                    field_name="hypothesis",
                ).strip()
                safe_reason = _validate_strict_text(
                    meta["reason"],
                    field_name="reason",
                ).strip()
                if not safe_hypothesis or not safe_reason:
                    continue
                safe_author = _validate_strict_text(
                    ph.author_cid,
                    field_name="author_cid",
                )
                for raw_tag in ph.tags:
                    _validate_strict_text(raw_tag, field_name="tags")

                raw_coupled = meta.get("coupled_scopes", ())
                coupled_list: list[str] = []
                seen_coupled: set[str] = {norm_scope}
                if not isinstance(raw_coupled, (list, tuple)):
                    continue
                for item in raw_coupled:
                    if not isinstance(item, str):
                        raise TypeError("coupled_scopes entry must be str")
                    safe_coupled = _validate_strict_text(item, field_name="coupled_scopes")
                    norm_item = normalize_scope(safe_coupled)
                    if norm_item and norm_item not in seen_coupled:
                        seen_coupled.add(norm_item)
                        coupled_list.append(norm_item)
            except (LeakageError, PrivacyViolationError, TypeError, ValueError):
                continue

            grouped.setdefault(clue_id, []).append(
                (
                    meta,
                    tuple(coupled_list),
                    norm_scope,
                    safe_hypothesis,
                    safe_reason,
                    safe_author,
                    ph,
                )
            )

        for clue_id, entries in grouped.items():
            _, coupled_tuple, norm_scope, safe_hypothesis, safe_reason, safe_author, _ = entries[0]
            primary_entry = next(
                (entry for entry in entries if entry[6].scope == norm_scope),
                entries[0],
            )
            primary_ph = primary_entry[6]
            primary_author = primary_entry[5] if primary_entry[5] else safe_author
            discovered_ids: list[str] = [primary_ph.pheromone_id]
            seen_ids: set[str] = {primary_ph.pheromone_id}
            for entry in entries:
                ph = entry[6]
                if ph.pheromone_id not in seen_ids:
                    seen_ids.add(ph.pheromone_id)
                    discovered_ids.append(ph.pheromone_id)

            existing_ids = self._clue_pheromone_ids.get(clue_id, ())
            for pid in existing_ids:
                if pid and pid not in seen_ids:
                    seen_ids.add(pid)
                    discovered_ids.append(pid)
            self._clue_pheromone_ids[clue_id] = tuple(discovered_ids)

            if clue_id not in self._clues:
                self._clues[clue_id] = DeadEndClue(
                    clue_id=clue_id,
                    scope=norm_scope,
                    coupled_scopes=coupled_tuple,
                    hypothesis=safe_hypothesis,
                    reason=safe_reason,
                    author_cid=primary_author,
                    pheromone_id=primary_ph.pheromone_id,
                    created_at=primary_ph.created_at,
                    superseded_by=None,
                    tags=primary_ph.tags,
                )

    def _expand_coupled_scopes(self, base_scopes: Sequence[str], *, now: float) -> list[str]:
        if not base_scopes:
            return []
        expanded: list[str] = list(base_scopes)
        seen: set[str] = set(expanded)
        for clue in self._clues.values():
            if clue.superseded_by is not None:
                continue
            is_live, _ = self._clue_active_strength(clue, now)
            if not is_live:
                continue
            clue_scopes = (clue.scope, *clue.coupled_scopes)
            if any(
                _scopes_match(clue_scope, query_scope)
                for clue_scope in clue_scopes
                for query_scope in base_scopes
            ):
                for clue_scope in clue_scopes:
                    if clue_scope and clue_scope not in seen:
                        seen.add(clue_scope)
                        expanded.append(clue_scope)
        return expanded

    def _get_pheromone(self, pheromone_id: str) -> Pheromone | None:
        if not pheromone_id:
            return None
        if self._board is not None:
            return self._board.get(pheromone_id)
        return self._memory_pheromones.get(pheromone_id)

    def _clue_active_strength(self, clue: DeadEndClue, now: float) -> tuple[bool, float]:
        if clue.superseded_by is not None:
            return False, 0.0
        linked_ids = self._clue_pheromone_ids.get(clue.clue_id)
        if not linked_ids and clue.pheromone_id:
            linked_ids = (clue.pheromone_id,)
        if not linked_ids:
            return True, 0.0

        any_found = False
        best_strength = 0.0
        any_live = False
        for pid in linked_ids:
            ph = self._get_pheromone(pid)
            if ph is None:
                continue
            any_found = True
            if ph.superseded_by is not None or ph.is_expired(now):
                continue
            eff = ph.effective_strength(now)
            if eff > 0.0:
                any_live = True
                if eff > best_strength:
                    best_strength = eff
        if not any_found:
            return False, 0.0
        return any_live, best_strength

    def query_coupled(
        self,
        scopes: str | Sequence[str],
        *,
        kind: PheromoneKind | None = "repel",
        tags: Sequence[str] | None = None,
        min_strength: float = 0.05,
        now: float | None = None,
    ) -> list[Pheromone]:
        """Recall active pheromones matching scopes (exact/ancestor/child) and coupled clues."""
        with self._telemetry_guard():
            if kind is not None and kind not in VALID_PHEROMONE_KINDS:
                raise ValueError(f"Invalid pheromone kind {kind!r}")
            min_strength_val = _validate_finite_float(min_strength, field_name="min_strength")
            ts = _resolve_now(now)
            self._hydrate_from_board(now=ts)
            required_tags = frozenset(str(t).strip() for t in (tags or ()) if str(t).strip())
            base_scopes = _normalize_scope_inputs(scopes)
            expanded_scopes = self._expand_coupled_scopes(base_scopes, now=ts)

            deduped: dict[str, Pheromone] = {}
            if self._board is not None:
                query_prefixes = expanded_scopes if expanded_scopes else [""]
                for prefix in query_prefixes:
                    hits = self._board.recall(
                        prefix=prefix,
                        kind=kind,
                        tags=required_tags or None,
                        min_strength=min_strength_val,
                        now=ts,
                    )
                    for ph in hits:
                        deduped[ph.pheromone_id] = ph
            else:
                for ph in self._memory_pheromones.values():
                    if ph.superseded_by is not None or ph.is_expired(ts):
                        continue
                    if kind is not None and ph.kind != kind:
                        continue
                    if required_tags and not required_tags.issubset(ph.tags):
                        continue
                    if expanded_scopes and not any(
                        _scopes_match(ph.scope, target) for target in expanded_scopes
                    ):
                        continue
                    if ph.effective_strength(ts) >= min_strength_val:
                        deduped[ph.pheromone_id] = ph

            scored = [
                (ph.effective_strength(ts), ph.created_at, ph)
                for ph in deduped.values()
            ]
            scored.sort(key=lambda item: (-item[0], -item[1], item[2].pheromone_id))
            return [item[2] for item in scored]

    def supersede_clue(
        self,
        clue_id: str,
        *,
        replacement_id: str | None = None,
    ) -> bool:
        """Mark a clue and all of its emitted ``repel`` pheromones as superseded."""
        with self._telemetry_guard():
            if replacement_id is not None:
                safe_replacement = _validate_strict_text(
                    replacement_id,
                    field_name="replacement_id",
                ).strip()
                if not safe_replacement:
                    raise ValueError("replacement_id must be non-empty")
            else:
                safe_replacement = f"superseded-{uuid.uuid4().hex[:8]}"

            if self._board is not None:
                self._hydrate_from_board(now=0.0)
            clue = self._clues.get(str(clue_id))
            if clue is None or clue.superseded_by is not None:
                return False

            linked_ids = self._clue_pheromone_ids.get(
                clue.clue_id,
                (clue.pheromone_id,) if clue.pheromone_id else (),
            )
            if self._board is not None:
                marked_any = False
                for pid in linked_ids:
                    if pid and self._board.supersede(pid, new_id=safe_replacement):
                        marked_any = True
                self._clues[clue.clue_id] = replace(clue, superseded_by=safe_replacement)
                return marked_any

            self._clues[clue.clue_id] = replace(clue, superseded_by=safe_replacement)
            for pid in linked_ids:
                if not pid:
                    continue
                existing = self._memory_pheromones.get(pid)
                if existing is not None and existing.superseded_by is None:
                    self._memory_pheromones[pid] = existing.supersede(safe_replacement)
            return True

    def _ranked_active_clues(
        self,
        scopes: str | Sequence[str] = (),
        *,
        now: float | None = None,
    ) -> list[tuple[float, DeadEndClue]]:
        with self._telemetry_guard():
            ts = _resolve_now(now)
            self._hydrate_from_board(now=ts)
            norm_scopes = _normalize_scope_inputs(scopes)
            ranked: list[tuple[float, float, DeadEndClue]] = []
            for clue in self._clues.values():
                is_live, strength = self._clue_active_strength(clue, ts)
                if not is_live:
                    continue
                if norm_scopes:
                    clue_scopes = (clue.scope, *clue.coupled_scopes)
                    if not any(
                        _scopes_match(clue_scope, query_scope)
                        for clue_scope in clue_scopes
                        for query_scope in norm_scopes
                    ):
                        continue
                ranked.append((strength, clue.created_at, clue))
            ranked.sort(key=lambda item: (-item[0], -item[1], item[2].clue_id))
            return [(item[0], item[2]) for item in ranked]

    def active_clues(
        self,
        scopes: str | Sequence[str] = (),
        *,
        now: float | None = None,
    ) -> list[DeadEndClue]:
        """Return active non-superseded, non-expired dead-end clues matching ``scopes``."""
        return [clue for _, clue in self._ranked_active_clues(scopes, now=now)]

    def build_clue_header(
        self,
        scopes: str | Sequence[str] = (),
        *,
        max_bytes: int | None = None,
        now: float | None = None,
    ) -> MemoRAGClueHeader:
        """Build a compact strictly-bounded System-1 clue header (``< max_bytes`` UTF-8)."""
        with self._telemetry_guard():
            effective_max_bytes = (
                self.max_header_bytes
                if max_bytes is None
                else _validate_max_header_bytes(max_bytes)
            )
            hard_limit = effective_max_bytes - 1
            ranked = self._ranked_active_clues(scopes, now=now)
            total_matching = len(ranked)

            if total_matching == 0:
                text = _validate_strict_text(f"{_HEADER_PREFIX} none", field_name="clue_header")
                if _utf8_len(text) > hard_limit:
                    text = _truncate_utf8(text, hard_limit)
                return MemoRAGClueHeader(
                    text=text,
                    byte_size=_utf8_len(text),
                    max_bytes=effective_max_bytes,
                    clue_count=0,
                    total_matching_clues=0,
                    truncated=False,
                    included_clue_ids=(),
                    coupled_scopes=(),
                    mode="deterministic_offline",
                )

            lines: list[str] = [_HEADER_PREFIX]
            included_ids: list[str] = []
            collected_coupled: list[str] = []
            seen_coupled: set[str] = set()
            truncated = False
            used_bytes = _utf8_len(_HEADER_PREFIX)

            for idx, (strength, clue) in enumerate(ranked):
                coupled_suffix = (
                    f" <-> {','.join(clue.coupled_scopes)}" if clue.coupled_scopes else ""
                )
                line = (
                    f"- [{clue.clue_id}] {clue.scope}{coupled_suffix} "
                    f"(s={strength:.2f}): {_collapse_inline(clue.hypothesis)} => "
                    f"{_collapse_inline(clue.reason)}"
                )
                line_cost = 1 + _utf8_len(line)  # leading '\n'
                remaining_after = total_matching - (idx + 1)
                suffix_reserve = (
                    1 + _utf8_len(f"... (+{remaining_after} more)")
                    if remaining_after > 0
                    else 0
                )
                if used_bytes + line_cost + suffix_reserve <= hard_limit:
                    lines.append(line)
                    used_bytes += line_cost
                    included_ids.append(clue.clue_id)
                    for cs in clue.coupled_scopes:
                        if cs not in seen_coupled:
                            seen_coupled.add(cs)
                            collected_coupled.append(cs)
                else:
                    truncated = True
                    if not included_ids:
                        more_suffix = (
                            f"\n... (+{remaining_after} more)" if remaining_after > 0 else ""
                        )
                        avail = hard_limit - used_bytes - 1 - _utf8_len(more_suffix)
                        if avail > 12:
                            ellipsis = "..."
                            trimmed = _truncate_utf8(
                                line, max(0, avail - _utf8_len(ellipsis))
                            )
                            if trimmed:
                                candidate = f"{trimmed}{ellipsis}"
                                lines.append(candidate)
                                used_bytes += 1 + _utf8_len(candidate)
                                included_ids.append(clue.clue_id)
                                for cs in clue.coupled_scopes:
                                    if cs not in seen_coupled:
                                        seen_coupled.add(cs)
                                        collected_coupled.append(cs)
                    break

            if truncated:
                remaining = total_matching - len(included_ids)
                if remaining > 0:
                    more_line = f"... (+{remaining} more)"
                    more_cost = 1 + _utf8_len(more_line)
                    if used_bytes + more_cost <= hard_limit:
                        lines.append(more_line)

            text = "\n".join(lines)
            text = _validate_strict_text(text, field_name="clue_header")
            byte_size = _utf8_len(text)
            if byte_size > hard_limit:
                text = _truncate_utf8(text, hard_limit)
                byte_size = _utf8_len(text)
                truncated = True

            return MemoRAGClueHeader(
                text=text,
                byte_size=byte_size,
                max_bytes=effective_max_bytes,
                clue_count=len(included_ids),
                total_matching_clues=total_matching,
                truncated=truncated,
                included_clue_ids=tuple(included_ids),
                coupled_scopes=tuple(collected_coupled),
                mode="deterministic_offline",
            )

    def close(self) -> None:
        """Close the owned ``StigmergicBoard`` if created; no-op in memory mode."""
        if self._owns_board and self._board is not None:
            self._board.close()
            self._owns_board = False

    def __enter__(self) -> MemoRAGClueIndex:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
