"""Fail-closed attribution & non-zero savings gate for SmartScript execution receipts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

UNKNOWN_SKILL_ID_MARKERS = frozenset(
    {
        "",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "unset",
        "missing",
        "unattributed",
        "tbd",
    }
)
DEFAULT_TOKENS_SAVED_PER_STEP = 120
DEFAULT_BASELINE_LATENCY_MS_PER_STEP = 1500.0
MIN_NON_ZERO_LATENCY_SAVED_MS = 1.0

WORKFLOW_CLASS_END_USER = "end_user_workflow"
WORKFLOW_CLASS_PLUMBING = "internal_plumbing"
WORKFLOW_CLASS_SYNTHETIC = "synthetic_non_live"
VALID_WORKFLOW_CLASSES = frozenset(
    {
        WORKFLOW_CLASS_END_USER,
        WORKFLOW_CLASS_PLUMBING,
        WORKFLOW_CLASS_SYNTHETIC,
    }
)
INTERNAL_PLUMBING_SKILL_IDS = frozenset(
    {
        "pulse",
        "py-lint",
        "py-test",
        "blood-check",
        "blood-test",
        "node-test",
        "fleet_recompile_guard",
        "fleet-recompile-guard",
        "lint",
        "test",
        "health-check",
        "heartbeat",
        "watchdog",
    }
)
LIVE_PROVENANCE_VALUES = frozenset(
    {"live", "live_execution", "production", "user", "cli", "runtime"}
)
SYNTHETIC_PROVENANCE_VALUES = frozenset(
    {
        "synthetic",
        "synthetic_test",
        "test",
        "dry_run",
        "dry-run",
        "fixture",
        "mock",
        "simulation",
        "simulated",
    }
)
PLUMBING_TAGS = frozenset({"plumbing", "internal_plumbing", "internal", "infra", "ci_plumbing"})
_SYNTHETIC_MODES = frozenset({"dry_run", "synthetic", "test", "mock"})

_VALID_SKILL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9._:/-]+")


@dataclass(frozen=True)
class ReceiptAttributionVerdict:
    """Structured verdict emitted by `evaluate_receipt_attribution`."""

    passed: bool
    verdict: str  # "accepted" | "resolved" | "rejected"
    reason: str
    skill_id: str | None
    skill_id_source: str
    is_live_effective: bool
    tokens_saved_est: int
    baseline_tokens_saved: int
    latency_saved_ms: float
    savings_basis: str
    executed_steps: int
    workflow_class: str = WORKFLOW_CLASS_END_USER
    provenance: str = "unspecified"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ReceiptAttributionError(ValueError):
    """Raised when `enforce_receipt_attribution` rejects a receipt in strict mode."""

    def __init__(self, message: str, verdict: ReceiptAttributionVerdict) -> None:
        super().__init__(message)
        self.verdict = verdict


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set_field(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    elif hasattr(obj, name):
        setattr(obj, name, value)


def _is_valid_skill_id(candidate: Any) -> str | None:
    if not isinstance(candidate, str):
        return None
    cleaned = candidate.strip()
    if cleaned.lower() in UNKNOWN_SKILL_ID_MARKERS:
        return None
    if not _VALID_SKILL_ID_RE.match(cleaned):
        return None
    return cleaned


def _slugify_workflow_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if cleaned in UNKNOWN_SKILL_ID_MARKERS:
        return None
    slug = _SLUG_NON_ALNUM_RE.sub("-", cleaned).strip("-._:/")
    if not slug or slug in UNKNOWN_SKILL_ID_MARKERS:
        return None
    return _is_valid_skill_id(slug)


def resolve_canonical_skill_id(
    skill_id: Any,
    *,
    receipt: Any = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str | None, str]:
    """Resolve a canonical `skill_id` from explicit input, receipt fields, or context."""
    explicit = _is_valid_skill_id(skill_id)
    if explicit is not None:
        return explicit, "explicit_skill_id"

    if receipt is not None:
        for field_name in ("smartscript", "capability_id"):
            resolved = _is_valid_skill_id(_get_field(receipt, field_name))
            if resolved is not None:
                return resolved, f"receipt.{field_name}"
        slug = _slugify_workflow_name(_get_field(receipt, "workflow_name"))
        if slug is not None:
            return slug, "receipt.workflow_name"

    if context is not None:
        for key in ("skill_id", "spec_id", "smartscript"):
            resolved = _is_valid_skill_id(context.get(key))
            if resolved is not None:
                return resolved, f"context.{key}"
        slug = _slugify_workflow_name(context.get("workflow_name"))
        if slug is not None:
            return slug, "context.workflow_name"

    return None, "unresolved"


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _count_executed_steps(receipt: Any) -> tuple[int, bool]:
    step_outputs = _get_field(receipt, "step_outputs")
    if isinstance(step_outputs, list) and step_outputs:
        executed = sum(
            1
            for step in step_outputs
            if not (isinstance(step, Mapping) and bool(step.get("skipped", False)))
        )
        return executed, executed == 0
    return 1, False


_MISSING = object()


def _has_field(obj: Any, name: str) -> bool:
    if isinstance(obj, Mapping):
        return name in obj
    return hasattr(obj, name)


def _get_field_checked(obj: Any, name: str) -> tuple[bool, Any]:
    if isinstance(obj, Mapping):
        if name in obj:
            return True, obj[name]
        return False, _MISSING
    if hasattr(obj, name):
        value = getattr(obj, name)
        if value is None:
            return False, _MISSING
        return True, value
    return False, _MISSING


def _normalize_tags(value: Any) -> set[str]:
    if isinstance(value, str):
        return {part.strip().lower() for part in value.split(",") if part.strip()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip().lower() for item in value if str(item).strip()}
    return set()


def classify_workflow(
    receipt: Any,
    *,
    skill_id: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str, bool]:
    """Classify a receipt into `(workflow_class, provenance, provenance_valid)`.

    Precedence prevents vanity inflation:
    1. Explicit invalid/forged/empty provenance -> `(synthetic_non_live, raw, False)`.
    2. Synthetic provenance, dry-run mode/flag, or synthetic workflow tag -> `synthetic_non_live`.
    3. Plumbing skill ID, plumbing tag/category, or plumbing flag -> `internal_plumbing`.
    4. Otherwise -> `end_user_workflow`.
    """
    present, raw_prov = _get_field_checked(receipt, "provenance")
    if not present and context is not None and "provenance" in context:
        present, raw_prov = True, context["provenance"]

    if present:
        if not isinstance(raw_prov, str):
            return WORKFLOW_CLASS_SYNTHETIC, str(raw_prov), False
        prov = raw_prov.strip().lower()
        if not prov:
            return WORKFLOW_CLASS_SYNTHETIC, "", False
        if prov not in LIVE_PROVENANCE_VALUES and prov not in SYNTHETIC_PROVENANCE_VALUES:
            return WORKFLOW_CLASS_SYNTHETIC, prov, False
    else:
        prov = "unspecified"

    exec_mode = str(_get_field(receipt, "execution_mode", "") or "").strip().lower()
    hit_or_miss = str(_get_field(receipt, "hit_or_miss", "") or "").strip().lower()
    explicit_class = str(_get_field(receipt, "workflow_class", "") or "").strip().lower()
    if not explicit_class and context is not None:
        explicit_class = str(context.get("workflow_class", "") or "").strip().lower()

    if (
        prov in SYNTHETIC_PROVENANCE_VALUES
        or bool(_get_field(receipt, "dry_run", False))
        or bool(_get_field(receipt, "synthetic", False))
        or exec_mode in _SYNTHETIC_MODES
        or hit_or_miss in _SYNTHETIC_MODES
        or explicit_class == WORKFLOW_CLASS_SYNTHETIC
    ):
        return WORKFLOW_CLASS_SYNTHETIC, prov, True

    resolved_skill = (skill_id or "").strip().lower()
    if not resolved_skill:
        candidate, _ = resolve_canonical_skill_id(
            _get_field(receipt, "skill_id"),
            receipt=receipt,
            context=context,
        )
        resolved_skill = (candidate or "").strip().lower()

    tags = _normalize_tags(_get_field(receipt, "tags"))
    if context is not None:
        tags |= _normalize_tags(context.get("tags"))
    category = str(_get_field(receipt, "category", "") or "").strip().lower()
    kind = str(_get_field(receipt, "kind", "") or "").strip().lower()
    tier = str(_get_field(receipt, "tier", "") or "").strip().lower()
    is_plumbing_flag = bool(_get_field(receipt, "is_plumbing", False)) or bool(
        _get_field(receipt, "plumbing", False)
    )

    if (
        explicit_class == WORKFLOW_CLASS_PLUMBING
        or is_plumbing_flag
        or resolved_skill in INTERNAL_PLUMBING_SKILL_IDS
        or bool(tags & PLUMBING_TAGS)
        or category in PLUMBING_TAGS
        or kind in PLUMBING_TAGS
        or tier in PLUMBING_TAGS
    ):
        return WORKFLOW_CLASS_PLUMBING, prov, True

    return WORKFLOW_CLASS_END_USER, prov, True


def _is_live_effective_receipt(receipt: Any, zero_non_skipped: bool) -> bool:
    success = bool(_get_field(receipt, "success", False))
    if not success:
        return False
    if bool(_get_field(receipt, "dry_run", False)):
        return False
    if bool(_get_field(receipt, "synthetic", False)):
        return False
    if str(_get_field(receipt, "execution_mode", "") or "").strip().lower() in _SYNTHETIC_MODES:
        return False
    if str(_get_field(receipt, "hit_or_miss", "") or "").strip().lower() in _SYNTHETIC_MODES:
        return False
    present, raw_prov = _get_field_checked(receipt, "provenance")
    if (
        present
        and isinstance(raw_prov, str)
        and raw_prov.strip().lower() in SYNTHETIC_PROVENANCE_VALUES
    ):
        return False
    return not zero_non_skipped


def compute_savings_attribution(
    receipt: Any,
    *,
    context: Mapping[str, Any] | None = None,
    allow_estimate: bool = True,
) -> tuple[int, float, str, int]:
    """Compute `(tokens_saved_est, latency_saved_ms, savings_basis, executed_steps)`."""
    executed_steps, zero_non_skipped = _count_executed_steps(receipt)
    if not _is_live_effective_receipt(receipt, zero_non_skipped):
        return 0, 0.0, "non_live_or_unsuccessful", executed_steps

    tokens_used = max(0, _to_int(_get_field(receipt, "tokens_used", 0), 0))
    latency_ms = max(0.0, _to_float(_get_field(receipt, "latency_ms", 0.0), 0.0))

    measured_baseline_tokens = _get_field(receipt, "measured_baseline_tokens")
    existing_baseline_tokens_saved = _to_int(_get_field(receipt, "baseline_tokens_saved", 0), 0)
    existing_tokens_saved_est = _to_int(_get_field(receipt, "tokens_saved_est", 0), 0)
    context_baseline_tokens = context.get("baseline_tokens_est") if context is not None else None

    tokens_saved = 0
    savings_basis = "none"
    if measured_baseline_tokens is not None:
        delta = _to_int(measured_baseline_tokens, 0) - tokens_used
        if delta > 0:
            tokens_saved = delta
            savings_basis = "measured_baseline"
    if tokens_saved <= 0:
        existing_pos = max(existing_baseline_tokens_saved, existing_tokens_saved_est)
        if existing_pos > 0:
            tokens_saved = existing_pos
            savings_basis = "existing_receipt"
    if tokens_saved <= 0 and context_baseline_tokens is not None:
        delta = _to_int(context_baseline_tokens, 0) - tokens_used
        if delta > 0:
            tokens_saved = delta
            savings_basis = "context_baseline"
    if tokens_saved <= 0 and allow_estimate:
        tokens_saved = max(1, executed_steps) * DEFAULT_TOKENS_SAVED_PER_STEP
        savings_basis = "step_context_estimate"

    measured_baseline_latency = _get_field(receipt, "measured_baseline_latency")
    existing_latency_saved = _to_float(_get_field(receipt, "latency_saved_ms", 0.0), 0.0)
    context_baseline_latency = context.get("baseline_latency_ms") if context is not None else None

    latency_saved = 0.0
    if measured_baseline_latency is not None:
        lat_delta = _to_float(measured_baseline_latency, 0.0) - latency_ms
        if lat_delta > 0.0:
            latency_saved = lat_delta
    if latency_saved <= 0.0 and existing_latency_saved > 0.0:
        latency_saved = existing_latency_saved
    if latency_saved <= 0.0 and context_baseline_latency is not None:
        lat_delta = _to_float(context_baseline_latency, 0.0) - latency_ms
        if lat_delta > 0.0:
            latency_saved = lat_delta
    if latency_saved <= 0.0 and allow_estimate:
        estimated_baseline = max(
            latency_ms + MIN_NON_ZERO_LATENCY_SAVED_MS,
            max(1, executed_steps) * DEFAULT_BASELINE_LATENCY_MS_PER_STEP,
        )
        latency_saved = max(MIN_NON_ZERO_LATENCY_SAVED_MS, estimated_baseline - latency_ms)

    return tokens_saved, float(latency_saved), savings_basis, executed_steps


def evaluate_receipt_attribution(
    receipt: Any,
    *,
    context: Mapping[str, Any] | None = None,
    allow_estimate: bool = True,
    require_provenance: bool = False,
) -> ReceiptAttributionVerdict:
    """Evaluate a receipt for canonical `skill_id`, provenance, and non-zero live savings."""
    raw_skill_id = _get_field(receipt, "skill_id")
    resolved_skill_id, skill_id_source = resolve_canonical_skill_id(
        raw_skill_id, receipt=receipt, context=context
    )
    workflow_class, provenance, provenance_valid = classify_workflow(
        receipt, skill_id=resolved_skill_id, context=context
    )
    _, zero_non_skipped = _count_executed_steps(receipt)
    is_live_effective = _is_live_effective_receipt(receipt, zero_non_skipped)
    tokens_saved, latency_saved, savings_basis, executed_steps = compute_savings_attribution(
        receipt, context=context, allow_estimate=allow_estimate
    )

    if not provenance_valid or (require_provenance and provenance == "unspecified"):
        return ReceiptAttributionVerdict(
            passed=False,
            verdict="rejected",
            reason="invalid_or_missing_provenance",
            skill_id=resolved_skill_id,
            skill_id_source=skill_id_source,
            is_live_effective=False,
            tokens_saved_est=0,
            baseline_tokens_saved=0,
            latency_saved_ms=0.0,
            savings_basis="rejected_provenance",
            executed_steps=executed_steps,
            workflow_class=WORKFLOW_CLASS_SYNTHETIC,
            provenance=provenance,
        )

    if resolved_skill_id is None:
        return ReceiptAttributionVerdict(
            passed=False,
            verdict="rejected",
            reason="missing_or_unknown_skill_id",
            skill_id=None,
            skill_id_source=skill_id_source,
            is_live_effective=is_live_effective,
            tokens_saved_est=tokens_saved,
            baseline_tokens_saved=tokens_saved,
            latency_saved_ms=latency_saved,
            savings_basis=savings_basis,
            executed_steps=executed_steps,
            workflow_class=workflow_class,
            provenance=provenance,
        )

    if is_live_effective and (tokens_saved <= 0 or latency_saved <= 0.0):
        return ReceiptAttributionVerdict(
            passed=False,
            verdict="rejected",
            reason="zero_savings_on_live_execution",
            skill_id=resolved_skill_id,
            skill_id_source=skill_id_source,
            is_live_effective=is_live_effective,
            tokens_saved_est=tokens_saved,
            baseline_tokens_saved=tokens_saved,
            latency_saved_ms=latency_saved,
            savings_basis=savings_basis,
            executed_steps=executed_steps,
            workflow_class=workflow_class,
            provenance=provenance,
        )

    verdict_kind = "accepted" if skill_id_source == "explicit_skill_id" else "resolved"
    return ReceiptAttributionVerdict(
        passed=True,
        verdict=verdict_kind,
        reason="ok",
        skill_id=resolved_skill_id,
        skill_id_source=skill_id_source,
        is_live_effective=is_live_effective,
        tokens_saved_est=tokens_saved,
        baseline_tokens_saved=tokens_saved,
        latency_saved_ms=latency_saved,
        savings_basis=savings_basis,
        executed_steps=executed_steps,
        workflow_class=workflow_class,
        provenance=provenance,
    )


def enforce_receipt_attribution(
    receipt: Any,
    *,
    context: Mapping[str, Any] | None = None,
    allow_estimate: bool = True,
    strict: bool = True,
    require_provenance: bool = False,
) -> ReceiptAttributionVerdict:
    """Enforce receipt attribution and mutate resolved `skill_id` / savings fields."""
    verdict = evaluate_receipt_attribution(
        receipt,
        context=context,
        allow_estimate=allow_estimate,
        require_provenance=require_provenance,
    )
    if not verdict.passed and strict:
        raise ReceiptAttributionError(
            f"Receipt attribution rejected ({verdict.reason}): "
            f"skill_id={verdict.skill_id!r}, tokens_saved={verdict.tokens_saved_est}, "
            f"latency_saved_ms={verdict.latency_saved_ms}, provenance={verdict.provenance!r}",
            verdict,
        )

    if verdict.skill_id is not None:
        _set_field(receipt, "skill_id", verdict.skill_id)
    if isinstance(receipt, dict):
        receipt["workflow_class"] = verdict.workflow_class
        if verdict.provenance != "unspecified":
            receipt["provenance"] = verdict.provenance
    if verdict.is_live_effective:
        _set_field(receipt, "baseline_tokens_saved", verdict.baseline_tokens_saved)
        _set_field(receipt, "tokens_saved_est", verdict.tokens_saved_est)
        if isinstance(receipt, dict):
            receipt["latency_saved_ms"] = verdict.latency_saved_ms
            receipt["savings_basis"] = verdict.savings_basis
            receipt["skill_id_source"] = verdict.skill_id_source
    return verdict


def audit_receipt_log(
    receipt_log_path: Path | str,
    *,
    allow_estimate: bool = False,
    require_provenance: bool = False,
) -> dict[str, Any]:
    """Audit a JSONL execution receipt log and return aggregate attribution metrics."""
    path = Path(receipt_log_path)
    total_receipts = 0
    passed_count = 0
    rejected_count = 0
    resolved_from_fallback_count = 0
    unknown_skill_id_count = 0
    zero_savings_live_count = 0
    invalid_provenance_count = 0
    total_tokens_saved = 0
    total_latency_saved_ms = 0.0
    rejected_samples: list[dict[str, Any]] = []

    workflow_class_counts: dict[str, int] = {
        WORKFLOW_CLASS_END_USER: 0,
        WORKFLOW_CLASS_PLUMBING: 0,
        WORKFLOW_CLASS_SYNTHETIC: 0,
    }
    end_user_passed_count = 0
    end_user_rejected_count = 0
    end_user_tokens_saved = 0
    end_user_latency_saved_ms = 0.0
    plumbing_tokens_saved = 0
    plumbing_latency_saved_ms = 0.0
    synthetic_tokens_saved = 0
    synthetic_latency_saved_ms = 0.0

    if path.exists():
        with path.open("r", encoding="utf-8") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                total_receipts += 1
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    rejected_count += 1
                    workflow_class_counts[WORKFLOW_CLASS_SYNTHETIC] += 1
                    if len(rejected_samples) < 20:
                        rejected_samples.append(
                            {"line": line_number, "reason": f"invalid_json: {exc}"}
                        )
                    continue
                verdict = evaluate_receipt_attribution(
                    row,
                    allow_estimate=allow_estimate,
                    require_provenance=require_provenance,
                )
                wf_class = verdict.workflow_class
                workflow_class_counts[wf_class] = workflow_class_counts.get(wf_class, 0) + 1

                if verdict.passed:
                    passed_count += 1
                    if verdict.verdict == "resolved":
                        resolved_from_fallback_count += 1
                    total_tokens_saved += verdict.tokens_saved_est
                    total_latency_saved_ms += verdict.latency_saved_ms
                    if wf_class == WORKFLOW_CLASS_END_USER:
                        end_user_passed_count += 1
                        end_user_tokens_saved += verdict.tokens_saved_est
                        end_user_latency_saved_ms += verdict.latency_saved_ms
                    elif wf_class == WORKFLOW_CLASS_PLUMBING:
                        plumbing_tokens_saved += verdict.tokens_saved_est
                        plumbing_latency_saved_ms += verdict.latency_saved_ms
                    else:
                        synthetic_tokens_saved += verdict.tokens_saved_est
                        synthetic_latency_saved_ms += verdict.latency_saved_ms
                else:
                    rejected_count += 1
                    if wf_class == WORKFLOW_CLASS_END_USER:
                        end_user_rejected_count += 1
                    if verdict.reason == "missing_or_unknown_skill_id":
                        unknown_skill_id_count += 1
                    elif verdict.reason == "zero_savings_on_live_execution":
                        zero_savings_live_count += 1
                    elif verdict.reason == "invalid_or_missing_provenance":
                        invalid_provenance_count += 1
                    if len(rejected_samples) < 20:
                        rejected_samples.append(
                            {
                                "line": line_number,
                                "reason": verdict.reason,
                                "skill_id": verdict.skill_id,
                                "skill_id_source": verdict.skill_id_source,
                                "workflow_class": verdict.workflow_class,
                                "provenance": verdict.provenance,
                            }
                        )

    non_plumbing_summary = {
        "end_user_receipt_count": workflow_class_counts[WORKFLOW_CLASS_END_USER],
        "end_user_passed_count": end_user_passed_count,
        "end_user_rejected_count": end_user_rejected_count,
        "end_user_tokens_saved": end_user_tokens_saved,
        "end_user_latency_saved_ms": end_user_latency_saved_ms,
        "internal_plumbing_count": workflow_class_counts[WORKFLOW_CLASS_PLUMBING],
        "internal_plumbing_tokens_saved": plumbing_tokens_saved,
        "internal_plumbing_latency_saved_ms": plumbing_latency_saved_ms,
        "synthetic_non_live_count": workflow_class_counts[WORKFLOW_CLASS_SYNTHETIC],
        "synthetic_non_live_tokens_saved": synthetic_tokens_saved,
        "synthetic_non_live_latency_saved_ms": synthetic_latency_saved_ms,
        "raw_total_receipts": total_receipts,
        "raw_total_tokens_saved": total_tokens_saved,
        "raw_total_latency_saved_ms": total_latency_saved_ms,
    }

    return {
        "total_receipts": total_receipts,
        "passed_count": passed_count,
        "rejected_count": rejected_count,
        "resolved_from_fallback_count": resolved_from_fallback_count,
        "unknown_skill_id_count": unknown_skill_id_count,
        "zero_savings_live_count": zero_savings_live_count,
        "invalid_provenance_count": invalid_provenance_count,
        "total_tokens_saved": total_tokens_saved,
        "total_latency_saved_ms": total_latency_saved_ms,
        "all_passed": rejected_count == 0,
        "rejected_samples": rejected_samples,
        "workflow_class_counts": workflow_class_counts,
        "non_plumbing_summary": non_plumbing_summary,
    }
