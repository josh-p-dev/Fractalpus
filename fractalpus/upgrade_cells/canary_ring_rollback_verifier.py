"""Multi-ring canary upgrade rollback and monotonic epoch convergence verifier (GN-3 #9171).

Verifies staged canary-ring upgrade promotion (``canary -> early -> general``),
enforces strict monotonic epoch progression (fail-closed on regressions or
invalid epoch types), halts downstream promotion on post-upgrade parity
failures via ``CanaryRingController``, and executes deterministic rollbacks
emitting canonical ``SHA-384`` verification receipts.

Pure Python 3.10+ stdlib runtime. Zero invented concurrency/cohort ceilings.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.canary_ring_controller import (
    DEFAULT_ADVANCE_MIN_PASS_RATE,
    DEFAULT_COHORT_RATIOS,
    DEFAULT_PAUSE_FAILURE_THRESHOLD,
    RING_ORDER,
    CanaryRingController,
    PauseFailureReceipt,
    RingEvaluationResult,
    compute_cohort_target_count,
)

SCHEMA_VERSION: str = "1.0"
_SHA384_HEX_LEN: int = 96


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_non_negative_epoch(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int (not bool), got {value!r}")
    return value


def verify_epoch_monotonic(current_epoch: Any, candidate_epoch: Any) -> bool:
    """Return ``True`` iff both epochs are non-negative ints and ``candidate_epoch >= current_epoch``.

    Rejects booleans, non-integers, negative numbers, and downgrades fail-closed.
    """
    if isinstance(current_epoch, bool) or not isinstance(current_epoch, int) or current_epoch < 0:
        return False
    if isinstance(candidate_epoch, bool) or not isinstance(candidate_epoch, int) or candidate_epoch < 0:
        return False
    return candidate_epoch >= current_epoch


def compute_receipt_sha384(payload: Mapping[str, Any]) -> str:
    """Compute canonical ``SHA-384`` hex digest over *payload* excluding ``receipt_sha384``."""
    body = {k: v for k, v in payload.items() if k != "receipt_sha384"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


@dataclass(frozen=True)
class RingRollbackAction:
    """Deterministic rollback record emitted when a ring reverts to baseline."""

    ring: str
    from_epoch: int
    to_epoch: int
    from_version: str
    to_version: str
    rolled_back_hosts: int
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ring": self.ring,
            "from_epoch": self.from_epoch,
            "to_epoch": self.to_epoch,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "rolled_back_hosts": self.rolled_back_hosts,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RingRollbackAction:
        return cls(
            ring=str(data["ring"]),
            from_epoch=int(data["from_epoch"]),
            to_epoch=int(data["to_epoch"]),
            from_version=str(data["from_version"]),
            to_version=str(data["to_version"]),
            rolled_back_hosts=int(data["rolled_back_hosts"]),
            reason=str(data["reason"]),
            timestamp_utc=str(data["timestamp_utc"]),
        )


@dataclass(frozen=True)
class RingStageResult:
    """Verification outcome for a single canary ring stage."""

    ring: str
    target_count: int
    passed_count: int
    failed_count: int
    failure_rate: float
    pass_rate: float
    promoted: bool
    halted: bool
    rolled_back: bool
    epoch_after: int
    version_after: str
    controller_state: str
    reason: str
    failure_receipt: PauseFailureReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ring": self.ring,
            "target_count": self.target_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "failure_rate": self.failure_rate,
            "pass_rate": self.pass_rate,
            "promoted": self.promoted,
            "halted": self.halted,
            "rolled_back": self.rolled_back,
            "epoch_after": self.epoch_after,
            "version_after": self.version_after,
            "controller_state": self.controller_state,
            "reason": self.reason,
            "failure_receipt": (
                self.failure_receipt.to_dict() if self.failure_receipt is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RingStageResult:
        raw_failure = data.get("failure_receipt")
        return cls(
            ring=str(data["ring"]),
            target_count=int(data["target_count"]),
            passed_count=int(data["passed_count"]),
            failed_count=int(data["failed_count"]),
            failure_rate=float(data["failure_rate"]),
            pass_rate=float(data["pass_rate"]),
            promoted=bool(data["promoted"]),
            halted=bool(data["halted"]),
            rolled_back=bool(data["rolled_back"]),
            epoch_after=int(data["epoch_after"]),
            version_after=str(data["version_after"]),
            controller_state=str(data["controller_state"]),
            reason=str(data["reason"]),
            failure_receipt=(
                PauseFailureReceipt.from_dict(raw_failure) if raw_failure is not None else None
            ),
        )


@dataclass(frozen=True)
class RingRollbackVerificationReceipt:
    """Canonical signed verification receipt for a multi-ring canary upgrade run."""

    schema_version: str
    ok: bool
    converged: bool
    halted_at_ring: str | None
    rollback_triggered: bool
    epoch_regression_rejected: bool
    baseline_epoch: int
    baseline_version: str
    target_epoch: Any
    target_version: str
    fleet_size: int
    stages: tuple[RingStageResult, ...]
    rollback_actions: tuple[RingRollbackAction, ...]
    final_ring_epochs: dict[str, int]
    final_ring_versions: dict[str, str]
    controller_state: str
    reason: str
    timestamp_utc: str
    receipt_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "converged": self.converged,
            "halted_at_ring": self.halted_at_ring,
            "rollback_triggered": self.rollback_triggered,
            "epoch_regression_rejected": self.epoch_regression_rejected,
            "baseline_epoch": self.baseline_epoch,
            "baseline_version": self.baseline_version,
            "target_epoch": self.target_epoch,
            "target_version": self.target_version,
            "fleet_size": self.fleet_size,
            "stages": [stage.to_dict() for stage in self.stages],
            "rollback_actions": [action.to_dict() for action in self.rollback_actions],
            "final_ring_epochs": dict(self.final_ring_epochs),
            "final_ring_versions": dict(self.final_ring_versions),
            "controller_state": self.controller_state,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
            "receipt_sha384": self.receipt_sha384,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RingRollbackVerificationReceipt:
        return cls(
            schema_version=str(data["schema_version"]),
            ok=bool(data["ok"]),
            converged=bool(data["converged"]),
            halted_at_ring=(
                str(data["halted_at_ring"]) if data.get("halted_at_ring") is not None else None
            ),
            rollback_triggered=bool(data["rollback_triggered"]),
            epoch_regression_rejected=bool(data["epoch_regression_rejected"]),
            baseline_epoch=int(data["baseline_epoch"]),
            baseline_version=str(data["baseline_version"]),
            target_epoch=data["target_epoch"],
            target_version=str(data["target_version"]),
            fleet_size=int(data["fleet_size"]),
            stages=tuple(RingStageResult.from_dict(item) for item in data["stages"]),
            rollback_actions=tuple(
                RingRollbackAction.from_dict(item) for item in data["rollback_actions"]
            ),
            final_ring_epochs={str(k): int(v) for k, v in data["final_ring_epochs"].items()},
            final_ring_versions={str(k): str(v) for k, v in data["final_ring_versions"].items()},
            controller_state=str(data["controller_state"]),
            reason=str(data["reason"]),
            timestamp_utc=str(data["timestamp_utc"]),
            receipt_sha384=str(data["receipt_sha384"]),
        )

    def verify_integrity(self) -> bool:
        """Verify canonical ``SHA-384`` integrity using constant-time comparison."""
        return verify_receipt_integrity(self)


def verify_receipt_integrity(
    receipt: Mapping[str, Any] | RingRollbackVerificationReceipt,
) -> bool:
    """Verify the ``receipt_sha384`` digest in constant time."""
    payload = receipt.to_dict() if isinstance(receipt, RingRollbackVerificationReceipt) else receipt
    if not isinstance(payload, Mapping):
        return False
    digest = payload.get("receipt_sha384")
    if not isinstance(digest, str) or len(digest) != _SHA384_HEX_LEN:
        return False
    expected = compute_receipt_sha384(payload)
    return hmac.compare_digest(digest, expected)


def _build_signed_receipt(
    *,
    ok: bool,
    converged: bool,
    halted_at_ring: str | None,
    rollback_triggered: bool,
    epoch_regression_rejected: bool,
    baseline_epoch: int,
    baseline_version: str,
    target_epoch: Any,
    target_version: str,
    fleet_size: int,
    stages: Sequence[RingStageResult],
    rollback_actions: Sequence[RingRollbackAction],
    final_ring_epochs: Mapping[str, int],
    final_ring_versions: Mapping[str, str],
    controller_state: str,
    reason: str,
    timestamp_utc: str | None = None,
) -> RingRollbackVerificationReceipt:
    ts = timestamp_utc if timestamp_utc else _utc_now_iso()
    unsigned = RingRollbackVerificationReceipt(
        schema_version=SCHEMA_VERSION,
        ok=ok,
        converged=converged,
        halted_at_ring=halted_at_ring,
        rollback_triggered=rollback_triggered,
        epoch_regression_rejected=epoch_regression_rejected,
        baseline_epoch=baseline_epoch,
        baseline_version=baseline_version,
        target_epoch=target_epoch,
        target_version=target_version,
        fleet_size=fleet_size,
        stages=tuple(stages),
        rollback_actions=tuple(rollback_actions),
        final_ring_epochs=dict(final_ring_epochs),
        final_ring_versions=dict(final_ring_versions),
        controller_state=controller_state,
        reason=reason,
        timestamp_utc=ts,
        receipt_sha384="",
    )
    digest = compute_receipt_sha384(unsigned.to_dict())
    return RingRollbackVerificationReceipt(
        schema_version=unsigned.schema_version,
        ok=unsigned.ok,
        converged=unsigned.converged,
        halted_at_ring=unsigned.halted_at_ring,
        rollback_triggered=unsigned.rollback_triggered,
        epoch_regression_rejected=unsigned.epoch_regression_rejected,
        baseline_epoch=unsigned.baseline_epoch,
        baseline_version=unsigned.baseline_version,
        target_epoch=unsigned.target_epoch,
        target_version=unsigned.target_version,
        fleet_size=unsigned.fleet_size,
        stages=unsigned.stages,
        rollback_actions=unsigned.rollback_actions,
        final_ring_epochs=unsigned.final_ring_epochs,
        final_ring_versions=unsigned.final_ring_versions,
        controller_state=unsigned.controller_state,
        reason=unsigned.reason,
        timestamp_utc=unsigned.timestamp_utc,
        receipt_sha384=digest,
    )


class CanaryRingRollbackVerifier:
    """Orchestrates staged canary-ring upgrades, monotonic epoch checks, and rollbacks."""

    def __init__(
        self,
        *,
        fleet_size: int,
        cohort_ratios: Mapping[str, float] | None = None,
        pause_failure_threshold: float = DEFAULT_PAUSE_FAILURE_THRESHOLD,
        advance_min_pass_rate: float = DEFAULT_ADVANCE_MIN_PASS_RATE,
        baseline_epoch: int = 1,
        baseline_version: str = "0.0.0",
        state_path: Path | str | None = None,
    ) -> None:
        self.baseline_epoch = _validate_non_negative_epoch(baseline_epoch, "baseline_epoch")
        if not isinstance(baseline_version, str) or not baseline_version.strip():
            raise ValueError("baseline_version must be a non-empty string")
        self.baseline_version = baseline_version.strip()
        self.cohort_ratios = dict(DEFAULT_COHORT_RATIOS if cohort_ratios is None else cohort_ratios)
        self.controller = CanaryRingController(
            fleet_size=fleet_size,
            cohort_ratios=self.cohort_ratios,
            pause_failure_threshold=pause_failure_threshold,
            advance_min_pass_rate=advance_min_pass_rate,
            state_path=state_path,
        )
        self.fleet_size = self.controller.state.fleet_size

    def _resolve_ring_outcomes(
        self,
        ring: str,
        target_count: int,
        *,
        ring_outcomes: Mapping[str, Sequence[bool]] | None = None,
        parity_probe: Callable[[str, int, str], Sequence[bool]] | None = None,
    ) -> list[bool]:
        if parity_probe is not None:
            raw = list(parity_probe(ring, target_count, f"{ring}:{target_count}"))
            return [bool(item) for item in raw]
        if ring_outcomes is not None and ring in ring_outcomes:
            return [bool(item) for item in ring_outcomes[ring]]
        return [True] * target_count

    def run_staged_upgrade(
        self,
        *,
        target_epoch: Any,
        target_version: str,
        ring_outcomes: Mapping[str, Sequence[bool]] | None = None,
        parity_probe: Callable[[str, int, str], Sequence[bool]] | None = None,
    ) -> RingRollbackVerificationReceipt:
        """Execute a staged ``canary -> early -> general`` upgrade with rollback on failure."""
        ring_epochs = {ring: self.baseline_epoch for ring in RING_ORDER}
        ring_versions = {ring: self.baseline_version for ring in RING_ORDER}
        stages: list[RingStageResult] = []
        rollback_actions: list[RingRollbackAction] = []

        # Fail-closed monotonic epoch check before advancing any ring.
        if not verify_epoch_monotonic(self.baseline_epoch, target_epoch):
            reason = (
                f"epoch regression or invalid target_epoch rejected fail-closed: "
                f"baseline_epoch={self.baseline_epoch}, target_epoch={target_epoch!r}"
            )
            self.controller.pause(reason, ring=self.controller.state.active_ring)
            return _build_signed_receipt(
                ok=False,
                converged=False,
                halted_at_ring=self.controller.state.active_ring,
                rollback_triggered=False,
                epoch_regression_rejected=True,
                baseline_epoch=self.baseline_epoch,
                baseline_version=self.baseline_version,
                target_epoch=target_epoch,
                target_version=str(target_version),
                fleet_size=self.fleet_size,
                stages=stages,
                rollback_actions=rollback_actions,
                final_ring_epochs=ring_epochs,
                final_ring_versions=ring_versions,
                controller_state=self.controller.state.state,
                reason=reason,
            )

        valid_target_epoch = int(target_epoch)
        clean_target_version = str(target_version).strip() or self.baseline_version
        halted_at_ring: str | None = None
        rollback_triggered = False

        for ring in RING_ORDER:
            target_count = compute_cohort_target_count(
                self.fleet_size, ring, self.cohort_ratios
            )
            outcomes = self._resolve_ring_outcomes(
                ring,
                target_count,
                ring_outcomes=ring_outcomes,
                parity_probe=parity_probe,
            )
            for idx, ok in enumerate(outcomes):
                self.controller.record_receipt(
                    ring,
                    ok=ok,
                    receipt_id=f"{ring}-e{valid_target_epoch}-{idx}",
                    version=clean_target_version,
                    host_id=f"{ring}-host-{idx}",
                    error="" if ok else f"parity failure in ring {ring!r} host {idx}",
                )

            eval_result: RingEvaluationResult = self.controller.evaluate_and_advance()
            ring_failed = (
                eval_result.state == "PAUSED"
                or (ring == "canary" and not eval_result.advanced)
                or (ring == "early" and not eval_result.advanced)
                or (ring == "general" and eval_result.state != "COMPLETE")
            )

            if ring_failed:
                halted_at_ring = ring
                rollback_triggered = True
                if eval_result.state != "PAUSED":
                    failure_receipt = self.controller.pause(
                        eval_result.reason,
                        ring=ring,
                        failure_rate=eval_result.failure_rate,
                        failed_count=eval_result.failed_count,
                        total_count=eval_result.total_count,
                    )
                else:
                    failure_receipt = eval_result.failure_receipt

                # Roll back the affected ring deterministically to baseline without wedging prior healthy rings.
                rb_ts = _utc_now_iso()
                rollback_actions.append(
                    RingRollbackAction(
                        ring=ring,
                        from_epoch=valid_target_epoch,
                        to_epoch=self.baseline_epoch,
                        from_version=clean_target_version,
                        to_version=self.baseline_version,
                        rolled_back_hosts=eval_result.total_count,
                        reason=eval_result.reason,
                        timestamp_utc=rb_ts,
                    )
                )
                ring_epochs[ring] = self.baseline_epoch
                ring_versions[ring] = self.baseline_version
                stages.append(
                    RingStageResult(
                        ring=ring,
                        target_count=target_count,
                        passed_count=eval_result.passed_count,
                        failed_count=eval_result.failed_count,
                        failure_rate=eval_result.failure_rate,
                        pass_rate=eval_result.pass_rate,
                        promoted=False,
                        halted=True,
                        rolled_back=True,
                        epoch_after=self.baseline_epoch,
                        version_after=self.baseline_version,
                        controller_state=self.controller.state.state,
                        reason=eval_result.reason,
                        failure_receipt=failure_receipt,
                    )
                )
                break

            ring_epochs[ring] = valid_target_epoch
            ring_versions[ring] = clean_target_version
            stages.append(
                RingStageResult(
                    ring=ring,
                    target_count=target_count,
                    passed_count=eval_result.passed_count,
                    failed_count=eval_result.failed_count,
                    failure_rate=eval_result.failure_rate,
                    pass_rate=eval_result.pass_rate,
                    promoted=True,
                    halted=False,
                    rolled_back=False,
                    epoch_after=valid_target_epoch,
                    version_after=clean_target_version,
                    controller_state=self.controller.state.state,
                    reason=eval_result.reason,
                    failure_receipt=None,
                )
            )

        converged = (
            not rollback_triggered
            and halted_at_ring is None
            and self.controller.state.state == "COMPLETE"
        )
        reason = (
            f"all rings converged to epoch={valid_target_epoch} version={clean_target_version}"
            if converged
            else f"halted and rolled back at ring={halted_at_ring!r}: {stages[-1].reason}"
        )
        return _build_signed_receipt(
            ok=converged,
            converged=converged,
            halted_at_ring=halted_at_ring,
            rollback_triggered=rollback_triggered,
            epoch_regression_rejected=False,
            baseline_epoch=self.baseline_epoch,
            baseline_version=self.baseline_version,
            target_epoch=valid_target_epoch,
            target_version=clean_target_version,
            fleet_size=self.fleet_size,
            stages=stages,
            rollback_actions=rollback_actions,
            final_ring_epochs=ring_epochs,
            final_ring_versions=ring_versions,
            controller_state=self.controller.state.state,
            reason=reason,
        )


def verify_multi_ring_canary_rollback(
    *,
    fleet_size: int,
    target_epoch: Any,
    target_version: str,
    baseline_epoch: int = 1,
    baseline_version: str = "0.0.0",
    cohort_ratios: Mapping[str, float] | None = None,
    pause_failure_threshold: float = DEFAULT_PAUSE_FAILURE_THRESHOLD,
    advance_min_pass_rate: float = DEFAULT_ADVANCE_MIN_PASS_RATE,
    ring_outcomes: Mapping[str, Sequence[bool]] | None = None,
    parity_probe: Callable[[str, int, str], Sequence[bool]] | None = None,
    state_path: Path | str | None = None,
) -> RingRollbackVerificationReceipt:
    """Convenience wrapper running ``CanaryRingRollbackVerifier.run_staged_upgrade``."""
    verifier = CanaryRingRollbackVerifier(
        fleet_size=fleet_size,
        cohort_ratios=cohort_ratios,
        pause_failure_threshold=pause_failure_threshold,
        advance_min_pass_rate=advance_min_pass_rate,
        baseline_epoch=baseline_epoch,
        baseline_version=baseline_version,
        state_path=state_path,
    )
    return verifier.run_staged_upgrade(
        target_epoch=target_epoch,
        target_version=target_version,
        ring_outcomes=ring_outcomes,
        parity_probe=parity_probe,
    )
