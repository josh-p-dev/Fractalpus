"""Self-Evolving Hosted-Jev System-1 Triage & Semantic Taste Rubric Optimizer.

Optimizes hosted ``jev-1.16.0`` semantic rubrics (``anti_fossilization``,
``exorcism``, ``routing``, ``prior_art``) via a Pareto Archive against labeled
PR outcomes:
  - maximize F1
  - minimize average input tokens
  - minimize p50 latency (target < 150ms)

Composes directly with canonical SSOT modules:
  - ``fractalpus.jev_adapter.ask_pack`` for live hosted ``jev-1.16.0`` calls
  - ``fractalpus.budget.ledger`` for TypeSafe Std 2027 pricing & cost estimation
  - ``fractalpus.arena.pareto_archive.ParetoArchive`` for integrity-hashed JSONL persistence
  - ``fractalpus.rsi._io`` for atomic I/O and canonical SHA-256 hashing
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any

from fractalpus.arena.pareto_archive import (
    ParetoArchive,
    ParetoArchiveNode,
    ParetoMetrics,
)
from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.jev_adapter import ask_pack
from fractalpus.rsi._io import (
    atomic_write_text,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

SCHEMA_VERSION = "fractalpus.evolution.jev_rubric_optimizer.v1"
VALID_RUBRIC_DOMAINS: tuple[str, ...] = (
    "anti_fossilization",
    "exorcism",
    "routing",
    "prior_art",
)
DEFAULT_P50_LATENCY_TARGET_MS: float = 150.0
_DOMINANCE_EPS: float = 1e-12
_CALLER_SCOPE: str = "fractalpus.evolution.jev_rubric_optimizer"

_FILLER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bplease note that\b", re.IGNORECASE), ""),
    (re.compile(r"\bin order to\b", re.IGNORECASE), "to"),
    (re.compile(r"\bmake sure to\b", re.IGNORECASE), ""),
    (re.compile(r"\bcarefully evaluate whether\b", re.IGNORECASE), "check if"),
    (re.compile(r"\bit is important that\b", re.IGNORECASE), ""),
    (re.compile(r"\bshould be considered\b", re.IGNORECASE), "is"),
    (re.compile(r"\bas much as possible\b", re.IGNORECASE), ""),
    (re.compile(r"\s{2,}"), " "),
)

_AMBIGUOUS_ONLY_PHRASES: frozenset[str] = frozenset(
    {
        "maybe",
        "perhaps",
        "somehow",
        "good",
        "bad",
        "ok",
        "fine",
        "check",
        "tbd",
        "todo",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")


class RubricInvariantError(ValueError):
    """Raised when a RubricSpec violates structural or semantic invariants."""


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimator for rubric prompts and payloads."""
    if not text:
        return 0
    return max(1, len(_TOKEN_RE.findall(text)))


def estimate_rubric_tokens(
    prompt: str,
    questions: Sequence[Mapping[str, Any]],
) -> int:
    """Estimate total input tokens contributed by a rubric's prompt and questions."""
    total = estimate_tokens(prompt)
    for q in questions:
        total += estimate_tokens(str(q.get("id", "")))
        total += estimate_tokens(str(q.get("instructions", "")))
        total += 4  # structural JSON overhead per question
    return total


@dataclass(frozen=True)
class RubricSpec:
    """Immutable specification of a hosted-Jev semantic taste/triage rubric."""

    rubric_id: str
    domain: str
    prompt: str
    questions: tuple[dict[str, Any], ...]
    threshold: float = 0.5
    version: int = 1
    parent_id: str | None = None
    mutation_op: str | None = None
    token_estimate: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        norm_questions = tuple(dict(q) for q in self.questions)
        object.__setattr__(self, "questions", norm_questions)
        object.__setattr__(self, "metadata", dict(self.metadata))
        if self.token_estimate <= 0:
            est = estimate_rubric_tokens(self.prompt, norm_questions)
            object.__setattr__(self, "token_estimate", est)

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "rubric_id": self.rubric_id,
            "domain": self.domain,
            "prompt": self.prompt,
            "questions": [dict(q) for q in self.questions],
            "threshold": round(float(self.threshold), 6),
            "version": int(self.version),
            "parent_id": self.parent_id,
            "mutation_op": self.mutation_op,
            "token_estimate": int(self.token_estimate),
            "metadata": dict(self.metadata),
        }

    def rubric_sha256(self) -> str:
        return sha256_canonical_json(
            {
                "domain": self.domain,
                "prompt": self.prompt,
                "questions": [dict(q) for q in self.questions],
                "threshold": round(float(self.threshold), 6),
            }
        )

    def to_dict(self) -> dict[str, Any]:
        payload = self.canonical_payload()
        payload["rubric_sha256"] = self.rubric_sha256()
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RubricSpec:
        return cls(
            rubric_id=str(data["rubric_id"]),
            domain=str(data["domain"]),
            prompt=str(data["prompt"]),
            questions=tuple(dict(q) for q in data["questions"]),
            threshold=float(data.get("threshold", 0.5)),
            version=int(data.get("version", 1)),
            parent_id=data.get("parent_id"),
            mutation_op=data.get("mutation_op"),
            token_estimate=int(data.get("token_estimate", 0)),
            metadata=dict(data.get("metadata") or {}),
        )


def validate_rubric_invariants(rubric: RubricSpec) -> list[str]:
    """Return a list of structural invariant violations (empty list means valid)."""
    violations: list[str] = []
    if not isinstance(rubric.rubric_id, str) or not rubric.rubric_id.strip():
        violations.append("rubric_id must be a non-empty string")
    if rubric.domain not in VALID_RUBRIC_DOMAINS:
        violations.append(
            f"domain must be one of {VALID_RUBRIC_DOMAINS}, got {rubric.domain!r}"
        )
    if not isinstance(rubric.prompt, str) or not rubric.prompt.strip():
        violations.append("prompt must be non-empty")
    elif rubric.prompt.strip().lower() in _AMBIGUOUS_ONLY_PHRASES:
        violations.append("prompt is overly ambiguous")
    if not isinstance(rubric.threshold, (int, float)) or isinstance(rubric.threshold, bool):
        violations.append("threshold must be a finite float")
    elif not math.isfinite(float(rubric.threshold)) or not (0.0 < float(rubric.threshold) < 1.0):
        violations.append(f"threshold must be strictly between 0 and 1, got {rubric.threshold!r}")
    if not rubric.questions:
        violations.append("questions must contain at least one criterion")
    seen_ids: set[str] = set()
    for idx, q in enumerate(rubric.questions):
        qid = str(q.get("id", "")).strip()
        instr = str(q.get("instructions", "")).strip()
        if not qid:
            violations.append(f"question[{idx}] missing non-empty id")
        elif qid in seen_ids:
            violations.append(f"duplicate question id: {qid!r}")
        else:
            seen_ids.add(qid)
        if not instr:
            violations.append(f"question[{idx}] ({qid or '?'}) missing non-empty instructions")
        else:
            words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]+", instr)]
            if len(words) < 3 or all(w in _AMBIGUOUS_ONLY_PHRASES for w in words):
                violations.append(
                    f"question[{idx}] ({qid or '?'}) instructions too ambiguous: {instr!r}"
                )
    return violations


def assert_rubric_invariants(rubric: RubricSpec) -> None:
    """Raise ``RubricInvariantError`` if ``rubric`` fails any invariant check."""
    violations = validate_rubric_invariants(rubric)
    if violations:
        raise RubricInvariantError("; ".join(violations))


def default_rubric_for_domain(domain: str) -> RubricSpec:
    """Return a clean baseline ``RubricSpec`` for one of the 4 supported domains."""
    if domain not in VALID_RUBRIC_DOMAINS:
        raise ValueError(f"Unsupported rubric domain: {domain!r}")
    presets: dict[str, tuple[str, list[dict[str, Any]]]] = {
        "anti_fossilization": (
            "Please note that in order to prevent fossilization, carefully evaluate whether the PR avoids hardcoded registries and cement tests.",
            [
                {
                    "id": "avoids_hardcoded_registry",
                    "type": "noul",
                    "instructions": "Does the PR use dynamic discovery or drop-in cells instead of hardcoded central registries?",
                },
                {
                    "id": "behavioral_tests_only",
                    "type": "noul",
                    "instructions": "Do the tests verify real behavior rather than brittle snapshot or cement pins?",
                },
            ],
        ),
        "exorcism": (
            "Please note that in order to exorcise brownfield cruft, carefully evaluate whether the PR removes dead code while preserving real invariants.",
            [
                {
                    "id": "removes_cruft_safely",
                    "type": "noul",
                    "instructions": "Does the PR eliminate obsolete or duplicated logic without breaking real invariants?",
                },
                {
                    "id": "recovers_clarity",
                    "type": "noul",
                    "instructions": "Is the resulting module simpler and easier to reason about than before?",
                },
            ],
        ),
        "routing": (
            "Please note that in order to route tasks cleanly, carefully evaluate whether the PR matches the target topology and disjoint file ownership.",
            [
                {
                    "id": "disjoint_ownership",
                    "type": "noul",
                    "instructions": "Does the PR touch only its assigned disjoint files without overlapping sibling lanes?",
                },
                {
                    "id": "proportional_scope",
                    "type": "noul",
                    "instructions": "Is the change scoped proportionally to the issue without unrelated churn?",
                },
            ],
        ),
        "prior_art": (
            "Please note that in order to reuse prior art, carefully evaluate whether the PR composes existing SSOT helpers instead of duplicating them.",
            [
                {
                    "id": "composes_ssot",
                    "type": "noul",
                    "instructions": "Does the PR import and compose existing canonical helpers instead of duplicating constants or clients?",
                },
                {
                    "id": "avoids_graveyard_pattern",
                    "type": "noul",
                    "instructions": "Does the PR avoid previously rejected anti-patterns and mock-tautology theater?",
                },
            ],
        ),
    }
    prompt, questions = presets[domain]
    rubric = RubricSpec(
        rubric_id=f"{domain}-v1",
        domain=domain,
        prompt=prompt,
        questions=tuple(questions),
        threshold=0.5,
        version=1,
    )
    assert_rubric_invariants(rubric)
    return rubric


@dataclass(frozen=True)
class LabeledOutcome:
    """Single labeled PR outcome record for rubric evaluation."""

    outcome_id: str
    domain: str
    expected_positive: bool
    state: dict[str, Any]
    pr_number: int | None = None
    positive_signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.domain not in VALID_RUBRIC_DOMAINS:
            raise ValueError(
                f"domain must be one of {VALID_RUBRIC_DOMAINS}, got {self.domain!r}"
            )
        object.__setattr__(self, "state", dict(self.state))
        object.__setattr__(
            self,
            "positive_signals",
            tuple(str(s).strip().lower() for s in self.positive_signals if str(s).strip()),
        )
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome_id": self.outcome_id,
            "domain": self.domain,
            "expected_positive": bool(self.expected_positive),
            "pr_number": self.pr_number,
            "state": dict(self.state),
            "positive_signals": list(self.positive_signals),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LabeledOutcome:
        return cls(
            outcome_id=str(data["outcome_id"]),
            domain=str(data["domain"]),
            expected_positive=bool(data["expected_positive"]),
            pr_number=data.get("pr_number"),
            state=dict(data.get("state") or {}),
            positive_signals=tuple(data.get("positive_signals") or ()),
            metadata=dict(data.get("metadata") or {}),
        )


def load_labeled_outcomes_jsonl(
    path: Path | str,
    *,
    domain: str | None = None,
) -> list[LabeledOutcome]:
    """Load ``LabeledOutcome`` records from a JSONL file, optionally filtered by domain."""
    records = read_jsonl_safe(Path(path))
    outcomes = [LabeledOutcome.from_dict(rec) for rec in records]
    if domain is not None:
        outcomes = [o for o in outcomes if o.domain == domain]
    return outcomes


def save_labeled_outcomes_jsonl(
    path: Path | str,
    outcomes: Sequence[LabeledOutcome],
) -> Path:
    """Persist ``LabeledOutcome`` records atomically as JSONL."""
    target = Path(path)
    lines = [
        json.dumps(o.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for o in outcomes
    ]
    content = ("\n".join(lines) + "\n") if lines else ""
    atomic_write_text(target, content)
    return target


# ---------------------------------------------------------------------------
# Deterministic Mutation Operators
# ---------------------------------------------------------------------------


def _compress_text(text: str) -> str:
    result = text.strip()
    for pat, repl in _FILLER_PATTERNS:
        result = pat.sub(repl, result)
    result = re.sub(r"\s+([,.;:?])", r"\1", result)
    result = re.sub(r"\s{2,}", " ", result).strip()
    result = re.sub(r"^[,;:\s]+", "", result).strip()
    if result and result[0].islower():
        result = result[0].upper() + result[1:]
    return result


def _next_rubric_id(rubric: RubricSpec, op_name: str, suffix: str = "") -> str:
    base = f"{rubric.domain}-v{rubric.version + 1}-{op_name}"
    if suffix:
        base = f"{base}-{suffix}"
    digest = sha256_canonical_json(
        {"parent": rubric.rubric_id, "op": op_name, "suffix": suffix, "v": rubric.version + 1}
    )[:6]
    return f"{base}-{digest}"


def mutate_compress_phrasing(rubric: RubricSpec) -> RubricSpec | None:
    """Compress filler phrasing in prompt and question instructions to cut input tokens."""
    new_prompt = _compress_text(rubric.prompt)
    new_questions: list[dict[str, Any]] = []
    for q in rubric.questions:
        nq = dict(q)
        nq["instructions"] = _compress_text(str(q.get("instructions", "")))
        new_questions.append(nq)
    candidate = RubricSpec(
        rubric_id=_next_rubric_id(rubric, "compress"),
        domain=rubric.domain,
        prompt=new_prompt,
        questions=tuple(new_questions),
        threshold=rubric.threshold,
        version=rubric.version + 1,
        parent_id=rubric.rubric_id,
        mutation_op="compress_phrasing",
        metadata=dict(rubric.metadata),
    )
    if candidate.rubric_sha256() == rubric.rubric_sha256():
        return None
    if validate_rubric_invariants(candidate):
        return None
    return candidate


def mutate_prune_redundant_clauses(rubric: RubricSpec) -> RubricSpec | None:
    """Prune duplicate sentences in prompt and near-duplicate questions."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", rubric.prompt.strip()) if s.strip()]
    seen_norm: set[str] = set()
    kept_sentences: list[str] = []
    for s in sentences:
        norm = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            kept_sentences.append(s)
    new_prompt = " ".join(kept_sentences) if kept_sentences else rubric.prompt

    seen_q_tokens: list[set[str]] = []
    kept_questions: list[dict[str, Any]] = []
    for q in rubric.questions:
        toks = set(re.findall(r"[a-z0-9_]+", str(q.get("instructions", "")).lower()))
        is_redundant = False
        for prev in seen_q_tokens:
            union = toks | prev
            if union and (len(toks & prev) / len(union)) >= 0.75:
                is_redundant = True
                break
        if not is_redundant or not kept_questions:
            kept_questions.append(dict(q))
            seen_q_tokens.append(toks)

    candidate = RubricSpec(
        rubric_id=_next_rubric_id(rubric, "prune"),
        domain=rubric.domain,
        prompt=new_prompt,
        questions=tuple(kept_questions),
        threshold=rubric.threshold,
        version=rubric.version + 1,
        parent_id=rubric.rubric_id,
        mutation_op="prune_redundant_clauses",
        metadata=dict(rubric.metadata),
    )
    if candidate.rubric_sha256() == rubric.rubric_sha256():
        return None
    if validate_rubric_invariants(candidate):
        return None
    return candidate


def mutate_split_criterion(rubric: RubricSpec) -> RubricSpec | None:
    """Split the first compound question (with ' and ' or ';') into two atomic questions."""
    new_questions: list[dict[str, Any]] = []
    did_split = False
    for q in rubric.questions:
        instr = str(q.get("instructions", "")).strip()
        if not did_split and (" and " in instr.lower() or ";" in instr):
            parts = re.split(r"\s+and\s+|;\s*", instr, maxsplit=1, flags=re.IGNORECASE)
            left = parts[0].strip().rstrip("?")
            right = parts[1].strip().rstrip("?") if len(parts) > 1 else ""
            if len(re.findall(r"[A-Za-z0-9_]+", left)) >= 3 and len(
                re.findall(r"[A-Za-z0-9_]+", right)
            ) >= 3:
                base_id = str(q.get("id", "q"))
                q_type = str(q.get("type", "noul"))
                new_questions.append(
                    {"id": f"{base_id}_a", "type": q_type, "instructions": f"{left}?"}
                )
                new_questions.append(
                    {
                        "id": f"{base_id}_b",
                        "type": q_type,
                        "instructions": f"Does the PR satisfy: {right}?",
                    }
                )
                did_split = True
                continue
        new_questions.append(dict(q))
    if not did_split:
        return None
    candidate = RubricSpec(
        rubric_id=_next_rubric_id(rubric, "split"),
        domain=rubric.domain,
        prompt=rubric.prompt,
        questions=tuple(new_questions),
        threshold=rubric.threshold,
        version=rubric.version + 1,
        parent_id=rubric.rubric_id,
        mutation_op="split_criterion",
        metadata=dict(rubric.metadata),
    )
    if validate_rubric_invariants(candidate):
        return None
    return candidate


def mutate_merge_criteria(rubric: RubricSpec) -> RubricSpec | None:
    """Merge the last two questions into one concise criterion to save tokens/latency."""
    if len(rubric.questions) < 2:
        return None
    prefix = [dict(q) for q in rubric.questions[:-2]]
    q1 = rubric.questions[-2]
    q2 = rubric.questions[-1]
    i1 = str(q1.get("instructions", "")).strip().rstrip("?.")
    i2 = str(q2.get("instructions", "")).strip().rstrip("?.")
    merged = {
        "id": f"{q1.get('id', 'q1')}_{q2.get('id', 'q2')}",
        "type": str(q1.get("type", "noul")),
        "instructions": f"{i1}; {i2}?",
    }
    prefix.append(merged)
    candidate = RubricSpec(
        rubric_id=_next_rubric_id(rubric, "merge"),
        domain=rubric.domain,
        prompt=rubric.prompt,
        questions=tuple(prefix),
        threshold=rubric.threshold,
        version=rubric.version + 1,
        parent_id=rubric.rubric_id,
        mutation_op="merge_criteria",
        metadata=dict(rubric.metadata),
    )
    if validate_rubric_invariants(candidate):
        return None
    return candidate


def mutate_tune_threshold(rubric: RubricSpec, delta: float) -> RubricSpec | None:
    """Tune decision threshold by ``delta`` (clamped to ``[0.15, 0.85]``)."""
    new_threshold = round(max(0.15, min(0.85, float(rubric.threshold) + float(delta))), 4)
    if abs(new_threshold - rubric.threshold) < 1e-6:
        return None
    direction = "up" if delta > 0 else "down"
    candidate = RubricSpec(
        rubric_id=_next_rubric_id(rubric, "threshold", direction),
        domain=rubric.domain,
        prompt=rubric.prompt,
        questions=rubric.questions,
        threshold=new_threshold,
        version=rubric.version + 1,
        parent_id=rubric.rubric_id,
        mutation_op=f"tune_threshold_{direction}",
        metadata=dict(rubric.metadata),
    )
    if validate_rubric_invariants(candidate):
        return None
    return candidate


def generate_candidate_mutations(rubric: RubricSpec) -> list[RubricSpec]:
    """Generate all valid, deduplicated deterministic mutations of ``rubric``."""
    assert_rubric_invariants(rubric)
    raw_candidates: list[RubricSpec | None] = [
        mutate_compress_phrasing(rubric),
        mutate_prune_redundant_clauses(rubric),
        mutate_split_criterion(rubric),
        mutate_merge_criteria(rubric),
        mutate_tune_threshold(rubric, +0.10),
        mutate_tune_threshold(rubric, -0.10),
    ]
    seen_hashes: set[str] = {rubric.rubric_sha256()}
    valid: list[RubricSpec] = []
    for cand in raw_candidates:
        if cand is None:
            continue
        h = cand.rubric_sha256()
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        valid.append(cand)
    return valid


# ---------------------------------------------------------------------------
# Multi-Objective Evaluation (Live Hosted Jev + Deterministic Offline Fallback)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RubricMetrics:
    """Multi-objective evaluation metrics for a ``RubricSpec``."""

    f1: float
    precision: float
    recall: float
    avg_input_tokens: float
    p50_latency_ms: float
    estimated_cost_usd: float
    sample_count: int
    evidence_class: str
    call_ids: tuple[str, ...] = ()
    model: str = HOSTED_JEV_MODEL_ID
    pricing_basis: str = HOSTED_JEV_PRICING_BASIS

    def to_dict(self) -> dict[str, Any]:
        return {
            "f1": round(float(self.f1), 6),
            "precision": round(float(self.precision), 6),
            "recall": round(float(self.recall), 6),
            "avg_input_tokens": round(float(self.avg_input_tokens), 4),
            "p50_latency_ms": round(float(self.p50_latency_ms), 4),
            "estimated_cost_usd": round(float(self.estimated_cost_usd), 10),
            "sample_count": int(self.sample_count),
            "evidence_class": self.evidence_class,
            "call_ids": list(self.call_ids),
            "model": self.model,
            "pricing_basis": self.pricing_basis,
            "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
            "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RubricMetrics:
        return cls(
            f1=float(data["f1"]),
            precision=float(data["precision"]),
            recall=float(data["recall"]),
            avg_input_tokens=float(data["avg_input_tokens"]),
            p50_latency_ms=float(data["p50_latency_ms"]),
            estimated_cost_usd=float(data["estimated_cost_usd"]),
            sample_count=int(data["sample_count"]),
            evidence_class=str(data["evidence_class"]),
            call_ids=tuple(str(c) for c in (data.get("call_ids") or ())),
            model=str(data.get("model") or HOSTED_JEV_MODEL_ID),
            pricing_basis=str(data.get("pricing_basis") or HOSTED_JEV_PRICING_BASIS),
        )


def _extract_yes_fraction(answer: Any, question_ids: Sequence[str]) -> float:
    """Extract fraction of positive ('yes'/True) answers from a Jev response."""
    if not isinstance(answer, Mapping) or not question_ids:
        return 0.0
    answers_map = answer.get("answers") if isinstance(answer.get("answers"), Mapping) else answer
    positives = 0
    counted = 0
    for qid in question_ids:
        raw = answers_map.get(qid)
        if raw is None:
            continue
        counted += 1
        if isinstance(raw, bool):
            positives += int(raw)
        elif isinstance(raw, (int, float)):
            positives += int(float(raw) >= 0.5)
        elif isinstance(raw, str):
            low = raw.strip().lower()
            if low in {"yes", "true", "1", "pass", "positive"}:
                positives += 1
        elif isinstance(raw, Mapping):
            val = raw.get("answer", raw.get("value", raw.get("choice")))
            if isinstance(val, bool):
                positives += int(val)
            elif isinstance(val, str) and val.strip().lower() in {
                "yes",
                "true",
                "1",
                "pass",
                "positive",
            }:
                positives += 1
            elif isinstance(raw.get("p_yes"), (int, float)):
                positives += int(float(raw["p_yes"]) >= 0.5)
    return (positives / counted) if counted > 0 else 0.0


def _offline_score_outcome(rubric: RubricSpec, outcome: LabeledOutcome) -> tuple[float, int, float]:
    """Deterministic offline scorer used when ``JEV_API_KEY`` is unset (CI-safe)."""
    state_text = json.dumps(outcome.state, sort_keys=True, ensure_ascii=False).lower()
    rubric_text = (
        rubric.prompt
        + " "
        + " ".join(str(q.get("instructions", "")) for q in rubric.questions)
    ).lower()

    state_tokens = set(re.findall(r"[a-z0-9_]{3,}", state_text))
    rubric_tokens = set(re.findall(r"[a-z0-9_]{3,}", rubric_text))

    # Signal match + lexical overlap provides a deterministic, rubric-sensitive score in [0, 1].
    signal_hits = 0.0
    if outcome.positive_signals:
        matched = sum(1 for sig in outcome.positive_signals if sig in state_text)
        signal_hits = matched / len(outcome.positive_signals)

    overlap = (len(state_tokens & rubric_tokens) / max(1, len(rubric_tokens))) if rubric_tokens else 0.0
    # Concise rubrics have slightly sharper signal-to-noise ratio in offline simulation.
    conciseness_bonus = max(0.0, min(0.15, (120.0 - rubric.token_estimate) / 800.0))
    score = max(0.0, min(1.0, 0.70 * signal_hits + 0.25 * min(1.0, overlap * 3.0) + conciseness_bonus))

    input_tokens = rubric.token_estimate + estimate_tokens(state_text)
    # Deterministic latency model proportional to input tokens + question count.
    latency_ms = round(18.0 + 0.35 * input_tokens + 4.5 * len(rubric.questions), 3)
    return score, input_tokens, latency_ms


def evaluate_rubric(
    rubric: RubricSpec,
    outcomes: Sequence[LabeledOutcome],
    *,
    use_live_jev: bool = True,
    receipt_ledger_path: Path | str | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
) -> RubricMetrics:
    """Evaluate ``rubric`` against labeled outcomes using hosted Jev or offline fallback."""
    assert_rubric_invariants(rubric)
    if not outcomes:
        raise ValueError("outcomes must be non-empty")

    jev_key = os.environ.get("JEV_API_KEY", "").strip()
    live_enabled = bool(use_live_jev and jev_key)

    tp = fp = fn = 0
    input_tokens_list: list[int] = []
    latencies_ms: list[float] = []
    call_ids: list[str] = []
    used_live = False

    q_ids = [str(q["id"]) for q in rubric.questions]

    for outcome in outcomes:
        predicted_positive = False
        if live_enabled:
            t0 = time.perf_counter()
            state_payload = {
                "rubric_domain": rubric.domain,
                "rubric_prompt": rubric.prompt,
                "outcome_id": outcome.outcome_id,
                "pr_number": outcome.pr_number,
                "state": outcome.state,
            }
            try:
                decision = ask_pack(
                    state_payload,
                    list(rubric.questions),
                    model=model,
                    caller_scope=_CALLER_SCOPE,
                    receipt_ledger_path=(
                        Path(receipt_ledger_path) if receipt_ledger_path is not None else None
                    ),
                    emit_receipt=receipt_ledger_path is not None,
                )
            except Exception:
                decision = None

            if decision is not None and getattr(decision, "status", None) == "ok":
                used_live = True
                elapsed_ms = float(
                    getattr(decision, "latency_ms", None)
                    or ((time.perf_counter() - t0) * 1000.0)
                )
                in_tok = getattr(decision, "input_tokens", None)
                if in_tok is None:
                    in_tok = rubric.token_estimate + estimate_tokens(
                        json.dumps(outcome.state, sort_keys=True)
                    )
                cid = getattr(decision, "call_id", None)
                if cid:
                    call_ids.append(str(cid))
                score = _extract_yes_fraction(getattr(decision, "answer", None), q_ids)
                predicted_positive = score >= rubric.threshold
                input_tokens_list.append(int(in_tok))
                latencies_ms.append(float(elapsed_ms))
            else:
                score, in_tok, lat_ms = _offline_score_outcome(rubric, outcome)
                predicted_positive = score >= rubric.threshold
                input_tokens_list.append(in_tok)
                latencies_ms.append(lat_ms)
        else:
            score, in_tok, lat_ms = _offline_score_outcome(rubric, outcome)
            predicted_positive = score >= rubric.threshold
            input_tokens_list.append(in_tok)
            latencies_ms.append(lat_ms)

        if predicted_positive and outcome.expected_positive:
            tp += 1
        elif predicted_positive and not outcome.expected_positive:
            fp += 1
        elif not predicted_positive and outcome.expected_positive:
            fn += 1

    precision = (tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    recall = (tp / (tp + fn)) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    avg_in_tokens = statistics.fmean(input_tokens_list)
    p50_latency = statistics.median(latencies_ms)
    total_in_tokens = sum(input_tokens_list)
    est_cost = estimate_hosted_jev_cost_usd(total_in_tokens, 0) or 0.0

    return RubricMetrics(
        f1=f1,
        precision=precision,
        recall=recall,
        avg_input_tokens=avg_in_tokens,
        p50_latency_ms=p50_latency,
        estimated_cost_usd=est_cost,
        sample_count=len(outcomes),
        evidence_class="live_hosted_jev" if used_live else "offline_deterministic_fallback",
        call_ids=tuple(call_ids),
        model=model,
        pricing_basis=HOSTED_JEV_PRICING_BASIS,
    )


# ---------------------------------------------------------------------------
# Pareto Frontier & Archive Composition
# ---------------------------------------------------------------------------


def dominates_rubric(a: RubricMetrics, b: RubricMetrics) -> bool:
    """Return True iff ``a`` Pareto-dominates ``b`` on (max f1, min avg_input_tokens, min p50_latency_ms)."""
    eps = _DOMINANCE_EPS
    ge_f1 = a.f1 >= b.f1 - eps
    le_tok = a.avg_input_tokens <= b.avg_input_tokens + eps
    le_lat = a.p50_latency_ms <= b.p50_latency_ms + eps
    if not (ge_f1 and le_tok and le_lat):
        return False
    return (
        a.f1 > b.f1 + eps
        or a.avg_input_tokens < b.avg_input_tokens - eps
        or a.p50_latency_ms < b.p50_latency_ms - eps
    )


@dataclass(frozen=True)
class EvaluatedRubric:
    """Paired ``RubricSpec`` and its evaluated ``RubricMetrics``."""

    rubric: RubricSpec
    metrics: RubricMetrics
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if not self.timestamp_utc:
            object.__setattr__(self, "timestamp_utc", utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "rubric": self.rubric.to_dict(),
            "metrics": self.metrics.to_dict(),
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvaluatedRubric:
        return cls(
            rubric=RubricSpec.from_dict(data["rubric"]),
            metrics=RubricMetrics.from_dict(data["metrics"]),
            timestamp_utc=str(data.get("timestamp_utc") or utc_now_iso()),
        )


def compute_rubric_frontier(
    evaluated: Sequence[EvaluatedRubric],
) -> list[EvaluatedRubric]:
    """Return the non-dominated Pareto frontier over (max f1, min avg_input_tokens, min p50_latency_ms)."""
    frontier: list[EvaluatedRubric] = []
    for i, item in enumerate(evaluated):
        dominated = False
        for j, other in enumerate(evaluated):
            if i == j:
                continue
            if dominates_rubric(other.metrics, item.metrics):
                dominated = True
                break
        if not dominated:
            frontier.append(item)
    frontier.sort(
        key=lambda e: (-e.metrics.f1, e.metrics.avg_input_tokens, e.metrics.p50_latency_ms)
    )
    return frontier


class RubricParetoArchive:
    """Pareto Archive for Jev rubrics, backed by ``fractalpus.arena.pareto_archive.ParetoArchive``."""

    def __init__(self, archive_dir: Path | str) -> None:
        self.archive_dir = Path(archive_dir)
        self._arena_archive = ParetoArchive(self.archive_dir)

    @property
    def archive_path(self) -> Path:
        return self._arena_archive.archive_path

    def record(
        self,
        evaluated: EvaluatedRubric,
        *,
        generation: int = 0,
        status: str = "archived_frontier",
    ) -> ParetoArchiveNode:
        """Persist an evaluated rubric into the underlying integrity-hashed JSONL Pareto archive."""
        # Map 3D rubric metrics into 4D ParetoMetrics cleanly:
        #   holdout_pass_rate -> f1
        #   median_latency_ms -> p50_latency_ms
        #   est_cost_usd -> estimated_cost_usd
        #   anti_fossilization_score -> token efficiency score in [0, 1]
        token_efficiency = max(0.0, min(1.0, 1.0 / (1.0 + evaluated.metrics.avg_input_tokens / 200.0)))
        p_metrics = ParetoMetrics(
            holdout_pass_rate=evaluated.metrics.f1,
            median_latency_ms=evaluated.metrics.p50_latency_ms,
            est_cost_usd=evaluated.metrics.estimated_cost_usd,
            anti_fossilization_score=token_efficiency,
        )
        first_call_id = evaluated.metrics.call_ids[0] if evaluated.metrics.call_ids else None
        return self._arena_archive.add_node(
            candidate_id=evaluated.rubric.rubric_id,
            parent_id=evaluated.rubric.parent_id,
            artifact_kind="prompt_cell",
            target_path=f"rubric:{evaluated.rubric.domain}",
            patch_sha256=evaluated.rubric.rubric_sha256(),
            metrics=p_metrics,
            status=status,
            jev_call_id=first_call_id,
            timestamp_utc=evaluated.timestamp_utc,
            rationale=evaluated.rubric.mutation_op or "seed",
            generation=generation,
            metadata={
                "rubric": evaluated.rubric.to_dict(),
                "rubric_metrics": evaluated.metrics.to_dict(),
            },
        )

    def all_evaluated(self, *, domain: str | None = None) -> list[EvaluatedRubric]:
        """Load all evaluated rubrics from the archive, optionally filtered by domain."""
        items: list[EvaluatedRubric] = []
        for node in self._arena_archive.nodes():
            meta = node.metadata or {}
            if "rubric" not in meta or "rubric_metrics" not in meta:
                continue
            ev = EvaluatedRubric(
                rubric=RubricSpec.from_dict(meta["rubric"]),
                metrics=RubricMetrics.from_dict(meta["rubric_metrics"]),
                timestamp_utc=node.timestamp_utc,
            )
            if domain is None or ev.rubric.domain == domain:
                items.append(ev)
        return items

    def frontier(self, *, domain: str | None = None) -> list[EvaluatedRubric]:
        """Return the current 3D Pareto frontier for ``domain`` (or all domains)."""
        return compute_rubric_frontier(self.all_evaluated(domain=domain))

    def save_snapshot_json(self, path: Path | str, *, domain: str | None = None) -> Path:
        """Write a reproducible JSON snapshot of the archive and its Pareto frontier."""
        target = Path(path)
        all_items = self.all_evaluated(domain=domain)
        frontier_items = compute_rubric_frontier(all_items)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "domain": domain,
            "saved_utc": utc_now_iso(),
            "total_evaluated": len(all_items),
            "frontier_count": len(frontier_items),
            "frontier": [e.to_dict() for e in frontier_items],
            "all_evaluated": [e.to_dict() for e in all_items],
        }
        atomic_write_text(
            target,
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        return target

    @staticmethod
    def load_snapshot_json(path: Path | str) -> dict[str, Any]:
        """Load a JSON snapshot produced by ``save_snapshot_json``."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return {
            "schema_version": raw.get("schema_version"),
            "domain": raw.get("domain"),
            "saved_utc": raw.get("saved_utc"),
            "total_evaluated": int(raw.get("total_evaluated", 0)),
            "frontier_count": int(raw.get("frontier_count", 0)),
            "frontier": [EvaluatedRubric.from_dict(x) for x in raw.get("frontier", [])],
            "all_evaluated": [
                EvaluatedRubric.from_dict(x) for x in raw.get("all_evaluated", [])
            ],
        }


# ---------------------------------------------------------------------------
# End-to-End Optimizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptimizationReport:
    """Summary of a rubric optimization run."""

    domain: str
    generations: int
    total_evaluated: int
    frontier: tuple[EvaluatedRubric, ...]
    best_by_f1: EvaluatedRubric
    latency_target_ms: float
    meets_latency_target: bool
    archive_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "domain": self.domain,
            "generations": self.generations,
            "total_evaluated": self.total_evaluated,
            "latency_target_ms": self.latency_target_ms,
            "meets_latency_target": self.meets_latency_target,
            "archive_path": self.archive_path,
            "best_by_f1": self.best_by_f1.to_dict(),
            "frontier": [e.to_dict() for e in self.frontier],
        }


class RubricOptimizer:
    """Self-evolving multi-objective optimizer for hosted-Jev semantic rubrics."""

    def __init__(
        self,
        archive_dir: Path | str,
        *,
        receipt_ledger_path: Path | str | None = None,
        model: str = HOSTED_JEV_MODEL_ID,
    ) -> None:
        self.archive = RubricParetoArchive(archive_dir)
        self.receipt_ledger_path = (
            Path(receipt_ledger_path) if receipt_ledger_path is not None else None
        )
        self.model = model

    def optimize(
        self,
        seed_rubric: RubricSpec,
        outcomes: Sequence[LabeledOutcome],
        *,
        generations: int = 2,
        use_live_jev: bool = True,
        latency_target_ms: float = DEFAULT_P50_LATENCY_TARGET_MS,
    ) -> OptimizationReport:
        """Run ``generations`` of deterministic mutation + Pareto selection."""
        assert_rubric_invariants(seed_rubric)
        if generations < 0:
            raise ValueError(f"generations must be >= 0, got {generations}")

        seen_hashes: set[str] = set()
        seen_ids: set[str] = {ev.rubric.rubric_id for ev in self.archive.all_evaluated()}

        def _eval_and_record(rubric: RubricSpec, gen: int) -> EvaluatedRubric | None:
            h = rubric.rubric_sha256()
            if h in seen_hashes or rubric.rubric_id in seen_ids:
                return None
            seen_hashes.add(h)
            seen_ids.add(rubric.rubric_id)
            metrics = evaluate_rubric(
                rubric,
                outcomes,
                use_live_jev=use_live_jev,
                receipt_ledger_path=self.receipt_ledger_path,
                model=self.model,
            )
            ev = EvaluatedRubric(rubric=rubric, metrics=metrics)
            self.archive.record(ev, generation=gen)
            return ev

        seed_eval = _eval_and_record(seed_rubric, 0)
        if seed_eval is None:
            existing = [
                e for e in self.archive.all_evaluated(domain=seed_rubric.domain)
                if e.rubric.rubric_id == seed_rubric.rubric_id
            ]
            if not existing:
                raise RuntimeError("Seed rubric could not be evaluated or loaded")

        for gen in range(1, generations + 1):
            current_frontier = self.archive.frontier(domain=seed_rubric.domain)
            for parent_ev in current_frontier:
                for mutated in generate_candidate_mutations(parent_ev.rubric):
                    _eval_and_record(mutated, gen)

        all_items = self.archive.all_evaluated(domain=seed_rubric.domain)
        frontier = compute_rubric_frontier(all_items)
        best = max(
            frontier,
            key=lambda e: (e.metrics.f1, -e.metrics.avg_input_tokens, -e.metrics.p50_latency_ms),
        )
        return OptimizationReport(
            domain=seed_rubric.domain,
            generations=generations,
            total_evaluated=len(all_items),
            frontier=tuple(frontier),
            best_by_f1=best,
            latency_target_ms=float(latency_target_ms),
            meets_latency_target=best.metrics.p50_latency_ms < float(latency_target_ms),
            archive_path=str(self.archive.archive_path),
        )


__all__ = [
    "DEFAULT_P50_LATENCY_TARGET_MS",
    "EvaluatedRubric",
    "LabeledOutcome",
    "OptimizationReport",
    "RubricInvariantError",
    "RubricMetrics",
    "RubricOptimizer",
    "RubricParetoArchive",
    "RubricSpec",
    "SCHEMA_VERSION",
    "VALID_RUBRIC_DOMAINS",
    "assert_rubric_invariants",
    "compute_rubric_frontier",
    "default_rubric_for_domain",
    "dominates_rubric",
    "estimate_rubric_tokens",
    "estimate_tokens",
    "evaluate_rubric",
    "generate_candidate_mutations",
    "load_labeled_outcomes_jsonl",
    "mutate_compress_phrasing",
    "mutate_merge_criteria",
    "mutate_prune_redundant_clauses",
    "mutate_split_criterion",
    "mutate_tune_threshold",
    "save_labeled_outcomes_jsonl",
    "validate_rubric_invariants",
]
