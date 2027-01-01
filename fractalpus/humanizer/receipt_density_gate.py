"""Anti-slop concrete-receipt density and jargon-budget gate (pure Python stdlib)."""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "JARGON_TERMS",
    "ReceiptDensityVerdict",
    "evaluate_receipt_density",
]

JARGON_TERMS: tuple[str, ...] = (
    "synergy",
    "synergistic",
    "paradigm",
    "holistic",
    "leverage",
    "leveraging",
    "stigmergic",
    "pheromone",
    "epistemic tablet",
    "epistemic",
    "colmad",
    "mast-tagged",
    "blood s0",
    "jev s1",
    "s0 gate",
    "s1 pack",
    "s2 planner",
    "orchestrator",
    "subagent",
    "worktree",
    "smartscript",
    "circuit breaker",
    "backpressure",
    "idempotent",
    "fail-closed",
    "actionable",
    "deliverable",
    "north star",
    "best-in-class",
    "cutting-edge",
    "game-changer",
    "ecosystem",
    "bandwidth",
    "alignment",
    "circle back",
    "deep dive",
    "move the needle",
    "low-hanging fruit",
    "value-add",
    "mission-critical",
    "transformative",
    "robust",
    "seamless",
    "seamlessly",
    "empower",
    "empowering",
    "operationalize",
    "next-gen",
    "world-class",
)

_WORD_RE = re.compile(r"[A-Za-z0-9_'-]+")

_JARGON_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in sorted(JARGON_TERMS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

# Concrete verifiable receipt patterns:
# - file paths with extensions (e.g. foo/bar.py, module.rs)
# - PR / issue refs (e.g. PR #8214, #8214)
# - exit codes / return codes (e.g. exit 0, exit_code=0, returncode=0)
# - test / metric counts (e.g. 12/12, 98.5%, 42ms, 3.2s, v1.2.3)
# - hex commit SHAs (7-40 hex chars containing both digits and letters)
# - explicit pass/green/merged markers paired with numbers or refs
_RECEIPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8}\b"),
    re.compile(r"\b(?:PR|issue|ticket)\s*#?\d{1,6}\b", re.IGNORECASE),
    re.compile(r"#\d{1,6}\b"),
    re.compile(r"\b(?:exit(?:_code)?|returncode)\s*[=:]?\s*-?\d+\b", re.IGNORECASE),
    re.compile(r"\b\d+/\d+\b"),
    re.compile(r"\b\d+(?:\.\d+)?%"),
    re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|GB|MB|KB|LOC|tests?|files?|errors?|gaps?)\b", re.IGNORECASE),
    re.compile(r"\bv\d+\.\d+(?:\.\d+)?\b"),
    re.compile(r"\b(?=[\da-f]{7,40}\b)(?:[0-9]+[a-f]|[a-f]+[0-9])[0-9a-f]*\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class ReceiptDensityVerdict:
    """Result of evaluating concrete-receipt density and jargon budget for prose."""

    passed: bool
    receipt_density: float
    jargon_ratio: float
    offending_terms: tuple[str, ...]
    receipt_count: int = 0
    word_count: int = 0


def _count_receipts(text: str) -> int:
    """Count non-overlapping concrete receipt spans in ``text``."""
    matched_spans: list[tuple[int, int]] = []
    for pattern in _RECEIPT_PATTERNS:
        for match in pattern.finditer(text):
            span = match.span()
            if any(start < span[1] and span[0] < end for start, end in matched_spans):
                continue
            matched_spans.append(span)
    return len(matched_spans)


def evaluate_receipt_density(
    text: str,
    *,
    min_receipt_density: float = 0.02,
    max_jargon_ratio: float = 0.08,
) -> ReceiptDensityVerdict:
    """Evaluate concrete-receipt density and jargon budget for ``text``.

    Does NOT enforce a rigid word-count minimum: short factual receipts
    (e.g. ``"PR #8214 merged, 12/12 pytest green"``) pass cleanly.
    Empty or whitespace-only input fails closed.
    """
    content = (text or "").strip()
    if not content:
        return ReceiptDensityVerdict(
            passed=False,
            receipt_density=0.0,
            jargon_ratio=0.0,
            offending_terms=(),
            receipt_count=0,
            word_count=0,
        )

    words = _WORD_RE.findall(content)
    word_count = len(words)
    if word_count == 0:
        return ReceiptDensityVerdict(
            passed=False,
            receipt_density=0.0,
            jargon_ratio=0.0,
            offending_terms=(),
            receipt_count=0,
            word_count=0,
        )

    receipt_count = _count_receipts(content)
    receipt_density = receipt_count / word_count

    jargon_hits: list[str] = []
    jargon_word_count = 0
    seen_terms: set[str] = set()
    for match in _JARGON_RE.finditer(content):
        term = match.group(0).lower()
        jargon_word_count += len(_WORD_RE.findall(term))
        if term not in seen_terms:
            seen_terms.add(term)
            jargon_hits.append(term)

    jargon_ratio = min(1.0, jargon_word_count / word_count)
    passed = receipt_density >= min_receipt_density and jargon_ratio <= max_jargon_ratio

    return ReceiptDensityVerdict(
        passed=passed,
        receipt_density=round(receipt_density, 6),
        jargon_ratio=round(jargon_ratio, 6),
        offending_terms=tuple(jargon_hits),
        receipt_count=receipt_count,
        word_count=word_count,
    )
