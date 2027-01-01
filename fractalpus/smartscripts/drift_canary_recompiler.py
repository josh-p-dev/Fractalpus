"""Deterministic Shadow-Canary Gate for SmartScript Drift Auto-Recompilation.

Evaluates whether a recompiled SmartScript candidate may be promoted over the
active pack using deterministic System-0 checks:
- Valid, non-empty candidate manifest (fail closed on missing/corrupt/empty).
- Present baseline run receipt with integer exit code (fail closed if missing).
- Candidate shadow-canary run receipt with exit code ``0`` matching baseline.
- Required output/contract key parity against baseline.
- Atomic audit receipt persistence via ``fractalpus.fs_atomic.atomic_write_json``.

Zero LLM-only approval bypasses. Pure Python 3.10+ stdlib + internal
``fractalpus`` imports.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "CANARY_SCHEMA_VERSION",
    "DriftCanaryDecision",
    "evaluate_drift_canary_promotion",
]

CANARY_SCHEMA_VERSION = "1.0"
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_filename_segment(raw: str | None) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(raw or "unknown").strip()).strip("._-")
    return cleaned or "unknown"


def _load_json_mapping(
    source: Mapping[str, Any] | Path | str | None,
    *,
    label: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load a JSON object from an in-memory mapping or filesystem path."""
    if source is None:
        return None, f"missing_{label}"
    if isinstance(source, Mapping):
        data = dict(source)
        if not data:
            return None, f"empty_{label}"
        return data, None
    if isinstance(source, (Path, str)):
        path = Path(source)
        if not path.is_file():
            return None, f"missing_{label}_file:{path.name}"
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"unreadable_{label}:{exc}"
        if not raw_text.strip():
            return None, f"empty_{label}"
        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            return None, f"corrupt_{label}_json:{exc}"
        if not isinstance(parsed, dict):
            return None, f"corrupt_{label}_type:{type(parsed).__name__}"
        if not parsed:
            return None, f"empty_{label}"
        return parsed, None
    return None, f"invalid_{label}_source_type:{type(source).__name__}"


def _extract_output_keys(receipt: Mapping[str, Any]) -> set[str]:
    """Extract output contract keys from a run receipt mapping."""
    for map_key in ("output", "outputs"):
        val = receipt.get(map_key)
        if isinstance(val, Mapping):
            return {str(k) for k in val}
    for seq_key in ("output_keys", "required_output_keys"):
        val = receipt.get(seq_key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            return {str(item) for item in val if str(item).strip()}
    return set()


def _validate_candidate_manifest(manifest: dict[str, Any]) -> tuple[bool, tuple[str, ...]]:
    """Validate minimal structural integrity of a candidate manifest."""
    reasons: list[str] = []
    skill_id = manifest.get("skill_id") or manifest.get("id")
    if not isinstance(skill_id, str) or not skill_id.strip():
        reasons.append("invalid_candidate_manifest:missing_skill_id")
    if "schema_version" in manifest:
        sv = manifest["schema_version"]
        if not isinstance(sv, str) or not sv.strip():
            reasons.append("invalid_candidate_manifest:empty_schema_version")
    if "version" in manifest:
        ver = manifest["version"]
        if not _is_exact_int(ver) or ver < 0:
            reasons.append("invalid_candidate_manifest:invalid_version")
    return (len(reasons) == 0), tuple(reasons)


@dataclass(frozen=True)
class DriftCanaryDecision:
    """Immutable decision emitted by the SmartScript drift shadow-canary gate."""

    promoted: bool
    parity_score: float
    divergence_reasons: tuple[str, ...]
    rollback_required: bool
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CANARY_SCHEMA_VERSION,
            "promoted": bool(self.promoted),
            "parity_score": float(self.parity_score),
            "divergence_reasons": list(self.divergence_reasons),
            "rollback_required": bool(self.rollback_required),
            "receipt_path": self.receipt_path,
        }


def _persist_decision_receipt(
    decision: DriftCanaryDecision,
    *,
    receipt_path: Path | str | None,
    receipt_dir: Path | str | None,
    skill_id: str | None,
    baseline_exit_code: int | None,
    candidate_exit_code: int | None,
    expected_keys: set[str],
    actual_keys: set[str],
) -> DriftCanaryDecision:
    target: Path | None = None
    if receipt_path is not None:
        target = Path(receipt_path)
    elif receipt_dir is not None:
        safe_id = _safe_filename_segment(skill_id)
        target = Path(receipt_dir) / f"drift_canary_{safe_id}.receipt.json"
    if target is None:
        return decision

    payload = {
        **decision.to_dict(),
        "receipt_path": str(target),
        "skill_id": skill_id or "unknown",
        "evaluated_at_utc": _utc_now_iso(),
        "baseline_exit_code": baseline_exit_code,
        "candidate_exit_code": candidate_exit_code,
        "expected_output_keys": sorted(expected_keys),
        "actual_output_keys": sorted(actual_keys),
    }
    atomic_write_json(target, payload)
    return DriftCanaryDecision(
        promoted=decision.promoted,
        parity_score=decision.parity_score,
        divergence_reasons=decision.divergence_reasons,
        rollback_required=decision.rollback_required,
        receipt_path=str(target),
    )


def evaluate_drift_canary_promotion(
    baseline_receipt: Mapping[str, Any] | Path | str | None,
    candidate_receipt: Mapping[str, Any] | Path | str | None,
    candidate_manifest: Mapping[str, Any] | Path | str | None,
    *,
    required_output_keys: Sequence[str] | None = None,
    receipt_path: Path | str | None = None,
    receipt_dir: Path | str | None = None,
    skill_id: str | None = None,
) -> DriftCanaryDecision:
    """Evaluate deterministic shadow-canary parity before promoting a recompiled pack.

    Fails closed (``promoted=False``, ``rollback_required=True``, ``parity_score=0.0``)
    when the baseline receipt, candidate receipt, or candidate manifest is missing,
    empty, or corrupt.
    """
    reasons: list[str] = []

    baseline, base_err = _load_json_mapping(baseline_receipt, label="baseline_receipt")
    if base_err is not None:
        reasons.append(base_err)

    candidate, cand_err = _load_json_mapping(candidate_receipt, label="candidate_receipt")
    if cand_err is not None:
        reasons.append(cand_err)

    manifest, man_err = _load_json_mapping(candidate_manifest, label="candidate_manifest")
    if man_err is not None:
        reasons.append(man_err)
    else:
        assert manifest is not None
        manifest_ok, manifest_reasons = _validate_candidate_manifest(manifest)
        if not manifest_ok:
            reasons.extend(manifest_reasons)

    resolved_skill_id = skill_id
    if not resolved_skill_id and isinstance(manifest, Mapping):
        raw_sid = manifest.get("skill_id") or manifest.get("id")
        if isinstance(raw_sid, str) and raw_sid.strip():
            resolved_skill_id = raw_sid.strip()

    # Fail closed immediately if any required artifact is missing/corrupt/empty.
    if reasons:
        decision = DriftCanaryDecision(
            promoted=False,
            parity_score=0.0,
            divergence_reasons=tuple(reasons),
            rollback_required=True,
        )
        return _persist_decision_receipt(
            decision,
            receipt_path=receipt_path,
            receipt_dir=receipt_dir,
            skill_id=resolved_skill_id,
            baseline_exit_code=None,
            candidate_exit_code=None,
            expected_keys=set(),
            actual_keys=set(),
        )

    assert baseline is not None and candidate is not None and manifest is not None

    baseline_exit = baseline.get("exit_code")
    candidate_exit = candidate.get("exit_code")
    exit_code_failed = False

    if not _is_exact_int(baseline_exit):
        reasons.append("invalid_baseline_exit_code")
        exit_code_failed = True
        baseline_exit_int: int | None = None
    else:
        baseline_exit_int = int(baseline_exit)

    if not _is_exact_int(candidate_exit):
        reasons.append("invalid_candidate_exit_code")
        exit_code_failed = True
        candidate_exit_int: int | None = None
    else:
        candidate_exit_int = int(candidate_exit)

    if candidate_exit_int is not None and candidate_exit_int != 0:
        reasons.append(f"candidate_nonzero_exit_code:{candidate_exit_int}")
        exit_code_failed = True

    if (
        baseline_exit_int is not None
        and candidate_exit_int is not None
        and candidate_exit_int != baseline_exit_int
    ):
        reasons.append(
            f"exit_code_mismatch:baseline={baseline_exit_int},candidate={candidate_exit_int}"
        )
        exit_code_failed = True

    if candidate.get("passed") is False:
        reasons.append("candidate_reported_failed")
        exit_code_failed = True

    base_schema = baseline.get("schema_version")
    cand_schema = candidate.get("schema_version")
    if (
        isinstance(base_schema, str)
        and isinstance(cand_schema, str)
        and base_schema.strip()
        and cand_schema.strip()
        and base_schema.strip() != cand_schema.strip()
    ):
        reasons.append(
            f"schema_version_mismatch:baseline={base_schema},candidate={cand_schema}"
        )

    expected_keys = (
        {str(k) for k in required_output_keys if str(k).strip()}
        if required_output_keys is not None
        else _extract_output_keys(baseline)
    )
    actual_keys = _extract_output_keys(candidate)
    missing_keys = sorted(expected_keys - actual_keys)
    if missing_keys:
        reasons.append(f"missing_output_keys:{','.join(missing_keys)}")

    if not reasons:
        parity_score = 1.0
        promoted = True
        rollback_required = False
    else:
        promoted = False
        rollback_required = True
        if exit_code_failed or not expected_keys:
            parity_score = 0.0
        else:
            matched = len(expected_keys & actual_keys)
            parity_score = round(matched / len(expected_keys), 4)
            if parity_score >= 1.0:
                parity_score = 0.0

    decision = DriftCanaryDecision(
        promoted=promoted,
        parity_score=parity_score,
        divergence_reasons=tuple(reasons),
        rollback_required=rollback_required,
    )
    return _persist_decision_receipt(
        decision,
        receipt_path=receipt_path,
        receipt_dir=receipt_dir,
        skill_id=resolved_skill_id,
        baseline_exit_code=baseline_exit_int,
        candidate_exit_code=candidate_exit_int,
        expected_keys=expected_keys,
        actual_keys=actual_keys,
    )
