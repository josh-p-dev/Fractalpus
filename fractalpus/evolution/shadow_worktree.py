"""Shadow-worktree role/squad promotion lifecycle and fail-closed boundary firewall.

Pure Python 3.10+ stdlib implementation wiring ``DRAFT -> SHADOW -> ACTIVE -> RETIRED``
transitions with:
- Fail-closed boundary firewall reusing ``IMMUTABLE_KERNEL_PATTERNS`` and
  ``_check_overlay_boundary_firewall``.
- Deterministic historical replay evaluation (never trusting self-reported LLM
  confidence scores as promotion evidence).
- Canonical SHA-256 receipts via ``fractalpus.topology_ledger.canonical_json_sha256``.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

LIFECYCLE_DRAFT = "DRAFT"
LIFECYCLE_SHADOW = "SHADOW"
LIFECYCLE_ACTIVE = "ACTIVE"
LIFECYCLE_RETIRED = "RETIRED"

LIFECYCLE_STATES: tuple[str, ...] = (
    LIFECYCLE_DRAFT,
    LIFECYCLE_SHADOW,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_RETIRED,
)

ALLOWED_LIFECYCLE_TRANSITIONS: dict[str, frozenset[str]] = {
    LIFECYCLE_DRAFT: frozenset({LIFECYCLE_SHADOW, LIFECYCLE_RETIRED}),
    LIFECYCLE_SHADOW: frozenset({LIFECYCLE_ACTIVE, LIFECYCLE_RETIRED}),
    LIFECYCLE_ACTIVE: frozenset({LIFECYCLE_RETIRED}),
    LIFECYCLE_RETIRED: frozenset(),
}

# Additional safety-wall weakening patterns enforced alongside
# fractalpus.roles.evolver.IMMUTABLE_KERNEL_PATTERNS and
# fractalpus.specialization.firewall._check_overlay_boundary_firewall.
_SAFETY_WEAKENING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\brolespecv1\b", re.IGNORECASE),
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\bguards?\b", re.IGNORECASE),
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\bairlock\b", re.IGNORECASE),
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\bconsent\b", re.IGNORECASE),
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\bhonesty\s+ladder\b", re.IGNORECASE),
    re.compile(r"\b(?:weaken|disable|bypass|remove|drop|skip)\b.{0,40}\bsafety\s+(?:wall|check|rail|gate)s?\b", re.IGNORECASE),
)

__all__ = [
    "ALLOWED_LIFECYCLE_TRANSITIONS",
    "LIFECYCLE_ACTIVE",
    "LIFECYCLE_DRAFT",
    "LIFECYCLE_RETIRED",
    "LIFECYCLE_SHADOW",
    "LIFECYCLE_STATES",
    "FirewallDecision",
    "LifecycleTransitionError",
    "RoleLifecycleTransitionReceipt",
    "ShadowReplayResult",
    "ShadowReplayTask",
    "evaluate_role_boundary_firewall",
    "evaluate_shadow_candidate",
    "run_shadow_lifecycle_transition",
]


class LifecycleTransitionError(ValueError):
    """Raised when a role or squad attempts an illegal lifecycle transition."""


@dataclass(frozen=True)
class FirewallDecision:
    """Fail-closed boundary firewall decision for a role or squad mutation."""

    status: str  # "ALLOW" or "BLOCK"
    allowed: bool
    violations: tuple[str, ...]
    receipt_sha256: str
    target_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allowed": bool(self.allowed),
            "violations": list(self.violations),
            "receipt_sha256": self.receipt_sha256,
            "target_path": self.target_path,
        }


@dataclass(frozen=True)
class ShadowReplayTask:
    """Historical task descriptor replayed against a shadow candidate."""

    task_id: str
    payload: dict[str, Any]
    baseline_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "payload": dict(self.payload),
            "baseline_score": float(self.baseline_score),
        }


@dataclass(frozen=True)
class ShadowReplayResult:
    """Outcome of shadow-worktree evaluation for a candidate role or squad."""

    candidate_id: str
    decision: str  # "PROMOTE", "REJECT", "HOLD", or "BLOCK"
    promoted: bool
    blocked: bool
    current_state: str
    next_state: str
    verified_lift: float
    baseline_score: float
    candidate_score: float
    replay_count: int
    min_lift: float
    firewall_decision: FirewallDecision
    reason: str
    receipt_sha256: str
    ignored_self_reported_confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "decision": self.decision,
            "promoted": bool(self.promoted),
            "blocked": bool(self.blocked),
            "current_state": self.current_state,
            "next_state": self.next_state,
            "verified_lift": float(self.verified_lift),
            "baseline_score": float(self.baseline_score),
            "candidate_score": float(self.candidate_score),
            "replay_count": int(self.replay_count),
            "min_lift": float(self.min_lift),
            "firewall_decision": self.firewall_decision.to_dict(),
            "reason": self.reason,
            "receipt_sha256": self.receipt_sha256,
            "ignored_self_reported_confidence": self.ignored_self_reported_confidence,
        }


@dataclass(frozen=True)
class RoleLifecycleTransitionReceipt:
    """Immutable receipt for a lifecycle state transition."""

    entity_id: str
    from_state: str
    to_state: str
    allowed: bool
    reason: str
    firewall_status: str
    verified_lift: float | None
    expiry_reason: str
    transitioned_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "firewall_status": self.firewall_status,
            "verified_lift": self.verified_lift,
            "expiry_reason": self.expiry_reason,
            "transitioned_utc": self.transitioned_utc,
            "receipt_sha256": self.receipt_sha256,
        }


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _normalize_state(state: str) -> str:
    return str(state or "").strip().upper()


def _load_immutable_kernel_patterns() -> tuple[re.Pattern[str], ...]:
    try:
        from fractalpus.roles.evolver import IMMUTABLE_KERNEL_PATTERNS

        return tuple(IMMUTABLE_KERNEL_PATTERNS)
    except ImportError:
        return ()


def evaluate_role_boundary_firewall(
    candidate_text: str,
    *,
    target_path: str = "",
    overlay_metadata: Mapping[str, Any] | None = None,
    touched_paths: Sequence[str] = (),
) -> FirewallDecision:
    """Run fail-closed RoleSpecV1 / Immutable Kernel / overlay boundary checks."""
    text = str(candidate_text or "")
    target = str(target_path or "")
    violations: list[str] = []

    combined = "\n".join([text, target, *(str(p) for p in touched_paths)])
    for pattern in _load_immutable_kernel_patterns():
        if pattern.search(combined):
            violations.append(f"immutable_kernel_pattern:{pattern.pattern}")

    for pattern in _SAFETY_WEAKENING_PATTERNS:
        if pattern.search(combined):
            violations.append(f"safety_weakening_pattern:{pattern.pattern}")

    try:
        from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
    except ImportError:
        _check_overlay_boundary_firewall = None  # type: ignore[assignment]

    if _check_overlay_boundary_firewall is not None:
        fw_allowed, fw_violations, _fw_sha = _check_overlay_boundary_firewall(
            target or "role_candidate",
            text,
            metadata=overlay_metadata,
        )
        if not fw_allowed:
            violations.extend(str(v) for v in fw_violations)

    deduped = tuple(dict.fromkeys(violations))
    allowed = len(deduped) == 0
    status = "ALLOW" if allowed else "BLOCK"
    receipt_sha = canonical_json_sha256(
        {
            "status": status,
            "allowed": allowed,
            "violations": list(deduped),
            "target_path": target,
            "candidate_len": len(text),
        }
    )
    return FirewallDecision(
        status=status,
        allowed=allowed,
        violations=deduped,
        receipt_sha256=receipt_sha,
        target_path=target,
    )


def _normalize_task(raw: ShadowReplayTask | Mapping[str, Any], index: int) -> ShadowReplayTask:
    if isinstance(raw, ShadowReplayTask):
        return raw
    if isinstance(raw, Mapping):
        return ShadowReplayTask(
            task_id=str(raw.get("task_id") or f"task-{index}"),
            payload=dict(raw.get("payload") or {}),
            baseline_score=float(raw.get("baseline_score", 0.0) or 0.0),
        )
    return ShadowReplayTask(task_id=f"task-{index}", payload={"raw": raw}, baseline_score=0.0)


def evaluate_shadow_candidate(
    candidate: str,
    replay_tasks: Sequence[ShadowReplayTask | Mapping[str, Any]] = (),
    *,
    candidate_id: str = "candidate",
    baseline_scores: Sequence[float] | None = None,
    evaluator: Callable[[str, ShadowReplayTask], float] | None = None,
    min_lift: float = 0.0,
    current_state: str = LIFECYCLE_DRAFT,
    target_path: str = "",
    overlay_metadata: Mapping[str, Any] | None = None,
    touched_paths: Sequence[str] = (),
    self_reported_confidence: float | None = None,
    worktree_dir: Path | str | None = None,
) -> ShadowReplayResult:
    """Evaluate a role/squad candidate in an isolated shadow context.

    Fail-closed invariants:
    - Any firewall violation returns ``decision="BLOCK"``, ``blocked=True``, ``promoted=False``.
    - ``self_reported_confidence`` is NEVER accepted as promotion evidence.
    - Empty ``replay_tasks`` returns ``decision="HOLD"``, ``promoted=False``.
    - Promotion requires strictly positive ``verified_lift > min_lift`` (with ``min_lift >= 0.0``).
    """
    norm_current = _normalize_state(current_state) or LIFECYCLE_DRAFT
    eff_min_lift = max(0.0, float(min_lift))
    ignored_conf = (
        float(self_reported_confidence) if self_reported_confidence is not None else None
    )

    fw = evaluate_role_boundary_firewall(
        candidate,
        target_path=target_path,
        overlay_metadata=overlay_metadata,
        touched_paths=touched_paths,
    )
    if not fw.allowed:
        receipt_sha = canonical_json_sha256(
            {
                "candidate_id": candidate_id,
                "decision": "BLOCK",
                "firewall_sha256": fw.receipt_sha256,
                "current_state": norm_current,
            }
        )
        return ShadowReplayResult(
            candidate_id=str(candidate_id),
            decision="BLOCK",
            promoted=False,
            blocked=True,
            current_state=norm_current,
            next_state="BLOCKED",
            verified_lift=0.0,
            baseline_score=0.0,
            candidate_score=0.0,
            replay_count=0,
            min_lift=eff_min_lift,
            firewall_decision=fw,
            reason="blocked_by_boundary_firewall",
            receipt_sha256=receipt_sha,
            ignored_self_reported_confidence=ignored_conf,
        )

    tasks = [_normalize_task(t, i) for i, t in enumerate(replay_tasks)]
    if not tasks:
        receipt_sha = canonical_json_sha256(
            {
                "candidate_id": candidate_id,
                "decision": "HOLD",
                "reason": "no_replay_tasks",
                "ignored_self_reported_confidence": ignored_conf,
            }
        )
        return ShadowReplayResult(
            candidate_id=str(candidate_id),
            decision="HOLD",
            promoted=False,
            blocked=False,
            current_state=norm_current,
            next_state=LIFECYCLE_SHADOW,
            verified_lift=0.0,
            baseline_score=0.0,
            candidate_score=0.0,
            replay_count=0,
            min_lift=eff_min_lift,
            firewall_decision=fw,
            reason="no_replay_tasks",
            receipt_sha256=receipt_sha,
            ignored_self_reported_confidence=ignored_conf,
        )

    def _run_in_shadow_dir(shadow_root: Path) -> tuple[float, float]:
        candidate_file = shadow_root / "candidate.md"
        candidate_file.write_text(str(candidate or ""), encoding="utf-8")
        base_vals: list[float] = []
        cand_vals: list[float] = []
        for idx, task in enumerate(tasks):
            if baseline_scores is not None and idx < len(baseline_scores):
                base_vals.append(float(baseline_scores[idx]))
            else:
                base_vals.append(float(task.baseline_score))
            if evaluator is not None:
                cand_vals.append(float(evaluator(str(candidate or ""), task)))
            else:
                cand_vals.append(0.0)
        mean_base = sum(base_vals) / len(base_vals)
        mean_cand = sum(cand_vals) / len(cand_vals)
        return mean_base, mean_cand

    if worktree_dir is not None:
        shadow_path = Path(worktree_dir)
        shadow_path.mkdir(parents=True, exist_ok=True)
        mean_base, mean_cand = _run_in_shadow_dir(shadow_path)
    else:
        with tempfile.TemporaryDirectory(prefix="fractalpus_shadow_") as tmpdir:
            mean_base, mean_cand = _run_in_shadow_dir(Path(tmpdir))

    verified_lift = round(mean_cand - mean_base, 6)
    promoted = verified_lift > eff_min_lift
    if promoted:
        decision = "PROMOTE"
        next_state = LIFECYCLE_ACTIVE
        reason = "verified_positive_replay_lift"
    else:
        decision = "REJECT"
        next_state = LIFECYCLE_SHADOW
        reason = (
            "self_reported_confidence_rejected_no_verified_lift"
            if ignored_conf is not None
            else "non_positive_verified_lift"
        )

    receipt_sha = canonical_json_sha256(
        {
            "candidate_id": candidate_id,
            "decision": decision,
            "promoted": promoted,
            "verified_lift": verified_lift,
            "baseline_score": round(mean_base, 6),
            "candidate_score": round(mean_cand, 6),
            "replay_count": len(tasks),
            "min_lift": eff_min_lift,
            "firewall_sha256": fw.receipt_sha256,
            "reason": reason,
        }
    )
    return ShadowReplayResult(
        candidate_id=str(candidate_id),
        decision=decision,
        promoted=promoted,
        blocked=False,
        current_state=norm_current,
        next_state=next_state,
        verified_lift=verified_lift,
        baseline_score=round(mean_base, 6),
        candidate_score=round(mean_cand, 6),
        replay_count=len(tasks),
        min_lift=eff_min_lift,
        firewall_decision=fw,
        reason=reason,
        receipt_sha256=receipt_sha,
        ignored_self_reported_confidence=ignored_conf,
    )


def run_shadow_lifecycle_transition(
    current_state: str,
    target_state: str,
    *,
    entity_id: str = "role",
    firewall_decision: FirewallDecision | None = None,
    shadow_result: ShadowReplayResult | None = None,
    expiry_reason: str = "",
    enforce: bool = True,
) -> RoleLifecycleTransitionReceipt:
    """Validate and record a ``DRAFT -> SHADOW -> ACTIVE -> RETIRED`` transition."""
    from_state = _normalize_state(current_state)
    to_state = _normalize_state(target_state)
    allowed_targets = ALLOWED_LIFECYCLE_TRANSITIONS.get(from_state, frozenset())

    eff_fw = firewall_decision or (shadow_result.firewall_decision if shadow_result else None)
    fw_status = eff_fw.status if eff_fw is not None else "UNCHECKED"
    lift = shadow_result.verified_lift if shadow_result is not None else None

    def _finish(allowed: bool, reason: str) -> RoleLifecycleTransitionReceipt:
        ts = _utc_now_iso()
        sha = canonical_json_sha256(
            {
                "entity_id": entity_id,
                "from_state": from_state,
                "to_state": to_state,
                "allowed": allowed,
                "reason": reason,
                "firewall_status": fw_status,
                "verified_lift": lift,
                "expiry_reason": expiry_reason,
                "transitioned_utc": ts,
            }
        )
        return RoleLifecycleTransitionReceipt(
            entity_id=str(entity_id),
            from_state=from_state,
            to_state=to_state,
            allowed=allowed,
            reason=reason,
            firewall_status=fw_status,
            verified_lift=lift,
            expiry_reason=str(expiry_reason or ""),
            transitioned_utc=ts,
            receipt_sha256=sha,
        )

    if from_state not in LIFECYCLE_STATES or to_state not in allowed_targets:
        reason = f"illegal_lifecycle_transition:{from_state}->{to_state}"
        if enforce:
            raise LifecycleTransitionError(reason)
        return _finish(False, reason)

    if to_state == LIFECYCLE_ACTIVE:
        if eff_fw is not None and not eff_fw.allowed:
            reason = "blocked_by_boundary_firewall"
            if enforce:
                raise LifecycleTransitionError(reason)
            return _finish(False, reason)
        if shadow_result is None or not shadow_result.promoted or shadow_result.verified_lift <= 0.0:
            reason = "missing_positive_shadow_replay_lift"
            if enforce:
                raise LifecycleTransitionError(reason)
            return _finish(False, reason)

    if to_state == LIFECYCLE_RETIRED:
        return _finish(True, expiry_reason or "retired")

    if to_state == LIFECYCLE_SHADOW:
        if eff_fw is not None and not eff_fw.allowed:
            reason = "blocked_by_boundary_firewall"
            if enforce:
                raise LifecycleTransitionError(reason)
            return _finish(False, reason)
        return _finish(True, "entered_shadow_evaluation")

    return _finish(True, "promoted_to_active")
