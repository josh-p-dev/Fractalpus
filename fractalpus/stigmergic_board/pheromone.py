"""Pheromone data model, FadeMem adaptive decay, and privacy guard.

Pure Python stdlib implementation for cross-worktree stigmergic discovery.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
import time
from typing import Any, Literal
import uuid

from fractalpus.stigmergic_board.privacy import (
    LeakageError,
    PrivacyViolationError,
    SECRET_PATTERNS,
    _emit_stigmergy_decision_effect,
    sanitize_public_text,
    validate_no_secrets,
)

_ORGAN_ID = "fractalpus.stigmergic_board.pheromone"

__all__ = [
    "DEFAULT_DECAY_LAMBDA",
    "DEFAULT_REINFORCE_ALPHA",
    "DEFAULT_TTL_SECONDS",
    "LeakageError",
    "Pheromone",
    "PheromoneKind",
    "PrivacyViolationError",
    "SECRET_PATTERNS",
    "VALID_PHEROMONE_KINDS",
    "normalize_scope",
    "sanitize_public_text",
    "validate_no_secrets",
]

PheromoneKind = Literal["repel", "attract", "claim"]
VALID_PHEROMONE_KINDS: frozenset[str] = frozenset({"repel", "attract", "claim"})

DEFAULT_TTL_SECONDS: float = 3600.0
DEFAULT_DECAY_LAMBDA: float = 0.0005
DEFAULT_REINFORCE_ALPHA: float = 1.0


def normalize_scope(scope: str) -> str:
    """Normalize a hierarchical slash-delimited scope key."""
    raw = str(scope)
    cleaned = raw.strip().replace("\\", "/")
    parts = [part for part in cleaned.split("/") if part]
    result = "/".join(parts)
    _emit_stigmergy_decision_effect(
        organ_id=_ORGAN_ID,
        action="normalize_scope",
        consumer_id="fractalpus.stigmergic_board.board",
        activation_mechanism="fractalpus/stigmergic_board/pheromone.py:normalize_scope",
        before=f"raw_len:{len(raw)}",
        after=f"norm_len:{len(result)}",
        receipt_id=f"normalize_scope:{len(result)}",
        effective=bool(result),
    )
    return result


def _clamp_strength(value: float) -> float:
    """Enforce the mathematical unit-interval [0.0, 1.0] invariant on strength.

    This is a normalized scalar domain bound (NOT a concurrency, queue, or count cap).
    Non-finite values (NaN, Inf) are rejected with ValueError.
    """
    numeric = float(value)
    if math.isnan(numeric) or math.isinf(numeric):
        raise ValueError(f"strength must be finite, got {value!r}")
    return max(0.0, min(1.0, numeric))


@dataclass(frozen=True, slots=True)
class Pheromone:
    """A stigmergic discovery deposited on the cross-worktree blackboard."""

    pheromone_id: str
    kind: PheromoneKind
    scope: str
    summary: str
    evidence: str | None = None
    author_cid: str = ""
    worktree_id: str = ""
    created_at: float = field(default_factory=time.time)
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    strength: float = 1.0
    access_count: int = 0
    superseded_by: str | None = None
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in VALID_PHEROMONE_KINDS:
            raise ValueError(
                f"Invalid pheromone kind {self.kind!r}; expected one of {sorted(VALID_PHEROMONE_KINDS)}"
            )
        norm_scope = normalize_scope(self.scope)
        if not norm_scope:
            raise ValueError("scope must be a non-empty hierarchical key")
        object.__setattr__(self, "scope", norm_scope)
        summary_text = str(self.summary).strip()
        if not summary_text:
            raise ValueError("summary must be non-empty")
        object.__setattr__(self, "summary", summary_text)
        if self.ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {self.ttl_seconds!r}")
        object.__setattr__(self, "strength", _clamp_strength(self.strength))
        if self.access_count < 0:
            raise ValueError(f"access_count must be >= 0, got {self.access_count!r}")
        norm_tags = tuple(dict.fromkeys(str(t).strip() for t in self.tags if str(t).strip()))
        object.__setattr__(self, "tags", norm_tags)
        validate_no_secrets(self.scope, self.summary, self.evidence, *self.tags)

    @classmethod
    def create(
        cls,
        *,
        kind: PheromoneKind,
        scope: str,
        summary: str,
        evidence: str | None = None,
        author_cid: str = "",
        worktree_id: str = "",
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        strength: float = 1.0,
        tags: tuple[str, ...] | list[str] = (),
        created_at: float | None = None,
        pheromone_id: str | None = None,
    ) -> Pheromone:
        """Create a new validated pheromone with an auto-generated ID."""
        ph = cls(
            pheromone_id=pheromone_id or f"ph-{uuid.uuid4().hex[:16]}",
            kind=kind,
            scope=scope,
            summary=summary,
            evidence=evidence,
            author_cid=author_cid,
            worktree_id=worktree_id,
            created_at=time.time() if created_at is None else float(created_at),
            ttl_seconds=float(ttl_seconds),
            strength=float(strength),
            access_count=0,
            superseded_by=None,
            tags=tuple(tags),
        )
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="create",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.create",
            before="uncreated",
            after=f"kind:{ph.kind}",
            receipt_id=ph.pheromone_id,
            effective=True,
        )
        return ph

    @property
    def expires_at(self) -> float:
        return self.created_at + self.ttl_seconds

    def is_expired(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        return ts >= self.expires_at

    def effective_strength(
        self,
        now: float | None = None,
        *,
        decay_lambda: float = DEFAULT_DECAY_LAMBDA,
        reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    ) -> float:
        """Compute FadeMem access-reinforced exponential decay strength.

        Returns 0.0 when superseded or expired.
        """
        if self.superseded_by is not None:
            val = 0.0
            changed = True
            reason = "superseded"
        else:
            ts = time.time() if now is None else float(now)
            if ts >= self.expires_at:
                val = 0.0
                changed = True
                reason = "expired"
            else:
                dt = max(0.0, ts - self.created_at)
                if dt == 0.0:
                    val = self.strength
                    changed = False
                    reason = "zero_dt"
                else:
                    denom = 1.0 + max(0.0, reinforce_alpha) * math.log(1.0 + self.access_count)
                    decayed = self.strength * math.exp(-(max(0.0, decay_lambda) * dt) / denom)
                    val = _clamp_strength(decayed)
                    changed = True
                    reason = "decayed"
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="effective_strength",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.effective_strength",
            before=f"{self.strength:.6f}",
            after=f"{val:.6f}",
            receipt_id=f"decay:{self.pheromone_id}:{val:.6f}",
            effective=changed,
            detail={"reason": reason},
        )
        return val

    def reinforce(
        self,
        *,
        now: float | None = None,
        ttl_seconds: float | None = None,
        strength_boost: float = 0.0,
    ) -> Pheromone:
        """Return a reinforced copy with incremented access_count and refreshed TTL."""
        ts = time.time() if now is None else float(now)
        refresh_window = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if refresh_window <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {refresh_window!r}")
        new_ttl = max(self.ttl_seconds, max(0.0, ts - self.created_at) + refresh_window)
        updated = replace(
            self,
            access_count=self.access_count + 1,
            ttl_seconds=new_ttl,
            strength=_clamp_strength(self.strength + float(strength_boost)),
        )
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="reinforce",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.reinforce",
            before=f"access:{self.access_count}",
            after=f"access:{updated.access_count}",
            receipt_id=f"reinforce:{self.pheromone_id}:{updated.access_count}",
            effective=True,
        )
        return updated

    def supersede(self, new_id: str) -> Pheromone:
        """Return a copy marked superseded by ``new_id``."""
        target = str(new_id).strip()
        if not target:
            raise ValueError("new_id must be non-empty")
        updated = replace(self, superseded_by=target)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="supersede",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.supersede",
            before="active",
            after=f"superseded:{target}",
            receipt_id=f"supersede:{self.pheromone_id}:{target}",
            effective=True,
        )
        return updated

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pheromone_id": self.pheromone_id,
            "kind": self.kind,
            "scope": self.scope,
            "summary": self.summary,
            "evidence": self.evidence,
            "author_cid": self.author_cid,
            "worktree_id": self.worktree_id,
            "created_at": self.created_at,
            "ttl_seconds": self.ttl_seconds,
            "strength": self.strength,
            "access_count": self.access_count,
            "superseded_by": self.superseded_by,
            "tags": list(self.tags),
        }
        if now is not None:
            payload["effective_strength"] = round(self.effective_strength(now), 6)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Pheromone:
        ph = cls(
            pheromone_id=str(data["pheromone_id"]),
            kind=data["kind"],
            scope=str(data["scope"]),
            summary=str(data["summary"]),
            evidence=data.get("evidence"),
            author_cid=str(data.get("author_cid", "")),
            worktree_id=str(data.get("worktree_id", "")),
            created_at=float(data["created_at"]),
            ttl_seconds=float(data.get("ttl_seconds", DEFAULT_TTL_SECONDS)),
            strength=float(data.get("strength", 1.0)),
            access_count=int(data.get("access_count", 0)),
            superseded_by=data.get("superseded_by"),
            tags=tuple(data.get("tags", ())),
        )
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="from_dict",
            consumer_id="fractalpus.memory_cone_injector",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.from_dict",
            before="raw_dict",
            after=f"kind:{ph.kind}",
            receipt_id=ph.pheromone_id,
            effective=True,
        )
        return ph
