"""SmartScripts v2 live telemetry and ledger reconciliation verifier.

Pure Python 3.10+ stdlib module enforcing Honesty Ladder verification on
SmartScript execution telemetry records and capability ledger entries.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "persist_verified_receipt",
    "verify_ledger_telemetry",
    "verify_telemetry_record",
]

_DEFAULT_USD_PER_1K_TOKENS = 0.003
_USD_ROUNDING_TOLERANCE = 0.0005
_MS_ROUNDING_TOLERANCE = 1.0
_EFFECTIVE_STATES = frozenset({"effective", "executed"})
_NUMERIC_FIELDS = ("tokens_saved", "ms_saved", "usd_saved", "latency_ms", "baseline_latency_ms")


def _finding(code: str, severity: str, field: str, detail: str) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "field": field,
        "detail": detail,
    }


def _is_valid_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _parse_epoch_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        pass
    else:
        return numeric if math.isfinite(numeric) else None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _extract_detail(record: Mapping[str, Any]) -> Mapping[str, Any]:
    detail = record.get("detail")
    return detail if isinstance(detail, Mapping) else {}


def _get_field(record: Mapping[str, Any], detail: Mapping[str, Any], key: str) -> Any:
    if key in detail and detail[key] is not None:
        return detail[key]
    return record.get(key)


def _has_ran_step(record: Mapping[str, Any]) -> bool | None:
    steps = record.get("step_outputs")
    if steps is None:
        return None
    if not isinstance(steps, list):
        return False
    return any(
        isinstance(step, Mapping) and not step.get("skipped") and "exit_code" in step
        for step in steps
    )


def _has_positive_savings(record: Mapping[str, Any], detail: Mapping[str, Any]) -> bool:
    for key in ("tokens_saved", "ms_saved", "usd_saved"):
        val = _get_field(record, detail, key)
        if _is_valid_number(val) and float(val) > 0.0:
            return True
    return False


def _select_verdict(
    findings: list[dict[str, str]],
    *,
    is_non_effective: bool,
) -> tuple[str, str, bool]:
    codes = {item["code"] for item in findings}
    if any(code.startswith("PHANTOM_") for code in codes):
        return ("rejected_phantom_savings", "rejected", False)
    if any(code.startswith("INVALID_") for code in codes):
        return ("rejected_invalid_accounting", "rejected", False)
    if any(code.startswith("DRIFT_") for code in codes):
        return ("rejected_ledger_drift", "rejected", False)
    if "STALE_RECEIPT" in codes:
        return ("stale_receipt", "unverified", False)
    if "MISSING_RECEIPT" in codes:
        return ("unverified_missing_receipt", "unverified", False)
    if is_non_effective:
        return ("non_effective_noop_or_dry_run", "non_effective", False)
    return ("verified_effective", "receipt_verified", True)


def _build_report(
    findings: list[dict[str, str]],
    *,
    checked_records: int,
    verdict: str,
    honesty_level: str,
    is_verified_effective: bool,
    extra_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "verdict": verdict,
        "honesty_level": honesty_level,
        "checked_records": checked_records,
        "finding_count": len(findings),
    }
    if extra_summary:
        summary.update(extra_summary)
    return {
        "verdict": verdict,
        "honesty_level": honesty_level,
        "is_verified_effective": is_verified_effective,
        "findings": findings,
        "checked_records": checked_records,
        "summary": summary,
    }


def verify_telemetry_record(
    record: Mapping[str, Any],
    *,
    receipt: Mapping[str, Any] | None = None,
    usd_per_1k_tokens: float = _DEFAULT_USD_PER_1K_TOKENS,
    max_age_seconds: float | None = None,
    now_epoch_s: float | None = None,
) -> dict[str, Any]:
    """Verify a single SmartScript v2 telemetry record against Honesty Ladder rules."""
    if not isinstance(record, Mapping):
        findings = [_finding("INVALID_RECORD_TYPE", "error", "record", "record must be a mapping")]
        return _build_report(
            findings,
            checked_records=1,
            verdict="rejected_invalid_accounting",
            honesty_level="rejected",
            is_verified_effective=False,
        )

    findings: list[dict[str, str]] = []
    detail = _extract_detail(record)
    state = str(record.get("state") or "").strip().lower()
    exec_mode = str(_get_field(record, detail, "execution_mode") or "live").strip().lower()
    provenance = str(_get_field(record, detail, "provenance") or "live").strip().lower()
    outcome = str(_get_field(record, detail, "outcome") or "").strip().lower()
    success_val = _get_field(record, detail, "success")
    cap_id = str(
        record.get("capability_id")
        or record.get("skill_id")
        or detail.get("capability_id")
        or detail.get("skill_id")
        or ""
    ).strip()

    ran_step = _has_ran_step(record)
    if ran_step is None and receipt is not None:
        ran_step = _has_ran_step(receipt)

    is_dry_run = exec_mode == "dry_run"
    is_synthetic = provenance == "synthetic"
    is_noop = outcome == "noop"
    is_failed = success_val is False
    is_skipped_only = ran_step is False
    is_non_effective = is_dry_run or is_synthetic or is_noop or is_failed or is_skipped_only

    # 1. Invalid numeric accounting checks
    for field in _NUMERIC_FIELDS:
        val = _get_field(record, detail, field)
        if val is None:
            continue
        if isinstance(val, bool):
            findings.append(
                _finding("INVALID_BOOL_NUMERIC", "error", field, f"{field} must not be a bool")
            )
        elif not isinstance(val, (int, float)):
            findings.append(
                _finding("INVALID_NUMERIC_TYPE", "error", field, f"{field} must be numeric")
            )
        elif not math.isfinite(float(val)):
            findings.append(
                _finding("INVALID_NON_FINITE", "error", field, f"{field} must be finite")
            )
        elif float(val) < 0.0:
            findings.append(
                _finding("INVALID_NEGATIVE_VALUE", "error", field, f"{field} must be >= 0")
            )

    tokens_saved = _get_field(record, detail, "tokens_saved")
    ms_saved = _get_field(record, detail, "ms_saved")
    usd_saved = _get_field(record, detail, "usd_saved")
    latency_ms = _get_field(record, detail, "latency_ms")
    baseline_latency_ms = _get_field(record, detail, "baseline_latency_ms")

    if (
        _is_valid_number(latency_ms)
        and _is_valid_number(baseline_latency_ms)
        and _is_valid_number(ms_saved)
        and float(ms_saved) > 0.0
    ):
        actual = float(latency_ms)
        baseline = float(baseline_latency_ms)
        claimed_ms = float(ms_saved)
        if actual > baseline:
            findings.append(
                _finding(
                    "INVALID_LATENCY_EXCEEDS_BASELINE",
                    "error",
                    "ms_saved",
                    f"latency_ms ({actual}) > baseline_latency_ms ({baseline}) with ms_saved={claimed_ms}",
                )
            )
        elif claimed_ms > (baseline - actual) + _MS_ROUNDING_TOLERANCE:
            findings.append(
                _finding(
                    "INVALID_MS_SAVED_EXCEEDS_DELTA",
                    "error",
                    "ms_saved",
                    f"ms_saved ({claimed_ms}) exceeds baseline-actual delta ({baseline - actual})",
                )
            )

    if _is_valid_number(tokens_saved) and _is_valid_number(usd_saved):
        expected_usd = (float(tokens_saved) / 1000.0) * float(usd_per_1k_tokens)
        actual_usd = float(usd_saved)
        tolerance = max(_USD_ROUNDING_TOLERANCE, expected_usd * 0.05)
        if abs(actual_usd - expected_usd) > tolerance:
            findings.append(
                _finding(
                    "INVALID_USD_SAVED_MISMATCH",
                    "error",
                    "usd_saved",
                    f"usd_saved ({actual_usd}) diverges from expected ({expected_usd:.6f})",
                )
            )

    # 2. Missing capability_id / skill_id on claimed effective runs
    claims_effective = state in _EFFECTIVE_STATES or (not state and success_val is True)
    if claims_effective and not is_non_effective and not cap_id:
        findings.append(
            _finding(
                "INVALID_MISSING_CAPABILITY_ID",
                "error",
                "capability_id",
                "claimed effective record is missing capability_id/skill_id",
            )
        )

    # 3. Phantom / no-op savings checks
    if is_non_effective and _has_positive_savings(record, detail):
        reasons: list[str] = []
        if is_dry_run:
            reasons.append("dry_run")
        if is_synthetic:
            reasons.append("synthetic")
        if is_noop:
            reasons.append("noop")
        if is_failed:
            reasons.append("failed")
        if is_skipped_only:
            reasons.append("skipped_only_steps")
        findings.append(
            _finding(
                "PHANTOM_SAVINGS_CLAIM",
                "error",
                "savings",
                f"positive savings claimed on non-effective run ({', '.join(reasons)})",
            )
        )

    # 4. Receipt reconciliation & staleness checks
    if receipt is not None:
        receipt_detail = _extract_detail(receipt)
        for field in ("tokens_saved", "ms_saved", "usd_saved", "latency_ms"):
            rec_val = _get_field(record, detail, field)
            rcp_val = _get_field(receipt, receipt_detail, field)
            if _is_valid_number(rec_val) and _is_valid_number(rcp_val):
                tol = _USD_ROUNDING_TOLERANCE if field == "usd_saved" else _MS_ROUNDING_TOLERANCE
                if abs(float(rec_val) - float(rcp_val)) > tol:
                    findings.append(
                        _finding(
                            "DRIFT_METRIC_MISMATCH",
                            "error",
                            field,
                            f"ledger {field} ({rec_val}) != receipt {field} ({rcp_val})",
                        )
                    )
        rcp_success = _get_field(receipt, receipt_detail, "success")
        if claims_effective and rcp_success is False:
            findings.append(
                _finding(
                    "DRIFT_UNBACKED_EFFECTIVE",
                    "error",
                    "state",
                    "ledger claims effective/executed but backing receipt failed",
                )
            )
        if max_age_seconds is not None and _is_valid_number(max_age_seconds):
            ts_raw = (
                receipt.get("timestamp")
                or receipt.get("ts")
                or receipt.get("created_at")
                or receipt.get("completed_utc")
            )
            ts_epoch = _parse_epoch_seconds(ts_raw)
            ref_epoch = float(now_epoch_s) if now_epoch_s is not None else time.time()
            if ts_epoch is not None and (ref_epoch - ts_epoch) > float(max_age_seconds):
                findings.append(
                    _finding(
                        "STALE_RECEIPT",
                        "warning",
                        "timestamp",
                        f"receipt age ({ref_epoch - ts_epoch:.1f}s) exceeds max_age_seconds ({max_age_seconds})",
                    )
                )
    elif state in _EFFECTIVE_STATES and not is_non_effective:
        findings.append(
            _finding(
                "MISSING_RECEIPT",
                "warning",
                "receipt_id",
                f"{state} ledger entry has no backing execution receipt",
            )
        )

    verdict, honesty_level, is_verified = _select_verdict(
        findings,
        is_non_effective=is_non_effective,
    )
    return _build_report(
        findings,
        checked_records=1,
        verdict=verdict,
        honesty_level=honesty_level,
        is_verified_effective=is_verified,
    )


def verify_ledger_telemetry(
    ledger_entries: Sequence[Mapping[str, Any]],
    receipts: Sequence[Mapping[str, Any]],
    *,
    usd_per_1k_tokens: float = _DEFAULT_USD_PER_1K_TOKENS,
    max_age_seconds: float | None = None,
    now_epoch_s: float | None = None,
) -> dict[str, Any]:
    """Reconcile a batch of ledger entries against execution receipts."""
    receipt_by_id: dict[str, Mapping[str, Any]] = {}
    receipt_by_exec: dict[str, Mapping[str, Any]] = {}
    for rec in receipts:
        if not isinstance(rec, Mapping):
            continue
        rc_id = str(rec.get("receipt_id") or "").strip()
        ex_id = str(rec.get("execution_id") or "").strip()
        if rc_id:
            receipt_by_id[rc_id] = rec
        if ex_id:
            receipt_by_exec[ex_id] = rec

    all_findings: list[dict[str, str]] = []
    verdict_counts: dict[str, int] = {}
    checked = 0

    for entry in ledger_entries:
        if not isinstance(entry, Mapping):
            continue
        state = str(entry.get("state") or "").strip().lower()
        if state and state not in _EFFECTIVE_STATES and state != "invoked":
            continue
        detail = _extract_detail(entry)
        rc_id = str(_get_field(entry, detail, "receipt_id") or "").strip()
        ex_id = str(_get_field(entry, detail, "execution_id") or "").strip()
        matched_receipt = (
            receipt_by_id.get(rc_id)
            if rc_id and rc_id in receipt_by_id
            else (receipt_by_exec.get(ex_id) if ex_id and ex_id in receipt_by_exec else None)
        )
        rec_report = verify_telemetry_record(
            entry,
            receipt=matched_receipt,
            usd_per_1k_tokens=usd_per_1k_tokens,
            max_age_seconds=max_age_seconds,
            now_epoch_s=now_epoch_s,
        )
        checked += 1
        rec_verdict = rec_report["verdict"]
        verdict_counts[rec_verdict] = verdict_counts.get(rec_verdict, 0) + 1
        all_findings.extend(rec_report["findings"])

    if checked == 0:
        return _build_report(
            [],
            checked_records=0,
            verdict="non_effective_noop_or_dry_run",
            honesty_level="non_effective",
            is_verified_effective=False,
            extra_summary={"verdict_counts": verdict_counts},
        )

    verdict, honesty_level, is_verified = _select_verdict(
        all_findings,
        is_non_effective=verdict_counts.get("verified_effective", 0) == 0,
    )
    return _build_report(
        all_findings,
        checked_records=checked,
        verdict=verdict,
        honesty_level=honesty_level,
        is_verified_effective=is_verified,
        extra_summary={"verdict_counts": verdict_counts},
    )


def persist_verified_receipt(path: Path | str, report: Mapping[str, Any]) -> Path:
    """Persist a verification report/receipt atomically as JSON."""
    target = Path(path)
    atomic_write_json(target, dict(report))
    return target
