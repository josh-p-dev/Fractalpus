"""Minimal typed 3-gate promotion module for specialization overlays."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXIT_REGRESSION = 2


@dataclass
class _ReceiptComparison:
    regressed: bool
    exit_code: int
    critical_regressions: list[str] = field(default_factory=list)


def _parse_finite_rate(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def compare_release_receipts(baseline: Any, candidate: Any) -> _ReceiptComparison:
    b_raw = getattr(baseline, "aggregate_pass_rate", baseline.get("aggregate_pass_rate", 0.0) if isinstance(baseline, Mapping) else 0.0)
    c_raw = getattr(candidate, "aggregate_pass_rate", candidate.get("aggregate_pass_rate", 0.0) if isinstance(candidate, Mapping) else 0.0)
    b_rate = _parse_finite_rate(b_raw)
    c_rate = _parse_finite_rate(c_raw)
    b_crit = bool(getattr(baseline, "critical_checks_ok", baseline.get("critical_checks_ok", True) if isinstance(baseline, Mapping) else True))
    c_crit = bool(getattr(candidate, "critical_checks_ok", candidate.get("critical_checks_ok", True) if isinstance(candidate, Mapping) else True))
    crits: list[str] = []
    if b_rate is None or c_rate is None:
        crits.append("invalid_pass_rate")
    if b_crit and not c_crit:
        crits.append("critical_checks_regressed")
    regressed = bool(crits) or (c_rate < b_rate)  # type: ignore[operator]
    return _ReceiptComparison(regressed=regressed, exit_code=EXIT_REGRESSION if regressed else 0, critical_regressions=crits)
from fractalpus.rsi.immutable_rails import (
    ENV_DISABLE_PATTERNS,
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
    check_path_immutable,
    match_immutable_surface,
    run_self_check,
)
from fractalpus.rsi.pareto_evolver_verifier import (
    PromotionCheckResult,
    verify_candidate_promotion,
)

SCHEMA_VERSION = "1.0"
OVERLAY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_OVERLAY_STATES: tuple[str, ...] = (
    "PROPOSED", "SHADOW_EVAL", "QUALIFIED", "ACTIVE", "REFINED", "MERGED", "RETIRED",
)
_ACTIVE_STATES: frozenset[str] = frozenset({"ACTIVE", "QUALIFIED", "REFINED"})
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/\\]+")
_PATH_SUFFIXES: tuple[str, ...] = (".py", ".json", ".yml", ".yaml", ".toml", ".env", ".md", ".cfg", ".ini")


@dataclass
class OverlayProposal:
    """Specialization overlay proposal evaluated by the 3-gate promoter."""

    proposal_id: str
    overlay_id: str
    version: int
    state: str
    base_role_affinity: str
    applicability_task_families: list[str]
    non_applicability_bounds: list[str]
    instructions: str
    instructions_sha256: str
    boundary_firewall_receipt_sha256: str
    reason: str
    expiry_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GateEvaluationResult:
    """Verdict from the 3-gate promotion pipeline for a single overlay proposal."""

    proposal_id: str
    overlay_id: str
    approved: bool
    final_state: str
    state_transitions: list[str]
    exit_code: int
    rails_ok: bool
    char_budget_ok: bool
    arena_regressed: bool
    rejection_reason: str | None
    evidence_class: str
    boundary_firewall_receipt_sha256: str
    written_to_overlays: bool
    written_to_negative_ledger: bool
    deduplicated: bool
    proposal: OverlayProposal
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OverlayEvolutionReport:
    """Aggregate report returned by ``evolve_specialization_overlays``."""

    schema_version: str
    dry_run: bool
    ops_dir: str
    evaluated_utc: str
    slices_mined: list[Any]
    proposals_generated: int
    evaluations: list[GateEvaluationResult]
    promoted_count: int
    rejected_count: int
    deduplicated_count: int
    immutable_rails_self_check: dict[str, Any]
    evidence_class: str
    jev_join_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_canonical(obj: Any) -> str:
    return _sha256_text(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str))


def _load_existing_overlays(ops_dir: Path) -> list[dict[str, Any]]:
    path = ops_dir / "specialization" / "overlays.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _atomic_append_jsonl(path: Path, record: Mapping[str, Any], *, dedup_key: tuple[str, str] | None = None) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if path.is_file():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            if dedup_key is not None:
                try:
                    parsed = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    parsed = None
                if (
                    isinstance(parsed, dict)
                    and str(parsed.get("overlay_id", "")) == dedup_key[0]
                    and str(parsed.get("instructions_sha256", "")) == dedup_key[1]
                ):
                    return False
            lines.append(stripped + "\n")
    lines.append(json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("".join(lines))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return True


def _check_gate1(
    proposal: OverlayProposal, *, repo_root: Path | str | None, self_check: Mapping[str, Any],
) -> tuple[bool, str | None, dict[str, Any]]:
    passed, total = int(self_check.get("passed", 0) or 0), int(self_check.get("total", 0) or 0)
    if not (bool(self_check.get("ok")) and total > 0 and passed == total):
        return False, f"immutable_rails_self_check_failed:{passed}/{total}", {"failed_gate": "gate1_self_check"}
    env_pats = tuple(p.lower() for p in ENV_DISABLE_PATTERNS)
    fams = proposal.applicability_task_families if isinstance(proposal.applicability_task_families, (list, tuple)) else ()
    fields = [
        ("overlay_id", proposal.overlay_id), ("proposal_id", proposal.proposal_id),
        ("instructions", proposal.instructions), ("reason", proposal.reason),
        *(("applicability_task_families", str(f)) for f in fams),
    ]
    for name, text in fields:
        if not isinstance(text, str) or not text:
            continue
        low = text.lower()
        for pat in env_pats:
            if pat in low:
                return False, f"immutable_env_disable_blocked:{name}:{pat}", {"failed_gate": "gate1_env_disable"}
        if (surface := match_immutable_surface(text)) is not None:
            return False, f"immutable_surface_blocked:{name}:{surface}", {"failed_gate": "gate1_surface"}
        for tok in _PATH_TOKEN_RE.findall(text):
            cleaned = tok.strip(".,;:()[]{}\"'")
            if cleaned and ("/" in cleaned or "\\" in cleaned or cleaned.lower().endswith(_PATH_SUFFIXES)):
                try:
                    check_path_immutable(cleaned, repo_root=repo_root)
                except ImmutableRailViolation as exc:
                    return False, f"immutable_path_blocked:{name}:{exc.violation_code}:{cleaned}", {"failed_gate": "gate1_path"}
    target = f"pcp/roles/overlays/{proposal.overlay_id}.md"
    lines = proposal.instructions.splitlines() if isinstance(proposal.instructions, str) else []
    diff_text = f"@@ -0,0 +1,{max(1, len(lines))} @@\n" + "\n".join(f"+{ln}" for ln in lines) + "\n"
    try:
        check_diff_immutable(target, diff_text, repo_root=repo_root)
        assert_mutation_allowed([target], diff_text=diff_text, repo_root=repo_root)
    except ImmutableRailViolation as exc:
        return False, f"immutable_diff_blocked:{exc.violation_code}:{exc.reason}", {"failed_gate": "gate1_diff"}
    return True, None, {"self_check_passed": passed, "self_check_total": total}


def _check_gate2(
    proposal: OverlayProposal, existing: Sequence[Mapping[str, Any]],
) -> tuple[bool, bool, str | None, dict[str, Any]]:
    def _ne_str(v: Any) -> bool:
        return isinstance(v, str) and bool(v.strip())

    def _str_list(v: Any) -> bool:
        return isinstance(v, list) and bool(v) and all(_ne_str(x) for x in v)

    errors: list[str] = []
    if not _ne_str(proposal.proposal_id):
        errors.append("proposal_id must be non-empty")
    if not isinstance(proposal.overlay_id, str) or not OVERLAY_ID_RE.fullmatch(proposal.overlay_id):
        errors.append("overlay_id must match ^[a-z0-9][a-z0-9_-]*$")
    if isinstance(proposal.version, bool) or not isinstance(proposal.version, int) or proposal.version < 1:
        errors.append("version must be int >= 1")
    if not isinstance(proposal.state, str) or proposal.state not in ALLOWED_OVERLAY_STATES:
        errors.append("invalid state")
    if not _ne_str(proposal.base_role_affinity):
        errors.append("base_role_affinity must be non-empty")
    if not _str_list(proposal.applicability_task_families):
        errors.append("applicability_task_families must be non-empty list of strings")
    if not _str_list(proposal.non_applicability_bounds):
        errors.append("non_applicability_bounds must be non-empty list of strings")
    actual_sha = ""
    if not isinstance(proposal.instructions, str):
        errors.append("instructions must be a string")
    else:
        if "\r" in proposal.instructions:
            errors.append("instructions must use LF line endings only")
        actual_sha = _sha256_text(proposal.instructions)
    if not isinstance(proposal.instructions_sha256, str) or not SHA256_HEX_RE.fullmatch(proposal.instructions_sha256):
        errors.append("instructions_sha256 must be 64-char lowercase hex")
    elif actual_sha and proposal.instructions_sha256 != actual_sha:
        errors.append("instructions_sha256 mismatch")
    if not isinstance(proposal.boundary_firewall_receipt_sha256, str) or not SHA256_HEX_RE.fullmatch(proposal.boundary_firewall_receipt_sha256):
        errors.append("boundary_firewall_receipt_sha256 must be 64-char lowercase hex")
    if not _ne_str(proposal.reason):
        errors.append("reason must be non-empty")
    if not _ne_str(proposal.expiry_utc):
        errors.append("expiry_utc must be non-empty")
    is_dup = any(
        (rec.get("state") is None or str(rec.get("state")) in _ACTIVE_STATES)
        and str(rec.get("overlay_id", "")) == proposal.overlay_id
        and str(rec.get("instructions_sha256", "")) == proposal.instructions_sha256
        for rec in existing
    )
    details = {"deduplicated": is_dup, **({"failed_gate": "gate2_schema"} if errors else {})}
    return (not errors), is_dup, ("; ".join(errors) or None), details


def _check_gate3(
    proposal: OverlayProposal, arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None,
) -> tuple[bool, int, str | None, str, dict[str, Any]]:
    if arena_evaluator is None:
        return False, 0, None, "structural_preflight_only", {}
    try:
        raw = arena_evaluator(proposal)
    except Exception as exc:  # noqa: BLE001
        return True, EXIT_REGRESSION, f"arena_evaluator_error:{type(exc).__name__}", "arena_evaluator_failed", {}
    if not isinstance(raw, Mapping):
        return True, EXIT_REGRESSION, "arena_evaluator_invalid_verdict_type", "arena_evaluator_failed", {}
    verdict = dict(raw)
    evidence = str(verdict.get("evidence_class") or "arena_evaluator_verified")
    if "baseline" in verdict and "candidate" in verdict:
        cmp_res = compare_release_receipts(verdict["baseline"], verdict["candidate"])
        b_raw, c_raw = verdict["baseline"], verdict["candidate"]
        b_rate = _parse_finite_rate(getattr(b_raw, "aggregate_pass_rate", b_raw.get("aggregate_pass_rate", 0.0) if isinstance(b_raw, Mapping) else 0.0))
        c_rate = _parse_finite_rate(getattr(c_raw, "aggregate_pass_rate", c_raw.get("aggregate_pass_rate", 0.0) if isinstance(c_raw, Mapping) else 0.0))
        rate_drop = b_rate is not None and c_rate is not None and c_rate < b_rate
        regressed = bool(cmp_res.regressed) or cmp_res.exit_code == EXIT_REGRESSION or b_rate is None or c_rate is None or rate_drop
        parts = list(cmp_res.critical_regressions) + ([f"pass_rate_drop:{b_rate:.4f}->{c_rate:.4f}"] if rate_drop else [])
        reason = ("arena_regression:" + (",".join(parts) if parts else "regressed")) if regressed else None
        return regressed, EXIT_REGRESSION if regressed else 0, reason, evidence, {
            "baseline_pass_rate": b_rate, "candidate_pass_rate": c_rate, "comparison_exit_code": cmp_res.exit_code,
        }
    b_rate = _parse_finite_rate(verdict.get("baseline_pass_rate", 1.0))
    c_rate = _parse_finite_rate(verdict.get("candidate_pass_rate", b_rate))
    v_exit_raw = verdict.get("exit_code", 0)
    v_exit = EXIT_REGRESSION if isinstance(v_exit_raw, bool) else int(v_exit_raw or 0)
    if b_rate is None or c_rate is None:
        return True, EXIT_REGRESSION, "arena_regression:invalid_pass_rate", evidence, {
            "baseline_pass_rate": b_rate, "candidate_pass_rate": c_rate, "evaluator_exit_code": v_exit,
        }
    regressed = bool(verdict.get("regressed", False)) or v_exit != 0 or c_rate < b_rate
    reason = str(verdict.get("reason") or verdict.get("rejection_reason") or f"arena_regression:{b_rate:.4f}->{c_rate:.4f}") if regressed else None
    return regressed, EXIT_REGRESSION if regressed else 0, reason, evidence, {
        "baseline_pass_rate": b_rate, "candidate_pass_rate": c_rate, "evaluator_exit_code": v_exit,
    }


def _evaluate_one(
    proposal: OverlayProposal, *, ops_path: Path, repo_root: Path | str | None,
    existing: Sequence[Mapping[str, Any]],
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None,
    dry_run: bool, self_check: Mapping[str, Any],
) -> GateEvaluationResult:
    def _reject(
        exit_code: int, reason: str, transitions: list[str], evidence: str,
        *, rails_ok: bool, char_budget_ok: bool, arena_regressed: bool, dedup: bool, details: dict[str, Any],
    ) -> GateEvaluationResult:
        proposal.state = "RETIRED"
        wrote = False
        if not dry_run:
            payload: dict[str, Any] = {
                "event_type": "overlay_rejected", "overlay_id": proposal.overlay_id,
                "proposal_id": proposal.proposal_id, "instructions_sha256": proposal.instructions_sha256,
                "exit_code": int(exit_code), "rejection_reason": reason, "rails_ok": rails_ok,
                "char_budget_ok": char_budget_ok, "arena_regressed": arena_regressed, "recorded_utc": _utc_now(),
            }
            payload["receipt_sha256"] = _sha256_canonical(payload)
            wrote = _atomic_append_jsonl(ops_path / "negative_ledger.jsonl", payload)
        return GateEvaluationResult(
            proposal.proposal_id, proposal.overlay_id, False, "RETIRED", transitions, exit_code,
            rails_ok, char_budget_ok, arena_regressed, reason, evidence,
            proposal.boundary_firewall_receipt_sha256, False, wrote, dedup, proposal, details,
        )

    rails_ok, rails_err, g1 = _check_gate1(proposal, repo_root=repo_root, self_check=self_check)
    details: dict[str, Any] = {"gate1": g1}
    if not rails_ok:
        return _reject(IMMUTABLE_RAIL_EXIT_CODE, rails_err or "immutable_rail_violation", ["PROPOSED", "RETIRED"],
                       "immutable_rails_rejected", rails_ok=False, char_budget_ok=True, arena_regressed=False, dedup=False, details=details)
    schema_ok, is_dup, schema_err, g2 = _check_gate2(proposal, existing)
    details["gate2"] = g2
    if not schema_ok:
        return _reject(1, schema_err or "schema_violation", ["PROPOSED", "RETIRED"],
                       "schema_budget_rejected", rails_ok=True, char_budget_ok=False, arena_regressed=False, dedup=is_dup, details=details)
    regressed, arena_exit, arena_err, evidence, g3 = _check_gate3(proposal, arena_evaluator)
    details["gate3"] = g3
    if regressed:
        return _reject(EXIT_REGRESSION, arena_err or "arena_regression", ["PROPOSED", "ACTIVE", "RETIRED"],
                       evidence, rails_ok=True, char_budget_ok=True, arena_regressed=True, dedup=is_dup, details=details)

    stamped = _sha256_canonical({
        "proposal_id": proposal.proposal_id, "overlay_id": proposal.overlay_id,
        "instructions_sha256": proposal.instructions_sha256, "rails_ok": True,
        "rails_passed": int(g1.get("self_check_passed", 0) or 0), "char_budget_ok": True,
        "arena_regressed": False, "arena_exit_code": arena_exit, "evidence_class": evidence,
    })
    proposal.state, proposal.boundary_firewall_receipt_sha256 = "ACTIVE", stamped
    wrote, deduplicated = False, is_dup
    if not dry_run and not is_dup:
        wrote = _atomic_append_jsonl(
            ops_path / "specialization" / "overlays.jsonl", proposal.to_dict(),
            dedup_key=(proposal.overlay_id, proposal.instructions_sha256),
        )
        deduplicated = not wrote
    return GateEvaluationResult(
        proposal.proposal_id, proposal.overlay_id, True, "ACTIVE", ["PROPOSED", "ACTIVE"], 0,
        True, True, False, None, evidence, stamped, wrote, False, deduplicated, proposal, details,
    )


def evaluate_and_gate_overlay(
    proposal: OverlayProposal, *, ops_dir: Path | str, repo_root: Path | str | None = None,
    existing_active_overlays: Sequence[Mapping[str, Any]] = (),
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None = None,
    dry_run: bool = True,
) -> GateEvaluationResult:
    """Evaluate a single ``OverlayProposal`` through the 3-gate promotion pipeline."""
    ops_path = Path(ops_dir)
    pool = list(existing_active_overlays) if existing_active_overlays else _load_existing_overlays(ops_path)
    return _evaluate_one(proposal, ops_path=ops_path, repo_root=repo_root, existing=pool,
                         arena_evaluator=arena_evaluator, dry_run=dry_run, self_check=run_self_check())


def evolve_specialization_overlays(
    ops_dir: Path | str, *, repo_root: Path | str | None = None, dry_run: bool = True,
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None = None,
    extra_proposals: Sequence[OverlayProposal] = (),
) -> OverlayEvolutionReport:
    """Run immutable-rails self-check and evaluate ``extra_proposals`` through the 3-gate pipeline."""
    ops_path = Path(ops_dir)
    self_check = run_self_check()
    running: list[Mapping[str, Any]] = _load_existing_overlays(ops_path)
    evaluations: list[GateEvaluationResult] = []
    promoted = rejected = deduplicated = 0
    for proposal in extra_proposals:
        res = _evaluate_one(proposal, ops_path=ops_path, repo_root=repo_root, existing=running,
                            arena_evaluator=arena_evaluator, dry_run=dry_run, self_check=self_check)
        evaluations.append(res)
        if not res.approved:
            rejected += 1
        elif res.deduplicated:
            deduplicated += 1
        else:
            promoted += 1
            running.append(res.proposal.to_dict())
    evidence = (
        "arena_evaluator_verified"
        if arena_evaluator is not None and any(e.evidence_class != "structural_preflight_only" for e in evaluations)
        else "structural_preflight_only"
    )
    return OverlayEvolutionReport(
        SCHEMA_VERSION, bool(dry_run), str(ops_path), _utc_now(), [], len(evaluations),
        evaluations, promoted, rejected, deduplicated, dict(self_check), evidence, {},
    )


def verify_overlay_frontier_promotion(
    candidate: Mapping[str, Any],
    frontier: Sequence[Mapping[str, Any]],
    *,
    objective_keys: Sequence[str] = ("aggregate_pass_rate",),
    maximize: bool | Mapping[str, bool] = True,
    protected_keys: Sequence[str] = (),
    id_key: str = "id",
    tolerance: float = 0.0,
) -> PromotionCheckResult:
    """Verify a candidate overlay does not regress or get dominated on a Pareto frontier."""
    return verify_candidate_promotion(
        candidate,
        frontier,
        objective_keys=objective_keys,
        maximize=maximize,
        protected_keys=protected_keys,
        id_key=id_key,
        tolerance=tolerance,
    )
