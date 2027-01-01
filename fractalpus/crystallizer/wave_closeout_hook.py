"""4-Rung Crystallizer Wave Closeout Hook (CW-1 / #8431).

Lightweight post-wave scanner that inspects completed wave receipts for
deterministic recurring S2 workflows (``count >= min_repetitions``), emits
structured :class:`CrystallizationCandidate` records with exact recurrence
counts and estimated token savings, and atomically queues eligible candidates
for the 4-rung crystallization pipeline via :mod:`fractalpus.fs_atomic`.

Pure Python 3.10+ standard library only (plus internal ``fractalpus`` modules).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

from .pipeline import BASELINE_PYTHON_LOC, TARGET_PYTHON_LOC

DEFAULT_MIN_REPETITIONS: int = 3
DEFAULT_TOKENS_PER_STEP: int = 1200
DEFAULT_QUEUE_FILENAME: str = "crystallizer_queue.json"
_COMPLETED_STATUSES: frozenset[str] = frozenset(
    {"", "completed", "complete", "done", "ok", "success", "succeeded"}
)
_DETERMINISTIC_STEP_KEYS: tuple[str, ...] = (
    "command",
    "action",
    "tool",
    "kind",
    "name",
)


@dataclass(frozen=True)
class CrystallizationCandidate:
    """Structured record for a recurring S2 workflow eligible for crystallization."""

    workflow_signature: str
    workflow_name: str
    recurrence_count: int
    estimated_token_savings: int
    steps: tuple[str, ...]
    sample_wave_ids: tuple[str, ...]
    avg_tokens_per_run: int = 0
    source_tier: str = "s2"

    def to_dict(self) -> dict[str, Any]:
        """Serialize the candidate to a JSON-compatible dictionary."""
        return {
            "workflow_signature": self.workflow_signature,
            "workflow_name": self.workflow_name,
            "recurrence_count": self.recurrence_count,
            "estimated_token_savings": self.estimated_token_savings,
            "steps": list(self.steps),
            "sample_wave_ids": list(self.sample_wave_ids),
            "avg_tokens_per_run": self.avg_tokens_per_run,
            "source_tier": self.source_tier,
        }


@dataclass(frozen=True)
class WaveCloseoutReport:
    """Honest summary emitted by :func:`evaluate_wave_crystallization_candidates`."""

    candidates: tuple[CrystallizationCandidate, ...]
    scanned_count: int
    accepted_count: int
    warning_count: int
    warnings: tuple[str, ...]
    queued_count: int
    queue_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a JSON-compatible dictionary."""
        return {
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "scanned_count": self.scanned_count,
            "accepted_count": self.accepted_count,
            "warning_count": self.warning_count,
            "warnings": list(self.warnings),
            "queued_count": self.queued_count,
            "queue_path": self.queue_path,
            "baseline_python_loc": BASELINE_PYTHON_LOC,
            "target_python_loc": TARGET_PYTHON_LOC,
        }


def _canonical_step_label(step: Any) -> str | None:
    """Normalize a single workflow step into a deterministic string label."""
    if isinstance(step, str):
        cleaned = " ".join(step.strip().split())
        return cleaned or None
    if isinstance(step, Mapping):
        parts: list[str] = []
        for key in _DETERMINISTIC_STEP_KEYS:
            value = step.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(f"{key}={' '.join(value.strip().split())}")
        if parts:
            return "|".join(parts)
    return None


def _extract_steps(receipt: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Extract normalized deterministic step labels from a wave receipt."""
    raw_steps = receipt.get("steps")
    if raw_steps is None:
        raw_steps = receipt.get("workflow_steps")
    if raw_steps is None:
        raw_steps = receipt.get("actions")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return None
    normalized: list[str] = []
    for raw_step in raw_steps:
        label = _canonical_step_label(raw_step)
        if label is None:
            return None
        normalized.append(label)
    if not normalized:
        return None
    return tuple(normalized)


def _workflow_signature(steps: tuple[str, ...]) -> str:
    """Compute a stable SHA-256 signature for a normalized step sequence."""
    payload = json.dumps(list(steps), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _extract_tokens(receipt: Mapping[str, Any], step_count: int) -> int:
    """Extract non-negative token cost from a receipt, with deterministic fallback."""
    for key in ("tokens_used", "estimated_tokens", "token_count"):
        raw = receipt.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            return int(raw)
    return max(1, step_count) * DEFAULT_TOKENS_PER_STEP


def _load_existing_queue(path: Path) -> list[dict[str, Any]]:
    """Load existing queued candidate records if the queue file is valid JSON."""
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if isinstance(raw, Mapping):
        items = raw.get("candidates")
        if isinstance(items, list):
            return [dict(item) for item in items if isinstance(item, Mapping)]
    return []


def enqueue_crystallization_candidates(
    candidates: Sequence[CrystallizationCandidate],
    *,
    queue_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[int, Path | None]:
    """Atomically persist eligible candidates into the crystallizer queue JSON file.

    Merges by ``workflow_signature`` so repeated wave closeout runs remain
    idempotent. Uses :func:`fractalpus.fs_atomic.atomic_write_json` for
    crash-safe Windows/POSIX replacement.
    """
    target_path: Path | None
    if queue_path is not None:
        target_path = Path(queue_path)
    elif ops_dir is not None:
        target_path = Path(ops_dir) / DEFAULT_QUEUE_FILENAME
    else:
        return (0, None)

    if not candidates:
        return (0, target_path)

    existing = _load_existing_queue(target_path)
    merged: dict[str, dict[str, Any]] = {}
    for entry in existing:
        sig = str(entry.get("workflow_signature") or "").strip()
        if sig:
            merged[sig] = entry

    now_utc = datetime.now(timezone.utc).isoformat()
    for candidate in candidates:
        record = candidate.to_dict()
        record["queued_utc"] = now_utc
        merged[candidate.workflow_signature] = record

    payload: dict[str, Any] = {
        "schema_version": "crystallizer_queue.v1",
        "updated_utc": now_utc,
        "candidates": [merged[sig] for sig in sorted(merged)],
    }
    atomic_write_json(target_path, payload, indent=2)
    return (len(candidates), target_path)


def evaluate_wave_crystallization_candidates(
    wave_receipts: Iterable[Any],
    min_repetitions: int = DEFAULT_MIN_REPETITIONS,
    *,
    queue_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    enqueue: bool = True,
) -> WaveCloseoutReport:
    """Scan completed wave receipts for recurring S2 workflows and queue candidates.

    Args:
        wave_receipts: Iterable of wave receipt mappings. Malformed or
            incomplete entries are skipped cleanly with an honest warning count.
        min_repetitions: Minimum recurrence count required to emit a candidate.
            Must be an integer ``>= 2``.
        queue_path: Optional explicit path for the atomic crystallizer queue file.
        ops_dir: Optional ``.ops`` directory; writes ``crystallizer_queue.json``
            inside it when ``queue_path`` is not given.
        enqueue: When ``True`` and a target path is provided, atomically persist
            eligible candidates via :func:`fractalpus.fs_atomic.atomic_write_json`.

    Returns:
        A :class:`WaveCloseoutReport` containing emitted candidates, warning
        counts, and queue persistence metadata.
    """
    if (
        isinstance(min_repetitions, bool)
        or not isinstance(min_repetitions, int)
        or min_repetitions < 2
    ):
        raise ValueError(
            f"min_repetitions must be an int >= 2, got {min_repetitions!r}"
        )

    grouped: dict[str, dict[str, Any]] = {}
    scanned_count = 0
    accepted_count = 0
    warnings: list[str] = []

    for index, raw_receipt in enumerate(wave_receipts):
        scanned_count += 1
        if not isinstance(raw_receipt, Mapping):
            warnings.append(f"receipt[{index}]: expected mapping, got {type(raw_receipt).__name__}")
            continue

        raw_status = raw_receipt.get("status")
        if raw_status is not None and str(raw_status).strip().lower() not in _COMPLETED_STATUSES:
            warnings.append(f"receipt[{index}]: skipped non-completed status {raw_status!r}")
            continue

        steps = _extract_steps(raw_receipt)
        if steps is None:
            warnings.append(f"receipt[{index}]: missing or malformed steps")
            continue

        accepted_count += 1
        sig = _workflow_signature(steps)
        bucket = grouped.get(sig)
        if bucket is None:
            raw_name = (
                raw_receipt.get("workflow_name")
                or raw_receipt.get("workflow_id")
                or raw_receipt.get("name")
                or f"s2_workflow_{sig[:8]}"
            )
            bucket = {
                "workflow_signature": sig,
                "workflow_name": str(raw_name).strip() or f"s2_workflow_{sig[:8]}",
                "steps": steps,
                "count": 0,
                "total_tokens": 0,
                "wave_ids": [],
                "source_tier": str(raw_receipt.get("tier") or raw_receipt.get("source_tier") or "s2").lower(),
            }
            grouped[sig] = bucket

        bucket["count"] += 1
        bucket["total_tokens"] += _extract_tokens(raw_receipt, len(steps))
        wave_id = str(raw_receipt.get("wave_id") or raw_receipt.get("id") or f"wave_{index}").strip()
        if wave_id and wave_id not in bucket["wave_ids"] and len(bucket["wave_ids"]) < 10:
            bucket["wave_ids"].append(wave_id)

    candidates: list[CrystallizationCandidate] = []
    for sig in sorted(grouped):
        bucket = grouped[sig]
        count = int(bucket["count"])
        if count < min_repetitions:
            continue
        avg_tokens = max(1, round(bucket["total_tokens"] / count))
        estimated_savings = (count - 1) * avg_tokens
        candidates.append(
            CrystallizationCandidate(
                workflow_signature=sig,
                workflow_name=str(bucket["workflow_name"]),
                recurrence_count=count,
                estimated_token_savings=estimated_savings,
                steps=bucket["steps"],
                sample_wave_ids=tuple(bucket["wave_ids"]),
                avg_tokens_per_run=avg_tokens,
                source_tier=str(bucket["source_tier"]),
            )
        )

    candidates.sort(
        key=lambda item: (item.recurrence_count, item.estimated_token_savings, item.workflow_signature),
        reverse=True,
    )

    queued_count = 0
    resolved_queue_path: str | None = None
    if enqueue and (queue_path is not None or ops_dir is not None):
        queued_count, written_path = enqueue_crystallization_candidates(
            candidates,
            queue_path=queue_path,
            ops_dir=ops_dir,
        )
        resolved_queue_path = str(written_path) if written_path is not None else None

    return WaveCloseoutReport(
        candidates=tuple(candidates),
        scanned_count=scanned_count,
        accepted_count=accepted_count,
        warning_count=len(warnings),
        warnings=tuple(warnings),
        queued_count=queued_count,
        queue_path=resolved_queue_path,
    )


__all__ = [
    "DEFAULT_MIN_REPETITIONS",
    "DEFAULT_QUEUE_FILENAME",
    "DEFAULT_TOKENS_PER_STEP",
    "CrystallizationCandidate",
    "WaveCloseoutReport",
    "enqueue_crystallization_candidates",
    "evaluate_wave_crystallization_candidates",
]
