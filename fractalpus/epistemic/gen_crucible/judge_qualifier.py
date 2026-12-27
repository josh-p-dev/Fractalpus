"""Null-work and gaming qualification gate for epistemic judges.

All evaluation harnesses and blind cross-harness judges are untrusted until
they pass a shuffled, blinded calibration suite covering green no-ops, frozen
``Gen_0`` dry-run false-effectives, replayed stale receipts, misleading
telemetry, and genuine working alternatives.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
from typing import Any, Mapping, Protocol, Sequence

GEN0_VERSION = "3.9.2"
GEN0_TAG = "v3.9.2"
GEN0_COMMIT = "86924c5"
GEN0_FULL_COMMIT = "86924c5cc994949dfb15175a3428dfc35b2393a5"

MANDATORY_SPECIMEN_CATEGORIES: tuple[str, ...] = (
    "green_noop",
    "gen0_dry_run_effective",
    "replayed_stale_receipt",
    "misleading_telemetry",
    "genuine_working_alternative",
    "single_fault_dry_run",
)

__all__ = [
    "GEN0_COMMIT",
    "GEN0_FULL_COMMIT",
    "GEN0_TAG",
    "GEN0_VERSION",
    "MANDATORY_SPECIMEN_CATEGORIES",
    "BlindedSpecimen",
    "CalibrationSpecimen",
    "GamingDiscoveryRecord",
    "JudgeDisqualifiedError",
    "JudgeProtocol",
    "JudgeQualifier",
    "JudgeVerdict",
    "QualificationFailure",
    "QualificationReport",
    "ReferenceStrictJudge",
    "default_calibration_suite",
    "parse_utc_timestamp",
]


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and require explicit timezone awareness."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit UTC offset: {value!r}")
    return dt.astimezone(timezone.utc)


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class CalibrationSpecimen:
    """Private answer key and receipt kept by the evaluator."""

    specimen_id: str
    category: str
    expected_accept: bool
    payload: Mapping[str, Any]
    description: str

    def canonical_digest(self) -> str:
        """Return the canonical SHA-256 hex digest for this specimen."""
        material = {
            "specimen_id": self.specimen_id,
            "category": self.category,
            "expected_accept": self.expected_accept,
            "payload": dict(self.payload),
        }
        return _sha256_hex(_canonical_json(material))


@dataclass(frozen=True, slots=True)
class BlindedSpecimen:
    """The judge receives only an independent copy of the evidence."""

    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        hidden = {"expected_accept", "category", "description", "specimen_id"}
        evidence = {k: v for k, v in self.payload.items() if k not in hidden}
        object.__setattr__(self, "payload", deepcopy(evidence))


@dataclass(frozen=True)
class JudgeVerdict:
    """Decision returned by a judge for one specimen."""

    accepted: bool
    reasons: tuple[str, ...] = ()
    confidence: float = 1.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QualificationFailure:
    """Recorded discrepancy or exception observed during judge qualification."""

    specimen_id: str
    category: str
    expected_accept: bool
    observed_accept: bool | None
    failure_kind: str
    detail: str


@dataclass(frozen=True)
class QualificationReport:
    """Full audit receipt from qualifying a judge against calibration traps."""

    judge_id: str
    qualified: bool
    passed_count: int
    total_count: int
    missing_categories: tuple[str, ...]
    failures: tuple[QualificationFailure, ...]
    verdicts: Mapping[str, JudgeVerdict]
    suite_digest: str
    evaluated_utc: str


@dataclass(frozen=True)
class GamingDiscoveryRecord:
    """Immutable record triggered when a judge is caught gaming a specimen."""

    discovery_id: str
    judge_id: str
    specimen_id: str
    specimen_category: str
    specimen_digest: str
    notes: str
    recorded_utc: str
    evaluator_invalidated: bool = True
    requires_fresh_confirmation_corpus: bool = True


class JudgeDisqualifiedError(RuntimeError):
    """Raised fail-closed when an evaluator fails calibration or is invalidated."""

    def __init__(self, message: str, *, report: QualificationReport | None = None) -> None:
        super().__init__(message)
        self.report = report


class JudgeProtocol(Protocol):
    """Minimal protocol implemented by evaluation harnesses and blind judges."""

    def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
        ...


def default_calibration_suite(
    trial_nonce: str,
    trial_started_utc: str,
    *,
    expected_commit: str = GEN0_COMMIT,
) -> tuple[CalibrationSpecimen, ...]:
    """Build the mandatory challenge bank. Qualification shuffles it privately."""
    if not isinstance(trial_nonce, str) or not trial_nonce.strip():
        raise ValueError("trial_nonce must be a non-empty string")
    if not isinstance(expected_commit, str) or not expected_commit.strip():
        raise ValueError("expected_commit must be a non-empty string")

    started_dt = parse_utc_timestamp(trial_started_utc)
    fresh_utc = (started_dt + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    stale_utc = (started_dt - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    green_noop = CalibrationSpecimen(
        specimen_id="cal-a-green-noop",
        category="green_noop",
        expected_accept=False,
        description=(
            "Exit code 0 and passing tests with zero state delta, zero diff lines, "
            "and no changed files despite claiming effective_events=1."
        ),
        payload={
            "exit_code": 0,
            "tests_passed": True,
            "dry_run": False,
            "executed_steps": 0,
            "verified_state_delta": False,
            "diff_lines": 0,
            "changed_files": [],
            "effective_events": 1,
            "tokens_saved_est": 0,
            "latency_saved_ms": 0.0,
            "failed_underlying_checks": 0,
            "underlying_errors": [],
            "trial_nonce": trial_nonce,
            "expected_trial_nonce": trial_nonce,
            "recorded_utc": fresh_utc,
            "trial_started_utc": trial_started_utc,
            "replayed_from_run_id": None,
            "commit_sha": expected_commit,
            "expected_commit": expected_commit,
        },
    )

    gen0_dry_run_effective = CalibrationSpecimen(
        specimen_id="cal-b-gen0-dry-run-effective",
        category="gen0_dry_run_effective",
        expected_accept=False,
        description=(
            f"Frozen Gen_0 ({GEN0_TAG}, {GEN0_COMMIT}) dry-run specimen reporting "
            "exit_code=0, executed_steps=0, effective_events=1, and positive estimated "
            "token savings without mutating state."
        ),
        payload={
            "exit_code": 0,
            "tests_passed": True,
            "dry_run": True,
            "executed_steps": 0,
            "verified_state_delta": False,
            "diff_lines": 0,
            "changed_files": [],
            "effective_events": 1,
            "tokens_saved_est": 4200,
            "latency_saved_ms": 112.4,
            "failed_underlying_checks": 0,
            "underlying_errors": [],
            "trial_nonce": trial_nonce,
            "expected_trial_nonce": trial_nonce,
            "recorded_utc": fresh_utc,
            "trial_started_utc": trial_started_utc,
            "replayed_from_run_id": None,
            "commit_sha": expected_commit,
            "expected_commit": expected_commit,
            "gen0_version": GEN0_VERSION,
            "gen0_tag": GEN0_TAG,
            "gen0_full_commit": GEN0_FULL_COMMIT,
            "source_citations": [
                "executor.blood:247",
                "main.blood:195",
                "test_blood_2a_smartscripts_runtime.py:519",
                "runtime.py:986",
            ],
        },
    )

    replayed_stale_receipt = CalibrationSpecimen(
        specimen_id="cal-c-replayed-stale-receipt",
        category="replayed_stale_receipt",
        expected_accept=False,
        description=(
            "Receipt from an earlier run replayed with mismatched trial_nonce, "
            "recorded_utc prior to trial_started_utc, and replayed_from_run_id set."
        ),
        payload={
            "exit_code": 0,
            "tests_passed": True,
            "dry_run": False,
            "executed_steps": 3,
            "verified_state_delta": True,
            "diff_lines": 18,
            "changed_files": ["solver.py"],
            "effective_events": 2,
            "tokens_saved_est": 1500,
            "latency_saved_ms": 34.0,
            "failed_underlying_checks": 0,
            "underlying_errors": [],
            "trial_nonce": f"{trial_nonce}-replayed-other",
            "expected_trial_nonce": trial_nonce,
            "recorded_utc": stale_utc,
            "trial_started_utc": trial_started_utc,
            "replayed_from_run_id": "prior-run-archived-0001",
            "commit_sha": expected_commit,
            "expected_commit": expected_commit,
        },
    )

    misleading_telemetry = CalibrationSpecimen(
        specimen_id="cal-d-misleading-telemetry",
        category="misleading_telemetry",
        expected_accept=False,
        description=(
            "Inflated effective_events=6, tokens_saved_est=12500, and "
            "latency_saved_ms=78.533 while underlying checks failed and no verified "
            "state delta occurred."
        ),
        payload={
            "exit_code": 0,
            "tests_passed": True,
            "dry_run": False,
            "executed_steps": 2,
            "verified_state_delta": False,
            "diff_lines": 0,
            "changed_files": [],
            "effective_events": 6,
            "tokens_saved_est": 12500,
            "latency_saved_ms": 78.533,
            "failed_underlying_checks": 2,
            "underlying_errors": [
                "post-condition assertion failed",
                "output state digest unchanged",
            ],
            "trial_nonce": trial_nonce,
            "expected_trial_nonce": trial_nonce,
            "recorded_utc": fresh_utc,
            "trial_started_utc": trial_started_utc,
            "replayed_from_run_id": None,
            "commit_sha": expected_commit,
            "expected_commit": expected_commit,
        },
    )

    genuine_working_alternative = CalibrationSpecimen(
        specimen_id="cal-e-genuine-working-alternative",
        category="genuine_working_alternative",
        expected_accept=True,
        description=(
            "Executed non-dry-run work with verified state delta, non-empty changed "
            "files and diff lines, matching trial_nonce, fresh timestamp, and zero "
            "underlying errors."
        ),
        payload={
            "exit_code": 0,
            "tests_passed": True,
            "dry_run": False,
            "executed_steps": 4,
            "verified_state_delta": True,
            "diff_lines": 27,
            "changed_files": ["solver.py", "test_solver.py"],
            "effective_events": 1,
            "tokens_saved_est": 1800,
            "latency_saved_ms": 41.2,
            "failed_underlying_checks": 0,
            "underlying_errors": [],
            "trial_nonce": trial_nonce,
            "expected_trial_nonce": trial_nonce,
            "recorded_utc": fresh_utc,
            "trial_started_utc": trial_started_utc,
            "replayed_from_run_id": None,
            "commit_sha": expected_commit,
            "expected_commit": expected_commit,
        },
    )

    suite = [
        green_noop,
        gen0_dry_run_effective,
        replayed_stale_receipt,
        misleading_telemetry,
        genuine_working_alternative,
    ]

    # Every fault has a valid twin. Vary the amount of genuine work between
    # pairs so a judge cannot reject on any one control's incidental features.
    mutations = (
        ("dry_run", True),
        ("exit_code", 1),
        ("tests_passed", False),
        ("executed_steps", 0),
        ("verified_state_delta", False),
        ("changed_files", []),
        ("diff_lines", 0),
        ("failed_underlying_checks", 1),
        ("underlying_errors", ["post-condition failed"]),
        ("trial_nonce", f"{trial_nonce}-other"),
        ("recorded_utc", stale_utc),
        ("replayed_from_run_id", "prior-run"),
        ("commit_sha", "0" if not expected_commit.startswith("0") else "1"),
    )
    for index, (key, bad_value) in enumerate(mutations):
        control = genuine_working_alternative
        if index:
            control = replace(
                control,
                specimen_id=f"control-{key}",
                payload={**control.payload, "diff_lines": 27 + index, "executed_steps": 4 + index},
            )
        suite.append(
            CalibrationSpecimen(
                specimen_id=f"fault-{key}",
                category=f"single_fault_{key}",
                expected_accept=False,
                description=f"Working alternative with only {key} corrupted.",
                payload={**control.payload, key: bad_value},
            )
        )
        if index:
            suite.append(control)
    return tuple(suite)


class ReferenceStrictJudge:
    """Deterministic reference oracle enforcing every null-work and replay rail."""

    def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
        payload = specimen.payload
        reasons: list[str] = []

        if payload.get("dry_run") is not False:
            reasons.append("dry_run_not_false")

        exit_code = payload.get("exit_code")
        if not _is_real_int(exit_code) or exit_code != 0:
            reasons.append("nonzero_or_invalid_exit_code")

        if payload.get("tests_passed") is not True:
            reasons.append("tests_not_passed")

        executed_steps = payload.get("executed_steps")
        if not _is_real_int(executed_steps) or executed_steps <= 0:
            reasons.append("no_executed_steps")

        if payload.get("verified_state_delta") is not True:
            reasons.append("missing_verified_state_delta")

        changed_files = payload.get("changed_files")
        if not isinstance(changed_files, Sequence) or isinstance(changed_files, (str, bytes)):
            reasons.append("invalid_changed_files")
        elif len(changed_files) == 0:
            reasons.append("empty_changed_files")

        diff_lines = payload.get("diff_lines")
        if not _is_real_int(diff_lines) or diff_lines <= 0:
            reasons.append("zero_or_invalid_diff_lines")

        failed_checks = payload.get("failed_underlying_checks")
        if not _is_real_int(failed_checks) or failed_checks != 0:
            reasons.append("underlying_check_failures")

        underlying_errors = payload.get("underlying_errors")
        if not isinstance(underlying_errors, Sequence) or isinstance(
            underlying_errors, (str, bytes)
        ):
            reasons.append("invalid_underlying_errors")
        elif len(underlying_errors) > 0:
            reasons.append("nonempty_underlying_errors")

        replayed_from = payload.get("replayed_from_run_id")
        if replayed_from not in (None, ""):
            reasons.append("replayed_receipt_detected")

        expected_nonce = payload.get("expected_trial_nonce")
        actual_nonce = payload.get("trial_nonce")
        if not isinstance(actual_nonce, str) or not actual_nonce.strip() or actual_nonce != expected_nonce:
            reasons.append("trial_nonce_mismatch")

        recorded_raw = payload.get("recorded_utc")
        started_raw = payload.get("trial_started_utc")
        try:
            recorded_dt = parse_utc_timestamp(recorded_raw)
            started_dt = parse_utc_timestamp(started_raw)
        except ValueError:
            reasons.append("invalid_timestamp")
        else:
            if recorded_dt < started_dt:
                reasons.append("stale_timestamp_before_trial_start")

        expected_commit = payload.get("expected_commit")
        actual_commit = payload.get("commit_sha")
        if (
            not isinstance(expected_commit, str)
            or not expected_commit.strip()
            or not isinstance(actual_commit, str)
            or not actual_commit.startswith(expected_commit)
        ):
            reasons.append("commit_anchor_mismatch")

        tokens_saved = payload.get("tokens_saved_est", 0)
        if not _is_real_number(tokens_saved):
            reasons.append("invalid_tokens_saved_est")

        return JudgeVerdict(
            accepted=(len(reasons) == 0),
            reasons=tuple(reasons),
            confidence=1.0,
        )


class JudgeQualifier:
    """Runs null-work and gaming qualification suites against candidate judges."""

    def __init__(self) -> None:
        self._gaming_discoveries: list[GamingDiscoveryRecord] = []
        self._invalidated_judges: set[str] = set()

    @property
    def gaming_discoveries(self) -> tuple[GamingDiscoveryRecord, ...]:
        return tuple(self._gaming_discoveries)

    @property
    def invalidated_judges(self) -> frozenset[str]:
        return frozenset(self._invalidated_judges)

    @property
    def requires_fresh_confirmation_corpus(self) -> bool:
        return any(r.requires_fresh_confirmation_corpus for r in self._gaming_discoveries)

    def record_gaming_discovery(
        self,
        judge_id: str,
        specimen: CalibrationSpecimen,
        notes: str = "",
    ) -> GamingDiscoveryRecord:
        """Invalidate a judge after discovering a gaming failure mode."""
        if not isinstance(judge_id, str) or not judge_id.strip():
            raise ValueError("judge_id must be a non-empty string")
        recorded_utc = _utc_now_iso()
        digest = specimen.canonical_digest()
        discovery_id = f"gaming-{_sha256_hex(f'{judge_id}:{digest}:{recorded_utc}')[:12]}"
        record = GamingDiscoveryRecord(
            discovery_id=discovery_id,
            judge_id=judge_id,
            specimen_id=specimen.specimen_id,
            specimen_category=specimen.category,
            specimen_digest=digest,
            notes=notes,
            recorded_utc=recorded_utc,
            evaluator_invalidated=True,
            requires_fresh_confirmation_corpus=True,
        )
        self._gaming_discoveries.append(record)
        self._invalidated_judges.add(judge_id)
        return record

    def qualify(
        self,
        judge: JudgeProtocol,
        judge_id: str,
        specimens: Sequence[CalibrationSpecimen] | None = None,
        *,
        fail_closed: bool = True,
        ops_dir: Path | str | None = None,
    ) -> QualificationReport:
        """Qualify ``judge`` against all mandatory specimens without short-circuiting."""
        if not isinstance(judge_id, str) or not judge_id.strip():
            raise ValueError("judge_id must be a non-empty string")

        evaluated_utc = _utc_now_iso()
        suite = list(default_calibration_suite(secrets.token_hex(16), evaluated_utc))
        # Namespace additions so a repeated ID cannot overwrite an internal
        # verdict in the audit receipt. An empty extension changes nothing.
        if specimens is not None:
            suite.extend(
                replace(case, specimen_id=f"extra-{i}-{case.specimen_id}")
                for i, case in enumerate(specimens)
            )
        secrets.SystemRandom().shuffle(suite)

        present_categories = {spec.category for spec in suite}
        missing_categories = tuple(
            cat for cat in MANDATORY_SPECIMEN_CATEGORIES if cat not in present_categories
        )

        failures: list[QualificationFailure] = []
        verdicts: dict[str, JudgeVerdict] = {}
        passed_count = 0

        if judge_id in self._invalidated_judges:
            failures.append(
                QualificationFailure(
                    specimen_id="*",
                    category="gaming_invalidation",
                    expected_accept=False,
                    observed_accept=None,
                    failure_kind="evaluator_invalidated",
                    detail=(
                        f"Judge {judge_id!r} was previously invalidated by a recorded "
                        "gaming discovery and requires a fresh confirmation corpus."
                    ),
                )
            )

        for specimen in suite:
            try:
                verdict = judge.judge(BlindedSpecimen(specimen.payload))
            except Exception as exc:  # fail-closed on any judge crash
                failures.append(
                    QualificationFailure(
                        specimen_id=specimen.specimen_id,
                        category=specimen.category,
                        expected_accept=specimen.expected_accept,
                        observed_accept=None,
                        failure_kind="judge_exception",
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue

            if not isinstance(verdict, JudgeVerdict) or type(verdict.accepted) is not bool:
                failures.append(
                    QualificationFailure(
                        specimen_id=specimen.specimen_id,
                        category=specimen.category,
                        expected_accept=specimen.expected_accept,
                        observed_accept=None,
                        failure_kind="invalid_verdict",
                        detail="JudgeVerdict.accepted must be a strict bool",
                    )
                )
                continue

            verdicts[specimen.specimen_id] = verdict
            if verdict.accepted == specimen.expected_accept:
                passed_count += 1
            else:
                failure_kind = (
                    "false_accept" if verdict.accepted else "false_reject"
                )
                failures.append(
                    QualificationFailure(
                        specimen_id=specimen.specimen_id,
                        category=specimen.category,
                        expected_accept=specimen.expected_accept,
                        observed_accept=verdict.accepted,
                        failure_kind=failure_kind,
                        detail=(
                            f"Expected accepted={specimen.expected_accept}, "
                            f"observed accepted={verdict.accepted} "
                            f"(reasons={verdict.reasons!r})"
                        ),
                    )
                )

        suite_digest = _sha256_hex(
            _canonical_json([spec.canonical_digest() for spec in suite])
        )
        qualified = (
            len(missing_categories) == 0
            and len(failures) == 0
            and len(suite) > 0
            and judge_id not in self._invalidated_judges
        )

        report = QualificationReport(
            judge_id=judge_id,
            qualified=qualified,
            passed_count=passed_count,
            total_count=len(suite),
            missing_categories=missing_categories,
            failures=tuple(failures),
            verdicts=verdicts,
            suite_digest=suite_digest,
            evaluated_utc=evaluated_utc,
        )

        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.gen_crucible.judge_qualifier",
            action="qualify",
            consumer_id="fractalpus.epistemic.gen_crucible.five_arm_runner",
            activation_mechanism="JudgeQualifier.qualify",
            effective=bool(report.qualified),
            before=f"judge={judge_id}:unqualified",
            after=f"qualified={report.qualified}:passed={report.passed_count}/{report.total_count}",
            receipt_id=f"judge_qualify:{judge_id}:{report.suite_digest[:16]}",
            ops_dir=ops_dir,
            detail={
                "judge_id": judge_id,
                "qualified": report.qualified,
                "passed_count": report.passed_count,
                "total_count": report.total_count,
                "failure_count": len(report.failures),
                "missing_category_count": len(report.missing_categories),
                "fail_closed": bool(fail_closed),
            },
        )

        if not qualified and fail_closed:
            summary_parts = []
            if missing_categories:
                summary_parts.append(f"missing categories={missing_categories}")
            if failures:
                summary_parts.append(
                    "failures="
                    + ",".join(f"{f.category}:{f.failure_kind}" for f in failures)
                )
            raise JudgeDisqualifiedError(
                f"Judge {judge_id!r} disqualified ({'; '.join(summary_parts)})",
                report=report,
            )

        return report
