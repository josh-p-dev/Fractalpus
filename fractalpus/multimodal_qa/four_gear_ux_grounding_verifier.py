"""Four-Gear UX Grounding Verifier (IE-2).

Pure Python 3.10+ stdlib verifier that validates a four-gear UX verification
run (``S0 -> S1 -> S2 -> S2.5`` or a configured required gear sequence) for:

1. No skipped or out-of-order gears across the required gear sequence.
2. Rubric citation grounding on every gear verdict (rejects ungrounded verdicts).
3. Canon Law 1 read-only live pixel/audio perception grounding (validates
   capture provenance, live media modalities, hardware trace validity, and
   rejects proxy/bypass metadata keys).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.multimodal_qa.modality_true_ux_judge import (
    HOSTED_VISION_ALLOWED_PROVENANCES,
    HardwareTraceReceipt,
    validate_canon_law_1_trace,
)

CANONICAL_GEAR_SEQUENCE: tuple[str, ...] = ("S0", "S1", "S2", "S2.5")
ALLOWED_MEDIA_MODALITIES: frozenset[str] = frozenset({"pixel", "audio", "pixel_audio"})

PROXY_BYPASS_KEYS: frozenset[str] = frozenset(
    {
        "proxy_pass",
        "claimed_passed",
        "exit_code",
        "log_pass",
        "text_only_ok",
        "mock_verdict",
        "skip_pixels",
        "bpy_bypass",
        "cli_render",
        "cdp_eval",
        "wm_settext",
    }
)

_RUBRIC_METRIC_KEYS: tuple[str, ...] = (
    "rubric_citation",
    "rubric_citations",
    "rubric_id",
    "rubric_ref",
)


@dataclass(frozen=True)
class GroundingViolation:
    """Single grounding violation emitted by the four-gear UX grounding verifier."""

    code: str
    message: str
    gear: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "gear": self.gear,
            "message": self.message,
        }


@dataclass(frozen=True)
class FourGearUXGroundingReport:
    """Frozen, independently hash-verified four-gear UX grounding report."""

    action_id: str
    ok: bool
    required_gears: tuple[str, ...]
    observed_gears: tuple[str, ...]
    missing_gears: tuple[str, ...]
    cited_rubric_ids: tuple[str, ...]
    capture_provenance: str
    media_modalities: tuple[str, ...]
    canon_law_1_valid: bool
    canon_law_1_reason: str | None
    violations: tuple[GroundingViolation, ...]
    checked_utc: str
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "ok": bool(self.ok),
            "required_gears": list(self.required_gears),
            "observed_gears": list(self.observed_gears),
            "missing_gears": list(self.missing_gears),
            "cited_rubric_ids": list(self.cited_rubric_ids),
            "capture_provenance": self.capture_provenance,
            "media_modalities": list(self.media_modalities),
            "canon_law_1_valid": bool(self.canon_law_1_valid),
            "canon_law_1_reason": self.canon_law_1_reason,
            "violations": [v.to_dict() for v in self.violations],
            "checked_utc": self.checked_utc,
            "receipt_hash": self.receipt_hash,
        }


def _compute_grounding_hash(
    *,
    action_id: str,
    ok: bool,
    required_gears: Sequence[str],
    observed_gears: Sequence[str],
    missing_gears: Sequence[str],
    cited_rubric_ids: Sequence[str],
    capture_provenance: str,
    media_modalities: Sequence[str],
    canon_law_1_valid: bool,
    canon_law_1_reason: str | None,
    violations: Sequence[GroundingViolation],
) -> str:
    payload = json.dumps(
        {
            "action_id": action_id,
            "ok": bool(ok),
            "required_gears": list(required_gears),
            "observed_gears": list(observed_gears),
            "missing_gears": list(missing_gears),
            "cited_rubric_ids": list(cited_rubric_ids),
            "capture_provenance": capture_provenance,
            "media_modalities": list(media_modalities),
            "canon_law_1_valid": bool(canon_law_1_valid),
            "canon_law_1_reason": canon_law_1_reason,
            "violations": [v.to_dict() for v in violations],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def verify_grounding_report_hash(report: FourGearUXGroundingReport) -> bool:
    """Independently verify that ``report.receipt_hash`` matches its fields."""
    expected = _compute_grounding_hash(
        action_id=report.action_id,
        ok=report.ok,
        required_gears=report.required_gears,
        observed_gears=report.observed_gears,
        missing_gears=report.missing_gears,
        cited_rubric_ids=report.cited_rubric_ids,
        capture_provenance=report.capture_provenance,
        media_modalities=report.media_modalities,
        canon_law_1_valid=report.canon_law_1_valid,
        canon_law_1_reason=report.canon_law_1_reason,
        violations=report.violations,
    )
    return report.receipt_hash == expected


def _extract_gear_name(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("gear", "")).strip()
    return str(getattr(item, "gear", "")).strip()


def _extract_metrics_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        raw = item.get("metrics", {})
        if isinstance(raw, Mapping):
            return dict(raw)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return {str(k): v for k, v in raw if isinstance(k, (str, int))}
        return {}
    raw = getattr(item, "metrics", ())
    if isinstance(raw, Mapping):
        return dict(raw)
    result: dict[str, Any] = {}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for entry in raw:
            if isinstance(entry, (tuple, list)) and len(entry) == 2:
                result[str(entry[0])] = entry[1]
    return result


def _extract_rubric_citations(item: Any) -> list[str]:
    citations: list[str] = []
    if isinstance(item, Mapping):
        for key in _RUBRIC_METRIC_KEYS:
            val = item.get(key)
            _collect_citation_values(val, citations)
    else:
        for key in _RUBRIC_METRIC_KEYS:
            if hasattr(item, key):
                _collect_citation_values(getattr(item, key), citations)

    metrics = _extract_metrics_dict(item)
    for key in _RUBRIC_METRIC_KEYS:
        if key in metrics:
            _collect_citation_values(metrics[key], citations)

    # Deduplicate while preserving order
    seen: set[str] = set()
    ordered: list[str] = []
    for cid in citations:
        if cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered


def _collect_citation_values(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        for part in value.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    elif isinstance(value, (list, tuple, set)):
        for entry in value:
            if isinstance(entry, str) and entry.strip():
                out.append(entry.strip())


def _extract_media_modalities(
    explicit_modalities: Sequence[str] | None,
    gears: Sequence[Any],
    metadata: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    collected: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                collected.append(norm)
        elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            for elem in val:
                _add(elem)

    if explicit_modalities is not None:
        _add(explicit_modalities)
    if metadata:
        for key in ("media_modality", "media_modalities", "modality"):
            if key in metadata:
                _add(metadata[key])
    for gear in gears:
        metrics = _extract_metrics_dict(gear)
        for key in ("media_modality", "media_modalities", "modality"):
            if key in metrics:
                _add(metrics[key])
    return tuple(collected)


def verify_four_gear_ux_grounding(
    *,
    action_id: str,
    gears: Sequence[Any],
    capture_provenance: str,
    required_gears: Sequence[str] = CANONICAL_GEAR_SEQUENCE,
    hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
    require_hardware_trace: bool = False,
    canon_law_1_valid: bool | None = None,
    canon_law_1_reason: str | None = None,
    require_rubric_citations: bool = True,
    require_live_media_grounding: bool = True,
    media_modalities: Sequence[str] | None = None,
    ignored_proxy_keys: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
    passed: bool | None = None,
    status: str | None = None,
) -> FourGearUXGroundingReport:
    """Validate gear completeness, rubric citations, and Canon Law 1 grounding."""
    req = tuple(str(g).strip() for g in required_gears if str(g).strip())
    observed = tuple(_extract_gear_name(g) for g in gears if _extract_gear_name(g))
    violations: list[GroundingViolation] = []

    # 1. Detect skipped gears
    observed_set = set(observed)
    missing = tuple(g for g in req if g not in observed_set)
    for gear_name in missing:
        violations.append(
            GroundingViolation(
                code="SKIPPED_GEAR",
                gear=gear_name,
                message=f"Required gear '{gear_name}' was skipped (observed: {list(observed)}).",
            )
        )

    # 2. Detect out-of-order gears among required sequence
    last_idx = -1
    for gear_name in req:
        if gear_name not in observed_set:
            continue
        idx = observed.index(gear_name)
        if idx < last_idx:
            violations.append(
                GroundingViolation(
                    code="OUT_OF_ORDER_GEAR",
                    gear=gear_name,
                    message=f"Required gear '{gear_name}' appeared out of order in {list(observed)}.",
                )
            )
        else:
            last_idx = idx

    # 3. Validate rubric citations for every gear
    all_citations: list[str] = []
    seen_citations: set[str] = set()
    for item in gears:
        gear_name = _extract_gear_name(item) or "UNKNOWN"
        cites = _extract_rubric_citations(item)
        for c in cites:
            if c not in seen_citations:
                seen_citations.add(c)
                all_citations.append(c)
        if require_rubric_citations and not cites:
            violations.append(
                GroundingViolation(
                    code="MISSING_RUBRIC_CITATION",
                    gear=gear_name,
                    message=f"Gear '{gear_name}' is missing a rubric citation grounding its verdict.",
                )
            )

    # 4. Canon Law 1 trace validation
    if canon_law_1_valid is None:
        cl1_ok, cl1_reason = validate_canon_law_1_trace(
            hardware_trace,
            require_hardware_trace=require_hardware_trace,
        )
    else:
        cl1_ok = bool(canon_law_1_valid)
        cl1_reason = canon_law_1_reason
    if not cl1_ok:
        violations.append(
            GroundingViolation(
                code="CANON_LAW_1_TRACE_INVALID",
                gear=None,
                message=f"Canon Law 1 trace validation failed: {cl1_reason or 'invalid_trace'}.",
            )
        )

    # 5. Capture provenance & live media modality grounding
    normalized_modalities = _extract_media_modalities(media_modalities, gears, metadata)
    if require_live_media_grounding:
        if capture_provenance not in HOSTED_VISION_ALLOWED_PROVENANCES:
            violations.append(
                GroundingViolation(
                    code="DISALLOWED_CAPTURE_PROVENANCE",
                    gear=None,
                    message=(
                        f"Capture provenance '{capture_provenance}' is not allowed for "
                        "read-only live pixel/audio perception grounding."
                    ),
                )
            )
        if not normalized_modalities:
            violations.append(
                GroundingViolation(
                    code="MISSING_LIVE_MEDIA_MODALITY",
                    gear=None,
                    message="Live pixel/audio perception modality provenance is missing.",
                )
            )
        else:
            invalid_modalities = [m for m in normalized_modalities if m not in ALLOWED_MEDIA_MODALITIES]
            if invalid_modalities:
                violations.append(
                    GroundingViolation(
                        code="INVALID_MEDIA_MODALITY",
                        gear=None,
                        message=(
                            f"Invalid media modality values: {invalid_modalities}; "
                            f"expected subset of {sorted(ALLOWED_MEDIA_MODALITIES)}."
                        ),
                    )
                )

    # 6. Reject proxy/bypass metadata keys
    proxy_hits: set[str] = {str(k).lower() for k in ignored_proxy_keys if str(k).strip()}
    if metadata:
        for k in metadata:
            if str(k).lower() in PROXY_BYPASS_KEYS:
                proxy_hits.add(str(k).lower())
    if proxy_hits:
        violations.append(
            GroundingViolation(
                code="PROXY_BYPASS_DETECTED",
                gear=None,
                message=f"Disallowed proxy/bypass keys detected: {sorted(proxy_hits)}.",
            )
        )

    # 7. Reject ungrounded passing verdicts
    if passed is True and (status == "blocked_privacy" or not cl1_ok or missing):
        violations.append(
            GroundingViolation(
                code="UNGROUNDED_PASS_VERDICT",
                gear=None,
                message="Passing UX verdict is ungrounded due to missing gears, privacy block, or Canon Law 1 failure.",
            )
        )

    ok = len(violations) == 0
    checked_utc = datetime.now(timezone.utc).isoformat()
    receipt_hash = _compute_grounding_hash(
        action_id=action_id,
        ok=ok,
        required_gears=req,
        observed_gears=observed,
        missing_gears=missing,
        cited_rubric_ids=all_citations,
        capture_provenance=capture_provenance,
        media_modalities=normalized_modalities,
        canon_law_1_valid=cl1_ok,
        canon_law_1_reason=cl1_reason,
        violations=violations,
    )
    return FourGearUXGroundingReport(
        action_id=action_id,
        ok=ok,
        required_gears=req,
        observed_gears=observed,
        missing_gears=missing,
        cited_rubric_ids=tuple(all_citations),
        capture_provenance=capture_provenance,
        media_modalities=normalized_modalities,
        canon_law_1_valid=cl1_ok,
        canon_law_1_reason=cl1_reason,
        violations=tuple(violations),
        checked_utc=checked_utc,
        receipt_hash=receipt_hash,
    )


def verify_four_gear_receipt_grounding(
    receipt: Any,
    *,
    required_gears: Sequence[str] = CANONICAL_GEAR_SEQUENCE,
    require_rubric_citations: bool = True,
    require_live_media_grounding: bool = True,
    media_modalities: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> FourGearUXGroundingReport:
    """Audit a :class:`FourGearUXReceipt` instance for grounding compliance."""
    return verify_four_gear_ux_grounding(
        action_id=str(getattr(receipt, "action_id", "")),
        gears=tuple(getattr(receipt, "gears", ())),
        capture_provenance=str(getattr(receipt, "capture_provenance", "")),
        required_gears=required_gears,
        canon_law_1_valid=bool(getattr(receipt, "canon_law_1_valid", False)),
        canon_law_1_reason=getattr(receipt, "canon_law_1_reason", None),
        require_rubric_citations=require_rubric_citations,
        require_live_media_grounding=require_live_media_grounding,
        media_modalities=media_modalities,
        ignored_proxy_keys=tuple(getattr(receipt, "ignored_proxy_keys", ())),
        metadata=metadata,
        passed=bool(getattr(receipt, "passed", False)),
        status=str(getattr(receipt, "status", "")),
    )


__all__ = [
    "ALLOWED_MEDIA_MODALITIES",
    "CANONICAL_GEAR_SEQUENCE",
    "PROXY_BYPASS_KEYS",
    "FourGearUXGroundingReport",
    "GroundingViolation",
    "verify_four_gear_receipt_grounding",
    "verify_four_gear_ux_grounding",
    "verify_grounding_report_hash",
]
