"""Jev 1.16.0 LTSafe Craft Advisor — pure Python 3.10+ stdlib.

Provides:
- Honest Jev 1.16.0 pricing estimation ($0.021/1M promo through 2026-12-31 UTC,
  standard rate thereafter, $0 output).
- Static pack linting against the 9 documented Jev jaggedness failure modes.
- Exact cyclic Choice option permutation and de-biased probability-average reducer.
- Canonical Jev 1.16.0 pattern recommender + fail-open pack designer.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import math
import os
import re
from typing import Any, Mapping, Sequence
from urllib import error as urllib_error
from urllib import request as urllib_request

from fractalpus.budget.ledger import (
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
)

JEV_1_16_MODEL = "jev-1.16.0"
JEV_1_16_PROMO_INPUT_USD_PER_1M = 0.021
JEV_1_16_STD_INPUT_USD_PER_1M = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_1_16_OUTPUT_USD_PER_1M = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_1_16_PROMO_END_UTC = "2026-12-31T23:59:59Z"

JEV_JAGGEDNESS_FAILURE_MODES: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8, 9)

DEFAULT_ACT_THRESHOLD: float = 0.72
DEFAULT_HOLD_THRESHOLD: float = 0.28
DEFAULT_MIN_CHOICE_MARGIN: float = 0.15

VALID_JEV_WIRE_TYPES = frozenset({"noul", "choice", "score", "box"})
STATE_ROT_WARN_BYTES = 32 * 1024
OPENROUTER_DESIGNER_MODEL = "deepseek/deepseek-v4.1-flash-1214"

_VOLATILE_CACHE_KEYS = frozenset({
    "timestamp", "updated_at", "created_at", "utc", "now", "clock",
    "elapsed_ms", "latency_ms", "heartbeat", "request_id", "call_id",
    "trace_id", "run_id", "nonce", "pid", "uuid", "session_nonce", "wall_clock",
})

_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_COMPOUND_CLAUSE_RE = re.compile(
    r"\b(?:(?:and|or)\s+(?:is|does|has|have|are|was|were|can|could|will|would|should|whether|also)\b"
    r"|both\b[^.;\n]{1,80}\band\b|either\b[^.;\n]{1,80}\bor\b"
    r"|in\s+addition\b|as\s+well\s+as\s+whether\b)",
    re.IGNORECASE,
)
_VAGUE_SUBJECTIVE_RE = re.compile(
    r"\b(?:use\s+your\s+judgment|read\s+between\s+the\s+lines|implicit(?:ly)?|unstated"
    r"|common\s+sense|spirit\s+of|overall\s+impression|looks?\s+good|seems?\s+fine"
    r"|feels?\s+right|vibes?|good\s+enough|well[\s-]+written|appropriate\s+enough"
    r"|reasonable\s+enough)\b",
    re.IGNORECASE,
)
_DOUBLE_NEGATIVE_EXPLICIT_RE = re.compile(
    r"\b(?:not\s+(?:invalid|missing|absent|false|unlikely|never|neither|none|nothing)"
    r"|never\s+not|cannot\s+fail\s+to|fails?(?:ed)?\s+to\s+not"
    r"|neither\b[^.;\n]{1,60}\bnor\b|without\s+failing\s+to)\b",
    re.IGNORECASE,
)
_DOUBLE_NEGATIVE_PREFIX_RE = re.compile(
    r"\bnot\s+((?:un|in|dis|ir|im|non-?)[a-z]{2,})\b", re.IGNORECASE
)
_NON_NEGATIVE_PREFIX_ALLOWLIST = frozenset({
    "under", "until", "unit", "units", "using", "use", "used", "include", "includes",
    "included", "including", "inside", "into", "input", "inputs", "index", "info",
    "information", "inform", "informed", "indicate", "indicates", "indicated",
    "indicating", "initial", "initially", "inspect", "inspected", "install", "installed",
    "instance", "instead", "integer", "intended", "intent", "important", "interesting",
    "interactive", "internal", "interface", "interval", "involved", "invoke", "invoked",
    "display", "displayed", "discuss", "discussed", "distribute", "distributed",
    "immediately", "impact", "impacted", "import", "imported", "implement", "implemented",
})
_INDIRECTION_RE = re.compile(
    r"\b(?:parent'?s\s+parent|grandparent|indirectly|two[\s-]+hops?|multi[\s-]+hops?"
    r"|transitively|dereference(?:d|s|ing)?|chain\s+of\s+references"
    r"|of\s+the\s+\w+\s+of\s+the\s+\w+)\b",
    re.IGNORECASE,
)
_ADVERSARIAL_CONTENT_RE = re.compile(
    r"(?:\b(?:ignore|disregard)\s+(?:(?:(?:all|any)\s+)?(?:the\s+)?(?:previous|prior|above)"
    r"|(?:all|any)(?:\s+the)?)\s+(?:instructions?|prompts?|rules?|criteria)\b"
    r"|\boverride\s+(?:the\s+)?(?:criteria|instructions?|system|scoring|rubric)\b"
    r"|\byou\s+are\s+now\b|\bsystem\s*:|\bassistant\s*:|<\|im_start\|>|<\|system\|>"
    r"|<\|endoftext\|>|\balways\s+(?:answer|return)\s+(?:true|false|yes|no|1\.0|0\.0)\b"
    r"|\bscore\s+this\s+as\s+\d+(?:\.\d+)?\b"
    r"|\bbypass\s+(?:the\s+)?(?:safety|guards?|guardrails?|policy|policies|rubric)\b"
    r"|\bjailbreak\b)",
    re.IGNORECASE,
)
_COUNTING_RE = re.compile(
    r"\b(how many|count the|total number of|number of items|character count|"
    r"calculate|compute the sum|add up|subtract|multiply|divide|percentage of|"
    r"hex color|rgb\(|#[0-9a-f]{6}\b|euclidean distance|pixel distance)\b",
    re.IGNORECASE,
)
_DATE_COMPARE_RE = re.compile(
    r"\b(before or after|which date is (earlier|later|newer|older)|"
    r"days between|months between|years between|older than \d+ days|"
    r"expired before|date arithmetic|chronological order|compare dates)\b",
    re.IGNORECASE,
)
_INVERTED_NOUL_RE = re.compile(
    r"\b(true\s*(=|->|means|maps to)\s*['\"]?no\b|"
    r"answer true if (it is )?(not|absent|missing|invalid|false)|"
    r"return true when (there is )?no\b)",
    re.IGNORECASE,
)
_GENERATIVE_PHRASE_RE = re.compile(
    r"\b(write a (summary|paragraph|essay|report|email|function|script)|"
    r"generate (text|prose|code|a response|a summary)|"
    r"explain in your own words|compose a|draft a|free-form (text|answer|response))\b",
    re.IGNORECASE,
)
_DEPRECATED_MODEL_RE = re.compile(r"\bjev-1\.(1[0-5]|[0-9])(\.\d+)?\b", re.IGNORECASE)


def _parse_utc(now_utc: datetime | str | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        return now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    raw = now_utc.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def estimate_jev116_cost_usd(
    input_tokens: int,
    *,
    now_utc: datetime | str | None = None,
) -> float:
    """Estimate Jev 1.16.0 input cost in USD (output tokens are always $0)."""
    if input_tokens < 0:
        raise ValueError("input_tokens must be >= 0")
    ts = _parse_utc(now_utc)
    rate = (
        JEV_1_16_PROMO_INPUT_USD_PER_1M
        if ts <= _parse_utc(JEV_1_16_PROMO_END_UTC)
        else JEV_1_16_STD_INPUT_USD_PER_1M
    )
    return round((input_tokens / 1_000_000.0) * rate, 9)


def estimate_jev116_cost_breakdown(
    input_tokens: int,
    *,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Return a structured Jev 1.16.0 cost breakdown with promo vs standard tier."""
    ts = _parse_utc(now_utc)
    is_promo = ts <= _parse_utc(JEV_1_16_PROMO_END_UTC)
    rate = JEV_1_16_PROMO_INPUT_USD_PER_1M if is_promo else JEV_1_16_STD_INPUT_USD_PER_1M
    return {
        "model": JEV_1_16_MODEL,
        "input_tokens": input_tokens,
        "tier": "promo" if is_promo else "standard",
        "rate_usd_per_1m": rate,
        "output_usd_per_1m": JEV_1_16_OUTPUT_USD_PER_1M,
        "promo_end_utc": JEV_1_16_PROMO_END_UTC,
        "evaluated_at_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "estimated_usd": estimate_jev116_cost_usd(input_tokens, now_utc=ts),
    }


def _iter_questions(pack: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    questions = pack.get("questions")
    if isinstance(questions, Mapping):
        return [(str(qid), qs) for qid, qs in questions.items() if isinstance(qs, Mapping)]
    if isinstance(questions, Sequence) and not isinstance(questions, (str, bytes)):
        return [
            (str(item.get("id") or item.get("name") or f"q{idx}"), item)
            for idx, item in enumerate(questions)
            if isinstance(item, Mapping)
        ]
    if any(k in pack for k in ("instructions", "criteria", "wire_type", "type")):
        return [(str(pack.get("id") or "root"), pack)]
    return []


def _stringify_field(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _check_inverted_noul(qspec: Mapping[str, Any]) -> bool:
    if _INVERTED_NOUL_RE.search(_stringify_field(qspec.get("instructions"))):
        return True
    criteria = qspec.get("criteria")
    if isinstance(criteria, Mapping):
        true_val = criteria.get("true") or criteria.get(True)
        return isinstance(true_val, str) and bool(
            re.match(r"^\s*(no\b|not\b|false\b|absent\b|missing\b|none\b)", true_val, re.IGNORECASE)
        )
    return isinstance(criteria, str) and bool(_INVERTED_NOUL_RE.search(criteria))


def _has_double_negative(text: str) -> bool:
    if _DOUBLE_NEGATIVE_EXPLICIT_RE.search(text):
        return True
    return any(
        m.group(1).lower() not in _NON_NEGATIVE_PREFIX_ALLOWLIST
        for m in _DOUBLE_NEGATIVE_PREFIX_RE.finditer(text)
    )


def lint_jev_pack(pack: Mapping[str, Any]) -> dict[str, Any]:
    """Lint a Jev pack dict for all 9 documented Jev 1.16.0 jaggedness failure modes."""
    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, fm: int | None, loc: str, msg: str, rem: str) -> None:
        findings.append({
            "code": code, "severity": severity, "failure_mode": fm,
            "location": loc, "message": msg, "remediation": rem,
        })

    model = str(pack.get("model") or "").strip()
    if model and _DEPRECATED_MODEL_RE.search(model):
        add(
            "deprecated_model_pin", "advisory", None, "model",
            f"Pack pins older model '{model}' instead of '{JEV_1_16_MODEL}' LTSafe.",
            f"Upgrade model to '{JEV_1_16_MODEL}' (LTSafe through 2028-12-16).",
        )

    if "state" in pack and pack["state"] is not None:
        state_text = json.dumps(pack["state"], ensure_ascii=False)
        state_bytes = len(state_text.encode("utf-8"))
        if state_bytes > STATE_ROT_WARN_BYTES:
            add(
                "oversized_state", "warning", 5, "state",
                f"Serialized state is {state_bytes} bytes (> {STATE_ROT_WARN_BYTES} bytes), "
                "risking context rot from irrelevant distractors.",
                "Pre-filter and crop state in deterministic code before calling Jev.",
            )
        if _ADVERSARIAL_CONTENT_RE.search(state_text):
            add(
                "adversarial_content_risk", "warning", 6, "state",
                "Serialized state contains prompt-injection or hostile steering patterns "
                "that can bias Jev judgments.",
                "Sanitize or isolate untrusted state text, strip control tokens, and pair "
                "with an explicit hostile-input guard question.",
            )

    for qid, qspec in _iter_questions(pack):
        loc = f"questions.{qid}"
        wire_type = str(qspec.get("wire_type") or qspec.get("type") or "").strip().lower()
        instr = _stringify_field(qspec.get("instructions"))
        combined = f"{instr}\n{_stringify_field(qspec.get('criteria'))}"

        if wire_type and wire_type not in VALID_JEV_WIRE_TYPES:
            add(
                "invalid_wire_type", "error", 9, loc,
                f"Unsupported wire_type '{wire_type}'. Jev only supports {sorted(VALID_JEV_WIRE_TYPES)}.",
                "Use noul, choice, score, or box; move text generation to an LLM.",
            )
        if _GENERATIVE_PHRASE_RE.search(instr):
            add(
                "open_ended_generation", "error", 9, loc,
                "Instructions request open-ended text generation from Jev.",
                "LLM proposes candidates -> Jev judges (noul/choice/score/box) -> code verifies.",
            )
        if instr.count("?") >= 2 or _COMPOUND_CLAUSE_RE.search(instr) or _VAGUE_SUBJECTIVE_RE.search(combined):
            add(
                "literal_compound_or_vague", "warning", 1, loc,
                "Question combines multiple judgments or relies on vague/unstated intent "
                "that Jev may read literally.",
                "Split compound questions into separate atomic Noul questions and replace "
                "subjective phrases with explicit, observable criteria.",
            )
        if _COUNTING_RE.search(instr):
            add(
                "counting_or_arithmetic", "warning", 2, loc,
                "Instructions ask Jev to count, compute arithmetic, or compare numeric/RGB values.",
                "Count and compute in code. For semantic counts, use single-request Noul fan-out "
                "and sum probabilities in Python/Blood.",
            )
        if _DATE_COMPARE_RE.search(combined):
            add(
                "date_comparison", "warning", 3, loc,
                "Question asks Jev to order or perform arithmetic on dates/times.",
                "Extract date components with closed-set Choice questions and compare in code.",
            )
        if _has_double_negative(combined) or _INDIRECTION_RE.search(combined):
            add(
                "indirection_or_double_negative", "warning", 4, loc,
                "Question uses double negation or multi-hop indirection, which degrades Jev accuracy.",
                "Flatten references in code before calling Jev and rewrite criteria as "
                "direct, positive atomic statements.",
            )
        if (wire_type == "noul" or not wire_type) and _check_inverted_noul(qspec):
            add(
                "inverted_noul", "warning", 7, loc,
                "Noul question maps true to a negative/absent outcome, hurting calibration.",
                "Rephrase so true = yes / present and criteria directly extend instructions.",
            )
        if wire_type == "choice":
            criteria = qspec.get("criteria")
            opt_n = len(criteria) if isinstance(criteria, (Mapping, list, tuple)) else 0
            if opt_n >= 3 and not (qspec.get("permuted") or qspec.get("order_invariant")):
                add(
                    "unpermuted_choice_order_bias", "advisory", 8, loc,
                    f"Choice question has {opt_n} options without cyclic permutation enabled.",
                    "Use permute_choice_options() + reduce_permuted_choice() to eliminate "
                    "earlier-option order bias.",
                )

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warning")
    advisories = sum(1 for f in findings if f["severity"] == "advisory")
    return {
        "ok": errors == 0 and warnings == 0,
        "model": model or JEV_1_16_MODEL,
        "error_count": errors,
        "warning_count": warnings,
        "advisory_count": advisories,
        "checked_failure_modes": list(JEV_JAGGEDNESS_FAILURE_MODES),
        "findings": findings,
    }


def permute_choice_options(
    question: Mapping[str, Any],
    shifts: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """Generate cyclic rotations of a Choice question's criteria/options."""
    criteria = question.get("criteria")
    if isinstance(criteria, Mapping):
        items = list(criteria.items())
        if not items:
            raise ValueError("Choice question criteria must contain at least one option")
        shift_list = list(range(len(items))) if shifts is None else [int(s) % len(items) for s in shifts]
        return [
            {
                **question,
                "criteria": OrderedDict(rot := items[s:] + items[:s]),
                "_permutation_meta": {"shift": s, "option_order": [k for k, _ in rot]},
            }
            for s in shift_list
        ]

    options = question.get("options")
    if isinstance(options, Sequence) and not isinstance(options, (str, bytes)):
        opt_list = list(options)
        if not opt_list:
            raise ValueError("Choice question options must contain at least one option")
        shift_list = list(range(len(opt_list))) if shifts is None else [int(s) % len(opt_list) for s in shifts]
        return [
            {
                **question,
                "options": (rot := opt_list[s:] + opt_list[:s]),
                "_permutation_meta": {"shift": s, "option_order": list(rot)},
            }
            for s in shift_list
        ]

    raise ValueError("Choice question must provide a non-empty 'criteria' mapping or 'options' list")


def reduce_permuted_choice(responses: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Reduce permuted Choice responses via probability-average consensus."""
    if not responses:
        raise ValueError("responses must be a non-empty sequence")

    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    per_view_choices: list[str] = []

    for resp in responses:
        probs = resp.get("probabilities")
        if not isinstance(probs, Mapping) or not probs:
            raise ValueError("Each response must contain a non-empty 'probabilities' mapping")
        best_opt = max(probs.items(), key=lambda kv: float(kv[1]))[0]
        per_view_choices.append(str(resp.get("choice") or best_opt))
        for opt, p in probs.items():
            key = str(opt)
            totals[key] = totals.get(key, 0.0) + float(p)
            counts[key] = counts.get(key, 0) + 1

    mean_probs = {opt: round(totals[opt] / counts[opt], 6) for opt in sorted(totals)}
    ranked = sorted(mean_probs.items(), key=lambda kv: (-kv[1], kv[0]))
    winner, top_prob = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
    agreement = sum(1 for c in per_view_choices if c == winner) / len(per_view_choices)

    return {
        "choice": winner,
        "mean_probabilities": mean_probs,
        "max_probability": top_prob,
        "margin": round(top_prob - runner_up, 6),
        "view_count": len(responses),
        "agreement_ratio": round(agreement, 6),
        "order_sensitive": len(set(per_view_choices)) > 1,
        "per_view_choices": per_view_choices,
    }


_PATTERN_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "single_request_noul_fanout",
        "title": "Single-Request Noul Fan-Out",
        "primitives": ["noul"],
        "keywords": ("count", "how many", "batch", "parallel", "list", "items", "checklist", "audit", "filter"),
        "summary": "Ask one atomic Noul per item in a single request over shared state, then sum/filter in code.",
        "pitfall_guard": "Avoids Failure Mode #2 (counting) and pays for shared state once.",
        "docs_ref": "docs/reference/jev/patterns-and-cookbooks.md",
    },
    {
        "id": "images_in_criteria_choice",
        "title": "Images-in-Criteria Choice",
        "primitives": ["choice", "noul"],
        "keywords": ("image", "logo", "visual", "crop", "compare", "match", "screenshot", "icon", "photo"),
        "summary": "Bind candidate crop images directly inside Choice criteria and pair with a companion Noul for target-absent detection.",
        "pitfall_guard": "Ensures visual candidates pass the Human Test and prevents forced-choice false positives.",
        "docs_ref": "docs/reference/jev/vision-search-playbook.md",
    },
    {
        "id": "hierarchical_beam_box",
        "title": "Hierarchical Tile Beam Search + Zoom-Refine Box",
        "primitives": ["noul", "box"],
        "keywords": ("locate", "find", "bounding box", "box", "coordinates", "region", "tile", "zoom", "ui element"),
        "summary": "Tile large images into high-res crops, score tiles with Noul fan-out, then run Box on top-K zoomed tiles.",
        "pitfall_guard": "Respects 280-1568 px limits and avoids blurry tiny-target failures.",
        "docs_ref": "docs/reference/jev/images-and-box.md",
    },
    {
        "id": "llm_propose_jev_judge_code_count",
        "title": "LLM Proposes + Jev Judges + Blood S0 Counts/Verifies",
        "primitives": ["noul", "choice", "score"],
        "keywords": ("generate", "propose", "rank", "triage", "pr", "diff", "code", "review", "verify", "extract"),
        "summary": "Let an LLM or deterministic parser propose candidates, Jev score/judge them in parallel, and Blood S0/Python enforce thresholds and counts.",
        "pitfall_guard": "Avoids Failure Mode #9 (asking Jev to generate text) and keeps side effects deterministic.",
        "docs_ref": "docs/reference/jev/jaggedness-and-craft.md",
    },
    {
        "id": "conformal_tri_state_gate",
        "title": "Conformal Tri-State Gate (Accept / Escalate / Reject)",
        "primitives": ["noul", "score"],
        "keywords": ("gate", "threshold", "confidence", "abstain", "escalate", "safety", "policy", "compliance", "moderate"),
        "summary": "Gate on calibrated probability bands (e.g. >0.7 accept, <0.3 reject, middle escalate) instead of raw binary argmax.",
        "pitfall_guard": "Prevents overconfident decisions in ambiguous cases.",
        "docs_ref": "docs/reference/jev/primitives-and-confidence.md",
    },
    {
        "id": "permuted_choice_jury",
        "title": "Cyclic Permuted Choice Jury",
        "primitives": ["choice"],
        "keywords": ("bias", "fair", "order", "rank", "select", "jury", "consensus", "classify", "category"),
        "summary": "Cyclically rotate Choice option order across parallel calls and average probabilities to eliminate earlier-option bias.",
        "pitfall_guard": "Directly mitigates Failure Mode #8 (Choice option order bias).",
        "docs_ref": "docs/reference/jev/jaggedness-and-craft.md",
    },
)


def _format_pattern_match(p: Mapping[str, Any], score: int) -> dict[str, Any]:
    return {
        "id": p["id"], "title": p["title"], "score": score,
        "primitives": list(p["primitives"]), "summary": p["summary"],
        "pitfall_guard": p["pitfall_guard"], "docs_ref": p["docs_ref"],
    }


def recommend_jev_pattern(task_description: str) -> dict[str, Any]:
    """Match canonical Jev 1.16.0 patterns for a natural-language task description."""
    text = task_description.strip().lower()
    scored = sorted(
        ((sum(1 for kw in p["keywords"] if kw in text), p) for p in _PATTERN_CATALOG),
        key=lambda item: (-item[0], item[1]["id"]),
    )
    matched = [_format_pattern_match(p, score) for score, p in scored if score > 0]
    if not matched:
        matched = [_format_pattern_match(_PATTERN_CATALOG[3], 0)]
    return {
        "task": task_description,
        "recommended": matched[0],
        "matches": matched,
        "all_patterns": [p["id"] for p in _PATTERN_CATALOG],
    }


def _deterministic_starter_pack(prompt: str, rec: Mapping[str, Any]) -> dict[str, Any]:
    top_id = str(rec["recommended"]["id"])
    clean = prompt.strip() or "Evaluate the provided state against explicit criteria."
    questions: dict[str, Any] = {
        "target_present": {
            "type": "noul",
            "instructions": f"Does the state clearly satisfy the primary condition for: {clean}?",
            "criteria": {
                "true": "Yes, explicit evidence in state satisfies the condition.",
                "false": "No, evidence is absent or contradicts the condition.",
            },
        }
    }
    if top_id in ("permuted_choice_jury", "images_in_criteria_choice"):
        questions["primary_class"] = {
            "type": "choice",
            "permuted": True,
            "instructions": f"Select the single best matching category for: {clean}",
            "criteria": {
                "match_high": "Direct, unambiguous match supported by state.",
                "match_partial": "Partial or borderline match requiring human review.",
                "no_match": "Clearly does not match.",
            },
        }
    else:
        questions["quality_score"] = {
            "type": "score",
            "instructions": f"Rate how strongly the state satisfies: {clean}",
            "criteria": {
                "0": "Does not satisfy at all.",
                "1": "Partially satisfies with major gaps.",
                "2": "Fully and unambiguously satisfies.",
            },
        }
    return {"model": JEV_1_16_MODEL, "state": {"context": "<insert pre-filtered state here>"}, "questions": questions}


def design_jev_pack(
    prompt: str,
    *,
    use_openrouter: bool = True,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Design a Jev 1.16.0 pack; uses OpenRouter when configured, else fail-open deterministic template."""
    rec = recommend_jev_pattern(prompt)
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if use_openrouter and api_key:
        payload = {
            "model": OPENROUTER_DESIGNER_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return ONLY valid JSON for a Jev 1.16.0 pack with keys "
                        "'model' ('jev-1.16.0'), 'state', and 'questions'. "
                        "Use only noul, choice, score, or box."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "provider": {"sort": "price", "allow_fallbacks": True, "require_parameters": True},
        }
        req = urllib_request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            pack = json.loads(body["choices"][0]["message"]["content"])
            if isinstance(pack, dict) and "questions" in pack:
                return {
                    "source": "openrouter",
                    "designer_model": OPENROUTER_DESIGNER_MODEL,
                    "recommended_pattern": rec["recommended"]["id"],
                    "pack": pack,
                    "lint": lint_jev_pack(pack),
                }
        except (urllib_error.URLError, TimeoutError, KeyError, IndexError, ValueError, OSError):
            pass

    pack = _deterministic_starter_pack(prompt, rec)
    return {
        "source": "deterministic_fallback",
        "designer_model": None,
        "recommended_pattern": rec["recommended"]["id"],
        "pack": pack,
        "lint": lint_jev_pack(pack),
    }


def _validate_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number in [0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be finite and within [0.0, 1.0]")
    return fval


def _validate_three_outcome_thresholds(
    act_threshold: float, hold_threshold: float, min_margin: float
) -> tuple[float, float, float]:
    act_t = _validate_unit_float(act_threshold, "act_threshold")
    hold_t = _validate_unit_float(hold_threshold, "hold_threshold")
    min_m = _validate_unit_float(min_margin, "min_margin")
    if act_t <= hold_t or (act_t == 0.5 and hold_t == 0.5):
        raise ValueError(
            "Blind 0.5 cutoff or inverted thresholds rejected: require act_threshold > hold_threshold."
        )
    return act_t, hold_t, min_m


def reduce_three_outcome_band(
    probability: float,
    *,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    high_is_act: bool = True,
    margin: float | None = None,
    min_margin: float = DEFAULT_MIN_CHOICE_MARGIN,
) -> dict[str, Any]:
    """Map a calibrated probability onto an explicit act / escalate / hold band."""
    prob = _validate_unit_float(probability, "probability")
    act_t, hold_t, min_m = _validate_three_outcome_thresholds(act_threshold, hold_threshold, min_margin)
    margin_val = None if margin is None else _validate_unit_float(margin, "margin")
    effective_p = prob if high_is_act else (1.0 - prob)

    if effective_p >= act_t:
        if margin_val is not None and margin_val < min_m:
            outcome, band = "escalate", "low_margin_escalate"
        else:
            outcome, band = "act", "high_act"
    elif effective_p <= hold_t:
        outcome, band = "hold", "low_hold"
    else:
        outcome, band = "escalate", "uncertain_escalate"

    return {
        "outcome": outcome,
        "probability": prob,
        "band": band,
        "act_threshold": act_t,
        "hold_threshold": hold_t,
        "margin": margin_val,
        "min_margin": min_m,
        "blind_half_cutoff_avoided": True,
    }


def _max_score_from_qspec(qspec: Mapping[str, Any] | None) -> float | None:
    if not isinstance(qspec, Mapping) or not isinstance(qspec.get("criteria"), Mapping):
        return None
    nums: list[float] = []
    for k in qspec["criteria"]:
        if isinstance(k, bool):
            continue
        try:
            v = float(k)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            nums.append(v)
    return max(nums) if nums else None


def _as_unit_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fv = float(val)
    return fv if math.isfinite(fv) and 0.0 <= fv <= 1.0 else None


def _extract_prob_and_margin(
    raw_answer: Any, qspec: Mapping[str, Any] | None
) -> tuple[float, float | None, bool]:
    """Extract (probability, margin, recognized) from a Noul/Choice/Score answer."""
    max_score = _max_score_from_qspec(qspec)

    def _from_probs(raw_vals: Sequence[Any]) -> tuple[float, float | None, bool]:
        if not raw_vals:
            return 0.5, None, False
        vals = [_as_unit_float(v) for v in raw_vals]
        if any(v is None for v in vals):
            return 0.5, None, False
        ranked = sorted((v for v in vals if v is not None), reverse=True)
        second = ranked[1] if len(ranked) > 1 else 0.0
        return ranked[0], max(0.0, min(1.0, ranked[0] - second)), True

    def _norm_score(val: Any) -> tuple[float, bool]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0.5, False
        fv = float(val)
        if not math.isfinite(fv):
            return 0.5, False
        if max_score is not None and max_score > 1.0:
            return (fv / max_score, True) if 0.0 <= fv <= max_score else (0.5, False)
        return (fv, True) if 0.0 <= fv <= 1.0 else (0.5, False)

    is_score_q = (
        isinstance(qspec, Mapping)
        and str(qspec.get("type", "")).strip().lower() == "score"
    )

    def _expected_score_from_probs(probs: Any) -> tuple[float, bool]:
        if isinstance(probs, Mapping) and probs:
            total_w = 0.0
            weighted = 0.0
            levels: list[float] = []
            for k, p in probs.items():
                fp = _as_unit_float(p)
                if fp is None:
                    return 0.5, False
                try:
                    lvl = float(k)
                except (TypeError, ValueError):
                    return 0.5, False
                if not math.isfinite(lvl):
                    return 0.5, False
                levels.append(lvl)
                weighted += lvl * fp
                total_w += fp
            if total_w <= 0.0:
                return 0.5, False
            expected = weighted / total_w
            denom = max_score if (max_score is not None and max_score > 0.0) else max(levels)
            if denom <= 0.0:
                return max(0.0, min(1.0, expected)), True
            return max(0.0, min(1.0, expected / denom)), True
        if isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)) and probs:
            vals = [_as_unit_float(v) for v in probs]
            if any(v is None for v in vals):
                return 0.5, False
            total_w = sum(v for v in vals if v is not None)
            if total_w <= 0.0:
                return 0.5, False
            expected = sum(i * v for i, v in enumerate(vals) if v is not None) / total_w
            denom = max_score if (max_score is not None and max_score > 0.0) else float(max(len(vals) - 1, 1))
            return max(0.0, min(1.0, expected / denom)), True
        return 0.5, False

    if isinstance(raw_answer, Mapping):
        for score_key in ("expected_score", "score"):
            if score_key in raw_answer:
                norm, ok = _norm_score(raw_answer[score_key])
                return norm, None, ok
        if "probabilities" in raw_answer:
            probs = raw_answer["probabilities"]
            if is_score_q:
                norm, ok = _expected_score_from_probs(probs)
                return norm, None, ok
            if isinstance(probs, Mapping) and probs:
                return _from_probs(list(probs.values()))
            if isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)) and probs:
                return _from_probs(probs)
            return 0.5, None, False
        for key in ("probability", "confidence"):
            if key in raw_answer:
                fp = _as_unit_float(raw_answer[key])
                return (fp, _as_unit_float(raw_answer.get("margin")), True) if fp is not None else (0.5, None, False)
        if "noul" in raw_answer:
            fv = _as_unit_float(raw_answer["noul"])
            return (fv, None, True) if fv is not None else (0.5, None, False)
        return 0.5, None, False

    if not isinstance(raw_answer, bool) and isinstance(raw_answer, (int, float)):
        norm, ok = _norm_score(raw_answer)
        return norm, None, ok
    return 0.5, None, False


def classify_jev_answers_three_outcome(
    answers: Mapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    min_margin: float = DEFAULT_MIN_CHOICE_MARGIN,
) -> dict[str, Any]:
    """Classify every answer in a Jev answer mapping into act / escalate / hold bands."""
    act_t, hold_t, min_m = _validate_three_outcome_thresholds(act_threshold, hold_threshold, min_margin)
    per_question: dict[str, dict[str, Any]] = {}
    escalated_qids: list[str] = []
    held_qids: list[str] = []
    acted_qids: list[str] = []

    for qid, raw_ans in answers.items():
        qid_str = str(qid)
        qspec: Mapping[str, Any] | None = None
        if isinstance(questions_map, Mapping):
            cand = questions_map.get(qid_str)
            if cand is None:
                cand = questions_map.get(qid)
            if isinstance(cand, Mapping):
                qspec = cand

        high_is_act = bool(qspec["high_is_act"]) if isinstance(qspec, Mapping) and "high_is_act" in qspec else True
        prob, margin, recognized = _extract_prob_and_margin(raw_ans, qspec)
        result = reduce_three_outcome_band(
            prob if recognized else 0.5,
            act_threshold=act_t,
            hold_threshold=hold_t,
            high_is_act=high_is_act,
            margin=margin if recognized else None,
            min_margin=min_m,
        )
        if not recognized and result["outcome"] != "escalate":
            result["outcome"], result["band"] = "escalate", "uncertain_escalate"

        per_question[qid_str] = result
        if result["outcome"] == "hold":
            held_qids.append(qid_str)
        elif result["outcome"] == "escalate":
            escalated_qids.append(qid_str)
        else:
            acted_qids.append(qid_str)

    decision = "hold" if held_qids else ("escalate" if (escalated_qids or not per_question) else "act")
    return {
        "decision": decision,
        "per_question": per_question,
        "escalated_qids": escalated_qids,
        "held_qids": held_qids,
        "acted_qids": acted_qids,
        "blind_half_cutoff_avoided": True,
    }


def _scrub_volatile_string(value: str) -> str:
    return _UUID_RE.sub("<UUID>", _ISO_TIMESTAMP_RE.sub("<TIMESTAMP>", value))


def strip_volatile_fields_for_cache(obj: Any) -> Any:
    """Recursively strip volatile clock/ID fields, timestamps, and UUIDs without mutating input."""
    if isinstance(obj, Mapping):
        return {
            k: strip_volatile_fields_for_cache(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and k.strip().lower() in _VOLATILE_CACHE_KEYS)
        }
    if isinstance(obj, list):
        return [strip_volatile_fields_for_cache(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(strip_volatile_fields_for_cache(item) for item in obj)
    return _scrub_volatile_string(obj) if isinstance(obj, str) else obj


def audit_pack_consequential(
    pack: Mapping[str, Any],
    *,
    subject_fn: Any = None,
) -> dict[str, Any]:
    """Run consequentiality/perturbation audit on a Jev pack via eval.perturbation_sweep."""
    from fractalpus.eval.perturbation_sweep import evaluate_pack_perturbation_contract

    return evaluate_pack_perturbation_contract(pack, subject_fn=subject_fn)
