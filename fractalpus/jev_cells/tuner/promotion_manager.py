"""Content-addressed SHA-256 shadow-canary pack promotion & atomic N-1 rollback."""

from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from .node_eval_harness import BlindedEvalResult


def compute_pack_hash(pack: Mapping[str, Any]) -> str:
    """Return deterministic SHA-256 content address for a Jev pack."""
    canonical = json.dumps(
        pack,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class PromotionRecord:
    """Immutable ledger entry for a promotion, rejection, or rollback."""

    action: str
    from_hash: str | None
    to_hash: str
    reason: str
    timestamp: float = field(default_factory=time.time)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PromotionDecision:
    """Outcome of evaluating a shadow-canary candidate against non-regression gates."""

    promoted: bool
    active_hash: str
    candidate_hash: str
    reason: str
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted": self.promoted,
            "active_hash": self.active_hash,
            "candidate_hash": self.candidate_hash,
            "reason": self.reason,
            "violations": list(self.violations),
        }


class PromotionManager:
    """Content-addressed SHA-256 shadow-canary promotion & N-1 rollback manager."""

    def __init__(
        self,
        initial_pack: Mapping[str, Any],
        *,
        ledger_path: Path | str | None = None,
        max_hallucination_rate: float = 0.05,
    ) -> None:
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._max_hallucination_rate = max(0.0, min(1.0, float(max_hallucination_rate)))
        initial_copy = copy.deepcopy(dict(initial_pack))
        initial_hash = compute_pack_hash(initial_copy)
        self._packs_by_hash: dict[str, dict[str, Any]] = {initial_hash: initial_copy}
        self._active_stack: list[str] = [initial_hash]
        self._shadow_candidates: dict[str, dict[str, Any]] = {}
        self._history: list[PromotionRecord] = []
        self._record_event(
            PromotionRecord(
                action="initialize",
                from_hash=None,
                to_hash=initial_hash,
                reason="Initial active pack registered.",
            )
        )

    @property
    def active_hash(self) -> str:
        return self._active_stack[-1]

    @property
    def active_pack(self) -> dict[str, Any]:
        return copy.deepcopy(self._packs_by_hash[self.active_hash])

    @property
    def history(self) -> tuple[PromotionRecord, ...]:
        return tuple(self._history)

    def _record_event(self, record: PromotionRecord) -> None:
        self._history.append(record)
        if self._ledger_path is not None:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            with self._ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def register_shadow_canary(self, candidate_pack: Mapping[str, Any]) -> str:
        """Stage a candidate pack in the shadow-canary slot and return its SHA-256 hash."""
        cand_copy = copy.deepcopy(dict(candidate_pack))
        cand_hash = compute_pack_hash(cand_copy)
        self._shadow_candidates[cand_hash] = cand_copy
        self._packs_by_hash[cand_hash] = cand_copy
        return cand_hash

    def evaluate_and_promote(
        self,
        candidate_pack: Mapping[str, Any],
        eval_result: BlindedEvalResult,
    ) -> PromotionDecision:
        """Promote candidate iff holdout improves AND zero target-absent hallucination regression."""
        cand_hash = self.register_shadow_canary(candidate_pack)
        prev_hash = self.active_hash
        violations: list[str] = []

        if not eval_result.holdout_improved:
            violations.append("holdout_no_improvement_or_regression")
        if eval_result.candidate_brier > eval_result.baseline_brier + 1e-9:
            violations.append("brier_regression")
        if not eval_result.zero_hallucination_regression:
            violations.append("target_absent_hallucination_regression")
        if eval_result.candidate_target_absent_hallucination_rate > self._max_hallucination_rate + 1e-9:
            violations.append("target_absent_hallucination_above_ceiling")

        if violations:
            reason = f"Rejected shadow-canary {cand_hash[:12]}: {', '.join(violations)}"
            self._record_event(
                PromotionRecord(
                    action="reject",
                    from_hash=prev_hash,
                    to_hash=cand_hash,
                    reason=reason,
                    metrics=eval_result.to_dict(),
                )
            )
            return PromotionDecision(
                promoted=False,
                active_hash=prev_hash,
                candidate_hash=cand_hash,
                reason=reason,
                violations=tuple(violations),
            )

        self._active_stack.append(cand_hash)
        reason = f"Promoted shadow-canary {cand_hash[:12]} over {prev_hash[:12]}."
        self._record_event(
            PromotionRecord(
                action="promote",
                from_hash=prev_hash,
                to_hash=cand_hash,
                reason=reason,
                metrics=eval_result.to_dict(),
            )
        )
        return PromotionDecision(
            promoted=True,
            active_hash=cand_hash,
            candidate_hash=cand_hash,
            reason=reason,
            violations=(),
        )

    def rollback(self, *, reason: str = "atomic_n_minus_1_rollback") -> PromotionRecord:
        """Atomically roll back to the previous (N-1) active pack hash."""
        if len(self._active_stack) < 2:
            raise RuntimeError("Cannot rollback: no previous pack version exists.")
        failed_hash = self._active_stack.pop()
        restored_hash = self._active_stack[-1]
        rec = PromotionRecord(
            action="rollback",
            from_hash=failed_hash,
            to_hash=restored_hash,
            reason=reason,
        )
        self._record_event(rec)
        return rec
