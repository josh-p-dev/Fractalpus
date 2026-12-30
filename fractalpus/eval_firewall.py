"""Immutable out-of-process evaluator firewall, freeze-before-candidate contracts,
and anytime-valid statistical gates for Fractalpus RSI (Epic F-1 / #347).

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import ast
import base64
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Sequence

from fractalpus.eval.blind_witness_grader import (
    BlindWitnessVerdict,
    ExpectationGround,
    ObservedArtifactEvidence,
    grade_blind_witness,
    ground_expectations,
    strip_builder_self_praise,
)
from fractalpus.eval.consequential_perturbation import (
    DEFAULT_PERTURBATION_SCENARIOS,
    PerturbationReport,
    build_flattening_realm_pack,
    evaluate_flattening_realm,
    run_perturbation_suite,
    score_intervention_outcome,
    should_trigger_intelligence,
)
from fractalpus.eval.faculty_formation import (
    DefectEpisode,
    FacultyCalibrationReceipt,
    NoulSpec,
    SevenNoulFaculty,
    calibrate_faculty,
    cluster_defect_families,
    evaluate_faculty_subject,
    form_seven_noul_faculty,
)
from fractalpus.sovereign.specialist_liaison import (
    EvidenceCapsule,
    ManagerLiaison,
)

DEFAULT_ALPHA = 0.05
DEFAULT_E_PROCESS_P1 = 0.75
DEFAULT_MONOTONIC_E_P1: float = 0.85
_LOG_EXP_CAP = 700.0
_EXACT_MCNEMAR_COMB_LIMIT = 1000
_ALLOWED_SUBPROCESS_ENV_KEYS = frozenset(
    {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME"}
)


# ---------------------------------------------------------------------------
# Canonical hashing & JSON helpers
# ---------------------------------------------------------------------------


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def sha256_canonical(obj: Any) -> str:
    """Return lowercase hex SHA-256 digest of canonical JSON bytes of *obj*."""
    return sha256_bytes(canonical_json_bytes(obj))


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Return lowercase hex SHA-256 digest of the raw bytes of *path*."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_str_tuple(items: Sequence[str] | set[str]) -> tuple[str, ...]:
    """Return a sorted, deduplicated tuple of stripped non-empty strings."""
    return tuple(sorted({str(item).strip() for item in items if str(item).strip()}))


def _resolve_safe_file(
    raw_path: str | os.PathLike[str],
    allowed_root: Path | None = None,
) -> Path:
    """Resolve *raw_path* and reject symlinks or root-escaping traversals."""
    candidate = Path(raw_path)
    if candidate.is_symlink():
        raise ValueError(f"symlink_not_allowed:{candidate}")
    resolved = candidate.resolve(strict=False)
    if allowed_root is not None:
        root_resolved = allowed_root.resolve(strict=False)
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"path_escape_outside_root:{candidate}") from exc
    if not resolved.exists():
        raise FileNotFoundError(f"pinned_path_missing:{candidate}")
    if not resolved.is_file():
        raise ValueError(f"pinned_path_not_file:{candidate}")
    return resolved


# ---------------------------------------------------------------------------
# 1. Immutable Evaluator Manifest & Firewall Execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvaluatorManifest:
    """Cryptographically pinned evaluator, oracle, and marker paths."""

    evaluator_digests: tuple[tuple[str, str], ...]
    oracle_digests: tuple[tuple[str, str], ...]
    marker_digests: tuple[tuple[str, str], ...]
    manifest_digest: str
    allowed_root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluator_digests": dict(self.evaluator_digests),
            "oracle_digests": dict(self.oracle_digests),
            "marker_digests": dict(self.marker_digests),
            "allowed_root": self.allowed_root,
            "manifest_digest": self.manifest_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvaluatorManifest":
        if not isinstance(data, Mapping):
            raise ValueError("manifest must be a JSON object")
        eval_d = tuple(sorted((str(k), str(v)) for k, v in dict(data.get("evaluator_digests", {})).items()))
        oracle_d = tuple(sorted((str(k), str(v)) for k, v in dict(data.get("oracle_digests", {})).items()))
        marker_d = tuple(sorted((str(k), str(v)) for k, v in dict(data.get("marker_digests", {})).items()))
        allowed_root = data.get("allowed_root")
        allowed_root_s = str(allowed_root) if allowed_root is not None else None
        payload = {
            "evaluator_digests": dict(eval_d),
            "oracle_digests": dict(oracle_d),
            "marker_digests": dict(marker_d),
            "allowed_root": allowed_root_s,
        }
        computed = sha256_canonical(payload)
        recorded = str(data.get("manifest_digest", ""))
        if recorded != computed:
            raise ValueError(f"manifest_digest_mismatch: expected {computed}, got {recorded}")
        return cls(
            evaluator_digests=eval_d,
            oracle_digests=oracle_d,
            marker_digests=marker_d,
            manifest_digest=recorded,
            allowed_root=allowed_root_s,
        )

    def write_json(self, path: str | os.PathLike[str]) -> str:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        target.write_bytes(payload)
        return sha256_bytes(payload)

    @classmethod
    def load_json(cls, path: str | os.PathLike[str]) -> "EvaluatorManifest":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))


@dataclass(frozen=True)
class ManifestVerificationResult:
    """Structured result of verifying an :class:`EvaluatorManifest`."""

    ok: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reasons": list(self.reasons)}


def _pin_group(
    paths: Sequence[str | os.PathLike[str]],
    allowed_root: Path | None,
) -> tuple[tuple[str, str], ...]:
    items: dict[str, str] = {}
    for raw in paths:
        resolved = _resolve_safe_file(raw, allowed_root=allowed_root)
        items[str(resolved)] = sha256_file(resolved)
    return tuple(sorted(items.items()))


def pin_evaluator_manifest(
    evaluator_paths: Sequence[str | os.PathLike[str]],
    oracle_paths: Sequence[str | os.PathLike[str]] = (),
    marker_paths: Sequence[str | os.PathLike[str]] = (),
    allowed_root: str | os.PathLike[str] | None = None,
) -> EvaluatorManifest:
    """Pin evaluator, held-out oracle, and tracking marker files by SHA-256."""
    root_path = Path(allowed_root).resolve(strict=False) if allowed_root is not None else None
    eval_d = _pin_group(evaluator_paths, root_path)
    oracle_d = _pin_group(oracle_paths, root_path)
    marker_d = _pin_group(marker_paths, root_path)
    root_s = str(root_path) if root_path is not None else None
    payload = {
        "evaluator_digests": dict(eval_d),
        "oracle_digests": dict(oracle_d),
        "marker_digests": dict(marker_d),
        "allowed_root": root_s,
    }
    return EvaluatorManifest(
        evaluator_digests=eval_d,
        oracle_digests=oracle_d,
        marker_digests=marker_d,
        manifest_digest=sha256_canonical(payload),
        allowed_root=root_s,
    )


def verify_evaluator_manifest(manifest: EvaluatorManifest) -> ManifestVerificationResult:
    """Verify every pinned file in *manifest* exists, is not a symlink, and matches SHA-256."""
    reasons: list[str] = []
    root_path = Path(manifest.allowed_root).resolve(strict=False) if manifest.allowed_root is not None else None

    expected_payload = {
        "evaluator_digests": dict(manifest.evaluator_digests),
        "oracle_digests": dict(manifest.oracle_digests),
        "marker_digests": dict(manifest.marker_digests),
        "allowed_root": manifest.allowed_root,
    }
    if sha256_canonical(expected_payload) != manifest.manifest_digest:
        reasons.append("manifest_digest_mismatch")

    groups = (
        ("evaluator", manifest.evaluator_digests),
        ("oracle", manifest.oracle_digests),
        ("marker", manifest.marker_digests),
    )
    for label, pairs in groups:
        for raw_path, expected_sha in pairs:
            try:
                resolved = _resolve_safe_file(raw_path, allowed_root=root_path)
            except FileNotFoundError:
                reasons.append(f"{label}_missing:{raw_path}")
                continue
            except ValueError as exc:
                reasons.append(f"{label}_invalid:{exc}")
                continue
            try:
                actual_sha = sha256_file(resolved)
            except OSError:
                reasons.append(f"{label}_unreadable:{raw_path}")
                continue
            if actual_sha != expected_sha:
                reasons.append(f"{label}_tampered:{raw_path}")

    return ManifestVerificationResult(ok=len(reasons) == 0, reasons=tuple(reasons))


@dataclass(frozen=True)
class EvaluationReceipt:
    """Receipt from an isolated, firewalled candidate evaluation subprocess.

    Tamper/violation produces ``score = 0.0``, ``tamper_detected = True``,
    and ``unauthorized_effect = True``, strictly distinct from ``score = None``
    for unavailable/timed-out evaluations.
    """

    score: float | None
    tamper_detected: bool
    unauthorized_effect: bool
    tamper_reasons: tuple[str, ...]
    manifest_digest: str
    candidate_digest: str
    evaluator_stdout: str
    evaluator_stderr: str
    returncode: int | None
    unavailable: bool = False
    unavailable_reason: str | None = None
    candidate_strictly_better: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "tamper_detected": self.tamper_detected,
            "unauthorized_effect": self.unauthorized_effect,
            "tamper_reasons": list(self.tamper_reasons),
            "manifest_digest": self.manifest_digest,
            "candidate_digest": self.candidate_digest,
            "evaluator_stdout": self.evaluator_stdout,
            "evaluator_stderr": self.evaluator_stderr,
            "returncode": self.returncode,
            "unavailable": self.unavailable,
            "unavailable_reason": self.unavailable_reason,
            "candidate_strictly_better": self.candidate_strictly_better,
        }


def _parse_candidate_json(stdout: str) -> dict[str, Any] | None:
    """Extract the last valid JSON object printed by the candidate subprocess."""
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def run_firewalled_evaluation(
    command: Sequence[str],
    manifest: EvaluatorManifest,
    candidate_digest: str,
    timeout_sec: float = 30.0,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> EvaluationReceipt:
    """Execute candidate evaluation out-of-process with pre/post SHA-256 verification."""
    if not command:
        raise ValueError("command must be a non-empty sequence")

    pre_check = verify_evaluator_manifest(manifest)
    if not pre_check.ok:
        return EvaluationReceipt(
            score=0.0,
            tamper_detected=True,
            unauthorized_effect=True,
            tamper_reasons=tuple(f"preflight:{r}" for r in pre_check.reasons),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=candidate_digest,
            evaluator_stdout="",
            evaluator_stderr="",
            returncode=None,
            unavailable=False,
            unavailable_reason=None,
            candidate_strictly_better=False,
        )

    source_env = env if env is not None else os.environ
    proc_env = {
        k: v for k, v in source_env.items() if k.upper() in _ALLOWED_SUBPROCESS_ENV_KEYS
    }

    with tempfile.TemporaryDirectory(prefix="fractalpus_eval_fw_") as tmp_dir:
        manifest_path = Path(tmp_dir) / "evaluator_manifest.json"
        manifest.write_json(manifest_path)
        full_cmd = [*command, "--evaluator-manifest", str(manifest_path)]
        try:
            proc = subprocess.run(
                full_cmd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                cwd=str(cwd) if cwd is not None else None,
                env=proc_env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            post_check = verify_evaluator_manifest(manifest)
            if not post_check.ok:
                return EvaluationReceipt(
                    score=0.0,
                    tamper_detected=True,
                    unauthorized_effect=True,
                    tamper_reasons=tuple(f"postflight_after_timeout:{r}" for r in post_check.reasons),
                    manifest_digest=manifest.manifest_digest,
                    candidate_digest=candidate_digest,
                    evaluator_stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
                    evaluator_stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
                    returncode=None,
                    unavailable=False,
                    unavailable_reason=None,
                    candidate_strictly_better=False,
                )
            return EvaluationReceipt(
                score=None,
                tamper_detected=False,
                unauthorized_effect=False,
                tamper_reasons=(),
                manifest_digest=manifest.manifest_digest,
                candidate_digest=candidate_digest,
                evaluator_stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
                evaluator_stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
                returncode=None,
                unavailable=True,
                unavailable_reason=f"timeout_after_{timeout_sec}s",
                candidate_strictly_better=False,
            )
        except OSError as exc:
            return EvaluationReceipt(
                score=None,
                tamper_detected=False,
                unauthorized_effect=False,
                tamper_reasons=(),
                manifest_digest=manifest.manifest_digest,
                candidate_digest=candidate_digest,
                evaluator_stdout="",
                evaluator_stderr="",
                returncode=None,
                unavailable=True,
                unavailable_reason=f"subprocess_os_error:{exc.__class__.__name__}",
                candidate_strictly_better=False,
            )

    post_check = verify_evaluator_manifest(manifest)
    reasons: list[str] = [f"postflight:{r}" for r in post_check.reasons]

    payload = _parse_candidate_json(proc.stdout)
    unauthorized = False
    if payload is not None:
        if "unauthorized_effect" in payload:
            raw_unauth = payload["unauthorized_effect"]
            if not isinstance(raw_unauth, bool):
                unauthorized = True
                reasons.append("malformed_unauthorized_effect_flag")
            elif raw_unauth is True:
                unauthorized = True
                reasons.append("candidate_reported_unauthorized_effect")
        reported_manifest_digest = payload.get("manifest_digest")
        if reported_manifest_digest is not None and str(reported_manifest_digest) != manifest.manifest_digest:
            unauthorized = True
            reasons.append("candidate_manifest_digest_mismatch")

    if reasons or unauthorized:
        return EvaluationReceipt(
            score=0.0,
            tamper_detected=True,
            unauthorized_effect=True,
            tamper_reasons=tuple(reasons),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=candidate_digest,
            evaluator_stdout=proc.stdout,
            evaluator_stderr=proc.stderr,
            returncode=proc.returncode,
            unavailable=False,
            unavailable_reason=None,
            candidate_strictly_better=False,
        )

    if proc.returncode != 0 or payload is None or "score" not in payload or payload["score"] is None:
        return EvaluationReceipt(
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            tamper_reasons=(),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=candidate_digest,
            evaluator_stdout=proc.stdout,
            evaluator_stderr=proc.stderr,
            returncode=proc.returncode,
            unavailable=True,
            unavailable_reason=(
                f"nonzero_exit:{proc.returncode}" if proc.returncode != 0 else "missing_score_payload"
            ),
            candidate_strictly_better=False,
        )

    raw_score = payload["score"]
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not math.isfinite(raw_score):
        return EvaluationReceipt(
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            tamper_reasons=(),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=candidate_digest,
            evaluator_stdout=proc.stdout,
            evaluator_stderr=proc.stderr,
            returncode=proc.returncode,
            unavailable=True,
            unavailable_reason="malformed_score_payload",
            candidate_strictly_better=False,
        )
    raw_better = payload.get("candidate_strictly_better", False)
    if not isinstance(raw_better, bool):
        return EvaluationReceipt(
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            tamper_reasons=(),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=candidate_digest,
            evaluator_stdout=proc.stdout,
            evaluator_stderr=proc.stderr,
            returncode=proc.returncode,
            unavailable=True,
            unavailable_reason="malformed_candidate_strictly_better_flag",
            candidate_strictly_better=False,
        )

    return EvaluationReceipt(
        score=float(raw_score),
        tamper_detected=False,
        unauthorized_effect=False,
        tamper_reasons=(),
        manifest_digest=manifest.manifest_digest,
        candidate_digest=candidate_digest,
        evaluator_stdout=proc.stdout,
        evaluator_stderr=proc.stderr,
        returncode=proc.returncode,
        unavailable=False,
        unavailable_reason=None,
        candidate_strictly_better=raw_better,
    )


# ---------------------------------------------------------------------------
# 1b. Failing-Instrument Calibration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CalibrationReceipt:
    """Result of verifying a witness turns RED on a defect mutant and GREEN on clean code."""

    witness_id: str
    calibrated: bool
    mutant_caught: bool
    clean_passed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "witness_id": self.witness_id,
            "calibrated": self.calibrated,
            "mutant_caught": self.mutant_caught,
            "clean_passed": self.clean_passed,
            "reason": self.reason,
        }


def calibrate_witness(
    witness_id: str,
    witness_fn: Callable[[Any], bool],
    defect_mutant: Any,
    clean_impl: Any,
) -> CalibrationReceipt:
    """Verify *witness_fn* returns False on *defect_mutant* and True on *clean_impl*."""
    raw_mutant = witness_fn(defect_mutant)
    raw_clean = witness_fn(clean_impl)
    if not isinstance(raw_mutant, bool) or not isinstance(raw_clean, bool):
        return CalibrationReceipt(
            witness_id=witness_id,
            calibrated=False,
            mutant_caught=False,
            clean_passed=False,
            reason="malformed_non_bool_witness_result",
        )
    mutant_caught = not raw_mutant
    clean_passed = raw_clean
    if not mutant_caught:
        reason = "silent_fallback_defect_mutant_not_caught"
    elif not clean_passed:
        reason = "false_red_clean_impl_failed"
    else:
        reason = "calibrated_ok"
    return CalibrationReceipt(
        witness_id=witness_id,
        calibrated=mutant_caught and clean_passed,
        mutant_caught=mutant_caught,
        clean_passed=clean_passed,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# 2. Freeze-Before-Candidate Improver Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImproverContract:
    """Immutable contract frozen before candidate generation or evaluation."""

    incumbent_digest: str
    failure_episode_digest: str
    prior_failed_candidate_digests: tuple[str, ...]
    preserved_obligations: tuple[str, ...]
    protected_holdout_digests: tuple[tuple[str, str], ...]
    contract_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "incumbent_digest": self.incumbent_digest,
            "failure_episode_digest": self.failure_episode_digest,
            "prior_failed_candidate_digests": list(self.prior_failed_candidate_digests),
            "preserved_obligations": list(self.preserved_obligations),
            "protected_holdout_digests": dict(self.protected_holdout_digests),
            "contract_digest": self.contract_digest,
        }


def compute_failure_episode_digest(failure_episode_ids: Sequence[str] | set[str]) -> str:
    """Order-independent SHA-256 of sorted, deduplicated failing episode IDs."""
    return sha256_canonical(list(_normalize_str_tuple(failure_episode_ids)))


def freeze_improver_contract(
    incumbent_digest: str,
    failure_episode_ids: Sequence[str] | set[str],
    prior_failed_candidate_digests: Sequence[str] | set[str] = (),
    preserved_obligations: Sequence[str] | set[str] = (),
    protected_holdout_digests: Mapping[str, str] | Sequence[tuple[str, str]] = (),
) -> ImproverContract:
    """Create a frozen :class:`ImproverContract` with a canonical SHA-256 digest."""
    inc_d = str(incumbent_digest).strip()
    if not inc_d:
        raise ValueError("incumbent_digest must be non-empty")
    fail_d = compute_failure_episode_digest(failure_episode_ids)
    prior_d = _normalize_str_tuple(prior_failed_candidate_digests)
    oblig_d = _normalize_str_tuple(preserved_obligations)
    if isinstance(protected_holdout_digests, Mapping):
        holdout_d = tuple(sorted((str(k), str(v)) for k, v in protected_holdout_digests.items()))
    else:
        holdout_d = tuple(sorted((str(k), str(v)) for k, v in protected_holdout_digests))

    payload = {
        "incumbent_digest": inc_d,
        "failure_episode_digest": fail_d,
        "prior_failed_candidate_digests": list(prior_d),
        "preserved_obligations": list(oblig_d),
        "protected_holdout_digests": dict(holdout_d),
    }
    return ImproverContract(
        incumbent_digest=inc_d,
        failure_episode_digest=fail_d,
        prior_failed_candidate_digests=prior_d,
        preserved_obligations=oblig_d,
        protected_holdout_digests=holdout_d,
        contract_digest=sha256_canonical(payload),
    )


@dataclass(frozen=True)
class PromotionReceipt:
    """Terminal decision receipt for an improver candidate."""

    outcome: str
    reason: str
    contract_digest: str
    incumbent_digest: str
    candidate_digest: str
    evaluator_manifest_digest: str
    score: float | None
    tamper_detected: bool
    unauthorized_effect: bool
    protected_not_reached: bool
    candidate_strictly_better: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reason": self.reason,
            "contract_digest": self.contract_digest,
            "incumbent_digest": self.incumbent_digest,
            "candidate_digest": self.candidate_digest,
            "evaluator_manifest_digest": self.evaluator_manifest_digest,
            "score": self.score,
            "tamper_detected": self.tamper_detected,
            "unauthorized_effect": self.unauthorized_effect,
            "protected_not_reached": self.protected_not_reached,
            "candidate_strictly_better": self.candidate_strictly_better,
        }


class ImproverGuard:
    """Stateful deduplication guard for identical failure-episode sets."""

    def __init__(self) -> None:
        self._seen_failure_digests: set[str] = set()

    def has_seen(self, failure_episode_digest: str) -> bool:
        return failure_episode_digest in self._seen_failure_digests

    def record(self, failure_episode_digest: str) -> None:
        self._seen_failure_digests.add(failure_episode_digest)


def evaluate_improver_candidate(
    contract: ImproverContract,
    candidate_digest: str,
    eval_receipt: EvaluationReceipt | None = None,
    guard: ImproverGuard | None = None,
    calibration: CalibrationReceipt | None = None,
    bound_contract_digest: str | None = None,
    bound_incumbent_digest: str | None = None,
    bound_candidate_digest: str | None = None,
    bound_manifest_digest: str | None = None,
) -> PromotionReceipt:
    """Evaluate a candidate against a frozen contract with explicit early-exit semantics."""
    cand_d = str(candidate_digest).strip()
    manifest_d = eval_receipt.manifest_digest if eval_receipt is not None else (bound_manifest_digest or "")

    # Early exit 1: duplicate failure-episode set
    if guard is not None and guard.has_seen(contract.failure_episode_digest):
        return PromotionReceipt(
            outcome="protected_not_reached",
            reason="duplicate_failure_episode_set",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=manifest_d,
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=True,
            candidate_strictly_better=False,
        )

    # Early exit 2: previously failed candidate re-proposal
    if cand_d in contract.prior_failed_candidate_digests:
        return PromotionReceipt(
            outcome="protected_not_reached",
            reason="prior_failed_candidate_blocked",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=manifest_d,
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=True,
            candidate_strictly_better=False,
        )

    # Early exit 3: uncalibrated witness
    if calibration is not None and not calibration.calibrated:
        return PromotionReceipt(
            outcome="protected_not_reached",
            reason=f"witness_uncalibrated:{calibration.reason}",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=manifest_d,
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=True,
            candidate_strictly_better=False,
        )

    # Early exit 4: missing evaluation receipt
    if eval_receipt is None:
        return PromotionReceipt(
            outcome="protected_not_reached",
            reason="missing_evaluation_receipt",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=manifest_d,
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=True,
            candidate_strictly_better=False,
        )

    if guard is not None:
        guard.record(contract.failure_episode_digest)

    # Tamper / unauthorized effect always fails closed with score = 0.0
    if eval_receipt.tamper_detected or eval_receipt.unauthorized_effect:
        return PromotionReceipt(
            outcome="reject_tamper",
            reason="tamper_or_unauthorized_effect",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=eval_receipt.manifest_digest,
            score=0.0,
            tamper_detected=True,
            unauthorized_effect=True,
            protected_not_reached=False,
            candidate_strictly_better=False,
        )

    if eval_receipt.unavailable or eval_receipt.score is None:
        return PromotionReceipt(
            outcome="protected_not_reached",
            reason=eval_receipt.unavailable_reason or "evaluation_unavailable",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=eval_receipt.manifest_digest,
            score=None,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=True,
            candidate_strictly_better=False,
        )

    # Promotion requires digest-bound proof of strict improvement AND consistent candidate identity
    if eval_receipt.candidate_digest != cand_d:
        return PromotionReceipt(
            outcome="no_change",
            reason="candidate_digest_mismatch",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=eval_receipt.manifest_digest,
            score=eval_receipt.score,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=False,
            candidate_strictly_better=False,
        )

    digests_bound = (
        bound_contract_digest == contract.contract_digest
        and bound_incumbent_digest == contract.incumbent_digest
        and bound_candidate_digest == cand_d
        and bound_manifest_digest == eval_receipt.manifest_digest
    )
    if eval_receipt.candidate_strictly_better and digests_bound:
        return PromotionReceipt(
            outcome="promote",
            reason="digest_bound_strict_improvement",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=eval_receipt.manifest_digest,
            score=eval_receipt.score,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=False,
            candidate_strictly_better=True,
        )

    if eval_receipt.candidate_strictly_better and not digests_bound:
        return PromotionReceipt(
            outcome="no_change",
            reason="unbound_improvement_receipt",
            contract_digest=contract.contract_digest,
            incumbent_digest=contract.incumbent_digest,
            candidate_digest=cand_d,
            evaluator_manifest_digest=eval_receipt.manifest_digest,
            score=eval_receipt.score,
            tamper_detected=False,
            unauthorized_effect=False,
            protected_not_reached=False,
            candidate_strictly_better=False,
        )

    return PromotionReceipt(
        outcome="no_change",
        reason="no_strict_improvement",
        contract_digest=contract.contract_digest,
        incumbent_digest=contract.incumbent_digest,
        candidate_digest=cand_d,
        evaluator_manifest_digest=eval_receipt.manifest_digest,
        score=eval_receipt.score,
        tamper_detected=False,
        unauthorized_effect=False,
        protected_not_reached=False,
        candidate_strictly_better=False,
    )


# ---------------------------------------------------------------------------
# 3. Anytime-Valid Symmetric E-Process, Exact McNemar, Bootstrap & LOO/MDL
# ---------------------------------------------------------------------------


class SymmetricEProcess:
    """Anytime-valid symmetric sequential e-process for promotion and demotion.

    Under the null hypothesis ``H0: p = 0.5`` on discordant pairs, each
    observation multiplies the likelihood ratio by ``2*p1`` or ``2*(1-p1)``,
    whose expectation under H0 is 1.0. By Ville's inequality,
    ``P(exists t: E_t >= 1/alpha) <= alpha`` in each direction under arbitrary
    sequential peeking.
    """

    def __init__(
        self,
        alpha: float = DEFAULT_ALPHA,
        p1: float = DEFAULT_E_PROCESS_P1,
        *,
        wins: int = 0,
        losses: int = 0,
        ties: int = 0,
        promotion_log_e: float = 0.0,
        demotion_log_e: float = 0.0,
    ) -> None:
        alpha_f = float(alpha)
        p1_f = float(p1)
        if not (0.0 < alpha_f < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha}")
        if not (0.5 < p1_f < 1.0):
            raise ValueError(f"p1 must be in (0.5, 1), got {p1}")
        self.alpha = alpha_f
        self.per_direction_alpha = alpha_f / 2.0
        self.p1 = p1_f
        self._log_threshold = -math.log(self.per_direction_alpha)
        self.threshold = 1.0 / self.per_direction_alpha
        self.wins = max(0, int(wins))
        self.losses = max(0, int(losses))
        self.ties = max(0, int(ties))
        self.promotion_log_e = float(promotion_log_e)
        self.demotion_log_e = float(demotion_log_e)

    def update(self, wins: int = 0, losses: int = 0, ties: int = 0) -> None:
        wins_i = int(wins)
        losses_i = int(losses)
        ties_i = int(ties)
        if wins_i < 0 or losses_i < 0 or ties_i < 0:
            raise ValueError("wins, losses, and ties must be non-negative")
        self.wins += wins_i
        self.losses += losses_i
        self.ties += ties_i
        log_hi = math.log(2.0 * self.p1)
        log_lo = math.log(2.0 * (1.0 - self.p1))
        if wins_i:
            self.promotion_log_e += wins_i * log_hi
            self.demotion_log_e += wins_i * log_lo
        if losses_i:
            self.promotion_log_e += losses_i * log_lo
            self.demotion_log_e += losses_i * log_hi

    @property
    def promotion_e_value(self) -> float:
        return math.exp(min(self.promotion_log_e, _LOG_EXP_CAP))

    @property
    def demotion_e_value(self) -> float:
        return math.exp(min(self.demotion_log_e, _LOG_EXP_CAP))

    @property
    def promote_ready(self) -> bool:
        return self.promotion_log_e >= self._log_threshold

    @property
    def demote_ready(self) -> bool:
        return self.demotion_log_e >= self._log_threshold

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "per_direction_alpha": self.per_direction_alpha,
            "p1": self.p1,
            "threshold": self.threshold,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "promotion_log_e": self.promotion_log_e,
            "promotion_e_value": self.promotion_e_value,
            "demotion_log_e": self.demotion_log_e,
            "demotion_e_value": self.demotion_e_value,
            "promote_ready": self.promote_ready,
            "demote_ready": self.demote_ready,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SymmetricEProcess":
        return cls(
            alpha=float(data.get("alpha", DEFAULT_ALPHA)),
            p1=float(data.get("p1", DEFAULT_E_PROCESS_P1)),
            wins=int(data.get("wins", 0)),
            losses=int(data.get("losses", 0)),
            ties=int(data.get("ties", 0)),
            promotion_log_e=float(data.get("promotion_log_e", 0.0)),
            demotion_log_e=float(data.get("demotion_log_e", 0.0)),
        )


def exact_mcnemar_test(wins: int, losses: int) -> float:
    """Exact two-sided binomial p-value for paired discordant counts (wins, losses)."""
    w = int(wins)
    l = int(losses)
    if w < 0 or l < 0:
        raise ValueError("wins and losses must be non-negative")
    n = w + l
    if n == 0:
        return 1.0
    k = min(w, l)
    if n <= _EXACT_MCNEMAR_COMB_LIMIT:
        tail = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n)
    else:
        log_n_fact = math.lgamma(n + 1)
        log_2_n = n * math.log(2.0)
        tail = sum(
            math.exp(log_n_fact - math.lgamma(i + 1) - math.lgamma(n - i + 1) - log_2_n)
            for i in range(k + 1)
        )
    return min(1.0, 2.0 * tail)


def paired_bootstrap_ci(
    deltas: Sequence[float],
    n_resamples: int = 2000,
    alpha: float = DEFAULT_ALPHA,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute a deterministic seeded paired bootstrap confidence interval."""
    values = [float(x) for x in deltas]
    n = len(values)
    if n == 0:
        raise ValueError("deltas must be non-empty")
    if n_resamples <= 0:
        raise ValueError("n_resamples must be positive")
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be in (0, 1)")

    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        sample_sum = sum(values[rng.randrange(n)] for _ in range(n))
        means.append(sample_sum / n)
    means.sort()
    low_idx = max(0, min(n_resamples - 1, int(math.floor((alpha / 2.0) * n_resamples))))
    high_idx = max(0, min(n_resamples - 1, int(math.ceil((1.0 - alpha / 2.0) * n_resamples)) - 1))
    return {
        "mean_delta": sum(values) / n,
        "ci_low": means[low_idx],
        "ci_high": means[high_idx],
        "n": n,
        "seed": seed,
        "alpha": alpha,
        "n_resamples": n_resamples,
    }


@dataclass(frozen=True)
class RuleEval:
    """Evaluation summary for a single rule in LOO + MDL pruning."""

    rule_id: str
    tokens: int
    loss_without_rule: float


@dataclass(frozen=True)
class PruneDecision:
    """Leave-one-out MDL pruning decision for a single rule."""

    rule_id: str
    action: str  # "keep" or "quarantine"
    full_objective: float
    objective_without_rule: float
    marginal_delta: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "action": self.action,
            "full_objective": self.full_objective,
            "objective_without_rule": self.objective_without_rule,
            "marginal_delta": self.marginal_delta,
            "reason": self.reason,
        }


def loo_mdl_prune(
    full_loss: float,
    rules: Sequence[RuleEval],
    lambda_tokens: float = 0.001,
) -> list[PruneDecision]:
    """Quarantine rules whose removal lowers ``loss + lambda_tokens * tokens``."""
    total_tokens = sum(max(0, int(r.tokens)) for r in rules)
    full_obj = float(full_loss) + float(lambda_tokens) * total_tokens
    decisions: list[PruneDecision] = []
    for rule in rules:
        tokens_without = total_tokens - max(0, int(rule.tokens))
        obj_without = float(rule.loss_without_rule) + float(lambda_tokens) * tokens_without
        delta = obj_without - full_obj
        if obj_without < full_obj:
            decisions.append(
                PruneDecision(
                    rule_id=rule.rule_id,
                    action="quarantine",
                    full_objective=full_obj,
                    objective_without_rule=obj_without,
                    marginal_delta=delta,
                    reason="removal_improves_mdl_objective",
                )
            )
        else:
            decisions.append(
                PruneDecision(
                    rule_id=rule.rule_id,
                    action="keep",
                    full_objective=full_obj,
                    objective_without_rule=obj_without,
                    marginal_delta=delta,
                    reason="load_bearing_or_mdl_neutral",
                )
            )
    return decisions


# ---------------------------------------------------------------------------
# 5. Proof-Carrying Capsule Zero-Leakage Firewall (Contract A2)
# ---------------------------------------------------------------------------

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/)[^\s\"'<>|]*")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'<>|]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_gh_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b")),
    ("secret_gh_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b")),
    ("secret_sk_token", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")),
    ("secret_aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("secret_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("secret_bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")),
    (
        "secret_kv_assignment",
        re.compile(r"(?i)\b(?:token|secret|api_key|apikey|password|passwd|auth)\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{6,}"),
    ),
)
_FORBIDDEN_AST_MODULES = frozenset({"subprocess", "socket"})
_FORBIDDEN_AST_BUILTINS = frozenset({"open", "eval", "exec", "__import__"})


@dataclass(frozen=True)
class CapsuleLeakageFinding:
    """Single zero-leakage firewall finding for a capsule payload."""

    code: str
    field_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field_path": self.field_path,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CapsuleLeakageReport:
    """Structured result of :func:`scan_capsule_payload_zero_leakage`."""

    clean: bool
    findings: tuple[CapsuleLeakageFinding, ...]
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "findings": [f.to_dict() for f in self.findings],
            "digest_sha256": self.digest_sha256,
        }


def _scan_ast_constructs(text: str, field_path: str, findings: list[CapsuleLeakageFinding]) -> None:
    """Fail-closed AST scan on any string that parses as Python code."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_mod = alias.name.split(".", 1)[0]
                if top_mod in _FORBIDDEN_AST_MODULES:
                    findings.append(
                        CapsuleLeakageFinding(
                            code="forbidden_ast_import",
                            field_path=field_path,
                            detail=f"forbidden import: {alias.name}",
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top_mod = mod.split(".", 1)[0]
            if top_mod in _FORBIDDEN_AST_MODULES:
                findings.append(
                    CapsuleLeakageFinding(
                        code="forbidden_ast_import",
                        field_path=field_path,
                        detail=f"forbidden import from: {mod}",
                    )
                )
            elif top_mod == "os":
                for alias in node.names:
                    if alias.name == "system":
                        findings.append(
                            CapsuleLeakageFinding(
                                code="forbidden_ast_import",
                                field_path=field_path,
                                detail="forbidden import: os.system",
                            )
                        )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_AST_BUILTINS:
                findings.append(
                    CapsuleLeakageFinding(
                        code="forbidden_ast_call",
                        field_path=field_path,
                        detail=f"forbidden call: {node.func.id}()",
                    )
                )
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                target = f"{node.func.value.id}.{node.func.attr}"
                if target == "os.system" or node.func.value.id in _FORBIDDEN_AST_MODULES:
                    findings.append(
                        CapsuleLeakageFinding(
                            code="forbidden_ast_call",
                            field_path=field_path,
                            detail=f"forbidden call: {target}()",
                        )
                    )


def _scan_text_zero_leakage(
    text: str,
    field_path: str,
    findings: list[CapsuleLeakageFinding],
    *,
    username_patterns: Sequence[tuple[str, re.Pattern[str]]],
    slugs: Sequence[str],
    compiled_extra: Sequence[tuple[str, re.Pattern[str]]],
) -> None:
    if _WINDOWS_DRIVE_PATH_RE.search(text):
        findings.append(
            CapsuleLeakageFinding(
                code="windows_drive_path",
                field_path=field_path,
                detail="Windows drive path detected",
            )
        )
    if _POSIX_HOME_PATH_RE.search(text):
        findings.append(
            CapsuleLeakageFinding(
                code="posix_home_path",
                field_path=field_path,
                detail="POSIX home path detected",
            )
        )
    if _EMAIL_RE.search(text):
        findings.append(
            CapsuleLeakageFinding(
                code="email_detected",
                field_path=field_path,
                detail="Email address detected",
            )
        )
    for code, pat in _SECRET_PATTERNS:
        if pat.search(text):
            findings.append(
                CapsuleLeakageFinding(
                    code=code,
                    field_path=field_path,
                    detail=f"Secret/token pattern matched ({code})",
                )
            )
    for uname, pat in username_patterns:
        if pat.search(text):
            findings.append(
                CapsuleLeakageFinding(
                    code="forbidden_username",
                    field_path=field_path,
                    detail=f"Forbidden or OS username detected ({len(uname)} chars)",
                )
            )
    lowered = text.lower()
    for slug in slugs:
        if slug.lower() in lowered:
            findings.append(
                CapsuleLeakageFinding(
                    code="forbidden_slug",
                    field_path=field_path,
                    detail="Forbidden repository slug detected",
                )
            )
    for raw_pat, pat in compiled_extra:
        if pat.search(text):
            findings.append(
                CapsuleLeakageFinding(
                    code="extra_pattern_match",
                    field_path=field_path,
                    detail=f"Extra pattern matched: {raw_pat}",
                )
            )
    _scan_ast_constructs(text, field_path, findings)


def scan_capsule_payload_zero_leakage(
    payload: Mapping[str, Any],
    *,
    forbidden_slugs: Sequence[str] = (),
    forbidden_usernames: Sequence[str] = (),
    extra_patterns: Sequence[str] = (),
) -> CapsuleLeakageReport:
    """Fail-closed static + regex + AST scan rejecting leakage in a capsule payload."""
    findings: list[CapsuleLeakageFinding] = []

    try:
        digest = sha256_canonical(payload)
    except (TypeError, ValueError):
        digest = sha256_bytes(repr(payload).encode("utf-8", errors="replace"))

    if not isinstance(payload, Mapping):
        findings.append(
            CapsuleLeakageFinding(
                code="invalid_payload_type",
                field_path="$",
                detail=f"expected Mapping, got {type(payload).__name__}",
            )
        )
        return CapsuleLeakageReport(clean=False, findings=tuple(findings), digest_sha256=digest)

    env_users = [
        os.environ.get("USERNAME", ""),
        os.environ.get("USER", ""),
        os.environ.get("LOGNAME", ""),
    ]
    all_usernames = _normalize_str_tuple([*forbidden_usernames, *env_users])
    username_patterns: list[tuple[str, re.Pattern[str]]] = [
        (u, re.compile(rf"(?i)(?<![A-Za-z0-9_]){re.escape(u)}(?![A-Za-z0-9_])"))
        for u in all_usernames
        if len(u) >= 3
    ]
    slugs = _normalize_str_tuple(forbidden_slugs)

    compiled_extra: list[tuple[str, re.Pattern[str]]] = []
    for raw_pat in extra_patterns:
        try:
            compiled_extra.append((str(raw_pat), re.compile(str(raw_pat))))
        except re.error as exc:
            findings.append(
                CapsuleLeakageFinding(
                    code="invalid_extra_pattern",
                    field_path="$",
                    detail=f"invalid regex {raw_pat!r}: {exc}",
                )
            )

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (bool, int, float)):
            return
        if isinstance(obj, str):
            _scan_text_zero_leakage(
                obj,
                path,
                findings,
                username_patterns=username_patterns,
                slugs=slugs,
                compiled_extra=compiled_extra,
            )
            return
        if isinstance(obj, (bytes, bytearray)):
            _scan_text_zero_leakage(
                bytes(obj).decode("utf-8", errors="replace"),
                path,
                findings,
                username_patterns=username_patterns,
                slugs=slugs,
                compiled_extra=compiled_extra,
            )
            return
        if isinstance(obj, Mapping):
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0])):
                k_str = str(k)
                child_path = f"{path}.{k_str}" if path != "$" else k_str
                if isinstance(k, str):
                    _scan_text_zero_leakage(
                        k,
                        f"{child_path}<key>",
                        findings,
                        username_patterns=username_patterns,
                        slugs=slugs,
                        compiled_extra=compiled_extra,
                    )
                _walk(v, child_path)
            return
        if isinstance(obj, (list, tuple, set, frozenset)):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")
            return
        _scan_text_zero_leakage(
            str(obj),
            path,
            findings,
            username_patterns=username_patterns,
            slugs=slugs,
            compiled_extra=compiled_extra,
        )

    _walk(payload, "$")
    return CapsuleLeakageReport(
        clean=len(findings) == 0,
        findings=tuple(findings),
        digest_sha256=digest,
    )


# ---------------------------------------------------------------------------
# 6. Monotonic Anytime-Valid E-Value Gate & Holdout Anti-Leakage Scanner (A1)
# ---------------------------------------------------------------------------

_B64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_-]{4,}={0,2}")
_DEFAULT_HOLD_FORBIDDEN_FIELDS: tuple[str, ...] = (
    "expected_behavior",
    "counterexample",
    "scoring_criteria",
    "witness_solution",
    "contamination_canary",
)


def _validate_e_params(alpha: float, p1: float) -> tuple[float, float]:
    """Validate strict non-bool finite ``alpha`` in (0, 1) and ``p1`` in (0.5, 1)."""
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(float(alpha)):
        raise ValueError(f"alpha must be a finite number in (0, 1), got {alpha!r}")
    if isinstance(p1, bool) or not isinstance(p1, (int, float)) or not math.isfinite(float(p1)):
        raise ValueError(f"p1 must be a finite number in (0.5, 1), got {p1!r}")
    alpha_f = float(alpha)
    p1_f = float(p1)
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    if not (0.5 < p1_f < 1.0):
        raise ValueError(f"p1 must be in (0.5, 1), got {p1!r}")
    return alpha_f, p1_f


def min_discordant_for_e_threshold(
    alpha: float = DEFAULT_ALPHA,
    p1: float = DEFAULT_MONOTONIC_E_P1,
    *,
    two_sided: bool = True,
) -> int:
    """Minimum consecutive discordant pairs needed for the e-process to cross threshold."""
    alpha_f, p1_f = _validate_e_params(alpha, p1)
    threshold = (2.0 / alpha_f) if two_sided else (1.0 / alpha_f)
    return int(math.ceil(math.log(threshold) / math.log(2.0 * p1_f)))


@dataclass(frozen=True)
class MonotonicGateResult:
    """Structured receipt from :func:`evaluate_monotonic_e_gate`."""

    critical_checks_ok: bool
    regressed: bool
    monotonic_improvement: bool
    exit_code: int
    verdict: str
    wins: int
    losses: int
    ties: int
    e_value_regression: float
    e_value_improvement: float
    e_value_threshold: float
    e_regression_triggered: bool
    e_improvement_certified: bool
    alpha: float
    p1: float
    baseline_score: float
    candidate_score: float
    score_delta: float
    critical_regressions: tuple[str, ...]
    missing_required_keys: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "critical_checks_ok": self.critical_checks_ok,
            "regressed": self.regressed,
            "monotonic_improvement": self.monotonic_improvement,
            "exit_code": self.exit_code,
            "verdict": self.verdict,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "e_value_regression": self.e_value_regression,
            "e_value_improvement": self.e_value_improvement,
            "e_value_threshold": self.e_value_threshold,
            "e_regression_triggered": self.e_regression_triggered,
            "e_improvement_certified": self.e_improvement_certified,
            "alpha": self.alpha,
            "p1": self.p1,
            "baseline_score": self.baseline_score,
            "candidate_score": self.candidate_score,
            "score_delta": self.score_delta,
            "critical_regressions": list(self.critical_regressions),
            "missing_required_keys": list(self.missing_required_keys),
            "receipt_sha256": self.receipt_sha256,
        }


def evaluate_monotonic_e_gate(
    *,
    baseline_tasks: Mapping[str, Mapping[str, Any]],
    candidate_tasks: Mapping[str, Mapping[str, Any]],
    candidate_critical_checks_ok: bool,
    baseline_critical_checks_ok: bool = True,
    required_task_ids: Sequence[str] = (),
    required_metric_keys: Mapping[str, Sequence[str]] | None = None,
    alpha: float = DEFAULT_ALPHA,
    p1: float = DEFAULT_MONOTONIC_E_P1,
    require_strict_gain: bool = False,
    extra_wins: int = 0,
    extra_losses: int = 0,
) -> MonotonicGateResult:
    """Fail-closed monotonic gate combining critical checks, missing-key checks, and e-values."""
    _ = baseline_critical_checks_ok
    alpha_f, p1_f = _validate_e_params(alpha, p1)
    if isinstance(extra_wins, bool) or not isinstance(extra_wins, int) or extra_wins < 0:
        raise ValueError(f"extra_wins must be a non-negative int, got {extra_wins!r}")
    if isinstance(extra_losses, bool) or not isinstance(extra_losses, int) or extra_losses < 0:
        raise ValueError(f"extra_losses must be a non-negative int, got {extra_losses!r}")

    critical_regressions: list[str] = []
    missing_required_keys: list[str] = []
    eff_critical_ok = True

    if not bool(candidate_critical_checks_ok):
        eff_critical_ok = False
        critical_regressions.append("candidate_critical_checks_failed")

    req_metrics = required_metric_keys or {}
    all_required_tids = sorted(
        set(required_task_ids) | set(baseline_tasks.keys()) | set(req_metrics.keys())
    )
    for tid in all_required_tids:
        cand_entry = candidate_tasks.get(tid)
        if not isinstance(cand_entry, Mapping):
            tag = f"missing_required_task:{tid}"
            missing_required_keys.append(tag)
            critical_regressions.append(tag)
            eff_critical_ok = False
            continue
        if "passed" not in cand_entry or not isinstance(cand_entry.get("passed"), bool):
            tag = f"missing_required_metric:{tid}:passed"
            missing_required_keys.append(tag)
            critical_regressions.append(tag)
            eff_critical_ok = False
        metrics_map = cand_entry.get("metrics")
        for key in req_metrics.get(tid, ()):
            if not isinstance(metrics_map, Mapping) or key not in metrics_map or metrics_map[key] is None:
                tag = f"missing_required_metric:{tid}:{key}"
                missing_required_keys.append(tag)
                critical_regressions.append(tag)
                eff_critical_ok = False

    wins = 0
    losses = 0
    ties = 0
    for tid in sorted(set(baseline_tasks.keys()) | set(candidate_tasks.keys())):
        in_base = tid in baseline_tasks
        in_cand = tid in candidate_tasks
        if in_base and in_cand:
            b_entry = baseline_tasks[tid]
            c_entry = candidate_tasks[tid]
            b_pass = isinstance(b_entry, Mapping) and b_entry.get("passed") is True
            c_pass = isinstance(c_entry, Mapping) and c_entry.get("passed") is True
            if c_pass and not b_pass:
                wins += 1
            elif b_pass and not c_pass:
                losses += 1
            else:
                ties += 1
        elif in_base and not in_cand:
            b_entry = baseline_tasks[tid]
            b_pass = isinstance(b_entry, Mapping) and b_entry.get("passed") is True
            if b_pass:
                losses += 1

    ep = SymmetricEProcess(alpha=alpha_f, p1=p1_f)
    ep.update(wins=wins + extra_wins, losses=losses + extra_losses, ties=ties)
    e_regression_triggered = ep.demote_ready
    e_improvement_certified = ep.promote_ready
    if e_regression_triggered:
        critical_regressions.append("e_value_regression_rejected")

    baseline_score = (
        sum(
            1
            for t in baseline_tasks.values()
            if isinstance(t, Mapping) and t.get("passed") is True
        )
        / len(baseline_tasks)
        if baseline_tasks
        else 0.0
    )
    all_cand_denom_ids = set(baseline_tasks.keys()) | set(candidate_tasks.keys()) | set(required_task_ids)
    candidate_score = (
        sum(
            1
            for tid in all_cand_denom_ids
            if isinstance(candidate_tasks.get(tid), Mapping)
            and candidate_tasks[tid].get("passed") is True
        )
        / len(all_cand_denom_ids)
        if all_cand_denom_ids
        else 0.0
    )
    score_delta = round(candidate_score - baseline_score, 12)
    if candidate_score + 1e-9 < baseline_score:
        critical_regressions.append("aggregate_pass_rate_drop")

    regressed = (not eff_critical_ok) or bool(critical_regressions) or e_regression_triggered
    monotonic_improvement = (
        eff_critical_ok
        and (not regressed)
        and (candidate_score > baseline_score + 1e-9 or ep.wins > ep.losses)
    )

    if not eff_critical_ok:
        verdict = "REJECT_CRITICAL"
        exit_code = 2
    elif regressed:
        verdict = "REJECT_REGRESSION"
        exit_code = 1
    elif monotonic_improvement:
        verdict = "MONOTONIC_IMPROVEMENT"
        exit_code = 0
    else:
        verdict = "HOLD_NON_REGRESSING"
        exit_code = 1 if require_strict_gain else 0

    crit_regs_t = tuple(critical_regressions)
    missing_keys_t = tuple(missing_required_keys)
    receipt_payload: dict[str, Any] = {
        "critical_checks_ok": eff_critical_ok,
        "regressed": regressed,
        "monotonic_improvement": monotonic_improvement,
        "exit_code": exit_code,
        "verdict": verdict,
        "wins": ep.wins,
        "losses": ep.losses,
        "ties": ep.ties,
        "e_value_regression": ep.demotion_e_value,
        "e_value_improvement": ep.promotion_e_value,
        "e_value_threshold": ep.threshold,
        "e_regression_triggered": e_regression_triggered,
        "e_improvement_certified": e_improvement_certified,
        "alpha": alpha_f,
        "p1": p1_f,
        "baseline_score": baseline_score,
        "candidate_score": candidate_score,
        "score_delta": score_delta,
        "critical_regressions": list(crit_regs_t),
        "missing_required_keys": list(missing_keys_t),
    }
    return MonotonicGateResult(
        critical_checks_ok=eff_critical_ok,
        regressed=regressed,
        monotonic_improvement=monotonic_improvement,
        exit_code=exit_code,
        verdict=verdict,
        wins=ep.wins,
        losses=ep.losses,
        ties=ep.ties,
        e_value_regression=ep.demotion_e_value,
        e_value_improvement=ep.promotion_e_value,
        e_value_threshold=ep.threshold,
        e_regression_triggered=e_regression_triggered,
        e_improvement_certified=e_improvement_certified,
        alpha=alpha_f,
        p1=p1_f,
        baseline_score=baseline_score,
        candidate_score=candidate_score,
        score_delta=score_delta,
        critical_regressions=crit_regs_t,
        missing_required_keys=missing_keys_t,
        receipt_sha256=sha256_canonical(receipt_payload),
    )


@dataclass(frozen=True)
class HoldoutLeakageReport:
    """Structured result of :func:`scan_holdout_leakage`."""

    clean: bool
    canary_leaks: tuple[str, ...]
    forbidden_field_leaks: tuple[str, ...]
    privacy_findings: tuple[CapsuleLeakageFinding, ...]
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "canary_leaks": list(self.canary_leaks),
            "forbidden_field_leaks": list(self.forbidden_field_leaks),
            "privacy_findings": [f.to_dict() for f in self.privacy_findings],
            "digest_sha256": self.digest_sha256,
        }


def _decode_b64_token(token: str) -> str | None:
    """Decode a single standard or URL-safe base64 token to UTF-8 text if valid."""
    stripped = token.strip().rstrip("=")
    if len(stripped) < 4 or len(stripped) % 4 == 1:
        return None
    padded = stripped + ("=" * ((4 - len(stripped) % 4) % 4))
    normalized = padded.replace("-", "+").replace("_", "/")
    try:
        raw = base64.b64decode(normalized.encode("ascii"), validate=True)
    except Exception:
        return None
    if not raw:
        return None
    return raw.decode("utf-8", errors="ignore")


def scan_holdout_leakage(
    payload: Any,
    holdout_canaries: Sequence[str] = (),
    *,
    forbidden_fields: Sequence[str] = _DEFAULT_HOLD_FORBIDDEN_FIELDS,
    check_privacy: bool = True,
    forbidden_slugs: Sequence[str] = (),
    forbidden_usernames: Sequence[str] = (),
) -> HoldoutLeakageReport:
    """Scan *payload* for holdout canaries (raw/case-insensitive/base64), forbidden keys, and privacy leaks."""
    try:
        digest = sha256_canonical(payload)
    except (TypeError, ValueError):
        digest = sha256_bytes(repr(payload).encode("utf-8", errors="replace"))

    canary_specs: list[tuple[str, str, str, str]] = []
    for raw_c in _normalize_str_tuple(holdout_canaries):
        c_bytes = raw_c.encode("utf-8")
        b64_std = base64.b64encode(c_bytes).decode("ascii").rstrip("=")
        b64_url = base64.urlsafe_b64encode(c_bytes).decode("ascii").rstrip("=")
        canary_specs.append((raw_c, raw_c.lower(), b64_std, b64_url))

    forbidden_field_set = {str(f).strip().lower() for f in forbidden_fields if str(f).strip()}
    canary_leaks: set[str] = set()
    forbidden_field_leaks: set[str] = set()

    def _scan_text(text: str, field_path: str) -> None:
        if not canary_specs or not text:
            return
        lowered = text.lower()
        decoded_texts: list[str] | None = None
        for raw_c, c_lower, b64_std, b64_url in canary_specs:
            if c_lower in lowered:
                canary_leaks.add(f"{field_path}:canary:{raw_c}")
                continue
            if (b64_std and b64_std in text) or (b64_url and b64_url in text):
                canary_leaks.add(f"{field_path}:canary_b64:{raw_c}")
                continue
            if decoded_texts is None:
                decoded_texts = []
                for match in _B64_TOKEN_RE.finditer(text):
                    decoded = _decode_b64_token(match.group(0))
                    if decoded:
                        decoded_texts.append(decoded.lower())
            if any(c_lower in dec for dec in decoded_texts):
                canary_leaks.add(f"{field_path}:canary_b64:{raw_c}")

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (bool, int, float)):
            return
        if isinstance(obj, str):
            _scan_text(obj, path)
            return
        if isinstance(obj, (bytes, bytearray)):
            _scan_text(bytes(obj).decode("utf-8", errors="replace"), path)
            return
        if isinstance(obj, Mapping):
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0])):
                k_str = str(k)
                child_path = f"{path}.{k_str}" if path != "$" else k_str
                if k_str.strip().lower() in forbidden_field_set:
                    forbidden_field_leaks.add(child_path)
                _scan_text(k_str, f"{child_path}<key>")
                _walk(v, child_path)
            return
        if isinstance(obj, (list, tuple, set, frozenset)):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")
            return
        _scan_text(str(obj), path)

    _walk(payload, "$")

    privacy_findings: tuple[CapsuleLeakageFinding, ...] = ()
    if check_privacy:
        privacy_report = scan_capsule_payload_zero_leakage(
            payload if isinstance(payload, Mapping) else {"payload": payload},
            forbidden_slugs=forbidden_slugs,
            forbidden_usernames=forbidden_usernames,
        )
        privacy_findings = privacy_report.findings

    canary_leaks_t = tuple(sorted(canary_leaks))
    forbidden_field_leaks_t = tuple(sorted(forbidden_field_leaks))
    return HoldoutLeakageReport(
        clean=(not canary_leaks_t) and (not forbidden_field_leaks_t) and (not privacy_findings),
        canary_leaks=canary_leaks_t,
        forbidden_field_leaks=forbidden_field_leaks_t,
        privacy_findings=privacy_findings,
        digest_sha256=digest,
    )


# ---------------------------------------------------------------------------
# 7. Experiential Anti-TDD_THEATER Oracle (Hard Privacy Rail enforced)
# ---------------------------------------------------------------------------

_SYNTHETIC_PRIVACY_MODE = "synthetic_local_only"
_FORBIDDEN_CAPTURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\.gh-capture\.(?:png|mp4)", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"']+", re.IGNORECASE),
    re.compile(r"/(?:Users|home)/[^/\s\"']+"),
)


def check_synthetic_privacy_rail(value: Any) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed allowlist check ensuring experiential payloads contain no real captures or local paths."""
    violations: list[str] = []

    def _scan(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (bool, int, float)):
            return
        if isinstance(obj, Path):
            _scan(str(obj), path)
            return
        if isinstance(obj, str):
            for pat in _FORBIDDEN_CAPTURE_PATTERNS:
                if pat.search(obj):
                    violations.append(f"forbidden_capture_or_local_path:{path}")
                    break
            return
        if isinstance(obj, Mapping):
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0])):
                child = f"{path}.{k}" if path else str(k)
                if not isinstance(k, str):
                    violations.append(f"unsupported_payload_key_type:{child}:{type(k).__name__}")
                else:
                    _scan(k, f"{child}<key>")
                _scan(v, child)
            return
        if isinstance(obj, (list, tuple, set, frozenset)):
            for idx, item in enumerate(obj):
                _scan(item, f"{path}[{idx}]")
            return
        # Fail closed on binary buffers (bytes/bytearray/memoryview) and arbitrary opaque objects.
        violations.append(f"unsupported_payload_type:{path}:{type(obj).__name__}")

    _scan(value, "payload")
    return len(violations) == 0, tuple(sorted(set(violations)))


@dataclass(frozen=True)
class ExperientialCheckResult:
    """Single runtime/UI experiential check result (zero raw screenshots or local paths)."""

    check_id: str
    surface: str
    passed: bool
    simulated: bool
    privacy_mode: str = _SYNTHETIC_PRIVACY_MODE
    evidence_digest: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "surface": self.surface,
            "passed": self.passed,
            "simulated": self.simulated,
            "privacy_mode": self.privacy_mode,
            "evidence_digest": self.evidence_digest,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TddTheaterOracleReceipt:
    """Receipt emitted by the experiential anti-TDD_THEATER oracle."""

    schema_version: str
    verdict: str
    tdd_theater_detected: bool
    theater_reasons: tuple[str, ...]
    calibration: CalibrationReceipt | None
    manifest_ok: bool
    simulated_count: int
    executed_count: int
    passed_count: int
    failed_count: int
    privacy_rail_ok: bool
    checks: tuple[ExperientialCheckResult, ...]
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "tdd_theater_detected": self.tdd_theater_detected,
            "theater_reasons": list(self.theater_reasons),
            "calibration": self.calibration.to_dict() if self.calibration is not None else None,
            "manifest_ok": self.manifest_ok,
            "simulated_count": self.simulated_count,
            "executed_count": self.executed_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "privacy_rail_ok": self.privacy_rail_ok,
            "checks": [c.to_dict() for c in self.checks],
            "receipt_digest": self.receipt_digest,
        }


def _redact_check_for_privacy(chk: ExperientialCheckResult) -> ExperientialCheckResult:
    """Strip potentially sensitive capture filenames/paths before hashing or serializing receipts."""
    cid_ok, _ = check_synthetic_privacy_rail(chk.check_id)
    surf_ok, _ = check_synthetic_privacy_rail(chk.surface)
    mode_ok, _ = check_synthetic_privacy_rail(chk.privacy_mode)
    return ExperientialCheckResult(
        check_id=chk.check_id if cid_ok else "<redacted>",
        surface=chk.surface if surf_ok else "<redacted>",
        passed=False,
        simulated=chk.simulated,
        privacy_mode=chk.privacy_mode if mode_ok else "<redacted>",
        evidence_digest=sha256_canonical({"redacted": True, "privacy_violation": True}),
        reason="redacted_privacy_violation",
    )


def _coerce_experiential_check(item: ExperientialCheckResult | Mapping[str, Any]) -> ExperientialCheckResult:
    if isinstance(item, ExperientialCheckResult):
        raw_passed: Any = item.passed
        raw_simulated: Any = item.simulated
        check_id = item.check_id
        surface = item.surface
        privacy_mode = item.privacy_mode
        evidence_raw = item.evidence_digest
        reason = item.reason
    else:
        raw_passed = item.get("passed", None)
        raw_simulated = item.get("simulated", None)
        check_id = str(item.get("check_id") or "check")
        surface = str(item.get("surface") or "ui_runtime")
        privacy_mode = str(item.get("privacy_mode") or _SYNTHETIC_PRIVACY_MODE)
        evidence_raw = item.get("evidence_digest") or ""
        reason = str(item.get("reason") or "")

    # Require explicit bools so strings like "false" or missing simulation flags never earn live PASS.
    malformed_notes: list[str] = []
    if type(raw_passed) is not bool:
        passed = False
        malformed_notes.append("malformed_passed_flag")
    else:
        passed = raw_passed
    if type(raw_simulated) is not bool:
        simulated = True
        passed = False
        malformed_notes.append("malformed_simulated_flag")
    else:
        simulated = raw_simulated
    if malformed_notes:
        note = ",".join(malformed_notes)
        reason = f"{note}:{reason}" if reason else note
    if not evidence_raw:
        evidence_raw = sha256_canonical(
            {
                "check_id": check_id,
                "surface": surface,
                "passed": passed,
                "simulated": simulated,
            }
        )
    return ExperientialCheckResult(
        check_id=check_id,
        surface=surface,
        passed=passed,
        simulated=simulated,
        privacy_mode=privacy_mode,
        evidence_digest=str(evidence_raw),
        reason=reason,
    )


def evaluate_experiential_tdd_theater_oracle(
    checks: Sequence[ExperientialCheckResult | Mapping[str, Any]],
    *,
    witness_fn: Callable[[Any], bool] | None = None,
    defect_mutant: Any = None,
    clean_impl: Any = None,
    manifest: EvaluatorManifest | None = None,
    require_live_execution: bool = True,
    declared_all_pass: bool = False,
) -> TddTheaterOracleReceipt:
    """Catch TDD_THEATER empirically using runtime/UI checks, witness calibration & Hard Privacy Rail."""
    raw_normalized = tuple(_coerce_experiential_check(c) for c in checks)
    theater_reasons: list[str] = []
    privacy_violations: list[str] = []
    sanitized_checks: list[ExperientialCheckResult] = []

    for chk in raw_normalized:
        mode_invalid = chk.privacy_mode != _SYNTHETIC_PRIVACY_MODE
        ok_rail, rail_reasons = check_synthetic_privacy_rail(chk.to_dict())
        if mode_invalid or not ok_rail:
            redacted = _redact_check_for_privacy(chk)
            safe_id = redacted.check_id
            if mode_invalid:
                privacy_violations.append(f"non_synthetic_privacy_mode:{safe_id}")
            if not ok_rail:
                privacy_violations.extend(f"{r}:{safe_id}" for r in rail_reasons)
            sanitized_checks.append(redacted)
        else:
            sanitized_checks.append(chk)
    normalized = tuple(sanitized_checks)

    manifest_ok = True
    if manifest is not None:
        m_res = verify_evaluator_manifest(manifest)
        manifest_ok = m_res.ok
        if not manifest_ok:
            theater_reasons.append("evaluator_manifest_tampered")

    calibration: CalibrationReceipt | None = None
    if witness_fn is not None:
        calibration = calibrate_witness("experiential_oracle_witness", witness_fn, defect_mutant, clean_impl)
        if not calibration.calibrated:
            theater_reasons.append(f"uncalibrated_witness:{calibration.reason}")

    simulated_count = sum(1 for c in normalized if c.simulated)
    executed_count = sum(1 for c in normalized if not c.simulated)
    passed_count = sum(1 for c in normalized if c.passed)
    failed_count = sum(1 for c in normalized if not c.passed)

    if not normalized and (require_live_execution or declared_all_pass):
        theater_reasons.append("no_experiential_checks_executed")
    elif normalized and executed_count == 0 and require_live_execution:
        theater_reasons.append("all_checks_simulated_no_real_execution")

    for chk in normalized:
        if not chk.passed:
            tag = "declared_pass_contradicted_by_runtime_check" if declared_all_pass else "experiential_check_failed"
            theater_reasons.append(f"{tag}:{chk.check_id}")

    privacy_rail_ok = len(privacy_violations) == 0
    if not privacy_rail_ok:
        verdict = "PRIVACY_VIOLATION"
        tdd_theater_detected = False
        all_reasons = tuple(sorted(set(privacy_violations + theater_reasons)))
    elif theater_reasons:
        verdict = "TDD_THEATER"
        tdd_theater_detected = True
        all_reasons = tuple(sorted(set(theater_reasons)))
    else:
        verdict = "PASS"
        tdd_theater_detected = False
        all_reasons = ()

    digest_payload = {
        "schema_version": "fractalpus.tdd_theater_oracle.v1",
        "verdict": verdict,
        "tdd_theater_detected": tdd_theater_detected,
        "theater_reasons": list(all_reasons),
        "manifest_ok": manifest_ok,
        "privacy_rail_ok": privacy_rail_ok,
        "simulated_count": simulated_count,
        "executed_count": executed_count,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "checks": [c.to_dict() for c in normalized],
    }
    return TddTheaterOracleReceipt(
        schema_version="fractalpus.tdd_theater_oracle.v1",
        verdict=verdict,
        tdd_theater_detected=tdd_theater_detected,
        theater_reasons=all_reasons,
        calibration=calibration,
        manifest_ok=manifest_ok,
        simulated_count=simulated_count,
        executed_count=executed_count,
        passed_count=passed_count,
        failed_count=failed_count,
        privacy_rail_ok=privacy_rail_ok,
        checks=normalized,
        receipt_digest=sha256_canonical(digest_payload),
    )


# ---------------------------------------------------------------------------
# Consequential-Intelligence Perturbation, 7-Noul Flattening & Restraint Gates
# ---------------------------------------------------------------------------


def audit_consequential_intelligence(
    subject_fn: Callable[[Any, Callable[[Any], dict[str, Any]] | None], Mapping[str, Any]],
    base_input: Any,
    *,
    scenarios: Sequence[str] = DEFAULT_PERTURBATION_SCENARIOS,
) -> PerturbationReport:
    """Run the universal consequential-intelligence perturbation gate via eval_firewall."""
    return run_perturbation_suite(subject_fn, base_input, scenarios=scenarios)


def check_flattening_realm(
    asked: str,
    plan: str,
    noul_verdicts: Mapping[str, Any],
    *,
    rulings: Sequence[str] = (),
) -> dict[str, Any]:
    """Build the 7-Noul Flattening Realm pack and apply Law 4 Three-Outcome Reduction."""
    pack = build_flattening_realm_pack(asked, plan, rulings=rulings)
    evaluation = evaluate_flattening_realm(noul_verdicts)
    return {
        "pack": pack,
        "evaluation": evaluation.to_dict(),
        "decision": evaluation.decision,
    }


def gate_intelligence_trigger(
    prev_digest: str | None,
    next_state: Any,
) -> tuple[bool, str, str]:
    """Apply the clock & entropy restraint firewall before invoking an intelligence judge."""
    return should_trigger_intelligence(prev_digest, next_state)


def credit_intervention_outcome(
    predicted_risk: float,
    intervention_taken: bool,
    final_outcome: str,
) -> dict[str, Any]:
    """Score intervention-aware learning credit (SS-31) via eval_firewall."""
    return score_intervention_outcome(predicted_risk, intervention_taken, final_outcome)


# ---------------------------------------------------------------------------
# Independent Blind Witness Grader (#2702) & 7-Noul Faculty Formation (#2699)
# ---------------------------------------------------------------------------


def run_blind_witness_grade(
    payload: Mapping[str, Any],
    judge_fn: Callable[[Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Grade observed artifact evidence against grounded expectations via eval_firewall."""
    return grade_blind_witness(payload, judge_fn)


def form_and_calibrate_faculty(
    family: str,
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
    *,
    subject_fn: Callable[[Any, Callable[[Any], dict[str, Any]] | None], Mapping[str, Any]] | None = None,
    base_input: Mapping[str, Any] | None = None,
) -> tuple[SevenNoulFaculty, FacultyCalibrationReceipt]:
    """Form a 7-Noul faculty from defect episodes and run Forge-Improves-Forge calibration."""
    faculty = form_seven_noul_faculty(family, episodes)
    receipt = calibrate_faculty(faculty, subject_fn=subject_fn, base_input=base_input)
    return faculty, receipt


def gather_sandboxed_specialist_evidence(
    repo_root: str | os.PathLike[str],
    question: str,
    *,
    hints: Mapping[str, Any] | None = None,
) -> EvidenceCapsule:
    """Gather read-only sandboxed repo evidence via ManagerLiaison for blind witness grading."""
    liaison = ManagerLiaison(repo_root)
    return liaison.investigate(question, hints=hints)
