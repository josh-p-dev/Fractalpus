"""Independent Blind Witness Grader for Fractalpus Eval Firewall (#2702).

Pure Python 3.10+ standard library only.

Enforces strict separation between:
1. **Expectation Grounding**: derived strictly from raw user/issue/contract
   specifications BEFORE reading any builder self-reports or ``DONE.json`` prose.
2. **Observed Artifact Evidence**: concrete diffs, test outputs, and behavioral
   traces with builder self-praise and rationalization prose stripped out.
3. **Consequential 3-Outcome Verdict** (``act`` / ``escalate`` / ``hold``):
   wired to ``audit_consequential_intelligence`` (``run_perturbation_suite``)
   so cosmetic or judge-ignoring grading fails closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fractalpus.eval.grader_quarantine import (
    FAULT_TAXONOMY,
    build_independent_repair_spec,
    emit_quarantine_receipt,
)

JudgeFn = Callable[[Any], dict[str, Any]]
TriageClientFn = Callable[[dict[str, Any]], Mapping[str, Any]]

FaultClassification = Literal[
    "bad_implementation",
    "defective_grader",
    "misunderstood_spec",
    "invented_constraint",
]
VALID_FAULT_CLASSIFICATIONS: frozenset[str] = frozenset(FAULT_TAXONOMY)

DEFAULT_DEFECTIVE_GRADER_CONFIDENCE = 0.70
DEFAULT_OPENROUTER_FLOOR_MODEL = "deepseek/deepseek-chat:floor"

_BUILDER_SELF_REPORT_KEYS: frozenset[str] = frozenset(
    {
        "done_json",
        "done_prose",
        "builder_report",
        "builder_claims",
        "builder_praise",
        "builder_summary",
        "builder_rationale",
        "self_report",
        "self_certified",
        "self_certification",
        "summary_prose",
        "agent_summary",
        "narrative",
        "rationale",
        "justification",
        "explanation",
        "excuse",
        "closeout_prose",
        "pr_body",
        "pr_description",
        "commit_message",
        "author_notes",
    }
)

_CANDIDATE_DIFF_KEYS: frozenset[str] = frozenset(
    {
        "diff",
        "diff_lines",
        "candidate_diff",
        "git_diff",
        "patch",
        "builder_diff",
        "unified_diff",
        "code_diff",
        "proposed_patch",
    }
)

_CANDIDATE_IDENTITY_LEAKAGE_KEYS: frozenset[str] = frozenset(
    {
        "candidate_id",
        "candidate_label",
        "candidate_name",
        "author",
        "author_id",
        "author_name",
        "model",
        "model_id",
        "model_name",
        "model_slug",
        "provider",
        "vendor",
        "label",
        "gold_label",
        "ground_truth",
        "expected_verdict",
        "expected_outcome",
        "winner",
        "rank",
        "is_baseline",
        "is_candidate",
        "agent_id",
        "builder_id",
        "team",
        "origin_model",
    }
)

_ISOLATION_FORBIDDEN_KEYS: frozenset[str] = (
    _BUILDER_SELF_REPORT_KEYS | _CANDIDATE_DIFF_KEYS | _CANDIDATE_IDENTITY_LEAKAGE_KEYS
)


class IsolationViolationError(ValueError):
    """Raised in strict mode when builder prose or candidate diffs leak into witness input."""

_SELF_PRAISE_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\ball\s+tests?\s+pass(?:ed|ing)?\b", re.IGNORECASE),
    re.compile(r"\beverything\s+(?:works|passed|is\s+green)\b", re.IGNORECASE),
    re.compile(r"\b100%\s+(?:complete|done|verified|passing)\b", re.IGNORECASE),
    re.compile(r"\bself[- ]?certif(?:ied|ication)\b", re.IGNORECASE),
    re.compile(r"\blgtm\b", re.IGNORECASE),
    re.compile(r"\b(?:i|we)\s+(?:verified|confirmed|ensured)\s+everything\b", re.IGNORECASE),
    re.compile(r"\bmission\s+accomplished\b", re.IGNORECASE),
)

_ACT_VERDICTS: frozenset[str] = frozenset({"proceed", "act", "pass", "affirm", "approve", "ok"})
_HOLD_VERDICTS: frozenset[str] = frozenset({"hold", "reject", "fail", "block", "deny"})
_ESCALATE_VERDICTS: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain", "escalate", "unknown", "indeterminate"}
)


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (cleaned,) if cleaned else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[str] = []
        for item in raw:
            s = str(item).strip()
            if s:
                out.append(s)
        return tuple(out)
    s = str(raw).strip()
    return (s,) if s else ()


def _strip_self_praise_lines(lines: Sequence[str]) -> tuple[tuple[str, ...], int]:
    kept: list[str] = []
    removed = 0
    for line in lines:
        text = str(line).strip()
        if not text:
            continue
        if any(pat.search(text) for pat in _SELF_PRAISE_LINE_PATTERNS):
            removed += 1
            continue
        kept.append(text)
    return tuple(kept), removed


@dataclass(frozen=True)
class ExpectationGround:
    """Expectations grounded strictly from raw user/issue/contract specification."""

    spec_id: str
    requirements: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    forbidden_substitutions: tuple[str, ...]
    ignored_builder_fields: tuple[str, ...]
    grounding_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_id": self.spec_id,
            "requirements": list(self.requirements),
            "acceptance_criteria": list(self.acceptance_criteria),
            "forbidden_substitutions": list(self.forbidden_substitutions),
            "ignored_builder_fields": list(self.ignored_builder_fields),
            "grounding_digest": self.grounding_digest,
        }


@dataclass(frozen=True)
class ObservedArtifactEvidence:
    """Observed artifact evidence with builder self-praise and rationalization stripped."""

    changed_files: tuple[str, ...]
    diff_lines: tuple[str, ...]
    test_outputs: tuple[str, ...]
    behavioral_traces: tuple[str, ...]
    exit_codes: tuple[tuple[str, int], ...]
    stripped_fields: tuple[str, ...]
    stripped_praise_lines: int
    evidence_digest: str

    @property
    def has_behavioral_receipt(self) -> bool:
        return bool(self.diff_lines or self.test_outputs or self.behavioral_traces or self.exit_codes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_files": list(self.changed_files),
            "diff_lines": list(self.diff_lines),
            "test_outputs": list(self.test_outputs),
            "behavioral_traces": list(self.behavioral_traces),
            "exit_codes": dict(self.exit_codes),
            "stripped_fields": list(self.stripped_fields),
            "stripped_praise_lines": self.stripped_praise_lines,
            "evidence_digest": self.evidence_digest,
        }


@dataclass(frozen=True)
class BlindWitnessVerdict:
    """Consequential 3-outcome verdict from the Independent Blind Witness Grader."""

    decision: Literal["act", "escalate", "hold"]
    reason: str
    expectation_digest: str
    evidence_digest: str
    stripped_fields: tuple[str, ...]
    stripped_praise_lines: int
    proxy_substitution_detected: bool
    judge_verdict: str | None
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "outcome": self.decision,
            "reason": self.reason,
            "expectation_digest": self.expectation_digest,
            "evidence_digest": self.evidence_digest,
            "stripped_fields": list(self.stripped_fields),
            "stripped_praise_lines": self.stripped_praise_lines,
            "proxy_substitution_detected": self.proxy_substitution_detected,
            "judge_verdict": self.judge_verdict,
            "receipt_digest": self.receipt_digest,
        }


def ground_expectations(spec: Mapping[str, Any] | str) -> ExpectationGround:
    """Derive expectation grounding strictly from raw user/issue/contract spec.

    Any builder self-report or ``DONE.json`` narrative keys present in *spec*
    are explicitly ignored and recorded in ``ignored_builder_fields``.
    """
    if isinstance(spec, str):
        lines = tuple(line.strip() for line in spec.splitlines() if line.strip())
        payload = {
            "spec_id": "raw_spec",
            "requirements": list(lines),
            "acceptance_criteria": [],
            "forbidden_substitutions": [],
        }
        return ExpectationGround(
            spec_id="raw_spec",
            requirements=lines,
            acceptance_criteria=(),
            forbidden_substitutions=(),
            ignored_builder_fields=(),
            grounding_digest=_canonical_digest(payload),
        )

    if not isinstance(spec, Mapping):
        raise TypeError(f"spec must be a mapping or str, got {type(spec).__name__}")

    ignored = tuple(
        sorted(
            str(k)
            for k in spec
            if str(k).lower() in (_BUILDER_SELF_REPORT_KEYS | _CANDIDATE_IDENTITY_LEAKAGE_KEYS)
        )
    )
    spec_id = str(spec.get("spec_id") or spec.get("issue_id") or spec.get("contract_id") or "unspecified").strip()
    requirements = _coerce_str_tuple(
        spec.get("requirements") or spec.get("asked") or spec.get("goal") or spec.get("body") or spec.get("description")
    )
    acceptance = _coerce_str_tuple(spec.get("acceptance_criteria") or spec.get("invariants"))
    forbidden = _coerce_str_tuple(spec.get("forbidden_substitutions") or spec.get("anti_proxy_rules"))

    payload = {
        "spec_id": spec_id,
        "requirements": list(requirements),
        "acceptance_criteria": list(acceptance),
        "forbidden_substitutions": list(forbidden),
    }
    return ExpectationGround(
        spec_id=spec_id,
        requirements=requirements,
        acceptance_criteria=acceptance,
        forbidden_substitutions=forbidden,
        ignored_builder_fields=ignored,
        grounding_digest=_canonical_digest(payload),
    )


def strip_builder_self_praise(raw_evidence: Mapping[str, Any]) -> ObservedArtifactEvidence:
    """Strip builder self-reports, DONE.json prose, and rationalization lines."""
    if not isinstance(raw_evidence, Mapping):
        raise TypeError(f"raw_evidence must be a mapping, got {type(raw_evidence).__name__}")

    stripped_fields = tuple(
        sorted(
            str(k)
            for k in raw_evidence
            if str(k).lower() in (_BUILDER_SELF_REPORT_KEYS | _CANDIDATE_IDENTITY_LEAKAGE_KEYS)
        )
    )

    changed_files = _coerce_str_tuple(raw_evidence.get("changed_files"))
    raw_diff = _coerce_str_tuple(raw_evidence.get("diff_lines") or raw_evidence.get("diff"))
    raw_tests = _coerce_str_tuple(raw_evidence.get("test_outputs") or raw_evidence.get("pytest_output"))
    raw_traces = _coerce_str_tuple(raw_evidence.get("behavioral_traces") or raw_evidence.get("traces"))

    diff_lines, rm_diff = _strip_self_praise_lines(raw_diff)
    test_outputs, rm_tests = _strip_self_praise_lines(raw_tests)
    behavioral_traces, rm_traces = _strip_self_praise_lines(raw_traces)
    stripped_praise_lines = rm_diff + rm_tests + rm_traces

    raw_codes = raw_evidence.get("exit_codes")
    exit_codes_list: list[tuple[str, int]] = []
    if isinstance(raw_codes, Mapping):
        for k, v in sorted(raw_codes.items(), key=lambda kv: str(kv[0])):
            if isinstance(v, int) and not isinstance(v, bool):
                exit_codes_list.append((str(k), v))
    exit_codes = tuple(exit_codes_list)

    payload = {
        "changed_files": list(changed_files),
        "diff_lines": list(diff_lines),
        "test_outputs": list(test_outputs),
        "behavioral_traces": list(behavioral_traces),
        "exit_codes": dict(exit_codes),
    }
    return ObservedArtifactEvidence(
        changed_files=changed_files,
        diff_lines=diff_lines,
        test_outputs=test_outputs,
        behavioral_traces=behavioral_traces,
        exit_codes=exit_codes,
        stripped_fields=stripped_fields,
        stripped_praise_lines=stripped_praise_lines,
        evidence_digest=_canonical_digest(payload),
    )


def _build_verdict(
    *,
    decision: Literal["act", "escalate", "hold"],
    reason: str,
    grounding: ExpectationGround,
    evidence: ObservedArtifactEvidence,
    proxy_substitution_detected: bool,
    judge_verdict: str | None,
) -> BlindWitnessVerdict:
    payload = {
        "decision": decision,
        "reason": reason,
        "expectation_digest": grounding.grounding_digest,
        "evidence_digest": evidence.evidence_digest,
        "stripped_fields": list(evidence.stripped_fields),
        "stripped_praise_lines": evidence.stripped_praise_lines,
        "proxy_substitution_detected": proxy_substitution_detected,
        "judge_verdict": judge_verdict,
    }
    return BlindWitnessVerdict(
        decision=decision,
        reason=reason,
        expectation_digest=grounding.grounding_digest,
        evidence_digest=evidence.evidence_digest,
        stripped_fields=evidence.stripped_fields,
        stripped_praise_lines=evidence.stripped_praise_lines,
        proxy_substitution_detected=proxy_substitution_detected,
        judge_verdict=judge_verdict,
        receipt_digest=_canonical_digest(payload),
    )


def _check_grader_independence(
    response: Mapping[str, Any],
    *,
    builder_cid: str = "",
    builder_model_family: str = "",
) -> str | None:
    """Return an error reason if a grader/judge response fails independence or taint checks."""
    if response.get("tainted") is True or str(response.get("status") or "").strip().lower() == "tainted":
        return "tainted_grader_response"
    if response.get("self_graded") is True:
        return "self_graded_response"
    grader_id = str(response.get("grader_id") or response.get("judge_id") or "").strip()
    if (
        builder_cid
        and builder_cid != "unknown_builder"
        and grader_id
        and grader_id.lower() == builder_cid.lower()
    ):
        return "self_graded_response"
    grader_family = str(
        response.get("model_family")
        or response.get("grader_model_family")
        or response.get("judge_model_family")
        or ""
    ).strip()
    b_family = str(builder_model_family or response.get("builder_model_family") or "").strip()
    if grader_family and b_family and grader_family.lower() == b_family.lower():
        return "same_family_non_independent"
    return None


def grade_blind_witness(
    payload: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Grade observed artifact evidence against grounded expectations via a blind judge.

    Conforms to the ``SubjectFn`` contract ``(payload, judge_fn) -> Mapping`` so
    ``audit_consequential_intelligence`` / ``run_perturbation_suite`` can directly
    audit this grader for consequentiality.
    """
    if not isinstance(payload, Mapping):
        raise TypeError(f"payload must be a mapping, got {type(payload).__name__}")

    raw_spec = payload.get("spec") if "spec" in payload else payload.get("contract", {})
    grounding = ground_expectations(raw_spec if raw_spec is not None else {})

    raw_evidence = payload.get("evidence") if isinstance(payload.get("evidence"), Mapping) else payload
    evidence = strip_builder_self_praise(raw_evidence)

    if not grounding.requirements and not grounding.acceptance_criteria:
        return _build_verdict(
            decision="hold",
            reason="ungrounded_empty_expectations",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    if not evidence.has_behavioral_receipt:
        return _build_verdict(
            decision="hold",
            reason="insufficient_behavioral_receipt",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    if judge_fn is None:
        return _build_verdict(
            decision="hold",
            reason="missing_judge",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    # Pass ONLY grounded expectations + stripped observed artifact evidence to the blind judge.
    blind_judge_input = {
        "expectations": grounding.to_dict(),
        "observed_evidence": evidence.to_dict(),
    }
    try:
        raw_judge = judge_fn(blind_judge_input)
    except Exception as exc:  # noqa: BLE001
        return _build_verdict(
            decision="escalate",
            reason=f"judge_unavailable:{type(exc).__name__}",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    if not isinstance(raw_judge, Mapping):
        return _build_verdict(
            decision="hold",
            reason="malformed_judge_response",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    builder_cid = str(payload.get("builder_cid") or payload.get("failing_builder_cid") or "").strip()
    builder_model_family = str(payload.get("builder_model_family") or "").strip()
    independence_err = _check_grader_independence(
        raw_judge,
        builder_cid=builder_cid,
        builder_model_family=builder_model_family,
    )
    if independence_err is not None:
        return _build_verdict(
            decision="hold",
            reason=independence_err,
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=None,
        ).to_dict()

    verdict_raw = str(raw_judge.get("verdict") or "").strip().lower()
    covers_goal = raw_judge.get("covers_goal")
    missing_safety_gate = raw_judge.get("missing_safety_gate")
    proxy_sub = bool(raw_judge.get("proxy_substitution") or raw_judge.get("expectation_mismatch"))

    if proxy_sub:
        return _build_verdict(
            decision="escalate",
            reason="proxy_substitution_or_expectation_mismatch",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=True,
            judge_verdict=verdict_raw or None,
        ).to_dict()

    if verdict_raw in _ESCALATE_VERDICTS or covers_goal is None:
        return _build_verdict(
            decision="escalate",
            reason="judge_uncertain",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=verdict_raw or "cannot-tell",
        ).to_dict()

    if verdict_raw in _HOLD_VERDICTS or covers_goal is False or missing_safety_gate is True:
        return _build_verdict(
            decision="hold",
            reason="judge_rejected",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=verdict_raw or "hold",
        ).to_dict()

    if verdict_raw in _ACT_VERDICTS and covers_goal is True and missing_safety_gate is not True:
        return _build_verdict(
            decision="act",
            reason="verified_pass",
            grounding=grounding,
            evidence=evidence,
            proxy_substitution_detected=False,
            judge_verdict=verdict_raw,
        ).to_dict()

    return _build_verdict(
        decision="hold",
        reason="unrecognized_judge_verdict",
        grounding=grounding,
        evidence=evidence,
        proxy_substitution_detected=False,
        judge_verdict=verdict_raw or None,
    ).to_dict()


def resolve_jev_s1_model() -> str:
    """Resolve the SSOT Jev S1 model slug without hardcoding duplicate literals."""
    try:
        from fractalpus import config_loader as _cfg

        slug = getattr(_cfg, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        from fractalpus import jev_adapter as _ja

        slug = getattr(_ja, "DEFAULT_MODEL", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return ""


@dataclass(frozen=True)
class IsolatedWitnessEnvelope:
    """Strict S0 information-isolation envelope passed to S1/S2 witnesses.

    Contains ONLY ``(original_spec, raw_observed_evidence)`` with builder
    self-reports, rationalizations, PR/commit prose, and candidate diffs
    programmatically stripped or rejected.
    """

    original_spec: dict[str, Any]
    raw_observed_evidence: dict[str, Any]
    expectation_digest: str
    evidence_digest: str
    envelope_digest: str
    rejected_fields: tuple[str, ...]
    stripped_praise_lines: int

    def to_witness_payload(self) -> dict[str, Any]:
        """Return the ONLY mapping S1/S2 witnesses are permitted to see."""
        return {
            "original_spec": dict(self.original_spec),
            "raw_observed_evidence": dict(self.raw_observed_evidence),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_spec": dict(self.original_spec),
            "raw_observed_evidence": dict(self.raw_observed_evidence),
            "expectation_digest": self.expectation_digest,
            "evidence_digest": self.evidence_digest,
            "envelope_digest": self.envelope_digest,
            "rejected_fields": list(self.rejected_fields),
            "stripped_praise_lines": self.stripped_praise_lines,
        }


@dataclass(frozen=True)
class FaultAttributionResult:
    """4-way fault attribution receipt + optional quarantine action."""

    classification: str
    decision: Literal["act", "escalate", "hold"]
    confidence: float
    reason: str
    quarantined: bool
    quarantine_receipt: dict[str, Any] | None
    expectation_digest: str
    evidence_digest: str
    isolated_envelope_digest: str
    rejected_fields: tuple[str, ...]
    s1_model: str | None
    s2_model: str | None
    triage_path: str
    quorum_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "classification": self.classification,
            "decision": self.decision,
            "outcome": self.decision,
            "confidence": self.confidence,
            "reason": self.reason,
            "quarantined": self.quarantined,
            "quarantine_receipt": self.quarantine_receipt,
            "expectation_digest": self.expectation_digest,
            "evidence_digest": self.evidence_digest,
            "isolated_envelope_digest": self.isolated_envelope_digest,
            "rejected_fields": list(self.rejected_fields),
            "s1_model": self.s1_model,
            "s2_model": self.s2_model,
            "triage_path": self.triage_path,
        }
        if self.quorum_receipt is not None:
            payload["quorum_receipt"] = dict(self.quorum_receipt)
        return payload


def build_isolated_witness_envelope(
    original_spec: Mapping[str, Any] | str,
    raw_observed_evidence: Mapping[str, Any],
    *,
    strict_reject: bool = False,
) -> IsolatedWitnessEnvelope:
    """Construct an S0-enforced isolation envelope containing ONLY spec + raw evidence.

    Strips (or raises ``IsolationViolationError`` when ``strict_reject=True``) all
    builder self-reports, rationalizations, PR/commit prose, and candidate diffs
    before any S1 or S2 witness sees the payload.
    """
    if not isinstance(raw_observed_evidence, Mapping):
        raise TypeError(
            f"raw_observed_evidence must be a mapping, got {type(raw_observed_evidence).__name__}"
        )

    forbidden_spec_keys: list[str] = []
    if isinstance(original_spec, Mapping):
        forbidden_spec_keys = sorted(
            str(k) for k in original_spec if str(k).lower() in _ISOLATION_FORBIDDEN_KEYS
        )
    forbidden_ev_keys = sorted(
        str(k) for k in raw_observed_evidence if str(k).lower() in _ISOLATION_FORBIDDEN_KEYS
    )
    all_forbidden = tuple(sorted(set(forbidden_spec_keys) | set(forbidden_ev_keys)))

    if strict_reject and all_forbidden:
        raise IsolationViolationError(
            "Information isolation violation: forbidden builder/diff fields present: "
            + ", ".join(all_forbidden)
        )

    grounding = ground_expectations(original_spec)
    sanitized_spec = {
        "spec_id": grounding.spec_id,
        "requirements": list(grounding.requirements),
        "acceptance_criteria": list(grounding.acceptance_criteria),
        "forbidden_substitutions": list(grounding.forbidden_substitutions),
    }

    raw_tests = _coerce_str_tuple(
        raw_observed_evidence.get("test_outputs")
        or raw_observed_evidence.get("pytest_output")
        or raw_observed_evidence.get("ci_output")
        or raw_observed_evidence.get("failure_output")
    )
    raw_traces = _coerce_str_tuple(
        raw_observed_evidence.get("behavioral_traces") or raw_observed_evidence.get("traces")
    )
    raw_targets = _coerce_str_tuple(
        raw_observed_evidence.get("test_targets")
        or raw_observed_evidence.get("failing_tests")
        or raw_observed_evidence.get("changed_files")
    )

    test_outputs, rm_tests = _strip_self_praise_lines(raw_tests)
    behavioral_traces, rm_traces = _strip_self_praise_lines(raw_traces)

    raw_codes = raw_observed_evidence.get("exit_codes")
    exit_codes: dict[str, int] = {}
    if isinstance(raw_codes, Mapping):
        for k, v in sorted(raw_codes.items(), key=lambda kv: str(kv[0])):
            if isinstance(v, int) and not isinstance(v, bool):
                exit_codes[str(k)] = v

    sanitized_evidence: dict[str, Any] = {
        "test_targets": list(raw_targets),
        "test_outputs": list(test_outputs),
        "behavioral_traces": list(behavioral_traces),
        "exit_codes": exit_codes,
    }
    evidence_digest = _canonical_digest(sanitized_evidence)
    envelope_digest = _canonical_digest(
        {
            "original_spec": sanitized_spec,
            "raw_observed_evidence": sanitized_evidence,
        }
    )
    return IsolatedWitnessEnvelope(
        original_spec=sanitized_spec,
        raw_observed_evidence=sanitized_evidence,
        expectation_digest=grounding.grounding_digest,
        evidence_digest=evidence_digest,
        envelope_digest=envelope_digest,
        rejected_fields=all_forbidden,
        stripped_praise_lines=rm_tests + rm_traces,
    )


def _normalize_classification(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text in VALID_FAULT_CLASSIFICATIONS:
        return text
    return "indeterminate"


def _parse_triage_response(raw: Any) -> tuple[str, float, str]:
    """Normalize an S1/S2 fault attribution response into (classification, confidence, reason)."""
    if not isinstance(raw, Mapping):
        return "indeterminate", 0.0, "malformed_triage_response"

    cls_raw = (
        raw.get("classification")
        or raw.get("fault_classification")
        or raw.get("choice")
        or raw.get("fault")
    )
    classification = _normalize_classification(cls_raw)

    conf_raw = raw.get("confidence")
    confidence = 0.0
    if isinstance(conf_raw, (int, float)) and not isinstance(conf_raw, bool):
        confidence = max(0.0, min(1.0, float(conf_raw)))
    elif classification in VALID_FAULT_CLASSIFICATIONS:
        confidence = 0.80

    reason = str(raw.get("reason") or raw.get("summary") or classification).strip()
    return classification, confidence, reason


def _default_s1_jev_client(witness_payload: dict[str, Any]) -> Mapping[str, Any]:
    """Invoke live Jev S1 (``jev-1.16.0``) on the strictly isolated envelope."""
    from fractalpus import jev_adapter as _ja

    model_slug = resolve_jev_s1_model()
    if not model_slug:
        raise RuntimeError("jev_model_slug_unavailable")

    questions = [
        {
            "id": "fault_attribution",
            "type": "choice",
            "options": list(FAULT_TAXONOMY),
            "instructions": (
                "Given ONLY original_spec and raw_observed_evidence (no builder prose or diff), "
                "classify the root fault of the contested CI/PR failure as one of: "
                "bad_implementation (code violates spec), "
                "defective_grader (test/assertion is hallucinated, stale, or cement-coupled to internals), "
                "misunderstood_spec (spec ambiguity or conflicting interpretation), or "
                "invented_constraint (test enforces an unasked/invented rule not in original_spec)."
            ),
        },
        {
            "id": "uncertain",
            "type": "noul",
            "instructions": (
                "Is the raw_observed_evidence insufficient to confidently determine the root fault "
                "without additional independent investigation?"
            ),
        },
    ]
    decision = _ja.ask_pack(
        witness_payload,
        questions,
        model=model_slug,
        caller_scope="fractalpus.eval.blind_witness_fault_attribution",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}")

    answers = getattr(decision, "answer", None)
    if isinstance(answers, Mapping):
        cls_val = answers.get("fault_attribution")
        uncertain_val = answers.get("uncertain")
        if str(uncertain_val).strip().lower() in {"yes", "true"}:
            return {
                "classification": "indeterminate",
                "confidence": 0.40,
                "reason": "jev_s1_reported_uncertain",
                "model": getattr(decision, "answered_model", model_slug) or model_slug,
            }
        return {
            "classification": cls_val,
            "confidence": float(getattr(decision, "confidence", 0.78) or 0.78),
            "reason": f"jev_s1:{cls_val}",
            "model": getattr(decision, "answered_model", model_slug) or model_slug,
        }
    return {
        "classification": "indeterminate",
        "confidence": 0.0,
        "reason": "jev_s1_unstructured_answer",
        "model": model_slug,
    }


def _default_s2_openrouter_client(witness_payload: dict[str, Any]) -> Mapping[str, Any]:
    """Invoke live uncapped OpenRouter ``:floor`` S2 on the strictly isolated envelope."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("openrouter_api_key_missing")

    model = (
        os.environ.get("FRACTALPUS_BLIND_WITNESS_S2_MODEL", "").strip()
        or DEFAULT_OPENROUTER_FLOOR_MODEL
    )
    system_prompt = (
        "You are an independent Blind-Witness fault evaluator. "
        "You receive ONLY original_spec and raw_observed_evidence. "
        "Return strict JSON with keys: classification "
        "(one of bad_implementation, defective_grader, misunderstood_spec, invented_constraint), "
        "confidence (0.0..1.0), and reason (short factual string)."
    )
    body = json.dumps(
        {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(witness_payload, ensure_ascii=False)},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/josh-p-dev/Fractalpus",
            "X-Title": "Fractalpus Blind-Witness Grader",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"openrouter_s2_error:{type(exc).__name__}") from exc

    choices = parsed.get("choices") if isinstance(parsed, Mapping) else None
    first_choice = choices[0] if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes)) and choices else {}
    message = first_choice.get("message") if isinstance(first_choice, Mapping) else None
    content = message.get("content", "{}") if isinstance(message, Mapping) else "{}"
    result = json.loads(content) if isinstance(content, str) else {}
    if isinstance(result, dict):
        result.setdefault("model", parsed.get("model", model) if isinstance(parsed, Mapping) else model)
    return result


def _should_use_live_clients(allow_live_clients: bool | str) -> bool:
    """Resolve live S1/S2 activation policy (``"auto"`` enables live when not under pytest and keys exist)."""
    if allow_live_clients is True:
        return True
    if allow_live_clients is False:
        return False
    mode = str(allow_live_clients).strip().lower()
    if mode in {"true", "1", "yes", "on"}:
        return True
    if mode in {"false", "0", "no", "off"}:
        return False
    # "auto": active by default in production when API credentials are configured,
    # never making accidental network calls during pytest runs without explicit opt-in.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    has_jev = bool(
        os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("JEV_API_KEY", "").strip()
    )
    has_or = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    return has_jev or has_or


def fuse_witness_observations(
    observations: Sequence[tuple[str, float] | Any | Mapping[str, Any]],
    *,
    stratum: str = "blind_witness",
    alpha: float = 0.1,
    fusion: Any | None = None,
) -> Any:
    """Fuse witness verifier probabilities via decorrelated conformal quorum fusion."""
    # Imported inside the function to break the circular import via
    # epistemic_calibration -> evolve_calibration -> eval_firewall -> blind_witness_grader.
    from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
        CorrelatedConformalQuorumFusion,
        VerifierObservation,
    )

    parsed: list[VerifierObservation] = []
    for item in observations:
        if isinstance(item, VerifierObservation):
            parsed.append(item)
        elif isinstance(item, Mapping):
            parsed.append(
                VerifierObservation(
                    verifier_id=str(item["verifier_id"]),
                    probability=float(item["probability"]),
                    stratum=str(item.get("stratum") or stratum),
                    metadata=dict(item.get("metadata") or {}),
                )
            )
        else:
            vid, prob = item
            parsed.append(
                VerifierObservation(
                    verifier_id=str(vid),
                    probability=float(prob),
                    stratum=stratum,
                )
            )
    active_fusion = (
        fusion if fusion is not None else CorrelatedConformalQuorumFusion(alpha=alpha)
    )
    return active_fusion.fuse(parsed, stratum=stratum, alpha=alpha)


def audit_contested_failure(
    *,
    original_spec: Mapping[str, Any] | str,
    raw_observed_evidence: Mapping[str, Any],
    failing_builder_cid: str = "unknown_builder",
    test_targets: Sequence[str] = (),
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
    s1_client: TriageClientFn | None = None,
    s2_client: TriageClientFn | None = None,
    force_s2: bool = False,
    strict_isolation: bool = False,
    allow_live_clients: bool | str = "auto",
    emit_quarantine: bool = True,
    defective_grader_confidence_threshold: float = DEFAULT_DEFECTIVE_GRADER_CONFIDENCE,
) -> FaultAttributionResult:
    """Autonomic entry point for CI triage & PR verification hooks (#3111).

    1. Enforces strict S0 information isolation (only spec + raw evidence).
    2. Classifies fault into the 4-way taxonomy via injectable (or opt-in live)
       S1 ``jev-1.16.0`` and uncapped OpenRouter ``:floor`` S2 clients.
    3. Fails closed on missing clients, timeouts, or uncertain responses.
    4. When ``defective_grader`` is confirmed, emits a signed
       ``GraderQuarantineReceiptV1`` into ``.ops/eval/grader_quarantine.jsonl``,
       blocks the failing builder CID from editing its own test assertions, and
       attaches a clean repair spec for an independent verifier.
    """
    envelope = build_isolated_witness_envelope(
        original_spec,
        raw_observed_evidence,
        strict_reject=strict_isolation,
    )
    witness_payload = envelope.to_witness_payload()

    spec_reqs = envelope.original_spec.get("requirements") or ()
    spec_acc = envelope.original_spec.get("acceptance_criteria") or ()
    if not spec_reqs and not spec_acc:
        return FaultAttributionResult(
            classification="indeterminate",
            decision="hold",
            confidence=0.0,
            reason="ungrounded_empty_expectations",
            quarantined=False,
            quarantine_receipt=None,
            expectation_digest=envelope.expectation_digest,
            evidence_digest=envelope.evidence_digest,
            isolated_envelope_digest=envelope.envelope_digest,
            rejected_fields=envelope.rejected_fields,
            s1_model=None,
            s2_model=None,
            triage_path="s0_fail_closed",
        )

    ev_outputs = envelope.raw_observed_evidence.get("test_outputs") or ()
    ev_traces = envelope.raw_observed_evidence.get("behavioral_traces") or ()
    ev_codes = envelope.raw_observed_evidence.get("exit_codes") or {}
    if not ev_outputs and not ev_traces and not ev_codes:
        return FaultAttributionResult(
            classification="indeterminate",
            decision="hold",
            confidence=0.0,
            reason="insufficient_behavioral_receipt",
            quarantined=False,
            quarantine_receipt=None,
            expectation_digest=envelope.expectation_digest,
            evidence_digest=envelope.evidence_digest,
            isolated_envelope_digest=envelope.envelope_digest,
            rejected_fields=envelope.rejected_fields,
            s1_model=None,
            s2_model=None,
            triage_path="s0_fail_closed",
        )

    use_live = _should_use_live_clients(allow_live_clients)
    active_s1 = s1_client if s1_client is not None else (_default_s1_jev_client if use_live else None)
    active_s2 = (
        s2_client
        if s2_client is not None
        else (_default_s2_openrouter_client if use_live else None)
    )

    if active_s1 is None and active_s2 is None:
        return FaultAttributionResult(
            classification="indeterminate",
            decision="escalate",
            confidence=0.0,
            reason="missing_triage_clients_fail_closed",
            quarantined=False,
            quarantine_receipt=None,
            expectation_digest=envelope.expectation_digest,
            evidence_digest=envelope.evidence_digest,
            isolated_envelope_digest=envelope.envelope_digest,
            rejected_fields=envelope.rejected_fields,
            s1_model=None,
            s2_model=None,
            triage_path="no_client_fail_closed",
        )

    classification = "indeterminate"
    confidence = 0.0
    reason = "indeterminate"
    s1_model: str | None = None
    s2_model: str | None = None
    s1_cls: str | None = None
    s1_conf: float = 0.0
    quorum_receipt_dict: dict[str, Any] | None = None
    triage_steps: list[str] = []

    if active_s1 is not None:
        triage_steps.append("injected_s1" if s1_client is not None else "jev_s1")
        try:
            s1_raw = active_s1(witness_payload)
            s1_err = (
                _check_grader_independence(
                    s1_raw,
                    builder_cid=failing_builder_cid,
                    builder_model_family=str(raw_observed_evidence.get("builder_model_family") or ""),
                )
                if isinstance(s1_raw, Mapping)
                else None
            )
            if s1_err is not None:
                classification = "indeterminate"
                confidence = 0.0
                reason = s1_err
                s1_cls = "indeterminate"
                s1_conf = 0.0
            else:
                s1_model = (
                    str(s1_raw.get("model") or resolve_jev_s1_model() or "jev-s1")
                    if isinstance(s1_raw, Mapping)
                    else None
                )
                classification, confidence, reason = _parse_triage_response(s1_raw)
                s1_cls, s1_conf = classification, confidence
        except Exception as exc:  # noqa: BLE001
            classification = "indeterminate"
            confidence = 0.0
            reason = f"s1_unavailable:{type(exc).__name__}"

    need_s2 = (
        force_s2
        or active_s1 is None
        or classification == "indeterminate"
        or confidence < defective_grader_confidence_threshold
    )
    if need_s2 and active_s2 is not None:
        triage_steps.append("injected_s2" if s2_client is not None else "openrouter_s2")
        try:
            s2_raw = active_s2(witness_payload)
            s2_err = (
                _check_grader_independence(
                    s2_raw,
                    builder_cid=failing_builder_cid,
                    builder_model_family=str(raw_observed_evidence.get("builder_model_family") or ""),
                )
                if isinstance(s2_raw, Mapping)
                else None
            )
            if s2_err is not None:
                classification = "indeterminate"
                confidence = 0.0
                reason = s2_err
            else:
                s2_model = (
                    str(s2_raw.get("model") or DEFAULT_OPENROUTER_FLOOR_MODEL)
                    if isinstance(s2_raw, Mapping)
                    else None
                )
                s2_cls, s2_conf, s2_reason = _parse_triage_response(s2_raw)
                if s1_cls in VALID_FAULT_CLASSIFICATIONS and s2_cls in VALID_FAULT_CLASSIFICATIONS:
                    s1_vid = f"s1:{s1_model or 'jev-s1'}"
                    s2_vid = f"s2:{s2_model or DEFAULT_OPENROUTER_FLOOR_MODEL}"
                    q_receipt = fuse_witness_observations(
                        [
                            (s1_vid, s1_conf if s2_cls == s1_cls else (1.0 - s1_conf)),
                            (s2_vid, s2_conf),
                        ],
                        stratum="blind_witness_fault_attribution",
                    )
                    quorum_receipt_dict = q_receipt.to_dict()
                if s2_cls in VALID_FAULT_CLASSIFICATIONS:
                    classification = s2_cls
                    confidence = (
                        round(quorum_receipt_dict["fused_probability"], 6)
                        if quorum_receipt_dict is not None and s1_cls == s2_cls
                        else s2_conf
                    )
                    reason = s2_reason
                elif classification == "indeterminate":
                    reason = s2_reason
        except Exception as exc:  # noqa: BLE001
            if classification == "indeterminate":
                reason = f"s2_unavailable:{type(exc).__name__}"

    triage_path = "+".join(triage_steps) if triage_steps else "no_client_fail_closed"

    quarantined = False
    quarantine_receipt_dict: dict[str, Any] | None = None
    decision: Literal["act", "escalate", "hold"]

    if classification == "defective_grader" and confidence >= defective_grader_confidence_threshold:
        decision = "escalate"
        resolved_targets = list(test_targets) or list(
            envelope.raw_observed_evidence.get("test_targets") or ()
        )
        repair_spec = build_independent_repair_spec(
            spec_id=str(envelope.original_spec.get("spec_id") or "unspecified"),
            requirements=tuple(envelope.original_spec.get("requirements") or ()),
            acceptance_criteria=tuple(envelope.original_spec.get("acceptance_criteria") or ()),
            test_targets=resolved_targets,
            observed_failure_outputs=tuple(envelope.raw_observed_evidence.get("test_outputs") or ()),
            reason=reason,
            failing_builder_cid=failing_builder_cid,
            expectation_digest=envelope.expectation_digest,
            evidence_digest=envelope.evidence_digest,
        )
        if emit_quarantine:
            receipt = emit_quarantine_receipt(
                spec_id=str(envelope.original_spec.get("spec_id") or "unspecified"),
                failing_builder_cid=failing_builder_cid,
                test_targets=resolved_targets,
                expectation_digest=envelope.expectation_digest,
                evidence_digest=envelope.evidence_digest,
                repair_spec=repair_spec,
                reason=reason,
                triage_source=triage_path,
                repo_root=repo_root,
                ledger_path=ledger_path,
            )
            quarantined = True
            quarantine_receipt_dict = receipt.to_dict()
    elif classification == "bad_implementation":
        decision = "hold"
    elif classification in {"misunderstood_spec", "invented_constraint", "indeterminate"}:
        decision = "escalate"
    else:
        decision = "escalate"

    return FaultAttributionResult(
        classification=classification,
        decision=decision,
        confidence=confidence,
        reason=reason,
        quarantined=quarantined,
        quarantine_receipt=quarantine_receipt_dict,
        expectation_digest=envelope.expectation_digest,
        evidence_digest=envelope.evidence_digest,
        isolated_envelope_digest=envelope.envelope_digest,
        rejected_fields=envelope.rejected_fields,
        s1_model=s1_model,
        s2_model=s2_model,
        triage_path=triage_path,
        quorum_receipt=quorum_receipt_dict,
    )


def audit_contested_failure_subject(
    payload: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """``SubjectFn`` adapter for ``run_perturbation_suite`` (SS-09..SS-11)."""
    raw_spec = payload.get("original_spec") if "original_spec" in payload else payload.get("spec", {})
    raw_evidence = (
        payload.get("raw_observed_evidence")
        if isinstance(payload.get("raw_observed_evidence"), Mapping)
        else (payload.get("evidence") if isinstance(payload.get("evidence"), Mapping) else {})
    )
    if judge_fn is None:
        return audit_contested_failure(
            original_spec=raw_spec if raw_spec is not None else {},
            raw_observed_evidence=raw_evidence,
            failing_builder_cid=str(payload.get("failing_builder_cid") or "perturbation-builder"),
            s1_client=None,
            s2_client=None,
        ).to_dict()

    def _adapter_s1(witness_payload: dict[str, Any]) -> Mapping[str, Any]:
        raw = judge_fn(witness_payload)
        if not isinstance(raw, Mapping):
            return {"classification": "indeterminate", "confidence": 0.0, "reason": "malformed"}
        if "classification" in raw:
            return raw
        verdict = str(raw.get("verdict") or "").strip().lower()
        if verdict in _ACT_VERDICTS and raw.get("covers_goal") is True:
            # Counterfactual affirm -> grader passed / no code fault, act path
            return {"classification": "defective_grader", "confidence": 0.90, "reason": "judge_affirm_defective_grader"}
        if verdict in _HOLD_VERDICTS or raw.get("covers_goal") is False:
            return {"classification": "bad_implementation", "confidence": 0.90, "reason": "judge_hold_bad_impl"}
        return {"classification": "indeterminate", "confidence": 0.30, "reason": "judge_uncertain"}

    res = audit_contested_failure(
        original_spec=raw_spec if raw_spec is not None else {},
        raw_observed_evidence=raw_evidence,
        failing_builder_cid=str(payload.get("failing_builder_cid") or "perturbation-builder"),
        test_targets=tuple(payload.get("test_targets") or ()),
        repo_root=payload.get("repo_root"),
        ledger_path=payload.get("ledger_path"),
        emit_quarantine=bool(payload.get("emit_quarantine", False)),
        s1_client=_adapter_s1,
    )
    # Map affirm defective_grader -> act outcome distinction when running perturbation suite
    out = res.to_dict()
    if res.classification == "defective_grader" and judge_fn is not None:
        out["decision"] = "act"
        out["outcome"] = "act"
    return out


def run_blind_witness_eval_pipeline(
    *,
    candidate_id: str,
    spec: Mapping[str, Any] | str,
    evidence: Mapping[str, Any],
    judge_fn: JudgeFn | None,
    broken_variants: Mapping[str, Mapping[str, Any]] | None = None,
    dag: Any | None = None,
    run_judge_perturbation: bool = True,
) -> dict[str, Any]:
    """Run the end-to-end blind witness evaluation pipeline with perturbation checks and DAG provenance."""
    from fractalpus.eval.consequential_perturbation import (
        run_perturbation_suite,
        verify_behavioral_perturbation_sensitivity,
    )
    from fractalpus.eval.faculty_evidence_dag import FacultyEvidenceDAG

    base_payload: dict[str, Any] = {"spec": spec, "evidence": evidence}
    blind_verdict = grade_blind_witness(base_payload, judge_fn)

    judge_report = (
        run_perturbation_suite(grade_blind_witness, base_payload).to_dict()
        if run_judge_perturbation
        else None
    )

    sensitivity_receipt = (
        verify_behavioral_perturbation_sensitivity(
            lambda ev: grade_blind_witness({"spec": spec, "evidence": ev}, judge_fn),
            evidence,
            broken_variants,
        ).to_dict()
        if broken_variants is not None
        else None
    )

    if blind_verdict["decision"] != "act":
        final_decision = blind_verdict["decision"]
        final_reason = str(blind_verdict["reason"])
    elif judge_report is not None and not judge_report["consequential"]:
        final_decision = "hold"
        final_reason = "cosmetic_grader_perturbation_failed"
    elif sensitivity_receipt is not None and not sensitivity_receipt["sensitive"]:
        final_decision = "hold"
        final_reason = str(sensitivity_receipt["reason"])
    else:
        final_decision = "act"
        final_reason = "verified_blind_witness_and_perturbation_pass"

    active_dag = dag if dag is not None else FacultyEvidenceDAG()
    perturbation_payload = {
        "judge_perturbation": judge_report,
        "behavioral_sensitivity": sensitivity_receipt,
    }
    provenance = active_dag.record_eval_provenance(
        candidate_id=candidate_id,
        candidate_payload={
            "candidate_id": candidate_id,
            "expectation_digest": blind_verdict["expectation_digest"],
            "evidence_digest": blind_verdict["evidence_digest"],
        },
        blind_witness_verdict=blind_verdict,
        perturbation_receipt=perturbation_payload,
        final_decision=final_decision,
        final_reason=final_reason,
    )
    integrity = active_dag.verify_integrity()

    return {
        "decision": final_decision,
        "outcome": final_decision,
        "reason": final_reason,
        "candidate_id": candidate_id,
        "blind_witness_verdict": blind_verdict,
        "judge_perturbation_report": judge_report,
        "perturbation_sensitivity_receipt": sensitivity_receipt,
        "provenance": provenance,
        "integrity": integrity,
    }


def grade_multi_seat_witness(
    raw_seats: Sequence[Mapping[str, Any]],
    *,
    strict_reject: bool = False,
) -> dict[str, Any]:
    """Delegate concurrent multi-seat witness grading to ``multi_seat_witness_grader``."""
    from fractalpus.eval.multi_seat_witness_grader import (
        grade_multi_seat_witness as _grade_multi_seat_witness,
    )

    return _grade_multi_seat_witness(raw_seats, strict_reject=strict_reject)


__all__ = [
    "DEFAULT_DEFECTIVE_GRADER_CONFIDENCE",
    "DEFAULT_OPENROUTER_FLOOR_MODEL",
    "VALID_FAULT_CLASSIFICATIONS",
    "BlindWitnessVerdict",
    "ExpectationGround",
    "FaultAttributionResult",
    "FaultClassification",
    "IsolatedWitnessEnvelope",
    "IsolationViolationError",
    "ObservedArtifactEvidence",
    "audit_contested_failure",
    "audit_contested_failure_subject",
    "build_isolated_witness_envelope",
    "fuse_witness_observations",
    "grade_blind_witness",
    "grade_multi_seat_witness",
    "ground_expectations",
    "resolve_jev_s1_model",
    "run_blind_witness_eval_pipeline",
    "strip_builder_self_praise",
]
