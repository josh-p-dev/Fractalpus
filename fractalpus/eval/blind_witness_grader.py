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

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Literal

JudgeFn = Callable[[Any], dict[str, Any]]

_BUILDER_SELF_REPORT_KEYS: frozenset[str] = frozenset(
    {
        "done_json",
        "done_prose",
        "builder_report",
        "builder_claims",
        "builder_praise",
        "builder_summary",
        "self_report",
        "self_certified",
        "self_certification",
        "summary_prose",
        "agent_summary",
        "narrative",
        "rationale",
        "closeout_prose",
    }
)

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

    ignored = tuple(sorted(str(k) for k in spec.keys() if str(k).lower() in _BUILDER_SELF_REPORT_KEYS))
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
        sorted(str(k) for k in raw_evidence.keys() if str(k).lower() in _BUILDER_SELF_REPORT_KEYS)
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


def grade_blind_witness(
    payload: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Grade observed artifact evidence against grounded expectations via a blind judge.

    Conforms to the ``SubjectFn`` contract ``(payload, judge_fn) -> Mapping`` so
    ``audit_consequential_intelligence`` / ``run_perturbation_suite`` can directly
    audit this grader for consequentiality.
    """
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


__all__ = [
    "BlindWitnessVerdict",
    "ExpectationGround",
    "ObservedArtifactEvidence",
    "grade_blind_witness",
    "ground_expectations",
    "strip_builder_self_praise",
]
