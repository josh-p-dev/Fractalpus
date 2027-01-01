"""Pheromone data model, FadeMem adaptive decay, and privacy guard.

Pure Python stdlib implementation for cross-worktree stigmergic discovery.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.stigmergic_board.privacy import (
    SECRET_PATTERNS,
    LeakageError,
    PrivacyViolationError,
    _emit_stigmergy_decision_effect,
    sanitize_public_text,
    validate_no_secrets,
)

_ORGAN_ID = "fractalpus.stigmergic_board.pheromone"

__all__ = [
    "DEFAULT_DECAY_LAMBDA",
    "DEFAULT_REINFORCE_ALPHA",
    "DEFAULT_TTL_SECONDS",
    "SECRET_PATTERNS",
    "VALID_PHEROMONE_KINDS",
    "LeakageError",
    "Pheromone",
    "PheromoneKind",
    "PheromoneTriageResult",
    "PrivacyViolationError",
    "compute_decay_s0",
    "convert_repel_to_fix",
    "normalize_scope",
    "resolve_stigmergy_s0_binary",
    "sanitize_public_text",
    "triage_repel_pheromone",
    "validate_no_secrets",
]

PheromoneKind = Literal["repel", "attract", "claim"]
VALID_PHEROMONE_KINDS: frozenset[str] = frozenset({"repel", "attract", "claim"})

DEFAULT_TTL_SECONDS: float = 3600.0
DEFAULT_DECAY_LAMBDA: float = 0.0005
DEFAULT_REINFORCE_ALPHA: float = 1.0

_STIGMERGY_S0_BIN_ENV: str = "FRACTALPUS_STIGMERGY_S0_BIN"
_NATIVE_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_STIGMERGY_S0_REL_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/stigmergy_s0/target/release",
    "fractalpus-native/stigmergy_s0/target/debug",
)
_PLUGIN_ROOT: Path = Path(__file__).resolve().parents[2]
_WIN32_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _stigmergy_s0_filenames() -> tuple[str, ...]:
    if os.name == "nt":
        return ("stigmergy_s0.exe", "stigmergy_s0")
    return ("stigmergy_s0", "stigmergy_s0.exe")


def resolve_stigmergy_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the compiled Pure-Blood S0 ``stigmergy_s0`` binary, or return ``None``."""
    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return None

    env_override = os.environ.get(_STIGMERGY_S0_BIN_ENV)
    if env_override is not None:
        stripped = env_override.strip()
        if not stripped:
            return None
        candidate = Path(stripped).expanduser()
        if candidate.is_file():
            try:
                return candidate.resolve()
            except OSError:
                return candidate
        return None

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        for rel_dir in _STIGMERGY_S0_REL_CANDIDATES:
            for filename in _stigmergy_s0_filenames():
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    return None


def _validate_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _validate_decay_inputs(
    strength: float,
    created_at: float,
    ttl_seconds: float,
    now: float,
    decay_lambda: float,
    reinforce_alpha: float,
) -> tuple[float, float, float, float, float, float]:
    s = _validate_finite(strength, "strength")
    if s < 0.0:
        raise ValueError(f"strength must be >= 0, got {strength!r}")
    c = _validate_finite(created_at, "created_at")
    t = _validate_finite(ttl_seconds, "ttl_seconds")
    if t <= 0.0:
        raise ValueError(f"ttl_seconds must be > 0, got {ttl_seconds!r}")
    n = _validate_finite(now, "now")
    dl = _validate_finite(decay_lambda, "decay_lambda")
    if dl < 0.0:
        raise ValueError(f"decay_lambda must be >= 0, got {decay_lambda!r}")
    ra = _validate_finite(reinforce_alpha, "reinforce_alpha")
    if ra < 0.0:
        raise ValueError(f"reinforce_alpha must be >= 0, got {reinforce_alpha!r}")
    return s, c, t, n, dl, ra


def _compute_decay_python(
    strength: float,
    created_at: float,
    ttl_seconds: float,
    access_count: int,
    now: float,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    superseded: bool = False,
) -> tuple[float, str]:
    """Pure-Python FadeMem access-reinforced exponential decay calculation."""
    s, c, t, n, dl, ra = _validate_decay_inputs(
        strength=strength,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        now=now,
        decay_lambda=decay_lambda,
        reinforce_alpha=reinforce_alpha,
    )
    if superseded:
        return 0.0, "superseded"
    if n >= c + t:
        return 0.0, "expired"
    s_bound = min(1.0, s)
    dt = max(0.0, n - c)
    if dt == 0.0:
        return s_bound, "zero_dt"
    denom = 1.0 + ra * math.log1p(max(0, int(access_count)))
    exponent = (dl * dt) / denom
    if not math.isfinite(exponent) or exponent > 709.0:
        return 0.0, "decayed"
    decayed = s_bound * math.exp(-exponent)
    return max(0.0, min(s_bound, _clamp_strength(decayed))), "decayed"


def compute_decay_s0(
    strength: float,
    created_at: float,
    ttl_seconds: float,
    access_count: int,
    now: float,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    superseded: bool = False,
    *,
    repo_root: str | Path | None = None,
    timeout_s: float = 2.0,
) -> tuple[float, str, str]:
    """Compute FadeMem decay via Blood S0 binary when available, else Python fallback.

    Returns ``(effective_strength, reason, engine)`` where ``engine`` is
    ``"blood_s0"`` or ``"python_fallback"``.
    """
    s, c, t, n, dl, ra = _validate_decay_inputs(
        strength=strength,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        now=now,
        decay_lambda=decay_lambda,
        reinforce_alpha=reinforce_alpha,
    )
    s_bound = min(1.0, s)
    bin_path = resolve_stigmergy_s0_binary(repo_root=repo_root)
    if bin_path is not None:
        cmd = [
            str(bin_path),
            "decay",
            repr(s),
            repr(c),
            repr(t),
            str(max(0, int(access_count))),
            repr(n),
            repr(dl),
            repr(ra),
            "true" if superseded else "false",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                shell=False,
                check=False,
                timeout=timeout_s,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if (
                    isinstance(data, dict)
                    and data.get("ok") is True
                    and "effective_strength" in data
                    and isinstance(data.get("reason"), str)
                    and data["reason"]
                ):
                    eff = max(0.0, min(s_bound, _clamp_strength(float(data["effective_strength"]))))
                    return eff, data["reason"], "blood_s0"
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    eff, reason = _compute_decay_python(
        strength=s,
        created_at=c,
        ttl_seconds=t,
        access_count=int(access_count),
        now=n,
        decay_lambda=dl,
        reinforce_alpha=ra,
        superseded=bool(superseded),
    )
    return eff, reason, "python_fallback"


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


def _utc_iso_from_epoch(ts: float) -> str:
    """Format a Unix epoch timestamp as an ISO-8601 UTC string with trailing ``Z``."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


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
        created_at = _validate_finite(self.created_at, "created_at")
        object.__setattr__(self, "created_at", created_at)
        ttl_seconds = _validate_finite(self.ttl_seconds, "ttl_seconds")
        if ttl_seconds <= 0.0:
            raise ValueError(f"ttl_seconds must be positive, got {self.ttl_seconds!r}")
        object.__setattr__(self, "ttl_seconds", ttl_seconds)
        strength = _validate_finite(self.strength, "strength")
        if strength < 0.0:
            raise ValueError(f"strength must be >= 0, got {self.strength!r}")
        object.__setattr__(self, "strength", _clamp_strength(strength))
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
        ts = time.time() if now is None else _validate_finite(now, "now")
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
        ts = time.time() if now is None else _validate_finite(now, "now")
        val, reason, engine = compute_decay_s0(
            strength=self.strength,
            created_at=self.created_at,
            ttl_seconds=self.ttl_seconds,
            access_count=self.access_count,
            now=ts,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
            superseded=self.superseded_by is not None,
        )
        changed = reason != "zero_dt"
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="effective_strength",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.effective_strength",
            before=f"{self.strength:.6f}",
            after=f"{val:.6f}",
            receipt_id=f"decay:{self.pheromone_id}:{val:.6f}",
            effective=changed,
            detail={"reason": reason, "engine": engine},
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
        if self.superseded_by is not None:
            raise ValueError(
                f"cannot reinforce superseded pheromone {self.pheromone_id!r} (superseded_by={self.superseded_by!r})"
            )
        ts = time.time() if now is None else _validate_finite(now, "now")
        refresh_window = (
            self.ttl_seconds
            if ttl_seconds is None
            else _validate_finite(ttl_seconds, "ttl_seconds")
        )
        if refresh_window <= 0.0:
            raise ValueError(f"ttl_seconds must be positive, got {refresh_window!r}")
        boost = _validate_finite(strength_boost, "strength_boost")
        new_ttl = max(self.ttl_seconds, max(0.0, ts - self.created_at) + refresh_window)
        updated = replace(
            self,
            access_count=self.access_count + 1,
            ttl_seconds=new_ttl,
            strength=_clamp_strength(self.strength + boost),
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

    def convert_repel_to_fix(
        self,
        *,
        fix_summary: str,
        evidence: str | None = None,
        author_cid: str = "",
        worktree_id: str = "",
        ttl_seconds: float | None = None,
        strength: float = 1.0,
        tags: tuple[str, ...] | list[str] = (),
        created_at: float | None = None,
        pheromone_id: str | None = None,
    ) -> tuple[Pheromone, Pheromone]:
        """Convert a resolved ``repel`` pheromone into a verified ``attract`` fix pheromone.

        Returns ``(superseded_repel, fix_attract)`` preserving provenance via
        ``superseded_by``, linked tags, and evidence.
        """
        if self.kind != "repel":
            raise ValueError(
                f"convert_repel_to_fix requires kind='repel', got {self.kind!r}"
            )
        if self.superseded_by is not None:
            raise ValueError(
                f"repel pheromone {self.pheromone_id!r} is already superseded by {self.superseded_by!r}"
            )
        clean_summary = str(fix_summary).strip()
        if not clean_summary:
            raise ValueError("fix_summary must be non-empty")
        provenance_token = f"resolved_from:{self.pheromone_id}"
        raw_evidence = str(evidence).strip() if evidence is not None else ""
        if raw_evidence and provenance_token not in raw_evidence:
            combined_evidence = f"{raw_evidence} ({provenance_token})"
        elif raw_evidence:
            combined_evidence = raw_evidence
        else:
            combined_evidence = provenance_token
        merged_tags = (*self.tags, "resolved-repel", f"fixes:{self.pheromone_id}", *tags)
        fix_attract = Pheromone.create(
            kind="attract",
            scope=self.scope,
            summary=clean_summary,
            evidence=combined_evidence,
            author_cid=author_cid or self.author_cid,
            worktree_id=worktree_id or self.worktree_id,
            ttl_seconds=self.ttl_seconds if ttl_seconds is None else ttl_seconds,
            strength=strength,
            tags=merged_tags,
            created_at=created_at,
            pheromone_id=pheromone_id,
        )
        superseded_repel = self.supersede(fix_attract.pheromone_id)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="convert_repel_to_fix",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/pheromone.py:Pheromone.convert_repel_to_fix",
            before=f"repel:{self.pheromone_id}",
            after=f"attract:{fix_attract.pheromone_id}",
            receipt_id=f"convert:{self.pheromone_id}:{fix_attract.pheromone_id}",
            effective=True,
        )
        return superseded_repel, fix_attract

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
            "valid_from_utc": _utc_iso_from_epoch(self.created_at),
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


def convert_repel_to_fix(
    pheromone: Pheromone,
    *,
    fix_summary: str,
    evidence: str | None = None,
    author_cid: str = "",
    worktree_id: str = "",
    ttl_seconds: float | None = None,
    strength: float = 1.0,
    tags: tuple[str, ...] | list[str] = (),
    created_at: float | None = None,
    pheromone_id: str | None = None,
) -> tuple[Pheromone, Pheromone]:
    """Module-level wrapper for :meth:`Pheromone.convert_repel_to_fix`."""
    return pheromone.convert_repel_to_fix(
        fix_summary=fix_summary,
        evidence=evidence,
        author_cid=author_cid,
        worktree_id=worktree_id,
        ttl_seconds=ttl_seconds,
        strength=strength,
        tags=tags,
        created_at=created_at,
        pheromone_id=pheromone_id,
    )


@dataclass(frozen=True, slots=True)
class PheromoneTriageResult:
    """Result of 3-gear (S0 + S1 + S2) repel pheromone triage."""

    action: Literal["keep", "decay", "convert_to_fix", "escalate"]
    gear_used: Literal["S0", "S1", "S2"]
    confidence: float
    reason: str
    superseded_repel: Pheromone | None = None
    fix_pheromone: Pheromone | None = None
    escalation_model: str | None = None


def triage_repel_pheromone(
    pheromone: Pheromone,
    *,
    now: float | None = None,
    s1_gate: Callable[[Pheromone, dict[str, Any]], dict[str, Any]] | None = None,
    s2_reasoner: Callable[[Pheromone, dict[str, Any]], dict[str, Any]] | None = None,
    s1_confidence_threshold: float = 0.75,
    escalation_model: str | None = None,
) -> PheromoneTriageResult:
    """Composable 3-gear triage for ``repel`` pheromones.

    Follows the ``depot://library/ci-failure-triage`` pattern:
    - S0 (deterministic): validates kind and handles already-superseded/expired repels.
    - S1 (calibrated gating hook): evaluates confidence-gated disposition.
    - S2 (reasoning/healing hook): invoked when S1 is unavailable, uncertain, or escalates.
    """
    if pheromone.kind != "repel":
        raise ValueError(
            f"triage_repel_pheromone requires kind='repel', got {pheromone.kind!r}"
        )
    ts = time.time() if now is None else _validate_finite(now, "now")
    threshold = _clamp_strength(_validate_finite(s1_confidence_threshold, "s1_confidence_threshold"))

    if pheromone.superseded_by is not None:
        return PheromoneTriageResult(
            action="decay",
            gear_used="S0",
            confidence=1.0,
            reason="already_superseded",
        )
    if pheromone.is_expired(ts):
        return PheromoneTriageResult(
            action="decay",
            gear_used="S0",
            confidence=1.0,
            reason="expired",
        )

    eff = pheromone.effective_strength(ts)
    context: dict[str, Any] = {
        "now": ts,
        "effective_strength": eff,
        "scope": pheromone.scope,
        "access_count": pheromone.access_count,
        "tags": list(pheromone.tags),
    }

    if s1_gate is not None:
        s1_out = s1_gate(pheromone, context)
        s1_action = str(s1_out.get("action", "escalate")).strip()
        s1_conf = _clamp_strength(_validate_finite(float(s1_out.get("confidence", 0.0)), "confidence"))
        s1_reason = str(s1_out.get("reason", "s1_evaluated")).strip() or "s1_evaluated"
        if s1_conf >= threshold and s1_action in ("keep", "decay", "convert_to_fix"):
            if s1_action == "convert_to_fix":
                fix_summary = str(s1_out.get("fix_summary", "")).strip()
                if fix_summary:
                    sup, fix = pheromone.convert_repel_to_fix(
                        fix_summary=fix_summary,
                        evidence=s1_out.get("evidence"),
                        created_at=ts,
                    )
                    return PheromoneTriageResult(
                        action="convert_to_fix",
                        gear_used="S1",
                        confidence=s1_conf,
                        reason=s1_reason,
                        superseded_repel=sup,
                        fix_pheromone=fix,
                    )
            else:
                return PheromoneTriageResult(
                    action=s1_action,  # type: ignore[arg-type]
                    gear_used="S1",
                    confidence=s1_conf,
                    reason=s1_reason,
                )

    if s2_reasoner is not None:
        s2_out = s2_reasoner(pheromone, context)
        s2_action = str(s2_out.get("action", "keep")).strip()
        s2_conf = _clamp_strength(_validate_finite(float(s2_out.get("confidence", 0.85)), "confidence"))
        s2_reason = str(s2_out.get("reason", "s2_reasoned")).strip() or "s2_reasoned"
        if s2_action == "convert_to_fix":
            fix_summary = str(s2_out.get("fix_summary", "")).strip()
            if fix_summary:
                sup, fix = pheromone.convert_repel_to_fix(
                    fix_summary=fix_summary,
                    evidence=s2_out.get("evidence"),
                    created_at=ts,
                )
                return PheromoneTriageResult(
                    action="convert_to_fix",
                    gear_used="S2",
                    confidence=s2_conf,
                    reason=s2_reason,
                    superseded_repel=sup,
                    fix_pheromone=fix,
                    escalation_model=escalation_model,
                )
        if s2_action in ("keep", "decay", "escalate"):
            return PheromoneTriageResult(
                action=s2_action,  # type: ignore[arg-type]
                gear_used="S2",
                confidence=s2_conf,
                reason=s2_reason,
                escalation_model=escalation_model,
            )

    return PheromoneTriageResult(
        action="escalate",
        gear_used="S0",
        confidence=0.0,
        reason="requires_s1_s2_triage",
        escalation_model=escalation_model,
    )
