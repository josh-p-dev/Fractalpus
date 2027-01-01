"""Receipt-driven SmartScript canary promotion and automatic rollback gate.

Evaluates real ``exec_receipts`` records (``ok``, ``latency_ms``, ``pack_sha384``)
to decide ``PROMOTE``, ``ROLLBACK``, ``HOLD_NO_RECEIPTS``, or
``HOLD_INSUFFICIENT_SAMPLES``, atomically restoring ``previous_sha384`` in the
lockfile and emitting atomic decision receipts via ``fractalpus.fs_atomic``.

Pure Python 3.10+ stdlib only; zero import-time side effects; zero invented caps.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

__all__ = [
    "ACTION_HOLD_INSUFFICIENT_SAMPLES",
    "ACTION_HOLD_NO_RECEIPTS",
    "ACTION_PROMOTE",
    "ACTION_ROLLBACK",
    "CanaryGateDecision",
    "evaluate_canary_receipts",
    "load_exec_receipts_jsonl",
]

SCHEMA_VERSION = "1.0"
ACTION_PROMOTE = "PROMOTE"
ACTION_ROLLBACK = "ROLLBACK"
ACTION_HOLD_NO_RECEIPTS = "HOLD_NO_RECEIPTS"
ACTION_HOLD_INSUFFICIENT_SAMPLES = "HOLD_INSUFFICIENT_SAMPLES"

DEFAULT_MIN_SAMPLES = 10
DEFAULT_MIN_PASS_RATE = 0.9
DEFAULT_ERROR_RATE_THRESHOLD = 0.5
DEFAULT_LATENCY_REGRESSION_FACTOR = 2.0

_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_SHA384_LEN = 96


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_sha384(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    return len(cleaned) == _SHA384_LEN and all(ch in _HEX_CHARS for ch in cleaned)


def _normalize_sha384(value: Any) -> str:
    if not _is_valid_sha384(value):
        return ""
    return str(value).strip().lower()


def _is_valid_latency(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    num = float(value)
    return math.isfinite(num) and num >= 0.0


def _p95_latency(latencies: Sequence[float]) -> float:
    if not latencies:
        return 0.0
    ordered = sorted(latencies)
    if len(ordered) == 1:
        return ordered[0]
    rank = 0.95 * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _safe_pack_filename(pack_id: str) -> str:
    cleaned = (
        str(pack_id)
        .replace("/", "_")
        .replace("\\", "_")
        .replace("..", "_")
        .strip()
    )
    return cleaned or "unknown-pack"


def _resolve_receipt_path(
    *,
    pack_id: str,
    action: str,
    receipt_path: Path | str | None,
    receipt_dir: Path | str | None,
) -> Path | None:
    if receipt_path is not None:
        return Path(receipt_path)
    if receipt_dir is not None:
        return Path(receipt_dir) / f"{_safe_pack_filename(pack_id)}.{action.lower()}.json"
    return None


def _restore_lockfile_sha384(
    lockfile_path: Path,
    pack_id: str,
    previous_sha384: str,
) -> None:
    with atomic_file_lock(lockfile_path):
        raw_text = lockfile_path.read_text(encoding="utf-8")
        lock_data = json.loads(raw_text)
        if not isinstance(lock_data, dict):
            raise TypeError(f"invalid lockfile schema at {lockfile_path}: expected JSON object")
        updated = copy.deepcopy(lock_data)
        packs = updated.get("packs")
        if not isinstance(packs, dict):
            raise TypeError(f"lockfile missing 'packs' object at {lockfile_path}")
        entry = packs.get(pack_id)
        if isinstance(entry, dict):
            entry["sha384"] = previous_sha384
        elif isinstance(entry, str):
            packs[pack_id] = previous_sha384
        else:
            packs[pack_id] = {"sha384": previous_sha384}
        atomic_write_json(lockfile_path, updated)


def load_exec_receipts_jsonl(path: Path | str) -> list[dict[str, Any]]:
    """Load execution receipts from a JSONL file without crashing on corrupt lines."""
    target = Path(path)
    if not target.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return [{"_malformed_file": True}]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            records.append({"_malformed_json": True})
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            records.append({"_malformed_type": True})
    return records


@dataclass(frozen=True)
class CanaryGateDecision:
    """Immutable decision produced by evaluating SmartScript canary exec receipts."""

    pack_id: str
    action: str
    previous_sha384: str
    candidate_sha384: str
    active_sha384: str
    total_receipts: int
    valid_receipts: int
    malformed_receipts: int
    passed_receipts: int
    failed_receipts: int
    pass_rate: float
    error_rate: float
    avg_latency_ms: float
    p95_latency_ms: float
    reason: str
    receipt_path: str | None
    timestamp_utc: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "action": self.action,
            "previous_sha384": self.previous_sha384,
            "candidate_sha384": self.candidate_sha384,
            "active_sha384": self.active_sha384,
            "total_receipts": self.total_receipts,
            "valid_receipts": self.valid_receipts,
            "malformed_receipts": self.malformed_receipts,
            "passed_receipts": self.passed_receipts,
            "failed_receipts": self.failed_receipts,
            "pass_rate": self.pass_rate,
            "error_rate": self.error_rate,
            "avg_latency_ms": self.avg_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "reason": self.reason,
            "receipt_path": self.receipt_path,
            "timestamp_utc": self.timestamp_utc,
        }


def evaluate_canary_receipts(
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
    lockfile_path: Path | str | None = None,
    receipt_dir: Path | str | None = None,
    receipt_path: Path | str | None = None,
) -> CanaryGateDecision:
    """Evaluate execution receipts and promote, hold, or atomically roll back."""
    previous_norm = _normalize_sha384(previous_sha384)
    candidate_norm = _normalize_sha384(candidate_sha384)

    total_receipts = len(receipts)
    malformed_receipts = 0
    valid_ok: list[bool] = []
    valid_latencies: list[float] = []

    for item in receipts:
        if not isinstance(item, Mapping):
            malformed_receipts += 1
            continue
        raw_sha = item.get("pack_sha384")
        if raw_sha is not None or candidate_norm:
            if not _is_valid_sha384(raw_sha):
                malformed_receipts += 1
                continue
            item_sha = str(raw_sha).strip().lower()
            if candidate_norm and item_sha != candidate_norm:
                continue
        ok = item.get("ok")
        latency = item.get("latency_ms")
        if not isinstance(ok, bool) or not _is_valid_latency(latency):
            malformed_receipts += 1
            continue
        valid_ok.append(ok)
        valid_latencies.append(float(latency))

    valid_receipts = len(valid_ok)
    timestamp = _utc_now_iso()

    if valid_receipts == 0:
        return CanaryGateDecision(
            pack_id=pack_id,
            action=ACTION_HOLD_NO_RECEIPTS,
            previous_sha384=previous_norm,
            candidate_sha384=candidate_norm,
            active_sha384=candidate_norm or previous_norm,
            total_receipts=total_receipts,
            valid_receipts=0,
            malformed_receipts=malformed_receipts,
            passed_receipts=0,
            failed_receipts=0,
            pass_rate=0.0,
            error_rate=0.0,
            avg_latency_ms=0.0,
            p95_latency_ms=0.0,
            reason="no_valid_matching_receipts",
            receipt_path=None,
            timestamp_utc=timestamp,
        )

    passed_receipts = sum(1 for ok in valid_ok if ok)
    failed_receipts = valid_receipts - passed_receipts
    pass_rate = round(passed_receipts / valid_receipts, 6)
    error_rate = round(failed_receipts / valid_receipts, 6)
    avg_latency_ms = round(sum(valid_latencies) / valid_receipts, 3)
    p95_latency_ms = round(_p95_latency(valid_latencies), 3)

    rollback_reason: str | None = None
    if failed_receipts > 0 and error_rate >= error_rate_threshold:
        rollback_reason = f"error_rate_spike({failed_receipts}/{valid_receipts}={error_rate:.3f})"
    elif min_fail_rollback is not None and failed_receipts >= min_fail_rollback:
        rollback_reason = f"failure_count_threshold({failed_receipts}>={min_fail_rollback})"
    elif max_latency_ms is not None and p95_latency_ms > max_latency_ms:
        rollback_reason = f"max_latency_exceeded(p95={p95_latency_ms:.3f}>{max_latency_ms:.3f})"
    elif (
        baseline_latency_ms is not None
        and baseline_latency_ms > 0.0
        and p95_latency_ms > baseline_latency_ms * latency_regression_factor
    ):
        limit = baseline_latency_ms * latency_regression_factor
        rollback_reason = f"latency_regression(p95={p95_latency_ms:.3f}>{limit:.3f})"

    if rollback_reason is not None:
        if lockfile_path is not None and previous_norm:
            _restore_lockfile_sha384(Path(lockfile_path), pack_id, previous_norm)
        target_receipt = _resolve_receipt_path(
            pack_id=pack_id,
            action=ACTION_ROLLBACK,
            receipt_path=receipt_path,
            receipt_dir=receipt_dir,
        )
        decision = CanaryGateDecision(
            pack_id=pack_id,
            action=ACTION_ROLLBACK,
            previous_sha384=previous_norm,
            candidate_sha384=candidate_norm,
            active_sha384=previous_norm or candidate_norm,
            total_receipts=total_receipts,
            valid_receipts=valid_receipts,
            malformed_receipts=malformed_receipts,
            passed_receipts=passed_receipts,
            failed_receipts=failed_receipts,
            pass_rate=pass_rate,
            error_rate=error_rate,
            avg_latency_ms=avg_latency_ms,
            p95_latency_ms=p95_latency_ms,
            reason=rollback_reason,
            receipt_path=str(target_receipt) if target_receipt is not None else None,
            timestamp_utc=timestamp,
        )
        if target_receipt is not None:
            atomic_write_json(target_receipt, decision.to_dict())
        return decision

    if valid_receipts >= min_samples and pass_rate >= min_pass_rate:
        target_receipt = _resolve_receipt_path(
            pack_id=pack_id,
            action=ACTION_PROMOTE,
            receipt_path=receipt_path,
            receipt_dir=receipt_dir,
        )
        decision = CanaryGateDecision(
            pack_id=pack_id,
            action=ACTION_PROMOTE,
            previous_sha384=previous_norm,
            candidate_sha384=candidate_norm,
            active_sha384=candidate_norm or previous_norm,
            total_receipts=total_receipts,
            valid_receipts=valid_receipts,
            malformed_receipts=malformed_receipts,
            passed_receipts=passed_receipts,
            failed_receipts=failed_receipts,
            pass_rate=pass_rate,
            error_rate=error_rate,
            avg_latency_ms=avg_latency_ms,
            p95_latency_ms=p95_latency_ms,
            reason=f"canary_passed({passed_receipts}/{valid_receipts}={pass_rate:.3f})",
            receipt_path=str(target_receipt) if target_receipt is not None else None,
            timestamp_utc=timestamp,
        )
        if target_receipt is not None:
            atomic_write_json(target_receipt, decision.to_dict())
        return decision

    return CanaryGateDecision(
        pack_id=pack_id,
        action=ACTION_HOLD_INSUFFICIENT_SAMPLES,
        previous_sha384=previous_norm,
        candidate_sha384=candidate_norm,
        active_sha384=candidate_norm or previous_norm,
        total_receipts=total_receipts,
        valid_receipts=valid_receipts,
        malformed_receipts=malformed_receipts,
        passed_receipts=passed_receipts,
        failed_receipts=failed_receipts,
        pass_rate=pass_rate,
        error_rate=error_rate,
        avg_latency_ms=avg_latency_ms,
        p95_latency_ms=p95_latency_ms,
        reason=f"insufficient_samples({valid_receipts}<{min_samples})",
        receipt_path=None,
        timestamp_utc=timestamp,
    )
