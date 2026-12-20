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
from collections.abc import Mapping, Sequence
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code != 0 else 0

    if not args.self_test:
        parser.print_usage(sys.stderr)
        return 2
    if args.resamples < 1:
        sys.stderr.write("error: --resamples must be >= 1\n")
        return 2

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
