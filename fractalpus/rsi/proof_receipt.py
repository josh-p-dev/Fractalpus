# cli-only-intentional: reason=w3-2-rsi-proof-crucible-cli-surface expiry=2027-06-30
"""Pure-stdlib fail-closed 5-Condition Honesty Ladder Evaluator & Receipt Emitter.

Evaluates the live autonomous RSI proof crucible against five strict,
fail-closed conditions and emits cryptographically bound JSON + Markdown
proof receipts.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.native_receipt_hmac_bridge import digest_text

SCHEMA_VERSION = "rsi_proof_receipt.v1"
DEFAULT_REQUIRED_WINDOW_SECONDS = 0.0
MIN_DISTINCT_SCARS = 3
TIER1_MAX_ELAPSED_MS = 5000.0
DEFAULT_RECEIPT_JSON_REL_PATH = Path(".ops") / "rsi" / "proof_receipt.json"
DEFAULT_RECEIPT_MD_REL_PATH = Path(".ops") / "rsi" / "proof_receipt.md"

_REJECTED_SCAR_STATUSES = frozenset({"rejected", "graveyard", "drift_rejected"})

__all__ = [
    "DEFAULT_RECEIPT_JSON_REL_PATH",
    "DEFAULT_RECEIPT_MD_REL_PATH",
    "DEFAULT_REQUIRED_WINDOW_SECONDS",
    "MIN_DISTINCT_SCARS",
    "SCHEMA_VERSION",
    "TIER1_MAX_ELAPSED_MS",
    "VALID_VERIFICATION_RUNGS",
    "build_zero_bounce_proof_receipt",
    "compute_proof_receipt_sha256",
    "evaluate_proof_bundle",
    "persist_proof_receipt",
    "render_proof_receipt_markdown",
    "validate_proof_receipt",
    "verify_proof_receipt_digest",
]

VALID_VERIFICATION_RUNGS = frozenset({"unavailable", "unit_verified", "live_verified"})


def _is_real_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _non_empty_id(value: Any) -> str | None:
    if _is_strict_int(value) and value > 0:
        return str(value)
    return _non_empty_str(value)


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_proof_receipt_sha256(receipt: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over receipt excluding receipt_sha256 and receipt_paths."""
    if not isinstance(receipt, Mapping):
        raise TypeError("receipt must be a Mapping")
    payload = {
        k: v
        for k, v in receipt.items()
        if k not in {"receipt_sha256", "receipt_paths"}
    }
    return str(digest_text(_canonical_json(payload))["sha256"])


def verify_proof_receipt_digest(receipt: Mapping[str, Any]) -> bool:
    """Verify receipt_sha256 matches the deterministic digest of the receipt."""
    if not isinstance(receipt, Mapping):
        return False
    claimed = _non_empty_str(receipt.get("receipt_sha256"))
    if claimed is None:
        return False
    try:
        expected = compute_proof_receipt_sha256(receipt)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(claimed.lower(), expected.lower())


def _eval_condition_1(
    bundle: Mapping[str, Any],
    *,
    required_window_seconds: float,
) -> dict[str, Any]:
    ce_raw = bundle.get("continuous_execution")
    ce: Mapping[str, Any] = ce_raw if isinstance(ce_raw, Mapping) else {}

    reasons: list[str] = []
    violations: list[str] = []
    incomplete_reasons: list[str] = []

    run_id = _non_empty_str(bundle.get("run_id")) or _non_empty_str(ce.get("run_id"))
    if run_id is None:
        incomplete_reasons.append("missing_or_empty_run_id")

    elapsed_raw = bundle.get("elapsed_seconds")
    if elapsed_raw is None:
        elapsed_raw = ce.get("elapsed_seconds")

    elapsed_seconds: float | None = None
    if _is_real_number(elapsed_raw):
        elapsed_seconds = float(elapsed_raw)
        if elapsed_seconds < 0.0:
            violations.append("negative_elapsed_seconds")
        elif elapsed_seconds < float(required_window_seconds):
            incomplete_reasons.append(
                f"elapsed_seconds_below_required_window:{elapsed_seconds}<{float(required_window_seconds)}"
            )
    else:
        incomplete_reasons.append("missing_or_non_numeric_elapsed_seconds")

    heartbeats_raw = ce.get("heartbeats") if "heartbeats" in ce else bundle.get("heartbeats")
    heartbeat_span: float | None = None
    valid_heartbeats = 0
    if not isinstance(heartbeats_raw, list):
        incomplete_reasons.append("missing_heartbeats_list")
    else:
        timestamps: list[float] = []
        for idx, hb in enumerate(heartbeats_raw):
            if not isinstance(hb, Mapping):
                violations.append(f"heartbeat_{idx}_not_mapping")
                continue
            hb_run_id = _non_empty_str(hb.get("run_id"))
            if run_id is not None and hb_run_id != run_id:
                violations.append(f"heartbeat_{idx}_run_id_mismatch")
            elif hb_run_id is None:
                violations.append(f"heartbeat_{idx}_missing_run_id")

            mono = hb.get("monotonic_s")
            if not _is_real_number(mono):
                violations.append(f"heartbeat_{idx}_invalid_monotonic_s")
                continue
            mono_f = float(mono)
            if timestamps and mono_f < timestamps[-1]:
                violations.append(f"heartbeat_{idx}_monotonic_regression")
            timestamps.append(mono_f)
            valid_heartbeats += 1

        if len(timestamps) < 2:
            if float(required_window_seconds) > 0.0:
                incomplete_reasons.append("insufficient_valid_heartbeats")
        else:
            heartbeat_span = timestamps[-1] - timestamps[0]
            if heartbeat_span <= 0.0 and float(required_window_seconds) > 0.0:
                incomplete_reasons.append("non_positive_heartbeat_span")

    has_interruptions = isinstance(ce.get("interruptions"), list) or isinstance(
        bundle.get("interruptions"), list
    )
    has_restarts = isinstance(ce.get("restarts"), list) or isinstance(
        bundle.get("restarts"), list
    )
    if not (has_interruptions or has_restarts):
        incomplete_reasons.append("missing_interruptions_or_restarts_list")

    undisclosed_restarts = bool(
        ce.get("undisclosed_restarts") is True or bundle.get("undisclosed_restarts") is True
    )
    if undisclosed_restarts:
        violations.append("undisclosed_restarts_detected")

    reasons.extend(violations)
    reasons.extend(incomplete_reasons)

    if violations:
        status = "FAIL"
    elif incomplete_reasons:
        status = "INCOMPLETE"
    else:
        status = "PASS"

    interruptions_list = (
        ce.get("interruptions")
        if isinstance(ce.get("interruptions"), list)
        else bundle.get("interruptions")
        if isinstance(bundle.get("interruptions"), list)
        else ce.get("restarts")
        if isinstance(ce.get("restarts"), list)
        else bundle.get("restarts")
        if isinstance(bundle.get("restarts"), list)
        else None
    )

    return {
        "status": status,
        "passed": status == "PASS",
        "run_id": run_id,
        "elapsed_seconds": elapsed_seconds,
        "required_window_seconds": float(required_window_seconds),
        "heartbeat_count": valid_heartbeats,
        "heartbeat_span_seconds": heartbeat_span,
        "interruptions_count": len(interruptions_list) if interruptions_list is not None else None,
        "undisclosed_restarts": undisclosed_restarts,
        "violations": violations,
        "reasons": reasons,
    }


def _eval_condition_2(
    bundle: Mapping[str, Any],
    *,
    min_distinct_scars: int,
) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
    scars_raw = bundle.get("scars")
    prev_raw = bundle.get("previously_consumed_evidence_ids")
    previously_consumed: set[str] = set()
    if isinstance(prev_raw, (list, set, tuple, frozenset)):
        for item in prev_raw:
            s = _non_empty_str(item)
            if s is not None:
                previously_consumed.add(s)

    violations: list[str] = []
    excluded: list[dict[str, Any]] = []
    qualifying: list[Mapping[str, Any]] = []
    seen_evidence_ids: set[str] = set()
    seen_root_causes: set[str] = set()

    if not isinstance(scars_raw, list):
        return (
            {
                "status": "INCOMPLETE",
                "passed": False,
                "min_distinct_scars": int(min_distinct_scars),
                "qualifying_count": 0,
                "qualifying_evidence_ids": [],
                "excluded": [],
                "violations": [],
                "reasons": ["missing_scars_list"],
            },
            [],
        )

    for idx, scar in enumerate(scars_raw):
        if not isinstance(scar, Mapping):
            violations.append(f"scar_{idx}_not_mapping")
            excluded.append({"index": idx, "reason": "not_mapping"})
            continue

        evidence_id = _non_empty_str(scar.get("evidence_id"))
        root_cause_raw = _non_empty_str(scar.get("normalized_root_cause"))
        root_cause_norm = root_cause_raw.lower() if root_cause_raw is not None else None

        source = str(scar.get("source") or "").strip().lower()
        scar_status = str(scar.get("status") or "").strip().lower()

        hard_reasons: list[str] = []
        if scar.get("resurrected_from_expired") is True or source == "expired_resurrection":
            hard_reasons.append("resurrected_from_expired")
        if scar.get("synthetic") is True or scar.get("injected") is True:
            hard_reasons.append("synthetic_or_injected")
        if (
            scar.get("rejected_only") is True
            or scar.get("graveyard_only") is True
            or scar_status in _REJECTED_SCAR_STATUSES
        ):
            hard_reasons.append("rejected_or_graveyard_only")

        if hard_reasons:
            reason_tag = ",".join(hard_reasons)
            violations.append(f"scar_{idx}:{reason_tag}")
            excluded.append(
                {"index": idx, "evidence_id": evidence_id, "reason": reason_tag}
            )
            continue

        if evidence_id is None:
            excluded.append({"index": idx, "reason": "missing_evidence_id"})
            continue
        if evidence_id in previously_consumed:
            violations.append(f"scar_{idx}:previously_consumed_evidence_id")
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": evidence_id,
                    "reason": "previously_consumed_evidence_id",
                }
            )
            continue
        if evidence_id in seen_evidence_ids:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": evidence_id,
                    "reason": "duplicate_evidence_id",
                }
            )
            continue

        if root_cause_norm is None:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": evidence_id,
                    "reason": "missing_normalized_root_cause",
                }
            )
            continue
        if root_cause_norm in seen_root_causes:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": evidence_id,
                    "reason": "duplicate_normalized_root_cause",
                }
            )
            continue

        seen_evidence_ids.add(evidence_id)
        seen_root_causes.add(root_cause_norm)
        qualifying.append(scar)

    reasons: list[str] = list(violations)
    if len(qualifying) >= int(min_distinct_scars):
        status = "PASS"
    elif violations:
        status = "FAIL"
        reasons.append(
            f"insufficient_qualifying_scars:{len(qualifying)}<{int(min_distinct_scars)}"
        )
    else:
        status = "INCOMPLETE"
        reasons.append(
            f"insufficient_qualifying_scars:{len(qualifying)}<{int(min_distinct_scars)}"
        )

    return (
        {
            "status": status,
            "passed": status == "PASS",
            "min_distinct_scars": int(min_distinct_scars),
            "qualifying_count": len(qualifying),
            "qualifying_evidence_ids": [
                str(s.get("evidence_id")).strip() for s in qualifying
            ],
            "excluded": excluded,
            "violations": violations,
            "reasons": reasons,
        },
        qualifying,
    )


def _check_causal_chain(scar: Mapping[str, Any]) -> list[str]:
    nested = scar.get("causal_chain")
    src: Mapping[str, Any] = nested if isinstance(nested, Mapping) else scar
    missing: list[str] = []

    # 1. pre_fix_baseline
    pre = src.get("pre_fix_baseline")
    if not isinstance(pre, Mapping):
        missing.append("pre_fix_baseline:missing")
    else:
        if pre.get("passed") is not False:
            missing.append("pre_fix_baseline:passed_not_false")
        if _non_empty_str(pre.get("command")) is None and _non_empty_str(pre.get("receipt_id")) is None:
            missing.append("pre_fix_baseline:missing_command_or_receipt_id")

    # 2. disjoint_fix_pr
    pr = src.get("disjoint_fix_pr")
    if not isinstance(pr, Mapping):
        missing.append("disjoint_fix_pr:missing")
    else:
        has_pr_ref = (
            _non_empty_id(pr.get("pr_number")) is not None
            or _non_empty_str(pr.get("pr_url")) is not None
        )
        if not has_pr_ref:
            missing.append("disjoint_fix_pr:missing_pr_number_or_url")
        if _non_empty_str(pr.get("commit_sha")) is None:
            missing.append("disjoint_fix_pr:missing_commit_sha")
        files = pr.get("files")
        if not isinstance(files, list) or len(files) == 0:
            missing.append("disjoint_fix_pr:missing_files")
        gate_files = pr.get("permanent_gate_files")
        has_gate = (
            pr.get("permanent_gate_added") is True
            or (isinstance(gate_files, list) and len(gate_files) > 0)
            or _non_empty_str(gate_files) is not None
            or _non_empty_str(pr.get("gate_test")) is not None
        )
        if not has_gate:
            missing.append("disjoint_fix_pr:missing_permanent_gate")

    # 3. ci_green
    if src.get("ci_green") is not True:
        missing.append("ci_green:not_true")

    # 4. post_fix_replay
    post = src.get("post_fix_replay")
    if not isinstance(post, Mapping):
        missing.append("post_fix_replay:missing")
    else:
        if post.get("passed") is not True:
            missing.append("post_fix_replay:passed_not_true")
        if _non_empty_str(post.get("command")) is None and _non_empty_str(post.get("receipt_id")) is None:
            missing.append("post_fix_replay:missing_command_or_receipt_id")

    # 5. independent_regression_check
    reg = src.get("independent_regression_check")
    if not isinstance(reg, Mapping) or reg.get("passed") is not True:
        missing.append("independent_regression_check:not_passed")

    return missing


def _eval_condition_3(
    qualifying_scars: Sequence[Mapping[str, Any]],
    *,
    min_distinct_scars: int,
) -> dict[str, Any]:
    violations: list[str] = []
    scar_results: list[dict[str, Any]] = []
    complete_count = 0

    for scar in qualifying_scars:
        ev_id = _non_empty_str(scar.get("evidence_id")) or "<unknown>"
        issues = _check_causal_chain(scar)
        if issues:
            violations.extend(f"{ev_id}:{issue}" for issue in issues)
        else:
            complete_count += 1
        scar_results.append(
            {
                "evidence_id": ev_id,
                "complete": len(issues) == 0,
                "issues": issues,
            }
        )

    reasons = list(violations)
    if violations:
        status = "FAIL"
    elif complete_count < int(min_distinct_scars):
        status = "INCOMPLETE"
        reasons.append(
            f"insufficient_complete_causal_chains:{complete_count}<{int(min_distinct_scars)}"
        )
    else:
        status = "PASS"

    return {
        "status": status,
        "passed": status == "PASS",
        "complete_chains": complete_count,
        "required_chains": int(min_distinct_scars),
        "scar_results": scar_results,
        "violations": violations,
        "reasons": reasons,
    }


def _eval_condition_4(bundle: Mapping[str, Any]) -> dict[str, Any]:
    la_raw = bundle.get("live_activation")
    if not isinstance(la_raw, Mapping):
        return {
            "status": "INCOMPLETE",
            "passed": False,
            "violations": [],
            "reasons": ["missing_live_activation"],
        }

    violations: list[str] = []
    incomplete_reasons: list[str] = []

    release_tag = _non_empty_str(la_raw.get("release_tag"))
    target_generation = _non_empty_id(la_raw.get("target_generation"))
    generation_digest = _non_empty_str(la_raw.get("generation_digest"))
    prior_generation_digest = _non_empty_str(la_raw.get("prior_generation_digest"))

    if release_tag is None:
        incomplete_reasons.append("missing_release_tag")
    if target_generation is None:
        incomplete_reasons.append("missing_target_generation")
    if generation_digest is None:
        incomplete_reasons.append("missing_generation_digest")
    if prior_generation_digest is None:
        incomplete_reasons.append("missing_prior_generation_digest")
    if (
        generation_digest is not None
        and prior_generation_digest is not None
        and generation_digest == prior_generation_digest
    ):
        violations.append("generation_digest_unchanged")

    # Serving-process ack checks (explicit FAIL conditions)
    caller_role = _non_empty_str(la_raw.get("caller_role"))
    if caller_role is not None and caller_role.lower() == "upgrader":
        violations.append("caller_role_is_upgrader")

    serving_pid = la_raw.get("serving_pid")
    if not _is_strict_int(serving_pid) or serving_pid <= 0:
        violations.append("invalid_or_missing_serving_pid")

    upgrader_pid = la_raw.get("upgrader_pid")
    if (
        upgrader_pid is not None
        and _is_strict_int(serving_pid)
        and _is_strict_int(upgrader_pid)
        and serving_pid == upgrader_pid
    ):
        violations.append("serving_pid_equals_upgrader_pid")

    generation_state = _non_empty_str(la_raw.get("generation_state"))
    if generation_state == "pending":
        violations.append("generation_state_is_pending")
    elif generation_state != "active":
        violations.append("generation_state_not_active")

    reload_required = la_raw.get("reload_required")
    if reload_required is True:
        violations.append("reload_required_is_true")
    elif reload_required is not False:
        violations.append("reload_required_not_false")

    loaded_generation = _non_empty_id(la_raw.get("loaded_generation"))
    if target_generation is not None and loaded_generation != target_generation:
        violations.append("loaded_generation_mismatch")
    elif loaded_generation is None:
        violations.append("missing_loaded_generation")

    loaded_generation_digest = _non_empty_str(la_raw.get("loaded_generation_digest"))
    if generation_digest is not None and loaded_generation_digest != generation_digest:
        violations.append("loaded_generation_digest_mismatch")
    elif loaded_generation_digest is None:
        violations.append("missing_loaded_generation_digest")

    # Tier 1 <5s canary
    t1 = la_raw.get("live_contract_canaries")
    if not isinstance(t1, Mapping):
        incomplete_reasons.append("missing_live_contract_canaries")
    else:
        if t1.get("ok") is not True:
            violations.append("tier1_canary_not_ok")
        t1_ms = t1.get("elapsed_ms")
        if not _is_real_number(t1_ms) or float(t1_ms) < 0.0:
            violations.append("tier1_canary_invalid_elapsed_ms")
        elif float(t1_ms) > TIER1_MAX_ELAPSED_MS:
            violations.append(
                f"tier1_canary_exceeded_max_ms:{float(t1_ms)}>{TIER1_MAX_ELAPSED_MS}"
            )

    # Tier 2 15s Win32 0-popup canary
    t2 = la_raw.get("win32_popup_canary")
    if not isinstance(t2, Mapping):
        incomplete_reasons.append("missing_win32_popup_canary")
    else:
        if t2.get("ok") is not True:
            violations.append("tier2_win32_popup_canary_not_ok")
        popup_count = t2.get("popup_count")
        if not _is_strict_int(popup_count) or popup_count != 0:
            violations.append("tier2_win32_popup_count_nonzero")

    reasons = list(violations) + list(incomplete_reasons)
    if violations:
        status = "FAIL"
    elif incomplete_reasons:
        status = "INCOMPLETE"
    else:
        status = "PASS"

    return {
        "status": status,
        "passed": status == "PASS",
        "release_tag": release_tag,
        "target_generation": target_generation,
        "serving_pid": serving_pid if _is_strict_int(serving_pid) else None,
        "generation_state": generation_state,
        "violations": violations,
        "reasons": reasons,
    }


def _parse_delta_snapshot(
    label: str,
    snap: Any,
    violations: list[str],
    incomplete_reasons: list[str],
) -> dict[str, Any] | None:
    if not isinstance(snap, Mapping):
        incomplete_reasons.append(f"missing_{label}_snapshot")
        return None

    latency_ms = snap.get("latency_ms")
    if not _is_real_number(latency_ms):
        incomplete_reasons.append(f"{label}_missing_or_invalid_latency_ms")
        latency_f: float | None = None
    else:
        latency_f = float(latency_ms)
        if latency_f < 0.0:
            violations.append(f"{label}_negative_latency_ms")

    token_cost = snap.get("token_cost")
    if not _is_real_number(token_cost):
        incomplete_reasons.append(f"{label}_missing_or_invalid_token_cost")
        cost_f: float | None = None
    else:
        cost_f = float(token_cost)
        if cost_f < 0.0:
            violations.append(f"{label}_negative_token_cost")

    denom = _non_empty_str(snap.get("denominator_version")) or _non_empty_str(
        snap.get("denominator_schema")
    )
    if denom is None:
        incomplete_reasons.append(f"{label}_missing_denominator_version")

    cap = snap.get("capability_effectiveness")
    if not isinstance(cap, Mapping):
        incomplete_reasons.append(f"{label}_missing_capability_effectiveness")
        return None

    counts = cap.get("counts")
    per_skill = cap.get("per_skill")
    if not isinstance(counts, Mapping):
        incomplete_reasons.append(f"{label}_missing_counts")
        return None
    if not isinstance(per_skill, Mapping):
        incomplete_reasons.append(f"{label}_missing_per_skill")
        return None

    invoked = counts.get("invoked")
    effective = counts.get("effective")
    if not _is_strict_int(invoked) or not _is_strict_int(effective):
        violations.append(f"{label}_non_int_counts")
        return None

    if invoked <= 0:
        violations.append(f"{label}_invoked_must_be_positive")
        return None
    if effective < 0 or effective > invoked:
        violations.append(f"{label}_effective_out_of_bounds")
        return None

    skill_invoked_sum = 0
    for skill_name, skill_data in per_skill.items():
        if not isinstance(skill_data, Mapping):
            violations.append(f"{label}_per_skill_{skill_name}_not_mapping")
            continue
        s_inv = skill_data.get("invoked", 0)
        if not _is_strict_int(s_inv) or s_inv < 0:
            violations.append(f"{label}_per_skill_{skill_name}_invalid_invoked")
            continue
        skill_invoked_sum += s_inv

    if skill_invoked_sum != invoked:
        violations.append(
            f"{label}_anonymous_stub_mismatch:per_skill_sum={skill_invoked_sum}!=invoked={invoked}"
        )

    ratio = effective / invoked
    if ratio > 1.0:
        violations.append(f"{label}_effectiveness_ratio_gt_1")

    return {
        "latency_ms": latency_f,
        "token_cost": cost_f,
        "denominator_version": denom,
        "invoked": invoked,
        "effective": effective,
        "effectiveness_ratio": ratio,
    }


def _eval_condition_5(bundle: Mapping[str, Any]) -> dict[str, Any]:
    pd_raw = bundle.get("paired_delta")
    if not isinstance(pd_raw, Mapping):
        return {
            "status": "INCOMPLETE",
            "passed": False,
            "violations": [],
            "reasons": ["missing_paired_delta"],
        }

    violations: list[str] = []
    incomplete_reasons: list[str] = []

    before = _parse_delta_snapshot(
        "before", pd_raw.get("before"), violations, incomplete_reasons
    )
    after = _parse_delta_snapshot(
        "after", pd_raw.get("after"), violations, incomplete_reasons
    )

    delta_summary: dict[str, Any] = {}
    if before is not None and after is not None:
        if (
            before["denominator_version"] is not None
            and after["denominator_version"] is not None
            and before["denominator_version"] != after["denominator_version"]
        ):
            violations.append(
                f"denominator_version_mismatch:{before['denominator_version']}!={after['denominator_version']}"
            )

        if after["effectiveness_ratio"] < before["effectiveness_ratio"]:
            violations.append(
                f"effectiveness_regressed:{after['effectiveness_ratio']:.6f}<{before['effectiveness_ratio']:.6f}"
            )

        delta_summary = {
            "denominator_version": before["denominator_version"],
            "before_effectiveness": before["effectiveness_ratio"],
            "after_effectiveness": after["effectiveness_ratio"],
            "effectiveness_delta": after["effectiveness_ratio"] - before["effectiveness_ratio"],
            "latency_ms_delta": (
                after["latency_ms"] - before["latency_ms"]
                if before["latency_ms"] is not None and after["latency_ms"] is not None
                else None
            ),
            "token_cost_delta": (
                after["token_cost"] - before["token_cost"]
                if before["token_cost"] is not None and after["token_cost"] is not None
                else None
            ),
        }

    reasons = list(violations) + list(incomplete_reasons)
    if violations:
        status = "FAIL"
    elif incomplete_reasons:
        status = "INCOMPLETE"
    else:
        status = "PASS"

    return {
        "status": status,
        "passed": status == "PASS",
        "delta": delta_summary,
        "violations": violations,
        "reasons": reasons,
    }


def evaluate_proof_bundle(
    bundle: Mapping[str, Any],
    *,
    required_window_seconds: float = DEFAULT_REQUIRED_WINDOW_SECONDS,
    min_distinct_scars: int = MIN_DISTINCT_SCARS,
) -> dict[str, Any]:
    """Evaluate a 60-minute RSI proof bundle against all 5 fail-closed conditions."""
    if not isinstance(bundle, Mapping):
        raise TypeError("bundle must be a Mapping")
    if not _is_real_number(required_window_seconds) or float(required_window_seconds) < 0.0:
        raise ValueError(
            f"required_window_seconds must be a finite non-negative number, got {required_window_seconds!r}"
        )
    if not _is_strict_int(min_distinct_scars) or min_distinct_scars < 0:
        raise ValueError(
            f"min_distinct_scars must be a non-negative int, got {min_distinct_scars!r}"
        )

    c1 = _eval_condition_1(bundle, required_window_seconds=required_window_seconds)
    c2, qualifying_scars = _eval_condition_2(
        bundle, min_distinct_scars=min_distinct_scars
    )
    c3 = _eval_condition_3(qualifying_scars, min_distinct_scars=min_distinct_scars)
    c4 = _eval_condition_4(bundle)
    c5 = _eval_condition_5(bundle)

    conditions: dict[str, dict[str, Any]] = {
        "condition_1_continuous_execution": c1,
        "condition_2_distinct_real_scars": c2,
        "condition_3_causal_receipts": c3,
        "condition_4_verified_live_activation": c4,
        "condition_5_paired_delta": c5,
    }

    missing_rungs: list[str] = []
    failed_checks: list[str] = []
    for name, result in conditions.items():
        st = result.get("status")
        if st == "FAIL":
            failed_checks.append(name)
        elif st != "PASS":
            missing_rungs.append(name)

    if failed_checks:
        verdict = "FAILED"
    elif missing_rungs:
        verdict = "INCOMPLETE"
    else:
        verdict = "PROVEN"

    evaluated_at = _non_empty_str(bundle.get("evaluated_at_utc")) or datetime.now(
        timezone.utc
    ).isoformat()

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "verdict": verdict,
        "proven": verdict == "PROVEN",
        "run_id": c1.get("run_id"),
        "evaluated_at_utc": evaluated_at,
        "required_window_seconds": float(required_window_seconds),
        "min_distinct_scars": int(min_distinct_scars),
        "conditions": conditions,
        "missing_rungs": missing_rungs,
        "failed_checks": failed_checks,
    }
    receipt["receipt_sha256"] = compute_proof_receipt_sha256(receipt)
    return receipt


def render_proof_receipt_markdown(receipt: Mapping[str, Any]) -> str:
    """Render a proof receipt mapping into a concise Markdown report."""
    if not isinstance(receipt, Mapping):
        raise TypeError("receipt must be a Mapping")
    verdict = str(receipt.get("verdict", "UNKNOWN"))
    schema_version = str(receipt.get("schema_version", SCHEMA_VERSION))
    run_id = receipt.get("run_id") or "<none>"
    evaluated_at = receipt.get("evaluated_at_utc") or "<unknown>"
    digest = receipt.get("receipt_sha256") or "<unsigned>"

    lines: list[str] = [
        "# RSI Proof Crucible Receipt",
        "",
        f"- **Verdict:** `{verdict}`",
        f"- **Schema Version:** `{schema_version}`",
        f"- **Run ID:** `{run_id}`",
        f"- **Evaluated At (UTC):** `{evaluated_at}`",
        f"- **Receipt SHA-256:** `{digest}`",
        "",
        "## 5-Condition Honesty Ladder",
        "",
        "| Condition | Status | Reasons |",
        "| --- | --- | --- |",
    ]

    conditions = receipt.get("conditions")
    if isinstance(conditions, Mapping):
        for name, detail in conditions.items():
            if isinstance(detail, Mapping):
                st = str(detail.get("status", "UNKNOWN"))
                reasons_raw = detail.get("reasons")
                reasons_str = (
                    ", ".join(str(r) for r in reasons_raw)
                    if isinstance(reasons_raw, list) and reasons_raw
                    else "ok"
                )
            else:
                st = "UNKNOWN"
                reasons_str = "invalid_condition_entry"
            lines.append(f"| `{name}` | `{st}` | {reasons_str} |")

    missing_rungs = receipt.get("missing_rungs")
    if isinstance(missing_rungs, list) and missing_rungs:
        lines.extend(["", "## Missing Rungs", ""])
        for rung in missing_rungs:
            lines.append(f"- `{rung}`")

    failed_checks = receipt.get("failed_checks")
    if isinstance(failed_checks, list) and failed_checks:
        lines.extend(["", "## Failed Checks", ""])
        for check in failed_checks:
            lines.append(f"- `{check}`")

    lines.append("")
    return "\n".join(lines)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def persist_proof_receipt(
    repo_root: Path | str,
    receipt: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, str]:
    """Atomically persist proof receipt JSON and Markdown artifacts."""
    if not isinstance(receipt, Mapping):
        raise TypeError("receipt must be a Mapping")

    if ops_dir is not None:
        base = Path(ops_dir) / "rsi"
        json_path = base / "proof_receipt.json"
        md_path = base / "proof_receipt.md"
    else:
        root = Path(repo_root)
        json_path = root / DEFAULT_RECEIPT_JSON_REL_PATH
        md_path = root / DEFAULT_RECEIPT_MD_REL_PATH

    receipt_to_write = dict(receipt)
    claimed_digest = _non_empty_str(receipt_to_write.get("receipt_sha256"))
    if claimed_digest is None:
        receipt_to_write["receipt_sha256"] = compute_proof_receipt_sha256(
            receipt_to_write
        )
    elif not verify_proof_receipt_digest(receipt_to_write):
        raise ValueError("receipt_sha256 digest verification failed")

    json_text = (
        json.dumps(
            receipt_to_write,
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    )
    md_text = render_proof_receipt_markdown(receipt_to_write)

    _atomic_write_text(json_path, json_text)
    _atomic_write_text(md_path, md_text)

    return {
        "json_path": str(json_path),
        "md_path": str(md_path),
        "receipt_sha256": str(receipt_to_write["receipt_sha256"]),
    }


def build_zero_bounce_proof_receipt(
    *,
    run_id: str,
    scope: str,
    exit_code: int,
    local_catches: int = 0,
    ci_bounces_avoided: int = 0,
    verification_rung: str = "unit_verified",
    three_gear_execution: Mapping[str, Any] | None = None,
    evaluated_at_utc: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic, tamper-evident zero-bounce pre-push proof receipt."""
    clean_run_id = _non_empty_str(run_id)
    if clean_run_id is None:
        raise ValueError("run_id must be a non-empty string")
    clean_scope = _non_empty_str(scope)
    if clean_scope is None:
        raise ValueError("scope must be a non-empty string")
    if not _is_strict_int(exit_code):
        raise ValueError("exit_code must be an int")
    if not _is_strict_int(local_catches) or local_catches < 0:
        raise ValueError("local_catches must be a non-negative int")
    if not _is_strict_int(ci_bounces_avoided) or ci_bounces_avoided < 0:
        raise ValueError("ci_bounces_avoided must be a non-negative int")
    if verification_rung not in VALID_VERIFICATION_RUNGS:
        raise ValueError(
            f"verification_rung must be one of {sorted(VALID_VERIFICATION_RUNGS)}, got {verification_rung!r}"
        )

    if three_gear_execution is not None and not isinstance(three_gear_execution, Mapping):
        raise TypeError("three_gear_execution must be a Mapping or None")
    tg_in = three_gear_execution if isinstance(three_gear_execution, Mapping) else {}
    three_gear = {
        "engine_model": "3-Gear Cognitive Engine (S0 Blood + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214)",
        "s0_blood": bool(tg_in.get("s0_blood", False)),
        "s1_jev": bool(tg_in.get("s1_jev", False)),
        "s2_deepseek": bool(tg_in.get("s2_deepseek", False)),
    }

    ts = _non_empty_str(evaluated_at_utc) or datetime.now(timezone.utc).isoformat()
    receipt: dict[str, Any] = {
        "schema_version": "zero_bounce_proof_receipt.v1",
        "run_id": clean_run_id,
        "scope": clean_scope,
        "exit_code": exit_code,
        "passed": exit_code == 0,
        "local_catches": local_catches,
        "ci_bounces_avoided": ci_bounces_avoided,
        "verification_rung": verification_rung,
        "three_gear_execution": three_gear,
        "evaluated_at_utc": ts,
    }
    receipt["receipt_sha256"] = compute_proof_receipt_sha256(receipt)
    return receipt


def validate_proof_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Validate structure, types, Honesty Ladder rung, and SHA-256 digest of a proof receipt."""
    errors: list[str] = []
    if not isinstance(receipt, Mapping):
        return {"valid": False, "errors": ["receipt_not_mapping"]}

    if _non_empty_str(receipt.get("schema_version")) is None:
        errors.append("missing_schema_version")
    if _non_empty_str(receipt.get("run_id")) is None:
        errors.append("missing_run_id")
    if _non_empty_str(receipt.get("evaluated_at_utc")) is None:
        errors.append("missing_evaluated_at_utc")

    if receipt.get("schema_version") == SCHEMA_VERSION:
        req_window = receipt.get("required_window_seconds")
        if not _is_real_number(req_window) or float(req_window) < 0.0:
            errors.append("invalid_required_window_seconds")
        min_scars = receipt.get("min_distinct_scars")
        if not _is_strict_int(min_scars) or min_scars < 0:
            errors.append("invalid_min_distinct_scars")
        if not isinstance(receipt.get("conditions"), Mapping):
            errors.append("invalid_conditions")
        verdict = receipt.get("verdict")
        proven = receipt.get("proven")
        if not isinstance(proven, bool):
            errors.append("invalid_proven")
        elif proven is not (verdict == "PROVEN"):
            errors.append("proven_verdict_mismatch")
        if not isinstance(receipt.get("missing_rungs"), list):
            errors.append("invalid_missing_rungs")
        if not isinstance(receipt.get("failed_checks"), list):
            errors.append("invalid_failed_checks")

    if receipt.get("schema_version") == "zero_bounce_proof_receipt.v1":
        if _non_empty_str(receipt.get("scope")) is None:
            errors.append("missing_scope")
        exit_code = receipt.get("exit_code")
        if not _is_strict_int(exit_code):
            errors.append("invalid_exit_code")
        elif receipt.get("passed") is not (exit_code == 0):
            errors.append("passed_exit_code_mismatch")
        for count_key in ("local_catches", "ci_bounces_avoided"):
            val = receipt.get(count_key)
            if not _is_strict_int(val) or val < 0:
                errors.append(f"invalid_{count_key}")
        rung = receipt.get("verification_rung")
        if rung not in VALID_VERIFICATION_RUNGS:
            errors.append("invalid_verification_rung")
        tg = receipt.get("three_gear_execution")
        if not isinstance(tg, Mapping):
            errors.append("missing_three_gear_execution")
        else:
            for gear_key in ("s0_blood", "s1_jev", "s2_deepseek"):
                if not isinstance(tg.get(gear_key), bool):
                    errors.append(f"invalid_three_gear_{gear_key}")

    if not verify_proof_receipt_digest(receipt):
        errors.append("digest_verification_failed")

    return {"valid": len(errors) == 0, "errors": errors}
