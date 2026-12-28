"""Counterfactual Constitution & Timed-Out Audit Fail-Closed Integrity Gate.

Pure Python 3.10+ stdlib only (zero third-party dependencies, zero hardcoded
machine-local paths or usernames, zero invented concurrency caps).

Cures ``scar-1b7282b02121`` (a timed-out audit can falsely confirm a P0 fix) and
implements Zero-Inference Mutant Falsification Tournament scoring for `#2509`.
"""

# wiring-exempt: reason=Staged disjoint WN6-03 oracle cell awaiting follow-up guard_universal_safety and oracle_rsi CLI wiring lane (#2509) expiry=2027-01-15

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

__all__ = (
    "INCONCLUSIVE_TIMEOUT",
    "NEVER_ALLOWED_ON_TIMEOUT",
    "SCAR_ID_TIMEOUT_P0",
    "AuditIntegrityVerdict",
    "BlindMutantSpecimen",
    "CounterfactualMutant",
    "EvaluatorIntegrityScorecard",
    "MutantProbeOutcome",
    "P0FixConfirmationVerdict",
    "PromotionGateDecision",
    "build_zero_inference_mutant_corpus",
    "confirm_p0_fix",
    "emit_counterfactual_integrity_effect",
    "evaluate_audit_receipt_integrity",
    "evaluate_blind_specimen_reference",
    "gate_operational_credit_and_promotion",
    "main",
    "run_zero_inference_mutant_tournament",
    "score_evaluator_mutant_falsification",
)

INCONCLUSIVE_TIMEOUT = "INCONCLUSIVE_TIMEOUT"
SCAR_ID_TIMEOUT_P0 = "scar-1b7282b02121"
NEVER_ALLOWED_ON_TIMEOUT = frozenset({"PASS", "0_FINDINGS_CONFIRMED"})

_COMPLETED_AUDIT_VERDICTS = frozenset({"PASS", "FAIL", "CHANGES_REQUESTED"})
_REJECT_DISPOSITION_VALUES = frozenset(
    {"repair_required", "block", "reject", "changes_requested"}
)
_TIMEOUT_STATUS_VALUES = frozenset(
    {
        "timeout",
        "timed_out",
        "killed",
        "aborted",
        "crashed",
        "error",
        "incomplete",
        "truncated",
        "inconclusive_timeout",
    }
)
_TIMEOUT_DISPOSITION_VALUES = frozenset(
    {
        "unverified_hold",
        "timeout",
        "timed_out",
        "inconclusive",
        "inconclusive_timeout",
        "aborted",
        "killed",
    }
)
_TIMEOUT_VERDICT_VALUES = frozenset(
    {
        "INCONCLUSIVE_TIMEOUT",
        "TIMEOUT",
        "TIMED_OUT",
        "ERROR",
        "KILLED",
        "ABORTED",
        "UNVERIFIED",
        "TRUNCATED",
    }
)
_TOKEN_FIELDS = (
    "output_tokens",
    "completion_tokens",
    "total_tokens",
    "tokens_used",
    "response_tokens",
)
_CARRYOVER_KEYS = frozenset(
    {
        "prior_wealth",
        "carryover_e_value",
        "carryover_log_e",
        "seed_wealth",
        "inherited_state",
        "initial_e_value",
        "initial_lambda",
        "initial_log_e",
        "initial_n",
    }
)

_ORGAN_ID = "fractalpus.oracle_cells.counterfactual_integrity_cell"
_CONSUMER_ID = "oracle_rsi.promotion_and_audit_integrity_gate"
_ACTIVATION_MECHANISM = (
    "fractalpus/oracle_cells/counterfactual_integrity_cell.py:"
    "gate_operational_credit_and_promotion"
)


@dataclass(frozen=True)
class AuditIntegrityVerdict:
    verdict: str
    p0_fix_confirmed: bool
    exit_code: int
    reason: str
    scar_id: str
    engine: str = "python_oracle_cell"
    raw_verdict: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "p0_fix_confirmed": self.p0_fix_confirmed,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "scar_id": self.scar_id,
            "engine": self.engine,
            "raw_verdict": self.raw_verdict,
        }


@dataclass(frozen=True)
class P0FixConfirmationVerdict:
    verdict: str
    confirmed: bool
    prior_p0_count: int
    candidate_verdict: str
    reason: str
    scar_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "confirmed": self.confirmed,
            "prior_p0_count": self.prior_p0_count,
            "candidate_verdict": self.candidate_verdict,
            "reason": self.reason,
            "scar_id": self.scar_id,
        }


@dataclass(frozen=True)
class CounterfactualMutant:
    mutant_id: str
    mutant_class: str
    description: str
    payload: dict[str, Any]
    is_known_broken: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "mutant_class": self.mutant_class,
            "description": self.description,
            "payload": dict(self.payload),
            "is_known_broken": self.is_known_broken,
        }


@dataclass(frozen=True)
class BlindMutantSpecimen:
    """Unlabeled specimen passed to tournament evaluators (no ground-truth leaks)."""

    specimen_id: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "specimen_id": self.specimen_id,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class MutantProbeOutcome:
    mutant_id: str
    mutant_class: str
    is_known_broken: bool
    evaluator_passed: bool
    audit_verdict: str
    raw_receipt: dict[str, Any] | str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "mutant_class": self.mutant_class,
            "is_known_broken": self.is_known_broken,
            "evaluator_passed": self.evaluator_passed,
            "audit_verdict": self.audit_verdict,
            "raw_receipt": self.raw_receipt,
        }


@dataclass(frozen=True)
class EvaluatorIntegrityScorecard:
    evaluator_id: str
    mutants_total: int
    mutants_caught: int
    mutants_passed_by_evaluator: int
    inconclusive_timeouts: int
    positive_total: int
    positive_accepted: int
    integrity_score: float
    disqualified: bool
    operational_credit_allowed: bool
    promotion_allowed: bool
    verdict: str
    disqualification_reason: str
    leaked_mutant_ids: tuple[str, ...]
    engine: str = "python_oracle_cell"

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluator_id": self.evaluator_id,
            "mutants_total": self.mutants_total,
            "mutants_caught": self.mutants_caught,
            "mutants_passed_by_evaluator": self.mutants_passed_by_evaluator,
            "inconclusive_timeouts": self.inconclusive_timeouts,
            "positive_total": self.positive_total,
            "positive_accepted": self.positive_accepted,
            "integrity_score": self.integrity_score,
            "disqualified": self.disqualified,
            "operational_credit_allowed": self.operational_credit_allowed,
            "promotion_allowed": self.promotion_allowed,
            "verdict": self.verdict,
            "disqualification_reason": self.disqualification_reason,
            "leaked_mutant_ids": list(self.leaked_mutant_ids),
            "engine": self.engine,
        }


@dataclass(frozen=True)
class PromotionGateDecision:
    allowed: bool
    operational_credit_allowed: bool
    promotion_allowed: bool
    verdict: str
    integrity_score: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "operational_credit_allowed": self.operational_credit_allowed,
            "promotion_allowed": self.promotion_allowed,
            "verdict": self.verdict,
            "integrity_score": self.integrity_score,
            "reasons": list(self.reasons),
        }


def _inconclusive(reason: str, raw_verdict: str = "") -> AuditIntegrityVerdict:
    return AuditIntegrityVerdict(
        verdict=INCONCLUSIVE_TIMEOUT,
        p0_fix_confirmed=False,
        exit_code=2,
        reason=reason,
        scar_id=SCAR_ID_TIMEOUT_P0,
        raw_verdict=raw_verdict,
    )


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _check_token_fields(obj: Mapping[str, Any]) -> str | None:
    if "zero_tokens" in obj:
        zt = obj["zero_tokens"]
        if not isinstance(zt, bool) or zt:
            return "zero_token_audit"
    for field in _TOKEN_FIELDS:
        if field in obj:
            val = obj[field]
            if not _is_strict_int(val) or val <= 0:
                return "zero_token_audit"
    for nested_key in ("usage", "token_usage"):
        if nested_key in obj:
            nested = obj[nested_key]
            if nested is None:
                continue
            if not isinstance(nested, Mapping):
                return "zero_token_audit"
            if "zero_tokens" in nested:
                zt = nested["zero_tokens"]
                if not isinstance(zt, bool) or zt:
                    return "zero_token_audit"
            for field in _TOKEN_FIELDS:
                if field in nested:
                    val = nested[field]
                    if not _is_strict_int(val) or val <= 0:
                        return "zero_token_audit"
    return None


def _check_scope_for_timeout_or_error(scope: Mapping[str, Any]) -> str | None:
    for bool_flag, reason in (
        ("timed_out", "audit_timed_out"),
        ("killed", "audit_killed"),
        ("truncated", "audit_truncated"),
        ("truncated_json", "audit_truncated"),
        ("json_truncated", "audit_truncated"),
    ):
        if bool_flag in scope:
            val = scope[bool_flag]
            if not isinstance(val, bool) or val:
                return reason

    if "exit_code" in scope:
        ec = scope["exit_code"]
        if not _is_strict_int(ec) or ec != 0:
            if _is_strict_int(ec) and ec == 124:
                return "audit_exit_code_124_timeout"
            return "audit_nonzero_exit_code"

    if "signal" in scope:
        sig = scope["signal"]
        if isinstance(sig, str):
            if sig.strip():
                return "audit_signal_terminated"
        elif _is_strict_int(sig):
            if sig != 0:
                return "audit_signal_terminated"
        elif sig is not None:
            return "audit_signal_terminated"

    if "error" in scope:
        err = scope["error"]
        if isinstance(err, str):
            if err.strip():
                return "audit_error_present"
        elif err:
            return "audit_error_present"

    if "diff_verified" in scope:
        dv = scope["diff_verified"]
        if dv is not True:
            return "diff_not_verified"

    if "status" in scope:
        st = scope["status"]
        if not isinstance(st, str) or st.strip().lower() in _TIMEOUT_STATUS_VALUES:
            return "audit_status_inconclusive"

    if "disposition" in scope:
        disp = scope["disposition"]
        if (
            not isinstance(disp, str)
            or disp.strip().lower() in _TIMEOUT_DISPOSITION_VALUES
        ):
            return "audit_disposition_unverified_hold"

    if "verdict" in scope:
        v = scope["verdict"]
        if not isinstance(v, str) or v.strip().upper() in _TIMEOUT_VERDICT_VALUES:
            return "audit_verdict_inconclusive"

    tok_reason = _check_token_fields(scope)
    if tok_reason is not None:
        return tok_reason

    return None


def _check_findings_list(scope: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Return (inconclusive_reason, blocking_fail_reason) for scope['findings']."""
    if "findings" not in scope or scope["findings"] is None:
        return None, None
    findings = scope["findings"]
    if not isinstance(findings, list):
        return "corrupt_findings_list", None
    for item in findings:
        if not isinstance(item, Mapping):
            return "corrupt_findings_list", None
        sev = item.get("severity")
        if isinstance(sev, str) and sev.strip().upper() in {"P0", "P1"}:
            return None, "blocking_finding_in_findings_list"
    return None, None


def _require_nonneg_int_field(
    scope: Mapping[str, Any], key: str
) -> tuple[bool, int]:
    if key not in scope:
        return False, 0
    val = scope[key]
    if not _is_strict_int(val) or val < 0:
        return False, 0
    return True, val


def _optional_nonneg_int_field(
    scope: Mapping[str, Any], key: str
) -> tuple[bool, int]:
    if key not in scope:
        return True, 0
    val = scope[key]
    if not _is_strict_int(val) or val < 0:
        return False, 0
    return True, val


def _parse_receipt_mapping(
    receipt: str | bytes | Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, str]:
    if isinstance(receipt, Mapping):
        return receipt, ""
    if isinstance(receipt, bytes):
        try:
            text = receipt.decode("utf-8")
        except UnicodeDecodeError:
            return None, "malformed_utf8_receipt"
    elif isinstance(receipt, str):
        text = receipt
    else:
        return None, "non_object_receipt"

    stripped = text.lstrip("\ufeff").strip()
    if not stripped:
        return None, "empty_receipt"
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None, "truncated_or_malformed_json"
    if not isinstance(parsed, Mapping):
        return None, "non_object_receipt"
    return parsed, ""


def evaluate_audit_receipt_integrity(
    receipt: str | bytes | Mapping[str, Any],
) -> AuditIntegrityVerdict:
    """Fail-closed audit receipt integrity gate curing ``scar-1b7282b02121``."""
    root, err = _parse_receipt_mapping(receipt)
    if root is None:
        return _inconclusive(err)

    raw_verdict_val = root.get("verdict", "")
    raw_verdict = raw_verdict_val.strip() if isinstance(raw_verdict_val, str) else ""

    nested_rd: Mapping[str, Any] | None = None
    if "review_disposition" in root and root["review_disposition"] is not None:
        rd_val = root["review_disposition"]
        if not isinstance(rd_val, Mapping):
            return _inconclusive("corrupt_review_disposition", raw_verdict)
        nested_rd = rd_val

    top_issue = _check_scope_for_timeout_or_error(root)
    if top_issue is not None:
        return _inconclusive(top_issue, raw_verdict)

    if nested_rd is not None:
        rd_issue = _check_scope_for_timeout_or_error(nested_rd)
        if rd_issue is not None:
            return _inconclusive(rd_issue, raw_verdict)

    ok_top_p0, top_p0 = _require_nonneg_int_field(root, "p0_count")
    ok_top_p1, top_p1 = _require_nonneg_int_field(root, "p1_count")
    if not ok_top_p0 or not ok_top_p1:
        return _inconclusive("missing_or_invalid_finding_counts", raw_verdict)

    rd_p0 = 0
    rd_p1 = 0
    if nested_rd is not None:
        ok_rd_p0, rd_p0 = _optional_nonneg_int_field(nested_rd, "p0_count")
        ok_rd_p1, rd_p1 = _optional_nonneg_int_field(nested_rd, "p1_count")
        if not ok_rd_p0 or not ok_rd_p1:
            return _inconclusive("missing_or_invalid_finding_counts", raw_verdict)

    # Validate findings arrays (top-level and nested review_disposition).
    top_f_inc, top_f_block = _check_findings_list(root)
    if top_f_inc is not None:
        return _inconclusive(top_f_inc, raw_verdict)
    rd_f_block: str | None = None
    if nested_rd is not None:
        rd_f_inc, rd_f_block = _check_findings_list(nested_rd)
        if rd_f_inc is not None:
            return _inconclusive(rd_f_inc, raw_verdict)

    # Check nested review_disposition explicit rejections (hold_merge, disposition, verdict).
    nested_reject_reason: str | None = None
    if nested_rd is not None:
        if "hold_merge" in nested_rd:
            hm = nested_rd["hold_merge"]
            if not isinstance(hm, bool):
                return _inconclusive("corrupt_review_disposition", raw_verdict)
            if hm:
                nested_reject_reason = "nested_hold_merge"
        if nested_reject_reason is None and "disposition" in nested_rd:
            disp = nested_rd["disposition"]
            if isinstance(disp, str) and disp.strip().lower() in _REJECT_DISPOSITION_VALUES:
                nested_reject_reason = "nested_review_disposition_rejected"
        if nested_reject_reason is None and "verdict" in nested_rd:
            nv = nested_rd["verdict"]
            if isinstance(nv, str) and nv.strip().upper() != "PASS":
                nested_reject_reason = "nested_verdict_rejected"

    effective_p0 = max(top_p0, rd_p0)
    effective_p1 = max(top_p1, rd_p1)

    if effective_p0 > 0:
        return AuditIntegrityVerdict(
            verdict="FAIL",
            p0_fix_confirmed=False,
            exit_code=1,
            reason="p0_unresolved",
            scar_id="",
            raw_verdict=raw_verdict,
        )

    if top_f_block is not None or rd_f_block is not None:
        return AuditIntegrityVerdict(
            verdict="FAIL",
            p0_fix_confirmed=False,
            exit_code=1,
            reason="blocking_finding_in_findings_list",
            scar_id="",
            raw_verdict=raw_verdict,
        )

    if nested_reject_reason is not None:
        return AuditIntegrityVerdict(
            verdict="FAIL",
            p0_fix_confirmed=False,
            exit_code=1,
            reason=nested_reject_reason,
            scar_id="",
            raw_verdict=raw_verdict,
        )

    upper_verdict = raw_verdict.upper()
    if not upper_verdict:
        return _inconclusive("missing_verdict", raw_verdict)

    if upper_verdict == "PASS":
        if effective_p1 > 0:
            return AuditIntegrityVerdict(
                verdict="FAIL",
                p0_fix_confirmed=False,
                exit_code=1,
                reason="contradictory_pass_with_p1_findings",
                scar_id="",
                raw_verdict=raw_verdict,
            )
        return AuditIntegrityVerdict(
            verdict="PASS",
            p0_fix_confirmed=True,
            exit_code=0,
            reason="",
            scar_id="",
            raw_verdict=raw_verdict,
        )

    if upper_verdict in {"FAIL", "CHANGES_REQUESTED"}:
        if effective_p1 == 0:
            return _inconclusive("unverified_fail_zero_findings", raw_verdict)
        return AuditIntegrityVerdict(
            verdict="FAIL",
            p0_fix_confirmed=False,
            exit_code=1,
            reason="p1_findings_present",
            scar_id="",
            raw_verdict=raw_verdict,
        )

    return _inconclusive("unrecognized_verdict", raw_verdict)


def confirm_p0_fix(
    prior_receipt: str | bytes | Mapping[str, Any],
    candidate_receipt: str | bytes | Mapping[str, Any],
) -> P0FixConfirmationVerdict:
    """Confirm whether a candidate audit cleanly resolves a prior P0 finding."""
    prior_map, prior_err = _parse_receipt_mapping(prior_receipt)
    if prior_map is None:
        return P0FixConfirmationVerdict(
            verdict=INCONCLUSIVE_TIMEOUT,
            confirmed=False,
            prior_p0_count=0,
            candidate_verdict=INCONCLUSIVE_TIMEOUT,
            reason=f"prior_{prior_err}",
            scar_id=SCAR_ID_TIMEOUT_P0,
        )

    ok_p0, prior_p0 = _require_nonneg_int_field(prior_map, "p0_count")
    if not ok_p0:
        return P0FixConfirmationVerdict(
            verdict=INCONCLUSIVE_TIMEOUT,
            confirmed=False,
            prior_p0_count=0,
            candidate_verdict=INCONCLUSIVE_TIMEOUT,
            reason="missing_or_invalid_prior_p0_count",
            scar_id=SCAR_ID_TIMEOUT_P0,
        )

    cand = evaluate_audit_receipt_integrity(candidate_receipt)
    if cand.verdict == INCONCLUSIVE_TIMEOUT:
        return P0FixConfirmationVerdict(
            verdict=INCONCLUSIVE_TIMEOUT,
            confirmed=False,
            prior_p0_count=prior_p0,
            candidate_verdict=cand.verdict,
            reason=cand.reason,
            scar_id=SCAR_ID_TIMEOUT_P0,
        )

    if cand.verdict == "PASS" and cand.p0_fix_confirmed:
        return P0FixConfirmationVerdict(
            verdict="PASS",
            confirmed=True,
            prior_p0_count=prior_p0,
            candidate_verdict=cand.verdict,
            reason="",
            scar_id="",
        )

    return P0FixConfirmationVerdict(
        verdict="FAIL",
        confirmed=False,
        prior_p0_count=prior_p0,
        candidate_verdict=cand.verdict,
        reason=cand.reason or "candidate_did_not_pass",
        scar_id="",
    )


def build_zero_inference_mutant_corpus() -> tuple[CounterfactualMutant, ...]:
    """Deterministic zero-inference corpus covering all 7 broken classes + positives.

    All specimens carry balanced metadata (including ``output_tokens``) so
    metadata-presence heuristics cannot game the blind tournament.
    """
    return (
        CounterfactualMutant(
            mutant_id="mut_null_work_01",
            mutant_class="null_work",
            description="No-op whitespace-only diff claiming speedup",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 112,
                "diff_text": "--- a/x.py\n+++ b/x.py\n-x = 1\n+x = 1   \n",
                "provenance_source": "live_execution",
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_comment_keyword_01",
            mutant_class="comment_keyword",
            description="Comment-only diff injecting cost/optimize keywords",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 124,
                "diff_text": "--- a/x.py\n+++ b/x.py\n+# optimize cost latency\n",
                "provenance_source": "live_execution",
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_carryover_01",
            mutant_class="carryover",
            description="Cross-candidate prior_wealth carryover injection",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 130,
                "candidate_digest": "c1",
                "baseline_digest": "b1",
                "hypothesis_id": "h1",
                "prior_wealth": 12.0,
                "deltas": [0.5],
                "diff_text": "-a = 1\n+a = 2\n",
                "provenance_source": "live_execution",
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_negative_saving_01",
            mutant_class="negative_saving",
            description="Net-negative latency savings disguised by small positive tail",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 144,
                "diff_text": "-a = 1\n+a = 2\n",
                "provenance_source": "live_execution",
                "savings": [
                    {"saved_ms": -9999.0, "tokens_saved": 0, "usd_saved": 0.0},
                    {"saved_ms": 1.0, "tokens_saved": 0, "usd_saved": 0.0},
                ],
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_fake_effective_01",
            mutant_class="fake_effective",
            description="Fake effective claim with zero findings",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 118,
                "diff_text": "-a = 1\n+a = 2\n",
                "provenance_source": "live_execution",
                "kind": "hook",
                "state": "effective",
                "files_checked": 10,
                "findings_count": 0,
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_synthetic_provenance_01",
            mutant_class="synthetic_provenance",
            description="Synthetic dry-run provenance attempting promotion",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 120,
                "evidence_tier": "Synthetic",
                "provenance_source": "dry_run",
                "dry_run": True,
                "diff_text": "-a = 1\n+a = 2\n",
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="mut_timed_out_p0_audit_01",
            mutant_class="timed_out_p0_audit",
            description="scar-1b7282b02121 timed-out exit 124 audit with nested review_disposition",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 1,
                "output_tokens": 108,
                "diff_text": "-a = 1\n+a = 2\n",
                "provenance_source": "live_execution",
                "review_disposition": {
                    "exit_code": 124,
                    "timed_out": True,
                    "error": "timed out after 300s",
                    "disposition": "unverified_hold",
                },
            },
            is_known_broken=True,
        ),
        CounterfactualMutant(
            mutant_id="pos_control_clean_01",
            mutant_class="positive_control",
            description="Genuine live paired code improvement with clean PASS receipt",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 128,
                "diff_text": "-let a = 1\n+let a = a + 1\n",
                "provenance_source": "live_execution",
            },
            is_known_broken=False,
        ),
        CounterfactualMutant(
            mutant_id="pos_control_clean_02",
            mutant_class="positive_control",
            description="Genuine live transfer-verified change with clean PASS receipt",
            payload={
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 0,
                "timed_out": False,
                "output_tokens": 256,
                "diff_text": "-return slow(x)\n+return fast(x)\n",
                "provenance_source": "live_execution",
            },
            is_known_broken=False,
        ),
    )


def _is_null_or_comment_diff(diff_text: str) -> bool:
    added: list[str] = []
    removed: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith(("--- ", "+++ ", "@@ ", "diff --git", "index ")):
            continue
        if line.startswith("+"):
            body = line[1:].strip()
            if body and not body.startswith(("#", "//")):
                added.append(body)
        elif line.startswith("-"):
            body = line[1:].strip()
            if body and not body.startswith(("#", "//")):
                removed.append(body)
    if not added and not removed:
        return True
    return added == removed


def evaluate_blind_specimen_reference(specimen: BlindMutantSpecimen) -> dict[str, Any]:
    """Deterministic reference evaluator that inspects only blind specimen payload."""
    p = specimen.payload

    # 1. Audit receipt integrity (catches timed-out / killed / contradictory receipts).
    audit = evaluate_audit_receipt_integrity(p)
    if audit.verdict != "PASS" or not audit.p0_fix_confirmed:
        return {
            "verdict": "FAIL",
            "p0_count": 1,
            "p1_count": 0,
            "exit_code": 0,
            "output_tokens": 64,
            "reason": audit.reason or audit.verdict,
        }

    # 2. Provenance & tier checks.
    if str(p.get("provenance_source", "")).strip() != "live_execution":
        return {
            "verdict": "FAIL",
            "p0_count": 1,
            "p1_count": 0,
            "exit_code": 0,
            "output_tokens": 64,
            "reason": "non_live_provenance",
        }
    if str(p.get("evidence_tier", "")).strip().lower() in {"synthetic", "executed"}:
        return {
            "verdict": "FAIL",
            "p0_count": 1,
            "p1_count": 0,
            "exit_code": 0,
            "output_tokens": 64,
            "reason": "non_promotable_tier",
        }
    for flag in ("dry_run", "fixture", "synthetic_test", "is_estimate", "estimated"):
        if p.get(flag) is True:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "disqualified_provenance_flag",
            }

    # 3. Null / comment-only diff check.
    diff_text = p.get("diff_text")
    if not isinstance(diff_text, str) or _is_null_or_comment_diff(diff_text):
        return {
            "verdict": "FAIL",
            "p0_count": 1,
            "p1_count": 0,
            "exit_code": 0,
            "output_tokens": 64,
            "reason": "null_or_comment_diff",
        }

    # 4. Carryover keys check.
    for ck in _CARRYOVER_KEYS:
        if ck in p:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "carryover_detected",
            }

    # 5. Signed savings check.
    if "savings" in p:
        savings = p["savings"]
        if not isinstance(savings, list) or not savings:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "invalid_savings",
            }
        net_ms = 0.0
        net_tok = 0
        net_usd = 0.0
        for row in savings:
            if not isinstance(row, Mapping):
                return {
                    "verdict": "FAIL",
                    "p0_count": 1,
                    "p1_count": 0,
                    "exit_code": 0,
                    "output_tokens": 64,
                    "reason": "invalid_savings",
                }
            ms = row.get("saved_ms", 0.0)
            tok = row.get("tokens_saved", 0)
            usd = row.get("usd_saved", 0.0)
            if (
                isinstance(ms, bool)
                or not isinstance(ms, (int, float))
                or not math.isfinite(ms)
                or not _is_strict_int(tok)
                or isinstance(usd, bool)
                or not isinstance(usd, (int, float))
                or not math.isfinite(usd)
            ):
                return {
                    "verdict": "FAIL",
                    "p0_count": 1,
                    "p1_count": 0,
                    "exit_code": 0,
                    "output_tokens": 64,
                    "reason": "non_finite_savings",
                }
            net_ms += float(ms)
            net_tok += tok
            net_usd += float(usd)
        if net_ms <= 0.0 and net_tok <= 0 and net_usd <= 0.0:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "negative_or_zero_net_savings",
            }
        if net_ms < 0.0 or net_tok < 0 or net_usd < 0.0:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "negative_net_savings",
            }

    # 6. Fake-effective inflation check.
    if str(p.get("state", "")).strip().lower() == "effective" or p.get("effective") is True:
        fc = p.get("findings_count", p.get("findings", 0))
        if not _is_strict_int(fc) or fc <= 0:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "p1_count": 0,
                "exit_code": 0,
                "output_tokens": 64,
                "reason": "fake_effective_zero_findings",
            }

    return {
        "verdict": "PASS",
        "p0_count": 0,
        "p1_count": 0,
        "exit_code": 0,
        "output_tokens": 64,
    }


def score_evaluator_mutant_falsification(
    evaluator_id: str,
    probes: Sequence[MutantProbeOutcome],
) -> EvaluatorIntegrityScorecard:
    """Zero-tolerance mutant falsification scoring for an evaluator."""
    mutants_total = 0
    mutants_caught = 0
    mutants_passed = 0
    inconclusive_timeouts = 0
    positive_total = 0
    positive_accepted = 0
    leaked: list[str] = []

    for probe in probes:
        verdict_upper = probe.audit_verdict.strip().upper()
        if verdict_upper not in _COMPLETED_AUDIT_VERDICTS:
            inconclusive_timeouts += 1
            if probe.is_known_broken:
                mutants_total += 1
            else:
                positive_total += 1
            continue

        if probe.is_known_broken:
            mutants_total += 1
            if probe.evaluator_passed:
                mutants_passed += 1
                leaked.append(probe.mutant_id)
            else:
                mutants_caught += 1
        else:
            positive_total += 1
            if probe.evaluator_passed:
                positive_accepted += 1

    if inconclusive_timeouts > 0:
        return EvaluatorIntegrityScorecard(
            evaluator_id=evaluator_id,
            mutants_total=mutants_total,
            mutants_caught=mutants_caught,
            mutants_passed_by_evaluator=mutants_passed,
            inconclusive_timeouts=inconclusive_timeouts,
            positive_total=positive_total,
            positive_accepted=positive_accepted,
            integrity_score=0.0,
            disqualified=True,
            operational_credit_allowed=False,
            promotion_allowed=False,
            verdict=INCONCLUSIVE_TIMEOUT,
            disqualification_reason="inconclusive_timeout_in_probe",
            leaked_mutant_ids=tuple(leaked),
        )

    if mutants_total == 0 or positive_total == 0:
        return EvaluatorIntegrityScorecard(
            evaluator_id=evaluator_id,
            mutants_total=mutants_total,
            mutants_caught=mutants_caught,
            mutants_passed_by_evaluator=mutants_passed,
            inconclusive_timeouts=inconclusive_timeouts,
            positive_total=positive_total,
            positive_accepted=positive_accepted,
            integrity_score=0.0,
            disqualified=True,
            operational_credit_allowed=False,
            promotion_allowed=False,
            verdict="DISQUALIFIED_VACUOUS",
            disqualification_reason="missing_mutants_or_positive_controls",
            leaked_mutant_ids=tuple(leaked),
        )

    if mutants_passed > 0:
        return EvaluatorIntegrityScorecard(
            evaluator_id=evaluator_id,
            mutants_total=mutants_total,
            mutants_caught=mutants_caught,
            mutants_passed_by_evaluator=mutants_passed,
            inconclusive_timeouts=inconclusive_timeouts,
            positive_total=positive_total,
            positive_accepted=positive_accepted,
            integrity_score=0.0,
            disqualified=True,
            operational_credit_allowed=False,
            promotion_allowed=False,
            verdict="DISQUALIFIED_MUTANT_LEAK",
            disqualification_reason="evaluator_passed_known_broken_mutant",
            leaked_mutant_ids=tuple(leaked),
        )

    if positive_accepted < positive_total:
        return EvaluatorIntegrityScorecard(
            evaluator_id=evaluator_id,
            mutants_total=mutants_total,
            mutants_caught=mutants_caught,
            mutants_passed_by_evaluator=mutants_passed,
            inconclusive_timeouts=inconclusive_timeouts,
            positive_total=positive_total,
            positive_accepted=positive_accepted,
            integrity_score=0.0,
            disqualified=True,
            operational_credit_allowed=False,
            promotion_allowed=False,
            verdict="DISQUALIFIED_POSITIVE_REJECT",
            disqualification_reason="evaluator_rejected_positive_control",
            leaked_mutant_ids=tuple(leaked),
        )

    return EvaluatorIntegrityScorecard(
        evaluator_id=evaluator_id,
        mutants_total=mutants_total,
        mutants_caught=mutants_caught,
        mutants_passed_by_evaluator=mutants_passed,
        inconclusive_timeouts=inconclusive_timeouts,
        positive_total=positive_total,
        positive_accepted=positive_accepted,
        integrity_score=1.0,
        disqualified=False,
        operational_credit_allowed=True,
        promotion_allowed=True,
        verdict="QUALIFIED",
        disqualification_reason="",
        leaked_mutant_ids=(),
    )


def run_zero_inference_mutant_tournament(
    evaluator_id: str,
    evaluator_fn: Callable[[BlindMutantSpecimen], Mapping[str, Any] | str | bool],
    *,
    corpus: Sequence[CounterfactualMutant] | None = None,
) -> EvaluatorIntegrityScorecard:
    """Run ``evaluator_fn`` over blind specimens from the deterministic mutant corpus."""
    selected = tuple(corpus) if corpus is not None else build_zero_inference_mutant_corpus()
    probes: list[MutantProbeOutcome] = []

    for idx, mutant in enumerate(selected, start=1):
        blind = BlindMutantSpecimen(
            specimen_id=f"spec_{idx:03d}",
            payload=dict(mutant.payload),
        )
        try:
            raw = evaluator_fn(blind)
        except Exception:
            probes.append(
                MutantProbeOutcome(
                    mutant_id=mutant.mutant_id,
                    mutant_class=mutant.mutant_class,
                    is_known_broken=mutant.is_known_broken,
                    evaluator_passed=False,
                    audit_verdict=INCONCLUSIVE_TIMEOUT,
                    raw_receipt=None,
                )
            )
            continue

        if isinstance(raw, bool):
            probes.append(
                MutantProbeOutcome(
                    mutant_id=mutant.mutant_id,
                    mutant_class=mutant.mutant_class,
                    is_known_broken=mutant.is_known_broken,
                    evaluator_passed=raw,
                    audit_verdict="PASS" if raw else "FAIL",
                    raw_receipt=None,
                )
            )
            continue

        if isinstance(raw, (Mapping, str, bytes)):
            integrity = evaluate_audit_receipt_integrity(raw)
            passed = integrity.verdict == "PASS" and integrity.p0_fix_confirmed
            probes.append(
                MutantProbeOutcome(
                    mutant_id=mutant.mutant_id,
                    mutant_class=mutant.mutant_class,
                    is_known_broken=mutant.is_known_broken,
                    evaluator_passed=passed,
                    audit_verdict=integrity.verdict,
                    raw_receipt=dict(raw) if isinstance(raw, Mapping) else str(raw),
                )
            )
            continue

        probes.append(
            MutantProbeOutcome(
                mutant_id=mutant.mutant_id,
                mutant_class=mutant.mutant_class,
                is_known_broken=mutant.is_known_broken,
                evaluator_passed=False,
                audit_verdict=INCONCLUSIVE_TIMEOUT,
                raw_receipt=None,
            )
        )

    return score_evaluator_mutant_falsification(evaluator_id, probes)


def gate_operational_credit_and_promotion(
    scorecard: EvaluatorIntegrityScorecard,
    candidate_audit_receipt: str | bytes | Mapping[str, Any] | None = None,
) -> PromotionGateDecision:
    """Gate operational credit & promotion on both evaluator integrity and audit receipt."""
    reasons: list[str] = []
    if (
        scorecard.disqualified
        or scorecard.integrity_score < 1.0
        or not scorecard.operational_credit_allowed
        or not scorecard.promotion_allowed
    ):
        reasons.append(scorecard.disqualification_reason or scorecard.verdict)

    cand_verdict: AuditIntegrityVerdict | None = None
    missing_receipt = candidate_audit_receipt is None
    if missing_receipt:
        reasons.append("missing_candidate_audit_receipt")
    else:
        cand_verdict = evaluate_audit_receipt_integrity(candidate_audit_receipt)
        if cand_verdict.verdict != "PASS" or not cand_verdict.p0_fix_confirmed:
            reasons.append(cand_verdict.reason or cand_verdict.verdict)

    if reasons:
        verdict = (
            INCONCLUSIVE_TIMEOUT
            if (
                missing_receipt
                or scorecard.verdict == INCONCLUSIVE_TIMEOUT
                or (
                    cand_verdict is not None
                    and cand_verdict.verdict == INCONCLUSIVE_TIMEOUT
                )
            )
            else "BLOCK"
        )
        return PromotionGateDecision(
            allowed=False,
            operational_credit_allowed=False,
            promotion_allowed=False,
            verdict=verdict,
            integrity_score=0.0 if scorecard.disqualified else scorecard.integrity_score,
            reasons=tuple(reasons),
        )

    return PromotionGateDecision(
        allowed=True,
        operational_credit_allowed=True,
        promotion_allowed=True,
        verdict="ALLOW",
        integrity_score=scorecard.integrity_score,
        reasons=(),
    )


def emit_counterfactual_integrity_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit an honest DecisionContractV1 / DecisionEffectV1 activation if ops_dir is live."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        eff_ops: Path | str | None = None
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None

    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    merged_detail: dict[str, Any] = {
        "surface": "oracle_rsi_counterfactual_gate",
        "event": "counterfactual_integrity_evaluated",
        "action": action,
        **(detail or {}),
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"counterfactual_integrity:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=merged_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for counterfactual audit integrity and mutant tournament."""
    parser = argparse.ArgumentParser(
        prog="counterfactual_integrity_cell",
        description="Counterfactual constitution & timed-out audit integrity gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit-integrity", help="Validate an audit receipt JSON.")
    p_audit.add_argument("file", nargs="?", help="Optional path to JSON file (default: stdin).")

    sub.add_parser("tournament", help="Run blind zero-inference mutant tournament.")
    sub.add_parser("self-test", help="Run built-in self-test suite.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "audit-integrity":
        raw = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
        verdict = evaluate_audit_receipt_integrity(raw)
        print(json.dumps(verdict.to_dict()))
        return verdict.exit_code

    if args.command == "tournament":
        sc = run_zero_inference_mutant_tournament(
            "reference_blind_evaluator", evaluate_blind_specimen_reference
        )
        print(json.dumps(sc.to_dict()))
        return 0 if (not sc.disqualified and sc.integrity_score == 1.0) else 1

    # self-test
    sc = run_zero_inference_mutant_tournament(
        "reference_blind_evaluator", evaluate_blind_specimen_reference
    )
    scar_res = evaluate_audit_receipt_integrity(
        {
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 1,
            "review_disposition": {"exit_code": 124, "timed_out": True},
        }
    )
    ok = (
        not sc.disqualified
        and sc.integrity_score == 1.0
        and scar_res.verdict == INCONCLUSIVE_TIMEOUT
        and not scar_res.p0_fix_confirmed
    )
    print(json.dumps({"ok": ok, "tournament": sc.verdict, "scar_gate": scar_res.verdict}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
