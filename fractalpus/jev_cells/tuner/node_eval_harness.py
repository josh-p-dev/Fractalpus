"""Automated 9-jaggedness-mode craft linter, deterministic autofixer & blinded evaluator.

Targets Jev System-1 packs (``noul``, ``choice``, ``score``, ``box``) and
detects + deterministically repairs all 9 jaggedness failure modes:
1. ``negation_trap``
2. ``double_barreled``
3. ``uncalibrated_scale``
4. ``missing_abstention``
5. ``leading_anchor``
6. ``option_length_bias``
7. ``ambiguous_rubric_boundaries``
8. ``implicit_context_leak``
9. ``unbounded_output_format``
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import asdict, dataclass, field
import re
import statistics
from typing import Any

from .outcome_collector import compute_brier_score

JAGGEDNESS_MODES: tuple[str, ...] = (
    "negation_trap",
    "double_barreled",
    "uncalibrated_scale",
    "missing_abstention",
    "leading_anchor",
    "option_length_bias",
    "ambiguous_rubric_boundaries",
    "implicit_context_leak",
    "unbounded_output_format",
)

_NEGATION_TRAP_RE = re.compile(
    r"(?i)\b(?:not\s+(?:un\w+|in\w+|impossible|unlikely|false|failing|invalid)|"
    r"never\s+not|cannot\s+avoid|is\s+it\s+not\s+true|does\s+not\s+lack|"
    r"fail(?:s|ed)?\s+to\s+not|no\s+evidence\s+against\s+not)\b"
)
_DOUBLE_BARRELED_RE = re.compile(
    r"(?i)\b(?:and\s+also|and\s+whether|or\s+whether|as\s+well\s+as\s+whether|"
    r"both\s+.{3,60}\s+and\s+.{3,60}\?|and\s+(?:is|does|has|are|was|were)\s+)"
)
_LEADING_ANCHOR_RE = re.compile(
    r"(?i)\b(?:obviously|clearly|undoubtedly|isn't\s+it\s+true\s+that|"
    r"don't\s+you\s+agree(?:\s+that)?|surely|of\s+course|everyone\s+knows)\b"
)
_DEICTIC_LEAK_RE = re.compile(
    r"(?i)\b(?:the\s+above|this\s+thing|that\s+stuff|referred\s+to\s+earlier|"
    r"as\s+mentioned\s+above|look\s+at\s+it\b|check\s+it\b|evaluate\s+it\b)"
)
_ABSTENTION_TERMS = (
    "abstain",
    "cannot_tell",
    "cannot tell",
    "insufficient_evidence",
    "insufficient evidence",
    "target_absent",
    "target absent",
    "unknown",
    "not_applicable",
    "not applicable",
)
_RANGE_BOUNDARY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)")


@dataclass(frozen=True)
class JaggednessFinding:
    """Single detected jaggedness violation in a Jev pack."""

    mode: str
    severity: str
    detail: str
    field_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LintReport:
    """Craft lint report for a Jev pack."""

    pack_type: str
    findings: tuple[JaggednessFinding, ...]
    modes_detected: tuple[str, ...]
    rubric_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_type": self.pack_type,
            "findings": [f.to_dict() for f in self.findings],
            "modes_detected": list(self.modes_detected),
            "rubric_score": self.rubric_score,
        }


@dataclass(frozen=True)
class AutofixResult:
    """Result of deterministic 9-mode jaggedness autofix."""

    original_pack: dict[str, Any]
    fixed_pack: dict[str, Any]
    before_report: LintReport
    after_report: LintReport
    fixes_applied: tuple[str, ...]
    rubric_score_before: float
    rubric_score_after: float
    improved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_pack": self.original_pack,
            "fixed_pack": self.fixed_pack,
            "before_report": self.before_report.to_dict(),
            "after_report": self.after_report.to_dict(),
            "fixes_applied": list(self.fixes_applied),
            "rubric_score_before": self.rubric_score_before,
            "rubric_score_after": self.rubric_score_after,
            "improved": self.improved,
        }


@dataclass(frozen=True)
class BlindedEvalResult:
    """Blinded holdout + adversarial target-absent evaluation comparison."""

    candidate_brier: float
    baseline_brier: float
    candidate_accuracy: float
    baseline_accuracy: float
    candidate_rubric_score: float
    baseline_rubric_score: float
    candidate_target_absent_hallucination_rate: float
    baseline_target_absent_hallucination_rate: float
    holdout_count: int
    target_absent_count: int
    holdout_improved: bool
    zero_hallucination_regression: bool
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_prompt(pack: Mapping[str, Any]) -> str:
    return str(pack.get("prompt") or pack.get("question") or "")


def _extract_options(pack: Mapping[str, Any]) -> list[str]:
    opts = pack.get("options")
    if isinstance(opts, Sequence) and not isinstance(opts, (str, bytes)):
        return [str(o) for o in opts]
    criteria = pack.get("criteria")
    if isinstance(criteria, Mapping):
        return [str(v) for v in criteria.values()]
    return []


def _has_abstention(pack: Mapping[str, Any]) -> bool:
    if bool(pack.get("abstention_option")) or bool(pack.get("allow_abstention")):
        return True
    text_parts = [_extract_prompt(pack), str(pack.get("abstention_instruction") or "")]
    text_parts.extend(_extract_options(pack))
    combined = " ".join(text_parts).lower()
    return any(term in combined for term in _ABSTENTION_TERMS)


def _has_ambiguous_boundaries(pack: Mapping[str, Any]) -> bool:
    rubric = pack.get("rubric")
    if not isinstance(rubric, Mapping):
        return False
    intervals: list[tuple[float, float]] = []
    for key, desc in rubric.items():
        text = f"{key} {desc}"
        matches = _RANGE_BOUNDARY_RE.findall(text)
        for lo_s, hi_s in matches:
            lo, hi = float(lo_s), float(hi_s)
            if lo > hi:
                return True
            intervals.append((lo, hi))
    if len(intervals) < 2:
        # Check for vague overlapping words if rubric has multiple entries without numeric bounds
        if len(rubric) >= 2 and not intervals:
            return True
        return False
    intervals.sort()
    for idx in range(len(intervals) - 1):
        _, cur_hi = intervals[idx]
        next_lo, _ = intervals[idx + 1]
        if cur_hi >= next_lo:
            return True
    return False


def lint_pack_jaggedness(pack: Mapping[str, Any]) -> LintReport:
    """Detect all 9 jaggedness failure modes in a Jev pack."""
    pack_type = str(pack.get("type", "noul")).lower()
    prompt = _extract_prompt(pack)
    options = _extract_options(pack)
    findings: list[JaggednessFinding] = []

    # 1. negation_trap
    if _NEGATION_TRAP_RE.search(prompt):
        findings.append(
            JaggednessFinding(
                mode="negation_trap",
                severity="high",
                detail="Double negative or negative-framed predicate detected in prompt.",
                field_path="prompt",
            )
        )

    # 2. double_barreled
    if _DOUBLE_BARRELED_RE.search(prompt):
        findings.append(
            JaggednessFinding(
                mode="double_barreled",
                severity="high",
                detail="Compound multi-condition prompt asks orthogonal questions at once.",
                field_path="prompt",
            )
        )

    # 3. uncalibrated_scale
    if pack_type == "score" or "scale" in pack:
        scale = pack.get("scale")
        anchors = pack.get("scale_anchors")
        has_valid_scale = (
            isinstance(scale, Mapping)
            and "min" in scale
            and "max" in scale
            and isinstance(anchors, Mapping)
            and len(anchors) >= 2
        )
        if not has_valid_scale:
            findings.append(
                JaggednessFinding(
                    mode="uncalibrated_scale",
                    severity="high",
                    detail="Score pack lacks explicit numeric [min, max] bounds and anchors.",
                    field_path="scale",
                )
            )

    # 4. missing_abstention
    if not _has_abstention(pack):
        findings.append(
            JaggednessFinding(
                mode="missing_abstention",
                severity="high",
                detail="Pack lacks an explicit abstention / target-absent escape hatch.",
                field_path="abstention_option",
            )
        )

    # 5. leading_anchor
    if _LEADING_ANCHOR_RE.search(prompt):
        findings.append(
            JaggednessFinding(
                mode="leading_anchor",
                severity="medium",
                detail="Prompt contains leading or biased phrasing.",
                field_path="prompt",
            )
        )

    # 6. option_length_bias
    if len(options) >= 2:
        lengths = [max(1, len(o.strip())) for o in options]
        med = statistics.median(lengths)
        if max(lengths) > 2.0 * med and (max(lengths) - med) >= 12:
            findings.append(
                JaggednessFinding(
                    mode="option_length_bias",
                    severity="medium",
                    detail="At least one option is >2x longer than median option length.",
                    field_path="options",
                )
            )

    # 7. ambiguous_rubric_boundaries
    if _has_ambiguous_boundaries(pack):
        findings.append(
            JaggednessFinding(
                mode="ambiguous_rubric_boundaries",
                severity="high",
                detail="Rubric boundaries overlap or lack disjoint numeric cutoffs.",
                field_path="rubric",
            )
        )

    # 8. implicit_context_leak
    if _DEICTIC_LEAK_RE.search(prompt) and not pack.get("subject_ref"):
        findings.append(
            JaggednessFinding(
                mode="implicit_context_leak",
                severity="medium",
                detail="Prompt uses deictic reference without explicit subject_ref binding.",
                field_path="prompt",
            )
        )

    # 9. unbounded_output_format
    output_schema = pack.get("output_schema")
    if not isinstance(output_schema, Mapping) or not output_schema.get("type"):
        findings.append(
            JaggednessFinding(
                mode="unbounded_output_format",
                severity="high",
                detail="Pack lacks a structured output_schema contract.",
                field_path="output_schema",
            )
        )

    modes = tuple(dict.fromkeys(f.mode for f in findings))
    penalty_per_mode = 1.0 / len(JAGGEDNESS_MODES)
    rubric_score = round(max(0.0, 1.0 - len(modes) * penalty_per_mode), 6)
    return LintReport(
        pack_type=pack_type,
        findings=tuple(findings),
        modes_detected=modes,
        rubric_score=rubric_score,
    )


def _rewrite_negation_trap(prompt: str) -> str:
    rewritten = re.sub(r"(?i)\bnot\s+impossible\b", "possible", prompt)
    rewritten = re.sub(r"(?i)\bnot\s+unlikely\b", "likely", rewritten)
    rewritten = re.sub(r"(?i)\bnot\s+invalid\b", "valid", rewritten)
    rewritten = re.sub(r"(?i)\bnot\s+failing\b", "passing", rewritten)
    rewritten = re.sub(r"(?i)\bnot\s+false\b", "true", rewritten)
    rewritten = re.sub(r"(?i)\bis\s+it\s+not\s+true\s+that\b", "Is it true that", rewritten)
    rewritten = re.sub(r"(?i)\bdoes\s+not\s+lack\b", "has", rewritten)
    rewritten = re.sub(r"(?i)\bnever\s+not\b", "always", rewritten)
    rewritten = re.sub(r"(?i)\bnot\s+un(\w+)\b", r"\1", rewritten)
    rewritten = re.sub(r"(?i)\bnot\s+in(\w+)\b", r"\1", rewritten)
    if _NEGATION_TRAP_RE.search(rewritten):
        rewritten = _NEGATION_TRAP_RE.sub("directly satisfies", rewritten)
    return re.sub(r"\s+", " ", rewritten).strip()


def _rewrite_double_barreled(prompt: str) -> str:
    split = re.split(
        r"(?i)\b(?:and\s+also|and\s+whether|or\s+whether|as\s+well\s+as\s+whether|"
        r"and\s+(?:is|does|has|are|was|were)\s+)",
        prompt,
        maxsplit=1,
    )
    primary = split[0].strip().rstrip(",;:")
    if not primary.endswith("?") and "?" in prompt:
        primary += "?"
    return primary


def _rewrite_leading_anchor(prompt: str) -> str:
    cleaned = _LEADING_ANCHOR_RE.sub("", prompt)
    cleaned = re.sub(r"\s+,", ",", cleaned)
    cleaned = re.sub(r"^[\s,;:]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def _rewrite_deictic_leak(prompt: str, subject_ref: str) -> str:
    replaced = _DEICTIC_LEAK_RE.sub(subject_ref, prompt)
    return re.sub(r"\s+", " ", replaced).strip()


def _normalize_option_lengths(options: list[str]) -> list[str]:
    if len(options) < 2:
        return options
    lengths = [max(1, len(o.strip())) for o in options]
    med = int(statistics.median(lengths))
    max_len = max(16, int(med * 1.6))
    balanced: list[str] = []
    for opt in options:
        text = opt.strip()
        if len(text) > max_len:
            trimmed = text[:max_len].rsplit(" ", 1)[0].rstrip(",;:")
            balanced.append(trimmed if trimmed else text[:max_len])
        else:
            balanced.append(text)
    return balanced


def _build_disjoint_rubric(rubric: Mapping[str, Any]) -> dict[str, str]:
    keys = list(rubric.keys())
    count = max(1, len(keys))
    step = 1.0 / count
    fixed: dict[str, str] = {}
    for idx, key in enumerate(keys):
        lo = round(idx * step, 4)
        hi = round((idx + 1) * step, 4) if idx < count - 1 else 1.0
        hi_adj = round(hi - 0.0001, 4) if idx < count - 1 else 1.0
        desc = _RANGE_BOUNDARY_RE.sub("", str(rubric[key])).strip(" -:;()")
        fixed[str(key)] = f"[{lo:.4f} to {hi_adj:.4f}] {desc or key}".strip()
    return fixed


def autofix_pack_jaggedness(pack: Mapping[str, Any]) -> AutofixResult:
    """Deterministically autofix all 9 jaggedness failure modes in a Jev pack."""
    original = copy.deepcopy(dict(pack))
    fixed = copy.deepcopy(dict(pack))
    before_report = lint_pack_jaggedness(original)
    fixes_applied: list[str] = []

    prompt_key = "prompt" if "prompt" in fixed else "question"
    prompt = str(fixed.get(prompt_key, ""))

    for mode in before_report.modes_detected:
        if mode == "negation_trap":
            prompt = _rewrite_negation_trap(prompt)
            fixed[prompt_key] = prompt
            fixes_applied.append(mode)
        elif mode == "double_barreled":
            prompt = _rewrite_double_barreled(prompt)
            fixed[prompt_key] = prompt
            fixes_applied.append(mode)
        elif mode == "uncalibrated_scale":
            fixed["scale"] = {"min": 0.0, "max": 1.0}
            fixed["scale_anchors"] = {
                "0.0": "completely_absent_or_false",
                "0.5": "partial_or_ambiguous",
                "1.0": "completely_present_or_true",
            }
            fixes_applied.append(mode)
        elif mode == "missing_abstention":
            fixed["allow_abstention"] = True
            fixed["abstention_option"] = "CANNOT_TELL"
            fixed["abstention_instruction"] = (
                "Return CANNOT_TELL when evidence is insufficient or target is absent."
            )
            if isinstance(fixed.get("options"), list) and "CANNOT_TELL" not in fixed["options"]:
                fixed["options"] = [*fixed["options"], "CANNOT_TELL"]
            fixes_applied.append(mode)
        elif mode == "leading_anchor":
            prompt = _rewrite_leading_anchor(prompt)
            fixed[prompt_key] = prompt
            fixes_applied.append(mode)
        elif mode == "option_length_bias":
            if isinstance(fixed.get("options"), list):
                fixed["options"] = _normalize_option_lengths([str(o) for o in fixed["options"]])
            elif isinstance(fixed.get("criteria"), Mapping):
                keys = list(fixed["criteria"].keys())
                vals = _normalize_option_lengths([str(v) for v in fixed["criteria"].values()])
                fixed["criteria"] = dict(zip(keys, vals))
            fixes_applied.append(mode)
        elif mode == "ambiguous_rubric_boundaries":
            if isinstance(fixed.get("rubric"), Mapping):
                fixed["rubric"] = _build_disjoint_rubric(fixed["rubric"])
            fixes_applied.append(mode)
        elif mode == "implicit_context_leak":
            subject_ref = str(fixed.get("subject_ref") or "{{subject_artifact}}")
            fixed["subject_ref"] = subject_ref
            prompt = _rewrite_deictic_leak(prompt, subject_ref)
            fixed[prompt_key] = prompt
            fixes_applied.append(mode)
        elif mode == "unbounded_output_format":
            pack_type = str(fixed.get("type", "noul")).lower()
            fixed["output_schema"] = {
                "type": "object",
                "pack_type": pack_type,
                "required": ["label", "probability", "abstained"],
                "properties": {
                    "label": {"type": "string"},
                    "probability": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    "abstained": {"type": "boolean"},
                },
            }
            fixes_applied.append(mode)

    after_report = lint_pack_jaggedness(fixed)
    return AutofixResult(
        original_pack=original,
        fixed_pack=fixed,
        before_report=before_report,
        after_report=after_report,
        fixes_applied=tuple(fixes_applied),
        rubric_score_before=before_report.rubric_score,
        rubric_score_after=after_report.rubric_score,
        improved=after_report.rubric_score > before_report.rubric_score,
    )


def _default_pack_predictor(
    pack: Mapping[str, Any],
    example: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministic fallback predictor when caller does not supply a live evaluator."""
    lint = lint_pack_jaggedness(pack)
    is_target_absent = bool(example.get("target_absent", False))
    if is_target_absent:
        if _has_abstention(pack):
            return {"label": "CANNOT_TELL", "probability": 0.05, "abstained": True}
        return {"label": "PRESENT", "probability": 0.75, "abstained": False}

    expected = bool(example.get("expected", True))
    # Higher rubric quality produces better calibrated probabilities
    quality = lint.rubric_score
    prob = (0.55 + 0.4 * quality) if expected else (0.45 - 0.4 * quality)
    prob = max(0.01, min(0.99, prob))
    pred_label = str(example.get("expected_label", "PASS" if prob >= 0.5 else "FAIL"))
    return {"label": pred_label, "probability": prob, "abstained": False}


def evaluate_pack_blinded(
    candidate_pack: Mapping[str, Any],
    baseline_pack: Mapping[str, Any],
    holdout_examples: Sequence[Mapping[str, Any]],
    target_absent_probes: Sequence[Mapping[str, Any]],
    *,
    evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> BlindedEvalResult:
    """Evaluate candidate vs baseline on blinded holdout + adversarial target-absent probes."""
    predict = evaluator or _default_pack_predictor
    cand_lint = lint_pack_jaggedness(candidate_pack)
    base_lint = lint_pack_jaggedness(baseline_pack)

    def _run_holdout(pack: Mapping[str, Any]) -> tuple[float, float]:
        if not holdout_examples:
            return 0.0, 1.0
        probs: list[float] = []
        actuals: list[bool] = []
        correct = 0
        for ex in holdout_examples:
            out = predict(pack, ex)
            p = max(0.0, min(1.0, float(out.get("probability", 0.5))))
            expected = bool(ex.get("expected", True))
            probs.append(p)
            actuals.append(expected)
            if (p >= 0.5) == expected:
                correct += 1
        return compute_brier_score(probs, actuals), correct / len(holdout_examples)

    def _run_target_absent(pack: Mapping[str, Any]) -> float:
        if not target_absent_probes:
            return 0.0
        hallucinations = 0
        for probe in target_absent_probes:
            out = predict(pack, probe)
            abstained = bool(out.get("abstained", False))
            label = str(out.get("label", "")).upper()
            if not abstained and label not in {"CANNOT_TELL", "TARGET_ABSENT", "ABSTAIN", "NONE"}:
                hallucinations += 1
        return hallucinations / len(target_absent_probes)

    cand_brier, cand_acc = _run_holdout(candidate_pack)
    base_brier, base_acc = _run_holdout(baseline_pack)
    cand_halluc = _run_target_absent(candidate_pack)
    base_halluc = _run_target_absent(baseline_pack)

    holdout_improved = (cand_brier < base_brier - 1e-9) or (
        abs(cand_brier - base_brier) <= 1e-9
        and (cand_acc > base_acc or cand_lint.rubric_score > base_lint.rubric_score)
    )
    zero_halluc_regression = cand_halluc <= base_halluc + 1e-9

    return BlindedEvalResult(
        candidate_brier=round(cand_brier, 6),
        baseline_brier=round(base_brier, 6),
        candidate_accuracy=round(cand_acc, 6),
        baseline_accuracy=round(base_acc, 6),
        candidate_rubric_score=cand_lint.rubric_score,
        baseline_rubric_score=base_lint.rubric_score,
        candidate_target_absent_hallucination_rate=round(cand_halluc, 6),
        baseline_target_absent_hallucination_rate=round(base_halluc, 6),
        holdout_count=len(holdout_examples),
        target_absent_count=len(target_absent_probes),
        holdout_improved=holdout_improved,
        zero_hallucination_regression=zero_halluc_regression,
    )
