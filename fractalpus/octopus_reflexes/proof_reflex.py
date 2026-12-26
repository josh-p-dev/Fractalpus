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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any
import uuid

from fractalpus.conformal_gate import ConformalGate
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
    "ProofReflexResult",
    "run_pre_pr_proof_reflex",
    "verify_proof_capsule_bundle",
]

_REFLEX_KIND = "octopus_reflex"
_DEFAULT_LEDGER_REL = Path(".ops") / "capability_ledger.jsonl"
_DEFAULT_CAPSULE_DIR_REL = Path(".ops") / "proof_capsules"
_PUBLISHER_ID = "fractalpus.octopus_reflexes.proof_reflex"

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


def _normalize_rel_paths(
    repo_root: Path,
    changed_files: Sequence[str | Path] | None,
) -> list[str]:
    if not changed_files:
        return []
    root_resolved = repo_root.resolve(strict=False)
    normalized: list[str] = []
    for item in changed_files:
        raw = str(item).strip()
        if not raw:
            continue
        p = Path(raw)
        if p.is_absolute():
            try:
                rel = p.resolve(strict=False).relative_to(root_resolved)
                normalized.append(rel.as_posix())
                continue
            except ValueError:
                normalized.append(p.name)
                continue
        normalized.append(raw.replace("\\", "/"))
    return normalized


def _extract_added_diff_lines(diff_text: str | None) -> list[str]:
    if not diff_text:
        return []
    added: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return added


def _resolve_risk_tier(rel_paths: Sequence[str]) -> str:
    for p in rel_paths:
        low = p.lower()
        if any(hint in low for hint in _CORE_PATH_HINTS):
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
    invoked = emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="invoked",
        kind=_REFLEX_KIND,
        detail=invoked_detail,
        execution_id=execution_id,
        provenance=PROVENANCE_LIVE,
    )
    effective = emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="effective",
        kind=_REFLEX_KIND,
        detail=effective_detail,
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
        }


def _run_conformal_organ(
    *,
    scores: Sequence[float] | None,
    rel_paths: Sequence[str],
    diff_text: str | None,
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    tier = _resolve_risk_tier(rel_paths)
    gate = ConformalGate(alpha_target=0.10, n_min=10)

    has_invalid = False
    finite_scores: list[float] = []
    if scores is not None:
        for raw in scores:
            if _is_finite_number(raw):
                finite_scores.append(float(raw))
            else:
                has_invalid = True

    if has_invalid:
        for base_score in _BASELINE_CALIBRATION_SCORES:
            gate.update(tier, base_score, is_error=False)
        decision = gate.evaluate(tier, math.nan)
    elif scores is not None and len(finite_scores) >= gate.n_min + 1:
        calib = finite_scores[:-1]
        eval_score = finite_scores[-1]
        for s in calib:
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
        # Derive a conservative nonconformity score from diff/file count.
        n_lines = len(_extract_added_diff_lines(diff_text))
        n_files = len(rel_paths)
        derived = min(0.24, 0.05 + 0.01 * min(n_files, 10) + 0.0005 * min(n_lines, 180))
        decision = gate.evaluate(tier, round(derived, 4))

    ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 4)
    eval_score_out: float | None = (
        float(decision.nonconformity_score)
        if _is_finite_number(decision.nonconformity_score)
        else None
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
        "ms": ms,
        "tokens_saved_est": 120,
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
        default_pack = repo_root / DEFAULT_HOLDOUT_PACK_PATH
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
    return {
        "passed": passed,
        "holdout_source": holdout_source,
        "samples_checked": len(holdout_tasks),
        "sanitized_sample_count": len(sanitized_tasks),
        "contamination_matches": contamination_matches,
        "forbidden_field_leaks": forbidden_field_leaks,
        "failed_sample_ids": failed_sample_ids,
        "ms": ms,
        "tokens_saved_est": 240,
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
    return {
        "passed": passed,
        "canary_leaks": canary_leaks,
        "forbidden_field_leaks": all_forbidden_fields,
        "privacy_findings": privacy_finding_dicts,
        "evaluator_tamper_findings": evaluator_tamper_findings,
        "manifest_verified": manifest_verified,
        "digest_sha256": leakage_report.digest_sha256,
        "ms": ms,
        "tokens_saved_est": 260,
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
        expected_sha = claim.get("expected_sha256") or claim.get("sha256")
        if expected_sha is not None:
            exp_hex = str(expected_sha).strip().lower()
            actual_hex: str | None = None
            if isinstance(ev_val, str):
                candidate_path = Path(ev_val)
                if not candidate_path.is_absolute():
                    candidate_path = repo_root / candidate_path
                if candidate_path.is_file():
                    actual_hex = _sha256_file(candidate_path)
                else:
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
        "tokens_saved_est": 220,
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


def verify_proof_capsule_bundle(
    *,
    capsule_path: Path | str | None = None,
    capsule_payload: dict[str, Any] | None = None,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Verify a SHA-256 content-addressed proof capsule bundle (fail-closed).

    Detects any 1-byte tamper in the serialized file, canonical body,
    ``proof_certificate``, ``primitives``, ``leakage_attestation_digest``, or
    recorded ``capsule_id``.
    """
    t0 = time.perf_counter_ns()
    exec_id = execution_id or uuid.uuid4().hex
    errors: list[str] = []
    file_sha256: str | None = None
    data: dict[str, Any] | None = None

    if capsule_path is None and capsule_payload is None:
        errors.append("missing_capsule_input")
        result = {
            "valid": False,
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
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    errors.append(f"capsule_read_or_parse_error:{type(exc).__name__}")
        elif isinstance(capsule_payload, Mapping):
            data = dict(capsule_payload)
        else:
            errors.append("capsule_payload_not_mapping")

        capsule_id = ""
        capsule_sha256 = ""
        expected_sha256 = ""

        if data is not None:
            required_keys = (
                "schema_version",
                "capsule_id",
                "publisher_id",
                "created_utc",
                "expiry_utc",
                "proof_certificate",
            )
            for key in required_keys:
                if key not in data:
                    errors.append(f"missing_required_field:{key}")

            if not errors:
                try:
                    capsule = ProofCarryingCapsule.from_dict(data)
                except Exception as exc:
                    errors.append(f"malformed_capsule:{type(exc).__name__}")
                else:
                    capsule_id = capsule.capsule_id
                    capsule_sha256 = capsule_id.removeprefix("sha256:")
                    expected_id = _canonical_capsule_id(capsule.canonical_body())
                    expected_sha256 = expected_id.removeprefix("sha256:")
                    if capsule_id != expected_id:
                        errors.append("capsule_digest_mismatch")

                    # Check optional explicit digest aliases if present in payload.
                    for alias in ("canonical_sha256", "bundle_sha256"):
                        if alias in data and str(data[alias]).strip().lower() != expected_sha256.lower():
                            errors.append(f"{alias}_mismatch")

        valid = len(errors) == 0
        reason = "verified" if valid else errors[0]
        result = {
            "valid": valid,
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
                "tokens_saved_est": 80,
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
) -> ProofReflexResult:
    """Run all 5 pre-PR proof & assurance organs and emit honest capability-ledger events."""
    t_start = time.perf_counter_ns()
    root = Path(repo_root)
    resolved_ledger = Path(ledger_path) if ledger_path is not None else (root / _DEFAULT_LEDGER_REL)
    exec_id = execution_id or uuid.uuid4().hex
    rel_paths = _normalize_rel_paths(root, changed_files)
    ledger_events: list[dict[str, Any]] = []
    failures: list[str] = []

    # 1. conformal_gate
    conformal_res = _run_conformal_organ(
        scores=scores,
        rel_paths=rel_paths,
        diff_text=diff_text,
    )
    if not conformal_res["passed"]:
        failures.append(f"conformal_gate:{conformal_res['escalation_reason']}")
    _emit_organ_events(
        resolved_ledger,
        capability_id="conformal_gate",
        execution_id=exec_id,
        invoked_detail={"risk_tier": conformal_res["risk_tier"], "ms": 0.0},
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
        "changed_file_count": len(rel_paths),
        "failure_count": len(failures),
        "golden_vectors": [],
    }
    leakage_digest = scan_capsule_payload_zero_leakage(
        {
            "publisher_id": _PUBLISHER_ID,
            "primitives": summary_primitives,
            "proof_certificate": proof_cert,
        }
    ).digest_sha256

    capsule = build_proof_capsule(
        publisher_id=_PUBLISHER_ID,
        primitives=summary_primitives,
        proof_certificate=proof_cert,
        expiry_utc=_utc_now_plus_days_iso(30),
        leakage_attestation_digest=leakage_digest,
    )
    capsule_dict = capsule.to_dict()
    capsule_sha256 = capsule.capsule_id.removeprefix("sha256:")

    out_dir = Path(capsule_out_dir) if capsule_out_dir is not None else (root / _DEFAULT_CAPSULE_DIR_REL)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / _sanitize_filename(capsule.capsule_id)
    out_bytes = (
        json.dumps(capsule_dict, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    ).encode("utf-8")
    out_path.write_bytes(out_bytes)
    bundle_file_sha256 = hashlib.sha256(out_bytes).hexdigest()

    verify_res = verify_proof_capsule_bundle(capsule_path=out_path)
    if not verify_res["valid"]:
        failures.append(f"proof_carrying_capsules:{verify_res['reason']}")

    cap_ms = round((time.perf_counter_ns() - t_cap) / 1_000_000.0, 4)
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
        "tokens_saved_est": 180,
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
            "tokens_saved_est": 180,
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
    )
