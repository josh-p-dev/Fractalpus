"""Bounded Token-Budget Role-Aware Selective Context Compressor (EL-2 #8776).

Pure Python 3.10+ stdlib module that compresses multi-section context into a
strict token budget for a specific org role (``L0``, ``L1``, ``L2``, ``L3``,
``worker``, etc.) without naive dump-everything or blind tail truncation.

Priority Tiers (highest to lowest):
1. **Tier 1 (Safety / Founder Rulings):** Verbatim safety invariants, hard
   rails, P0 guardrails, and founder rulings. Retained 100% verbatim.
2. **Tier 2 (Epistemic Hedges):** Explicit uncertainty/caveat lines
   (``uncertain``, ``caveat``, ``blocked_if``, ``unverified``, ``assumption``,
   ``hypothesis``, ``unknown``, ``may fail``, ``hedge``, etc.). Retained 100%
   verbatim (Hedge Preservation invariant).
3. **Tier 3 (Role-Matched Assertions):** Acceptance assertions and requirements
   scoped to the target role (or untagged assertions). Sections and lines
   explicitly scoped to unrelated roles are excluded.
4. **Tier 4 (Compressed Narrative):** Remaining narrative prose compressed
   deterministically via extractive sentence selection (word-boundary safe;
   clean ``...`` marker only when trimming narrative prose).

If mandatory verbatim Tier 1 + Tier 2 lines alone exceed ``budget_tokens``,
they are still preserved verbatim and the receipt records
``budget_overflow=True`` with exact ``overflow_tokens`` — never silently
dropping invariants or hedges.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.memory_cells.context_relevance_scorer import (
    ContextCandidate,
    ScoredContextSelection,
    select_relevant_context,
)

DEFAULT_CHARS_PER_TOKEN: float = 4.0

_ROLE_ALIASES: dict[str, str] = {
    "l0": "l0",
    "l1": "l1",
    "l2": "l2",
    "l3": "l3",
    "worker": "worker",
    "workers": "worker",
    "subagent": "worker",
    "builder": "builder",
    "verifier": "verifier",
    "skeptic": "skeptic",
    "researcher": "researcher",
    "architect": "architect",
    "coordinator": "coordinator",
    "integrator": "integrator",
    "operator": "operator",
    "chief_of_staff": "chief_of_staff",
    "cos": "chief_of_staff",
}

_ALL_ROLE_MARKERS: frozenset[str] = frozenset({"all", "any", "global", "shared", "*"})
_KNOWN_ROLE_TOKENS: frozenset[str] = frozenset(_ROLE_ALIASES.keys())

_WHITESPACE_RE = re.compile(r"\s+")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BRACKET_TAG_RE = re.compile(r"\[([^\[\]]{1,48})\]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[`\"'(])")
_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_ROLE_KV_RE = re.compile(r"^(?:role|roles|for|scope|owner)\s*:\s*([A-Za-z0-9_,\s\-/*]+)$", re.IGNORECASE)

_SAFETY_TAG_TOKENS: frozenset[str] = frozenset(
    {
        "safety",
        "invariant",
        "invariants",
        "p0",
        "sev0",
        "critical",
        "guardrail",
        "guardrails",
        "hard rail",
        "hard-rail",
        "hard_rail",
        "founder ruling",
        "founder-ruling",
        "founder_ruling",
        "constitution",
        "safety rail",
        "safety-rail",
        "safety_rail",
        "wall",
    }
)

_HEDGE_TAG_TOKENS: frozenset[str] = frozenset(
    {
        "hedge",
        "hedges",
        "caveat",
        "caveats",
        "uncertain",
        "uncertainty",
        "unverified",
        "assumption",
        "assumptions",
        "hypothesis",
        "hypotheses",
        "unknown",
        "unknowns",
        "blocked_if",
        "blocked-if",
        "blocked if",
        "risk",
    }
)

_SAFETY_TEXT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:safety\s+invariant|safety\s+rail|hard[\s_-]+rail|founder\s+ruling|"
    r"p0\s+guardrail|critical\s+guardrail|guardrail|fail[\s_-]+closed|"
    r"zero\s+secrets|never\s+force[\s_-]?push|forbidden\s+path|"
    r"must\s+not\s+bypass|invariant\s*:|safety\s*:|p0\s*:|sev0\s*:)\b"
    r")"
)

_HEDGE_TEXT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:uncertain|uncertainty|caveat|blocked[_\s-]+if|unverified|"
    r"assumption|hypothesis|unknown|may\s+fail|might\s+fail|hedge|"
    r"unconfirmed|speculative|pending\s+verification)\b"
    r")"
)

_ASSERTION_TEXT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:must|shall|assert|accept|acceptance|criteria|criterion|"
    r"requirement|verify|gate|exit\s+0|return|ensure|retain|exclude|"
    r"obey|enforce|output|deliver|include|never|always)\b"
    r"|(?:<=|>=|==|!=)"
    r")"
)


@dataclass(frozen=True)
class CompressedContext:
    """Result and Honesty-Ladder receipt from :func:`compress_context_for_role`."""

    text: str
    role: str
    budget_tokens: int
    estimated_tokens: int
    input_chars: int
    output_chars: int
    input_tokens: int
    compression_ratio: float
    safety_retained: int
    safety_total: int
    hedge_retained: int
    hedge_total: int
    role_assertions_retained: int
    narrative_retained: int
    excluded_role_sections: int
    excluded_role_lines: int
    dropped_count: int
    deduped_count: int
    narrative_truncated: bool
    budget_overflow: bool
    overflow_tokens: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize compressed text and receipt fields to a JSON-safe dict."""
        return {
            "text": self.text,
            "role": self.role,
            "budget_tokens": self.budget_tokens,
            "estimated_tokens": self.estimated_tokens,
            "input_chars": self.input_chars,
            "output_chars": self.output_chars,
            "input_tokens": self.input_tokens,
            "compression_ratio": self.compression_ratio,
            "safety_retained": self.safety_retained,
            "safety_total": self.safety_total,
            "hedge_retained": self.hedge_retained,
            "hedge_total": self.hedge_total,
            "role_assertions_retained": self.role_assertions_retained,
            "narrative_retained": self.narrative_retained,
            "excluded_role_sections": self.excluded_role_sections,
            "excluded_role_lines": self.excluded_role_lines,
            "dropped_count": self.dropped_count,
            "deduped_count": self.deduped_count,
            "narrative_truncated": self.narrative_truncated,
            "budget_overflow": self.budget_overflow,
            "overflow_tokens": self.overflow_tokens,
        }


def estimate_tokens(
    text: str,
    *,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> int:
    """Deterministically estimate token count from character length."""
    if not text:
        return 0
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    return max(1, math.ceil(len(text) / ratio))


def _normalize_role(role: str) -> str:
    raw = _WHITESPACE_RE.sub("_", role.strip().lower().replace("-", "_"))
    if not raw:
        return "all"
    if raw in _ALL_ROLE_MARKERS:
        return "all"
    if raw in _ROLE_ALIASES:
        return _ROLE_ALIASES[raw]
    for token in raw.split("_"):
        if token in _ROLE_ALIASES:
            return _ROLE_ALIASES[token]
    return raw


def _parse_role_list(raw: str) -> set[str]:
    roles: set[str] = set()
    for part in re.split(r"[,;/|\s]+", raw.strip().lower()):
        cleaned = part.strip().replace("-", "_")
        if not cleaned:
            continue
        if cleaned in _ALL_ROLE_MARKERS:
            roles.add("all")
        elif cleaned in _KNOWN_ROLE_TOKENS:
            roles.add(_ROLE_ALIASES[cleaned])
    return roles


def _extract_role_tags(text: str, *, is_heading: bool = False) -> set[str]:
    roles: set[str] = set()
    for match in _BRACKET_TAG_RE.finditer(text):
        inner = match.group(1).strip().lower()
        if ":" in inner:
            prefix, value = inner.split(":", 1)
            if prefix.strip() in {"role", "roles", "for", "only", "owner", "target"}:
                roles.update(_parse_role_list(value))
                continue
        if inner in _ALL_ROLE_MARKERS:
            roles.add("all")
            continue
        parsed = _parse_role_list(inner)
        if parsed and all(
            tok in _KNOWN_ROLE_TOKENS or tok in _ALL_ROLE_MARKERS
            for tok in re.split(r"[,;/|\s]+", inner)
            if tok
        ):
            roles.update(parsed)

    if is_heading and not roles:
        kv_match = _ROLE_KV_RE.match(text.strip())
        if kv_match:
            roles.update(_parse_role_list(kv_match.group(1)))
        else:
            words = re.findall(r"[A-Za-z0-9_]+", text.lower())
            for word in words:
                if word in {"l0", "l1", "l2", "l3", "worker", "workers"}:
                    roles.add(_ROLE_ALIASES.get(word, word))
    return roles


def _has_tag_match(text: str, token_set: frozenset[str]) -> bool:
    for match in _BRACKET_TAG_RE.finditer(text):
        inner = _WHITESPACE_RE.sub(" ", match.group(1).strip().lower())
        if inner in token_set:
            return True
        if ":" in inner:
            prefix, _ = inner.split(":", 1)
            if prefix.strip() in token_set:
                return True
    return False


def _role_matches(section_or_line_roles: set[str], target_role: str) -> bool:
    if not section_or_line_roles or target_role == "all":
        return True
    if "all" in section_or_line_roles:
        return True
    return target_role in section_or_line_roles


def _classify_heading_tier(heading_text: str) -> str | None:
    if _has_tag_match(heading_text, _SAFETY_TAG_TOKENS) or _SAFETY_TEXT_RE.search(heading_text):
        return "safety"
    if _has_tag_match(heading_text, _HEDGE_TAG_TOKENS) or _HEDGE_TEXT_RE.search(heading_text):
        return "hedge"
    lowered = heading_text.lower()
    if any(kw in lowered for kw in ("safety", "invariant", "guardrail", "founder ruling", "hard rail")):
        return "safety"
    if any(kw in lowered for kw in ("epistemic hedge", "hedge", "caveat", "uncertain", "assumption", "unknown")):
        return "hedge"
    return None


def _classify_line_tier(line: str, heading_tier: str | None) -> str:
    if _has_tag_match(line, _SAFETY_TAG_TOKENS) or _SAFETY_TEXT_RE.search(line):
        return "safety"
    if _has_tag_match(line, _HEDGE_TAG_TOKENS) or _HEDGE_TEXT_RE.search(line):
        return "hedge"
    if heading_tier == "safety":
        return "safety"
    if heading_tier == "hedge":
        return "hedge"
    if _LIST_PREFIX_RE.match(line) or _ASSERTION_TEXT_RE.search(line):
        return "role_assertion"
    return "narrative"


def _normalize_dedup_key(line: str) -> str:
    return _WHITESPACE_RE.sub(" ", line.strip().lower())


def _trim_sentence_word_boundary(text: str, max_len: int) -> str:
    """Trim narrative prose to ``<= max_len`` strictly on a word boundary."""
    suffix = " ..."
    if max_len <= len(suffix) + 8:
        return ""
    cleaned = _WHITESPACE_RE.sub(" ", text.strip())
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[: max_len - len(suffix) + 1]
    last_space = window.rfind(" ")
    if last_space <= 0:
        return ""
    trimmed = window[:last_space].rstrip(" ,;:-")
    if len(trimmed) < 8:
        return ""
    return f"{trimmed}{suffix}"


def _sentence_salience_score(sentence: str) -> float:
    """Deterministic extractive density score for Tier 4 narrative prose."""
    words = sentence.split()
    if not words:
        return 0.0
    score = 0.0
    if any(ch.isdigit() for ch in sentence):
        score += 1.5
    if "`" in sentence or ":" in sentence or "/" in sentence:
        score += 1.2
    if _ASSERTION_TEXT_RE.search(sentence):
        score += 1.0
    # Prefer concise, information-dense sentences over bloated filler.
    length_penalty = max(0.0, (len(words) - 22) * 0.05)
    return round(score - length_penalty, 4)


def _split_narrative_sentences(lines: list[str]) -> list[str]:
    sentences: list[str] = []
    for line in lines:
        parts = _SENTENCE_SPLIT_RE.split(line.strip())
        for part in parts:
            cleaned = part.strip()
            if cleaned:
                sentences.append(cleaned)
    return sentences


def _safe_char_budget(budget_tokens: int, chars_per_token: float) -> int:
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    return max(0, math.floor(max(0, int(budget_tokens)) * ratio))


def compress_context_for_role(
    context: str,
    *,
    role: str = "L3",
    budget_tokens: int = 200,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> CompressedContext:
    """Compress multi-section ``context`` into a role-aware ``budget_tokens``.

    Preserves 100% of Tier 1 (safety invariants / founder rulings) and Tier 2
    (epistemic hedges) verbatim, includes Tier 3 role-matched assertions while
    excluding unrelated role sections, and deterministically compresses Tier 4
    narrative prose into the remaining token budget.
    """
    norm_role = _normalize_role(role)
    safe_budget_tokens = max(0, int(budget_tokens))
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    char_budget = _safe_char_budget(safe_budget_tokens, ratio)

    input_chars = len(context) if context else 0
    input_tokens = estimate_tokens(context, chars_per_token=ratio) if context else 0

    if not context or not context.strip():
        return CompressedContext(
            text="",
            role=norm_role,
            budget_tokens=safe_budget_tokens,
            estimated_tokens=0,
            input_chars=input_chars,
            output_chars=0,
            input_tokens=input_tokens,
            compression_ratio=0.0,
            safety_retained=0,
            safety_total=0,
            hedge_retained=0,
            hedge_total=0,
            role_assertions_retained=0,
            narrative_retained=0,
            excluded_role_sections=0,
            excluded_role_lines=0,
            dropped_count=0,
            deduped_count=0,
            narrative_truncated=False,
            budget_overflow=False,
            overflow_tokens=0,
        )

    safety_lines: list[str] = []
    hedge_lines: list[str] = []
    role_matched_assertions: list[str] = []
    untagged_assertions: list[str] = []
    narrative_lines: list[str] = []

    seen_keys: set[str] = set()
    deduped_count = 0
    excluded_role_sections = 0
    excluded_role_lines = 0

    current_heading_roles: set[str] = set()
    current_heading_tier: str | None = None
    section_excluded = False

    for raw_line in context.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            heading_body = heading_match.group(2).strip()
            current_heading_roles = _extract_role_tags(heading_body, is_heading=True)
            current_heading_tier = _classify_heading_tier(heading_body)
            if current_heading_roles and not _role_matches(current_heading_roles, norm_role):
                section_excluded = True
                excluded_role_sections += 1
            else:
                section_excluded = False
            continue

        line_roles = _extract_role_tags(stripped, is_heading=False)
        tier = _classify_line_tier(stripped, current_heading_tier)

        # Tier 1 safety invariants and Tier 2 epistemic hedges are always
        # preserved verbatim regardless of section role tag.
        if tier in {"safety", "hedge"}:
            key = _normalize_dedup_key(stripped)
            if key in seen_keys:
                deduped_count += 1
                continue
            seen_keys.add(key)
            if tier == "safety":
                safety_lines.append(stripped)
            else:
                hedge_lines.append(stripped)
            continue

        # Explicit line-level role tags override heading-level exclusion.
        if line_roles:
            if not _role_matches(line_roles, norm_role):
                excluded_role_lines += 1
                continue
        elif section_excluded:
            excluded_role_lines += 1
            continue

        key = _normalize_dedup_key(stripped)
        if key in seen_keys:
            deduped_count += 1
            continue
        seen_keys.add(key)

        if tier == "role_assertion":
            if line_roles or (current_heading_roles and _role_matches(current_heading_roles, norm_role)):
                role_matched_assertions.append(stripped)
            else:
                untagged_assertions.append(stripped)
        else:
            narrative_lines.append(stripped)

    # Assemble mandatory verbatim tiers first (Tier 1 + Tier 2).
    selected_lines: list[str] = []
    selected_lines.extend(safety_lines)
    selected_lines.extend(hedge_lines)

    mandatory_text = "\n".join(selected_lines)
    mandatory_tokens = estimate_tokens(mandatory_text, chars_per_token=ratio)
    budget_overflow = bool(selected_lines and mandatory_tokens > safe_budget_tokens)
    if safe_budget_tokens == 0 and selected_lines:
        budget_overflow = True

    dropped_count = 0
    role_assertions_retained = 0
    narrative_retained = 0
    narrative_truncated = False

    def _try_append(line: str) -> bool:
        tentative = "\n".join([*selected_lines, line]) if selected_lines else line
        if len(tentative) <= char_budget and estimate_tokens(tentative, chars_per_token=ratio) <= safe_budget_tokens:
            selected_lines.append(line)
            return True
        return False

    if not budget_overflow:
        # Tier 3: explicit role-matched assertions before untagged assertions.
        for assertion in [*role_matched_assertions, *untagged_assertions]:
            if _try_append(assertion):
                role_assertions_retained += 1
            else:
                dropped_count += 1

        # Tier 4: deterministic extractive sentence selection over narrative prose.
        sentences = _split_narrative_sentences(narrative_lines)
        ranked_indices = sorted(
            range(len(sentences)),
            key=lambda idx: (-_sentence_salience_score(sentences[idx]), idx),
        )
        chosen_indices: list[int] = []
        current_len = len("\n".join(selected_lines))
        for idx in ranked_indices:
            cand = sentences[idx]
            sep = 1 if (selected_lines or chosen_indices) else 0
            if current_len + sep + len(cand) <= char_budget:
                chosen_indices.append(idx)
                current_len += sep + len(cand)

        if chosen_indices:
            chosen_indices.sort()
            for idx in chosen_indices:
                if _try_append(sentences[idx]):
                    narrative_retained += 1
                else:
                    dropped_count += 1
            dropped_count += len(sentences) - len(chosen_indices)
        elif sentences:
            current_text = "\n".join(selected_lines)
            sep = 1 if current_text else 0
            remaining = char_budget - len(current_text) - sep
            trimmed = _trim_sentence_word_boundary(sentences[ranked_indices[0]], remaining)
            if trimmed and _try_append(trimmed):
                narrative_retained += 1
                narrative_truncated = True
                dropped_count += len(sentences) - 1
            else:
                dropped_count += len(sentences)
    else:
        dropped_count += len(role_matched_assertions) + len(untagged_assertions)
        dropped_count += len(_split_narrative_sentences(narrative_lines))

    output_text = "\n".join(selected_lines)
    output_chars = len(output_text)
    estimated_out = estimate_tokens(output_text, chars_per_token=ratio)
    overflow_tokens = max(0, estimated_out - safe_budget_tokens)
    compression_ratio = round(estimated_out / input_tokens, 4) if input_tokens > 0 else 0.0

    return CompressedContext(
        text=output_text,
        role=norm_role,
        budget_tokens=safe_budget_tokens,
        estimated_tokens=estimated_out,
        input_chars=input_chars,
        output_chars=output_chars,
        input_tokens=input_tokens,
        compression_ratio=compression_ratio,
        safety_retained=len(safety_lines),
        safety_total=len(safety_lines),
        hedge_retained=len(hedge_lines),
        hedge_total=len(hedge_lines),
        role_assertions_retained=role_assertions_retained,
        narrative_retained=narrative_retained,
        excluded_role_sections=excluded_role_sections,
        excluded_role_lines=excluded_role_lines,
        dropped_count=dropped_count,
        deduped_count=deduped_count,
        narrative_truncated=narrative_truncated,
        budget_overflow=budget_overflow,
        overflow_tokens=overflow_tokens,
    )


def select_and_compress_context(
    candidates: Iterable[ContextCandidate],
    *,
    role: str = "L3",
    query: str = "",
    level: str | None = None,
    budget_tokens: int = 200,
    domain_terms: Sequence[str] = (),
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    now_ts: float | None = None,
) -> tuple[ScoredContextSelection, CompressedContext]:
    """Score/select relevant candidates then compress within ``budget_tokens``."""
    selection = select_relevant_context(
        candidates,
        role=role,
        query=query,
        level=level,
        budget_tokens=budget_tokens,
        domain_terms=domain_terms,
        chars_per_token=chars_per_token,
        now_ts=now_ts,
    )
    compressed = compress_context_for_role(
        selection.rendered_text,
        role=role,
        budget_tokens=budget_tokens,
        chars_per_token=chars_per_token,
    )
    return selection, compressed


__all__ = [
    "DEFAULT_CHARS_PER_TOKEN",
    "CompressedContext",
    "ContextCandidate",
    "ScoredContextSelection",
    "compress_context_for_role",
    "estimate_tokens",
    "select_and_compress_context",
]
