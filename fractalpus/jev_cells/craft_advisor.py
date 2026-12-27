"""Jev 1.16.0 LTSafe Craft Advisor — pure Python 3.10+ stdlib.

Provides:
- Honest Jev 1.16.0 pricing estimation ($0.021/1M promo through 2026-12-31 UTC,
  $0.042/1M standard thereafter, $0 output).
- Static pack linting against the 9 documented Jev jaggedness failure modes.
- Exact cyclic Choice option permutation and de-biased probability-average reducer.
- Canonical Jev 1.16.0 pattern recommender + fail-open pack designer.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import os
import re
from typing import Any, Mapping, Sequence
from urllib import error as urllib_error
from urllib import request as urllib_request

JEV_1_16_MODEL = "jev-1.16.0"
JEV_1_16_PROMO_INPUT_USD_PER_1M = 0.021
JEV_1_16_STD_INPUT_USD_PER_1M = 0.042
JEV_1_16_OUTPUT_USD_PER_1M = 0.0
JEV_1_16_PROMO_END_UTC = "2026-12-31T23:59:59Z"

VALID_JEV_WIRE_TYPES = frozenset({"noul", "choice", "score", "box"})
STATE_ROT_WARN_BYTES = 32 * 1024
OPENROUTER_DESIGNER_MODEL = "deepseek/deepseek-v4.1-flash-1214"

_COUNTING_RE = re.compile(
    r"\b("
    r"how many|count the|total number of|number of items|character count|"
    r"calculate|compute the sum|add up|subtract|multiply|divide|percentage of|"
    r"hex color|rgb\(|#[0-9a-f]{6}\b|euclidean distance|pixel distance"
    r")\b",
    re.IGNORECASE,
)

_DATE_COMPARE_RE = re.compile(
    r"\b("
    r"before or after|which date is (earlier|later|newer|older)|"
    r"days between|months between|years between|older than \d+ days|"
    r"expired before|date arithmetic|chronological order|compare dates"
    r")\b",
    re.IGNORECASE,
)

_INVERTED_NOUL_RE = re.compile(
    r"\b("
    r"true\s*(=|->|means|maps to)\s*['\"]?no\b|"
    r"answer true if (it is )?(not|absent|missing|invalid|false)|"
    r"return true when (there is )?no\b"
    r")",
    re.IGNORECASE,
)

_GENERATIVE_PHRASE_RE = re.compile(
    r"\b("
    r"write a (summary|paragraph|essay|report|email|function|script)|"
    r"generate (text|prose|code|a response|a summary)|"
    r"explain in your own words|compose a|draft a|free-form (text|answer|response)"
    r")\b",
    re.IGNORECASE,
)

_DEPRECATED_MODEL_RE = re.compile(r"\bjev-1\.(1[0-5]|[0-9])(\.\d+)?\b", re.IGNORECASE)


def _parse_utc(now_utc: datetime | str | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None:
            return now_utc.replace(tzinfo=timezone.utc)
        return now_utc.astimezone(timezone.utc)
    raw = now_utc.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def estimate_jev116_cost_usd(
    input_tokens: int,
    *,
    now_utc: datetime | str | None = None,
) -> float:
    """Estimate Jev 1.16.0 input cost in USD (output tokens are always $0)."""
    if input_tokens < 0:
        raise ValueError("input_tokens must be >= 0")
    ts = _parse_utc(now_utc)
    promo_end = _parse_utc(JEV_1_16_PROMO_END_UTC)
    rate = (
        JEV_1_16_PROMO_INPUT_USD_PER_1M
        if ts <= promo_end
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
    promo_end = _parse_utc(JEV_1_16_PROMO_END_UTC)
    is_promo = ts <= promo_end
    rate = JEV_1_16_PROMO_INPUT_USD_PER_1M if is_promo else JEV_1_16_STD_INPUT_USD_PER_1M
    cost = estimate_jev116_cost_usd(input_tokens, now_utc=ts)
    return {
        "model": JEV_1_16_MODEL,
        "input_tokens": input_tokens,
        "tier": "promo" if is_promo else "standard",
        "rate_usd_per_1m": rate,
        "output_usd_per_1m": JEV_1_16_OUTPUT_USD_PER_1M,
        "promo_end_utc": JEV_1_16_PROMO_END_UTC,
        "evaluated_at_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "estimated_usd": cost,
    }


def _iter_questions(pack: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    questions = pack.get("questions")
    if isinstance(questions, Mapping):
        return [
            (str(qid), qspec)
            for qid, qspec in questions.items()
            if isinstance(qspec, Mapping)
        ]
    if isinstance(questions, Sequence) and not isinstance(questions, (str, bytes)):
        out: list[tuple[str, Mapping[str, Any]]] = []
        for idx, item in enumerate(questions):
            if isinstance(item, Mapping):
                qid = str(item.get("id") or item.get("name") or f"q{idx}")
                out.append((qid, item))
        return out
    if any(k in pack for k in ("instructions", "criteria", "wire_type", "type")):
        return [(str(pack.get("id") or "root"), pack)]
    return []


def _stringify_field(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _check_inverted_noul(qspec: Mapping[str, Any]) -> bool:
    instructions = _stringify_field(qspec.get("instructions"))
    if _INVERTED_NOUL_RE.search(instructions):
        return True
    criteria = qspec.get("criteria")
    if isinstance(criteria, Mapping):
        true_val = criteria.get("true") or criteria.get(True)
        if isinstance(true_val, str) and re.match(
            r"^\s*(no\b|not\b|false\b|absent\b|missing\b|none\b)",
            true_val,
            re.IGNORECASE,
        ):
            return True
    elif isinstance(criteria, str) and _INVERTED_NOUL_RE.search(criteria):
        return True
    return False


def lint_jev_pack(pack: Mapping[str, Any]) -> dict[str, Any]:
    """Lint a Jev pack dict for all major Jev 1.16.0 jaggedness traps."""
    findings: list[dict[str, Any]] = []

    def add_finding(
        code: str,
        severity: str,
        failure_mode: int | None,
        location: str,
        message: str,
        remediation: str,
    ) -> None:
        findings.append(
            {
                "code": code,
                "severity": severity,
                "failure_mode": failure_mode,
                "location": location,
                "message": message,
                "remediation": remediation,
            }
        )

    # 7. Deprecated model pinning advisory
    model = str(pack.get("model") or "").strip()
    if model and _DEPRECATED_MODEL_RE.search(model):
        add_finding(
            code="deprecated_model_pin",
            severity="advisory",
            failure_mode=None,
            location="model",
            message=f"Pack pins older model '{model}' instead of '{JEV_1_16_MODEL}' LTSafe.",
            remediation=f"Upgrade model to '{JEV_1_16_MODEL}' (LTSafe through 2028-12-16).",
        )

    # 4. Oversized state (> 32 KB) context rot warning (Failure Mode #5)
    if "state" in pack and pack["state"] is not None:
        state_bytes = len(
            json.dumps(pack["state"], ensure_ascii=False).encode("utf-8")
        )
        if state_bytes > STATE_ROT_WARN_BYTES:
            add_finding(
                code="oversized_state",
                severity="warning",
                failure_mode=5,
                location="state",
                message=(
                    f"Serialized state is {state_bytes} bytes (> {STATE_ROT_WARN_BYTES} bytes), "
                    "risking context rot from irrelevant distractors."
                ),
                remediation="Pre-filter and crop state in deterministic code before calling Jev.",
            )

    for qid, qspec in _iter_questions(pack):
        loc = f"questions.{qid}"
        wire_type = str(qspec.get("wire_type") or qspec.get("type") or "").strip().lower()
        instructions_text = _stringify_field(qspec.get("instructions"))
        criteria_text = _stringify_field(qspec.get("criteria"))
        combined_text = f"{instructions_text}\n{criteria_text}"

        # 5. Open-ended generation / invalid wire_type (Failure Mode #9)
        if wire_type and wire_type not in VALID_JEV_WIRE_TYPES:
            add_finding(
                code="invalid_wire_type",
                severity="error",
                failure_mode=9,
                location=loc,
                message=(
                    f"Unsupported wire_type '{wire_type}'. Jev only supports "
                    f"{sorted(VALID_JEV_WIRE_TYPES)}."
                ),
                remediation="Use noul, choice, score, or box; move text generation to an LLM.",
            )
        if _GENERATIVE_PHRASE_RE.search(instructions_text):
            add_finding(
                code="open_ended_generation",
                severity="error",
                failure_mode=9,
                location=loc,
                message="Instructions request open-ended text generation from Jev.",
                remediation="LLM proposes candidates -> Jev judges (noul/choice/score/box) -> code verifies.",
            )

        # 1. Counting / arithmetic / hex / RGB proximity (Failure Mode #2)
        if _COUNTING_RE.search(instructions_text):
            add_finding(
                code="counting_or_arithmetic",
                severity="warning",
                failure_mode=2,
                location=loc,
                message="Instructions ask Jev to count, compute arithmetic, or compare numeric/RGB values.",
                remediation=(
                    "Count and compute in code. For semantic counts, use single-request Noul fan-out "
                    "and sum probabilities in Python/Blood."
                ),
            )

        # 2. Date ordering / arithmetic (Failure Mode #3)
        if _DATE_COMPARE_RE.search(combined_text):
            add_finding(
                code="date_comparison",
                severity="warning",
                failure_mode=3,
                location=loc,
                message="Question asks Jev to order or perform arithmetic on dates/times.",
                remediation="Extract date components with closed-set Choice questions and compare in code.",
            )

        # 3. Negative / inverted Noul criteria (Failure Mode #7)
        if (wire_type == "noul" or not wire_type) and _check_inverted_noul(qspec):
            add_finding(
                code="inverted_noul",
                severity="warning",
                failure_mode=7,
                location=loc,
                message="Noul question maps true to a negative/absent outcome, hurting calibration.",
                remediation="Rephrase so true = yes / present and criteria directly extend instructions.",
            )

        # 6. Un-permuted Choice order bias advisory (Failure Mode #8)
        if wire_type == "choice":
            criteria = qspec.get("criteria")
            option_count = len(criteria) if isinstance(criteria, (Mapping, list, tuple)) else 0
            is_permuted = bool(qspec.get("permuted") or qspec.get("order_invariant"))
            if option_count >= 3 and not is_permuted:
                add_finding(
                    code="unpermuted_choice_order_bias",
                    severity="advisory",
                    failure_mode=8,
                    location=loc,
                    message=(
                        f"Choice question has {option_count} options without cyclic permutation enabled."
                    ),
                    remediation=(
                        "Use permute_choice_options() + reduce_permuted_choice() to eliminate "
                        "earlier-option order bias."
                    ),
                )

    error_count = sum(1 for f in findings if f["severity"] == "error")
    warning_count = sum(1 for f in findings if f["severity"] == "warning")
    advisory_count = sum(1 for f in findings if f["severity"] == "advisory")
    return {
        "ok": error_count == 0 and warning_count == 0,
        "model": model or JEV_1_16_MODEL,
        "error_count": error_count,
        "warning_count": warning_count,
        "advisory_count": advisory_count,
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
        n = len(items)
        if n == 0:
            raise ValueError("Choice question criteria must contain at least one option")
        shift_list = list(range(n)) if shifts is None else [int(s) % n for s in shifts]
        variants: list[dict[str, Any]] = []
        for shift in shift_list:
            rotated = items[shift:] + items[:shift]
            variant = dict(question)
            variant["criteria"] = OrderedDict(rotated)
            variant["_permutation_meta"] = {
                "shift": shift,
                "option_order": [k for k, _ in rotated],
            }
            variants.append(variant)
        return variants

    options = question.get("options")
    if isinstance(options, Sequence) and not isinstance(options, (str, bytes)):
        opt_list = list(options)
        n = len(opt_list)
        if n == 0:
            raise ValueError("Choice question options must contain at least one option")
        shift_list = list(range(n)) if shifts is None else [int(s) % n for s in shifts]
        variants = []
        for shift in shift_list:
            rotated_opts = opt_list[shift:] + opt_list[:shift]
            variant = dict(question)
            variant["options"] = rotated_opts
            variant["_permutation_meta"] = {
                "shift": shift,
                "option_order": list(rotated_opts),
            }
            variants.append(variant)
        return variants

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

    mean_probs = {
        opt: round(totals[opt] / counts[opt], 6)
        for opt in sorted(totals.keys())
    }
    ranked = sorted(mean_probs.items(), key=lambda kv: (-kv[1], kv[0]))
    winner, top_prob = ranked[0]
    runner_up_prob = ranked[1][1] if len(ranked) > 1 else 0.0
    agreement = sum(1 for c in per_view_choices if c == winner) / len(per_view_choices)

    return {
        "choice": winner,
        "mean_probabilities": mean_probs,
        "max_probability": top_prob,
        "margin": round(top_prob - runner_up_prob, 6),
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


def recommend_jev_pattern(task_description: str) -> dict[str, Any]:
    """Match canonical Jev 1.16.0 patterns for a natural-language task description."""
    text = task_description.strip().lower()
    scored: list[tuple[int, dict[str, Any]]] = []
    for pattern in _PATTERN_CATALOG:
        hits = sum(1 for kw in pattern["keywords"] if kw in text)
        scored.append((hits, pattern))
    scored.sort(key=lambda item: (-item[0], item[1]["id"]))
    matched = [
        {
            "id": p["id"],
            "title": p["title"],
            "score": score,
            "primitives": list(p["primitives"]),
            "summary": p["summary"],
            "pitfall_guard": p["pitfall_guard"],
            "docs_ref": p["docs_ref"],
        }
        for score, p in scored
        if score > 0
    ]
    if not matched:
        default = _PATTERN_CATALOG[3]  # llm_propose_jev_judge_code_count
        matched = [
            {
                "id": default["id"],
                "title": default["title"],
                "score": 0,
                "primitives": list(default["primitives"]),
                "summary": default["summary"],
                "pitfall_guard": default["pitfall_guard"],
                "docs_ref": default["docs_ref"],
            }
        ]
    return {
        "task": task_description,
        "recommended": matched[0],
        "matches": matched,
        "all_patterns": [p["id"] for p in _PATTERN_CATALOG],
    }


def _deterministic_starter_pack(prompt: str, rec: Mapping[str, Any]) -> dict[str, Any]:
    top_id = str(rec["recommended"]["id"])
    clean_prompt = prompt.strip() or "Evaluate the provided state against explicit criteria."
    questions: dict[str, Any] = {
        "target_present": {
            "type": "noul",
            "instructions": f"Does the state clearly satisfy the primary condition for: {clean_prompt}?",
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
            "instructions": f"Select the single best matching category for: {clean_prompt}",
            "criteria": {
                "match_high": "Direct, unambiguous match supported by state.",
                "match_partial": "Partial or borderline match requiring human review.",
                "no_match": "Clearly does not match.",
            },
        }
    else:
        questions["quality_score"] = {
            "type": "score",
            "instructions": f"Rate how strongly the state satisfies: {clean_prompt}",
            "criteria": {
                "0": "Does not satisfy at all.",
                "1": "Partially satisfies with major gaps.",
                "2": "Fully and unambiguously satisfies.",
            },
        }
    return {
        "model": JEV_1_16_MODEL,
        "state": {"context": "<insert pre-filtered state here>"},
        "questions": questions,
    }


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
        }
        req = urllib_request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            pack = json.loads(content)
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
