"""Task-agnostic incumbent ratchet and clock-budget promotion guard.

Provides fail-closed promotion evaluation, atomic temp-file + ``os.replace``
swaps, versioned backup archiving with manifest JSON, and rollback support.
Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

_VALID_DIRECTIONS = frozenset({"higher_is_better", "lower_is_better"})
_BACKUP_MANIFEST_RE = re.compile(
    r"^incumbent_seq_(\d{6})_([0-9a-f]{8})\.manifest\.json$"
)


class ClockBudgetPhase(str, Enum):
    """Execution phase derived from remaining wall-clock budget."""

    NORMAL = "normal"
    SAFE_SWAP_LOCK = "safe_swap_lock"
    FINAL_VERIFICATION = "final_verification"


@dataclass(frozen=True)
class ClockBudgetStatus:
    """Snapshot of wall-clock budget state and active guard flags."""

    total_budget_s: float
    elapsed_s: float
    remaining_s: float
    remaining_fraction: float
    phase: str
    safe_swap_lock_active: bool
    final_verification_active: bool
    safe_swap_lock_fraction: float = 0.15
    final_verification_window_s: float = 180.0


@dataclass
class PromotionDecision:
    """Result of evaluating or applying an incumbent promotion/rollback."""

    promoted: bool
    reason: str
    direction: str
    incumbent_metric: float | None
    candidate_metric: float | None
    clock_phase: str
    safe_swap_lock_active: bool
    final_verification_active: bool
    backup_path: str | None = None
    backup_manifest_path: str | None = None
    incumbent_seq: int | None = None
    verification_digest: str | None = None
    errors: list[str] = field(default_factory=list)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_mapping(payload: Mapping[str, Any] | None) -> str | None:
    if payload is None:
        return None
    return _sha256_bytes(_canonical_json_bytes(payload))


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(target, encoded)


def evaluate_clock_budget(
    total_budget_s: float,
    elapsed_s: float,
    *,
    safe_swap_lock_fraction: float = 0.15,
    final_verification_window_s: float = 180.0,
) -> ClockBudgetStatus:
    """Compute wall-clock budget phase and lock flags.

    Raises ``ValueError`` for invalid, negative, or non-finite inputs.
    Checks ``final_verification`` before ``safe_swap_lock``.
    """
    if not _is_finite_number(total_budget_s) or float(total_budget_s) <= 0.0:
        raise ValueError("total_budget_s must be a finite number > 0")
    if not _is_finite_number(elapsed_s) or float(elapsed_s) < 0.0:
        raise ValueError("elapsed_s must be a finite number >= 0")
    if (
        not _is_finite_number(safe_swap_lock_fraction)
        or float(safe_swap_lock_fraction) < 0.0
        or float(safe_swap_lock_fraction) > 1.0
    ):
        raise ValueError("safe_swap_lock_fraction must be a finite number in [0, 1]")
    if (
        not _is_finite_number(final_verification_window_s)
        or float(final_verification_window_s) < 0.0
    ):
        raise ValueError("final_verification_window_s must be a finite number >= 0")

    total = float(total_budget_s)
    elapsed = float(elapsed_s)
    lock_frac = float(safe_swap_lock_fraction)
    final_win = float(final_verification_window_s)

    remaining_s = max(0.0, total - elapsed)
    remaining_fraction = remaining_s / total

    final_verification_active = remaining_s <= final_win
    safe_swap_lock_active = remaining_fraction <= lock_frac

    if final_verification_active:
        phase = ClockBudgetPhase.FINAL_VERIFICATION.value
    elif safe_swap_lock_active:
        phase = ClockBudgetPhase.SAFE_SWAP_LOCK.value
    else:
        phase = ClockBudgetPhase.NORMAL.value

    return ClockBudgetStatus(
        total_budget_s=total,
        elapsed_s=elapsed,
        remaining_s=remaining_s,
        remaining_fraction=remaining_fraction,
        phase=phase,
        safe_swap_lock_active=safe_swap_lock_active,
        final_verification_active=final_verification_active,
        safe_swap_lock_fraction=lock_frac,
        final_verification_window_s=final_win,
    )


def evaluate_promotion(
    *,
    incumbent_metric: float | None,
    candidate_metric: float,
    direction: str = "higher_is_better",
    correctness_passed: bool,
    anti_monkey_paw_passed: bool,
    clock_status: ClockBudgetStatus | None = None,
    verified_safe_swap: bool = False,
    is_rollback: bool = False,
    verification_receipt: Mapping[str, Any] | None = None,
    reason: str = "",
) -> PromotionDecision:
    """Evaluate whether a candidate may replace the current incumbent.

    Fails closed on invalid direction, non-finite metrics, ties/regressions,
    failed correctness or anti-monkey-paw gates, or clock-budget locks.
    """
    errors: list[str] = []
    clock_phase = (
        clock_status.phase
        if clock_status is not None
        else ClockBudgetPhase.NORMAL.value
    )
    safe_swap_lock_active = (
        clock_status.safe_swap_lock_active if clock_status is not None else False
    )
    final_verification_active = (
        clock_status.final_verification_active if clock_status is not None else False
    )

    verification_digest = _sha256_mapping(verification_receipt)

    if direction not in _VALID_DIRECTIONS:
        errors.append("INVALID_DIRECTION")

    valid_candidate = _is_finite_number(candidate_metric)
    cand_val = float(candidate_metric) if valid_candidate else None
    if not valid_candidate:
        errors.append("INVALID_CANDIDATE_METRIC")

    inc_val: float | None = None
    if incumbent_metric is not None:
        if not _is_finite_number(incumbent_metric):
            errors.append("INVALID_INCUMBENT_METRIC")
        else:
            inc_val = float(incumbent_metric)

    if correctness_passed is not True:
        errors.append("CORRECTNESS_CHECK_FAILED")

    if anti_monkey_paw_passed is not True:
        errors.append("ANTI_MONKEY_PAW_FAILED")

    if not is_rollback:
        if final_verification_active:
            errors.append("FINAL_VERIFICATION_LOCK_ACTIVE")
        elif safe_swap_lock_active and verified_safe_swap is not True:
            errors.append("SAFE_SWAP_LOCK_REQUIRES_VERIFIED_SWAP")

    if (
        direction in _VALID_DIRECTIONS
        and cand_val is not None
        and inc_val is not None
        and not is_rollback
    ):
        improved = (
            cand_val > inc_val
            if direction == "higher_is_better"
            else cand_val < inc_val
        )
        if not improved:
            if cand_val == inc_val:
                errors.append("METRIC_TIE_REJECTED")
            else:
                errors.append("METRIC_REGRESSION_REJECTED")

    deduped_errors = list(dict.fromkeys(errors))
    promoted = len(deduped_errors) == 0

    final_reason = reason.strip()
    if not final_reason:
        if promoted:
            final_reason = (
                "rollback_approved" if is_rollback else "promotion_approved"
            )
        else:
            final_reason = ";".join(deduped_errors)

    return PromotionDecision(
        promoted=promoted,
        reason=final_reason,
        direction=direction,
        incumbent_metric=inc_val,
        candidate_metric=cand_val,
        clock_phase=clock_phase,
        safe_swap_lock_active=safe_swap_lock_active,
        final_verification_active=final_verification_active,
        verification_digest=verification_digest,
        errors=deduped_errors,
    )


class IncumbentRatchet:
    """Manages an incumbent file with atomic swaps, versioned backups, and rollback."""

    def __init__(
        self,
        incumbent_path: Path,
        archive_dir: Path,
        direction: str = "higher_is_better",
    ) -> None:
        if direction not in _VALID_DIRECTIONS:
            raise ValueError(
                f"direction must be one of {sorted(_VALID_DIRECTIONS)}, got {direction!r}"
            )
        self.incumbent_path = Path(incumbent_path)
        self.archive_dir = Path(archive_dir)
        self.direction = direction
        self._state_path = self.archive_dir / "incumbent_state.json"

    def _load_state(self) -> dict[str, Any]:
        if not self._state_path.is_file():
            return {"seq": 0, "metric": None, "content_sha256": None}
        try:
            loaded = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"seq": 0, "metric": None, "content_sha256": None}
        if not isinstance(loaded, dict):
            return {"seq": 0, "metric": None, "content_sha256": None}
        return loaded

    def _next_seq(self, state: Mapping[str, Any]) -> int:
        seq = int(state.get("seq") or 0)
        for item in self.list_backups():
            seq = max(seq, int(item.get("seq") or 0))
        return seq + 1

    def list_backups(self) -> list[dict[str, Any]]:
        """List archived incumbent backup manifests sorted by ascending ``seq``."""
        if not self.archive_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in self.archive_dir.iterdir():
            if not path.is_file():
                continue
            match = _BACKUP_MANIFEST_RE.match(path.name)
            if not match:
                continue
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(loaded, dict):
                loaded.setdefault("manifest_path", str(path))
                entries.append(loaded)
        entries.sort(key=lambda item: int(item.get("seq") or 0))
        return entries

    def promote(
        self,
        candidate_path: Path,
        candidate_metric: float,
        *,
        correctness_passed: bool,
        anti_monkey_paw_passed: bool,
        verification_receipt: Mapping[str, Any] | None = None,
        clock_status: ClockBudgetStatus | None = None,
        verified_safe_swap: bool = False,
        reason: str = "",
    ) -> PromotionDecision:
        """Evaluate and atomically promote ``candidate_path`` to ``incumbent_path``."""
        state = self._load_state()
        incumbent_metric = state.get("metric")
        if incumbent_metric is not None and not _is_finite_number(incumbent_metric):
            incumbent_metric = None
        elif incumbent_metric is not None:
            incumbent_metric = float(incumbent_metric)

        decision = evaluate_promotion(
            incumbent_metric=incumbent_metric,
            candidate_metric=candidate_metric,
            direction=self.direction,
            correctness_passed=correctness_passed,
            anti_monkey_paw_passed=anti_monkey_paw_passed,
            clock_status=clock_status,
            verified_safe_swap=verified_safe_swap,
            is_rollback=False,
            verification_receipt=verification_receipt,
            reason=reason,
        )
        if not decision.promoted:
            return decision

        cand_path = Path(candidate_path)
        if not cand_path.is_file():
            decision.promoted = False
            decision.errors.append("CANDIDATE_FILE_MISSING")
            decision.reason = "CANDIDATE_FILE_MISSING"
            return decision

        cand_bytes = cand_path.read_bytes()
        cand_sha = _sha256_bytes(cand_bytes)
        seq = self._next_seq(state)
        digest8 = cand_sha[:8]
        timestamp_utc = datetime.now(timezone.utc).isoformat()

        self.archive_dir.mkdir(parents=True, exist_ok=True)
        backup_path = self.archive_dir / f"incumbent_seq_{seq:06d}_{digest8}.bak"
        manifest_path = (
            self.archive_dir / f"incumbent_seq_{seq:06d}_{digest8}.manifest.json"
        )

        manifest: dict[str, Any] = {
            "seq": seq,
            "timestamp_utc": timestamp_utc,
            "incumbent_path": str(self.incumbent_path),
            "backup_path": str(backup_path),
            "manifest_path": str(manifest_path),
            "direction": self.direction,
            "previous_metric": incumbent_metric,
            "metric": float(candidate_metric),
            "content_sha256": cand_sha,
            "verification_digest": decision.verification_digest,
            "clock_phase": decision.clock_phase,
            "reason": decision.reason,
        }

        _atomic_write_bytes(backup_path, cand_bytes)
        _atomic_write_json(manifest_path, manifest)
        _atomic_write_bytes(self.incumbent_path, cand_bytes)
        _atomic_write_json(
            self._state_path,
            {
                "seq": seq,
                "metric": float(candidate_metric),
                "content_sha256": cand_sha,
                "backup_path": str(backup_path),
                "manifest_path": str(manifest_path),
                "timestamp_utc": timestamp_utc,
            },
        )

        decision.backup_path = str(backup_path)
        decision.backup_manifest_path = str(manifest_path)
        decision.incumbent_seq = seq
        return decision

    def rollback(self, target_seq: int | None = None) -> PromotionDecision:
        """Atomically restore the specified archived version (or latest backup)."""
        backups = self.list_backups()
        if not backups:
            return PromotionDecision(
                promoted=False,
                reason="NO_BACKUPS_AVAILABLE",
                direction=self.direction,
                incumbent_metric=None,
                candidate_metric=None,
                clock_phase=ClockBudgetPhase.NORMAL.value,
                safe_swap_lock_active=False,
                final_verification_active=False,
                errors=["NO_BACKUPS_AVAILABLE"],
            )

        selected: dict[str, Any] | None = None
        if target_seq is None:
            selected = backups[-1]
        else:
            for item in backups:
                if int(item.get("seq") or 0) == int(target_seq):
                    selected = item
                    break

        if selected is None:
            return PromotionDecision(
                promoted=False,
                reason=f"BACKUP_SEQ_NOT_FOUND:{target_seq}",
                direction=self.direction,
                incumbent_metric=None,
                candidate_metric=None,
                clock_phase=ClockBudgetPhase.NORMAL.value,
                safe_swap_lock_active=False,
                final_verification_active=False,
                errors=["BACKUP_SEQ_NOT_FOUND"],
            )

        backup_path = Path(str(selected.get("backup_path") or ""))
        if not backup_path.is_file():
            return PromotionDecision(
                promoted=False,
                reason="BACKUP_FILE_MISSING",
                direction=self.direction,
                incumbent_metric=None,
                candidate_metric=None,
                clock_phase=ClockBudgetPhase.NORMAL.value,
                safe_swap_lock_active=False,
                final_verification_active=False,
                errors=["BACKUP_FILE_MISSING"],
            )

        backup_bytes = backup_path.read_bytes()
        restored_sha = _sha256_bytes(backup_bytes)
        expected_sha = str(selected.get("content_sha256") or "")
        if expected_sha and restored_sha != expected_sha:
            return PromotionDecision(
                promoted=False,
                reason="BACKUP_SHA256_MISMATCH",
                direction=self.direction,
                incumbent_metric=None,
                candidate_metric=None,
                clock_phase=ClockBudgetPhase.NORMAL.value,
                safe_swap_lock_active=False,
                final_verification_active=False,
                errors=["BACKUP_SHA256_MISMATCH"],
            )

        state = self._load_state()
        prev_metric = state.get("metric")
        prev_val = float(prev_metric) if _is_finite_number(prev_metric) else None
        restored_metric = selected.get("metric")
        restored_val = (
            float(restored_metric) if _is_finite_number(restored_metric) else None
        )
        restored_seq = int(selected.get("seq") or 0)
        manifest_path = selected.get("manifest_path")

        _atomic_write_bytes(self.incumbent_path, backup_bytes)
        _atomic_write_json(
            self._state_path,
            {
                "seq": restored_seq,
                "metric": restored_val,
                "content_sha256": restored_sha,
                "backup_path": str(backup_path),
                "manifest_path": str(manifest_path) if manifest_path else None,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
        )

        return PromotionDecision(
            promoted=True,
            reason=f"rolled_back_to_seq_{restored_seq}",
            direction=self.direction,
            incumbent_metric=prev_val,
            candidate_metric=restored_val,
            clock_phase=ClockBudgetPhase.NORMAL.value,
            safe_swap_lock_active=False,
            final_verification_active=False,
            backup_path=str(backup_path),
            backup_manifest_path=str(manifest_path) if manifest_path else None,
            incumbent_seq=restored_seq,
            verification_digest=selected.get("verification_digest"),
            errors=[],
        )
