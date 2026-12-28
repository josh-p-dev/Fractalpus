"""Pre-PR Proof & Assurance Reflex (Rev 49 Octopus-3 / Issue #2408).

Composes Fractalpus's 5 real proof organs into a single synchronous, fail-closed
pre-PR verification reflex with honest capability-ledger emission:

1. ``conformal_gate`` — Online ACI/CRC conformal calibration gate.
2. ``holdout_gate`` — Holdout contamination & forbidden leak-field gate.
3. ``eval_firewall`` — Benchmark leakage, canary, privacy, and evaluator tamper scan.
4. ``proof_verifier`` — Claim/evidence/AST/interval/NSVIF obligation verification.
5. ``proof_carrying_capsules`` — SHA-256 content-addressed proof capsule minting
   and tamper-evident bundle verification.

Pure Python 3.10+ standard library + internal ``fractalpus.*`` imports only.
``python -I`` compatible and Windows-safe (colons in ``sha256:`` IDs sanitized).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any
import uuid

from fractalpus.conformal_gate import (
    ConformalGate,
    compute_conformal_interval_checked,
)
from fractalpus.eval_firewall import (
    EvaluatorManifest,
    scan_capsule_payload_zero_leakage,
    scan_holdout_leakage,
    verify_evaluator_manifest,
)
from fractalpus.holdout_gate import (
    DEFAULT_HOLDOUT_PACK_PATH,
    FORBIDDEN_LEAK_FIELDS,
    check_holdout_contamination,
    load_holdout_pack_readonly,
    sanitize_tasks_for_candidate,
)
from fractalpus.octopus_reflexes.ledger import (
    build_decision_contract,
    evaluate_decision_effect,
)
from fractalpus.octopus_reflexes.paths import diff_paths, evidence_paths, repo_path
from fractalpus.proof_carrying_capsules import (
    ProofCarryingCapsule,
    _canonical_capsule_id,
    _canonical_json_bytes,
    build_proof_capsule,
)
from fractalpus.proof_verifier import (
    Interval,
    NSVIFConstraintChecker,
    scan_ast_safety_forbidden,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    emit_capability_ledger_event,
)

__all__ = [
    "EvaluatorManifest",
    "ProofReflexResult",
    "VerificationObligation",
    "run_pre_pr_proof_reflex",
    "scan_capsule_payload_zero_leakage",
    "scan_holdout_leakage",
    "validate_verification_obligation",
    "verify_evaluator_manifest",
    "verify_proof_capsule_bundle",
]

_REFLEX_KIND = "octopus_reflex"
_DEFAULT_LEDGER_REL = Path(".ops") / "capability_ledger.jsonl"
_DEFAULT_CAPSULE_DIR_REL = Path(".ops") / "proof_capsules"
_PUBLISHER_ID = "fractalpus.octopus_reflexes.proof_reflex"
_PROOF_CONSUMER_ID = "octopus_reflexes.proof_reflex.consumer"
_PROOF_ACTIVATION_MECHANISM = "pre_pr:fractalpus.octopus_reflexes.proof_reflex"

# Clean finite baseline calibration scores for default conformal gating.
_BASELINE_CALIBRATION_SCORES: tuple[float, ...] = (
    0.04,
    0.07,
    0.09,
    0.11,
    0.13,
    0.15,
    0.18,
    0.20,
    0.24,
    0.28,
)
_CORE_PATH_HINTS: tuple[str, ...] = (
    "security",
    "hooks/",
    "hook",
    "bus",
    "auth",
    "firewall",
    "holdout",
    "eval_firewall",
    "proof_carrying_capsules",
)
_PROTECTED_EVALUATOR_PATHS: tuple[str, ...] = (
    "benchmarks/frontier_holdout_pack.json",
)
_FAILED_CLAIM_STATUSES: frozenset[str] = frozenset(
    {"fail", "failed", "failure", "error", "rejected", "unverified", "invalid"}
)
_FORBIDDEN_DIFF_FIELD_RE = re.compile(
    r"(?i)(?:['\"])("
    + "|".join(re.escape(field) for field in sorted(FORBIDDEN_LEAK_FIELDS))
    + r")(?:['\"])\s*:"
)


def _utc_now_plus_days_iso(days: int = 30) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _sanitize_filename(capsule_id: str) -> str:
    """Make a content-addressed ID (e.g. ``sha256:<hex>``) safe for Windows paths."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(capsule_id).strip())
    return (cleaned or "capsule") + ".json"


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


_UNIFIED_FILE_HEADER_RE = re.compile(r"^(?:---|\+\+\+)\s+(?:a/|b/|/dev/null)")


def _extract_added_diff_lines(diff_text: str | None) -> list[str]:
    if not diff_text:
        return []
    added: list[str] = []
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if _UNIFIED_FILE_HEADER_RE.match(line):
            in_hunk = False
            continue
        if not in_hunk and (line.startswith("+++ ") or line.startswith("--- ")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
    return added


def _extract_changed_diff_lines(diff_text: str | None) -> list[str]:
    if not diff_text:
        return []
    changed: list[str] = []
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if _UNIFIED_FILE_HEADER_RE.match(line):
            in_hunk = False
            continue
        if not in_hunk and (line.startswith("+++ ") or line.startswith("--- ")):
            continue
        if line.startswith("+") or line.startswith("-"):
            changed.append(line[1:])
    return changed


_NORMALIZED_CORE_HINTS: frozenset[str] = frozenset(
    hint.strip("/").lower() for hint in _CORE_PATH_HINTS if hint.strip("/")
)


def _is_core_security_path(rel_path: str) -> bool:
    """Component-aware matcher for core/security paths (avoids substring false positives)."""
    norm = rel_path.replace("\\", "/").lstrip("./").lower()
    for seg in norm.split("/"):
        if not seg:
            continue
        stem = seg.rsplit(".", 1)[0] if "." in seg else seg
        if seg in _NORMALIZED_CORE_HINTS or stem in _NORMALIZED_CORE_HINTS:
            return True
        tokens = [tok for tok in re.split(r"[_-]+", stem) if tok]
        if any(tok in _NORMALIZED_CORE_HINTS for tok in tokens):
            return True
    return False


def _derive_diff_nonconformity_score(
    rel_paths: Sequence[str],
    diff_text: str | None,
) -> float:
    """Derive an uncalibrated diff nonconformity score in ``[0.0, 1.0]``.

    Calibrated against the baseline conformal threshold (``q_hat = 0.28``):
    - Benign small non-core diffs (e.g. 1-3 files, <= 80 changed lines) remain
      below ``0.28`` and pass without escalation.
    - Risky diffs touching core/security paths (``_CORE_PATH_HINTS``), large
      multi-file changes, or high line churn cleanly exceed ``0.28`` and
      escalate instead of being rubber-stamped.
    """
    n_files = len(rel_paths)
    n_lines = len(_extract_changed_diff_lines(diff_text))
    n_core = sum(1 for p in rel_paths if _is_core_security_path(p))
    core_weight = (0.22 + 0.08 * (n_core - 1)) if n_core > 0 else 0.0
    raw_score = 0.05 + 0.025 * n_files + 0.0012 * n_lines + core_weight
    return round(min(1.0, max(0.0, raw_score)), 4)


def _resolve_risk_tier(rel_paths: Sequence[str]) -> str:
    for p in rel_paths:
        if _is_core_security_path(p):
            return "core_bus_hooks_security"
    return "unit_fix"


def _emit_organ_events(
    ledger_path: Path,
    *,
    capability_id: str,
    execution_id: str,
    invoked_detail: dict[str, Any],
    effective_detail: dict[str, Any],
    collector: list[dict[str, Any]] | None = None,
) -> None:
    decision_contract = build_decision_contract(
        organ=capability_id,
        consumer_id=_PROOF_CONSUMER_ID,
        activation_mechanism=_PROOF_ACTIVATION_MECHANISM,
        default_on=True,
        provenance=PROVENANCE_LIVE,
    )

    inv_detail = dict(invoked_detail)
    inv_detail.setdefault("identified_consumer", _PROOF_CONSUMER_ID)
    inv_detail.setdefault("activation_mechanism", _PROOF_ACTIVATION_MECHANISM)
    inv_detail.setdefault("default_on", True)
    inv_detail["decision_contract"] = decision_contract
    inv_effect = evaluate_decision_effect(
        organ=capability_id,
        state="invoked",
        execution_id=execution_id,
        decision_contract=decision_contract,
        behavioral_delta={"changed": False},
        detail=inv_detail,
        provenance=PROVENANCE_LIVE,
    )
    inv_detail["decision_effect"] = inv_effect
    inv_detail["decision_effect_state"] = "INVOKED"
    inv_detail["operational_credit"] = 0.0

    invoked = emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="invoked",
        kind=_REFLEX_KIND,
        detail=inv_detail,
        execution_id=execution_id,
        provenance=PROVENANCE_LIVE,
    )

    eff_detail = dict(effective_detail)
    gate_passed = eff_detail.get("passed")
    if gate_passed is None:
        gate_passed = eff_detail.get("approved")
    if gate_passed is None:
        gate_passed = eff_detail.get("valid")
    behavioral_delta: dict[str, Any] = {
        "changed": True,
        "receipt_id": f"{execution_id}:{capability_id}:effective",
        "provenance": PROVENANCE_LIVE,
    }
    if gate_passed is not None:
        behavioral_delta["gate_passed"] = gate_passed
    if gate_passed is False:
        behavioral_delta["decision_changed"] = True
    eff_detail.setdefault("identified_consumer", _PROOF_CONSUMER_ID)
    eff_detail.setdefault("activation_mechanism", _PROOF_ACTIVATION_MECHANISM)
    eff_detail.setdefault("default_on", True)
    eff_detail["behavioral_delta"] = behavioral_delta
    eff_detail["decision_contract"] = decision_contract
    eff_effect = evaluate_decision_effect(
        organ=capability_id,
        state="effective",
        execution_id=execution_id,
        decision_contract=decision_contract,
        behavioral_delta=behavioral_delta,
        detail=eff_detail,
        provenance=PROVENANCE_LIVE,
    )
    eff_state = eff_effect["effective_state"]
    eff_detail["decision_effect"] = eff_effect
    eff_detail["decision_effect_state"] = eff_state
    eff_detail["operational_credit"] = 1.0 if eff_state == "EFFECTIVE" else 0.0

    effective = emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="effective",
        kind=_REFLEX_KIND,
        detail=eff_detail,
        execution_id=execution_id,
        parent_event_id=invoked["event_id"],
        provenance=PROVENANCE_LIVE,
    )
    if collector is not None:
        collector.append(invoked)
        collector.append(effective)


def _find_forbidden_field_keys(
    payload: Any,
    *,
    path: str = "$",
) -> list[str]:
    hits: list[str] = []
    if isinstance(payload, Mapping):
        for k, v in sorted(payload.items(), key=lambda kv: str(kv[0])):
            k_str = str(k)
            child = f"{path}.{k_str}" if path != "$" else k_str
            if k_str.strip().lower() in FORBIDDEN_LEAK_FIELDS:
                hits.append(child)
            hits.extend(_find_forbidden_field_keys(v, path=child))
    elif isinstance(payload, (list, tuple, set, frozenset)):
        for idx, item in enumerate(payload):
            hits.extend(_find_forbidden_field_keys(item, path=f"{path}[{idx}]"))
    return hits


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_REQUIRED_OBLIGATION_FIELDS: tuple[str, ...] = (
    "claim", "base_sha", "head_sha", "failure_fingerprint", "reproduction_command", "oracle",
)
_TRIVIAL_REPRO_CMD_RE = re.compile(
    r"^\s*(?:true|:|exit\s+0|echo\b.*|python3?\s+-c\s+[\"']?(?:pass)?[\"']?)\s*$", re.IGNORECASE
)
_HOLLOW_ORACLE_VALUES: frozenset[str] = frozenset({"ok", "pass", "passed", "true", "none", "n/a", "tbd", "todo"})


@dataclass(frozen=True)
class VerificationObligation:
    """Block-authoritative verification obligation (T12) rejecting hollow evidence."""

    claim: str
    base_sha: str
    head_sha: str
    failure_fingerprint: str
    reproduction_command: str
    oracle: str
    executed: bool = False
    reproduced_on_base: bool = False
    verified_on_head: bool = False
    modeled_only: bool = False
    exit_code_base: int | None = None
    exit_code_head: int | None = None
    golden_vectors: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim, "base_sha": self.base_sha, "head_sha": self.head_sha,
            "failure_fingerprint": self.failure_fingerprint, "reproduction_command": self.reproduction_command,
            "oracle": self.oracle, "executed": self.executed, "reproduced_on_base": self.reproduced_on_base,
            "verified_on_head": self.verified_on_head, "modeled_only": self.modeled_only,
            "exit_code_base": self.exit_code_base, "exit_code_head": self.exit_code_head,
            "golden_vectors": [dict(gv) for gv in self.golden_vectors],
        }


def validate_verification_obligation(raw: Any) -> tuple[bool, list[str], VerificationObligation | None]:
    """Validate a ``VerificationObligation`` (T12), failing closed on hollow evidence."""
    if not isinstance(raw, Mapping) or not raw:
        return False, ["obligation_empty_or_not_mapping"], None
    reasons: list[str] = []
    values: dict[str, str] = {}
    for key in _REQUIRED_OBLIGATION_FIELDS:
        val = raw.get(key)
        values[key] = val.strip() if isinstance(val, str) and val.strip() else ""
        if not values[key]:
            reasons.append(f"missing_required_field:{key}")
    if values["base_sha"] and not _HEX_SHA_RE.match(values["base_sha"]):
        reasons.append("invalid_base_sha")
    if values["head_sha"] and not _HEX_SHA_RE.match(values["head_sha"]):
        reasons.append("invalid_head_sha")
    if values["base_sha"] and values["head_sha"] and values["base_sha"].lower() == values["head_sha"].lower():
        reasons.append("base_and_head_sha_identical")
    if values["reproduction_command"] and _TRIVIAL_REPRO_CMD_RE.match(values["reproduction_command"]):
        reasons.append("trivial_reproduction_command")
    if values["oracle"] and values["oracle"].lower() in _HOLLOW_ORACLE_VALUES:
        reasons.append("hollow_oracle")
    raw_modeled = raw.get("modeled_only")
    if raw_modeled is not None and not isinstance(raw_modeled, bool):
        reasons.append("invalid_modeled_only_type")
    modeled_only = raw_modeled is True
    executed = raw.get("executed") is True
    reproduced_on_base = raw.get("reproduced_on_base") is True
    verified_on_head = raw.get("verified_on_head") is True
    raw_eb, raw_eh = raw.get("exit_code_base"), raw.get("exit_code_head")
    valid_eb = isinstance(raw_eb, int) and not isinstance(raw_eb, bool)
    valid_eh = isinstance(raw_eh, int) and not isinstance(raw_eh, bool)
    if raw_eb is not None and not valid_eb:
        reasons.append("invalid_exit_code_base_type")
    if raw_eh is not None and not valid_eh:
        reasons.append("invalid_exit_code_head_type")
    exit_base = raw_eb if valid_eb else None
    exit_head = raw_eh if valid_eh else None
    if modeled_only or not executed:
        reasons.append("unexecuted_or_modeled_evidence")
    if not reproduced_on_base or exit_base is None or exit_base == 0:
        reasons.append("not_reproduced_on_base")
    if not verified_on_head or exit_head is None or exit_head != 0:
        reasons.append("not_verified_on_head")
    if reasons:
        return False, reasons, None
    raw_gvs = raw.get("golden_vectors")
    gvs = tuple(dict(gv) for gv in raw_gvs if isinstance(gv, Mapping)) if isinstance(raw_gvs, Sequence) and not isinstance(raw_gvs, (str, bytes)) else ()
    return True, [], VerificationObligation(
        claim=values["claim"], base_sha=values["base_sha"], head_sha=values["head_sha"],
        failure_fingerprint=values["failure_fingerprint"], reproduction_command=values["reproduction_command"],
        oracle=values["oracle"], executed=executed, reproduced_on_base=reproduced_on_base,
        verified_on_head=verified_on_head, modeled_only=modeled_only,
        exit_code_base=exit_base, exit_code_head=exit_head, golden_vectors=gvs,
    )


@dataclass(frozen=True)
class ProofReflexResult:
    """Structured result returned by :func:`run_pre_pr_proof_reflex`."""

    passed: bool
    elapsed_ms: float
    conformal_gate: dict[str, Any]
    holdout_gate: dict[str, Any]
    eval_firewall: dict[str, Any]
    proof_verifier: dict[str, Any]
    proof_capsule: dict[str, Any]
    capsule_path: str | None
    capsule_sha256: str
    failures: list[str]
    ledger_events: list[dict[str, Any]]
    verification_tier: str = "tier_1_blood_proof"
    verification_obligations: dict[str, Any] = field(default_factory=dict)
    bon_mav: dict[str, Any] | None = None
    native_quality_gates: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "elapsed_ms": float(self.elapsed_ms),
            "conformal_gate": dict(self.conformal_gate),
            "holdout_gate": dict(self.holdout_gate),
            "eval_firewall": dict(self.eval_firewall),
            "proof_verifier": dict(self.proof_verifier),
            "proof_capsule": dict(self.proof_capsule),
            "capsule_path": self.capsule_path,
            "capsule_sha256": str(self.capsule_sha256),
            "failures": list(self.failures),
            "ledger_events": list(self.ledger_events),
            "verification_tier": self.verification_tier,
            "verification_obligations": dict(self.verification_obligations),
            "bon_mav": dict(self.bon_mav) if self.bon_mav is not None else None,
            "native_quality_gates": dict(self.native_quality_gates),
        }


def _run_conformal_organ(
    *,
    scores: Sequence[float] | None,
    rel_paths: Sequence[str],
    diff_text: str | None,
    conformal_gate: ConformalGate | None = None,
    brier_ece: float | None = None,
    scar_proximity: float = 0.0,
    repo_root: Path | None = None,
    ledger_path: Path | None = None,
    use_native_quality_gates: bool = True,
    holdout_ids: Sequence[str] = (),
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    tier = _resolve_risk_tier(rel_paths)
    gate = conformal_gate if conformal_gate is not None else ConformalGate(alpha_target=0.10, n_min=10)

    has_invalid = False
    finite_scores: list[float] = []
    if scores is not None:
        for raw in scores:
            if _is_finite_number(raw):
                finite_scores.append(float(raw))
            else:
                has_invalid = True

    if conformal_gate is not None:
        if has_invalid:
            eval_score = math.nan
        elif finite_scores:
            eval_score = finite_scores[-1]
        else:
            eval_score = _derive_diff_nonconformity_score(rel_paths, diff_text)
        decision = gate.evaluate(tier, eval_score)
    elif has_invalid:
        for base_score in _BASELINE_CALIBRATION_SCORES:
            gate.update(tier, base_score, is_error=False)
        eval_score = math.nan
        decision = gate.evaluate(tier, eval_score)
    elif scores is not None and len(finite_scores) >= gate.n_min + 1:
        eval_score = finite_scores[-1]
        for s in finite_scores[:-1]:
            gate.update(tier, s, is_error=(s > 0.5))
        decision = gate.evaluate(tier, eval_score)
    elif scores is not None and len(finite_scores) > 0:
        for base_score in _BASELINE_CALIBRATION_SCORES:
            gate.update(tier, base_score, is_error=False)
        eval_score = max(finite_scores)
        decision = gate.evaluate(tier, eval_score)
    else:
        for base_score in _BASELINE_CALIBRATION_SCORES:
            gate.update(tier, base_score, is_error=False)
        eval_score = _derive_diff_nonconformity_score(rel_paths, diff_text)
        decision = gate.evaluate(tier, eval_score)

    calib_residuals = list(gate._get_tier(tier).scores)
    ladder = gate.select_verification_tier(
        tier, eval_score, brier_ece=brier_ece, scar_proximity=scar_proximity,
    )
    native_gate: dict[str, Any] = {}
    if use_native_quality_gates and repo_root is not None:
        native_gate = compute_conformal_interval_checked(
            calib_residuals, float(decision.alpha), 0.0,
            float(eval_score) if _is_finite_number(eval_score) else math.nan,
            holdout_ids=holdout_ids, train_ids=rel_paths,
            repo_root=repo_root, ledger_path=ledger_path,
        )

    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    eval_score_out: float | None = (
        float(decision.nonconformity_score)
        if _is_finite_number(decision.nonconformity_score)
        else None
    )
    measured_chars = (
        len(diff_text or "")
        + sum(len(p) for p in rel_paths)
        + len(json.dumps(list(finite_scores)))
    )
    return {
        "passed": not decision.should_escalate,
        "should_escalate": bool(decision.should_escalate),
        "risk_tier": decision.risk_tier,
        "threshold": float(decision.threshold) if decision.threshold is not None else None,
        "alpha": float(decision.alpha),
        "n_samples": int(decision.n_samples),
        "escalation_reason": decision.escalation_reason,
        "evaluated_score": eval_score_out,
        "invalid_score_seen": has_invalid,
        "verification_tier": ladder.tier,
        "ladder_decision": ladder.to_dict(),
        "native_quality_gate": native_gate,
        "_gate_obj": gate,
        "ms": ms,
        "tokens_saved_est": max(0, measured_chars // 4),
    }


def _run_holdout_organ(
    *,
    repo_root: Path,
    holdout_samples: Sequence[Mapping[str, Any]] | None,
    rel_paths: Sequence[str],
    diff_text: str | None,
    claims: Sequence[Mapping[str, Any]] | None,
    evidence_artifacts: Mapping[str, Any] | None,
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    holdout_source = "caller_samples"
    holdout_tasks: list[dict[str, Any]] = []
    if holdout_samples is not None:
        holdout_tasks = [dict(s) for s in holdout_samples if isinstance(s, Mapping)]
    else:
        default_pack = repo_path(repo_root, DEFAULT_HOLDOUT_PACK_PATH)
        if default_pack.is_file():
            try:
                loaded_tasks, _sha = load_holdout_pack_readonly(default_pack)
                holdout_tasks = loaded_tasks
                holdout_source = DEFAULT_HOLDOUT_PACK_PATH.as_posix()
            except Exception:
                holdout_source = "default_pack_unreadable"
        else:
            holdout_source = "none"

    sanitized_tasks = sanitize_tasks_for_candidate(holdout_tasks)

    scan_payload: dict[str, Any] = {
        "changed_files": list(rel_paths),
        "diff_text": diff_text or "",
        "claims": list(claims) if claims else [],
        "evidence_artifacts": dict(evidence_artifacts) if evidence_artifacts else {},
    }
    contamination_matches = check_holdout_contamination(scan_payload, holdout_tasks)

    forbidden_field_leaks: list[str] = []
    if claims:
        forbidden_field_leaks.extend(_find_forbidden_field_keys(list(claims), path="$.claims"))
    if evidence_artifacts:
        forbidden_field_leaks.extend(
            _find_forbidden_field_keys(dict(evidence_artifacts), path="$.evidence_artifacts")
        )
    added_lines = _extract_added_diff_lines(diff_text)
    for idx, line in enumerate(added_lines):
        match = _FORBIDDEN_DIFF_FIELD_RE.search(line)
        if match:
            forbidden_field_leaks.append(f"$.diff_added[{idx}].{match.group(1)}")

    # Also detect explicit sample failures when holdout_samples carry strict boolean passed=False.
    failed_sample_ids: list[str] = []
    for idx, sample in enumerate(holdout_tasks):
        if sample.get("passed") is False:
            failed_sample_ids.append(str(sample.get("id", f"sample_{idx}")))

    forbidden_field_leaks = sorted(set(forbidden_field_leaks))
    passed = (
        len(contamination_matches) == 0
        and len(forbidden_field_leaks) == 0
        and len(failed_sample_ids) == 0
    )
    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    measured_chars = len(json.dumps(scan_payload, default=str)) + len(
        json.dumps(holdout_tasks, default=str)
    )
    return {
        "passed": passed,
        "holdout_source": holdout_source,
        "samples_checked": len(holdout_tasks),
        "sanitized_sample_count": len(sanitized_tasks),
        "contamination_matches": contamination_matches,
        "forbidden_field_leaks": forbidden_field_leaks,
        "failed_sample_ids": failed_sample_ids,
        "ms": ms,
        "tokens_saved_est": max(0, measured_chars // 4),
    }


def _run_eval_firewall_organ(
    *,
    holdout_samples: Sequence[Mapping[str, Any]] | None,
    rel_paths: Sequence[str],
    diff_text: str | None,
    claims: Sequence[Mapping[str, Any]] | None,
    evidence_artifacts: Mapping[str, Any] | None,
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()

    canaries: list[str] = []
    if holdout_samples:
        for sample in holdout_samples:
            if not isinstance(sample, Mapping):
                continue
            for key in ("canary_hash", "contamination_canary", "witness_solution"):
                val = sample.get(key)
                if isinstance(val, str) and val.strip():
                    canaries.append(val.strip())

    # Scan structured content and diff text (using relative paths only, never local drive roots).
    added_lines = _extract_added_diff_lines(diff_text)
    payload_to_scan: dict[str, Any] = {
        "changed_files": list(rel_paths),
        "diff_text": diff_text or "",
        "claims": list(claims) if claims else [],
        "evidence_artifacts": dict(evidence_artifacts) if evidence_artifacts else {},
    }
    leakage_report = scan_holdout_leakage(
        payload_to_scan,
        holdout_canaries=canaries,
        check_privacy=True,
    )

    extra_forbidden_fields: list[str] = []
    for idx, line in enumerate(added_lines):
        match = _FORBIDDEN_DIFF_FIELD_RE.search(line)
        if match:
            extra_forbidden_fields.append(f"$.diff_added[{idx}].{match.group(1)}")

    # Detect tampering against protected evaluator/holdout files or evaluator manifest.
    evaluator_tamper_findings: list[str] = []
    for rel_path in rel_paths:
        low = rel_path.lower()
        for protected in _PROTECTED_EVALUATOR_PATHS:
            if low == protected or low.endswith("/" + protected):
                evaluator_tamper_findings.append(f"protected_file_modified:{rel_path}")

    manifest_verified: bool | None = None
    if evidence_artifacts and isinstance(evidence_artifacts.get("evaluator_manifest"), Mapping):
        try:
            manifest = EvaluatorManifest.from_dict(evidence_artifacts["evaluator_manifest"])
            ver = verify_evaluator_manifest(manifest)
            manifest_verified = bool(ver.ok)
            if not ver.ok:
                evaluator_tamper_findings.extend(ver.reasons)
        except Exception as exc:
            manifest_verified = False
            evaluator_tamper_findings.append(f"manifest_invalid:{exc}")

    all_forbidden_fields = sorted(
        set(leakage_report.forbidden_field_leaks) | set(extra_forbidden_fields)
    )
    privacy_finding_dicts = [f.to_dict() for f in leakage_report.privacy_findings]
    canary_leaks = list(leakage_report.canary_leaks)

    passed = (
        len(canary_leaks) == 0
        and len(all_forbidden_fields) == 0
        and len(privacy_finding_dicts) == 0
        and len(evaluator_tamper_findings) == 0
    )
    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    measured_chars = len(json.dumps(payload_to_scan, default=str))
    return {
        "passed": passed,
        "canary_leaks": canary_leaks,
        "forbidden_field_leaks": all_forbidden_fields,
        "privacy_findings": privacy_finding_dicts,
        "evaluator_tamper_findings": evaluator_tamper_findings,
        "manifest_verified": manifest_verified,
        "digest_sha256": leakage_report.digest_sha256,
        "ms": ms,
        "tokens_saved_est": max(0, measured_chars // 4),
    }


def _verify_single_claim(
    idx: int,
    claim: Mapping[str, Any],
    *,
    repo_root: Path,
    evidence_artifacts: Mapping[str, Any],
) -> tuple[bool, str]:
    claim_id = str(claim.get("claim_id") or claim.get("id") or f"claim_{idx}")

    if claim.get("verified") is False:
        return (False, f"{claim_id}:explicitly_unverified")

    raw_status = claim.get("status")
    if isinstance(raw_status, str) and raw_status.strip().lower() in _FAILED_CLAIM_STATUSES:
        return (False, f"{claim_id}:status_{raw_status.strip().lower()}")

    evidence_key = claim.get("evidence_key") or claim.get("artifact")
    if evidence_key is not None:
        ev_key = str(evidence_key)
        if ev_key not in evidence_artifacts:
            return (False, f"{claim_id}:missing_evidence:{ev_key}")
        ev_val = evidence_artifacts[ev_key]
        evidence_file = None
        if isinstance(ev_val, Mapping) and "path" in ev_val:
            evidence_file = repo_path(repo_root, ev_val["path"])
            if not evidence_file.is_file():
                return (False, f"{claim_id}:missing_evidence:{ev_key}")
        expected_sha = claim.get("expected_sha256") or claim.get("sha256")
        if expected_sha is not None:
            exp_hex = str(expected_sha).strip().lower()
            if evidence_file is not None:
                actual_hex = _sha256_file(evidence_file)
            elif isinstance(ev_val, str):
                actual_hex = hashlib.sha256(ev_val.encode("utf-8")).hexdigest()
            elif isinstance(ev_val, (bytes, bytearray)):
                actual_hex = hashlib.sha256(bytes(ev_val)).hexdigest()
            else:
                actual_hex = _sha256_canonical(ev_val)
            if actual_hex.lower() != exp_hex:
                return (False, f"{claim_id}:sha256_mismatch:{ev_key}")

    ast_src = claim.get("ast_source") or claim.get("python_source")
    if isinstance(ast_src, str) and ast_src.strip():
        ast_ok, forbidden = scan_ast_safety_forbidden(ast_src)
        if not ast_ok:
            return (False, f"{claim_id}:forbidden_ast:{','.join(forbidden)}")

    raw_interval = claim.get("interval")
    if isinstance(raw_interval, Mapping):
        try:
            lo = float(raw_interval["lo"])
            hi = float(raw_interval["hi"])
        except Exception:
            return (False, f"{claim_id}:invalid_interval")
        iv = Interval(lo, hi)
        if iv.is_bottom() or not math.isfinite(iv.lo) or not math.isfinite(iv.hi):
            return (False, f"{claim_id}:unbounded_or_empty_interval")
        if claim.get("must_exclude_zero") is True and iv.overlaps_zero():
            return (False, f"{claim_id}:interval_overlaps_zero")

    return (True, f"{claim_id}:verified")


def _run_proof_verifier_organ(
    *,
    repo_root: Path,
    rel_paths: Sequence[str],
    claims: Sequence[Mapping[str, Any]] | None,
    evidence_artifacts: Mapping[str, Any] | None,
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    ev_map = dict(evidence_artifacts) if evidence_artifacts else {}
    claim_list = [dict(c) for c in claims if isinstance(c, Mapping)] if claims else []

    verified_count = 0
    failed_claims: list[str] = []
    for idx, claim in enumerate(claim_list):
        ok, detail = _verify_single_claim(
            idx,
            claim,
            repo_root=repo_root,
            evidence_artifacts=ev_map,
        )
        if ok:
            verified_count += 1
        else:
            failed_claims.append(detail)

    nsvif_context: dict[str, Any] = {"touched_paths": list(rel_paths)}
    for key in ("file_ownership", "models", "models_used", "budget", "budget_remaining"):
        if key in ev_map:
            nsvif_context[key] = ev_map[key]
    nsvif_report = NSVIFConstraintChecker().check(nsvif_context)
    nsvif_violations = [v.detail for v in nsvif_report.violations]

    passed = len(failed_claims) == 0 and nsvif_report.passed
    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    measured_chars = (
        len(json.dumps(claim_list, default=str))
        + len(json.dumps(ev_map, default=str))
        + sum(len(p) for p in rel_paths)
    )
    return {
        "passed": passed,
        "claims_total": len(claim_list),
        "claims_verified": verified_count,
        "claims_failed": len(failed_claims),
        "failed_claims": failed_claims,
        "nsvif_passed": bool(nsvif_report.passed),
        "nsvif_checked_count": int(nsvif_report.checked_count),
        "nsvif_violations": nsvif_violations,
        "ms": ms,
        "tokens_saved_est": max(0, measured_chars // 4),
    }


def _build_capsule_summary_primitives(
    *,
    conformal_res: Mapping[str, Any],
    holdout_res: Mapping[str, Any],
    firewall_res: Mapping[str, Any],
    verifier_res: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build clean, privacy-safe summary entries stored inside the proof capsule."""
    return [
        {
            "primitive_id": "proof_reflex.conformal_gate",
            "passed": bool(conformal_res["passed"]),
            "should_escalate": bool(conformal_res["should_escalate"]),
            "risk_tier": str(conformal_res["risk_tier"]),
            "escalation_reason": str(conformal_res["escalation_reason"]),
            "n_samples": int(conformal_res["n_samples"]),
        },
        {
            "primitive_id": "proof_reflex.holdout_gate",
            "passed": bool(holdout_res["passed"]),
            "samples_checked": int(holdout_res["samples_checked"]),
            "contamination_count": len(holdout_res["contamination_matches"]),
            "forbidden_field_count": len(holdout_res["forbidden_field_leaks"]),
        },
        {
            "primitive_id": "proof_reflex.eval_firewall",
            "passed": bool(firewall_res["passed"]),
            "canary_leak_count": len(firewall_res["canary_leaks"]),
            "forbidden_field_count": len(firewall_res["forbidden_field_leaks"]),
            "tamper_count": len(firewall_res["evaluator_tamper_findings"]),
        },
        {
            "primitive_id": "proof_reflex.proof_verifier",
            "passed": bool(verifier_res["passed"]),
            "claims_total": int(verifier_res["claims_total"]),
            "claims_verified": int(verifier_res["claims_verified"]),
            "claims_failed": int(verifier_res["claims_failed"]),
            "nsvif_passed": bool(verifier_res["nsvif_passed"]),
        },
    ]


def _bundle_bytes(payload: dict[str, Any]) -> bytes:
    """The single on-disk encoding minted by this reflex, including its final LF."""
    return (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")


def verify_proof_capsule_bundle(
    *,
    capsule_path: Path | str | None = None,
    capsule_payload: dict[str, Any] | None = None,
    expected_file_sha256: str | None = None,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Verify a SHA-256 content-addressed proof capsule bundle (fail-closed).

    Check this reflex's unsigned envelope and exact on-disk encoding. Supply the
    mint receipt's ``bundle_file_sha256`` to also pin the file to a specific mint.
    """
    t0 = time.perf_counter_ns()
    exec_id = execution_id or uuid.uuid4().hex
    errors: list[str] = []
    file_sha256: str | None = None
    raw_bytes: bytes | None = None
    data: dict[str, Any] | None = None

    if capsule_path is None and capsule_payload is None:
        errors.append("missing_capsule_input")
        result = {
            "valid": False,
            "verified": False,
            "passed": False,
            "capsule_id": "",
            "capsule_sha256": "",
            "expected_sha256": "",
            "file_sha256": None,
            "reason": "missing_capsule_input",
            "errors": errors,
        }
    else:
        if capsule_path is not None:
            target = Path(capsule_path)
            if not target.is_file():
                errors.append(f"capsule_file_not_found:{target.name}")
            else:
                try:
                    raw_bytes = target.read_bytes()
                    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                    if not isinstance(parsed, dict):
                        errors.append("capsule_json_not_object")
                    else:
                        data = parsed
                except (OSError, ValueError, RecursionError) as exc:
                    errors.append(f"capsule_read_or_parse_error:{type(exc).__name__}")
        elif isinstance(capsule_payload, Mapping):
            data = dict(capsule_payload)
        else:
            errors.append("capsule_payload_not_mapping")

        capsule_id = ""
        capsule_sha256 = ""
        expected_sha256 = ""

        if data is not None:
            try:
                capsule = ProofCarryingCapsule.from_dict(data)
                canonical = capsule.to_dict()
                # from_dict tolerates missing/extra fields. The body hash also
                # excludes signature, which this reflex always mints as null.
                if data != canonical or capsule.signature is not None:
                    errors.append("unexpected_capsule_fields")
                capsule_id = capsule.capsule_id
                capsule_sha256 = capsule_id.removeprefix("sha256:")
                expected_id = _canonical_capsule_id(capsule.canonical_body())
                expected_sha256 = expected_id.removeprefix("sha256:")
                if capsule_id != expected_id:
                    errors.append("capsule_digest_mismatch")
                if raw_bytes is not None and raw_bytes != _bundle_bytes(canonical):
                    errors.append("noncanonical_capsule_bytes")
            except (KeyError, TypeError, ValueError, RecursionError) as exc:
                errors.append(f"malformed_capsule:{type(exc).__name__}")

        if expected_file_sha256 is not None and file_sha256 != expected_file_sha256:
            errors.append("mint_receipt_digest_mismatch")

        valid = len(errors) == 0
        reason = "verified" if valid else errors[0]
        result = {
            "valid": valid,
            "verified": valid,
            "passed": valid,
            "capsule_id": capsule_id,
            "capsule_sha256": capsule_sha256,
            "expected_sha256": expected_sha256,
            "file_sha256": file_sha256,
            "reason": reason,
            "errors": errors,
        }

    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    if ledger_path is not None:
        measured_bytes = (
            len(raw_bytes)
            if raw_bytes is not None
            else (len(_canonical_json_bytes(data)) if data is not None else 0)
        )
        _emit_organ_events(
            Path(ledger_path),
            capability_id="proof_carrying_capsules",
            execution_id=exec_id,
            invoked_detail={"op": "verify_proof_capsule_bundle", "ms": ms},
            effective_detail={
                "op": "verify_proof_capsule_bundle",
                "valid": result["valid"],
                "passed": result["passed"],
                "reason": result["reason"],
                "capsule_sha256": result["capsule_sha256"],
                "ms": ms,
                "tokens_saved_est": max(0, measured_bytes // 4),
            },
        )
    return result


def run_pre_pr_proof_reflex(
    *,
    repo_root: Path | str,
    changed_files: list[str | Path] | None = None,
    diff_text: str | None = None,
    scores: list[float] | None = None,
    holdout_samples: list[dict[str, Any]] | None = None,
    claims: list[dict[str, Any]] | None = None,
    evidence_artifacts: dict[str, Any] | None = None,
    capsule_out_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
    conformal_gate: ConformalGate | None = None,
    brier_ece: float | None = None,
    scar_proximity: float = 0.0,
    verification_obligations: Sequence[Mapping[str, Any]] | None = None,
    require_obligations: bool = False,
    run_bon_mav: bool | None = None,
    astra_receipt: Mapping[str, Any] | None = None,
    use_native_quality_gates: bool = True,
) -> ProofReflexResult:
    """Run all 5 pre-PR proof & assurance organs and emit honest capability-ledger events."""
    t_start = time.perf_counter_ns()
    root = Path(repo_root).resolve()
    resolved_ledger = repo_path(root, ledger_path or _DEFAULT_LEDGER_REL)
    out_dir = repo_path(root, capsule_out_dir or _DEFAULT_CAPSULE_DIR_REL)
    exec_id = execution_id or uuid.uuid4().hex
    for target in evidence_paths(evidence_artifacts):
        repo_path(root, target)
    rel_paths = list(dict.fromkeys(
        repo_path(root, item).relative_to(root).as_posix()
        for item in [*(changed_files or []), *diff_paths(diff_text or "")]
    ))
    ledger_events: list[dict[str, Any]] = []
    failures: list[str] = []

    # 1. conformal_gate (+ risk-adaptive ladder & optional native quality-gates)
    holdout_ids = [
        str(s["id"]) for s in (holdout_samples or ()) if isinstance(s, Mapping) and s.get("id")
    ]
    conformal_res = _run_conformal_organ(
        scores=scores,
        rel_paths=rel_paths,
        diff_text=diff_text,
        conformal_gate=conformal_gate,
        brier_ece=brier_ece,
        scar_proximity=scar_proximity,
        repo_root=root,
        ledger_path=resolved_ledger,
        use_native_quality_gates=use_native_quality_gates,
        holdout_ids=holdout_ids,
    )
    active_gate: ConformalGate = conformal_res.pop("_gate_obj")
    verification_tier = str(conformal_res.get("verification_tier") or "tier_1_blood_proof")
    ladder_info = conformal_res.get("ladder_decision") or {}
    native_gates: dict[str, Any] = {}
    native_ch = conformal_res.get("native_quality_gate")
    if native_ch:
        native_gates["conformal-holdout"] = native_ch
        ch_res = native_ch.get("result") if isinstance(native_ch, Mapping) else None
        if isinstance(ch_res, Mapping):
            ch_ok = ch_res.get("ok") is True
            ch_cov = (ch_res.get("conformal") or {}).get("covered") is True
            ch_clean = (ch_res.get("contamination") or {}).get("clean") is True
            if not (ch_ok and ch_cov and ch_clean):
                failures.append("native_conformal_holdout:failed")
    if ladder_info.get("reason") == "invalid_risk_signal":
        failures.append("conformal_gate:invalid_risk_signal")
    if not conformal_res["passed"]:
        failures.append(f"conformal_gate:{conformal_res['escalation_reason']}")
    _emit_organ_events(
        resolved_ledger,
        capability_id="conformal_gate",
        execution_id=exec_id,
        invoked_detail={"risk_tier": conformal_res["risk_tier"], "verification_tier": verification_tier, "ms": 0.0},
        effective_detail=dict(conformal_res),
        collector=ledger_events,
    )

    # 2. holdout_gate
    holdout_res = _run_holdout_organ(
        repo_root=root,
        holdout_samples=holdout_samples,
        rel_paths=rel_paths,
        diff_text=diff_text,
        claims=claims,
        evidence_artifacts=evidence_artifacts,
    )
    if not holdout_res["passed"]:
        if holdout_res["contamination_matches"]:
            failures.append(
                f"holdout_gate:contamination:{','.join(holdout_res['contamination_matches'])}"
            )
        if holdout_res["forbidden_field_leaks"]:
            failures.append(
                f"holdout_gate:forbidden_fields:{','.join(holdout_res['forbidden_field_leaks'])}"
            )
        if holdout_res["failed_sample_ids"]:
            failures.append(
                f"holdout_gate:failed_samples:{','.join(holdout_res['failed_sample_ids'])}"
            )
    _emit_organ_events(
        resolved_ledger,
        capability_id="holdout_gate",
        execution_id=exec_id,
        invoked_detail={"samples_checked": holdout_res["samples_checked"], "ms": 0.0},
        effective_detail=dict(holdout_res),
        collector=ledger_events,
    )

    # 3. eval_firewall
    firewall_res = _run_eval_firewall_organ(
        holdout_samples=holdout_samples,
        rel_paths=rel_paths,
        diff_text=diff_text,
        claims=claims,
        evidence_artifacts=evidence_artifacts,
    )
    if not firewall_res["passed"]:
        if firewall_res["canary_leaks"]:
            failures.append(
                f"eval_firewall:canary_leaks:{len(firewall_res['canary_leaks'])}"
            )
        if firewall_res["forbidden_field_leaks"]:
            failures.append(
                f"eval_firewall:forbidden_fields:{len(firewall_res['forbidden_field_leaks'])}"
            )
        if firewall_res["privacy_findings"]:
            failures.append(
                f"eval_firewall:privacy_findings:{len(firewall_res['privacy_findings'])}"
            )
        if firewall_res["evaluator_tamper_findings"]:
            failures.append(
                f"eval_firewall:evaluator_tamper:{','.join(firewall_res['evaluator_tamper_findings'])}"
            )
    _emit_organ_events(
        resolved_ledger,
        capability_id="eval_firewall",
        execution_id=exec_id,
        invoked_detail={"changed_files_count": len(rel_paths), "ms": 0.0},
        effective_detail=dict(firewall_res),
        collector=ledger_events,
    )

    # 4. proof_verifier
    verifier_res = _run_proof_verifier_organ(
        repo_root=root,
        rel_paths=rel_paths,
        claims=claims,
        evidence_artifacts=evidence_artifacts,
    )
    if not verifier_res["passed"]:
        if verifier_res["failed_claims"]:
            failures.append(
                f"proof_verifier:failed_claims:{','.join(verifier_res['failed_claims'])}"
            )
        if not verifier_res["nsvif_passed"]:
            failures.append(
                f"proof_verifier:nsvif_violations:{len(verifier_res['nsvif_violations'])}"
            )
    _emit_organ_events(
        resolved_ledger,
        capability_id="proof_verifier",
        execution_id=exec_id,
        invoked_detail={"claims_total": verifier_res["claims_total"], "ms": 0.0},
        effective_detail=dict(verifier_res),
        collector=ledger_events,
    )

    # 4b. VerificationObligation (T12) — block-authoritative check + firewall scan
    ob_candidates = list(verification_obligations or ()) + [
        c["obligation"] for c in (claims or ()) if isinstance(c, Mapping) and "obligation" in c
    ]
    ob_failed: list[str] = ["missing_obligations"] if (require_obligations and not ob_candidates) else []
    golden_vectors_out: list[dict[str, Any]] = []
    for idx, raw_ob in enumerate(ob_candidates):
        ok, ob_reasons, parsed_ob = validate_verification_obligation(raw_ob)
        if not ok:
            ob_failed.append(f"obligation_{idx}:{','.join(ob_reasons)}")
        elif parsed_ob is not None:
            golden_vectors_out.extend(dict(gv) for gv in parsed_ob.golden_vectors)
    if ob_candidates:
        canaries = [
            str(s[k]).strip()
            for s in (holdout_samples or ()) if isinstance(s, Mapping)
            for k in ("canary_hash", "contamination_canary", "witness_solution")
            if isinstance(s.get(k), str) and s[k].strip()
        ]
        ob_leak = scan_holdout_leakage({"obligations": ob_candidates, "golden_vectors": golden_vectors_out}, holdout_canaries=canaries, check_privacy=True)
        ob_zero = scan_capsule_payload_zero_leakage({"golden_vectors": golden_vectors_out})
        if not ob_leak.clean or not ob_zero.clean:
            ob_failed.append("golden_vector_leakage")
            golden_vectors_out = []
    ob_summary = {
        "required": bool(require_obligations), "checked": len(ob_candidates),
        "passed": not ob_failed, "failed": ob_failed, "golden_vectors_count": len(golden_vectors_out),
    }
    if ob_failed:
        failures.append(f"verification_obligation:{','.join(ob_failed)}")

    # 4c. Conformal-ladder BoN-MAV & Tier-3 Astra enforcement (never downgrade mandatory escalation)
    bon_mav_dict: dict[str, Any] | None = None
    should_run_bon_mav = bool(ladder_info.get("run_bon_mav")) or bool(run_bon_mav)
    if should_run_bon_mav and diff_text:
        from fractalpus.bon_mav.verifier import verify_diff

        bon_report = verify_diff(
            diff_text, use_jev=False, conformal_gate=active_gate,
            risk_tier=str(conformal_res["risk_tier"]), nonconformity_score=conformal_res.get("evaluated_score"),
            brier_ece=brier_ece, scar_proximity=scar_proximity, repo_root=root,
            ledger_path=resolved_ledger, use_native_quality_gates=use_native_quality_gates,
        )
        bon_mav_dict = bon_report.to_dict()
        native_gates.update(bon_report.native_gate_results)
        if not bon_report.approved:
            failures.append(f"bon_mav:{bon_report.outcome}:{','.join(bon_report.vetoed_by) or bon_report.quorum_outcome}")
        _emit_organ_events(
            resolved_ledger, capability_id="bon_mav", execution_id=exec_id,
            invoked_detail={"verification_tier": verification_tier, "ms": 0.0},
            effective_detail={
                "approved": bon_report.approved,
                "outcome": bon_report.outcome,
                "verification_tier": bon_report.verification_tier,
                "tokens_saved_est": max(0, len(diff_text or "") // 4),
            },
            collector=ledger_events,
        )
    if ladder_info.get("run_astra_1pass") and not (isinstance(astra_receipt, Mapping) and astra_receipt.get("passed") is True):
        failures.append("conformal_gate:tier_3_astra_1pass_required")

    # 5. proof_carrying_capsules (mint + persist + immediate self-verify)
    t_cap = time.perf_counter_ns()
    summary_primitives = _build_capsule_summary_primitives(
        conformal_res=conformal_res,
        holdout_res=holdout_res,
        firewall_res=firewall_res,
        verifier_res=verifier_res,
    )
    proof_cert = {
        "execution_id": exec_id,
        "overall_pre_capsule_passed": len(failures) == 0,
        "conformal_gate_passed": bool(conformal_res["passed"]),
        "holdout_gate_passed": bool(holdout_res["passed"]),
        "eval_firewall_passed": bool(firewall_res["passed"]),
        "proof_verifier_passed": bool(verifier_res["passed"]),
        "verification_obligations_passed": bool(ob_summary["passed"]),
        "verification_tier": verification_tier,
        "changed_file_count": len(rel_paths),
        "failure_count": len(failures),
        "golden_vectors": golden_vectors_out,
    }
    leakage_scan = scan_capsule_payload_zero_leakage(
        {
            "publisher_id": _PUBLISHER_ID,
            "primitives": summary_primitives,
            "proof_certificate": proof_cert,
        }
    )
    if not leakage_scan.clean:
        failures.append("proof_carrying_capsules:leakage_blocked")
        proof_cert["golden_vectors"] = []
        proof_cert["overall_pre_capsule_passed"] = False
        proof_cert["failure_count"] = len(failures)
        leakage_scan = scan_capsule_payload_zero_leakage(
            {"publisher_id": _PUBLISHER_ID, "primitives": summary_primitives, "proof_certificate": proof_cert}
        )
    leakage_digest = leakage_scan.digest_sha256

    capsule = build_proof_capsule(
        publisher_id=_PUBLISHER_ID,
        primitives=summary_primitives,
        proof_certificate=proof_cert,
        expiry_utc=_utc_now_plus_days_iso(30),
        leakage_attestation_digest=leakage_digest,
    )
    capsule_dict = capsule.to_dict()
    capsule_sha256 = capsule.capsule_id.removeprefix("sha256:")

    out_path = repo_path(root, out_dir / _sanitize_filename(capsule.capsule_id))
    out_dir.mkdir(parents=True, exist_ok=True)
    out_bytes = _bundle_bytes(capsule_dict)
    out_path.write_bytes(out_bytes)
    bundle_file_sha256 = hashlib.sha256(out_bytes).hexdigest()

    verify_res = verify_proof_capsule_bundle(
        capsule_path=out_path, expected_file_sha256=bundle_file_sha256
    )
    if not verify_res["valid"]:
        failures.append(f"proof_carrying_capsules:{verify_res['reason']}")

    cap_ms = round((time.perf_counter_ns() - t_cap) / 1_000_000.0, 4)
    cap_tokens_saved_est = max(0, len(out_bytes) // 4)
    capsule_summary: dict[str, Any] = {
        "passed": bool(verify_res["valid"]),
        "valid": bool(verify_res["valid"]),
        "capsule_id": capsule.capsule_id,
        "capsule_sha256": capsule_sha256,
        "bundle_file_sha256": bundle_file_sha256,
        "capsule_path": str(out_path),
        "leakage_attestation_digest": capsule.leakage_attestation_digest,
        "verify_reason": verify_res["reason"],
        "payload": capsule_dict,
        "ms": cap_ms,
        "tokens_saved_est": cap_tokens_saved_est,
    }
    _emit_organ_events(
        resolved_ledger,
        capability_id="proof_carrying_capsules",
        execution_id=exec_id,
        invoked_detail={"op": "mint_and_verify", "capsule_id": capsule.capsule_id, "ms": 0.0},
        effective_detail={
            "passed": capsule_summary["passed"],
            "valid": capsule_summary["valid"],
            "capsule_id": capsule.capsule_id,
            "capsule_sha256": capsule_sha256,
            "bundle_file_sha256": bundle_file_sha256,
            "verify_reason": verify_res["reason"],
            "ms": cap_ms,
            "tokens_saved_est": cap_tokens_saved_est,
        },
        collector=ledger_events,
    )

    total_ms = round((time.perf_counter_ns() - t_start) / 1_000_000.0, 4)
    return ProofReflexResult(
        passed=len(failures) == 0,
        elapsed_ms=total_ms,
        conformal_gate=conformal_res,
        holdout_gate=holdout_res,
        eval_firewall=firewall_res,
        proof_verifier=verifier_res,
        proof_capsule=capsule_summary,
        capsule_path=str(out_path),
        capsule_sha256=capsule_sha256,
        failures=failures,
        ledger_events=ledger_events,
        verification_tier=verification_tier,
        verification_obligations=ob_summary,
        bon_mav=bon_mav_dict,
        native_quality_gates=native_gates,
    )
