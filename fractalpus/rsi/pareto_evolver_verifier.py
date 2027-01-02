"""Deterministic dominance, monotonicity, and non-regression verifier for Pareto frontiers.

Pure Python 3.10+ stdlib implementation that reuses canonical dominance and
hashing helpers from ``fractalpus.rsi.pareto_evolver`` and ``fractalpus.rsi._io``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.rsi._io import sha256_canonical_json
from fractalpus.rsi.pareto_evolver import pareto_dominates

SCHEMA_VERSION = "fractalpus.rsi.pareto_evolver_verifier.v1"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_maximize(maximize: bool | Mapping[str, bool], key: str) -> bool:
    if isinstance(maximize, Mapping):
        return bool(maximize.get(key, True))
    return bool(maximize)


def _check_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    if not math.isfinite(out):
        return None
    return out


def _extract_scores(
    entry: Mapping[str, Any],
    keys: tuple[str, ...],
    *,
    entry_id: str | None,
    findings: list[VerifierFinding],
) -> dict[str, float] | None:
    scores: dict[str, float] = {}
    valid = True
    for k in keys:
        if k not in entry:
            findings.append(
                VerifierFinding(
                    code="missing_objective_key",
                    severity="error",
                    message=f"Entry {entry_id!r} missing required objective key {k!r}",
                    entry_id=entry_id,
                    field=k,
                )
            )
            valid = False
            continue
        val = _check_finite_float(entry[k])
        if val is None:
            findings.append(
                VerifierFinding(
                    code="non_finite_metric",
                    severity="error",
                    message=(
                        f"Entry {entry_id!r} objective {k!r} must be a finite numeric "
                        f"value, got {entry[k]!r}"
                    ),
                    entry_id=entry_id,
                    field=k,
                )
            )
            valid = False
            continue
        scores[k] = val
    return scores if valid else None


def _compute_frontier_digest(
    frontier: Sequence[Any],
    keys: tuple[str, ...],
    id_key: str,
) -> str:
    canonical_items: list[dict[str, Any]] = []
    for item in frontier:
        if isinstance(item, Mapping):
            rec: dict[str, Any] = {"id": str(item.get(id_key, ""))}
            for k in keys:
                val = _check_finite_float(item.get(k))
                rec[k] = val if val is not None else repr(item.get(k))
            canonical_items.append(rec)
        else:
            canonical_items.append({"raw": repr(item)})
    canonical_items.sort(key=lambda r: (str(r.get("id", "")), sha256_canonical_json(r)))
    return sha256_canonical_json({"objective_keys": list(keys), "entries": canonical_items})


@dataclass(frozen=True)
class VerifierFinding:
    """Single deterministic finding produced by a frontier or promotion check."""

    code: str
    severity: str
    message: str
    entry_id: str | None = None
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "entry_id": self.entry_id,
            "field": self.field,
        }


@dataclass(frozen=True)
class FrontierVerificationReport:
    """Result of verifying a single Pareto frontier or a before->after transition."""

    schema_version: str
    ok: bool
    frontier_size: int
    findings: tuple[VerifierFinding, ...]
    verified_at_utc: str
    frontier_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "frontier_size": self.frontier_size,
            "findings": [f.to_dict() for f in self.findings],
            "verified_at_utc": self.verified_at_utc,
            "frontier_digest": self.frontier_digest,
        }


@dataclass(frozen=True)
class PromotionCheckResult:
    """Result of checking whether a candidate may be promoted onto a Pareto frontier."""

    schema_version: str
    allowed: bool
    candidate_id: str
    dominated_by: tuple[str, ...]
    domination_targets: tuple[str, ...]
    regressed_protected_keys: tuple[str, ...]
    findings: tuple[VerifierFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "allowed": self.allowed,
            "candidate_id": self.candidate_id,
            "dominated_by": list(self.dominated_by),
            "domination_targets": list(self.domination_targets),
            "regressed_protected_keys": list(self.regressed_protected_keys),
            "findings": [f.to_dict() for f in self.findings],
        }


def verify_frontier(
    frontier: Sequence[Mapping[str, Any]],
    *,
    objective_keys: Sequence[str],
    maximize: bool | Mapping[str, bool] = True,
    id_key: str = "id",
    hash_key: str | None = None,
    required_fields: Sequence[str] = (),
) -> FrontierVerificationReport:
    """Verify structural integrity and non-dominance of a Pareto frontier."""
    keys = tuple(str(k) for k in objective_keys)
    findings: list[VerifierFinding] = []
    if not keys:
        findings.append(
            VerifierFinding(
                code="empty_objective_keys",
                severity="error",
                message="objective_keys must not be empty",
            )
        )
        return FrontierVerificationReport(
            schema_version=SCHEMA_VERSION,
            ok=False,
            frontier_size=len(frontier),
            findings=tuple(findings),
            verified_at_utc=_utc_now_iso(),
            frontier_digest=_compute_frontier_digest(frontier, keys, id_key),
        )

    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    parsed: list[tuple[str, dict[str, float]]] = []

    for idx, item in enumerate(frontier):
        if not isinstance(item, Mapping):
            findings.append(
                VerifierFinding(
                    code="invalid_entry_type",
                    severity="error",
                    message=f"frontier[{idx}] must be a Mapping, got {type(item).__name__}",
                    entry_id=f"index:{idx}",
                )
            )
            continue

        raw_id = item.get(id_key)
        entry_id = str(raw_id).strip() if raw_id is not None else ""
        if not entry_id:
            findings.append(
                VerifierFinding(
                    code="missing_id",
                    severity="error",
                    message=f"frontier[{idx}] missing non-empty {id_key!r}",
                    entry_id=f"index:{idx}",
                    field=id_key,
                )
            )
            entry_id = f"index:{idx}"
        elif entry_id in seen_ids:
            findings.append(
                VerifierFinding(
                    code="duplicate_id",
                    severity="error",
                    message=f"Duplicate frontier entry id {entry_id!r}",
                    entry_id=entry_id,
                    field=id_key,
                )
            )
        else:
            seen_ids.add(entry_id)

        for req in required_fields:
            if req not in item or item[req] is None or item[req] == "":
                findings.append(
                    VerifierFinding(
                        code="missing_required_field",
                        severity="error",
                        message=f"Entry {entry_id!r} missing required field {req!r}",
                        entry_id=entry_id,
                        field=req,
                    )
                )

        if hash_key is not None:
            raw_hash = item.get(hash_key)
            hash_val = str(raw_hash).strip() if raw_hash is not None else ""
            if not hash_val:
                findings.append(
                    VerifierFinding(
                        code="missing_hash",
                        severity="error",
                        message=f"Entry {entry_id!r} missing non-empty hash field {hash_key!r}",
                        entry_id=entry_id,
                        field=hash_key,
                    )
                )
            elif hash_val in seen_hashes:
                findings.append(
                    VerifierFinding(
                        code="duplicate_hash",
                        severity="error",
                        message=f"Duplicate hash {hash_val!r} on frontier entry {entry_id!r}",
                        entry_id=entry_id,
                        field=hash_key,
                    )
                )
            else:
                seen_hashes.add(hash_val)

        scores = _extract_scores(item, keys, entry_id=entry_id, findings=findings)
        if scores is not None:
            parsed.append((entry_id, scores))

    for i, (cand_id, cand_scores) in enumerate(parsed):
        for j, (other_id, other_scores) in enumerate(parsed):
            if i == j:
                continue
            if pareto_dominates(other_scores, cand_scores, maximize=maximize):
                findings.append(
                    VerifierFinding(
                        code="dominated_frontier_entry",
                        severity="error",
                        message=(
                            f"Frontier entry {cand_id!r} is strictly dominated by {other_id!r}"
                        ),
                        entry_id=cand_id,
                    )
                )
                break

    ok = not any(f.severity == "error" for f in findings)
    return FrontierVerificationReport(
        schema_version=SCHEMA_VERSION,
        ok=ok,
        frontier_size=len(frontier),
        findings=tuple(findings),
        verified_at_utc=_utc_now_iso(),
        frontier_digest=_compute_frontier_digest(frontier, keys, id_key),
    )


def verify_candidate_promotion(
    candidate: Mapping[str, Any],
    frontier: Sequence[Mapping[str, Any]],
    *,
    objective_keys: Sequence[str],
    maximize: bool | Mapping[str, bool] = True,
    protected_keys: Sequence[str] = (),
    id_key: str = "id",
    tolerance: float = 0.0,
) -> PromotionCheckResult:
    """Verify that ``candidate`` is not dominated and does not regress protected metrics."""
    keys = tuple(str(k) for k in objective_keys)
    prot_keys = tuple(str(k) for k in protected_keys)
    findings: list[VerifierFinding] = []
    tol = _check_finite_float(tolerance)
    if tol is None or tol < 0.0:
        raise ValueError(f"tolerance must be a finite non-negative float, got {tolerance!r}")

    if not keys:
        findings.append(
            VerifierFinding(
                code="empty_objective_keys",
                severity="error",
                message="objective_keys must not be empty",
            )
        )
        return PromotionCheckResult(
            schema_version=SCHEMA_VERSION,
            allowed=False,
            candidate_id="",
            dominated_by=(),
            domination_targets=(),
            regressed_protected_keys=(),
            findings=tuple(findings),
        )

    if not isinstance(candidate, Mapping):
        findings.append(
            VerifierFinding(
                code="invalid_candidate_type",
                severity="error",
                message=f"candidate must be a Mapping, got {type(candidate).__name__}",
            )
        )
        return PromotionCheckResult(
            schema_version=SCHEMA_VERSION,
            allowed=False,
            candidate_id="",
            dominated_by=(),
            domination_targets=(),
            regressed_protected_keys=(),
            findings=tuple(findings),
        )

    raw_id = candidate.get(id_key)
    cand_id = str(raw_id).strip() if raw_id is not None else ""
    if not cand_id:
        findings.append(
            VerifierFinding(
                code="missing_id",
                severity="error",
                message=f"candidate missing non-empty {id_key!r}",
                field=id_key,
            )
        )

    cand_scores = _extract_scores(candidate, keys, entry_id=cand_id or None, findings=findings)

    dominated_by: list[str] = []
    domination_targets: list[str] = []
    regressed_protected: list[str] = []
    frontier_scores_list: list[tuple[str, dict[str, float]]] = []

    for idx, item in enumerate(frontier):
        if not isinstance(item, Mapping):
            findings.append(
                VerifierFinding(
                    code="invalid_entry_type",
                    severity="error",
                    message=f"frontier[{idx}] must be a Mapping, got {type(item).__name__}",
                    entry_id=f"index:{idx}",
                )
            )
            continue
        f_id = str(item.get(id_key, f"index:{idx}")).strip() or f"index:{idx}"
        if cand_id and f_id == cand_id:
            findings.append(
                VerifierFinding(
                    code="duplicate_id",
                    severity="error",
                    message=f"candidate id {cand_id!r} already exists on frontier",
                    entry_id=cand_id,
                    field=id_key,
                )
            )
        f_scores = _extract_scores(item, keys, entry_id=f_id, findings=findings)
        if f_scores is not None:
            frontier_scores_list.append((f_id, f_scores))

    if cand_scores is not None:
        for f_id, f_scores in frontier_scores_list:
            if pareto_dominates(f_scores, cand_scores, maximize=maximize):
                dominated_by.append(f_id)
                findings.append(
                    VerifierFinding(
                        code="candidate_dominated",
                        severity="error",
                        message=f"Candidate {cand_id!r} is dominated by frontier entry {f_id!r}",
                        entry_id=cand_id or None,
                    )
                )
            elif pareto_dominates(cand_scores, f_scores, maximize=maximize):
                domination_targets.append(f_id)

        if frontier_scores_list and prot_keys:
            for pk in prot_keys:
                if pk not in cand_scores:
                    continue
                is_max = _is_maximize(maximize, pk)
                if is_max:
                    best = max(fs[pk] for _, fs in frontier_scores_list)
                    if cand_scores[pk] < best - tol:
                        regressed_protected.append(pk)
                        findings.append(
                            VerifierFinding(
                                code="protected_metric_regression",
                                severity="error",
                                message=(
                                    f"Candidate {cand_id!r} regresses protected metric {pk!r}: "
                                    f"{cand_scores[pk]} < {best} (tol={tol})"
                                ),
                                entry_id=cand_id or None,
                                field=pk,
                            )
                        )
                else:
                    best = min(fs[pk] for _, fs in frontier_scores_list)
                    if cand_scores[pk] > best + tol:
                        regressed_protected.append(pk)
                        findings.append(
                            VerifierFinding(
                                code="protected_metric_regression",
                                severity="error",
                                message=(
                                    f"Candidate {cand_id!r} regresses protected metric {pk!r}: "
                                    f"{cand_scores[pk]} > {best} (tol={tol})"
                                ),
                                entry_id=cand_id or None,
                                field=pk,
                            )
                        )

    allowed = not any(f.severity == "error" for f in findings)
    return PromotionCheckResult(
        schema_version=SCHEMA_VERSION,
        allowed=allowed,
        candidate_id=cand_id,
        dominated_by=tuple(sorted(dominated_by)),
        domination_targets=tuple(sorted(domination_targets)),
        regressed_protected_keys=tuple(sorted(regressed_protected)),
        findings=tuple(findings),
    )


def verify_frontier_transition(
    before_frontier: Sequence[Mapping[str, Any]],
    after_frontier: Sequence[Mapping[str, Any]],
    *,
    objective_keys: Sequence[str],
    maximize: bool | Mapping[str, bool] = True,
    protected_keys: Sequence[str] = (),
    id_key: str = "id",
    hash_key: str | None = None,
    tolerance: float = 0.0,
) -> FrontierVerificationReport:
    """Verify monotonic non-regressing transition from ``before_frontier`` to ``after_frontier``."""
    keys = tuple(str(k) for k in objective_keys)
    prot_keys = tuple(str(k) for k in protected_keys)
    tol = _check_finite_float(tolerance)
    if tol is None or tol < 0.0:
        raise ValueError(f"tolerance must be a finite non-negative float, got {tolerance!r}")

    findings: list[VerifierFinding] = []
    before_report = verify_frontier(
        before_frontier,
        objective_keys=keys,
        maximize=maximize,
        id_key=id_key,
        hash_key=hash_key,
    )
    after_report = verify_frontier(
        after_frontier,
        objective_keys=keys,
        maximize=maximize,
        id_key=id_key,
        hash_key=hash_key,
    )

    for f in before_report.findings:
        findings.append(
            VerifierFinding(
                code=f"before_{f.code}",
                severity=f.severity,
                message=f.message,
                entry_id=f.entry_id,
                field=f.field,
            )
        )
    for f in after_report.findings:
        findings.append(
            VerifierFinding(
                code=f"after_{f.code}",
                severity=f.severity,
                message=f.message,
                entry_id=f.entry_id,
                field=f.field,
            )
        )

    before_entries: list[tuple[str, dict[str, float]]] = []
    after_entries: list[tuple[str, dict[str, float]]] = []
    for item in before_frontier:
        if isinstance(item, Mapping):
            sc = {k: _check_finite_float(item.get(k)) for k in keys}
            if all(v is not None for v in sc.values()):
                before_entries.append((str(item.get(id_key, "")), {k: float(v) for k, v in sc.items() if v is not None}))
    for item in after_frontier:
        if isinstance(item, Mapping):
            sc = {k: _check_finite_float(item.get(k)) for k in keys}
            if all(v is not None for v in sc.values()):
                after_entries.append((str(item.get(id_key, "")), {k: float(v) for k, v in sc.items() if v is not None}))

    # Monotonicity: every entry in before must remain with identical scores or be dominated by an entry in after.
    for b_id, b_scores in before_entries:
        retained = any(
            all(math.isclose(b_scores[k], a_scores[k], abs_tol=tol) for k in keys)
            for _, a_scores in after_entries
        )
        dominated_by_after = any(
            pareto_dominates(a_scores, b_scores, maximize=maximize)
            for _, a_scores in after_entries
        )
        if not (retained or dominated_by_after):
            findings.append(
                VerifierFinding(
                    code="non_monotonic_frontier_regression",
                    severity="error",
                    message=(
                        f"Prior frontier entry {b_id!r} was dropped without being retained "
                        "or dominated in the new frontier"
                    ),
                    entry_id=b_id or None,
                )
            )

    # No entry in after may be strictly dominated by an entry in before.
    for a_id, a_scores in after_entries:
        for b_id, b_scores in before_entries:
            if pareto_dominates(b_scores, a_scores, maximize=maximize):
                findings.append(
                    VerifierFinding(
                        code="after_entry_dominated_by_before",
                        severity="error",
                        message=(
                            f"New frontier entry {a_id!r} is strictly dominated by "
                            f"prior frontier entry {b_id!r}"
                        ),
                        entry_id=a_id or None,
                    )
                )
                break

    # Best-value non-regression on protected_keys.
    if before_entries and after_entries and prot_keys:
        for pk in prot_keys:
            if pk not in keys:
                continue
            is_max = _is_maximize(maximize, pk)
            if is_max:
                best_before = max(bs[pk] for _, bs in before_entries)
                best_after = max(as_[pk] for _, as_ in after_entries)
                if best_after < best_before - tol:
                    findings.append(
                        VerifierFinding(
                            code="transition_protected_regression",
                            severity="error",
                            message=(
                                f"Protected metric {pk!r} regressed across transition: "
                                f"{best_after} < {best_before} (tol={tol})"
                            ),
                            field=pk,
                        )
                    )
            else:
                best_before = min(bs[pk] for _, bs in before_entries)
                best_after = min(as_[pk] for _, as_ in after_entries)
                if best_after > best_before + tol:
                    findings.append(
                        VerifierFinding(
                            code="transition_protected_regression",
                            severity="error",
                            message=(
                                f"Protected metric {pk!r} regressed across transition: "
                                f"{best_after} > {best_before} (tol={tol})"
                            ),
                            field=pk,
                        )
                    )

    ok = not any(f.severity == "error" for f in findings)
    return FrontierVerificationReport(
        schema_version=SCHEMA_VERSION,
        ok=ok,
        frontier_size=len(after_frontier),
        findings=tuple(findings),
        verified_at_utc=_utc_now_iso(),
        frontier_digest=_compute_frontier_digest(after_frontier, keys, id_key),
    )
