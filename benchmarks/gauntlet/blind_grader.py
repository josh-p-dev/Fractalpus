"""Strict anti-leakage blind grading vault and batch evaluator.

Ensures graders never observe cohort identity, treatment flags, expected answers,
or ground-truth references. All submissions are validated fail-closed before
grading and unblinded strictly *after* every grade is finalized.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import hmac
import random
import secrets
from typing import Any

LEAK_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "cohort",
        "arm",
        "arm_id",
        "is_treatment",
        "treatment",
        "is_baseline",
        "expected",
        "expected_answer",
        "ground_truth",
        "ground_truth_bbox",
        "ground_truth_center",
        "answer_key",
        "grader_hash",
        "solution",
        "reference_patch",
    }
)


class LeakageError(ValueError):
    """Raised when a blind submission exposes cohort identity or ground truth."""


@dataclass(frozen=True)
class BlindSubmission:
    """Anonymized artifact handed to a blind grader (zero cohort metadata)."""

    blind_id: str
    arena_id: str
    task_id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class BlindGrade:
    """Grader output keyed solely by opaque ``blind_id``."""

    blind_id: str
    quality: float
    passed: bool
    failure_trace: str | None = None
    details: dict[str, Any] | None = None


def assert_no_leakage(obj: Any, *, path: str = "$") -> None:
    """Recursively fail closed if any forbidden cohort/ground-truth key appears."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_str = str(key).strip().lower()
            if key_str in LEAK_FORBIDDEN_KEYS:
                raise LeakageError(
                    f"Blind-grading leakage detected at {path}.{key_str}"
                )
            assert_no_leakage(value, path=f"{path}.{key_str}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_no_leakage(item, path=f"{path}[{idx}]")


class BlindTokenVault:
    """Orchestrator-side HMAC-SHA256 vault mapping opaque blind IDs to cohorts."""

    def __init__(self, *, seed: int | None = None) -> None:
        if seed is None:
            self._secret = secrets.token_bytes(32)
        else:
            self._secret = hashlib.sha256(f"gauntlet-blind-vault:{seed}".encode("utf-8")).digest()
        self._id_to_origin: dict[str, tuple[str, str, str]] = {}

    def issue(
        self,
        *,
        arena_id: str,
        task_id: str,
        cohort: str,
        payload: Mapping[str, Any],
    ) -> BlindSubmission:
        """Issue a leak-checked opaque ``BlindSubmission`` for a cohort artifact."""
        clean_payload = dict(payload)
        assert_no_leakage(clean_payload)
        msg = f"{arena_id}:{task_id}:{cohort}".encode("utf-8")
        digest = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:20]
        blind_id = f"bld_{digest}"
        if blind_id in self._id_to_origin:
            raise ValueError(f"Duplicate blind submission issued for {arena_id}/{task_id}/{cohort}")
        self._id_to_origin[blind_id] = (arena_id, task_id, cohort)
        return BlindSubmission(
            blind_id=blind_id,
            arena_id=arena_id,
            task_id=task_id,
            payload=clean_payload,
        )

    def resolve(self, blind_id: str) -> tuple[str, str, str]:
        """Return ``(arena_id, task_id, cohort)`` for an issued ``blind_id``."""
        if blind_id not in self._id_to_origin:
            raise KeyError(f"Unknown blind_id: {blind_id!r}")
        return self._id_to_origin[blind_id]


def grade_blind_batch(
    submissions: Sequence[BlindSubmission],
    grader_fn: Callable[[BlindSubmission], BlindGrade],
    *,
    shuffle_seed: int = 0,
) -> list[BlindGrade]:
    """Verify anti-leakage on all submissions, shuffle deterministically, and grade."""
    sanitized: list[BlindSubmission] = []
    seen_ids: set[str] = set()
    for sub in submissions:
        if sub.blind_id in seen_ids:
            raise ValueError(f"Duplicate blind_id in grading batch: {sub.blind_id!r}")
        seen_ids.add(sub.blind_id)
        assert_no_leakage(sub.payload)
        sanitized.append(
            BlindSubmission(
                blind_id=sub.blind_id,
                arena_id=sub.arena_id,
                task_id=sub.task_id,
                payload=dict(sub.payload),
            )
        )
    order = list(range(len(sanitized)))
    random.Random(shuffle_seed).shuffle(order)

    grades: list[BlindGrade] = []
    for idx in order:
        grade = grader_fn(sanitized[idx])
        if grade.blind_id != sanitized[idx].blind_id:
            raise ValueError(
                f"Grader returned mismatched blind_id: expected {sanitized[idx].blind_id!r}, "
                f"got {grade.blind_id!r}"
            )
        grades.append(grade)
    return grades


def unblind_grades(
    vault: BlindTokenVault,
    grades: Sequence[BlindGrade],
) -> dict[tuple[str, str, str], BlindGrade]:
    """Map finalized blind grades back to ``(arena_id, task_id, cohort)``."""
    out: dict[tuple[str, str, str], BlindGrade] = {}
    for grade in grades:
        origin = vault.resolve(grade.blind_id)
        out[origin] = grade
    return out
