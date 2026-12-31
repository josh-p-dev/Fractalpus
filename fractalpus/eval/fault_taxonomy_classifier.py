"""4-Way Contested-Failure Fault Taxonomy Classifier (#3225).
# wiring-exempt: reason=Strictly owned 3-file PR (#3225); autopilot CI-triage caller integration lands in the follow-up wiring PR expiry=2027-02-28

Pure Python 3.10+ standard library only.

Classifies contested verification failures strictly into the 4-way fault taxonomy:
- ``bad_implementation``
- ``defective_grader``
- ``misunderstood_spec``
- ``invented_constraint``

Isolation contract (reusing ``fractalpus.eval.blind_witness_grader``):
- Consumes ONLY isolated witness evidence: raw spec, failing assertion, and
  raw runtime trace.
- Builder self-reports, rationalizations, ``DONE.json`` prose, PR/commit text,
  and candidate diffs are rejected by default (``strict_isolation=True``) via
  ``IsolationViolationError`` (or stripped when ``strict_isolation=False``).

Evaluation pipeline:
1. Batched / cyclic-permuted S1 ``choice`` via hosted ``jev-1.16.0`` (or
   injectable ``s1_choice_fn``) over all 4 cyclic rotations of the taxonomy to
   detect position bias and enforce permutation invariance.
2. OpenRouter ``:floor`` S2 rationale grounding (or injectable
   ``s2_rationale_fn``) when S1 reports position bias, ties, low confidence,
   or ``force_s2=True``.
3. Clean deterministic offline fallback (explicitly flagged in the receipt)
   when live clients are unavailable and ``offline_fallback=True``.
4. Fail-closed validation: any label outside the 4-way taxonomy raises
   ``InvalidFaultLabelError``.
5. Signed ``FaultClassificationV1`` receipt with canonical SHA-256 digest.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.eval.blind_witness_grader import (
    DEFAULT_OPENROUTER_FLOOR_MODEL,
    VALID_FAULT_CLASSIFICATIONS,
    IsolatedWitnessEnvelope,
    IsolationViolationError,
    _coerce_str_tuple,
    _strip_self_praise_lines,
    build_isolated_witness_envelope,
    resolve_jev_s1_model,
)
from fractalpus.eval.grader_quarantine import FAULT_TAXONOMY

SCHEMA_VERSION_V1 = "FaultClassificationV1"
DEFAULT_CONFIDENCE_THRESHOLD = 0.70

FaultLabel = Literal[
    "bad_implementation",
    "defective_grader",
    "misunderstood_spec",
    "invented_constraint",
]

WitnessIsolationEnvelope = IsolatedWitnessEnvelope

S1ChoiceFn = Callable[[dict[str, Any], tuple[str, ...]], Mapping[str, Any]]
S2RationaleFn = Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]]


class InvalidFaultLabelError(ValueError):
    """Raised (fail-closed) when a classifier returns a label outside the 4-way taxonomy."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_fault_label(raw: Any) -> FaultLabel:
    """Strictly validate and normalize a label into the 4-way fault taxonomy.

    Raises ``InvalidFaultLabelError`` on any missing, empty, or unknown label.
    """
    if raw is None or isinstance(raw, bool):
        raise InvalidFaultLabelError(
            f"Invalid fault label {raw!r}; expected one of {list(FAULT_TAXONOMY)}"
        )
    normalized = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if normalized not in VALID_FAULT_CLASSIFICATIONS:
        raise InvalidFaultLabelError(
            f"Invalid fault label {raw!r}; expected one of {list(FAULT_TAXONOMY)}"
        )
    return normalized  # type: ignore[return-value]


def generate_cyclic_permutations(
    options: Sequence[str] = FAULT_TAXONOMY,
) -> tuple[tuple[str, ...], ...]:
    """Return all cyclic rotations of *options* (Latin-square position balance)."""
    items = tuple(str(opt) for opt in options)
    if not items:
        return ()
    n = len(items)
    return tuple(items[i:] + items[:i] for i in range(n))


@dataclass(frozen=True)
class PermutationVote:
    """Single S1 ``choice`` vote recorded under one cyclic option rotation."""

    rotation_index: int
    option_order: tuple[str, ...]
    label: str
    confidence: float
    model: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rotation_index": self.rotation_index,
            "option_order": list(self.option_order),
            "label": self.label,
            "confidence": round(self.confidence, 6),
            "model": self.model,
        }


@dataclass(frozen=True)
class FaultClassificationV1:
    """Signed ``FaultClassificationV1`` receipt for a contested verification failure."""

    schema_version: str
    timestamp_utc: str
    spec_id: str
    classification: str
    confidence: float
    rationale: str
    triage_path: str
    offline_fallback_used: bool
    permutation_invariant: bool
    position_bias_detected: bool
    agreement_ratio: float
    vote_counts: dict[str, int]
    permutation_votes: tuple[PermutationVote, ...]
    expectation_digest: str
    evidence_digest: str
    isolated_envelope_digest: str
    rejected_fields: tuple[str, ...]
    stripped_praise_lines: int
    s1_model: str | None
    s2_model: str | None
    s2_grounded: bool
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "spec_id": self.spec_id,
            "classification": self.classification,
            "confidence": round(self.confidence, 6),
            "rationale": self.rationale,
            "triage_path": self.triage_path,
            "offline_fallback_used": self.offline_fallback_used,
            "permutation_invariant": self.permutation_invariant,
            "position_bias_detected": self.position_bias_detected,
            "agreement_ratio": round(self.agreement_ratio, 6),
            "vote_counts": dict(self.vote_counts),
            "permutation_votes": [v.to_dict() for v in self.permutation_votes],
            "expectation_digest": self.expectation_digest,
            "evidence_digest": self.evidence_digest,
            "isolated_envelope_digest": self.isolated_envelope_digest,
            "rejected_fields": list(self.rejected_fields),
            "stripped_praise_lines": self.stripped_praise_lines,
            "s1_model": self.s1_model,
            "s2_model": self.s2_model,
            "s2_grounded": self.s2_grounded,
            "receipt_sha256": self.receipt_sha256,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, ensure_ascii=False)


def _compute_receipt_sha256(payload_without_sig: Mapping[str, Any]) -> str:
    return _sha256_hex(_canonical_json(payload_without_sig))


def verify_fault_classification_receipt(receipt: Mapping[str, Any]) -> bool:
    """Verify the canonical SHA-256 signature and taxonomy validity of a receipt."""
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("schema_version") != SCHEMA_VERSION_V1:
        return False
    recorded_sig = str(receipt.get("receipt_sha256") or "").strip()
    if not recorded_sig:
        return False
    for score_key in ("confidence", "agreement_ratio"):
        if score_key in receipt:
            score_val = receipt.get(score_key)
            if isinstance(score_val, bool) or not isinstance(score_val, (int, float)):
                return False
            if not math.isfinite(float(score_val)) or not (0.0 <= float(score_val) <= 1.0):
                return False
    try:
        validate_fault_label(receipt.get("classification"))
    except InvalidFaultLabelError:
        return False
    unsigned = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    return _compute_receipt_sha256(unsigned) == recorded_sig


def write_fault_classification_receipt(
    receipt: FaultClassificationV1,
    path: str | os.PathLike[str],
) -> Path:
    """Write a signed ``FaultClassificationV1`` receipt as canonical JSON."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(receipt.to_json(indent=2) + "\n", encoding="utf-8")
    return out


def _coerce_evidence_mapping(
    *,
    failing_assertion: str,
    raw_runtime_trace: str,
    raw_observed_evidence: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge assertion + runtime trace + optional evidence without mutating caller dict."""
    merged: dict[str, Any] = dict(raw_observed_evidence) if isinstance(raw_observed_evidence, Mapping) else {}
    existing_outputs = list(
        _coerce_str_tuple(
            merged.get("test_outputs")
            or merged.get("pytest_output")
            or merged.get("ci_output")
            or merged.get("failure_output")
        )
    )
    assertion_clean = str(failing_assertion or "").strip()
    if assertion_clean and assertion_clean not in existing_outputs:
        existing_outputs.insert(0, assertion_clean)
    if existing_outputs:
        merged["test_outputs"] = existing_outputs

    existing_traces = list(
        _coerce_str_tuple(merged.get("behavioral_traces") or merged.get("traces"))
    )
    trace_clean = str(raw_runtime_trace or "").strip()
    if trace_clean and trace_clean not in existing_traces:
        existing_traces.insert(0, trace_clean)
    if existing_traces:
        merged["behavioral_traces"] = existing_traces

    return merged


def _build_witness_payload(
    envelope: WitnessIsolationEnvelope,
    *,
    failing_assertion: str,
    raw_runtime_trace: str,
) -> dict[str, Any]:
    """Return the strictly isolated witness dict passed to S1/S2/offline classifiers."""
    assertion_lines, _ = _strip_self_praise_lines(_coerce_str_tuple(failing_assertion))
    trace_lines, _ = _strip_self_praise_lines(_coerce_str_tuple(raw_runtime_trace))
    return {
        "original_spec": dict(envelope.original_spec),
        "failing_assertion": "\n".join(assertion_lines),
        "raw_runtime_trace": "\n".join(trace_lines),
        "raw_observed_evidence": dict(envelope.raw_observed_evidence),
    }


def _default_s1_jev_choice(
    witness_payload: dict[str, Any],
    rotated_options: tuple[str, ...],
) -> Mapping[str, Any]:
    """Invoke hosted ``jev-1.16.0`` ``choice`` for one cyclic permutation."""
    from fractalpus import jev_adapter as _ja

    model_slug = resolve_jev_s1_model()
    if not model_slug:
        raise RuntimeError("jev_model_slug_unavailable")

    questions = [
        {
            "id": "fault_taxonomy",
            "type": "choice",
            "options": list(rotated_options),
            "instructions": (
                "Given ONLY original_spec, failing_assertion, and raw_runtime_trace "
                "(no builder prose or diffs), classify the contested failure strictly into one of: "
                "bad_implementation (code violates explicit spec), "
                "defective_grader (test/assertion itself is broken, stale, hallucinated, or cement-coupled), "
                "misunderstood_spec (spec is ambiguous, underspecified, or admits conflicting valid interpretations), "
                "invented_constraint (test enforces an unrequested rule/limit absent from original_spec)."
            ),
        }
    ]
    decision = _ja.ask_pack(
        witness_payload,
        questions,
        model=model_slug,
        caller_scope="fractalpus.eval.fault_taxonomy_classifier",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}")

    answers = getattr(decision, "answer", None)
    label_raw = answers.get("fault_taxonomy") if isinstance(answers, Mapping) else answers
    return {
        "label": label_raw,
        "confidence": float(getattr(decision, "confidence", 0.78) or 0.78),
        "model": getattr(decision, "answered_model", model_slug) or model_slug,
    }


def _default_s2_openrouter_rationale(
    witness_payload: dict[str, Any],
    s1_summary: dict[str, Any],
) -> Mapping[str, Any]:
    """Invoke OpenRouter ``:floor`` S2 for grounded fault rationale."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("openrouter_api_key_missing")

    model = (
        os.environ.get("FRACTALPUS_FAULT_TAXONOMY_S2_MODEL", "").strip()
        or DEFAULT_OPENROUTER_FLOOR_MODEL
    )
    system_prompt = (
        "You are an independent Blind-Witness fault taxonomy adjudicator. "
        "You receive ONLY original_spec, failing_assertion, raw_runtime_trace, and S1 vote summary. "
        "Return strict JSON with keys: "
        "classification (strictly one of bad_implementation, defective_grader, "
        "misunderstood_spec, invented_constraint), "
        "confidence (0.0..1.0), and "
        "rationale (concise factual grounding citing spec + assertion + trace)."
    )
    user_payload = {
        "witness": witness_payload,
        "s1_summary": s1_summary,
    }
    body = json.dumps(
        {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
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
            "X-Title": "Fractalpus Fault Taxonomy Classifier",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"openrouter_s2_error:{type(exc).__name__}") from exc

    content = (
        parsed.get("choices", [{}])[0].get("message", {}).get("content", "{}")
        if isinstance(parsed, Mapping)
        else "{}"
    )
    result = json.loads(content) if isinstance(content, str) else {}
    if not isinstance(result, dict):
        result = {}
    result.setdefault("model", parsed.get("model", model) if isinstance(parsed, Mapping) else model)
    return result


# ---------------------------------------------------------------------------
# Deterministic Offline Fallback (Pure Python S0 Heuristic)
# ---------------------------------------------------------------------------

_DEFECTIVE_GRADER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:cement[- ]coupled|hallucinated\s+(?:assertion|test|symbol|api)|"
            r"stale\s+(?:assertion|snapshot|fixture|test)|obsolete\s+assertion|"
            r"hardcoded\s+(?:line|count|length|__all__|version)|"
            r"assert\s+len\([^)]*\)\s*==\s*\d+|"
            r"__all__\s*==|"
            r"assert_called_once_with|"
            r"fixture\s+'[^']+'\s+not\s+found|"
            r"collection\s+error)\b",
            re.IGNORECASE,
        ),
        "cement/stale/hallucinated grader assertion",
    ),
    (
        re.compile(
            r"tests?[/\\][^\n:]*\.py:\d+.*(?:AttributeError|ImportError|NameError|SyntaxError|KeyError)",
            re.IGNORECASE | re.DOTALL,
        ),
        "exception raised inside test/grader code",
    ),
    (
        re.compile(
            r"(?:non[- ]?existent\s+(?:module|method|attribute|endpoint|fixture)|"
            r"grader\s+(?:bug|error|mismatch|expected\s+internal))",
            re.IGNORECASE,
        ),
        "grader references non-existent symbol or internal detail",
    ),
)

_INVENTED_CONSTRAINT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:not\s+(?:in|required\s+by|mentioned\s+in|requested\s+by)\s+(?:the\s+)?(?:original\s+)?spec|"
            r"unrequested\s+(?:constraint|requirement|rule|header|field|limit|format)|"
            r"invented\s+(?:constraint|requirement|rule|limit)|"
            r"undocumented\s+(?:requirement|constraint|rule|limit|header)|"
            r"absent\s+from\s+(?:the\s+)?spec|"
            r"extra\s+(?:unasked|unrequested|undocumented)\s+(?:requirement|constraint|field|check)|"
            r"no\s+spec\s+(?:basis|requirement)|"
            r"out\s+of\s+spec\s+scope)\b",
            re.IGNORECASE,
        ),
        "assertion enforces a constraint absent from spec",
    ),
)

_MISUNDERSTOOD_SPEC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:ambiguous\s+spec|spec\s+(?:is\s+)?(?:ambiguous|unclear|underspecified|vague|conflicting|contradictory)|"
            r"underspecified|multiple\s+valid\s+interpretations|"
            r"conflicting\s+(?:spec|interpretation|requirement)|"
            r"divergent\s+interpretation|"
            r"either\s+[^.;]+\s+or\s+[^.;]+|"
            r"tbd|to\s+be\s+determined|"
            r"open\s+to\s+interpretation|"
            r"does\s+not\s+specify\s+(?:whether|which|format|order|timezone|rounding|encoding))\b",
            re.IGNORECASE,
        ),
        "spec contains ambiguity or underspecified behavior",
    ),
)

_BAD_IMPL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:ZeroDivisionError|TypeError|ValueError|RuntimeError|IndexError|"
            r"KeyError|AttributeError|RecursionError|AssertionError|"
            r"HTTP\s*5\d\d|status\s+500|returned\s+None|expected\s+[^,]+,?\s+got)\b",
            re.IGNORECASE,
        ),
        "runtime failure or assertion mismatch in implementation",
    ),
)


def _extract_spec_text(spec: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in ("requirements", "acceptance_criteria", "forbidden_substitutions"):
        vals = spec.get(key)
        if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
            parts.extend(str(v) for v in vals)
        elif vals:
            parts.append(str(vals))
    return "\n".join(parts)


def _extract_backtick_tokens(text: str) -> set[str]:
    return {tok.strip().lower() for tok in re.findall(r"`([A-Za-z_][A-Za-z0-9_.\-/:]{2,})`", text)}


def classify_offline_deterministic(witness_payload: Mapping[str, Any]) -> tuple[FaultLabel, float, str]:
    """Classify strictly from isolated witness payload using deterministic S0 signals.

    Never reads builder rationalizations or diffs (already stripped by the envelope).
    """
    spec = witness_payload.get("original_spec") if isinstance(witness_payload.get("original_spec"), Mapping) else {}
    spec_text = _extract_spec_text(spec)
    assertion_text = str(witness_payload.get("failing_assertion") or "")
    trace_text = str(witness_payload.get("raw_runtime_trace") or "")
    raw_ev = (
        witness_payload.get("raw_observed_evidence")
        if isinstance(witness_payload.get("raw_observed_evidence"), Mapping)
        else {}
    )
    ev_outputs = "\n".join(str(x) for x in (raw_ev.get("test_outputs") or ()))
    ev_traces = "\n".join(str(x) for x in (raw_ev.get("behavioral_traces") or ()))

    failure_text = "\n".join(p for p in (assertion_text, trace_text, ev_outputs, ev_traces) if p).strip()
    combined_text = f"{spec_text}\n{failure_text}"

    # 1. Explicit spec ambiguity / underspecification
    for pat, reason in _MISUNDERSTOOD_SPEC_PATTERNS:
        if pat.search(combined_text):
            return "misunderstood_spec", 0.78, f"offline_heuristic:{reason}"

    # 2. Defective / hallucinated / cement-coupled grader
    for pat, reason in _DEFECTIVE_GRADER_PATTERNS:
        if pat.search(failure_text):
            return "defective_grader", 0.80, f"offline_heuristic:{reason}"

    # 3. Invented constraint (explicit markers OR unrequested strict identifier in assertion)
    for pat, reason in _INVENTED_CONSTRAINT_PATTERNS:
        if pat.search(failure_text):
            return "invented_constraint", 0.79, f"offline_heuristic:{reason}"

    if assertion_text and spec_text:
        spec_lower = spec_text.lower()
        assertion_tokens = _extract_backtick_tokens(assertion_text)
        # Check for assertion requiring an explicit header/flag/field/token absent from spec
        novel_requirement_tokens = sorted(
            tok
            for tok in assertion_tokens
            if tok not in spec_lower
            and (
                tok.startswith(("x-", "--")) or any(k in tok for k in ("header", "flag", "token", "limit", "max_", "min_", "forbidden"))
            )
        )
        if novel_requirement_tokens:
            sample = ", ".join(novel_requirement_tokens[:3])
            return (
                "invented_constraint",
                0.72,
                f"offline_heuristic:assertion_requires_unlisted_spec_tokens({sample})",
            )

    # 4. Concrete implementation violation / runtime error
    for pat, reason in _BAD_IMPL_PATTERNS:
        if pat.search(failure_text):
            return "bad_implementation", 0.75, f"offline_heuristic:{reason}"

    return (
        "bad_implementation",
        0.55,
        "offline_heuristic:default_spec_violation_fallback",
    )


def _should_use_live_clients(mode: str | bool) -> bool:
    if mode is True:
        return True
    if mode is False:
        return False
    norm = str(mode).strip().lower()
    if norm in {"live", "true", "1", "yes", "on"}:
        return True
    if norm in {"offline", "false", "0", "no", "off"}:
        return False
    # "auto": enable live when credentials exist and not running inside pytest
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    has_jev = bool(
        os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("JEV_API_KEY", "").strip()
    )
    has_or = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    return has_jev or has_or


def _extract_vote_confidence(raw: Mapping[str, Any]) -> float:
    val = raw.get("confidence")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"vote confidence must be finite, got {val!r}")
        return max(0.0, min(1.0, fval))
    return 0.75


def _build_receipt(
    *,
    spec_id: str,
    classification: FaultLabel,
    confidence: float,
    rationale: str,
    triage_path: str,
    offline_fallback_used: bool,
    permutation_invariant: bool,
    position_bias_detected: bool,
    agreement_ratio: float,
    vote_counts: dict[str, int],
    permutation_votes: tuple[PermutationVote, ...],
    envelope: WitnessIsolationEnvelope,
    s1_model: str | None,
    s2_model: str | None,
    s2_grounded: bool,
) -> FaultClassificationV1:
    ts_utc = _utcnow_iso()
    unsigned: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V1,
        "timestamp_utc": ts_utc,
        "spec_id": spec_id,
        "classification": classification,
        "confidence": round(confidence, 6),
        "rationale": rationale,
        "triage_path": triage_path,
        "offline_fallback_used": offline_fallback_used,
        "permutation_invariant": permutation_invariant,
        "position_bias_detected": position_bias_detected,
        "agreement_ratio": round(agreement_ratio, 6),
        "vote_counts": dict(sorted(vote_counts.items())),
        "permutation_votes": [v.to_dict() for v in permutation_votes],
        "expectation_digest": envelope.expectation_digest,
        "evidence_digest": envelope.evidence_digest,
        "isolated_envelope_digest": envelope.envelope_digest,
        "rejected_fields": list(envelope.rejected_fields),
        "stripped_praise_lines": envelope.stripped_praise_lines,
        "s1_model": s1_model,
        "s2_model": s2_model,
        "s2_grounded": s2_grounded,
    }
    sig = _compute_receipt_sha256(unsigned)
    return FaultClassificationV1(
        schema_version=SCHEMA_VERSION_V1,
        timestamp_utc=ts_utc,
        spec_id=spec_id,
        classification=classification,
        confidence=round(confidence, 6),
        rationale=rationale,
        triage_path=triage_path,
        offline_fallback_used=offline_fallback_used,
        permutation_invariant=permutation_invariant,
        position_bias_detected=position_bias_detected,
        agreement_ratio=round(agreement_ratio, 6),
        vote_counts=dict(sorted(vote_counts.items())),
        permutation_votes=permutation_votes,
        expectation_digest=envelope.expectation_digest,
        evidence_digest=envelope.evidence_digest,
        isolated_envelope_digest=envelope.envelope_digest,
        rejected_fields=envelope.rejected_fields,
        stripped_praise_lines=envelope.stripped_praise_lines,
        s1_model=s1_model,
        s2_model=s2_model,
        s2_grounded=s2_grounded,
        receipt_sha256=sig,
    )


def classify_contested_failure(
    *,
    original_spec: Mapping[str, Any] | str,
    failing_assertion: str = "",
    raw_runtime_trace: str = "",
    raw_observed_evidence: Mapping[str, Any] | None = None,
    s1_choice_fn: S1ChoiceFn | None = None,
    s2_rationale_fn: S2RationaleFn | None = None,
    mode: str | bool = "auto",
    strict_isolation: bool = True,
    offline_fallback: bool = True,
    force_s2: bool = False,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> FaultClassificationV1:
    """Classify a contested failure strictly into the 4-way fault taxonomy.

    Raises:
        IsolationViolationError: When ``strict_isolation=True`` and builder prose,
            rationalizations, PR/commit text, or candidate diffs leak into input.
        InvalidFaultLabelError: When an S1/S2 classifier returns a label outside
            the 4-way fault taxonomy (fail-closed).
        ValueError: When ``confidence_threshold`` or vote confidence is non-finite.
        RuntimeError: When no live clients are available and ``offline_fallback=False``.
    """
    if (
        isinstance(confidence_threshold, bool)
        or not isinstance(confidence_threshold, (int, float))
        or not math.isfinite(float(confidence_threshold))
        or not (0.0 <= float(confidence_threshold) <= 1.0)
    ):
        raise ValueError(
            f"confidence_threshold must be a finite number in [0.0, 1.0], got {confidence_threshold!r}"
        )
    evidence_map = _coerce_evidence_mapping(
        failing_assertion=failing_assertion,
        raw_runtime_trace=raw_runtime_trace,
        raw_observed_evidence=raw_observed_evidence,
    )
    envelope = build_isolated_witness_envelope(
        original_spec,
        evidence_map,
        strict_reject=strict_isolation,
    )
    witness_payload = _build_witness_payload(
        envelope,
        failing_assertion=failing_assertion,
        raw_runtime_trace=raw_runtime_trace,
    )
    spec_id = str(envelope.original_spec.get("spec_id") or "unspecified")

    use_live = _should_use_live_clients(mode)
    active_s1 = s1_choice_fn if s1_choice_fn is not None else (_default_s1_jev_choice if use_live else None)
    active_s2 = (
        s2_rationale_fn if s2_rationale_fn is not None else (_default_s2_openrouter_rationale if use_live else None)
    )

    votes: list[PermutationVote] = []
    triage_steps: list[str] = []
    s1_model: str | None = None
    s2_model: str | None = None
    s2_grounded = False
    offline_used = False

    s1_winner: FaultLabel | None = None
    s1_confidence = 0.0
    agreement_ratio = 0.0
    permutation_invariant = False
    position_bias_detected = False
    vote_counts: dict[str, int] = {}
    s1_errors: list[str] = []

    if active_s1 is not None:
        triage_steps.append("injected_s1_cyclic" if s1_choice_fn is not None else "jev_s1_cyclic")
        rotations = generate_cyclic_permutations(FAULT_TAXONOMY)
        for idx, rotated in enumerate(rotations):
            try:
                raw_vote = active_s1(witness_payload, rotated)
            except InvalidFaultLabelError:
                raise
            except Exception as exc:  # noqa: BLE001
                s1_errors.append(f"rot{idx}:{type(exc).__name__}")
                continue
            if not isinstance(raw_vote, Mapping):
                raise InvalidFaultLabelError(
                    f"S1 rotation {idx} returned non-mapping response: {type(raw_vote).__name__}"
                )
            label_raw = (
                raw_vote.get("label")
                if "label" in raw_vote
                else (raw_vote.get("classification") if "classification" in raw_vote else raw_vote.get("choice"))
            )
            label = validate_fault_label(label_raw)
            conf = _extract_vote_confidence(raw_vote)
            model_name = str(raw_vote.get("model") or resolve_jev_s1_model() or "jev-s1")
            s1_model = s1_model or model_name
            votes.append(
                PermutationVote(
                    rotation_index=idx,
                    option_order=rotated,
                    label=label,
                    confidence=conf,
                    model=model_name,
                )
            )

        if votes:
            counter = Counter(v.label for v in votes)
            vote_counts = dict(counter)
            ranked = counter.most_common()
            top_label, top_count = ranked[0]
            agreement_ratio = top_count / len(votes)
            permutation_invariant = top_count == len(votes)
            position_bias_detected = len(counter) > 1
            is_tie = len(ranked) > 1 and ranked[1][1] == top_count
            if not is_tie:
                s1_winner = validate_fault_label(top_label)
                winner_confs = [v.confidence for v in votes if v.label == s1_winner]
                s1_confidence = sum(winner_confs) / len(winner_confs)

    need_s2 = (
        force_s2
        or active_s1 is None
        or s1_winner is None
        or position_bias_detected
        or s1_confidence < confidence_threshold
    )

    final_label: FaultLabel | None = s1_winner
    final_confidence = s1_confidence
    final_rationale = (
        f"s1_cyclic_consensus({s1_winner}, agreement={agreement_ratio:.2f})"
        if s1_winner is not None
        else ""
    )

    if need_s2 and active_s2 is not None:
        triage_steps.append("injected_s2" if s2_rationale_fn is not None else "openrouter_s2")
        s1_summary = {
            "vote_counts": vote_counts,
            "agreement_ratio": agreement_ratio,
            "permutation_invariant": permutation_invariant,
            "position_bias_detected": position_bias_detected,
            "s1_winner": s1_winner,
            "s1_errors": s1_errors,
        }
        try:
            raw_s2 = active_s2(witness_payload, s1_summary)
        except InvalidFaultLabelError:
            raise
        except Exception as exc:  # noqa: BLE001
            raw_s2 = None
            s1_errors.append(f"s2:{type(exc).__name__}")
        if raw_s2 is not None:
            if not isinstance(raw_s2, Mapping):
                raise InvalidFaultLabelError(
                    f"S2 returned non-mapping response: {type(raw_s2).__name__}"
                )
            s2_label_raw = (
                raw_s2.get("classification")
                if "classification" in raw_s2
                else (raw_s2.get("label") if "label" in raw_s2 else raw_s2.get("choice"))
            )
            final_label = validate_fault_label(s2_label_raw)
            final_confidence = _extract_vote_confidence(raw_s2)
            final_rationale = str(
                raw_s2.get("rationale") or raw_s2.get("reason") or f"s2_grounded:{final_label}"
            ).strip()
            s2_model = str(raw_s2.get("model") or DEFAULT_OPENROUTER_FLOOR_MODEL)
            s2_grounded = True

    if final_label is None:
        if not offline_fallback:
            raise RuntimeError(
                "No valid fault classification produced and offline_fallback=False "
                f"(errors={s1_errors})"
            )
        final_label, final_confidence, final_rationale = classify_offline_deterministic(witness_payload)
        triage_steps.append("deterministic_offline")
        offline_used = True
        if not vote_counts:
            vote_counts = {final_label: 1}
            agreement_ratio = 1.0
            permutation_invariant = True
            position_bias_detected = False

    return _build_receipt(
        spec_id=spec_id,
        classification=final_label,
        confidence=final_confidence,
        rationale=final_rationale,
        triage_path="+".join(triage_steps) if triage_steps else "deterministic_offline",
        offline_fallback_used=offline_used,
        permutation_invariant=permutation_invariant,
        position_bias_detected=position_bias_detected,
        agreement_ratio=agreement_ratio,
        vote_counts=vote_counts,
        permutation_votes=tuple(votes),
        envelope=envelope,
        s1_model=s1_model,
        s2_model=s2_model,
        s2_grounded=s2_grounded,
    )


__all__ = [
    "DEFAULT_CONFIDENCE_THRESHOLD",
    "DEFAULT_OPENROUTER_FLOOR_MODEL",
    "FAULT_TAXONOMY",
    "SCHEMA_VERSION_V1",
    "VALID_FAULT_CLASSIFICATIONS",
    "FaultClassificationV1",
    "FaultLabel",
    "InvalidFaultLabelError",
    "IsolationViolationError",
    "PermutationVote",
    "S1ChoiceFn",
    "S2RationaleFn",
    "WitnessIsolationEnvelope",
    "classify_contested_failure",
    "classify_offline_deterministic",
    "generate_cyclic_permutations",
    "validate_fault_label",
    "verify_fault_classification_receipt",
    "write_fault_classification_receipt",
]
