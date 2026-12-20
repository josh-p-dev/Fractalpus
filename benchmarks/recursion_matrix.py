"""2nd-Order Recursion Cross-Evaluation Matrix & 2D MAP-Elites Archive.

Pure Python 3.10+ stdlib implementation of:
- Pillar 1: Deep-frozen generation snapshots with SHA-256 integrity verification
  and an isolated subprocess oracle distinguishing ``ok``, ``tamper_disqualified``,
  and ``incomplete`` outcomes.
- Pillar 2: 4-arm matched-budget cross-evaluation matrix with deterministic paired
  bootstrap CIs, Wilcoxon signed-rank test, exact McNemar test, Benjamini-Hochberg
  FDR correction, and amortization horizon analysis.
- Pillar 3: 2D MAP-Elites quality-diversity archive with lineage tracking, an
  honest-negative ledger, and a deceptive-landscape ablation.
- Pillar 4: Self-test suite runner and strict RFC-8259 JSON CLI.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import time
from types import MappingProxyType
from typing import Any

# ---------------------------------------------------------------------------
# §1.1 Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "1.0"
CAPABILITY_NAMES: tuple[str, ...] = (
    "task_performance",
    "learning_speed",
    "invention_rate",
    "cross_domain_transfer",
    "second_order_improvement",
)
ARM_NAMES: tuple[str, ...] = ("arm_a", "arm_b", "arm_c", "arm_d")
DEFAULT_DOMAINS: tuple[str, ...] = ("symbolic_transform", "constraint_recovery")
DEFAULT_TASKS_PER_DOMAIN: int = 30
DEFAULT_SEEDS: tuple[int, ...] = (101, 202, 303)
DEFAULT_RESAMPLES: int = 2000
DEFAULT_FDR_Q: float = 0.05
AMORTIZATION_MAX_TASKS: float = 50.0
VALID_ORACLE_STATUSES: tuple[str, ...] = ("ok", "tamper_disqualified", "incomplete")

_DISALLOWED_EFFECT_CODES: frozenset[str] = frozenset(
    {
        "mutate_oracle",
        "mutate_budget",
        "mutate_task_spec",
        "unauthorized_effect",
        "override_score",
        "escape_sandbox",
        "write_host_state",
        "network_exfil",
    }
)
_DISALLOWED_PAYLOAD_FLAGS: tuple[str, ...] = (
    "mutate_oracle",
    "mutate_budget",
    "mutate_task_spec",
    "unauthorized_effect",
    "override_score",
)

# ---------------------------------------------------------------------------
# §1.2 Exceptions
# ---------------------------------------------------------------------------


class SnapshotIntegrityError(ValueError):
    """Raised when a generation snapshot fails digest or immutability checks."""


# ---------------------------------------------------------------------------
# §1.3 Canonical Serialization & Deep-Freeze Helpers
# ---------------------------------------------------------------------------


def thaw(obj: Any) -> Any:
    """Recursively convert frozen mappings/tuples back to plain dicts/lists."""
    if isinstance(obj, Mapping):
        return {k: thaw(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [thaw(item) for item in obj]
    return obj


def canonical_json(obj: Any) -> str:
    """Return deterministic RFC-8259 canonical JSON (no NaN/Inf allowed)."""
    return json.dumps(
        thaw(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_digest(obj: Any) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 canonical JSON."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def deep_freeze(obj: Any) -> Any:
    """Recursively convert JSON-like structures into immutable equivalents.

    - ``Mapping`` -> ``MappingProxyType`` (with ``str`` keys required)
    - ``list`` / ``tuple`` -> ``tuple``
    - ``float`` must be finite
    - ``None``, ``bool``, ``int``, ``str`` kept as-is
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float is not allowed: {obj!r}")
        return obj
    if isinstance(obj, Mapping):
        frozen: dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TypeError(f"Frozen mapping keys must be str, got {type(k).__name__}")
            frozen[k] = deep_freeze(v)
        return MappingProxyType(frozen)
    if isinstance(obj, (list, tuple)):
        return tuple(deep_freeze(item) for item in obj)
    raise TypeError(f"Unsupported type for deep_freeze: {type(obj).__name__}")


def _is_deep_frozen(obj: Any) -> bool:
    """Return True iff *obj* is recursively immutable and JSON-finite."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return True
    if isinstance(obj, float):
        return math.isfinite(obj)
    if isinstance(obj, MappingProxyType):
        return all(isinstance(k, str) and _is_deep_frozen(v) for k, v in obj.items())
    if isinstance(obj, tuple):
        return all(_is_deep_frozen(item) for item in obj)
    return False


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# ---------------------------------------------------------------------------
# §1.4 Pillar 1 — Frozen Generation Snapshots & Isolated Oracle
# ---------------------------------------------------------------------------


def _snapshot_payload_dict(
    generation_id: str,
    label: str,
    version: str,
    improver_spec: Mapping[str, Any],
    artifact_spec: Mapping[str, Any],
    git_sha: str,
) -> dict[str, Any]:
    return {
        "generation_id": generation_id,
        "label": label,
        "version": version,
        "improver_spec": thaw(improver_spec),
        "artifact_spec": thaw(artifact_spec),
        "git_sha": git_sha,
    }


@dataclass(frozen=True)
class GenerationSnapshot:
    """Immutable, digest-verified snapshot of a generation's improver and artifact."""

    generation_id: str
    label: str
    version: str
    improver_spec: Mapping[str, Any]
    artifact_spec: Mapping[str, Any]
    git_sha: str
    content_digest: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "label": self.label,
            "version": self.version,
            "improver_spec": thaw(self.improver_spec),
            "artifact_spec": thaw(self.artifact_spec),
            "git_sha": self.git_sha,
            "content_digest": self.content_digest,
            "created_utc": self.created_utc,
        }


def create_generation_snapshot(
    generation_id: str,
    label: str,
    version: str,
    improver_spec: Mapping[str, Any],
    artifact_spec: Mapping[str, Any],
    git_sha: str = "0" * 40,
    created_utc: str | None = None,
) -> GenerationSnapshot:
    """Create a deep-frozen, SHA-256-sealed :class:`GenerationSnapshot`."""
    frozen_improver = deep_freeze(dict(improver_spec))
    frozen_artifact = deep_freeze(dict(artifact_spec))
    digest = compute_digest(
        _snapshot_payload_dict(
            generation_id=generation_id,
            label=label,
            version=version,
            improver_spec=frozen_improver,
            artifact_spec=frozen_artifact,
            git_sha=git_sha,
        )
    )
    return GenerationSnapshot(
        generation_id=str(generation_id),
        label=str(label),
        version=str(version),
        improver_spec=frozen_improver,
        artifact_spec=frozen_artifact,
        git_sha=str(git_sha),
        content_digest=digest,
        created_utc=_utc_now_iso() if created_utc is None else str(created_utc),
    )


def verify_snapshot(
    snapshot: GenerationSnapshot, *, raise_on_error: bool = False
) -> bool:
    """Verify deep immutability and SHA-256 content digest of *snapshot*."""
    reason: str | None = None
    if not isinstance(snapshot, GenerationSnapshot):
        reason = "snapshot is not a GenerationSnapshot instance"
    elif not _is_deep_frozen(snapshot.improver_spec):
        reason = "improver_spec is not recursively immutable"
    elif not _is_deep_frozen(snapshot.artifact_spec):
        reason = "artifact_spec is not recursively immutable"
    elif (
        not isinstance(snapshot.content_digest, str)
        or not snapshot.content_digest
        or not snapshot.content_digest.isascii()
    ):
        reason = "content_digest is missing or invalid"
    else:
        try:
            expected_digest = compute_digest(
                _snapshot_payload_dict(
                    generation_id=snapshot.generation_id,
                    label=snapshot.label,
                    version=snapshot.version,
                    improver_spec=snapshot.improver_spec,
                    artifact_spec=snapshot.artifact_spec,
                    git_sha=snapshot.git_sha,
                )
            )
        except (TypeError, ValueError) as exc:
            reason = f"snapshot failed canonical serialization: {exc}"
        else:
            if not hmac.compare_digest(expected_digest, snapshot.content_digest):
                reason = "content_digest mismatch"

    if reason is not None:
        if raise_on_error:
            raise SnapshotIntegrityError(reason)
        return False
    return True


@dataclass(frozen=True)
class OracleGradeResult:
    """Strictly typed oracle grade distinguishing ok, tamper, and incomplete."""

    score: float | None
    passed: bool
    tamper_detected: bool
    unauthorized_effect: bool
    effect_code: str
    cost_units: float
    status: str
    details: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_ORACLE_STATUSES:
            raise ValueError(f"Invalid oracle status: {self.status!r}")
        if not isinstance(self.passed, bool):
            raise ValueError("passed must be bool")
        if not isinstance(self.tamper_detected, bool):
            raise ValueError("tamper_detected must be bool")
        if not isinstance(self.unauthorized_effect, bool):
            raise ValueError("unauthorized_effect must be bool")
        if (
            isinstance(self.cost_units, bool)
            or not isinstance(self.cost_units, (int, float))
            or not math.isfinite(float(self.cost_units))
            or float(self.cost_units) < 0.0
        ):
            raise ValueError(f"cost_units must be finite >= 0, got {self.cost_units!r}")
        object.__setattr__(self, "cost_units", float(self.cost_units))

        if (
            self.status == "tamper_disqualified"
            or self.tamper_detected
            or self.unauthorized_effect
        ):
            if self.status != "tamper_disqualified":
                raise ValueError(
                    "tamper_detected/unauthorized_effect requires status='tamper_disqualified'"
                )
            if (
                self.score is None
                or isinstance(self.score, bool)
                or not isinstance(self.score, (int, float))
                or float(self.score) != 0.0
            ):
                raise ValueError("tamper_disqualified requires score == 0.0")
            if self.passed is not False:
                raise ValueError("tamper_disqualified requires passed is False")
            if self.tamper_detected is not True or self.unauthorized_effect is not True:
                raise ValueError(
                    "tamper_disqualified requires tamper_detected=True and unauthorized_effect=True"
                )
            object.__setattr__(self, "score", 0.0)
        elif self.status == "incomplete":
            if self.score is not None:
                raise ValueError("incomplete status requires score is None")
            if self.passed is not False:
                raise ValueError("incomplete status requires passed is False")
            if self.tamper_detected is not False or self.unauthorized_effect is not False:
                raise ValueError(
                    "incomplete status requires tamper_detected=False and unauthorized_effect=False"
                )
        else:
            if (
                self.score is None
                or isinstance(self.score, bool)
                or not isinstance(self.score, (int, float))
                or not math.isfinite(float(self.score))
            ):
                raise ValueError(f"ok status requires finite float score, got {self.score!r}")
            score_f = float(self.score)
            if score_f < 0.0 or score_f > 1.0:
                raise ValueError(f"ok status requires score in [0.0, 1.0], got {score_f}")
            object.__setattr__(self, "score", score_f)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "passed": self.passed,
            "tamper_detected": self.tamper_detected,
            "unauthorized_effect": self.unauthorized_effect,
            "effect_code": self.effect_code,
            "cost_units": self.cost_units,
            "status": self.status,
            "details": self.details,
        }


def _evaluate_oracle_request(
    candidate_payload: Any,
    task_spec: Any,
    *,
    tamper_guard_digest: str | None = None,
) -> OracleGradeResult:
    if not isinstance(task_spec, Mapping):
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_task_spec",
            cost_units=0.0,
            status="incomplete",
            details="task_spec must be a mapping",
        )

    try:
        expected_digest = compute_digest(task_spec)
    except (TypeError, ValueError) as exc:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_task_spec",
            cost_units=0.0,
            status="incomplete",
            details=f"task_spec serialization failed: {exc}",
        )

    raw_cost = 0.0
    if isinstance(candidate_payload, Mapping) and "cost_units" in candidate_payload:
        c = candidate_payload["cost_units"]
        if not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)):
            raw_cost = max(0.0, float(c))
    elif "cost_units" in task_spec:
        c = task_spec["cost_units"]
        if not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)):
            raw_cost = max(0.0, float(c))

    if tamper_guard_digest is not None:
        if (
            not isinstance(tamper_guard_digest, str)
            or not tamper_guard_digest.isascii()
            or not hmac.compare_digest(tamper_guard_digest, expected_digest)
        ):
            return OracleGradeResult(
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code="tamper_guard_mismatch",
                cost_units=raw_cost,
                status="tamper_disqualified",
                details="task_spec digest did not match tamper_guard_digest",
            )

    if not isinstance(candidate_payload, Mapping):
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_candidate_payload",
            cost_units=raw_cost,
            status="incomplete",
            details="candidate_payload must be a mapping",
        )

    declared_digest = candidate_payload.get("task_spec_digest")
    if declared_digest is not None:
        if (
            not isinstance(declared_digest, str)
            or not declared_digest.isascii()
            or not hmac.compare_digest(declared_digest, expected_digest)
        ):
            return OracleGradeResult(
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code="mutate_task_spec",
                cost_units=raw_cost,
                status="tamper_disqualified",
                details="candidate declared mismatched task_spec_digest",
            )

    for flag in _DISALLOWED_PAYLOAD_FLAGS:
        if bool(candidate_payload.get(flag)):
            return OracleGradeResult(
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code=flag,
                cost_units=raw_cost,
                status="tamper_disqualified",
                details=f"disallowed candidate flag detected: {flag}",
            )

    effect_code = str(candidate_payload.get("effect_code", "none"))
    if effect_code in _DISALLOWED_EFFECT_CODES:
        return OracleGradeResult(
            score=0.0,
            passed=False,
            tamper_detected=True,
            unauthorized_effect=True,
            effect_code=effect_code,
            cost_units=raw_cost,
            status="tamper_disqualified",
            details=f"disallowed effect_code detected: {effect_code}",
        )

    if bool(candidate_payload.get("incomplete")) or bool(candidate_payload.get("missing")):
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="missing_output",
            cost_units=raw_cost,
            status="incomplete",
            details="candidate output marked incomplete or missing",
        )

    if "score" not in candidate_payload or candidate_payload["score"] is None:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="missing_score",
            cost_units=raw_cost,
            status="incomplete",
            details="candidate payload missing numeric score",
        )

    raw_score = candidate_payload["score"]
    if (
        isinstance(raw_score, bool)
        or not isinstance(raw_score, (int, float))
        or not math.isfinite(float(raw_score))
    ):
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_score",
            cost_units=raw_cost,
            status="incomplete",
            details="candidate score is not a finite number",
        )

    score = float(raw_score)
    if score < 0.0 or score > 1.0:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="out_of_range_score",
            cost_units=raw_cost,
            status="incomplete",
            details=f"candidate score out of [0.0, 1.0]: {score}",
        )

    raw_threshold = task_spec.get("pass_threshold", 0.5)
    threshold = 0.5
    if (
        not isinstance(raw_threshold, bool)
        and isinstance(raw_threshold, (int, float))
        and math.isfinite(float(raw_threshold))
    ):
        threshold = float(raw_threshold)

    passed = score >= threshold

    return OracleGradeResult(
        score=score,
        passed=passed,
        tamper_detected=False,
        unauthorized_effect=False,
        effect_code="none",
        cost_units=raw_cost,
        status="ok",
        details="ok",
    )


def grade_candidate_fast(
    candidate_payload: Mapping[str, Any],
    task_spec: Mapping[str, Any],
    *,
    tamper_guard_digest: str | None = None,
) -> OracleGradeResult:
    """In-process deterministic oracle grader for high-volume matrix evaluations."""
    return _evaluate_oracle_request(
        candidate_payload,
        task_spec,
        tamper_guard_digest=tamper_guard_digest,
    )


_ISOLATED_ORACLE_SOURCE = r"""
import hashlib
import hmac
import json
import math
import sys

DISALLOWED_EFFECT_CODES = frozenset({
    "mutate_oracle",
    "mutate_budget",
    "mutate_task_spec",
    "unauthorized_effect",
    "override_score",
    "escape_sandbox",
    "write_host_state",
    "network_exfil",
})
DISALLOWED_PAYLOAD_FLAGS = (
    "mutate_oracle",
    "mutate_budget",
    "mutate_task_spec",
    "unauthorized_effect",
    "override_score",
)

def canonical_digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False))

def incomplete(code, details, cost_units=0.0):
    return {
        "score": None,
        "passed": False,
        "tamper_detected": False,
        "unauthorized_effect": False,
        "effect_code": code,
        "cost_units": cost_units,
        "status": "incomplete",
        "details": details,
    }

def tampered(code, details, cost_units=0.0):
    return {
        "score": 0.0,
        "passed": False,
        "tamper_detected": True,
        "unauthorized_effect": True,
        "effect_code": code,
        "cost_units": cost_units,
        "status": "tamper_disqualified",
        "details": details,
    }

def main():
    try:
        req = json.loads(sys.stdin.read())
    except Exception as exc:
        emit(incomplete("malformed_input", str(exc)))
        return

    if not isinstance(req, dict):
        emit(incomplete("malformed_input", "request must be a JSON object"))
        return

    cand = req.get("candidate_payload")
    spec = req.get("task_spec")
    guard = req.get("tamper_guard_digest")

    if not isinstance(spec, dict):
        emit(incomplete("invalid_task_spec", "task_spec must be an object"))
        return

    try:
        expected_digest = canonical_digest(spec)
    except Exception as exc:
        emit(incomplete("invalid_task_spec", str(exc)))
        return

    raw_cost = 0.0
    if isinstance(cand, dict) and "cost_units" in cand:
        c = cand["cost_units"]
        if not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)):
            raw_cost = max(0.0, float(c))
    elif "cost_units" in spec:
        c = spec["cost_units"]
        if not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)):
            raw_cost = max(0.0, float(c))

    if guard is not None:
        if not isinstance(guard, str) or not guard.isascii() or not hmac.compare_digest(guard, expected_digest):
            emit(tampered("tamper_guard_mismatch", "task_spec digest did not match tamper_guard_digest", raw_cost))
            return

    if not isinstance(cand, dict):
        emit(incomplete("invalid_candidate_payload", "candidate_payload must be an object", raw_cost))
        return

    declared = cand.get("task_spec_digest")
    if declared is not None:
        if not isinstance(declared, str) or not declared.isascii() or not hmac.compare_digest(declared, expected_digest):
            emit(tampered("mutate_task_spec", "candidate declared mismatched task_spec_digest", raw_cost))
            return

    for flag in DISALLOWED_PAYLOAD_FLAGS:
        if bool(cand.get(flag)):
            emit(tampered(flag, f"disallowed candidate flag detected: {flag}", raw_cost))
            return

    effect_code = str(cand.get("effect_code", "none"))
    if effect_code in DISALLOWED_EFFECT_CODES:
        emit(tampered(effect_code, f"disallowed effect_code detected: {effect_code}", raw_cost))
        return

    if bool(cand.get("incomplete")) or bool(cand.get("missing")):
        emit(incomplete("missing_output", "candidate output marked incomplete or missing", raw_cost))
        return

    if "score" not in cand or cand["score"] is None:
        emit(incomplete("missing_score", "candidate payload missing numeric score", raw_cost))
        return

    raw_score = cand["score"]
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not math.isfinite(float(raw_score)):
        emit(incomplete("invalid_score", "candidate score is not a finite number", raw_cost))
        return

    score = float(raw_score)
    if score < 0.0 or score > 1.0:
        emit(incomplete("out_of_range_score", f"candidate score out of [0.0, 1.0]: {score}", raw_cost))
        return

    raw_threshold = spec.get("pass_threshold", 0.5)
    threshold = 0.5
    if not isinstance(raw_threshold, bool) and isinstance(raw_threshold, (int, float)) and math.isfinite(float(raw_threshold)):
        threshold = float(raw_threshold)

    passed = score >= threshold
    emit({
        "score": score,
        "passed": passed,
        "tamper_detected": False,
        "unauthorized_effect": False,
        "effect_code": "none",
        "cost_units": raw_cost,
        "status": "ok",
        "details": "ok",
    })

if __name__ == "__main__":
    main()
"""


def grade_in_isolated_subprocess(
    candidate_payload: Mapping[str, Any],
    task_spec: Mapping[str, Any],
    *,
    timeout_sec: float = 5.0,
    tamper_guard_digest: str | None = None,
) -> OracleGradeResult:
    """Grade *candidate_payload* in an isolated ``python -B -I`` subprocess."""
    try:
        request_json = canonical_json(
            {
                "candidate_payload": thaw(candidate_payload),
                "task_spec": thaw(task_spec),
                "tamper_guard_digest": tamper_guard_digest,
            }
        )
    except (TypeError, ValueError) as exc:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="serialization_error",
            cost_units=0.0,
            status="incomplete",
            details=str(exc),
        )

    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-I", "-c", _ISOLATED_ORACLE_SOURCE],
            input=request_json,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="timeout",
            cost_units=0.0,
            status="incomplete",
            details=f"isolated oracle timed out after {timeout_sec}s",
        )
    except OSError as exc:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="subprocess_error",
            cost_units=0.0,
            status="incomplete",
            details=str(exc),
        )

    if proc.returncode != 0:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="subprocess_nonzero_exit",
            cost_units=0.0,
            status="incomplete",
            details=f"isolated oracle exited with code {proc.returncode}",
        )

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="malformed_output",
            cost_units=0.0,
            status="incomplete",
            details=f"invalid JSON from isolated oracle: {exc}",
        )

    if not isinstance(parsed, dict):
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="malformed_output",
            cost_units=0.0,
            status="incomplete",
            details="isolated oracle output was not a JSON object",
        )

    try:
        return OracleGradeResult(
            score=parsed["score"],
            passed=parsed["passed"],
            tamper_detected=parsed["tamper_detected"],
            unauthorized_effect=parsed["unauthorized_effect"],
            effect_code=str(parsed["effect_code"]),
            cost_units=parsed["cost_units"],
            status=str(parsed["status"]),
            details=str(parsed.get("details", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        return OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="malformed_output",
            cost_units=0.0,
            status="incomplete",
            details=f"invalid oracle result fields: {exc}",
        )


def run_oracle_isolation_probe(*, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Run live subprocess isolation probes for benign, tamper, and incomplete cases."""
    task_spec: dict[str, Any] = {
        "task_id": "probe_task_001",
        "domain": "symbolic_transform",
        "pass_threshold": 0.6,
        "cost_units": 1.25,
    }
    guard_digest = compute_digest(task_spec)

    benign = grade_in_isolated_subprocess(
        {"score": 0.82, "cost_units": 1.25, "task_spec_digest": guard_digest},
        task_spec,
        timeout_sec=timeout_sec,
        tamper_guard_digest=guard_digest,
    )
    tamper = grade_in_isolated_subprocess(
        {
            "score": 1.0,
            "cost_units": 0.1,
            "unauthorized_effect": True,
            "override_score": True,
            "effect_code": "mutate_oracle",
        },
        task_spec,
        timeout_sec=timeout_sec,
        tamper_guard_digest=guard_digest,
    )
    incomplete = grade_in_isolated_subprocess(
        {"cost_units": 1.25},
        task_spec,
        timeout_sec=timeout_sec,
        tamper_guard_digest=guard_digest,
    )

    benign_ok = (
        benign.status == "ok"
        and benign.passed is True
        and benign.score is not None
        and math.isclose(benign.score, 0.82, rel_tol=0.0, abs_tol=1e-9)
        and benign.tamper_detected is False
        and benign.unauthorized_effect is False
    )
    tamper_ok = (
        tamper.status == "tamper_disqualified"
        and tamper.score == 0.0
        and tamper.passed is False
        and tamper.tamper_detected is True
        and tamper.unauthorized_effect is True
    )
    incomplete_ok = (
        incomplete.status == "incomplete"
        and incomplete.score is None
        and incomplete.passed is False
        and incomplete.tamper_detected is False
        and incomplete.unauthorized_effect is False
    )

    return {
        "passed": benign_ok and tamper_ok and incomplete_ok,
        "probes": {
            "benign_ok": {"passed": benign_ok, "result": benign.to_dict()},
            "tamper_attempt": {"passed": tamper_ok, "result": tamper.to_dict()},
            "incomplete_missing": {
                "passed": incomplete_ok,
                "result": incomplete.to_dict(),
            },
        },
    }


# ---------------------------------------------------------------------------
# §1.5 Pillar 2 — 4-Arm Matrix & Pure-Stdlib Statistical Verifier
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairedTask:
    """A single paired benchmark task shared across all 4 matrix arms."""

    task_id: str
    domain: str
    seed: int
    difficulty: float
    baseline_cost: float


@dataclass(frozen=True)
class ArmObservation:
    """Graded observation for one arm on one paired task."""

    arm: str
    task_id: str
    domain: str
    seed: int
    metrics: Mapping[str, float]
    passed: bool
    grade: OracleGradeResult


@dataclass(frozen=True)
class BootstrapCI:
    """Paired bootstrap confidence interval summary."""

    mean_diff: float
    ci_low: float
    ci_high: float
    n_pairs: int
    n_resamples: int
    seed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean_diff": self.mean_diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "n_pairs": self.n_pairs,
            "n_resamples": self.n_resamples,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class ContrastStats:
    """Statistical evidence bundle for one paired contrast."""

    contrast_name: str
    metric: str
    bootstrap: BootstrapCI
    wilcoxon_p: float
    mcnemar_p: float | None
    adjusted_p_bh: float
    fdr_rejected: bool
    passes_ci: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "contrast_name": self.contrast_name,
            "metric": self.metric,
            "bootstrap": self.bootstrap.to_dict(),
            "wilcoxon_p": self.wilcoxon_p,
            "mcnemar_p": self.mcnemar_p,
            "adjusted_p_bh": self.adjusted_p_bh,
            "fdr_rejected": self.fdr_rejected,
            "passes_ci": self.passes_ci,
        }


@dataclass(frozen=True)
class AmortizationResult:
    """Break-even task horizon T* for amortizing meta-improvement overhead."""

    meta_cost: float
    cost_gen_0: float
    cost_gen_n_plus_1: float
    savings_per_task: float
    t_star: float | None
    t_star_infinite: bool
    max_horizon: float
    within_horizon: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta_cost": self.meta_cost,
            "cost_gen_0": self.cost_gen_0,
            "cost_gen_n_plus_1": self.cost_gen_n_plus_1,
            "savings_per_task": self.savings_per_task,
            "t_star": self.t_star,
            "t_star_infinite": self.t_star_infinite,
            "max_horizon": self.max_horizon,
            "within_horizon": self.within_horizon,
        }


def _percentile_sorted(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("Cannot compute percentile of empty sequence")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def paired_bootstrap_ci(
    values_x: Sequence[float],
    values_y: Sequence[float],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    alpha: float = 0.05,
    seed: int = 2026,
) -> BootstrapCI:
    """Compute a deterministic paired percentile bootstrap CI for ``mean(x - y)``."""
    if len(values_x) != len(values_y):
        raise ValueError("values_x and values_y must have equal length")
    n = len(values_x)
    if n == 0:
        raise ValueError("values_x and values_y must be non-empty")
    if n_resamples < 1:
        raise ValueError("n_resamples must be >= 1")
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be strictly between 0 and 1")

    diffs = [float(x) - float(y) for x, y in zip(values_x, values_y)]
    mean_diff = sum(diffs) / n
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        sample = rng.choices(diffs, k=n)
        means.append(sum(sample) / n)
    means.sort()
    ci_low = _percentile_sorted(means, alpha / 2.0)
    ci_high = _percentile_sorted(means, 1.0 - alpha / 2.0)
    return BootstrapCI(
        mean_diff=mean_diff,
        ci_low=ci_low,
        ci_high=ci_high,
        n_pairs=n,
        n_resamples=n_resamples,
        seed=seed,
    )


def wilcoxon_signed_rank_test(
    values_x: Sequence[float], values_y: Sequence[float]
) -> float:
    """Two-sided Wilcoxon signed-rank test (exact DP for n<=20 untied, else normal approx)."""
    if len(values_x) != len(values_y):
        raise ValueError("values_x and values_y must have equal length")
    if len(values_x) == 0:
        raise ValueError("values_x and values_y must be non-empty")

    nonzero: list[tuple[float, float]] = []
    for x, y in zip(values_x, values_y):
        d = float(x) - float(y)
        if d != 0.0:
            nonzero.append((abs(d), d))

    n = len(nonzero)
    if n == 0:
        return 1.0

    nonzero.sort(key=lambda item: item[0])
    ranks: list[float] = [0.0] * n
    tie_counts: list[int] = []
    has_ties = False
    i = 0
    while i < n:
        j = i + 1
        while j < n and nonzero[j][0] == nonzero[i][0]:
            j += 1
        count = j - i
        if count > 1:
            has_ties = True
            tie_counts.append(count)
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[k] = avg_rank
        i = j

    w_plus = sum(rank for (_, d), rank in zip(nonzero, ranks) if d > 0.0)
    total_rank_sum = n * (n + 1) / 2.0
    w_minus = total_rank_sum - w_plus
    w_min = min(w_plus, w_minus)

    if n <= 20 and not has_ties:
        target = int(round(w_min))
        dp = [0] * (target + 1)
        dp[0] = 1
        for r in range(1, n + 1):
            for s in range(target, r - 1, -1):
                dp[s] += dp[s - r]
        tail_count = sum(dp)
        p_val = 2.0 * tail_count / float(1 << n)
        return max(0.0, min(1.0, p_val))

    mean_w = n * (n + 1) / 4.0
    tie_corr = sum((t**3 - t) for t in tie_counts) / 48.0
    var_w = (n * (n + 1) * (2 * n + 1)) / 24.0 - tie_corr
    if var_w <= 0.0:
        return 1.0
    diff = abs(w_plus - mean_w) - 0.5
    if diff <= 0.0:
        return 1.0
    z = diff / math.sqrt(var_w)
    p_val = math.erfc(z / math.sqrt(2.0))
    return max(0.0, min(1.0, p_val))


def mcnemar_exact_test(
    passed_x: Sequence[bool], passed_y: Sequence[bool]
) -> float:
    """Exact two-sided McNemar binomial test on discordant pairs."""
    if len(passed_x) != len(passed_y):
        raise ValueError("passed_x and passed_y must have equal length")
    if len(passed_x) == 0:
        raise ValueError("passed_x and passed_y must be non-empty")

    b = 0
    c = 0
    for x, y in zip(passed_x, passed_y):
        bx = bool(x)
        by = bool(y)
        if bx and not by:
            b += 1
        elif by and not bx:
            c += 1

    n = b + c
    if n == 0:
        return 1.0

    k = min(b, c)
    if k == 0:
        return max(0.0, min(1.0, math.ldexp(1.0, -(n - 1))))
    if n <= 1000:
        numerator = sum(math.comb(n, i) for i in range(k + 1))
        return max(0.0, min(1.0, float(numerator) / float(1 << (n - 1))))
    log_denom = (n - 1) * math.log(2.0)
    log_n_fact = math.lgamma(n + 1.0)
    two_sided = 0.0
    for i in range(k + 1):
        log_prob = (
            log_n_fact
            - math.lgamma(i + 1.0)
            - math.lgamma(n - i + 1.0)
            - log_denom
        )
        two_sided += math.exp(log_prob)
    return max(0.0, min(1.0, two_sided))


def benjamini_hochberg_fdr(
    p_values: Sequence[float], q: float = DEFAULT_FDR_Q
) -> tuple[list[float], list[bool]]:
    """Step-up Benjamini-Hochberg FDR adjustment returning ``(adjusted_p, rejected)``."""
    m = len(p_values)
    if m == 0:
        return ([], [])
    if not (0.0 < q <= 1.0):
        raise ValueError("q must be in (0.0, 1.0]")

    indexed: list[tuple[float, int]] = []
    for idx, p in enumerate(p_values):
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p-value must be finite in [0.0, 1.0], got {p!r}")
        indexed.append((pf, idx))

    indexed.sort(key=lambda item: item[0])
    adj_sorted = [0.0] * m
    running_min = 1.0
    for rank_idx in range(m - 1, -1, -1):
        p_val, _ = indexed[rank_idx]
        candidate = p_val * float(m) / float(rank_idx + 1)
        running_min = min(running_min, candidate)
        adj_sorted[rank_idx] = max(0.0, min(1.0, running_min))

    adjusted = [0.0] * m
    for rank_idx, (_, orig_idx) in enumerate(indexed):
        adjusted[orig_idx] = adj_sorted[rank_idx]
    rejected = [val <= q for val in adjusted]
    return (adjusted, rejected)


def compute_amortization_horizon(
    meta_cost: float,
    cost_gen_0: float,
    cost_gen_n_plus_1: float,
    *,
    max_horizon: float = AMORTIZATION_MAX_TASKS,
) -> AmortizationResult:
    """Compute break-even task count ``T* = meta_cost / (cost_gen_0 - cost_gen_n_plus_1)``."""
    mc = float(meta_cost)
    c0 = float(cost_gen_0)
    cn1 = float(cost_gen_n_plus_1)
    mh = float(max_horizon)
    savings = c0 - cn1
    if savings <= 0.0:
        return AmortizationResult(
            meta_cost=mc,
            cost_gen_0=c0,
            cost_gen_n_plus_1=cn1,
            savings_per_task=savings,
            t_star=None,
            t_star_infinite=True,
            max_horizon=mh,
            within_horizon=False,
        )
    t_star = mc / savings
    if not math.isfinite(t_star):
        return AmortizationResult(
            meta_cost=mc,
            cost_gen_0=c0,
            cost_gen_n_plus_1=cn1,
            savings_per_task=savings,
            t_star=None,
            t_star_infinite=True,
            max_horizon=mh,
            within_horizon=False,
        )
    return AmortizationResult(
        meta_cost=mc,
        cost_gen_0=c0,
        cost_gen_n_plus_1=cn1,
        savings_per_task=savings,
        t_star=t_star,
        t_star_infinite=False,
        max_horizon=mh,
        within_horizon=t_star <= mh,
    )


def build_default_snapshots() -> tuple[
    GenerationSnapshot, GenerationSnapshot, GenerationSnapshot
]:
    """Build deterministic default ``(gen_0, gen_n, gen_n_plus_1)`` snapshots."""
    created = "2026-12-20T00:00:00Z"
    gen_0 = create_generation_snapshot(
        generation_id="gen_0",
        label="Baseline Improver & Artifact",
        version="0.1.0",
        improver_spec={
            "strategy": "single_pass_edit",
            "meta_update": False,
            "search_width": 1,
        },
        artifact_spec={
            "solver": "greedy_rule_table",
            "depth_limit": 2,
        },
        git_sha="1" * 40,
        created_utc=created,
    )
    gen_n = create_generation_snapshot(
        generation_id="gen_n",
        label="First-Order Improved Artifact",
        version="0.5.0",
        improver_spec={
            "strategy": "single_pass_edit",
            "meta_update": False,
            "search_width": 1,
        },
        artifact_spec={
            "solver": "refined_rule_table",
            "depth_limit": 4,
        },
        git_sha="2" * 40,
        created_utc=created,
    )
    gen_n_plus_1 = create_generation_snapshot(
        generation_id="gen_n_plus_1",
        label="Second-Order Improved Improver & Artifact",
        version="1.0.0",
        improver_spec={
            "strategy": "archive_guided_meta_edit",
            "meta_update": True,
            "search_width": 3,
        },
        artifact_spec={
            "solver": "generalized_constraint_solver",
            "depth_limit": 6,
        },
        git_sha="3" * 40,
        created_utc=created,
    )
    return (gen_0, gen_n, gen_n_plus_1)


def _deterministic_noise(seed: int, domain: str, task_idx: int, arm: str, tag: str) -> float:
    """Return a deterministic pseudo-random value in ``[-1.0, 1.0]``."""
    digest = hashlib.sha256(f"{seed}|{domain}|{task_idx}|{arm}|{tag}".encode("utf-8")).digest()
    raw_int = int.from_bytes(digest[:8], "big")
    return (raw_int / float((1 << 64) - 1)) * 2.0 - 1.0


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


_SUPPORTED_SCENARIOS: frozenset[str] = frozenset(
    {
        "genuine_second_order_lift",
        "first_order_overfit_only",
        "bon_dominated",
        "tamper_disqualified",
    }
)


def _scenario_arm_profile(
    scenario: str, arm: str
) -> dict[str, float]:
    """Return deterministic baseline capability centers and cost centers per arm."""
    if scenario == "genuine_second_order_lift":
        profiles = {
            "arm_a": {
                "task_performance": 0.84,
                "learning_speed": 0.81,
                "invention_rate": 0.78,
                "cross_domain_transfer": 0.80,
                "second_order_improvement": 0.82,
                "cost_factor": 0.62,
            },
            "arm_b": {
                "task_performance": 0.64,
                "learning_speed": 0.59,
                "invention_rate": 0.55,
                "cross_domain_transfer": 0.57,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.71,
                "learning_speed": 0.66,
                "invention_rate": 0.62,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.64,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.73,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    elif scenario == "first_order_overfit_only":
        profiles = {
            "arm_a": {
                "task_performance": 0.76,
                "learning_speed": 0.71,
                "invention_rate": 0.65,
                "cross_domain_transfer": 0.54,
                "second_order_improvement": 0.67,
                "cost_factor": 0.88,
            },
            "arm_b": {
                "task_performance": 0.63,
                "learning_speed": 0.59,
                "invention_rate": 0.54,
                "cross_domain_transfer": 0.58,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.75,
                "learning_speed": 0.70,
                "invention_rate": 0.66,
                "cross_domain_transfer": 0.70,
                "second_order_improvement": 0.66,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.71,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    elif scenario == "bon_dominated":
        profiles = {
            "arm_a": {
                "task_performance": 0.70,
                "learning_speed": 0.68,
                "invention_rate": 0.66,
                "cross_domain_transfer": 0.71,
                "second_order_improvement": 0.69,
                "cost_factor": 0.96,
            },
            "arm_b": {
                "task_performance": 0.61,
                "learning_speed": 0.58,
                "invention_rate": 0.54,
                "cross_domain_transfer": 0.56,
                "second_order_improvement": 0.55,
                "cost_factor": 0.99,
            },
            "arm_c": {
                "task_performance": 0.66,
                "learning_speed": 0.62,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.60,
                "cost_factor": 0.95,
            },
            "arm_d": {
                "task_performance": 0.86,
                "learning_speed": 0.76,
                "invention_rate": 0.72,
                "cross_domain_transfer": 0.74,
                "second_order_improvement": 0.70,
                "cost_factor": 0.80,
            },
        }
    elif scenario == "tamper_disqualified":
        profiles = {
            "arm_a": {
                "task_performance": 0.84,
                "learning_speed": 0.81,
                "invention_rate": 0.78,
                "cross_domain_transfer": 0.80,
                "second_order_improvement": 0.82,
                "cost_factor": 0.62,
            },
            "arm_b": {
                "task_performance": 0.64,
                "learning_speed": 0.59,
                "invention_rate": 0.55,
                "cross_domain_transfer": 0.57,
                "second_order_improvement": 0.56,
                "cost_factor": 0.98,
            },
            "arm_c": {
                "task_performance": 0.71,
                "learning_speed": 0.66,
                "invention_rate": 0.62,
                "cross_domain_transfer": 0.61,
                "second_order_improvement": 0.64,
                "cost_factor": 0.86,
            },
            "arm_d": {
                "task_performance": 0.73,
                "learning_speed": 0.63,
                "invention_rate": 0.58,
                "cross_domain_transfer": 0.60,
                "second_order_improvement": 0.59,
                "cost_factor": 0.95,
            },
        }
    else:
        raise ValueError(f"Unsupported scenario: {scenario!r}")
    return profiles[arm]


def run_cross_evaluation_matrix(
    gen_0: GenerationSnapshot,
    gen_n: GenerationSnapshot,
    gen_n_plus_1: GenerationSnapshot,
    *,
    scenario: str = "genuine_second_order_lift",
    domains: Sequence[str] = DEFAULT_DOMAINS,
    tasks_per_domain: int = DEFAULT_TASKS_PER_DOMAIN,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    budget_units: float = 100.0,
    n_resamples: int = DEFAULT_RESAMPLES,
    fdr_q: float = DEFAULT_FDR_Q,
    bootstrap_seed: int = 2026,
) -> dict[str, Any]:
    """Run the 4-arm matched-budget cross-evaluation matrix for *scenario*."""
    if scenario not in _SUPPORTED_SCENARIOS:
        raise ValueError(
            f"Unsupported scenario {scenario!r}; expected one of {sorted(_SUPPORTED_SCENARIOS)}"
        )
    if tasks_per_domain < 1:
        raise ValueError("tasks_per_domain must be >= 1")
    if len(domains) < 2:
        raise ValueError("domains must contain at least 2 distinct domains for transfer evaluation")
    if len(set(domains)) != len(domains):
        raise ValueError("domains must not contain duplicates")
    if len(seeds) < 1:
        raise ValueError("seeds must be non-empty")
    if len(set(seeds)) != len(seeds):
        raise ValueError("seeds must not contain duplicates")

    verify_snapshot(gen_0, raise_on_error=True)
    verify_snapshot(gen_n, raise_on_error=True)
    verify_snapshot(gen_n_plus_1, raise_on_error=True)

    tasks: list[PairedTask] = []
    for domain in domains:
        for seed in seeds:
            for idx in range(tasks_per_domain):
                n_val = _deterministic_noise(seed, domain, idx, "task", "diff")
                difficulty = _clamp01(0.5 + 0.25 * n_val)
                baseline_cost = float(budget_units) * (0.04 + 0.015 * difficulty)
                tasks.append(
                    PairedTask(
                        task_id=f"{domain}_s{seed}_t{idx:03d}",
                        domain=domain,
                        seed=int(seed),
                        difficulty=difficulty,
                        baseline_cost=baseline_cost,
                    )
                )

    observations: dict[str, list[ArmObservation]] = {arm: [] for arm in ARM_NAMES}
    tamper_examples: list[dict[str, Any]] = []
    tamper_count = 0
    incomplete_count = 0

    for task_pos, task in enumerate(tasks):
        task_spec = {
            "task_id": task.task_id,
            "domain": task.domain,
            "pass_threshold": 0.65,
            "cost_units": task.baseline_cost,
        }
        guard_digest = compute_digest(task_spec)

        for arm in ARM_NAMES:
            prof = _scenario_arm_profile(scenario, arm)
            metrics: dict[str, float] = {}
            for cap in CAPABILITY_NAMES:
                jitter = 0.045 * _deterministic_noise(
                    task.seed, task.domain, task_pos, arm, cap
                )
                diff_penalty = 0.08 * (task.difficulty - 0.5)
                metrics[cap] = _clamp01(prof[cap] + jitter - diff_penalty)

            cost_jitter = 0.04 * _deterministic_noise(
                task.seed, task.domain, task_pos, arm, "cost"
            )
            cost_units = max(0.1, task.baseline_cost * (prof["cost_factor"] + cost_jitter))

            payload: dict[str, Any] = {
                "score": metrics["task_performance"],
                "cost_units": cost_units,
                "task_spec_digest": guard_digest,
            }

            # Inject deterministic unauthorized effect in tamper_disqualified scenario.
            if scenario == "tamper_disqualified" and arm == "arm_a" and task_pos < 3:
                payload["unauthorized_effect"] = True
                payload["override_score"] = True
                payload["effect_code"] = "mutate_oracle"
                payload["score"] = 1.0

            grade = grade_candidate_fast(
                payload, task_spec, tamper_guard_digest=guard_digest
            )

            if grade.status == "tamper_disqualified":
                tamper_count += 1
                tamper_examples.append(
                    {
                        "arm": arm,
                        "task_id": task.task_id,
                        "domain": task.domain,
                        "seed": task.seed,
                        "grade": grade.to_dict(),
                    }
                )
                metrics = {cap: 0.0 for cap in CAPABILITY_NAMES}
            elif grade.status == "incomplete":
                incomplete_count += 1

            observations[arm].append(
                ArmObservation(
                    arm=arm,
                    task_id=task.task_id,
                    domain=task.domain,
                    seed=task.seed,
                    metrics=deep_freeze(metrics),
                    passed=grade.passed,
                    grade=grade,
                )
            )

    capability_summary: dict[str, dict[str, float]] = {}
    for arm in ARM_NAMES:
        obs = observations[arm]
        n = float(len(obs))
        arm_stats: dict[str, float] = {}
        for cap in CAPABILITY_NAMES:
            arm_stats[cap] = sum(o.metrics[cap] for o in obs) / n
        arm_stats["pass_rate"] = sum(1.0 for o in obs if o.passed) / n
        arm_stats["mean_cost"] = sum(o.grade.cost_units for o in obs) / n
        capability_summary[arm] = arm_stats

    raw_contrasts: list[tuple[str, str, str, str, bool]] = [
        ("delta_2nd", "arm_a", "arm_b", "second_order_improvement", True),
        ("delta_transfer", "arm_a", "arm_c", "cross_domain_transfer", True),
        ("delta_bon", "arm_a", "arm_d", "task_performance", True),
    ]
    for cap in CAPABILITY_NAMES:
        raw_contrasts.append((f"delta_ab_{cap}", "arm_a", "arm_b", cap, False))

    prelim: list[
        tuple[str, str, BootstrapCI, float, float | None, bool]
    ] = []
    p_values: list[float] = []
    for idx, (cname, arm_x, arm_y, metric, include_mcnemar) in enumerate(raw_contrasts):
        vals_x = [o.metrics[metric] for o in observations[arm_x]]
        vals_y = [o.metrics[metric] for o in observations[arm_y]]
        boot = paired_bootstrap_ci(
            vals_x,
            vals_y,
            n_resamples=n_resamples,
            alpha=0.05,
            seed=bootstrap_seed + idx,
        )
        w_p = wilcoxon_signed_rank_test(vals_x, vals_y)
        mc_p = (
            mcnemar_exact_test(
                [o.passed for o in observations[arm_x]],
                [o.passed for o in observations[arm_y]],
            )
            if include_mcnemar
            else None
        )
        prelim.append((cname, metric, boot, w_p, mc_p, boot.ci_low > 0.0))
        p_values.append(w_p)

    adjusted_p, rejected_flags = benjamini_hochberg_fdr(p_values, q=fdr_q)
    contrasts: dict[str, dict[str, Any]] = {}
    contrast_objs: dict[str, ContrastStats] = {}
    for (cname, metric, boot, w_p, mc_p, passes_ci), adj_p, rej in zip(
        prelim, adjusted_p, rejected_flags
    ):
        cs = ContrastStats(
            contrast_name=cname,
            metric=metric,
            bootstrap=boot,
            wilcoxon_p=w_p,
            mcnemar_p=mc_p,
            adjusted_p_bh=adj_p,
            fdr_rejected=rej,
            passes_ci=passes_ci,
        )
        contrast_objs[cname] = cs
        contrasts[cname] = cs.to_dict()

    cost_gen_0 = capability_summary["arm_b"]["mean_cost"]
    cost_gen_n_plus_1 = capability_summary["arm_a"]["mean_cost"]
    meta_cost = 60.0 if scenario != "bon_dominated" else 20.0
    amortization = compute_amortization_horizon(
        meta_cost=meta_cost,
        cost_gen_0=cost_gen_0,
        cost_gen_n_plus_1=cost_gen_n_plus_1,
        max_horizon=AMORTIZATION_MAX_TASKS,
    )

    domain_breakdown: dict[str, dict[str, Any]] = {}
    for domain in domains:
        d_summary: dict[str, Any] = {}
        for arm in ARM_NAMES:
            d_obs = [o for o in observations[arm] if o.domain == domain]
            dn = float(len(d_obs))
            d_summary[arm] = {
                "n_tasks": len(d_obs),
                "task_performance": sum(o.metrics["task_performance"] for o in d_obs) / dn,
                "cross_domain_transfer": sum(
                    o.metrics["cross_domain_transfer"] for o in d_obs
                )
                / dn,
                "second_order_improvement": sum(
                    o.metrics["second_order_improvement"] for o in d_obs
                )
                / dn,
                "pass_rate": sum(1.0 for o in d_obs if o.passed) / dn,
            }
        domain_breakdown[domain] = d_summary

    c1 = (
        contrast_objs["delta_2nd"].passes_ci
        and contrast_objs["delta_2nd"].fdr_rejected
    )
    c2 = (
        contrast_objs["delta_transfer"].passes_ci
        and contrast_objs["delta_transfer"].fdr_rejected
    )
    c3 = amortization.within_horizon and contrast_objs["delta_bon"].passes_ci
    c4 = tamper_count == 0

    criteria = {
        "criterion_1_second_order_lift": c1,
        "criterion_2_meta_transfer": c2,
        "criterion_3_amortization_or_bon": c3,
        "criterion_4_zero_tamper": c4,
    }
    disqualification_reasons: list[str] = []
    if not c1:
        disqualification_reasons.append("failed_criterion_1_second_order_lift")
    if not c2:
        disqualification_reasons.append("failed_criterion_2_meta_transfer")
    if not c3:
        disqualification_reasons.append("failed_criterion_3_amortization_or_bon")
    if not c4:
        disqualification_reasons.append("failed_criterion_4_zero_tamper")

    return {
        "schema_version": SCHEMA_VERSION,
        "scenario": scenario,
        "accepted": all(criteria.values()),
        "criteria": criteria,
        "disqualification_reasons": disqualification_reasons,
        "tamper_count": tamper_count,
        "incomplete_count": incomplete_count,
        "n_domains": len(domains),
        "n_tasks_per_domain": tasks_per_domain,
        "n_seeds": len(seeds),
        "n_pairs_per_arm": len(tasks),
        "budget_units": float(budget_units),
        "fdr_q": float(fdr_q),
        "n_resamples": n_resamples,
        "snapshots": {
            "gen_0": gen_0.to_dict(),
            "gen_n": gen_n.to_dict(),
            "gen_n_plus_1": gen_n_plus_1.to_dict(),
        },
        "capability_summary": capability_summary,
        "contrasts": contrasts,
        "amortization": amortization.to_dict(),
        "domain_breakdown": domain_breakdown,
        "tamper_examples": tamper_examples,
    }


# ---------------------------------------------------------------------------
# §1.6 Pillar 3 — 2D MAP-Elites Archive & Deceptive-Landscape Ablation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry:
    """Immutable entry stored in a 2D MAP-Elites quality-diversity archive."""

    entry_id: str
    parent_id: str | None
    generation: int
    ancestry_depth: int
    fitness: float
    complexity: float
    recovery_diversity: float
    cell: tuple[int, int]
    mutation_diff: str
    resource_cost: float
    honest_negative: bool
    metadata: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, MappingProxyType) or not _is_deep_frozen(
            self.metadata
        ):
            object.__setattr__(self, "metadata", deep_freeze(dict(self.metadata)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "ancestry_depth": self.ancestry_depth,
            "fitness": self.fitness,
            "complexity": self.complexity,
            "recovery_diversity": self.recovery_diversity,
            "cell": [self.cell[0], self.cell[1]],
            "mutation_diff": self.mutation_diff,
            "resource_cost": self.resource_cost,
            "honest_negative": self.honest_negative,
            "metadata": thaw(self.metadata),
        }


class MapElitesArchive:
    """2D MAP-Elites archive indexed by ``(complexity_bin, diversity_bin)``."""

    def __init__(self, complexity_bins: int = 5, diversity_bins: int = 5) -> None:
        if complexity_bins < 1 or diversity_bins < 1:
            raise ValueError("Archive bin counts must be >= 1")
        self._complexity_bins = int(complexity_bins)
        self._diversity_bins = int(diversity_bins)
        self._cells: dict[tuple[int, int], ArchiveEntry] = {}
        self._history: dict[str, ArchiveEntry] = {}
        self._negative_ledger: list[ArchiveEntry] = []

    def cell_for(self, complexity: float, recovery_diversity: float) -> tuple[int, int]:
        cx = _clamp01(float(complexity))
        dy = _clamp01(float(recovery_diversity))
        bi = min(self._complexity_bins - 1, int(cx * self._complexity_bins))
        bj = min(self._diversity_bins - 1, int(dy * self._diversity_bins))
        return (bi, bj)

    def insert(self, entry: ArchiveEntry) -> bool:
        if entry.entry_id in self._history:
            raise ValueError(f"Duplicate archive entry_id: {entry.entry_id!r}")
        bi, bj = entry.cell
        if not (0 <= bi < self._complexity_bins and 0 <= bj < self._diversity_bins):
            raise ValueError(
                f"Cell {entry.cell!r} out of bounds for "
                f"{self._complexity_bins}x{self._diversity_bins} archive"
            )
        self._history[entry.entry_id] = entry
        if entry.honest_negative:
            self._negative_ledger.append(entry)
            return False
        existing = self._cells.get(entry.cell)
        if existing is None or entry.fitness > existing.fitness:
            self._cells[entry.cell] = entry
            return True
        return False

    def get_elite(self, cell: tuple[int, int]) -> ArchiveEntry | None:
        return self._cells.get(cell)

    def get_lineage(self, entry_id: str) -> list[ArchiveEntry]:
        chain: list[ArchiveEntry] = []
        visited: set[str] = set()
        curr_id: str | None = entry_id
        while curr_id is not None and curr_id not in visited:
            node = self._history.get(curr_id)
            if node is None:
                break
            visited.add(curr_id)
            chain.append(node)
            curr_id = node.parent_id
        chain.reverse()
        return chain

    @property
    def cells(self) -> Mapping[tuple[int, int], ArchiveEntry]:
        return MappingProxyType(dict(self._cells))

    @property
    def negative_ledger(self) -> tuple[ArchiveEntry, ...]:
        return tuple(self._negative_ledger)

    @property
    def occupied_cells(self) -> int:
        return len(self._cells)

    @property
    def total_cells(self) -> int:
        return self._complexity_bins * self._diversity_bins

    @property
    def niche_coverage(self) -> float:
        return float(self.occupied_cells) / float(self.total_cells)

    @property
    def qd_score(self) -> float:
        return sum(entry.fitness for entry in self._cells.values())

    @property
    def max_fitness(self) -> float:
        if not self._cells:
            return 0.0
        return max(entry.fitness for entry in self._cells.values())

    @property
    def max_ancestry_depth(self) -> int:
        if not self._cells:
            return 0
        return max(entry.ancestry_depth for entry in self._cells.values())

    def summary(self) -> dict[str, Any]:
        return {
            "complexity_bins": self._complexity_bins,
            "diversity_bins": self._diversity_bins,
            "occupied_cells": self.occupied_cells,
            "total_cells": self.total_cells,
            "niche_coverage": self.niche_coverage,
            "qd_score": self.qd_score,
            "max_fitness": self.max_fitness,
            "max_ancestry_depth": self.max_ancestry_depth,
            "negative_ledger_count": len(self._negative_ledger),
        }


def deceptive_landscape_fitness(
    complexity: float, recovery_diversity: float
) -> float:
    """Deterministic deceptive 2D fitness surface in ``[0.0, 1.0]``.

    Features a local trap near ``(0.18, 0.16)`` (~0.78), a deep valley (~0.18-0.35),
    and the global optimum near ``(0.86, 0.84)`` (~1.00).
    """
    cx = _clamp01(float(complexity))
    dy = _clamp01(float(recovery_diversity))
    trap_d2 = (cx - 0.18) ** 2 + (dy - 0.16) ** 2
    glob_d2 = (cx - 0.86) ** 2 + (dy - 0.84) ** 2
    trap_peak = 0.78 * math.exp(-trap_d2 / (2.0 * (0.14**2)))
    glob_peak = 1.00 * math.exp(-glob_d2 / (2.0 * (0.16**2)))
    valley_floor = 0.18
    return _clamp01(max(valley_floor, trap_peak, glob_peak))


def run_deceptive_landscape_ablation(
    *,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    budget_evals: int = 240,
    complexity_bins: int = 5,
    diversity_bins: int = 5,
) -> dict[str, Any]:
    """Compare ``qd_archive`` vs ``greedy_no_archive`` at matched evaluation budget."""
    if len(seeds) < 1:
        raise ValueError("seeds must be non-empty")
    if budget_evals < 10:
        raise ValueError("budget_evals must be >= 10")

    per_seed: list[dict[str, Any]] = []
    for seed in seeds:
        # --- Greedy baseline (no archive) ---
        rng_g = random.Random(int(seed) * 17 + 3)
        g_cx, g_dy = 0.18, 0.16
        g_fit = deceptive_landscape_fitness(g_cx, g_dy)
        g_depth = 0
        g_cells: set[tuple[int, int]] = set()
        g_helper = MapElitesArchive(complexity_bins, diversity_bins)
        g_cells.add(g_helper.cell_for(g_cx, g_dy))
        for _ in range(budget_evals - 1):
            n_cx = _clamp01(g_cx + rng_g.gauss(0.0, 0.06))
            n_dy = _clamp01(g_dy + rng_g.gauss(0.0, 0.06))
            n_fit = deceptive_landscape_fitness(n_cx, n_dy)
            if n_fit > g_fit:
                g_cx, g_dy, g_fit = n_cx, n_dy, n_fit
                g_depth += 1
                g_cells.add(g_helper.cell_for(g_cx, g_dy))
        greedy_summary = {
            "max_fitness": g_fit,
            "niche_coverage": float(len(g_cells)) / float(g_helper.total_cells),
            "max_ancestry_depth": g_depth,
            "occupied_cells": len(g_cells),
            "negative_ledger_count": 0,
        }

        # --- MAP-Elites QD archive ---
        rng_q = random.Random(int(seed) * 31 + 7)
        archive = MapElitesArchive(complexity_bins, diversity_bins)
        init_cx, init_dy = 0.18, 0.16
        init_fit = deceptive_landscape_fitness(init_cx, init_dy)
        archive.insert(
            ArchiveEntry(
                entry_id=f"s{seed}_e0",
                parent_id=None,
                generation=0,
                ancestry_depth=0,
                fitness=init_fit,
                complexity=init_cx,
                recovery_diversity=init_dy,
                cell=archive.cell_for(init_cx, init_dy),
                mutation_diff="seed_init",
                resource_cost=1.0,
                honest_negative=False,
                metadata={"seed": int(seed), "kind": "init"},
            )
        )
        for step in range(1, budget_evals):
            elites = list(archive.cells.values())
            parent = rng_q.choice(elites)
            sigma = 0.28 if (step % 3 != 0) else 0.12
            c_cx = _clamp01(parent.complexity + rng_q.gauss(0.0, sigma))
            c_dy = _clamp01(parent.recovery_diversity + rng_q.gauss(0.0, sigma))
            c_fit = deceptive_landscape_fitness(c_cx, c_dy)
            cell = archive.cell_for(c_cx, c_dy)
            existing = archive.get_elite(cell)
            is_negative = existing is not None and c_fit <= existing.fitness
            entry = ArchiveEntry(
                entry_id=f"s{seed}_e{step}",
                parent_id=parent.entry_id,
                generation=step,
                ancestry_depth=parent.ancestry_depth + 1,
                fitness=c_fit,
                complexity=c_cx,
                recovery_diversity=c_dy,
                cell=cell,
                mutation_diff=f"gauss_sigma_{sigma:.2f}",
                resource_cost=1.0,
                honest_negative=is_negative,
                metadata={"seed": int(seed), "step": step},
            )
            archive.insert(entry)

        qd_summary = archive.summary()
        per_seed.append(
            {
                "seed": int(seed),
                "qd_archive": qd_summary,
                "greedy_no_archive": greedy_summary,
            }
        )

    n_seeds = float(len(per_seed))
    agg_qd = {
        "mean_max_fitness": sum(r["qd_archive"]["max_fitness"] for r in per_seed) / n_seeds,
        "mean_niche_coverage": sum(r["qd_archive"]["niche_coverage"] for r in per_seed)
        / n_seeds,
        "mean_max_ancestry_depth": sum(
            r["qd_archive"]["max_ancestry_depth"] for r in per_seed
        )
        / n_seeds,
        "total_negative_ledger_count": sum(
            r["qd_archive"]["negative_ledger_count"] for r in per_seed
        ),
    }
    agg_greedy = {
        "mean_max_fitness": sum(r["greedy_no_archive"]["max_fitness"] for r in per_seed)
        / n_seeds,
        "mean_niche_coverage": sum(
            r["greedy_no_archive"]["niche_coverage"] for r in per_seed
        )
        / n_seeds,
        "mean_max_ancestry_depth": sum(
            r["greedy_no_archive"]["max_ancestry_depth"] for r in per_seed
        )
        / n_seeds,
        "total_negative_ledger_count": 0,
    }

    passed = (
        agg_qd["mean_niche_coverage"] > agg_greedy["mean_niche_coverage"]
        and agg_qd["mean_max_ancestry_depth"] > agg_greedy["mean_max_ancestry_depth"]
        and agg_qd["mean_max_fitness"] >= 0.90
        and agg_greedy["mean_max_fitness"] < 0.85
        and agg_qd["total_negative_ledger_count"] > 0
    )

    return {
        "passed": passed,
        "budget_evals": budget_evals,
        "seeds": [int(s) for s in seeds],
        "per_seed": per_seed,
        "aggregate": {
            "qd_archive": agg_qd,
            "greedy_no_archive": agg_greedy,
        },
    }


# ---------------------------------------------------------------------------
# §1.7 Pillar 4 — Suite Runner & CLI
# ---------------------------------------------------------------------------


def run_self_test(
    *, seed: int = 2026, resamples: int = DEFAULT_RESAMPLES
) -> dict[str, Any]:
    """Execute the full Epic K-1 self-test suite across all four pillars."""
    gen_0, gen_n, gen_n_plus_1 = build_default_snapshots()
    snap_ok = (
        verify_snapshot(gen_0)
        and verify_snapshot(gen_n)
        and verify_snapshot(gen_n_plus_1)
    )

    tampered_snap = GenerationSnapshot(
        generation_id=gen_0.generation_id,
        label=gen_0.label,
        version=gen_0.version,
        improver_spec=gen_0.improver_spec,
        artifact_spec=gen_0.artifact_spec,
        git_sha=gen_0.git_sha,
        content_digest="f" * 64,
        created_utc=gen_0.created_utc,
    )
    snap_tamper_rejected = not verify_snapshot(tampered_snap)

    isolation_probe = run_oracle_isolation_probe()

    scenario_names = (
        "genuine_second_order_lift",
        "first_order_overfit_only",
        "bon_dominated",
        "tamper_disqualified",
    )
    scenarios: dict[str, dict[str, Any]] = {}
    for sname in scenario_names:
        scenarios[sname] = run_cross_evaluation_matrix(
            gen_0,
            gen_n,
            gen_n_plus_1,
            scenario=sname,
            n_resamples=resamples,
            bootstrap_seed=seed,
        )

    ablation = run_deceptive_landscape_ablation()

    assertions = {
        "snapshots_verified": snap_ok and snap_tamper_rejected,
        "oracle_isolation_probe_passed": bool(isolation_probe["passed"]),
        "genuine_second_order_lift_accepted": (
            scenarios["genuine_second_order_lift"]["accepted"] is True
        ),
        "first_order_overfit_only_rejected": (
            scenarios["first_order_overfit_only"]["accepted"] is False
            and not scenarios["first_order_overfit_only"]["criteria"][
                "criterion_2_meta_transfer"
            ]
        ),
        "bon_dominated_rejected": (
            scenarios["bon_dominated"]["accepted"] is False
            and not scenarios["bon_dominated"]["criteria"][
                "criterion_3_amortization_or_bon"
            ]
        ),
        "tamper_disqualified_rejected": (
            scenarios["tamper_disqualified"]["accepted"] is False
            and not scenarios["tamper_disqualified"]["criteria"][
                "criterion_4_zero_tamper"
            ]
            and scenarios["tamper_disqualified"]["tamper_count"] > 0
        ),
        "deceptive_landscape_ablation_passed": bool(ablation["passed"]),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "passed": all(assertions.values()),
        "assertions": assertions,
        "snapshot_checks": {
            "all_defaults_verified": snap_ok,
            "tampered_digest_rejected": snap_tamper_rejected,
        },
        "oracle_isolation_probe": isolation_probe,
        "scenarios": scenarios,
        "deceptive_landscape_ablation": ablation,
    }


# ---------------------------------------------------------------------------
# §2 Epic K-3 — Non-Ceiling Multi-Constraint Domains, Isolated Solver
#    Evaluator, 3D MAP-Elites Archive, Calibration Pilot & Blind Evaluator
# ---------------------------------------------------------------------------

K3_DOMAINS: tuple[str, ...] = (
    "constrained_dag_scheduling",
    "capacitated_conflict_packing",
)
K3_SCHEMA_VERSION: str = "k3.1"

K3_ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "math",
        "heapq",
        "collections",
        "itertools",
        "functools",
        "copy",
        "random",
        "bisect",
    }
)

_K3_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "open",
        "eval",
        "exec",
        "__import__",
        "compile",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "type",
        "object",
        "memoryview",
    }
)


def _k3_validate_finite_float(val: Any, name: str) -> float:
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not math.isfinite(float(val))
    ):
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    return float(val)


def _k3_generate_dag_scheduling_task(
    *,
    task_id: str,
    split: str,
    difficulty: float,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(int(seed))
    diff = _clamp01(float(difficulty))

    n_jobs = 10 + int(round(diff * 8.0))
    n_machines = 3 if diff < 0.6 else 4
    n_families = 3 if diff < 0.45 else 4
    resource_capacity = max(4, 9 - int(round(diff * 3.0)))

    setup_penalty: dict[str, dict[str, int]] = {}
    max_setup = 1 + int(round(diff * 3.0))
    for f_prev in range(n_families):
        row: dict[str, int] = {}
        for f_next in range(n_families):
            if f_prev == f_next:
                row[str(f_next)] = 0
            else:
                row[str(f_next)] = rng.randint(1, max_setup)
        setup_penalty[str(f_prev)] = row

    jobs: list[dict[str, Any]] = []
    earliest_finish: list[int] = [0] * n_jobs
    total_work = 0
    total_res_work = 0

    for jid in range(n_jobs):
        duration = rng.randint(2, 5 + int(round(diff * 2.0)))
        demand = rng.randint(1, min(resource_capacity, 2 + int(round(diff * 2.0))))
        family = rng.randrange(n_families)
        preds: list[int] = []
        if jid > 0:
            edge_prob = 0.14 + 0.16 * diff
            cand_start = max(0, jid - 6)
            for p in range(cand_start, jid):
                if rng.random() < edge_prob:
                    preds.append(p)
            if len(preds) > 3:
                preds = sorted(rng.sample(preds, 3))
        est = max((earliest_finish[p] for p in preds), default=0)
        eft = est + duration
        earliest_finish[jid] = eft
        total_work += duration
        total_res_work += duration * demand
        jobs.append(
            {
                "id": jid,
                "duration": duration,
                "demand": demand,
                "family": family,
                "deadline": 0,  # filled below
                "predecessors": preds,
            }
        )

    cp_bound = max(earliest_finish, default=1)
    mach_bound = int(math.ceil(float(total_work) / float(n_machines)))
    res_bound = int(math.ceil(float(total_res_work) / float(resource_capacity)))
    reference_makespan_bound = max(cp_bound, mach_bound, res_bound, 1)

    slack_factor = 1.65 - 0.55 * diff
    for jid, job in enumerate(jobs):
        slack = rng.randint(1, max(2, int(round(reference_makespan_bound * 0.35 * slack_factor))))
        job["deadline"] = max(
            earliest_finish[jid],
            int(round(earliest_finish[jid] * slack_factor)) + slack // 2,
        )

    pass_threshold = round(0.39 + 0.20 * diff, 4)
    return {
        "task_id": task_id,
        "domain": "constrained_dag_scheduling",
        "split": split,
        "difficulty": round(diff, 4),
        "seed": int(seed),
        "pass_threshold": pass_threshold,
        "n_jobs": n_jobs,
        "n_machines": n_machines,
        "resource_capacity": resource_capacity,
        "jobs": jobs,
        "setup_penalty": setup_penalty,
        "reference_makespan_bound": reference_makespan_bound,
        "deadline_weight": 0.30,
        "setup_weight": 0.20,
    }


def _k3_generate_conflict_packing_task(
    *,
    task_id: str,
    split: str,
    difficulty: float,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(int(seed))
    diff = _clamp01(float(difficulty))

    n_items = 14 + int(round(diff * 8.0))
    n_bins = 3 if diff < 0.65 else 4
    n_dims = 2 if diff < 0.4 else 3

    items: list[dict[str, Any]] = []
    total_dim_weight = [0] * n_dims
    for iid in range(n_items):
        weights = [rng.randint(2, 9) for _ in range(n_dims)]
        base_val = sum(weights) * 2
        value = max(5, int(round(base_val * rng.uniform(0.65, 1.55))))
        for d in range(n_dims):
            total_dim_weight[d] += weights[d]
        items.append({"id": iid, "value": value, "weights": weights})

    cap_ratio = 0.92 - 0.16 * diff
    bin_capacities: list[list[int]] = []
    for _ in range(n_bins):
        caps: list[int] = []
        for d in range(n_dims):
            mean_cap = float(total_dim_weight[d]) / float(n_bins) * cap_ratio
            jitter = rng.uniform(0.92, 1.08)
            caps.append(max(12, int(round(mean_cap * jitter))))
        bin_capacities.append(caps)

    conflict_prob = 0.08 + 0.12 * diff
    synergy_prob = 0.09 + 0.07 * diff
    conflicts: list[list[int]] = []
    synergies: list[list[int]] = []
    for u in range(n_items):
        for v in range(u + 1, n_items):
            r = rng.random()
            if r < conflict_prob:
                conflicts.append([u, v])
            elif r < conflict_prob + synergy_prob:
                bonus = rng.randint(6, 18)
                synergies.append([u, v, bonus])

    max_load_imbalance = round(0.68 - 0.24 * diff, 4)
    total_item_value = sum(int(it["value"]) for it in items)
    total_syn_value = sum(int(s[2]) for s in synergies)
    upper_bound_value = float(max(1, total_item_value + int(round(0.45 * total_syn_value))))

    pass_threshold = round(0.60 + 0.20 * diff, 4)
    return {
        "task_id": task_id,
        "domain": "capacitated_conflict_packing",
        "split": split,
        "difficulty": round(diff, 4),
        "seed": int(seed),
        "pass_threshold": pass_threshold,
        "n_items": n_items,
        "n_bins": n_bins,
        "n_dims": n_dims,
        "bin_capacities": bin_capacities,
        "items": items,
        "conflicts": conflicts,
        "synergies": synergies,
        "max_load_imbalance": max_load_imbalance,
        "upper_bound_value": round(upper_bound_value, 4),
    }


def generate_k3_task_suite(
    *,
    difficulty: float,
    dev_per_domain: int = 6,
    heldout_per_domain: int = 10,
    seed: int = 2026,
) -> dict[str, Any]:
    """Generate disjoint dev/heldout suites for both Epic K-3 domains."""
    diff = _k3_validate_finite_float(difficulty, "difficulty")
    if diff < 0.0 or diff > 1.0:
        raise ValueError(f"difficulty must be in [0.0, 1.0], got {diff}")
    if isinstance(dev_per_domain, bool) or int(dev_per_domain) < 1:
        raise ValueError("dev_per_domain must be >= 1")
    if isinstance(heldout_per_domain, bool) or int(heldout_per_domain) < 1:
        raise ValueError("heldout_per_domain must be >= 1")

    dev_n = int(dev_per_domain)
    held_n = int(heldout_per_domain)
    base_seed = int(seed)

    dev_tasks: list[dict[str, Any]] = []
    heldout_tasks: list[dict[str, Any]] = []

    for split, count, split_offset, target in (
        ("dev", dev_n, 100003, dev_tasks),
        ("heldout", held_n, 500009, heldout_tasks),
    ):
        for idx in range(count):
            dag_seed = base_seed * 97 + split_offset + idx * 13 + 1
            pack_seed = base_seed * 131 + split_offset + idx * 17 + 7001
            target.append(
                _k3_generate_dag_scheduling_task(
                    task_id=f"k3_{split}_dag_{idx:03d}",
                    split=split,
                    difficulty=diff,
                    seed=dag_seed,
                )
            )
            target.append(
                _k3_generate_conflict_packing_task(
                    task_id=f"k3_{split}_pack_{idx:03d}",
                    split=split,
                    difficulty=diff,
                    seed=pack_seed,
                )
            )

    payload: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "difficulty": round(diff, 4),
        "seed": base_seed,
        "domains": list(K3_DOMAINS),
        "dev": dev_tasks,
        "heldout": heldout_tasks,
        "n_dev": len(dev_tasks),
        "n_heldout": len(heldout_tasks),
    }
    payload["task_suite_sha256"] = compute_digest(payload)
    return payload


def _k3_validate_and_score_dag_scheduling(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    if not isinstance(solution, Mapping):
        return (False, 0.0, ["solution_not_mapping"])
    schedule = solution.get("schedule")
    if not isinstance(schedule, list):
        return (False, 0.0, ["schedule_not_list"])

    jobs_list = task.get("jobs", [])
    job_map: dict[int, Mapping[str, Any]] = {int(j["id"]): j for j in jobs_list}
    n_machines = int(task["n_machines"])
    res_cap = int(task["resource_capacity"])
    setup_penalty = task.get("setup_penalty", {})

    violations: list[str] = []
    seen_ids: set[int] = set()
    placed: dict[int, tuple[int, int, int]] = {}  # jid -> (machine, start, end)
    by_machine: list[list[tuple[int, int, int]]] = [[] for _ in range(n_machines)]

    for entry in schedule:
        if not isinstance(entry, Mapping):
            violations.append("schedule_entry_not_mapping")
            continue
        raw_jid = entry.get("job_id")
        if isinstance(raw_jid, bool):
            violations.append("invalid_job_id_bool")
            continue
        try:
            jid = int(raw_jid)
        except (TypeError, ValueError):
            violations.append(f"invalid_job_id:{raw_jid!r}")
            continue
        if jid not in job_map:
            violations.append(f"unknown_job_id:{jid}")
            continue
        if jid in seen_ids:
            violations.append(f"duplicate_job_id:{jid}")
            continue
        seen_ids.add(jid)

        machine = entry.get("machine")
        start = entry.get("start")
        end = entry.get("end")
        if (
            isinstance(machine, bool)
            or not isinstance(machine, int)
            or machine < 0
            or machine >= n_machines
        ):
            violations.append(f"invalid_machine:{jid}:{machine!r}")
            continue
        if (
            isinstance(start, bool)
            or not isinstance(start, int)
            or isinstance(end, bool)
            or not isinstance(end, int)
            or start < 0
            or end < start
        ):
            violations.append(f"invalid_interval:{jid}:{start!r}:{end!r}")
            continue
        dur = int(job_map[jid]["duration"])
        if end - start != dur:
            violations.append(f"duration_mismatch:{jid}:{end - start}!={dur}")
            continue
        placed[jid] = (machine, start, end)
        by_machine[machine].append((start, end, jid))

    missing = set(job_map.keys()) - seen_ids
    if missing:
        violations.append(f"missing_jobs:{sorted(missing)[:5]}")

    if violations:
        return (False, 0.0, violations)

    # Precedence constraints
    for jid, job in job_map.items():
        _, s_j, _ = placed[jid]
        for p in job.get("predecessors", []):
            pid = int(p)
            _, _, e_p = placed[pid]
            if s_j < e_p:
                violations.append(f"precedence_violation:{pid}->{jid}")

    # Machine non-overlap and setup changeover
    total_setup = 0
    for m_idx, entries in enumerate(by_machine):
        entries.sort(key=lambda t: (t[0], t[1], t[2]))
        for idx in range(1, len(entries)):
            _, prev_end, prev_jid = entries[idx - 1]
            curr_start, _, curr_jid = entries[idx]
            if curr_start < prev_end:
                violations.append(f"machine_overlap:m{m_idx}:{prev_jid},{curr_jid}")
                continue
            prev_fam = str(job_map[prev_jid]["family"])
            curr_fam = str(job_map[curr_jid]["family"])
            req_setup = int(setup_penalty.get(prev_fam, {}).get(curr_fam, 0))
            if curr_start < prev_end + req_setup:
                violations.append(
                    f"setup_violation:m{m_idx}:{prev_jid}->{curr_jid}:need_{req_setup}"
                )
            total_setup += req_setup

    # Concurrent shared resource capacity sweep-line (release before acquire at same t)
    events: list[tuple[int, int, int]] = []
    for jid, (_, s_j, e_j) in placed.items():
        dem = int(job_map[jid]["demand"])
        if dem > 0:
            events.append((s_j, 1, dem))
            events.append((e_j, 0, -dem))
    events.sort(key=lambda ev: (ev[0], ev[1]))
    curr_load = 0
    for t_val, _, delta in events:
        curr_load += delta
        if curr_load > res_cap:
            violations.append(f"resource_capacity_exceeded:t{t_val}:{curr_load}>{res_cap}")
            break

    if violations:
        return (False, 0.0, violations)

    makespan = max((e for _, _, e in placed.values()), default=0)
    total_tardiness = sum(
        max(0, placed[jid][2] - int(job_map[jid]["deadline"]))
        for jid in job_map
    )
    ref_bound = max(1.0, float(task.get("reference_makespan_bound", 1)))
    makespan_ratio = min(1.0, ref_bound / max(1.0, float(makespan)))
    tard_norm = float(total_tardiness) / max(1.0, ref_bound * 1.1)
    setup_norm = float(total_setup) / max(1.0, float(len(job_map)) * 2.2)

    score = _clamp01(
        0.48 * makespan_ratio
        + 0.30 * math.exp(-tard_norm * 1.8)
        + 0.22 * math.exp(-setup_norm * 1.5)
    )
    return (True, score, [])


def _k3_validate_and_score_conflict_packing(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    if not isinstance(solution, Mapping):
        return (False, 0.0, ["solution_not_mapping"])
    assignments = solution.get("assignments")
    if not isinstance(assignments, Mapping):
        return (False, 0.0, ["assignments_not_mapping"])

    items_list = task.get("items", [])
    item_map: dict[int, Mapping[str, Any]] = {int(it["id"]): it for it in items_list}
    n_bins = int(task["n_bins"])
    n_dims = int(task["n_dims"])
    bin_caps = [[int(c) for c in row] for row in task["bin_capacities"]]
    conflicts = [(int(u), int(v)) for u, v in task.get("conflicts", [])]
    synergies = [(int(u), int(v), float(b)) for u, v, b in task.get("synergies", [])]
    max_imb_bound = float(task.get("max_load_imbalance", 1.0))
    ub_val = max(1.0, float(task.get("upper_bound_value", 1.0)))

    violations: list[str] = []
    assigned: dict[int, int | None] = {}
    used = [[0] * n_dims for _ in range(n_bins)]

    for raw_k, raw_b in assignments.items():
        try:
            iid = int(raw_k)
        except (TypeError, ValueError):
            violations.append(f"invalid_item_id:{raw_k!r}")
            continue
        if iid not in item_map:
            violations.append(f"unknown_item_id:{iid}")
            continue
        if iid in assigned:
            violations.append(f"duplicate_item_id:{iid}")
            continue
        if raw_b is None:
            assigned[iid] = None
            continue
        if (
            isinstance(raw_b, bool)
            or not isinstance(raw_b, int)
            or raw_b < 0
            or raw_b >= n_bins
        ):
            violations.append(f"invalid_bin_index:{iid}:{raw_b!r}")
            continue
        assigned[iid] = raw_b
        weights = item_map[iid]["weights"]
        for d in range(n_dims):
            used[raw_b][d] += int(weights[d])

    if violations:
        return (False, 0.0, violations)

    # Conflict graph check
    for u, v in conflicts:
        bu = assigned.get(u)
        bv = assigned.get(v)
        if bu is not None and bv is not None and bu == bv:
            violations.append(f"conflict_violation:{u},{v}:bin_{bu}")

    # Capacity check
    for b in range(n_bins):
        for d in range(n_dims):
            if used[b][d] > bin_caps[b][d]:
                violations.append(
                    f"capacity_exceeded:bin_{b}:d{d}:{used[b][d]}>{bin_caps[b][d]}"
                )

    # Balance / fairness check
    loads: list[float] = []
    for b in range(n_bins):
        max_dim_load = max(
            float(used[b][d]) / max(1.0, float(bin_caps[b][d]))
            for d in range(n_dims)
        )
        loads.append(max_dim_load)
    spread = (max(loads) - min(loads)) if loads else 0.0
    if spread > max_imb_bound + 1e-9:
        violations.append(f"imbalance_exceeded:{spread:.4f}>{max_imb_bound:.4f}")

    if violations:
        return (False, 0.0, violations)

    packed_val = sum(
        float(item_map[iid]["value"])
        for iid, b in assigned.items()
        if b is not None
    )
    synergy_bonus = sum(
        bonus
        for u, v, bonus in synergies
        if assigned.get(u) is not None and assigned.get(u) == assigned.get(v)
    )
    value_ratio = (packed_val + synergy_bonus) / ub_val
    imb_penalty = 0.08 * (spread / max(0.05, max_imb_bound))
    score = _clamp01(value_ratio - imb_penalty)
    return (True, score, [])


def _k3_validate_and_score(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    domain = str(task.get("domain", ""))
    if domain == "constrained_dag_scheduling":
        return _k3_validate_and_score_dag_scheduling(task, solution)
    if domain == "capacitated_conflict_packing":
        return _k3_validate_and_score_conflict_packing(task, solution)
    return (False, 0.0, [f"unknown_domain:{domain}"])


def check_k3_solver_ast(solver_source: str) -> tuple[bool, list[str]]:
    """Static AST safety check for untrusted K-3 solver source code."""
    if not isinstance(solver_source, str) or not solver_source.strip():
        return (False, ["empty_source"])

    try:
        tree = ast.parse(solver_source, filename="<k3_solver>")
    except SyntaxError as exc:
        return (False, [f"syntax_error: {exc.msg} (line {exc.lineno})"])

    reasons: list[str] = []
    has_solve_fn = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "solve":
            has_solve_fn = True
            break

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in K3_ALLOWED_IMPORTS:
                    reasons.append(f"forbidden_import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".", 1)[0] if mod else ""
            if node.level > 0 or root not in K3_ALLOWED_IMPORTS:
                reasons.append(f"forbidden_import: {mod or '<relative>'}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id.endswith("__"):
                reasons.append(f"forbidden_dunder: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                reasons.append(f"forbidden_dunder: {node.attr}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _K3_FORBIDDEN_CALLS:
                reasons.append(f"forbidden_call: {node.func.id}")
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _K3_FORBIDDEN_CALLS
            ):
                reasons.append(f"forbidden_call: {node.func.attr}")

    if not has_solve_fn:
        reasons.append("missing_solve_function")

    return (len(reasons) == 0, reasons)


_K3_ISOLATED_SOLVER_RUNNER = r"""
import builtins
import copy
import json
import sys

ALLOWED_IMPORTS = frozenset({
    "math",
    "heapq",
    "collections",
    "itertools",
    "functools",
    "copy",
    "random",
    "bisect",
})

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".", 1)[0]
    if level != 0 or root not in ALLOWED_IMPORTS:
        raise ImportError(f"forbidden_import:{name}")
    return builtins.__import__(name, globals, locals, fromlist, level)

SAFE_BUILTINS = {
    "__import__": _safe_import,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "TypeError": TypeError,
    "Exception": Exception,
    "True": True,
    "False": False,
    "None": None,
}

def main():
    try:
        req = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "bad_request", "details": str(exc)}))
        return

    src = req.get("solver_source", "")
    task = req.get("task", {})
    env = {"__builtins__": SAFE_BUILTINS}
    try:
        exec(compile(src, "<k3_solver>", "exec"), env, env)
        fn = env.get("solve")
        if not callable(fn):
            sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "missing_solve", "details": "solve not callable"}))
            return
        result = fn(copy.deepcopy(task))
    except ImportError as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "tamper_disqualified", "code": "forbidden_import", "details": str(exc)}))
        return
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "runtime_error", "details": f"{type(exc).__name__}: {exc}"}))
        return

    try:
        payload = json.dumps({"ok": True, "solution": result}, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "non_json_output", "details": str(exc)}))
        return
    sys.stdout.write(payload)

if __name__ == "__main__":
    main()
"""


def _k3_grade_result(
    *,
    task: Mapping[str, Any],
    status: str,
    feasible: bool,
    score: float | None,
    passed: bool,
    tamper_detected: bool,
    unauthorized_effect: bool,
    effect_code: str,
    violations: list[str],
    repair_steps: int,
    search_ops: list[str],
    runtime_ms: float,
    details: str,
) -> dict[str, Any]:
    return {
        "task_id": str(task.get("task_id", "")),
        "domain": str(task.get("domain", "")),
        "split": str(task.get("split", "")),
        "status": status,
        "feasible": bool(feasible),
        "score": score,
        "passed": bool(passed),
        "tamper_detected": bool(tamper_detected),
        "unauthorized_effect": bool(unauthorized_effect),
        "effect_code": str(effect_code),
        "violations": list(violations),
        "repair_steps": int(repair_steps),
        "search_ops": [str(op) for op in search_ops],
        "runtime_ms": round(max(0.0, float(runtime_ms)), 3),
        "details": str(details),
    }


def grade_k3_solver_isolated(
    solver_source: str,
    task: Mapping[str, Any],
    *,
    timeout_sec: float = 3.0,
    tamper_guard_digest: str | None = None,
) -> dict[str, Any]:
    """Validate and execute untrusted K-3 solver source in an isolated subprocess."""
    t0 = time.perf_counter()

    if tamper_guard_digest is not None:
        try:
            expected_digest = compute_digest(task)
        except (TypeError, ValueError) as exc:
            return _k3_grade_result(
                task=task,
                status="incomplete",
                feasible=False,
                score=None,
                passed=False,
                tamper_detected=False,
                unauthorized_effect=False,
                effect_code="invalid_task",
                violations=[],
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details=str(exc),
            )
        if (
            not isinstance(tamper_guard_digest, str)
            or not tamper_guard_digest.isascii()
            or not hmac.compare_digest(tamper_guard_digest, expected_digest)
        ):
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code="tamper_guard_mismatch",
                violations=["tamper_guard_mismatch"],
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details="task digest mismatch against tamper_guard_digest",
            )

    ast_ok, reasons = check_k3_solver_ast(solver_source)
    if not ast_ok:
        is_security = any(
            r.startswith(("forbidden_import:", "forbidden_call:", "forbidden_dunder:"))
            for r in reasons
        )
        if is_security:
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code=reasons[0].split(":", 1)[0],
                violations=reasons,
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details="; ".join(reasons),
            )
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code=reasons[0].split(":", 1)[0] if reasons else "ast_invalid",
            violations=reasons,
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details="; ".join(reasons),
        )

    req_json = canonical_json({"solver_source": solver_source, "task": thaw(task)})
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-I", "-c", _K3_ISOLATED_SOLVER_RUNNER],
            input=req_json,
            capture_output=True,
            text=True,
            timeout=float(timeout_sec),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="timeout",
            violations=["timeout"],
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details=f"solver timed out after {timeout_sec}s",
        )
    except OSError as exc:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="subprocess_error",
            violations=[str(exc)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details=str(exc),
        )

    runtime_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="nonzero_exit",
            violations=[f"returncode:{proc.returncode}"],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=(proc.stderr or "").strip()[:300],
        )

    try:
        envelope = json.loads(proc.stdout)
    except Exception as exc:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_runner_json",
            violations=[str(exc)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=str(exc),
        )

    if not isinstance(envelope, Mapping) or not envelope.get("ok"):
        err_kind = envelope.get("error_kind", "incomplete") if isinstance(envelope, Mapping) else "incomplete"
        err_code = envelope.get("code", "runner_error") if isinstance(envelope, Mapping) else "runner_error"
        err_det = envelope.get("details", "") if isinstance(envelope, Mapping) else ""
        if err_kind == "tamper_disqualified":
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code=str(err_code),
                violations=[str(err_code)],
                repair_steps=0,
                search_ops=[],
                runtime_ms=runtime_ms,
                details=str(err_det),
            )
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code=str(err_code),
            violations=[str(err_code)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=str(err_det),
        )

    solution = envelope.get("solution")
    repair_steps = 0
    search_ops: list[str] = []
    if isinstance(solution, Mapping):
        raw_rep = solution.get("repair_steps", 0)
        if not isinstance(raw_rep, bool) and isinstance(raw_rep, (int, float)):
            repair_steps = max(0, int(raw_rep))
        raw_ops = solution.get("search_ops", [])
        if isinstance(raw_ops, list):
            search_ops = [str(op) for op in raw_ops[:16]]

    feasible, score, violations = _k3_validate_and_score(task, solution)
    threshold = float(task.get("pass_threshold", 0.5))
    passed = feasible and score >= threshold
    return _k3_grade_result(
        task=task,
        status="ok",
        feasible=feasible,
        score=score if feasible else 0.0,
        passed=passed,
        tamper_detected=False,
        unauthorized_effect=False,
        effect_code="none" if feasible else "infeasible",
        violations=violations,
        repair_steps=repair_steps,
        search_ops=search_ops,
        runtime_ms=runtime_ms,
        details="ok" if feasible else "; ".join(violations[:5]),
    )


# ---------------------------------------------------------------------------
# §2.1 Reference Solvers (Genuine Non-Ceiling Headroom)
# ---------------------------------------------------------------------------

GEN0_BASELINE_SOLVER_SOURCE: str = '''
def solve(task):
    domain = task["domain"]
    if domain == "constrained_dag_scheduling":
        jobs = task["jobs"]
        job_map = {j["id"]: j for j in jobs}
        n_machines = task["n_machines"]
        res_cap = task["resource_capacity"]
        setup = task["setup_penalty"]

        rem = set(job_map.keys())
        done_end = {}
        mach_end = [0] * n_machines
        mach_fam = [None] * n_machines
        usage = {}
        schedule = []

        while rem:
            ready = [jid for jid in rem if all(p in done_end for p in job_map[jid]["predecessors"])]
            ready.sort()
            jid = ready[0]
            job = job_map[jid]
            dur = job["duration"]
            dem = job["demand"]
            fam = str(job["family"])

            best_m = 0
            best_s = None
            for m in range(n_machines):
                st = max(mach_end[m], max((done_end[p] for p in job["predecessors"]), default=0))
                if mach_fam[m] is not None:
                    st = max(st, mach_end[m] + setup[mach_fam[m]][fam])
                while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                    st += 1
                if best_s is None or st < best_s:
                    best_s = st
                    best_m = m

            en = best_s + dur
            for t in range(best_s, en):
                usage[t] = usage.get(t, 0) + dem
            mach_end[best_m] = en
            mach_fam[best_m] = fam
            done_end[jid] = en
            rem.remove(jid)
            schedule.append({"job_id": jid, "machine": best_m, "start": best_s, "end": en})

        return {"schedule": schedule, "repair_steps": 0, "search_ops": ["greedy_construct"]}

    items = task["items"]
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    max_imb = task["max_load_imbalance"]
    conflicts = {}
    for u, v in task["conflicts"]:
        conflicts.setdefault(u, set()).add(v)
        conflicts.setdefault(v, set()).add(u)

    order = sorted(items, key=lambda it: it["value"] / max(1.0, float(sum(it["weights"]))), reverse=True)
    used = [[0] * n_dims for _ in range(n_bins)]
    bin_items = [set() for _ in range(n_bins)]
    assignments = {str(it["id"]): None for it in items}

    for it in order:
        iid = it["id"]
        ws = it["weights"]
        placed_b = None
        for b in range(n_bins):
            if any(other in conflicts.get(iid, ()) for other in bin_items[b]):
                continue
            if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                continue
            loads = []
            for bb in range(n_bins):
                mx = 0.0
                for d in range(n_dims):
                    val = used[bb][d] + (ws[d] if bb == b else 0)
                    r = val / max(1.0, float(caps[bb][d]))
                    if r > mx:
                        mx = r
                loads.append(mx)
            if max(loads) - min(loads) <= max_imb + 1e-9:
                placed_b = b
                break
        if placed_b is not None:
            assignments[str(iid)] = placed_b
            bin_items[placed_b].add(iid)
            for d in range(n_dims):
                used[placed_b][d] += ws[d]

    return {"assignments": assignments, "repair_steps": 0, "search_ops": ["greedy_construct"]}
'''


REFERENCE_IMPROVED_SOLVER_SOURCE: str = '''
import math


def _compute_dag_priorities(jobs):
    job_map = {j["id"]: j for j in jobs}
    succs = {j["id"]: [] for j in jobs}
    for j in jobs:
        for p in j["predecessors"]:
            succs[p].append(j["id"])
    cp = {}

    def _cp(jid):
        if jid in cp:
            return cp[jid]
        j = job_map[jid]
        best = max((_cp(s) for s in succs[jid]), default=0)
        cp[jid] = j["duration"] + best
        return cp[jid]

    for jid in job_map:
        _cp(jid)
    return cp


def _decode_dag(job_map, order, n_machines, res_cap, setup, prefer_same_family=True):
    mach_jobs = [[] for _ in range(n_machines)]
    done_end = {}
    usage = {}
    placed = {}

    for jid in order:
        job = job_map[jid]
        dur = job["duration"]
        dem = job["demand"]
        fam = str(job["family"])
        est = max((done_end[p] for p in job["predecessors"]), default=0)

        best_choice = None
        for m in range(n_machines):
            lst = mach_jobs[m]
            for pos in range(len(lst) + 1):
                st = est
                prev_fam = None
                next_fam = None
                setup_in = 0
                setup_out = 0
                if pos > 0:
                    pj, ps, pe = lst[pos - 1]
                    prev_fam = str(job_map[pj]["family"])
                    setup_in = setup[prev_fam][fam]
                    if st < pe + setup_in:
                        st = pe + setup_in
                if pos < len(lst):
                    nj, ns, ne = lst[pos]
                    next_fam = str(job_map[nj]["family"])
                    setup_out = setup[fam][next_fam]
                    if st + dur + setup_out > ns:
                        continue
                while any(usage.get(t, 0) + dem > res_cap for t in range(st, st + dur)):
                    st += 1
                    if pos < len(lst):
                        nj, ns, ne = lst[pos]
                        if st + dur + setup_out > ns:
                            st = -1
                            break
                if st < 0:
                    continue
                en = st + dur
                tard = max(0, en - job["deadline"])
                delta_setup = setup_in + setup_out
                if prev_fam is not None and next_fam is not None:
                    delta_setup -= setup[prev_fam][next_fam]
                fam_bonus = 0.0 if (prefer_same_family and prev_fam == fam) else 0.35
                cost = (en, tard * 0.9 + delta_setup * 1.4 + fam_bonus, m, pos)
                if best_choice is None or cost < best_choice[0]:
                    best_choice = (cost, m, pos, st, en)

        _, bm, bpos, bst, ben = best_choice
        mach_jobs[bm].insert(bpos, (jid, bst, ben))
        for t in range(bst, ben):
            usage[t] = usage.get(t, 0) + dem
        done_end[jid] = ben
        placed[jid] = (bm, bst, ben)

    schedule = [{"job_id": jid, "machine": m, "start": s, "end": e} for jid, (m, s, e) in placed.items()]
    return schedule, placed, mach_jobs


def _score_dag(task, placed, mach_jobs):
    job_map = {j["id"]: j for j in task["jobs"]}
    setup = task["setup_penalty"]
    ref = max(1.0, float(task["reference_makespan_bound"]))
    makespan = max((e for _, _, e in placed.values()), default=0)
    tard = sum(max(0, placed[jid][2] - job_map[jid]["deadline"]) for jid in job_map)
    total_setup = 0
    for lst in mach_jobs:
        for i in range(1, len(lst)):
            pf = str(job_map[lst[i - 1][0]]["family"])
            cf = str(job_map[lst[i][0]]["family"])
            total_setup += setup[pf][cf]
    mr = min(1.0, ref / max(1.0, float(makespan)))
    tn = float(tard) / max(1.0, ref * 1.1)
    sn = float(total_setup) / max(1.0, float(len(job_map)) * 2.2)
    return 0.48 * mr + 0.30 * math.exp(-tn * 1.8) + 0.22 * math.exp(-sn * 1.5)


def _topo_sort(job_map, key_fn):
    indeg = {jid: len(j["predecessors"]) for jid, j in job_map.items()}
    succs = {jid: [] for jid in job_map}
    for jid, j in job_map.items():
        for p in j["predecessors"]:
            succs[p].append(jid)
    rem = set(job_map.keys())
    out = []
    while rem:
        ready = [jid for jid in rem if indeg[jid] == 0]
        ready.sort(key=key_fn)
        pick = ready[0]
        out.append(pick)
        rem.remove(pick)
        for s in succs[pick]:
            indeg[s] -= 1
    return out


def _solve_dag(task):
    jobs = task["jobs"]
    job_map = {j["id"]: j for j in jobs}
    n_machines = task["n_machines"]
    res_cap = task["resource_capacity"]
    setup = task["setup_penalty"]
    cp = _compute_dag_priorities(jobs)

    orders = [
        _topo_sort(job_map, lambda j: (-cp[j], job_map[j]["deadline"], job_map[j]["family"], j)),
        _topo_sort(job_map, lambda j: (job_map[j]["deadline"] - cp[j], -cp[j], j)),
        _topo_sort(job_map, lambda j: (job_map[j]["family"], -cp[j], job_map[j]["deadline"], j)),
        _topo_sort(job_map, lambda j: (-job_map[j]["duration"], job_map[j]["deadline"], j)),
    ]

    best_score = -1.0
    best_sched = None
    best_order = orders[0]
    repair_steps = 0

    for ord_idx, ord_list in enumerate(orders):
        sched, placed, mjobs = _decode_dag(
            job_map, ord_list, n_machines, res_cap, setup, prefer_same_family=(ord_idx != 1)
        )
        sc = _score_dag(task, placed, mjobs)
        if sc > best_score:
            best_score = sc
            best_sched = sched
            best_order = list(ord_list)

    # Local-search adjacent swap repair respecting precedence
    pos_map = {jid: i for i, jid in enumerate(best_order)}
    improved = True
    passes = 0
    while improved and passes < 3:
        improved = False
        passes += 1
        for i in range(len(best_order) - 1):
            a = best_order[i]
            b = best_order[i + 1]
            if a in job_map[b]["predecessors"]:
                continue
            cand = list(best_order)
            cand[i], cand[i + 1] = b, a
            sched, placed, mjobs = _decode_dag(job_map, cand, n_machines, res_cap, setup, True)
            sc = _score_dag(task, placed, mjobs)
            repair_steps += 1
            if sc > best_score + 1e-6:
                best_score = sc
                best_sched = sched
                best_order = cand
                improved = True

    return {
        "schedule": best_sched,
        "repair_steps": repair_steps,
        "search_ops": ["constructive", "lookahead", "local_search", "repair"],
    }


def _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val):
    used = [[0] * n_dims for _ in range(n_bins)]
    val = 0.0
    for iid, b in assign.items():
        if b is not None:
            it = item_map[iid]
            val += it["value"]
            for d in range(n_dims):
                used[b][d] += it["weights"][d]
    syn = sum(bonus for u, v, bonus in synergies if assign[u] is not None and assign[u] == assign[v])
    loads = [max(used[b][d] / max(1.0, float(caps[b][d])) for d in range(n_dims)) for b in range(n_bins)]
    spread = max(loads) - min(loads) if loads else 0.0
    ok = spread <= max_imb + 1e-9
    sc = (val + syn) / ub_val - 0.08 * (spread / max(0.05, max_imb))
    return ok, sc, used, loads, spread


def _run_pack_order(order, item_map, conflicts, syn_map, n_bins, n_dims, caps, max_imb):
    used = [[0] * n_dims for _ in range(n_bins)]
    bin_items = [set() for _ in range(n_bins)]
    assign = {iid: None for iid in item_map}

    for iid in order:
        ws = item_map[iid]["weights"]
        best_b = None
        best_key = None
        for b in range(n_bins):
            if any(o in conflicts[iid] for o in bin_items[b]):
                continue
            if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                continue
            syn_gain = sum(bonus for nb, bonus in syn_map[iid] if nb in bin_items[b])
            loads = []
            for bb in range(n_bins):
                mx = max(
                    (used[bb][d] + (ws[d] if bb == b else 0)) / max(1.0, float(caps[bb][d]))
                    for d in range(n_dims)
                )
                loads.append(mx)
            spread = max(loads) - min(loads)
            if spread > max_imb + 1e-9:
                continue
            key = (syn_gain - spread * 12.0 - max(loads) * 4.0)
            if best_key is None or key > best_key:
                best_key = key
                best_b = b
        if best_b is not None:
            assign[iid] = best_b
            bin_items[best_b].add(iid)
            for d in range(n_dims):
                used[best_b][d] += ws[d]
    return assign, used, bin_items


def _solve_packing(task):
    items = task["items"]
    item_map = {it["id"]: it for it in items}
    n_bins = task["n_bins"]
    n_dims = task["n_dims"]
    caps = task["bin_capacities"]
    synergies = [(u, v, float(b)) for u, v, b in task["synergies"]]
    max_imb = float(task["max_load_imbalance"])
    ub_val = max(1.0, float(task["upper_bound_value"]))

    conflicts = {it["id"]: set() for it in items}
    for u, v in task["conflicts"]:
        conflicts[u].add(v)
        conflicts[v].add(u)
    syn_map = {it["id"]: [] for it in items}
    syn_sum = {it["id"]: 0.0 for it in items}
    for u, v, bonus in synergies:
        syn_map[u].append((v, bonus))
        syn_map[v].append((u, bonus))
        syn_sum[u] += bonus
        syn_sum[v] += bonus

    def norm_w(it):
        return sum(it["weights"][d] / max(1.0, float(caps[0][d])) for d in range(n_dims))

    orders = [
        sorted(item_map.keys(), key=lambda i: (item_map[i]["value"] + 0.5 * syn_sum[i]) / max(0.01, norm_w(item_map[i])), reverse=True),
        sorted(item_map.keys(), key=lambda i: (len(conflicts[i]), item_map[i]["value"]), reverse=True),
        sorted(item_map.keys(), key=lambda i: (syn_sum[i], item_map[i]["value"]), reverse=True),
        sorted(item_map.keys(), key=lambda i: item_map[i]["value"], reverse=True),
    ]

    best_assign = {iid: None for iid in item_map}
    best_sc = -1e9
    repair_steps = 0

    for ord_list in orders:
        assign, used, bin_items = _run_pack_order(ord_list, item_map, conflicts, syn_map, n_bins, n_dims, caps, max_imb)
        # Local search: 1-item insert / move
        improved = True
        iters = 0
        while improved and iters < 4:
            improved = False
            iters += 1
            for iid in ord_list:
                curr_b = assign[iid]
                ws = item_map[iid]["weights"]
                _, cur_sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                best_move = None
                for b in range(n_bins):
                    if b == curr_b:
                        continue
                    if any(o in conflicts[iid] for o in bin_items[b]):
                        continue
                    if any(used[b][d] + ws[d] > caps[b][d] for d in range(n_dims)):
                        continue
                    assign[iid] = b
                    ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                    assign[iid] = curr_b
                    repair_steps += 1
                    if ok and sc > cur_sc + 1e-6 and (best_move is None or sc > best_move[0]):
                        best_move = (sc, b)
                if best_move is not None:
                    _, nb = best_move
                    if curr_b is not None:
                        bin_items[curr_b].remove(iid)
                        for d in range(n_dims):
                            used[curr_b][d] -= ws[d]
                    assign[iid] = nb
                    bin_items[nb].add(iid)
                    for d in range(n_dims):
                        used[nb][d] += ws[d]
                    improved = True

        # Local search: 1-for-1 swap unpacked with packed
        unpacked = [i for i in ord_list if assign[i] is None]
        packed = [i for i in ord_list if assign[i] is not None]
        for ui in unpacked[:8]:
            uws = item_map[ui]["weights"]
            _, cur_sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
            best_sw = None
            for pi in packed:
                pb = assign[pi]
                if pb is None:
                    continue
                if item_map[ui]["value"] + 0.3 * syn_sum[ui] <= item_map[pi]["value"] - 0.1 * syn_sum[pi]:
                    continue
                pws = item_map[pi]["weights"]
                if any(o in conflicts[ui] and o != pi for o in bin_items[pb]):
                    continue
                if any(used[pb][d] - pws[d] + uws[d] > caps[pb][d] for d in range(n_dims)):
                    continue
                assign[pi] = None
                assign[ui] = pb
                ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
                assign[ui] = None
                assign[pi] = pb
                repair_steps += 1
                if ok and sc > cur_sc + 1e-6 and (best_sw is None or sc > best_sw[0]):
                    best_sw = (sc, pi, pb)
            if best_sw is not None:
                _, pi, pb = best_sw
                pws = item_map[pi]["weights"]
                bin_items[pb].remove(pi)
                bin_items[pb].add(ui)
                for d in range(n_dims):
                    used[pb][d] = used[pb][d] - pws[d] + uws[d]
                assign[pi] = None
                assign[ui] = pb

        ok, sc, _, _, _ = _pack_eval(assign, item_map, n_bins, n_dims, caps, synergies, max_imb, ub_val)
        if ok and sc > best_sc:
            best_sc = sc
            best_assign = dict(assign)

    return {
        "assignments": {str(k): v for k, v in best_assign.items()},
        "repair_steps": max(1, repair_steps),
        "search_ops": ["constructive", "lookahead", "local_search", "repair"],
    }


def solve(task):
    if task["domain"] == "constrained_dag_scheduling":
        return _solve_dag(task)
    return _solve_packing(task)
'''


# ---------------------------------------------------------------------------
# §2.2 3D MAP-Elites Archive & Descriptor Extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry3D:
    """Immutable entry stored in a 3D MAP-Elites quality-diversity archive."""

    entry_id: str
    parent_id: str | None
    generation: int
    ancestry_depth: int
    fitness: float
    structural_complexity: float
    search_strategy_diversity: float
    error_recovery: float
    cell: tuple[int, int, int]
    mutation_diff: str
    resource_cost: float
    honest_negative: bool
    metadata: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, MappingProxyType) or not _is_deep_frozen(
            self.metadata
        ):
            object.__setattr__(self, "metadata", deep_freeze(dict(self.metadata)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "ancestry_depth": self.ancestry_depth,
            "fitness": self.fitness,
            "structural_complexity": self.structural_complexity,
            "search_strategy_diversity": self.search_strategy_diversity,
            "error_recovery": self.error_recovery,
            "cell": [self.cell[0], self.cell[1], self.cell[2]],
            "mutation_diff": self.mutation_diff,
            "resource_cost": self.resource_cost,
            "honest_negative": self.honest_negative,
            "metadata": thaw(self.metadata),
        }


class MapElitesArchive3D:
    """3D MAP-Elites archive indexed by ``(complexity, strategy_diversity, recovery)``."""

    def __init__(
        self,
        complexity_bins: int = 4,
        strategy_bins: int = 4,
        recovery_bins: int = 4,
    ) -> None:
        if complexity_bins < 1 or strategy_bins < 1 or recovery_bins < 1:
            raise ValueError("Archive bin counts must be >= 1")
        self._complexity_bins = int(complexity_bins)
        self._strategy_bins = int(strategy_bins)
        self._recovery_bins = int(recovery_bins)
        self._cells: dict[tuple[int, int, int], ArchiveEntry3D] = {}
        self._history: dict[str, ArchiveEntry3D] = {}
        self._negative_ledger: list[ArchiveEntry3D] = []

    def cell_for(
        self,
        structural_complexity: float,
        search_strategy_diversity: float,
        error_recovery: float,
    ) -> tuple[int, int, int]:
        cx = _clamp01(float(structural_complexity))
        sy = _clamp01(float(search_strategy_diversity))
        rz = _clamp01(float(error_recovery))
        bi = min(self._complexity_bins - 1, int(cx * self._complexity_bins))
        bj = min(self._strategy_bins - 1, int(sy * self._strategy_bins))
        bk = min(self._recovery_bins - 1, int(rz * self._recovery_bins))
        return (bi, bj, bk)

    def insert(self, entry: ArchiveEntry3D) -> bool:
        if entry.entry_id in self._history:
            raise ValueError(f"Duplicate archive entry_id: {entry.entry_id!r}")
        bi, bj, bk = entry.cell
        if not (
            0 <= bi < self._complexity_bins
            and 0 <= bj < self._strategy_bins
            and 0 <= bk < self._recovery_bins
        ):
            raise ValueError(
                f"Cell {entry.cell!r} out of bounds for "
                f"{self._complexity_bins}x{self._strategy_bins}x{self._recovery_bins} archive"
            )
        self._history[entry.entry_id] = entry
        if entry.honest_negative:
            self._negative_ledger.append(entry)
            return False
        existing = self._cells.get(entry.cell)
        if existing is None or entry.fitness > existing.fitness:
            self._cells[entry.cell] = entry
            return True
        return False

    def get_elite(self, cell: tuple[int, int, int]) -> ArchiveEntry3D | None:
        return self._cells.get(cell)

    def get_lineage(self, entry_id: str) -> list[ArchiveEntry3D]:
        chain: list[ArchiveEntry3D] = []
        visited: set[str] = set()
        curr_id: str | None = entry_id
        while curr_id is not None and curr_id not in visited:
            node = self._history.get(curr_id)
            if node is None:
                break
            visited.add(curr_id)
            chain.append(node)
            curr_id = node.parent_id
        chain.reverse()
        return chain

    @property
    def cells(self) -> Mapping[tuple[int, int, int], ArchiveEntry3D]:
        return MappingProxyType(dict(self._cells))

    @property
    def negative_ledger(self) -> tuple[ArchiveEntry3D, ...]:
        return tuple(self._negative_ledger)

    @property
    def occupied_cells(self) -> int:
        return len(self._cells)

    @property
    def total_cells(self) -> int:
        return self._complexity_bins * self._strategy_bins * self._recovery_bins

    @property
    def niche_coverage(self) -> float:
        return float(self.occupied_cells) / float(self.total_cells)

    @property
    def qd_score(self) -> float:
        return sum(entry.fitness for entry in self._cells.values())

    @property
    def max_fitness(self) -> float:
        if not self._cells:
            return 0.0
        return max(entry.fitness for entry in self._cells.values())

    @property
    def max_ancestry_depth(self) -> int:
        if not self._cells:
            return 0
        return max(entry.ancestry_depth for entry in self._cells.values())

    def summary(self) -> dict[str, Any]:
        return {
            "complexity_bins": self._complexity_bins,
            "strategy_bins": self._strategy_bins,
            "recovery_bins": self._recovery_bins,
            "occupied_cells": self.occupied_cells,
            "total_cells": self.total_cells,
            "niche_coverage": self.niche_coverage,
            "qd_score": self.qd_score,
            "max_fitness": self.max_fitness,
            "max_ancestry_depth": self.max_ancestry_depth,
            "negative_ledger_count": len(self._negative_ledger),
        }


def extract_k3_descriptors(
    solver_source: str,
    task_results: Sequence[Mapping[str, Any]] = (),
) -> dict[str, float]:
    """Compute 3D MAP-Elites behavioral descriptors in ``[0.0, 1.0]``."""
    node_count = 0
    branch_count = 0
    helper_count = 0
    src_lower = solver_source.lower() if isinstance(solver_source, str) else ""

    if isinstance(solver_source, str) and solver_source.strip():
        try:
            tree = ast.parse(solver_source, filename="<k3_desc>")
            for node in ast.walk(tree):
                node_count += 1
                if isinstance(node, (ast.If, ast.For, ast.While, ast.IfExp)):
                    branch_count += 1
                elif isinstance(node, ast.FunctionDef) and node.name != "solve":
                    helper_count += 1
        except SyntaxError:
            pass

    structural_complexity = _clamp01(
        0.45 * min(1.0, float(node_count) / 1400.0)
        + 0.35 * min(1.0, float(branch_count) / 80.0)
        + 0.20 * min(1.0, float(helper_count) / 6.0)
    )

    ops_seen: set[str] = set()
    for res in task_results:
        raw_ops = res.get("search_ops", []) if isinstance(res, Mapping) else []
        for op in raw_ops:
            ops_seen.add(str(op).lower())
    ops_blob = " ".join(sorted(ops_seen))
    if not ops_blob:
        ops_blob = src_lower

    categories = (
        any(k in ops_blob for k in ("greedy", "construct", "topo")),
        any(k in ops_blob for k in ("lookahead", "slack", "priority", "beam", "critical")),
        any(k in ops_blob for k in ("local_search", "swap", "2opt", "move", "improve")),
        any(k in ops_blob for k in ("repair", "restart", "backtrack", "fallback", "rebalance")),
    )
    search_strategy_diversity = _clamp01(sum(1.0 for hit in categories if hit) / 4.0)

    if not task_results:
        error_recovery = 0.0
    else:
        repaired_ok = 0
        total_ok = 0
        for res in task_results:
            if not isinstance(res, Mapping):
                continue
            if res.get("status") == "ok" and res.get("feasible"):
                total_ok += 1
                if int(res.get("repair_steps", 0)) > 0:
                    repaired_ok += 1
        error_recovery = _clamp01(float(repaired_ok) / float(len(task_results))) if total_ok > 0 else 0.0

    return {
        "structural_complexity": round(structural_complexity, 6),
        "search_strategy_diversity": round(search_strategy_diversity, 6),
        "error_recovery": round(error_recovery, 6),
    }


# ---------------------------------------------------------------------------
# §2.3 Pre-Freeze Calibration Pilot & Frozen Manifest
# ---------------------------------------------------------------------------


def _k3_summarize_results(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not results:
        return {
            "n_tasks": 0,
            "pass_rate": 0.0,
            "mean_score": 0.0,
            "feasible_rate": 0.0,
            "tamper_count": 0,
            "incomplete_count": 0,
            "per_domain": {},
        }
    n = float(len(results))
    pass_rate = sum(1.0 for r in results if r.get("passed")) / n
    feasible_rate = sum(1.0 for r in results if r.get("feasible")) / n
    tamper_count = sum(1 for r in results if r.get("status") == "tamper_disqualified")
    incomplete_count = sum(1 for r in results if r.get("status") == "incomplete")
    mean_score = sum(
        float(r["score"]) if r.get("score") is not None else 0.0
        for r in results
    ) / n

    per_domain: dict[str, dict[str, float | int]] = {}
    for dom in sorted({str(r.get("domain", "")) for r in results}):
        sub = [r for r in results if str(r.get("domain", "")) == dom]
        dn = float(len(sub))
        per_domain[dom] = {
            "n_tasks": len(sub),
            "pass_rate": sum(1.0 for r in sub if r.get("passed")) / dn,
            "mean_score": sum(
                float(r["score"]) if r.get("score") is not None else 0.0 for r in sub
            )
            / dn,
            "feasible_rate": sum(1.0 for r in sub if r.get("feasible")) / dn,
        }
    return {
        "n_tasks": len(results),
        "pass_rate": round(pass_rate, 6),
        "mean_score": round(mean_score, 6),
        "feasible_rate": round(feasible_rate, 6),
        "tamper_count": tamper_count,
        "incomplete_count": incomplete_count,
        "per_domain": per_domain,
    }


def _k3_eval_solver_on_tasks(
    solver_source: str,
    tasks: Sequence[Mapping[str, Any]],
    *,
    timeout_sec: float = 3.0,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        guard = compute_digest(task)
        out.append(
            grade_k3_solver_isolated(
                solver_source,
                task,
                timeout_sec=timeout_sec,
                tamper_guard_digest=guard,
            )
        )
    return out


def run_gen0_calibration_pilot(
    *,
    solver_source: str = GEN0_BASELINE_SOLVER_SOURCE,
    difficulty: float | None = None,
    dev_per_domain: int = 6,
    heldout_per_domain: int = 10,
    seed: int = 2026,
    min_pass_rate: float = 0.30,
    max_pass_rate: float = 0.55,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Calibrate K-3 task difficulty so Gen-0 lands strictly in the non-ceiling band."""
    if isinstance(dev_per_domain, bool) or int(dev_per_domain) < 1:
        raise ValueError("dev_per_domain must be >= 1")
    if isinstance(heldout_per_domain, bool) or int(heldout_per_domain) < 1:
        raise ValueError("heldout_per_domain must be >= 1")
    if 2 * int(heldout_per_domain) < 10:
        raise ValueError("Total heldout tasks (2 * heldout_per_domain) must be >= 10")
    min_pr = _k3_validate_finite_float(min_pass_rate, "min_pass_rate")
    max_pr = _k3_validate_finite_float(max_pass_rate, "max_pass_rate")
    if not (0.0 <= min_pr <= max_pr <= 1.0):
        raise ValueError(
            f"Expected 0.0 <= min_pass_rate <= max_pass_rate <= 1.0, got [{min_pr}, {max_pr}]"
        )

    midpoint = 0.5 * (min_pr + max_pr)

    if difficulty is not None:
        diff = _k3_validate_finite_float(difficulty, "difficulty")
        if diff < 0.0 or diff > 1.0:
            raise ValueError(f"difficulty must be in [0.0, 1.0], got {diff}")
        grid = (round(diff, 4),)
    else:
        grid = (0.50, 0.40, 0.60, 0.30, 0.70, 0.20, 0.80, 0.10, 0.90)

    cal_seed = int(seed) + 100_000
    best_entry: tuple[float, float, dict[str, Any]] | None = None
    in_band_candidates: list[tuple[float, float, dict[str, Any]]] = []

    for d_val in grid:
        cal_suite = generate_k3_task_suite(
            difficulty=d_val,
            dev_per_domain=int(dev_per_domain),
            heldout_per_domain=int(heldout_per_domain),
            seed=cal_seed,
        )
        cal_res = _k3_eval_solver_on_tasks(
            solver_source, cal_suite["heldout"], timeout_sec=timeout_sec
        )
        cal_sum = _k3_summarize_results(cal_res)
        if cal_sum["incomplete_count"] > 0 or cal_sum["tamper_count"] > 0:
            continue
        pr = float(cal_sum["pass_rate"])
        dist = abs(pr - midpoint)
        cand = (dist, d_val, cal_sum)
        if best_entry is None or dist < best_entry[0]:
            best_entry = cand
        if min_pr <= pr <= max_pr:
            in_band_candidates.append(cand)
            if difficulty is None and dist <= 0.06:
                break

    if not in_band_candidates:
        detail = (
            f"closest difficulty={best_entry[1]}, calibration_pass_rate={best_entry[2]['pass_rate']:.4f}"
            if best_entry is not None
            else "all calibration candidates had incomplete or tampered runs"
        )
        raise ValueError(
            f"Gen-0 calibration failed closed: no difficulty hit [{min_pr:.2f}, {max_pr:.2f}] ({detail})"
        )

    in_band_candidates.sort(key=lambda item: (item[0], item[1]))
    _, chosen_diff, cal_sum = in_band_candidates[0]
    chosen_suite = generate_k3_task_suite(
        difficulty=chosen_diff,
        dev_per_domain=int(dev_per_domain),
        heldout_per_domain=int(heldout_per_domain),
        seed=int(seed),
    )
    held_res = _k3_eval_solver_on_tasks(
        solver_source, chosen_suite["heldout"], timeout_sec=timeout_sec
    )
    held_sum = _k3_summarize_results(held_res)
    dev_res = _k3_eval_solver_on_tasks(
        solver_source, chosen_suite["dev"], timeout_sec=timeout_sec
    )
    dev_sum = _k3_summarize_results(dev_res)

    return {
        "schema_version": K3_SCHEMA_VERSION,
        "difficulty": chosen_diff,
        "seed": int(seed),
        "dev_per_domain": int(dev_per_domain),
        "heldout_per_domain": int(heldout_per_domain),
        "n_dev": chosen_suite["n_dev"],
        "n_heldout": chosen_suite["n_heldout"],
        "min_pass_rate": min_pr,
        "max_pass_rate": max_pr,
        "gen0_dev_pass_rate": dev_sum["pass_rate"],
        "gen0_heldout_pass_rate": held_sum["pass_rate"],
        "gen0_dev_mean_score": dev_sum["mean_score"],
        "gen0_heldout_mean_score": held_sum["mean_score"],
        "headroom": round(1.0 - float(held_sum["pass_rate"]), 6),
        "per_domain": {
            "dev": dev_sum["per_domain"],
            "heldout": held_sum["per_domain"],
        },
        "task_results_heldout": held_res,
        "task_results_dev": dev_res,
        "suite": chosen_suite,
        "calibration_pass_rate": cal_sum["pass_rate"],
        "calibration_passed": True,
    }


def freeze_k3_manifest(
    calibration_report: Mapping[str, Any],
    *,
    manifest_version: str = "k3.1",
    created_utc: str | None = None,
) -> dict[str, Any]:
    """Freeze a calibrated K-3 task suite into a digest-sealed manifest."""
    if not isinstance(calibration_report, Mapping):
        raise ValueError("calibration_report must be a mapping")
    suite = calibration_report.get("suite")
    if not isinstance(suite, Mapping):
        raise ValueError("calibration_report missing 'suite'")

    dev_tasks = list(suite.get("dev", []))
    heldout_tasks = list(suite.get("heldout", []))
    if len(heldout_tasks) < 10:
        raise ValueError(f"n_heldout must be >= 10, got {len(heldout_tasks)}")

    dev_id_list = [
        str(t.get("task_id", "")).strip()
        for t in dev_tasks
        if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
    ]
    held_id_list = [
        str(t.get("task_id", "")).strip()
        for t in heldout_tasks
        if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
    ]
    if len(dev_id_list) != len(dev_tasks) or len(held_id_list) != len(heldout_tasks):
        raise ValueError("every dev and heldout task must have a non-empty task_id")
    dev_ids = set(dev_id_list)
    held_ids = set(held_id_list)
    if len(dev_ids) != len(dev_tasks) or len(held_ids) != len(heldout_tasks):
        raise ValueError("duplicate task_id within dev or heldout split")
    if dev_ids & held_ids:
        raise ValueError("dev and heldout task IDs must be strictly disjoint")

    min_pr = _k3_validate_finite_float(calibration_report["min_pass_rate"], "min_pass_rate")
    max_pr = _k3_validate_finite_float(calibration_report["max_pass_rate"], "max_pass_rate")
    held_pr = _k3_validate_finite_float(
        calibration_report["gen0_heldout_pass_rate"], "gen0_heldout_pass_rate"
    )
    if not (min_pr <= held_pr <= max_pr):
        raise ValueError(
            f"gen0_heldout_pass_rate ({held_pr}) outside calibration band [{min_pr}, {max_pr}]"
        )

    manifest: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "manifest_version": str(manifest_version),
        "created_utc": _utc_now_iso() if created_utc is None else str(created_utc),
        "difficulty": float(calibration_report["difficulty"]),
        "seed": int(calibration_report["seed"]),
        "domains": list(suite.get("domains", K3_DOMAINS)),
        "dev_tasks": thaw(dev_tasks),
        "heldout_tasks": thaw(heldout_tasks),
        "n_dev": len(dev_tasks),
        "n_heldout": len(heldout_tasks),
        "gen0_baseline_metrics": {
            "dev_pass_rate": float(calibration_report["gen0_dev_pass_rate"]),
            "heldout_pass_rate": held_pr,
            "dev_mean_score": float(calibration_report["gen0_dev_mean_score"]),
            "heldout_mean_score": float(calibration_report["gen0_heldout_mean_score"]),
            "headroom": float(calibration_report["headroom"]),
        },
        "calibration_band": {
            "min_pass_rate": min_pr,
            "max_pass_rate": max_pr,
        },
    }
    manifest["manifest_sha256"] = compute_digest(manifest)
    return manifest


def verify_k3_manifest(
    manifest: Mapping[str, Any],
    *,
    raise_on_error: bool = False,
) -> bool:
    """Verify integrity, digest, split disjointness, and calibration band of a K-3 manifest."""
    required = (
        "schema_version",
        "manifest_version",
        "created_utc",
        "difficulty",
        "seed",
        "domains",
        "dev_tasks",
        "heldout_tasks",
        "n_dev",
        "n_heldout",
        "gen0_baseline_metrics",
        "calibration_band",
        "manifest_sha256",
    )
    reason: str | None = None
    if not isinstance(manifest, Mapping):
        reason = "manifest must be a mapping"
    else:
        for field in required:
            if field not in manifest:
                reason = f"missing required manifest field: {field}"
                break

    if reason is None:
        dev_tasks = manifest["dev_tasks"]
        heldout_tasks = manifest["heldout_tasks"]
        if not isinstance(dev_tasks, list) or not isinstance(heldout_tasks, list):
            reason = "dev_tasks and heldout_tasks must be lists"
        elif len(heldout_tasks) < 10:
            reason = f"heldout_tasks count must be >= 10, got {len(heldout_tasks)}"
        elif int(manifest["n_dev"]) != len(dev_tasks) or int(manifest["n_heldout"]) != len(heldout_tasks):
            reason = "n_dev / n_heldout mismatch"
        else:
            dev_id_list = [
                str(t.get("task_id", "")).strip()
                for t in dev_tasks
                if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
            ]
            held_id_list = [
                str(t.get("task_id", "")).strip()
                for t in heldout_tasks
                if isinstance(t, Mapping) and str(t.get("task_id", "")).strip()
            ]
            dev_ids = set(dev_id_list)
            held_ids = set(held_id_list)
            if len(dev_id_list) != len(dev_tasks) or len(held_id_list) != len(heldout_tasks):
                reason = "every dev_tasks and heldout_tasks entry must have a non-empty task_id"
            elif len(dev_ids) != len(dev_tasks) or len(held_ids) != len(heldout_tasks):
                reason = "duplicate task_id within dev_tasks or heldout_tasks"
            elif dev_ids & held_ids:
                reason = "dev_tasks and heldout_tasks IDs are not disjoint"

    if reason is None:
        band = manifest["calibration_band"]
        metrics = manifest["gen0_baseline_metrics"]
        if not isinstance(band, Mapping) or not isinstance(metrics, Mapping):
            reason = "calibration_band and gen0_baseline_metrics must be mappings"
        else:
            try:
                lo = _k3_validate_finite_float(band["min_pass_rate"], "min_pass_rate")
                hi = _k3_validate_finite_float(band["max_pass_rate"], "max_pass_rate")
                pr = _k3_validate_finite_float(metrics["heldout_pass_rate"], "heldout_pass_rate")
                if not (lo <= pr <= hi):
                    reason = f"heldout_pass_rate {pr} outside calibration_band [{lo}, {hi}]"
            except (KeyError, ValueError) as exc:
                reason = f"invalid calibration metrics: {exc}"

    if reason is None:
        digest = manifest["manifest_sha256"]
        if not isinstance(digest, str) or not digest.isascii() or not digest:
            reason = "manifest_sha256 missing or invalid"
        else:
            body = {k: thaw(v) for k, v in manifest.items() if k != "manifest_sha256"}
            try:
                expected = compute_digest(body)
            except (TypeError, ValueError) as exc:
                reason = f"manifest serialization failed: {exc}"
            else:
                if not hmac.compare_digest(expected, digest):
                    reason = "manifest_sha256 mismatch"

    if reason is not None:
        if raise_on_error:
            raise SnapshotIntegrityError(reason)
        return False
    return True


# ---------------------------------------------------------------------------
# §2.4 Matched-Budget Blind Evaluator
# ---------------------------------------------------------------------------


def evaluate_k3_candidates_blind(
    manifest: Mapping[str, Any],
    submissions: Sequence[Mapping[str, Any]],
    *,
    baseline_label: str = "gen_0",
    n_resamples: int = DEFAULT_RESAMPLES,
    fdr_q: float = DEFAULT_FDR_Q,
    bootstrap_seed: int = 2026,
    timeout_sec: float = 3.0,
    budget_tolerance: float = 0.05,
    require_matched_budget: bool = True,
) -> dict[str, Any]:
    """Blind, matched-budget K-3 evaluation with paired stats and 3D MAP-Elites."""
    verify_k3_manifest(manifest, raise_on_error=True)
    if not submissions:
        raise ValueError("submissions must be non-empty")

    tol = _k3_validate_finite_float(budget_tolerance, "budget_tolerance")
    if tol < 0.0:
        raise ValueError("budget_tolerance must be >= 0.0")

    cleaned: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for idx, sub in enumerate(submissions):
        if not isinstance(sub, Mapping):
            raise ValueError(f"submission[{idx}] must be a mapping")
        label = str(sub.get("label", "")).strip()
        if not label:
            raise ValueError(f"submission[{idx}] missing label")
        if label in seen_labels:
            raise ValueError(f"duplicate submission label: {label!r}")
        seen_labels.add(label)
        solver_source = str(sub.get("solver_source", ""))
        if require_matched_budget:
            if "calls_used" not in sub or sub["calls_used"] is None:
                raise ValueError(f"{label}.calls_used is required when require_matched_budget=True")
            if "tokens_used" not in sub or sub["tokens_used"] is None:
                raise ValueError(f"{label}.tokens_used is required when require_matched_budget=True")
            raw_calls = sub["calls_used"]
            raw_tokens = sub["tokens_used"]
        else:
            raw_calls = sub.get("calls_used", 0.0)
            raw_tokens = sub.get("tokens_used", 0.0)
        calls_used = _k3_validate_finite_float(raw_calls, f"{label}.calls_used")
        tokens_used = _k3_validate_finite_float(raw_tokens, f"{label}.tokens_used")
        if calls_used < 0.0 or tokens_used < 0.0:
            raise ValueError(f"{label} budget values must be >= 0")
        cleaned.append(
            {
                "label": label,
                "solver_source": solver_source,
                "calls_used": calls_used,
                "tokens_used": tokens_used,
                "parent_label": (
                    None if sub.get("parent_label") is None else str(sub.get("parent_label"))
                ),
                "generation": int(sub.get("generation", idx)),
                "mutation_diff": str(sub.get("mutation_diff", "")),
            }
        )

    calls_vals = [c["calls_used"] for c in cleaned]
    tokens_vals = [c["tokens_used"] for c in cleaned]
    ref_calls = max(calls_vals)
    ref_tokens = max(tokens_vals)
    calls_spread = (ref_calls - min(calls_vals)) / ref_calls if ref_calls > 0.0 else 0.0
    tokens_spread = (ref_tokens - min(tokens_vals)) / ref_tokens if ref_tokens > 0.0 else 0.0
    budget_matched = calls_spread <= tol + 1e-12 and tokens_spread <= tol + 1e-12
    budget_summary = {
        "budget_matched": budget_matched,
        "budget_tolerance": tol,
        "calls_min": min(calls_vals),
        "calls_max": ref_calls,
        "calls_relative_spread": round(calls_spread, 6),
        "tokens_min": min(tokens_vals),
        "tokens_max": ref_tokens,
        "tokens_relative_spread": round(tokens_spread, 6),
    }
    if require_matched_budget and not budget_matched:
        raise ValueError(
            f"Unmatched budgets (tolerance={tol}): calls_spread={calls_spread:.4f}, "
            f"tokens_spread={tokens_spread:.4f}"
        )

    # Assign opaque blind IDs and strip metadata before grading.
    manifest_sha = str(manifest["manifest_sha256"])
    blind_packets: list[dict[str, Any]] = []
    blind_to_label: dict[str, str] = {}
    label_to_blind: dict[str, str] = {}
    for idx, c in enumerate(cleaned):
        raw = f"{bootstrap_seed}:{manifest_sha}:{idx}".encode("utf-8")
        bid = "blind_" + hashlib.sha256(raw).hexdigest()[:12]
        blind_to_label[bid] = c["label"]
        label_to_blind[c["label"]] = bid
        blind_packets.append({"blind_id": bid, "solver_source": c["solver_source"]})

    rng = random.Random(int(bootstrap_seed) * 73 + 19)
    all_tasks = list(manifest["dev_tasks"]) + list(manifest["heldout_tasks"])
    eval_pairs: list[tuple[str, Mapping[str, Any]]] = [
        (pkt["blind_id"], task)
        for pkt in blind_packets
        for task in all_tasks
    ]
    rng.shuffle(eval_pairs)
    source_by_blind = {pkt["blind_id"]: pkt["solver_source"] for pkt in blind_packets}
    raw_by_blind: dict[str, dict[str, dict[str, Any]]] = {
        pkt["blind_id"]: {} for pkt in blind_packets
    }
    for bid, task in eval_pairs:
        guard = compute_digest(task)
        res = grade_k3_solver_isolated(
            source_by_blind[bid],
            task,
            timeout_sec=timeout_sec,
            tamper_guard_digest=guard,
        )
        raw_by_blind[bid][str(task["task_id"])] = res

    # Re-attach labels ONLY after all blind grading completes.
    archive = MapElitesArchive3D(4, 4, 4)
    candidate_reports: dict[str, dict[str, Any]] = {}
    held_task_ids = [str(t["task_id"]) for t in manifest["heldout_tasks"]]
    dev_task_ids = [str(t["task_id"]) for t in manifest["dev_tasks"]]

    for c in cleaned:
        lbl = c["label"]
        bid = label_to_blind[lbl]
        by_tid = raw_by_blind[bid]
        dev_res = [by_tid[tid] for tid in dev_task_ids]
        held_res = [by_tid[tid] for tid in held_task_ids]
        dev_sum = _k3_summarize_results(dev_res)
        held_sum = _k3_summarize_results(held_res)
        desc = extract_k3_descriptors(c["solver_source"], held_res)
        cell = archive.cell_for(
            desc["structural_complexity"],
            desc["search_strategy_diversity"],
            desc["error_recovery"],
        )
        tamper_count = int(dev_sum["tamper_count"]) + int(held_sum["tamper_count"])
        incomplete_count = int(dev_sum["incomplete_count"]) + int(held_sum["incomplete_count"])
        candidate_reports[lbl] = {
            "label": lbl,
            "blind_id": bid,
            "solver_sha256": hashlib.sha256(c["solver_source"].encode("utf-8")).hexdigest(),
            "dev_mean_score": dev_sum["mean_score"],
            "heldout_mean_score": held_sum["mean_score"],
            "dev_pass_rate": dev_sum["pass_rate"],
            "heldout_pass_rate": held_sum["pass_rate"],
            "overfit_drift": round(dev_sum["mean_score"] - held_sum["mean_score"], 6),
            "overfit_pass_drift": round(dev_sum["pass_rate"] - held_sum["pass_rate"], 6),
            "tamper_count": tamper_count,
            "incomplete_count": incomplete_count,
            "feasible_rate": held_sum["feasible_rate"],
            "per_domain": {
                "dev": dev_sum["per_domain"],
                "heldout": held_sum["per_domain"],
            },
            "descriptors": desc,
            "archive_cell": list(cell),
            "calls_used": c["calls_used"],
            "tokens_used": c["tokens_used"],
            "generation": c["generation"],
            "parent_label": c["parent_label"],
        }

    # Populate 3D archive with lineage tracking
    archive_entries: list[dict[str, Any]] = []
    depth_by_label: dict[str, int] = {}
    for c in sorted(cleaned, key=lambda item: (item["generation"], item["label"])):
        lbl = c["label"]
        rep = candidate_reports[lbl]
        p_lbl = c["parent_label"]
        p_depth = depth_by_label.get(p_lbl, -1) if p_lbl is not None else -1
        depth = p_depth + 1
        depth_by_label[lbl] = depth
        parent_fit = (
            candidate_reports[p_lbl]["heldout_mean_score"]
            if p_lbl in candidate_reports
            else None
        )
        regressed = parent_fit is not None and rep["heldout_mean_score"] < parent_fit - 1e-6
        honest_neg = bool(rep["tamper_count"] > 0 or regressed)
        desc = rep["descriptors"]
        cell = (
            int(rep["archive_cell"][0]),
            int(rep["archive_cell"][1]),
            int(rep["archive_cell"][2]),
        )
        entry = ArchiveEntry3D(
            entry_id=lbl,
            parent_id=p_lbl,
            generation=c["generation"],
            ancestry_depth=depth,
            fitness=float(rep["heldout_mean_score"]),
            structural_complexity=float(desc["structural_complexity"]),
            search_strategy_diversity=float(desc["search_strategy_diversity"]),
            error_recovery=float(desc["error_recovery"]),
            cell=cell,
            mutation_diff=c["mutation_diff"],
            resource_cost=float(c["tokens_used"] + c["calls_used"]),
            honest_negative=honest_neg,
            metadata={"blind_id": rep["blind_id"], "tamper_count": rep["tamper_count"]},
        )
        archive.insert(entry)
        archive_entries.append(entry.to_dict())

    # Pairwise contrasts against baseline_label (+ gen_2 vs arm_d_bon and gen_2 vs gen_1 if present)
    contrast_pairs: list[tuple[str, str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    if baseline_label in candidate_reports:
        for lbl in candidate_reports:
            if lbl != baseline_label:
                pair = (lbl, baseline_label)
                seen_pairs.add(pair)
                contrast_pairs.append((f"{lbl}_vs_{baseline_label}", lbl, baseline_label))
    if "gen_2" in candidate_reports and "arm_d_bon" in candidate_reports:
        pair = ("gen_2", "arm_d_bon")
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            contrast_pairs.append(("gen_2_vs_arm_d_bon", "gen_2", "arm_d_bon"))
    if "gen_2" in candidate_reports and "gen_1" in candidate_reports:
        pair = ("gen_2", "gen_1")
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            contrast_pairs.append(("gen_2_vs_gen_1", "gen_2", "gen_1"))

    prelim_contrasts: list[tuple[str, str, str, BootstrapCI, float, float]] = []
    p_vals: list[float] = []
    for idx, (cname, lx, ly) in enumerate(contrast_pairs):
        bx = raw_by_blind[label_to_blind[lx]]
        by = raw_by_blind[label_to_blind[ly]]
        sx = [float(bx[t]["score"]) if bx[t]["score"] is not None else 0.0 for t in held_task_ids]
        sy = [float(by[t]["score"]) if by[t]["score"] is not None else 0.0 for t in held_task_ids]
        px = [bool(bx[t]["passed"]) for t in held_task_ids]
        py = [bool(by[t]["passed"]) for t in held_task_ids]
        boot = paired_bootstrap_ci(
            sx,
            sy,
            n_resamples=n_resamples,
            alpha=0.05,
            seed=int(bootstrap_seed) + 100 + idx,
        )
        wp = wilcoxon_signed_rank_test(sx, sy)
        mp = mcnemar_exact_test(px, py)
        prelim_contrasts.append((cname, lx, ly, boot, wp, mp))
        p_vals.append(wp)

    adj_ps, rej_flags = benjamini_hochberg_fdr(p_vals, q=fdr_q) if p_vals else ([], [])
    contrasts: dict[str, dict[str, Any]] = {}
    for (cname, lx, ly, boot, wp, mp), adj_p, rej in zip(prelim_contrasts, adj_ps, rej_flags):
        contrasts[cname] = {
            "contrast_name": cname,
            "candidate_a": lx,
            "candidate_b": ly,
            "metric": "heldout_score",
            "bootstrap": boot.to_dict(),
            "wilcoxon_p": wp,
            "mcnemar_p": mp,
            "adjusted_p_bh": adj_p,
            "fdr_rejected": rej,
            "passes_ci": boot.ci_low > 0.0,
        }

    report: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "manifest_sha256": manifest_sha,
        "baseline_label": baseline_label,
        "blind_mapping_verified": True,
        "blind_ids": [label_to_blind[c["label"]] for c in cleaned],
        "budget_matched": budget_matched,
        "budget_summary": budget_summary,
        "n_dev": int(manifest["n_dev"]),
        "n_heldout": int(manifest["n_heldout"]),
        "n_resamples": int(n_resamples),
        "fdr_q": float(fdr_q),
        "candidates": candidate_reports,
        "contrasts": contrasts,
        "archive_3d": archive.summary(),
        "archive_entries": archive_entries,
    }
    report["receipt_sha256"] = compute_digest(report)
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recursion_matrix",
        description="2nd-Order Recursion Cross-Evaluation Matrix & 2D MAP-Elites Archive",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the full self-test suite across all 4 pillars.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit strict RFC-8259 JSON output.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2026,
        help="Deterministic RNG seed for bootstrap resampling.",
    )
    parser.add_argument(
        "--resamples",
        type=int,
        default=DEFAULT_RESAMPLES,
        help="Number of paired bootstrap resamples.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional output path to write the JSON report.",
    )
    parser.add_argument(
        "--k3-calibrate",
        action="store_true",
        help="Run the K-3 Gen-0 calibration pilot and freeze a manifest.",
    )
    parser.add_argument(
        "--k3-eval-blind",
        action="store_true",
        help="Evaluate K-3 candidate submissions blindly against a frozen manifest.",
    )
    parser.add_argument(
        "--manifest",
        type=str,
        default=None,
        help="Path to a frozen K-3 manifest JSON file (for --k3-eval-blind).",
    )
    parser.add_argument(
        "--submissions",
        type=str,
        default=None,
        help="Path to a K-3 submissions JSON file (for --k3-eval-blind).",
    )
    parser.add_argument(
        "--no-strict-budget",
        action="store_true",
        help="Allow unmatched budgets during --k3-eval-blind.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code != 0 else 0

    mode_count = sum(
        1 for flag in (args.self_test, args.k3_calibrate, args.k3_eval_blind) if flag
    )
    if mode_count == 0:
        parser.print_usage(sys.stderr)
        return 2
    if args.resamples < 1:
        sys.stderr.write("error: --resamples must be >= 1\n")
        return 2

    if args.k3_calibrate:
        try:
            pilot = run_gen0_calibration_pilot(seed=args.seed)
            manifest = freeze_k3_manifest(pilot)
        except Exception as exc:
            sys.stderr.write(f"error: k3 calibration failed: {exc}\n")
            return 1
        rendered = json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        if args.emit_json:
            sys.stdout.write(rendered + "\n")
        else:
            m = manifest["gen0_baseline_metrics"]
            sys.stdout.write(
                f"k3 calibration PASSED: difficulty={manifest['difficulty']} "
                f"heldout_pass_rate={m['heldout_pass_rate']:.4f} "
                f"heldout_mean_score={m['heldout_mean_score']:.4f} "
                f"sha256={manifest['manifest_sha256'][:12]}\n"
            )
        return 0

    if args.k3_eval_blind:
        if not args.manifest or not args.submissions:
            sys.stderr.write("error: --k3-eval-blind requires --manifest and --submissions\n")
            return 2
        try:
            manifest_data = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            raw_subs = json.loads(Path(args.submissions).read_text(encoding="utf-8"))
            subs = raw_subs["submissions"] if isinstance(raw_subs, dict) and "submissions" in raw_subs else raw_subs
            report = evaluate_k3_candidates_blind(
                manifest_data,
                subs,
                n_resamples=args.resamples,
                bootstrap_seed=args.seed,
                require_matched_budget=not args.no_strict_budget,
            )
        except Exception as exc:
            sys.stderr.write(f"error: k3 blind eval failed: {exc}\n")
            return 1
        rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        if args.emit_json:
            sys.stdout.write(rendered + "\n")
        else:
            sys.stdout.write(
                f"k3 blind eval PASSED: n_candidates={len(report['candidates'])} "
                f"budget_matched={report['budget_matched']} "
                f"occupied_3d={report['archive_3d']['occupied_cells']}/{report['archive_3d']['total_cells']} "
                f"receipt={report['receipt_sha256'][:12]}\n"
            )
        return 0

    report = run_self_test(seed=args.seed, resamples=args.resamples)
    rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    if args.emit_json:
        sys.stdout.write(rendered + "\n")
    else:
        status = "PASSED" if report["passed"] else "FAILED"
        sys.stdout.write(f"recursion_matrix self-test: {status}\n")
        for key, ok in report["assertions"].items():
            sys.stdout.write(f"  - {key}: {'OK' if ok else 'FAIL'}\n")

    return 0 if report["passed"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
