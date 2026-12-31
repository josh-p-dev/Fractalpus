# wiring-exempt: reason=OURO04 disjoint lane owns fractalpus/crystallizer; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""Rev-62 Pillar-4-compliant Strangler Deletion planner for crystallized modules.

Refuses to approve deletion of legacy Python modules unless every candidate
carries a verified replacement artifact, passed 100% canonical differential
equivalence, met the sequential anytime-valid e-value threshold, and passed
the consequential perturbation gate (SS-09..SS-11).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    MIN_E_VALUE_FLOOR,
    MIN_VECTORS_FLOOR,
    DifferentialOracleReport,
    canonical_json_bytes,
    verify_oracle_receipt,
)

__all__ = [
    "DeletionCandidate",
    "RetiredModuleSnapshot",
    "StranglerDeletionManifest",
    "StranglerRollbackReceipt",
    "execute_strangler_deletion",
    "plan_strangler_deletion",
    "restore_from_rollback_receipt",
]

_PRODUCER_ID = "fractalpus.crystallizer.strangler_deleter"
_CONSUMER_ID = "fractalpus.crystallizer.pipeline"


@dataclass(frozen=True)
class DeletionCandidate:
    """Candidate legacy Python module evaluated for strangler deletion."""

    module_path: str
    loc: int
    invoked: int = 0
    replacement_path: str | None = None
    replacement_kind: str = ""
    oracle_report: DifferentialOracleReport | None = None
    artifact_verified: bool = False
    observation_waves: int = 0
    taste_decision: str = "act"
    ephemeral_mind_decision: str = "act"

    def to_dict(self) -> dict[str, Any]:
        """Serialize this candidate to a JSON-compatible dictionary."""
        return {
            "module_path": self.module_path,
            "loc": self.loc,
            "invoked": self.invoked,
            "replacement_path": self.replacement_path,
            "replacement_kind": self.replacement_kind,
            "oracle_report": (
                self.oracle_report.to_dict() if self.oracle_report is not None else None
            ),
            "artifact_verified": self.artifact_verified,
            "observation_waves": self.observation_waves,
            "taste_decision": self.taste_decision,
            "ephemeral_mind_decision": self.ephemeral_mind_decision,
        }


@dataclass(frozen=True)
class StranglerDeletionManifest:
    """Signed decision manifest for strangler deletion of legacy Python modules."""

    status: Literal["approved_delete", "blocked"]
    pr_title: str
    delete_paths: tuple[str, ...]
    blocked_paths: dict[str, str]
    total_loc_reclaimed: int
    replacements: dict[str, str]
    oracle_digests: dict[str, str]
    manifest_sha256: str
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this manifest to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "pr_title": self.pr_title,
            "delete_paths": list(self.delete_paths),
            "blocked_paths": dict(self.blocked_paths),
            "total_loc_reclaimed": self.total_loc_reclaimed,
            "replacements": dict(self.replacements),
            "oracle_digests": dict(self.oracle_digests),
            "manifest_sha256": self.manifest_sha256,
            "decision_effect": dict(self.decision_effect),
        }


def _evaluate_candidate(
    candidate: DeletionCandidate,
    e_value_threshold: float,
) -> str | None:
    """Return a block reason string, or None iff the candidate passes all Pillar-4 gates."""
    effective_threshold = max(float(e_value_threshold), MIN_E_VALUE_FLOOR)
    if candidate.taste_decision != "act":
        return f"taste_sauce_blocked:{candidate.taste_decision}"
    if candidate.ephemeral_mind_decision != "act":
        return f"ephemeral_mind_blocked:{candidate.ephemeral_mind_decision}"

    oracle = candidate.oracle_report
    has_replacement = bool(candidate.replacement_path and candidate.replacement_path.strip())
    oracle_meets_floor = (
        oracle is not None
        and oracle.passed
        and oracle.canonical_equivalence
        and len(oracle.mismatches) == 0
        and oracle.exact_matches == oracle.total_vectors
        and oracle.total_vectors >= MIN_VECTORS_FLOOR
        and math.isfinite(oracle.e_value)
        and oracle.e_value >= effective_threshold
        and oracle.perturbation_consequential
    )
    proven_replacement = (
        has_replacement
        and oracle_meets_floor
        and candidate.artifact_verified is True
        and candidate.observation_waves >= 1
    )

    if not (candidate.invoked > 0 or proven_replacement):
        return "invoked_zero_without_proven_replacement"
    if oracle is None:
        return "missing_differential_oracle_report"
    if not oracle.canonical_equivalence or len(oracle.mismatches) != 0:
        return "canonical_equivalence_failed"
    if oracle.total_vectors < MIN_VECTORS_FLOOR:
        return "insufficient_oracle_vectors"
    if oracle.exact_matches != oracle.total_vectors:
        return "exact_match_count_mismatch"
    if not math.isfinite(oracle.e_value) or not (oracle.e_value >= effective_threshold):
        return "e_value_below_threshold"
    if not oracle.perturbation_consequential:
        return "perturbation_gate_failed"
    if not has_replacement:
        return "missing_replacement_artifact"
    if candidate.artifact_verified is not True:
        return "replacement_artifact_unverified"
    if not oracle.passed:
        return "differential_oracle_failed"
    return None


def _build_pr_title(
    status: Literal["approved_delete", "blocked"],
    candidates_count: int,
    delete_paths: tuple[str, ...],
    blocked_paths: dict[str, str],
) -> str:
    if status == "approved_delete":
        return f"[DELETE] Strangler deletion of {', '.join(delete_paths)}"
    if candidates_count == 0:
        return "[BLOCKED] Strangler deletion blocked (no candidates)"
    return (
        f"[BLOCKED] Strangler deletion blocked "
        f"({len(blocked_paths)} blocked, {len(delete_paths)} eligible)"
    )


def plan_strangler_deletion(
    candidates: Sequence[DeletionCandidate],
    *,
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    ops_dir: Path | str | None = None,
) -> StranglerDeletionManifest:
    """Evaluate deletion candidates under Rev-62 Pillar-4 hard-block rules.

    When ``ops_dir`` is provided, records a provenance decision entry via
    ``fractalpus.merkle_provenance.ledger.record_provenance_decision``.
    """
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
    threshold = float(e_value_threshold)

    approved_by_path: dict[str, tuple[str, str, int]] = {}
    blocked_paths: dict[str, str] = {}

    for candidate in candidates:
        block_reason = _evaluate_candidate(candidate, threshold)
        if block_reason is not None:
            # Fail-closed on duplicate module_path entries: any block overrides prior approval.
            blocked_paths[candidate.module_path] = block_reason
            approved_by_path.pop(candidate.module_path, None)
            continue
        if candidate.module_path in blocked_paths:
            continue
        assert candidate.replacement_path is not None
        assert candidate.oracle_report is not None
        approved_by_path[candidate.module_path] = (
            candidate.replacement_path,
            candidate.oracle_report.report_sha256,
            max(0, int(candidate.loc)),
        )

    delete_paths = tuple(approved_by_path.keys())
    replacements = {path: val[0] for path, val in approved_by_path.items()}
    oracle_digests = {path: val[1] for path, val in approved_by_path.items()}
    total_loc_reclaimed = sum(val[2] for val in approved_by_path.values())
    status: Literal["approved_delete", "blocked"] = (
        "approved_delete"
        if len(delete_paths) > 0 and len(blocked_paths) == 0
        else "blocked"
    )
    pr_title = _build_pr_title(status, len(candidates), delete_paths, blocked_paths)

    core_manifest: dict[str, Any] = {
        "status": status,
        "pr_title": pr_title,
        "delete_paths": list(delete_paths),
        "blocked_paths": blocked_paths,
        "total_loc_reclaimed": total_loc_reclaimed,
        "replacements": replacements,
        "oracle_digests": oracle_digests,
    }
    manifest_sha256 = hashlib.sha256(
        canonical_json_bytes(core_manifest).encode("utf-8")
    ).hexdigest()

    after_state = "approved_delete" if status == "approved_delete" else "deletion_blocked"
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _PRODUCER_ID,
        "consumer_id": _CONSUMER_ID,
        "behavioral_delta": {
            "before": "legacy_python_retained",
            "after": after_state,
        },
        "status": status,
        "delete_count": len(delete_paths),
        "blocked_count": len(blocked_paths),
        "manifest_sha256": manifest_sha256,
    }

    if ops_dir is not None:
        from fractalpus.merkle_provenance.ledger import record_provenance_decision

        record_provenance_decision(
            _PRODUCER_ID,
            surface="crystallizer.strangler_deleter",
            event="plan_strangler_deletion",
            consumer=_CONSUMER_ID,
            before="legacy_python_retained",
            after=after_state,
            ops_dir=Path(ops_dir),
            status=status,
            delete_count=len(delete_paths),
            blocked_count=len(blocked_paths),
            total_loc_reclaimed=total_loc_reclaimed,
            manifest_sha256=manifest_sha256,
        )

    return StranglerDeletionManifest(
        status=status,
        pr_title=pr_title,
        delete_paths=delete_paths,
        blocked_paths=blocked_paths,
        total_loc_reclaimed=total_loc_reclaimed,
        replacements=replacements,
        oracle_digests=oracle_digests,
        manifest_sha256=manifest_sha256,
        decision_effect=decision_effect,
    )


@dataclass(frozen=True)
class RetiredModuleSnapshot:
    """Snapshot of a superseded Python module captured prior to strangler deletion."""

    module_path: str
    original_source: str
    original_sha256: str
    replacement_path: str
    oracle_report_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this snapshot to a JSON-compatible dictionary."""
        return {
            "module_path": self.module_path,
            "original_source": self.original_source,
            "original_sha256": self.original_sha256,
            "replacement_path": self.replacement_path,
            "oracle_report_sha256": self.oracle_report_sha256,
        }


@dataclass(frozen=True)
class StranglerRollbackReceipt:
    """Verifiable rollback receipt emitted by :func:`execute_strangler_deletion`."""

    status: Literal["deleted", "blocked"]
    manifest_sha256: str
    retired_modules: tuple[RetiredModuleSnapshot, ...]
    blocked_paths: dict[str, str]
    rollback_sha256: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this rollback receipt to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "manifest_sha256": self.manifest_sha256,
            "retired_modules": [snap.to_dict() for snap in self.retired_modules],
            "blocked_paths": dict(self.blocked_paths),
            "rollback_sha256": self.rollback_sha256,
            "receipt_path": self.receipt_path,
        }


def _compute_rollback_sha256(
    status: Literal["deleted", "blocked"],
    manifest_sha256: str,
    retired_modules: tuple[RetiredModuleSnapshot, ...],
    blocked_paths: dict[str, str],
) -> str:
    payload = {
        "status": status,
        "manifest_sha256": manifest_sha256,
        "retired_modules": [snap.to_dict() for snap in retired_modules],
        "blocked_paths": dict(blocked_paths),
    }
    return hashlib.sha256(canonical_json_bytes(payload).encode("utf-8")).hexdigest()


def _resolve_within_root(root: Path, rel_path: str) -> Path | None:
    """Resolve *rel_path* under *root*, returning None if it escapes *root*."""
    try:
        resolved = (root / rel_path).resolve()
    except OSError:
        return None
    if resolved == root or not resolved.is_relative_to(root):
        return None
    return resolved


def execute_strangler_deletion(
    candidates: Sequence[DeletionCandidate],
    *,
    repo_root: Path | str,
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    ops_dir: Path | str | None = None,
) -> StranglerRollbackReceipt:
    """Safely delete superseded Python modules gated on verified oracle receipts.

    Captures full UTF-8 source snapshots and SHA-256 digests before unlinking any
    file so every deletion can be deterministically rolled back via
    :func:`restore_from_rollback_receipt`.
    """
    manifest = plan_strangler_deletion(
        candidates,
        e_value_threshold=e_value_threshold,
        ops_dir=ops_dir,
    )
    if manifest.status != "approved_delete":
        blocked = dict(manifest.blocked_paths)
        return StranglerRollbackReceipt(
            status="blocked",
            manifest_sha256=manifest.manifest_sha256,
            retired_modules=(),
            blocked_paths=blocked,
            rollback_sha256=_compute_rollback_sha256(
                "blocked",
                manifest.manifest_sha256,
                (),
                blocked,
            ),
            receipt_path=None,
        )

    root = Path(repo_root).resolve()
    staged: list[tuple[Path, RetiredModuleSnapshot]] = []
    preflight_blocked: dict[str, str] = {}

    for candidate in candidates:
        if candidate.module_path not in manifest.delete_paths:
            continue
        if candidate.oracle_report is None:
            preflight_blocked[candidate.module_path] = "oracle_receipt_invalid:missing_oracle"
            continue
        receipt_ok, receipt_reason = verify_oracle_receipt(candidate.oracle_report)
        if not receipt_ok:
            preflight_blocked[candidate.module_path] = (
                f"oracle_receipt_invalid:{receipt_reason}"
            )

    if preflight_blocked:
        return StranglerRollbackReceipt(
            status="blocked",
            manifest_sha256=manifest.manifest_sha256,
            retired_modules=(),
            blocked_paths=preflight_blocked,
            rollback_sha256=_compute_rollback_sha256(
                "blocked",
                manifest.manifest_sha256,
                (),
                preflight_blocked,
            ),
            receipt_path=None,
        )

    for rel_path in manifest.delete_paths:
        target = _resolve_within_root(root, rel_path)
        if target is None:
            preflight_blocked[rel_path] = "path_escapes_repo_root"
            continue
        if not target.is_file():
            preflight_blocked[rel_path] = "target_file_missing"
            continue
        try:
            original_source = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            preflight_blocked[rel_path] = f"target_read_failed:{type(exc).__name__}"
            continue
        original_sha256 = hashlib.sha256(original_source.encode("utf-8")).hexdigest()
        staged.append(
            (
                target,
                RetiredModuleSnapshot(
                    module_path=rel_path,
                    original_source=original_source,
                    original_sha256=original_sha256,
                    replacement_path=manifest.replacements[rel_path],
                    oracle_report_sha256=manifest.oracle_digests[rel_path],
                ),
            )
        )

    if preflight_blocked:
        return StranglerRollbackReceipt(
            status="blocked",
            manifest_sha256=manifest.manifest_sha256,
            retired_modules=(),
            blocked_paths=preflight_blocked,
            rollback_sha256=_compute_rollback_sha256(
                "blocked",
                manifest.manifest_sha256,
                (),
                preflight_blocked,
            ),
            receipt_path=None,
        )

    retired_modules = tuple(snap for _target, snap in staged)
    rollback_sha256 = _compute_rollback_sha256(
        "deleted",
        manifest.manifest_sha256,
        retired_modules,
        {},
    )

    receipt_path_str: str | None = None
    if ops_dir is not None:
        out_dir = Path(ops_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        receipt_file = out_dir / f"strangler_rollback_{manifest.manifest_sha256[:12]}.json"
        receipt_path_str = str(receipt_file)
        receipt_payload = StranglerRollbackReceipt(
            status="deleted",
            manifest_sha256=manifest.manifest_sha256,
            retired_modules=retired_modules,
            blocked_paths={},
            rollback_sha256=rollback_sha256,
            receipt_path=receipt_path_str,
        ).to_dict()
        receipt_file.write_text(
            json.dumps(receipt_payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    for target, _snap in staged:
        target.unlink()

    return StranglerRollbackReceipt(
        status="deleted",
        manifest_sha256=manifest.manifest_sha256,
        retired_modules=retired_modules,
        blocked_paths={},
        rollback_sha256=rollback_sha256,
        receipt_path=receipt_path_str,
    )


def restore_from_rollback_receipt(
    receipt: StranglerRollbackReceipt,
    *,
    repo_root: Path | str,
) -> tuple[str, ...]:
    """Restore retired Python modules from a verified :class:`StranglerRollbackReceipt`."""
    if receipt.status != "deleted":
        raise ValueError(
            f"Cannot restore from non-deleted receipt status: {receipt.status!r}"
        )
    expected_rollback_sha256 = _compute_rollback_sha256(
        receipt.status,
        receipt.manifest_sha256,
        receipt.retired_modules,
        receipt.blocked_paths,
    )
    if receipt.rollback_sha256 != expected_rollback_sha256:
        raise ValueError(
            f"Rollback receipt digest mismatch: "
            f"expected {expected_rollback_sha256}, got {receipt.rollback_sha256}"
        )

    root = Path(repo_root).resolve()
    restored: list[str] = []

    for snap in receipt.retired_modules:
        target = _resolve_within_root(root, snap.module_path)
        if target is None:
            raise ValueError(
                f"Rollback path escapes repo_root: {snap.module_path!r}"
            )
        actual_sha256 = hashlib.sha256(snap.original_source.encode("utf-8")).hexdigest()
        if actual_sha256 != snap.original_sha256:
            raise ValueError(
                f"Rollback integrity mismatch for {snap.module_path!r}: "
                f"expected {snap.original_sha256}, got {actual_sha256}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(snap.original_source, encoding="utf-8")
        restored.append(snap.module_path)

    return tuple(restored)
