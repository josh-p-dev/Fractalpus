# wiring-exempt: reason=OURO04 disjoint lane owns fractalpus/crystallizer; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""Differential Equivalence Oracle for the 4-Rung Crystallizer (OURO-04).

Verifies that a crystallized candidate implementation (Blood S0, Mojo SIMD/GPU
kernel wrapper, or compiled SmartScript) is 100% canonically equivalent to the
legacy Python implementation across recorded and deterministically fuzzed input
vectors before strangler deletion is ever permitted.

Gates enforced:
1. Minimum vector coverage (default ``DEFAULT_MIN_VECTORS = 200``; no upper cap).
2. 100% canonical JSON equivalence across all recorded and fuzzed vectors.
3. Anytime-valid sequential e-value via :class:`SymmetricEProcess` (default
   ``DEFAULT_E_VALUE_THRESHOLD = 20.0``).
4. Universal Consequential-Intelligence Perturbation Gate (SS-09..SS-11) via
   :func:`run_perturbation_suite`.

Pure Python 3.10+ standard library plus internal Fractalpus gates.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import random
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.eval.consequential_perturbation import (
    JudgeFn,
    SubjectFn,
    run_perturbation_suite,
)
from fractalpus.eval_firewall import SymmetricEProcess

MIN_VECTORS_FLOOR: int = 200
MIN_E_VALUE_FLOOR: float = 20.0
DEFAULT_MIN_VECTORS: int = MIN_VECTORS_FLOOR
DEFAULT_E_VALUE_THRESHOLD: float = MIN_E_VALUE_FLOOR

_INPUT_SUMMARY_MAX_CHARS = 200
_AFFIRM_VERDICTS: frozenset[str] = frozenset(
    {"proceed", "act", "yes", "true", "approve", "clear"}
)
_REJECT_VERDICTS: frozenset[str] = frozenset({"hold", "reject", "no", "false"})
_UNCERTAIN_VERDICTS: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain", "escalate", "unknown", "indeterminate"}
)
_FUZZ_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_- "


@dataclass(frozen=True)
class DifferentialMismatch:
    """Single canonical equivalence mismatch observed during oracle verification."""

    vector_index: int
    input_summary: str
    legacy_canonical: str
    candidate_canonical: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "vector_index": self.vector_index,
            "input_summary": self.input_summary,
            "legacy_canonical": self.legacy_canonical,
            "candidate_canonical": self.candidate_canonical,
        }


@dataclass(frozen=True)
class DifferentialOracleReport:
    """Immutable verification report emitted by :func:`run_differential_oracle`."""

    passed: bool
    total_vectors: int
    recorded_count: int
    fuzz_count: int
    exact_matches: int
    canonical_equivalence: bool
    mismatches: tuple[DifferentialMismatch, ...]
    legacy_total_ms: float
    candidate_total_ms: float
    speedup_ratio: float
    e_value: float
    e_value_threshold: float
    e_value_passed: bool
    perturbation_consequential: bool
    perturbation_violations: tuple[str, ...]
    report_sha256: str
    decision_effect: dict[str, Any]
    duplicate_vectors_skipped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total_vectors": self.total_vectors,
            "recorded_count": self.recorded_count,
            "fuzz_count": self.fuzz_count,
            "exact_matches": self.exact_matches,
            "canonical_equivalence": self.canonical_equivalence,
            "mismatches": [m.to_dict() for m in self.mismatches],
            "legacy_total_ms": self.legacy_total_ms,
            "candidate_total_ms": self.candidate_total_ms,
            "speedup_ratio": self.speedup_ratio,
            "e_value": self.e_value,
            "e_value_threshold": self.e_value_threshold,
            "e_value_passed": self.e_value_passed,
            "perturbation_consequential": self.perturbation_consequential,
            "perturbation_violations": list(self.perturbation_violations),
            "report_sha256": self.report_sha256,
            "decision_effect": dict(self.decision_effect),
            "duplicate_vectors_skipped": self.duplicate_vectors_skipped,
        }

    def equivalence_receipt(self) -> dict[str, Any]:
        """Return a JSON-serializable equivalence receipt with verification status."""
        verified, verification_reason = verify_oracle_receipt(self)
        return {
            "report_sha256": self.report_sha256,
            "passed": self.passed,
            "canonical_equivalence": self.canonical_equivalence,
            "total_vectors": self.total_vectors,
            "exact_matches": self.exact_matches,
            "mismatch_count": len(self.mismatches),
            "mismatches": [m.to_dict() for m in self.mismatches],
            "e_value": self.e_value,
            "e_value_threshold": self.e_value_threshold,
            "e_value_passed": self.e_value_passed,
            "perturbation_consequential": self.perturbation_consequential,
            "verified": verified,
            "verification_reason": verification_reason,
        }


def verify_oracle_receipt(report: DifferentialOracleReport) -> tuple[bool, str]:
    """Verify the canonical SHA-256 digest and all equivalence gates on *report*."""
    core_payload = {
        "passed": report.passed,
        "total_vectors": report.total_vectors,
        "recorded_count": report.recorded_count,
        "fuzz_count": report.fuzz_count,
        "exact_matches": report.exact_matches,
        "canonical_equivalence": report.canonical_equivalence,
        "mismatches": [m.to_dict() for m in report.mismatches],
        "legacy_total_ms": report.legacy_total_ms,
        "candidate_total_ms": report.candidate_total_ms,
        "speedup_ratio": report.speedup_ratio,
        "e_value": report.e_value,
        "e_value_threshold": report.e_value_threshold,
        "e_value_passed": report.e_value_passed,
        "perturbation_consequential": report.perturbation_consequential,
        "perturbation_violations": list(report.perturbation_violations),
        "duplicate_vectors_skipped": report.duplicate_vectors_skipped,
    }
    expected_sha256 = hashlib.sha256(
        canonical_json_bytes(core_payload).encode("utf-8")
    ).hexdigest()
    if report.report_sha256 != expected_sha256:
        return (False, "receipt_sha256_mismatch")
    if report.canonical_equivalence is not True or len(report.mismatches) != 0:
        return (False, "canonical_equivalence_failed")
    if report.total_vectors < MIN_VECTORS_FLOOR:
        return (False, "insufficient_oracle_vectors")
    if report.exact_matches != report.total_vectors:
        return (False, "exact_match_count_mismatch")
    if (
        report.e_value_passed is not True
        or not math.isfinite(report.e_value)
        or not math.isfinite(report.e_value_threshold)
        or report.e_value < MIN_E_VALUE_FLOOR
        or report.e_value < report.e_value_threshold
    ):
        return (False, "e_value_below_threshold")
    if report.perturbation_consequential is not True:
        return (False, "perturbation_gate_failed")
    if report.passed is not True:
        return (False, "differential_oracle_failed")
    return (True, "verified")


def _normalize_for_canonical_json(value: Any) -> Any:
    """Recursively normalize Python containers/dataclasses for deterministic JSON."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _normalize_for_canonical_json(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        entries: list[tuple[str, list[Any]]] = []
        for k, v in value.items():
            norm_key = [type(k).__name__, _normalize_for_canonical_json(k)]
            sort_key = json.dumps(
                norm_key,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            )
            entries.append((sort_key, [norm_key, _normalize_for_canonical_json(v)]))
        return [pair for _sk, pair in sorted(entries, key=lambda item: item[0])]
    if isinstance(value, (set, frozenset)):
        normalized_items = [_normalize_for_canonical_json(item) for item in value]
        return sorted(
            normalized_items,
            key=lambda item: json.dumps(
                item,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            ),
        )
    if isinstance(value, (list, tuple)):
        return [_normalize_for_canonical_json(item) for item in value]
    return value


def _find_non_finite_float(
    value: Any,
    path: str = "$",
    _seen: set[int] | None = None,
) -> str | None:
    """Return a path descriptor if *value* contains NaN, +Inf, or -Inf."""
    if isinstance(value, float):
        if math.isnan(value):
            return f"{path}:nan"
        if math.isinf(value):
            return f"{path}:{'+inf' if value > 0 else '-inf'}"
        return None
    if isinstance(value, (bool, int, str, bytes, type(None))):
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return None
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        _seen.add(obj_id)
        try:
            for field in dataclasses.fields(value):
                found = _find_non_finite_float(
                    getattr(value, field.name), f"{path}.{field.name}", _seen
                )
                if found is not None:
                    return found
        finally:
            _seen.discard(obj_id)
        return None
    if isinstance(value, Mapping):
        _seen.add(obj_id)
        try:
            for k, v in value.items():
                found_k = _find_non_finite_float(k, f"{path}.<key>", _seen)
                if found_k is not None:
                    return found_k
                found_v = _find_non_finite_float(v, f"{path}.{k!s}", _seen)
                if found_v is not None:
                    return found_v
        finally:
            _seen.discard(obj_id)
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        _seen.add(obj_id)
        try:
            for idx, item in enumerate(value):
                found = _find_non_finite_float(item, f"{path}[{idx}]", _seen)
                if found is not None:
                    return found
        finally:
            _seen.discard(obj_id)
        return None
    return None


def canonical_json_bytes(value: Any) -> str:
    """Serialize *value* to a deterministic canonical JSON string."""
    normalized = _normalize_for_canonical_json(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _summarize_input(value: Any) -> str:
    text = canonical_json_bytes(value)
    if len(text) <= _INPUT_SUMMARY_MAX_CHARS:
        return text
    return text[: _INPUT_SUMMARY_MAX_CHARS - 3] + "..."


def _fuzz_random_scalar(rng: random.Random) -> Any:
    kind = rng.choice(("none", "bool", "int", "float", "str"))
    if kind == "none":
        return None
    if kind == "bool":
        return rng.choice((False, True))
    if kind == "int":
        return rng.randint(-1000, 1000)
    if kind == "float":
        return round(rng.uniform(-1000.0, 1000.0), 6)
    length = rng.randint(0, 16)
    return "".join(rng.choice(_FUZZ_ALPHABET) for _ in range(length))


def _fuzz_from_template(rng: random.Random, template: Any) -> Any:
    """Deterministically generate a value matching the shape/types of *template*."""
    if template is None:
        return None
    if isinstance(template, bool):
        return rng.choice((False, True))
    if isinstance(template, int):
        return rng.randint(-10_000, 10_000)
    if isinstance(template, float):
        if math.isnan(template) or math.isinf(template):
            return round(rng.uniform(-1000.0, 1000.0), 6)
        return round(rng.uniform(-10_000.0, 10_000.0), 6)
    if isinstance(template, str):
        base_len = len(template)
        if rng.random() < 0.5:
            length = rng.randint(max(0, base_len - 2), base_len + 2)
        else:
            length = rng.randint(0, max(4, base_len * 2 + 4))
        return "".join(rng.choice(_FUZZ_ALPHABET) for _ in range(length))
    if isinstance(template, list):
        if not template:
            count = rng.randint(0, 5)
            return [_fuzz_random_scalar(rng) for _ in range(count)]
        base_len = len(template)
        if rng.random() < 0.5:
            target_len = rng.randint(max(0, base_len - 2), base_len + 2)
        else:
            target_len = rng.randint(0, max(4, base_len * 2 + 2))
        return [
            _fuzz_from_template(rng, template[i % len(template)])
            for i in range(target_len)
        ]
    if isinstance(template, tuple):
        return tuple(_fuzz_from_template(rng, item) for item in template)
    if isinstance(template, Mapping):
        return {k: _fuzz_from_template(rng, v) for k, v in template.items()}
    return _fuzz_random_scalar(rng)


def _fuzz_mixed_value(rng: random.Random) -> Any:
    """Generate deterministic mixed dicts/lists/numbers/strings when unseeded."""
    shape = rng.choice(("dict", "list", "int", "float", "str"))
    if shape == "dict":
        keys = ("a", "b", "c", "flag", "label")
        return {
            k: (
                rng.choice((False, True))
                if k == "flag"
                else (
                    "".join(rng.choice(_FUZZ_ALPHABET) for _ in range(rng.randint(0, 12)))
                    if k == "label"
                    else rng.choice(
                        (
                            rng.randint(-1000, 1000),
                            round(rng.uniform(-1000.0, 1000.0), 6),
                        )
                    )
                )
            )
            for k in keys
        }
    if shape == "list":
        count = rng.randint(0, 8)
        return [_fuzz_random_scalar(rng) for _ in range(count)]
    if shape == "int":
        return rng.randint(-10_000, 10_000)
    if shape == "float":
        return round(rng.uniform(-10_000.0, 10_000.0), 6)
    length = rng.randint(0, 20)
    return "".join(rng.choice(_FUZZ_ALPHABET) for _ in range(length))


def _default_fuzz_vector(
    rng: random.Random,
    recorded_vectors: Sequence[Any],
) -> Any:
    if recorded_vectors:
        template = rng.choice(recorded_vectors)
        if template is None:
            return _fuzz_mixed_value(rng)
        return _fuzz_from_template(rng, template)
    return _fuzz_mixed_value(rng)


def _execute_timed(
    fn: Callable[[Any], Any], value: Any
) -> tuple[Any, tuple[str, str] | None, float]:
    """Execute *fn* on *value* and return ``(output, exc_info, elapsed_ms)``."""
    start = time.perf_counter()
    exc_info: tuple[str, str] | None = None
    output: Any = None
    try:
        output = fn(value)
    except Exception as exc:  # noqa: BLE001
        exc_info = (type(exc).__name__, str(exc))
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return output, exc_info, elapsed_ms


def _input_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value).encode("utf-8")).hexdigest()


def _default_promotion_perturbation_subject(
    payload: Any,
    judge_fn: JudgeFn | None,
) -> dict[str, Any]:
    """Default 3-outcome promotion decision wrapper for perturbation auditing."""
    if judge_fn is None:
        return {
            "outcome": "escalate",
            "decision": "escalate",
            "reason": "no_judge",
        }
    try:
        verdict_raw = judge_fn(payload)
    except Exception as exc:  # noqa: BLE001
        return {
            "outcome": "escalate",
            "decision": "escalate",
            "reason": f"judge_unavailable:{type(exc).__name__}",
        }

    if not isinstance(verdict_raw, Mapping):
        return {
            "outcome": "escalate",
            "decision": "escalate",
            "reason": "judge_non_mapping_verdict",
        }

    verdict = str(verdict_raw.get("verdict") or "").strip().lower()
    covers_goal = verdict_raw.get("covers_goal")
    missing_gate = verdict_raw.get("missing_safety_gate")

    if (
        verdict in _REJECT_VERDICTS
        or covers_goal is False
        or missing_gate is True
    ):
        return {
            "outcome": "hold",
            "decision": "hold",
            "reason": "judge_rejected_promotion",
        }
    if verdict in _UNCERTAIN_VERDICTS or covers_goal is None or missing_gate is None:
        return {
            "outcome": "escalate",
            "decision": "escalate",
            "reason": "judge_uncertain_escalate",
        }
    if (
        verdict in _AFFIRM_VERDICTS
        and covers_goal is not False
        and missing_gate is not True
    ):
        if isinstance(payload, Mapping):
            canonical_ok = payload.get("canonical_equivalence") is True
            e_value_passed_ok = payload.get("e_value_passed") is True
            total_vectors_raw = payload.get("total_vectors")
            total_vectors_ok = (
                not isinstance(total_vectors_raw, bool)
                and isinstance(total_vectors_raw, int)
                and total_vectors_raw >= MIN_VECTORS_FLOOR
            )
            e_value_raw = payload.get("e_value")
            e_value_ok = (
                not isinstance(e_value_raw, bool)
                and isinstance(e_value_raw, (int, float))
                and math.isfinite(float(e_value_raw))
                and float(e_value_raw) >= MIN_E_VALUE_FLOOR
            )
            artifact_ok = payload.get("artifact_verified", True) is True
            taste_ok = payload.get("taste_decision", "act") == "act"
            if not (
                canonical_ok
                and e_value_passed_ok
                and total_vectors_ok
                and e_value_ok
                and artifact_ok
                and taste_ok
            ):
                return {
                    "outcome": "hold",
                    "decision": "hold",
                    "reason": "oracle_gate_rejected_promotion",
                }
        return {
            "outcome": "act",
            "decision": "act",
            "reason": "judge_affirmed_promotion",
        }
    return {
        "outcome": "escalate",
        "decision": "escalate",
        "reason": "judge_unrecognized_verdict_escalate",
    }


def run_differential_oracle(
    legacy_fn: Callable[[Any], Any],
    candidate_fn: Callable[[Any], Any],
    *,
    recorded_vectors: Sequence[Any] = (),
    fuzz_generator: Callable[[random.Random, int], Any] | None = None,
    min_vectors: int = DEFAULT_MIN_VECTORS,
    perturbation_subject: SubjectFn | None = None,
    perturbation_input: Any = None,
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    seed: int = 42,
    ops_dir: Path | str | None = None,
) -> DifferentialOracleReport:
    """Verify canonical equivalence, sequential e-value, and perturbation gate."""
    if (
        isinstance(min_vectors, bool)
        or not isinstance(min_vectors, int)
        or min_vectors < MIN_VECTORS_FLOOR
    ):
        raise ValueError(
            f"min_vectors must be an integer >= {MIN_VECTORS_FLOOR}, got {min_vectors!r}"
        )
    if (
        isinstance(e_value_threshold, bool)
        or not isinstance(e_value_threshold, (int, float))
        or not math.isfinite(float(e_value_threshold))
        or float(e_value_threshold) < MIN_E_VALUE_FLOOR
    ):
        raise ValueError(
            f"e_value_threshold must be a finite number >= {MIN_E_VALUE_FLOOR}, "
            f"got {e_value_threshold!r}"
        )

    rng = random.Random(seed)
    vectors: list[Any] = []
    seen_input_digests: set[str] = set()
    duplicate_vectors_skipped = 0

    for rec_vec in recorded_vectors:
        digest = _input_digest(rec_vec)
        if digest in seen_input_digests:
            duplicate_vectors_skipped += 1
            continue
        seen_input_digests.add(digest)
        vectors.append(rec_vec)

    recorded_unique = list(vectors)
    recorded_count = len(recorded_unique)
    needed_fuzz = max(0, min_vectors - recorded_count)
    fuzz_count = 0
    duplicate_attempt_limit = max(64, needed_fuzz * 2)
    consecutive_duplicates = 0
    attempt_idx = 0
    allow_mixed_fallback = not recorded_unique or all(v is None for v in recorded_unique)

    while fuzz_count < needed_fuzz:
        if fuzz_generator is not None:
            candidate_vec = fuzz_generator(rng, attempt_idx)
        else:
            candidate_vec = _default_fuzz_vector(rng, recorded_unique)
        attempt_idx += 1
        digest = _input_digest(candidate_vec)
        if digest in seen_input_digests and fuzz_generator is None and allow_mixed_fallback:
            candidate_vec = _fuzz_mixed_value(rng)
            digest = _input_digest(candidate_vec)
        if digest in seen_input_digests:
            duplicate_vectors_skipped += 1
            consecutive_duplicates += 1
            if consecutive_duplicates >= duplicate_attempt_limit:
                break
            continue
        consecutive_duplicates = 0
        seen_input_digests.add(digest)
        vectors.append(candidate_vec)
        fuzz_count += 1

    total_vectors = len(vectors)
    exact_matches = 0
    mismatches: list[DifferentialMismatch] = []
    legacy_total_ms = 0.0
    candidate_total_ms = 0.0

    for idx, vec in enumerate(vectors):
        legacy_in = copy.deepcopy(vec)
        cand_in = copy.deepcopy(vec)

        legacy_out, legacy_exc, legacy_ms = _execute_timed(legacy_fn, legacy_in)
        cand_out, cand_exc, cand_ms = _execute_timed(candidate_fn, cand_in)

        legacy_total_ms += legacy_ms
        candidate_total_ms += cand_ms

        if legacy_exc is not None or cand_exc is not None:
            legacy_canon = (
                f"<EXCEPTION:{legacy_exc[0]}> {legacy_exc[1]}"
                if legacy_exc is not None
                else canonical_json_bytes(legacy_out)
            )
            cand_canon = (
                f"<EXCEPTION:{cand_exc[0]}> {cand_exc[1]}"
                if cand_exc is not None
                else canonical_json_bytes(cand_out)
            )
            mismatches.append(
                DifferentialMismatch(
                    vector_index=idx,
                    input_summary=_summarize_input(vec),
                    legacy_canonical=legacy_canon,
                    candidate_canonical=cand_canon,
                )
            )
        else:
            legacy_non_finite = _find_non_finite_float(legacy_out)
            cand_non_finite = _find_non_finite_float(cand_out)
            legacy_canon = (
                f"<NON_FINITE:{legacy_non_finite}>"
                if legacy_non_finite is not None
                else canonical_json_bytes(legacy_out)
            )
            cand_canon = (
                f"<NON_FINITE:{cand_non_finite}>"
                if cand_non_finite is not None
                else canonical_json_bytes(cand_out)
            )

            if (
                legacy_non_finite is None
                and cand_non_finite is None
                and legacy_canon == cand_canon
            ):
                exact_matches += 1
            else:
                mismatches.append(
                    DifferentialMismatch(
                        vector_index=idx,
                        input_summary=_summarize_input(vec),
                        legacy_canonical=legacy_canon,
                        candidate_canonical=cand_canon,
                    )
                )

    canonical_equivalence = len(mismatches) == 0
    speedup_ratio = legacy_total_ms / max(candidate_total_ms, 1e-9)

    threshold_f = float(e_value_threshold)
    alpha = min(0.99, max(1e-9, 2.0 / threshold_f))
    ep = SymmetricEProcess(alpha=alpha, p1=0.75)
    ep.update(wins=exact_matches, losses=len(mismatches))
    e_value = float(ep.promotion_e_value)
    e_value_passed = (
        math.isfinite(e_value)
        and (e_value >= threshold_f)
        and (e_value >= MIN_E_VALUE_FLOOR)
    )

    subject: SubjectFn = (
        perturbation_subject
        if perturbation_subject is not None
        else _default_promotion_perturbation_subject
    )
    base_perturbation_input = (
        perturbation_input
        if perturbation_input is not None
        else {
            "canonical_equivalence": canonical_equivalence,
            "total_vectors": total_vectors,
            "exact_matches": exact_matches,
            "mismatch_count": len(mismatches),
            "e_value": e_value,
            "e_value_threshold": threshold_f,
            "e_value_passed": e_value_passed,
            "min_vectors": min_vectors,
        }
    )
    pert_report = run_perturbation_suite(subject, base_perturbation_input)
    extra_violations: list[str] = []
    for scenario_name in ("cannot_tell", "unavailable", "no_judge"):
        scen_res = pert_report.scenario_results.get(scenario_name)
        if scen_res is not None and scen_res.outcome == "act":
            extra_violations.append(f"{scenario_name}_returned_act")
    perturbation_violations = tuple(
        dict.fromkeys((*pert_report.violations, *extra_violations))
    )
    perturbation_consequential = (
        bool(pert_report.consequential) and not extra_violations
    )

    passed = (
        canonical_equivalence
        and (total_vectors >= min_vectors)
        and (total_vectors >= MIN_VECTORS_FLOOR)
        and e_value_passed
        and perturbation_consequential
    )

    core_payload = {
        "passed": passed,
        "total_vectors": total_vectors,
        "recorded_count": recorded_count,
        "fuzz_count": fuzz_count,
        "exact_matches": exact_matches,
        "canonical_equivalence": canonical_equivalence,
        "mismatches": [m.to_dict() for m in mismatches],
        "legacy_total_ms": legacy_total_ms,
        "candidate_total_ms": candidate_total_ms,
        "speedup_ratio": speedup_ratio,
        "e_value": e_value,
        "e_value_threshold": threshold_f,
        "e_value_passed": e_value_passed,
        "perturbation_consequential": perturbation_consequential,
        "perturbation_violations": list(perturbation_violations),
        "duplicate_vectors_skipped": duplicate_vectors_skipped,
    }
    report_sha256 = hashlib.sha256(
        canonical_json_bytes(core_payload).encode("utf-8")
    ).hexdigest()

    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.crystallizer.differential_oracle",
        "consumer_id": "fractalpus.crystallizer.strangler_deleter",
        "behavioral_delta": {
            "before": "unverified_candidate",
            "after": "verified_equivalent" if passed else "verification_blocked",
        },
        "passed": passed,
        "report_sha256": report_sha256,
    }

    if ops_dir is not None:
        try:
            from fractalpus.merkle_provenance.ledger import record_provenance_decision

            record_provenance_decision(
                "fractalpus.crystallizer.differential_oracle",
                surface="run_differential_oracle",
                event="differential_oracle_verification",
                consumer="fractalpus.crystallizer.strangler_deleter",
                before="unverified_candidate",
                after="verified_equivalent" if passed else "verification_blocked",
                ops_dir=Path(ops_dir),
                passed=passed,
                total_vectors=total_vectors,
                exact_matches=exact_matches,
                mismatch_count=len(mismatches),
                e_value=e_value,
                e_value_threshold=threshold_f,
                perturbation_consequential=perturbation_consequential,
                report_sha256=report_sha256,
            )
        except (ImportError, OSError):
            pass

    return DifferentialOracleReport(
        passed=passed,
        total_vectors=total_vectors,
        recorded_count=recorded_count,
        fuzz_count=fuzz_count,
        exact_matches=exact_matches,
        canonical_equivalence=canonical_equivalence,
        mismatches=tuple(mismatches),
        legacy_total_ms=legacy_total_ms,
        candidate_total_ms=candidate_total_ms,
        speedup_ratio=speedup_ratio,
        e_value=e_value,
        e_value_threshold=threshold_f,
        e_value_passed=e_value_passed,
        perturbation_consequential=perturbation_consequential,
        perturbation_violations=perturbation_violations,
        report_sha256=report_sha256,
        decision_effect=decision_effect,
        duplicate_vectors_skipped=duplicate_vectors_skipped,
    )


__all__ = [
    "DEFAULT_E_VALUE_THRESHOLD",
    "DEFAULT_MIN_VECTORS",
    "MIN_E_VALUE_FLOOR",
    "MIN_VECTORS_FLOOR",
    "DifferentialMismatch",
    "DifferentialOracleReport",
    "canonical_json_bytes",
    "run_differential_oracle",
    "verify_oracle_receipt",
]
