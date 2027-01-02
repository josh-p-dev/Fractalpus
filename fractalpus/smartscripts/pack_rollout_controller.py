"""Staged SmartScript Pack Canary Rollout & Automatic Lockfile Rollback Controller.

Manages ``CANARY -> PROMOTED | ROLLED_BACK`` transitions for Depot pack rollouts,
atomically updating ``depot.lock.json`` digests and emitting rollback/promotion
receipts via ``fractalpus.fs_atomic``.

Pure Python 3.10+ stdlib only; zero import-time side effects; zero invented caps.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json
from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts_cells.canary_rollback_gate import (
    DEFAULT_ERROR_RATE_THRESHOLD,
    DEFAULT_LATENCY_REGRESSION_FACTOR,
    DEFAULT_MIN_PASS_RATE,
    DEFAULT_MIN_SAMPLES,
    CanaryGateDecision,
    evaluate_canary_receipts,
)

__all__ = [
    "PACK_ROLLOUT_STATES",
    "CanaryGateDecision",
    "PackRolloutController",
    "PackRolloutError",
    "PackRolloutRecord",
    "RolloutReceipt",
    "compute_rollback_cooldown_s",
    "evaluate_canary_receipts",
    "evaluate_pack_canary_receipt_gate",
    "evaluate_pack_canary_rollout",
]

STATE_CANARY = "CANARY"
STATE_PROMOTED = "PROMOTED"
STATE_ROLLED_BACK = "ROLLED_BACK"
PACK_ROLLOUT_STATES: frozenset[str] = frozenset(
    {STATE_CANARY, STATE_PROMOTED, STATE_ROLLED_BACK}
)
_TERMINAL_STATES: frozenset[str] = frozenset({STATE_PROMOTED, STATE_ROLLED_BACK})
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")


class PackRolloutError(ValueError):
    """Fail-closed error raised on invalid or corrupt pack rollout state/lockfile."""


def _is_valid_sha256(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    return len(cleaned) == 64 and all(ch in _HEX_CHARS for ch in cleaned)


def _normalize_diagnosis(diagnosis: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if diagnosis is None:
        return None
    if not isinstance(diagnosis, Mapping):
        raise PackRolloutError("diagnosis must be a mapping when provided")
    raw_artifacts = diagnosis.get("artifacts", ())
    artifacts = sorted(str(item) for item in raw_artifacts) if isinstance(raw_artifacts, (list, tuple)) else []
    normalized: dict[str, Any] = {
        "skill_id": str(diagnosis.get("skill_id") or ""),
        "cause_class": str(diagnosis.get("cause_class") or ""),
        "deopt_code": str(diagnosis.get("deopt_code") or ""),
        "reason": str(diagnosis.get("reason") or ""),
        "artifacts": artifacts,
        "safe_to_repair": bool(diagnosis.get("safe_to_repair", False)),
    }
    evidence = diagnosis.get("evidence")
    if isinstance(evidence, Mapping):
        normalized["evidence"] = dict(evidence)
    return normalized


def _compute_diagnosis_hash(diagnosis: Mapping[str, Any] | None) -> str:
    if diagnosis is None:
        return ""
    payload = {
        "skill_id": str(diagnosis.get("skill_id") or ""),
        "cause_class": str(diagnosis.get("cause_class") or ""),
        "deopt_code": str(diagnosis.get("deopt_code") or ""),
        "artifacts": sorted(str(a) for a in (diagnosis.get("artifacts") or ())),
        "reason": str(diagnosis.get("reason") or ""),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_rollback_cooldown_s(
    consecutive_rollbacks: int,
    *,
    base_cooldown_s: float = 60.0,
) -> float:
    """Compute deterministic exponential backoff cooldown after canary rollbacks."""
    if (
        isinstance(consecutive_rollbacks, bool)
        or not isinstance(consecutive_rollbacks, int)
        or consecutive_rollbacks < 1
    ):
        return 0.0
    if (
        isinstance(base_cooldown_s, bool)
        or not isinstance(base_cooldown_s, (int, float))
        or not math.isfinite(float(base_cooldown_s))
        or float(base_cooldown_s) < 0.0
    ):
        raise PackRolloutError(
            f"base_cooldown_s must be a non-negative finite number, got {base_cooldown_s!r}"
        )
    return float(base_cooldown_s) * (2.0 ** (consecutive_rollbacks - 1))


def _safe_pack_filename(pack_id: str) -> str:
    safe = (
        str(pack_id)
        .replace("/", "_")
        .replace("\\", "_")
        .replace("..", "_")
        .strip()
    )
    if not safe:
        raise PackRolloutError("pack_id must be a non-empty string")
    return safe


def _read_json_mapping(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise PackRolloutError(f"missing {label}: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PackRolloutError(f"corrupt {label} at {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PackRolloutError(f"invalid {label} schema at {path}: expected JSON object")
    return raw


def _extract_pack_digest(lock_data: Mapping[str, Any], pack_id: str) -> str:
    packs = lock_data.get("packs")
    if isinstance(packs, Mapping):
        entry = packs.get(pack_id)
        if isinstance(entry, str):
            if _is_valid_sha256(entry):
                return entry.strip().lower()
            raise PackRolloutError(
                f"corrupt sha256 digest for pack '{pack_id}' in depot.lock.json"
            )
        if isinstance(entry, Mapping):
            digest = entry.get("sha256")
            if _is_valid_sha256(digest):
                return str(digest).strip().lower()
            raise PackRolloutError(
                f"corrupt or missing sha256 digest for pack '{pack_id}' in depot.lock.json"
            )
    raise PackRolloutError(
        f"pack '{pack_id}' missing prior pinned sha256 digest in depot.lock.json"
    )


def _set_pack_digest(lock_data: dict[str, Any], pack_id: str, digest: str) -> dict[str, Any]:
    updated = copy.deepcopy(lock_data)
    packs = updated.get("packs")
    if not isinstance(packs, dict):
        raise PackRolloutError("depot.lock.json missing 'packs' object")
    entry = packs.get(pack_id)
    if isinstance(entry, dict):
        entry["sha256"] = digest
    elif isinstance(entry, str):
        packs[pack_id] = digest
    else:
        raise PackRolloutError(f"pack '{pack_id}' not found in depot.lock.json")
    return updated


@dataclass(frozen=True)
class RolloutReceipt:
    """Immutable receipt emitted when a pack rollout promotes or rolls back."""

    pack_id: str
    action: str
    state: str
    previous_sha256: str
    candidate_sha256: str
    active_sha256: str
    total_samples: int
    failed_samples: int
    failure_rate: float
    reason: str
    timestamp_utc: str
    diagnosis: dict[str, Any] | None = None
    diagnosis_hash: str = ""
    consecutive_rollbacks: int = 0
    cooldown_until_ts: float = 0.0
    quarantined: bool = False
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "action": self.action,
            "state": self.state,
            "previous_sha256": self.previous_sha256,
            "candidate_sha256": self.candidate_sha256,
            "active_sha256": self.active_sha256,
            "total_samples": self.total_samples,
            "failed_samples": self.failed_samples,
            "failure_rate": self.failure_rate,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
            "diagnosis": copy.deepcopy(self.diagnosis) if self.diagnosis is not None else None,
            "diagnosis_hash": self.diagnosis_hash,
            "consecutive_rollbacks": self.consecutive_rollbacks,
            "cooldown_until_ts": self.cooldown_until_ts,
            "quarantined": self.quarantined,
        }


@dataclass
class PackRolloutRecord:
    """Persistent state record for a staged SmartScript pack canary rollout."""

    pack_id: str
    state: str
    previous_sha256: str
    candidate_sha256: str
    min_samples: int = 5
    failure_rate_threshold: float = 0.5
    samples: list[dict[str, Any]] = field(default_factory=list)
    receipt_path: str | None = None
    updated_utc: str = ""
    diagnosis: dict[str, Any] | None = None
    diagnosis_hash: str = ""
    consecutive_rollbacks: int = 0
    cooldown_until_ts: float = 0.0
    quarantined: bool = False
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "state": self.state,
            "previous_sha256": self.previous_sha256,
            "candidate_sha256": self.candidate_sha256,
            "min_samples": self.min_samples,
            "failure_rate_threshold": self.failure_rate_threshold,
            "samples": copy.deepcopy(self.samples),
            "receipt_path": self.receipt_path,
            "updated_utc": self.updated_utc,
            "diagnosis": copy.deepcopy(self.diagnosis) if self.diagnosis is not None else None,
            "diagnosis_hash": self.diagnosis_hash,
            "consecutive_rollbacks": self.consecutive_rollbacks,
            "cooldown_until_ts": self.cooldown_until_ts,
            "quarantined": self.quarantined,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackRolloutRecord:
        pack_id = str(data.get("pack_id") or "").strip()
        state = str(data.get("state") or "").strip()
        previous_sha256 = data.get("previous_sha256")
        candidate_sha256 = data.get("candidate_sha256")
        if not pack_id:
            raise PackRolloutError("corrupt rollout record: missing pack_id")
        if state not in PACK_ROLLOUT_STATES:
            raise PackRolloutError(f"corrupt rollout record: invalid state {state!r}")
        if not _is_valid_sha256(previous_sha256):
            raise PackRolloutError("corrupt rollout record: invalid previous_sha256")
        if not _is_valid_sha256(candidate_sha256):
            raise PackRolloutError("corrupt rollout record: invalid candidate_sha256")
        min_samples = data.get("min_samples", 5)
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
            raise PackRolloutError(f"corrupt rollout record: invalid min_samples {min_samples!r}")
        threshold = data.get("failure_rate_threshold", 0.5)
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(float(threshold))
            or not (0.0 < float(threshold) <= 1.0)
        ):
            raise PackRolloutError(
                f"corrupt rollout record: invalid failure_rate_threshold {threshold!r}"
            )
        raw_samples = data.get("samples", [])
        if not isinstance(raw_samples, list):
            raise PackRolloutError("corrupt rollout record: samples must be a list")
        raw_diag = data.get("diagnosis")
        diagnosis = _normalize_diagnosis(raw_diag) if isinstance(raw_diag, Mapping) else None
        diagnosis_hash = str(data.get("diagnosis_hash") or _compute_diagnosis_hash(diagnosis))
        raw_rb = data.get("consecutive_rollbacks", 0)
        if isinstance(raw_rb, bool) or not isinstance(raw_rb, int) or raw_rb < 0:
            raise PackRolloutError(
                f"corrupt rollout record: invalid consecutive_rollbacks {raw_rb!r}"
            )
        raw_cd = data.get("cooldown_until_ts", 0.0)
        if (
            isinstance(raw_cd, bool)
            or not isinstance(raw_cd, (int, float))
            or not math.isfinite(float(raw_cd))
            or float(raw_cd) < 0.0
        ):
            raise PackRolloutError(
                f"corrupt rollout record: invalid cooldown_until_ts {raw_cd!r}"
            )
        receipt_path = data.get("receipt_path")
        return cls(
            pack_id=pack_id,
            state=state,
            previous_sha256=str(previous_sha256).strip().lower(),
            candidate_sha256=str(candidate_sha256).strip().lower(),
            min_samples=min_samples,
            failure_rate_threshold=float(threshold),
            samples=[dict(s) for s in raw_samples if isinstance(s, Mapping)],
            receipt_path=str(receipt_path) if receipt_path else None,
            updated_utc=str(data.get("updated_utc") or ""),
            diagnosis=diagnosis,
            diagnosis_hash=diagnosis_hash,
            consecutive_rollbacks=raw_rb,
            cooldown_until_ts=float(raw_cd),
            quarantined=bool(data.get("quarantined", False)),
            schema_version=str(data.get("schema_version") or "1.0"),
        )


class PackRolloutController:
    """Controls staged canary rollouts and automatic rollback of ``depot.lock.json``."""

    def __init__(
        self,
        *,
        lockfile_path: Path | str,
        state_dir: Path | str | None = None,
    ) -> None:
        self.lockfile_path = Path(lockfile_path)
        self.state_dir = (
            Path(state_dir)
            if state_dir is not None
            else (self.lockfile_path.parent / "rollouts")
        )

    def _state_path(self, pack_id: str) -> Path:
        return self.state_dir / f"{_safe_pack_filename(pack_id)}.rollout.json"

    def _receipt_path(self, pack_id: str, action: str) -> Path:
        return self.state_dir / "receipts" / f"{_safe_pack_filename(pack_id)}.{action}.json"

    def _lock_path(self) -> Path:
        return self.lockfile_path

    def load_rollout(self, pack_id: str) -> PackRolloutRecord:
        data = _read_json_mapping(self._state_path(pack_id), label="rollout state")
        return PackRolloutRecord.from_dict(data)

    def _failure_stats(self, record: PackRolloutRecord) -> tuple[int, int, float]:
        total = len(record.samples)
        failed = sum(1 for sample in record.samples if not bool(sample.get("passed")))
        rate = (failed / total) if total > 0 else 0.0
        return total, failed, rate

    def _emit_receipt(
        self,
        record: PackRolloutRecord,
        *,
        action: str,
        active_sha256: str,
        reason: str,
    ) -> Path:
        total, failed, rate = self._failure_stats(record)
        receipt = RolloutReceipt(
            pack_id=record.pack_id,
            action=action,
            state=record.state,
            previous_sha256=record.previous_sha256,
            candidate_sha256=record.candidate_sha256,
            active_sha256=active_sha256,
            total_samples=total,
            failed_samples=failed,
            failure_rate=round(rate, 6),
            reason=reason,
            timestamp_utc=_utc_now_iso(),
            diagnosis=copy.deepcopy(record.diagnosis) if record.diagnosis is not None else None,
            diagnosis_hash=record.diagnosis_hash,
            consecutive_rollbacks=record.consecutive_rollbacks,
            cooldown_until_ts=record.cooldown_until_ts,
            quarantined=record.quarantined,
        )
        rpath = self._receipt_path(record.pack_id, action)
        atomic_write_json(rpath, receipt.to_dict())
        return rpath

    def stage_rollout(
        self,
        pack_id: str,
        *,
        candidate_sha256: str,
        min_samples: int = 5,
        failure_rate_threshold: float = 0.5,
        diagnosis: Mapping[str, Any] | None = None,
    ) -> PackRolloutRecord:
        """Stage a candidate pack digest into ``depot.lock.json`` in ``CANARY`` state."""
        if not _is_valid_sha256(candidate_sha256):
            raise PackRolloutError(
                f"invalid candidate_sha256 for pack '{pack_id}': expected 64-char hex"
            )
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
            raise PackRolloutError("min_samples must be a positive int")
        if (
            isinstance(failure_rate_threshold, bool)
            or not isinstance(failure_rate_threshold, (int, float))
            or not math.isfinite(float(failure_rate_threshold))
            or not (0.0 < float(failure_rate_threshold) <= 1.0)
        ):
            raise PackRolloutError("failure_rate_threshold must be in (0.0, 1.0]")

        norm_diagnosis = _normalize_diagnosis(diagnosis)
        diag_hash = _compute_diagnosis_hash(norm_diagnosis)
        candidate_norm = candidate_sha256.strip().lower()
        with atomic_file_lock(self._lock_path()):
            lock_data = _read_json_mapping(self.lockfile_path, label="depot.lock.json")
            previous_sha256 = _extract_pack_digest(lock_data, pack_id)
            updated_lock = _set_pack_digest(lock_data, pack_id, candidate_norm)

            prev_rollbacks = 0
            prev_cooldown = 0.0
            prev_quarantined = False
            state_path = self._state_path(pack_id)
            if state_path.is_file():
                try:
                    existing = PackRolloutRecord.from_dict(
                        _read_json_mapping(state_path, label="rollout state")
                    )
                    if existing.state == STATE_ROLLED_BACK:
                        prev_rollbacks = existing.consecutive_rollbacks
                        prev_cooldown = existing.cooldown_until_ts
                        prev_quarantined = existing.quarantined
                except PackRolloutError:
                    pass

            record = PackRolloutRecord(
                pack_id=pack_id,
                state=STATE_CANARY,
                previous_sha256=previous_sha256,
                candidate_sha256=candidate_norm,
                min_samples=min_samples,
                failure_rate_threshold=float(failure_rate_threshold),
                samples=[],
                receipt_path=None,
                updated_utc=_utc_now_iso(),
                diagnosis=norm_diagnosis,
                diagnosis_hash=diag_hash,
                consecutive_rollbacks=prev_rollbacks,
                cooldown_until_ts=prev_cooldown,
                quarantined=prev_quarantined,
            )
            atomic_write_json(self.lockfile_path, updated_lock)
            atomic_write_json(state_path, record.to_dict())
            return record

    def _apply_rollback_locked(
        self,
        record: PackRolloutRecord,
        *,
        reason: str,
        base_cooldown_s: float = 60.0,
        quarantine_after_rollbacks: int = 3,
        now_ts: float | None = None,
    ) -> PackRolloutRecord:
        if record.state == STATE_ROLLED_BACK:
            return record
        if not _is_valid_sha256(record.previous_sha256):
            raise PackRolloutError(
                f"cannot roll back pack '{record.pack_id}': corrupt or missing previous_sha256"
            )
        if (
            isinstance(quarantine_after_rollbacks, bool)
            or not isinstance(quarantine_after_rollbacks, int)
            or quarantine_after_rollbacks < 1
        ):
            raise PackRolloutError("quarantine_after_rollbacks must be a positive int")
        now = float(time.time() if now_ts is None else now_ts)
        if not math.isfinite(now):
            raise PackRolloutError(f"now_ts must be finite, got {now_ts!r}")

        lock_data = _read_json_mapping(self.lockfile_path, label="depot.lock.json")
        restored_lock = _set_pack_digest(lock_data, record.pack_id, record.previous_sha256)
        atomic_write_json(self.lockfile_path, restored_lock)

        record.state = STATE_ROLLED_BACK
        record.consecutive_rollbacks += 1
        cooldown_s = compute_rollback_cooldown_s(
            record.consecutive_rollbacks,
            base_cooldown_s=base_cooldown_s,
        )
        record.cooldown_until_ts = now + cooldown_s if cooldown_s > 0.0 else 0.0
        record.quarantined = record.consecutive_rollbacks >= quarantine_after_rollbacks
        record.updated_utc = _utc_now_iso()
        receipt_path = self._emit_receipt(
            record,
            action="rollback",
            active_sha256=record.previous_sha256,
            reason=reason,
        )
        record.receipt_path = str(receipt_path)
        atomic_write_json(self._state_path(record.pack_id), record.to_dict())
        return record

    def _apply_promote_locked(
        self,
        record: PackRolloutRecord,
        *,
        reason: str,
    ) -> PackRolloutRecord:
        if record.state == STATE_PROMOTED:
            return record
        record.state = STATE_PROMOTED
        record.consecutive_rollbacks = 0
        record.cooldown_until_ts = 0.0
        record.quarantined = False
        record.updated_utc = _utc_now_iso()
        receipt_path = self._emit_receipt(
            record,
            action="promote",
            active_sha256=record.candidate_sha256,
            reason=reason,
        )
        record.receipt_path = str(receipt_path)
        atomic_write_json(self._state_path(record.pack_id), record.to_dict())
        return record

    def record_outcome(
        self,
        pack_id: str,
        *,
        passed: bool,
        detail: str = "",
        base_cooldown_s: float = 60.0,
        quarantine_after_rollbacks: int = 3,
        now_ts: float | None = None,
    ) -> PackRolloutRecord:
        """Record one canary execution outcome and transition if threshold is reached."""
        with atomic_file_lock(self._lock_path()):
            record = self.load_rollout(pack_id)
            if record.state in _TERMINAL_STATES:
                return record
            record.samples.append(
                {
                    "passed": bool(passed),
                    "detail": str(detail),
                    "timestamp_utc": _utc_now_iso(),
                }
            )
            record.updated_utc = _utc_now_iso()
            total, failed, rate = self._failure_stats(record)
            if total >= record.min_samples:
                if rate >= record.failure_rate_threshold:
                    return self._apply_rollback_locked(
                        record,
                        reason=f"canary_failure_rate_spike({failed}/{total}={rate:.3f})",
                        base_cooldown_s=base_cooldown_s,
                        quarantine_after_rollbacks=quarantine_after_rollbacks,
                        now_ts=now_ts,
                    )
                return self._apply_promote_locked(
                    record,
                    reason=f"canary_passed({total - failed}/{total})",
                )
            atomic_write_json(self._state_path(pack_id), record.to_dict())
            return record

    def evaluate_rollout(
        self,
        pack_id: str,
        outcomes: Sequence[bool] | None = None,
        *,
        diagnosis: Mapping[str, Any] | None = None,
        base_cooldown_s: float = 60.0,
        quarantine_after_rollbacks: int = 3,
        now_ts: float | None = None,
    ) -> PackRolloutRecord:
        """Optionally append a sequence of canary outcomes and evaluate state."""
        if diagnosis is not None:
            norm_diagnosis = _normalize_diagnosis(diagnosis)
            diag_hash = _compute_diagnosis_hash(norm_diagnosis)
            with atomic_file_lock(self._lock_path()):
                rec = self.load_rollout(pack_id)
                if rec.state not in _TERMINAL_STATES:
                    rec.diagnosis = norm_diagnosis
                    rec.diagnosis_hash = diag_hash
                    atomic_write_json(self._state_path(pack_id), rec.to_dict())

        if outcomes is None:
            with atomic_file_lock(self._lock_path()):
                record = self.load_rollout(pack_id)
                if record.state in _TERMINAL_STATES:
                    return record
                total, failed, rate = self._failure_stats(record)
                if total >= record.min_samples:
                    if rate >= record.failure_rate_threshold:
                        return self._apply_rollback_locked(
                            record,
                            reason=f"canary_failure_rate_spike({failed}/{total}={rate:.3f})",
                            base_cooldown_s=base_cooldown_s,
                            quarantine_after_rollbacks=quarantine_after_rollbacks,
                            now_ts=now_ts,
                        )
                    return self._apply_promote_locked(
                        record,
                        reason=f"canary_passed({total - failed}/{total})",
                    )
                return record

        record = self.load_rollout(pack_id)
        for passed in outcomes:
            record = self.record_outcome(
                pack_id,
                passed=bool(passed),
                base_cooldown_s=base_cooldown_s,
                quarantine_after_rollbacks=quarantine_after_rollbacks,
                now_ts=now_ts,
            )
            if record.state in _TERMINAL_STATES:
                break
        return record

    def rollback(
        self,
        pack_id: str,
        *,
        reason: str = "manual_rollback",
    ) -> PackRolloutRecord:
        """Explicitly roll back a pack to its prior pinned digest (idempotent)."""
        with atomic_file_lock(self._lock_path()):
            record = self.load_rollout(pack_id)
            if record.state == STATE_ROLLED_BACK:
                return record
            if record.state == STATE_PROMOTED:
                return record
            return self._apply_rollback_locked(record, reason=reason)

    def promote(
        self,
        pack_id: str,
        *,
        reason: str = "manual_promote",
    ) -> PackRolloutRecord:
        """Explicitly promote a pack canary (idempotent)."""
        with atomic_file_lock(self._lock_path()):
            record = self.load_rollout(pack_id)
            if record.state == STATE_PROMOTED:
                return record
            if record.state == STATE_ROLLED_BACK:
                return record
            return self._apply_promote_locked(record, reason=reason)

    def evaluate_receipt_gate(
        self,
        pack_id: str,
        receipts: Sequence[Mapping[str, Any]],
        *,
        previous_sha384: str = "",
        candidate_sha384: str = "",
        min_samples: int = DEFAULT_MIN_SAMPLES,
        min_pass_rate: float = DEFAULT_MIN_PASS_RATE,
        error_rate_threshold: float = DEFAULT_ERROR_RATE_THRESHOLD,
        min_fail_rollback: int | None = None,
        max_latency_ms: float | None = None,
        baseline_latency_ms: float | None = None,
        latency_regression_factor: float = DEFAULT_LATENCY_REGRESSION_FACTOR,
        receipt_path: Path | str | None = None,
    ) -> CanaryGateDecision:
        """Evaluate execution receipts via the canary rollback gate cell."""
        return evaluate_canary_receipts(
            pack_id,
            receipts,
            previous_sha384=previous_sha384,
            candidate_sha384=candidate_sha384,
            min_samples=min_samples,
            min_pass_rate=min_pass_rate,
            error_rate_threshold=error_rate_threshold,
            min_fail_rollback=min_fail_rollback,
            max_latency_ms=max_latency_ms,
            baseline_latency_ms=baseline_latency_ms,
            latency_regression_factor=latency_regression_factor,
            lockfile_path=self.lockfile_path,
            receipt_dir=self.state_dir / "receipts",
            receipt_path=receipt_path,
        )


def evaluate_pack_canary_rollout(
    lockfile_path: Path | str,
    pack_id: str,
    outcomes: Sequence[bool],
    *,
    state_dir: Path | str | None = None,
    diagnosis: Mapping[str, Any] | None = None,
    base_cooldown_s: float = 60.0,
    quarantine_after_rollbacks: int = 3,
    now_ts: float | None = None,
) -> PackRolloutRecord:
    """Convenience helper wired from ``fractalpus.smartscripts.canary``."""
    controller = PackRolloutController(lockfile_path=lockfile_path, state_dir=state_dir)
    return controller.evaluate_rollout(
        pack_id,
        outcomes,
        diagnosis=diagnosis,
        base_cooldown_s=base_cooldown_s,
        quarantine_after_rollbacks=quarantine_after_rollbacks,
        now_ts=now_ts,
    )


def evaluate_pack_canary_receipt_gate(
    lockfile_path: Path | str,
    pack_id: str,
    receipts: Sequence[Mapping[str, Any]],
    *,
    previous_sha384: str = "",
    candidate_sha384: str = "",
    state_dir: Path | str | None = None,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_pass_rate: float = DEFAULT_MIN_PASS_RATE,
    error_rate_threshold: float = DEFAULT_ERROR_RATE_THRESHOLD,
    min_fail_rollback: int | None = None,
    max_latency_ms: float | None = None,
    baseline_latency_ms: float | None = None,
    latency_regression_factor: float = DEFAULT_LATENCY_REGRESSION_FACTOR,
    receipt_path: Path | str | None = None,
) -> CanaryGateDecision:
    """Convenience helper for receipt-driven canary promotion/rollback gating."""
    controller = PackRolloutController(lockfile_path=lockfile_path, state_dir=state_dir)
    return controller.evaluate_receipt_gate(
        pack_id,
        receipts,
        previous_sha384=previous_sha384,
        candidate_sha384=candidate_sha384,
        min_samples=min_samples,
        min_pass_rate=min_pass_rate,
        error_rate_threshold=error_rate_threshold,
        min_fail_rollback=min_fail_rollback,
        max_latency_ms=max_latency_ms,
        baseline_latency_ms=baseline_latency_ms,
        latency_regression_factor=latency_regression_factor,
        receipt_path=receipt_path,
    )
