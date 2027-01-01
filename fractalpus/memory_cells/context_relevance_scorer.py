"""Deterministic Value-Density Context Relevance Scorer.

Pure Python 3.10+ stdlib module that scores, filters, deduplicates, and packs
memory/context candidates into a strict token budget for a target org role
without invented hard count caps, randomness, or LLM calls.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

DEFAULT_CHARS_PER_TOKEN: float = 4.0

_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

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

_KIND_WEIGHTS: dict[str, float] = {
    "handoff_capsule": 1.35,
    "scar": 1.3,
    "prior_art": 1.15,
    "issue_summary": 1.1,
    "memory": 0.9,
}

_PRIORITY_BONUSES: dict[str, float] = {
    "p0": 1.5,
    "sev0": 1.5,
    "critical": 1.4,
    "safety": 1.4,
    "invariant": 1.4,
    "hedge": 1.25,
    "high": 0.9,
    "p1": 0.9,
    "normal": 0.2,
    "medium": 0.2,
    "low": 0.0,
}

_EXEMPT_PRIORITIES: frozenset[str] = frozenset(
    {"safety", "invariant", "hedge", "p0", "sev0", "critical"}
)
_EXEMPT_PIN_TIERS: frozenset[str] = frozenset(
    {"safety", "invariant", "hedge", "tier1", "tier2", "p0", "critical"}
)

_RECENCY_HALF_LIFE_SECONDS: float = 86_400.0 * 7.0


@dataclass(frozen=True)
class ContextCandidate:
    """Single candidate item considered for role-aware context packing."""

    item_id: str
    text: str
    kind: str = "memory"
    roles: tuple[str, ...] = ()
    target_role: str | None = None
    level: str | None = None
    tags: tuple[str, ...] = ()
    domain_terms: tuple[str, ...] = ()
    timestamp: str | float | None = None
    age_seconds: float | None = None
    updated_at: str | None = None
    priority: str = "normal"
    pin_tier: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoredContextItem:
    """Scored candidate with token estimate, value density, and outcome reason."""

    candidate: ContextCandidate
    relevance_score: float
    token_estimate: int
    value_density: float
    role_match: bool
    reason: str
    breakdown: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize scored item to a JSON-safe dict."""
        return {
            "item_id": self.candidate.item_id,
            "kind": self.candidate.kind,
            "priority": self.candidate.priority,
            "pin_tier": self.candidate.pin_tier,
            "relevance_score": self.relevance_score,
            "token_estimate": self.token_estimate,
            "value_density": self.value_density,
            "role_match": self.role_match,
            "reason": self.reason,
            "breakdown": dict(self.breakdown),
            "text": self.candidate.text,
        }


@dataclass(frozen=True)
class ScoredContextSelection:
    """Deterministic budget-packed selection receipt."""

    selected: tuple[ScoredContextItem, ...]
    dropped: tuple[ScoredContextItem, ...]
    role: str
    budget_tokens: int
    used_tokens: int
    remaining_tokens: int
    input_count: int
    selected_count: int
    dropped_count: int
    off_role_excluded_count: int
    budget_utilization: float
    generated_at: str
    rendered_text: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize selection receipt to a JSON-safe dict."""
        return {
            "selected": [item.to_dict() for item in self.selected],
            "dropped": [item.to_dict() for item in self.dropped],
            "role": self.role,
            "budget_tokens": self.budget_tokens,
            "used_tokens": self.used_tokens,
            "remaining_tokens": self.remaining_tokens,
            "input_count": self.input_count,
            "selected_count": self.selected_count,
            "dropped_count": self.dropped_count,
            "off_role_excluded_count": self.off_role_excluded_count,
            "budget_utilization": self.budget_utilization,
            "generated_at": self.generated_at,
            "rendered_text": self.rendered_text,
        }


def _estimate_tokens(text: str, *, chars_per_token: float = DEFAULT_CHARS_PER_TOKEN) -> int:
    if not text:
        return 0
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    return max(1, math.ceil(len(text) / ratio))


def _normalize_role(role: str | None) -> str:
    if not role:
        return "all"
    raw = _WHITESPACE_RE.sub("_", role.strip().lower().replace("-", "_"))
    if not raw or raw in _ALL_ROLE_MARKERS:
        return "all"
    if raw in _ROLE_ALIASES:
        return _ROLE_ALIASES[raw]
    for token in raw.split("_"):
        if token in _ROLE_ALIASES:
            return _ROLE_ALIASES[token]
    return raw


def _normalize_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip().lower())


def _tokenize(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))


def _parse_timestamp(value: str | float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        numeric = float(raw)
        return numeric if math.isfinite(numeric) else None
    except ValueError:
        pass
    iso_raw = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _recency_score(candidate: ContextCandidate, now_ts: float) -> float:
    age: float | None = None
    if candidate.age_seconds is not None and math.isfinite(float(candidate.age_seconds)):
        age = max(0.0, float(candidate.age_seconds))
    else:
        ts = _parse_timestamp(candidate.timestamp)
        if ts is None:
            ts = _parse_timestamp(candidate.updated_at)
        if ts is not None:
            age = max(0.0, now_ts - ts)
    if age is None:
        return 0.5
    return round(math.exp(-age / _RECENCY_HALF_LIFE_SECONDS), 4)


def _is_exempt(candidate: ContextCandidate) -> bool:
    prio = candidate.priority.strip().lower()
    pin = (candidate.pin_tier or "").strip().lower()
    return prio in _EXEMPT_PRIORITIES or pin in _EXEMPT_PIN_TIERS


def _candidate_roles(candidate: ContextCandidate) -> set[str]:
    roles: set[str] = set()
    for role in candidate.roles:
        norm = _normalize_role(role)
        if norm:
            roles.add(norm)
    if candidate.target_role:
        roles.add(_normalize_role(candidate.target_role))
    return roles


def _score_candidate(
    candidate: ContextCandidate,
    *,
    norm_role: str,
    norm_level: str | None,
    query_tokens: frozenset[str],
    domain_tokens: frozenset[str],
    now_ts: float,
    chars_per_token: float,
) -> tuple[float, int, float, bool, dict[str, float]]:
    roles = _candidate_roles(candidate)
    if not roles or norm_role == "all" or "all" in roles:
        role_match = True
        role_score = 0.6
    elif norm_role in roles:
        role_match = True
        role_score = 1.25
    else:
        role_match = False
        role_score = 0.0

    level_score = 0.0
    if norm_level and candidate.level and _normalize_role(candidate.level) == norm_level:
        level_score = 0.45

    text_tokens = _tokenize(candidate.text)
    if query_tokens:
        overlap = len(query_tokens & text_tokens) / len(query_tokens)
        query_score = round(overlap * 2.0, 4)
    else:
        query_score = 0.0

    cand_domain_tokens = set(_tokenize(" ".join((*candidate.tags, *candidate.domain_terms))))
    if domain_tokens:
        d_overlap = len(domain_tokens & (cand_domain_tokens | text_tokens)) / len(domain_tokens)
        domain_score = round(d_overlap * 1.2, 4)
    elif cand_domain_tokens and query_tokens:
        d_overlap = len(query_tokens & cand_domain_tokens) / len(query_tokens)
        domain_score = round(d_overlap * 0.8, 4)
    else:
        domain_score = 0.0

    kind_key = candidate.kind.strip().lower()
    kind_score = _KIND_WEIGHTS.get(kind_key, 0.8)

    prio_key = candidate.priority.strip().lower()
    pin_key = (candidate.pin_tier or "").strip().lower()
    priority_score = max(
        _PRIORITY_BONUSES.get(prio_key, 0.2),
        _PRIORITY_BONUSES.get(pin_key, 0.0),
    )

    recency = _recency_score(candidate, now_ts)

    breakdown = {
        "role": round(role_score, 4),
        "level": round(level_score, 4),
        "query": query_score,
        "domain": domain_score,
        "kind": round(kind_score, 4),
        "priority": round(priority_score, 4),
        "recency": recency,
    }
    total = round(sum(breakdown.values()), 4)
    tokens = _estimate_tokens(candidate.text, chars_per_token=chars_per_token)
    density = round(total / max(1, tokens), 6)
    return total, tokens, density, role_match, breakdown


def select_relevant_context(
    candidates: Iterable[ContextCandidate],
    *,
    role: str = "L3",
    query: str = "",
    level: str | None = None,
    budget_tokens: int = 200,
    domain_terms: Sequence[str] = (),
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    now_ts: float | None = None,
) -> ScoredContextSelection:
    """Score, filter, deduplicate, and pack candidates into ``budget_tokens``."""
    norm_role = _normalize_role(role)
    norm_level = _normalize_role(level) if level else None
    safe_budget = max(0, int(budget_tokens))
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    effective_now = (
        float(now_ts)
        if now_ts is not None and math.isfinite(float(now_ts))
        else datetime.now(timezone.utc).timestamp()
    )
    query_tokens = _tokenize(query)
    domain_tokens = _tokenize(" ".join(domain_terms))

    candidate_list = list(candidates)
    dropped: list[ScoredContextItem] = []
    scored_pool: list[ScoredContextItem] = []
    off_role_excluded_count = 0

    for cand in candidate_list:
        if not cand.text or not cand.text.strip():
            dropped.append(
                ScoredContextItem(
                    candidate=cand,
                    relevance_score=0.0,
                    token_estimate=0,
                    value_density=0.0,
                    role_match=False,
                    reason="empty_text",
                    breakdown={},
                )
            )
            continue

        score, tokens, density, role_match, breakdown = _score_candidate(
            cand,
            norm_role=norm_role,
            norm_level=norm_level,
            query_tokens=query_tokens,
            domain_tokens=domain_tokens,
            now_ts=effective_now,
            chars_per_token=ratio,
        )

        if not role_match and not _is_exempt(cand):
            off_role_excluded_count += 1
            dropped.append(
                ScoredContextItem(
                    candidate=cand,
                    relevance_score=score,
                    token_estimate=tokens,
                    value_density=density,
                    role_match=False,
                    reason="off_role_excluded",
                    breakdown=breakdown,
                )
            )
            continue

        scored_pool.append(
            ScoredContextItem(
                candidate=cand,
                relevance_score=score,
                token_estimate=tokens,
                value_density=density,
                role_match=role_match,
                reason="candidate",
                breakdown=breakdown,
            )
        )

    # Deterministic value-density ranking with strict tie-breaking.
    scored_pool.sort(
        key=lambda item: (
            -item.value_density,
            -item.relevance_score,
            item.token_estimate,
            item.candidate.item_id,
        )
    )

    deduped_pool: list[ScoredContextItem] = []
    seen_texts: set[str] = set()
    for item in scored_pool:
        key = _normalize_text(item.candidate.text)
        if key in seen_texts:
            dropped.append(
                ScoredContextItem(
                    candidate=item.candidate,
                    relevance_score=item.relevance_score,
                    token_estimate=item.token_estimate,
                    value_density=item.value_density,
                    role_match=item.role_match,
                    reason="duplicate",
                    breakdown=item.breakdown,
                )
            )
            continue
        seen_texts.add(key)
        deduped_pool.append(item)

    selected: list[ScoredContextItem] = []
    used_tokens = 0
    for item in deduped_pool:
        if safe_budget <= 0:
            dropped.append(
                ScoredContextItem(
                    candidate=item.candidate,
                    relevance_score=item.relevance_score,
                    token_estimate=item.token_estimate,
                    value_density=item.value_density,
                    role_match=item.role_match,
                    reason="budget_exceeded",
                    breakdown=item.breakdown,
                )
            )
            continue
        tentative_text = "\n".join([*(s.candidate.text for s in selected), item.candidate.text])
        tentative_tokens = _estimate_tokens(tentative_text, chars_per_token=ratio)
        if tentative_tokens <= safe_budget:
            selected.append(
                ScoredContextItem(
                    candidate=item.candidate,
                    relevance_score=item.relevance_score,
                    token_estimate=item.token_estimate,
                    value_density=item.value_density,
                    role_match=item.role_match,
                    reason="selected",
                    breakdown=item.breakdown,
                )
            )
            used_tokens = tentative_tokens
        else:
            dropped.append(
                ScoredContextItem(
                    candidate=item.candidate,
                    relevance_score=item.relevance_score,
                    token_estimate=item.token_estimate,
                    value_density=item.value_density,
                    role_match=item.role_match,
                    reason="budget_exceeded",
                    breakdown=item.breakdown,
                )
            )

    rendered_text = "\n".join(item.candidate.text for item in selected)
    remaining_tokens = max(0, safe_budget - used_tokens)
    budget_utilization = round(used_tokens / safe_budget, 4) if safe_budget > 0 else 0.0

    return ScoredContextSelection(
        selected=tuple(selected),
        dropped=tuple(dropped),
        role=norm_role,
        budget_tokens=safe_budget,
        used_tokens=used_tokens,
        remaining_tokens=remaining_tokens,
        input_count=len(candidate_list),
        selected_count=len(selected),
        dropped_count=len(dropped),
        off_role_excluded_count=off_role_excluded_count,
        budget_utilization=budget_utilization,
        generated_at=datetime.now(timezone.utc).isoformat(),
        rendered_text=rendered_text,
    )


def evaluate_context_economy(
    scenarios: Sequence[Any] | None = None,
    *,
    min_savings_ratio: float = 0.2,
    min_precision: float = 0.6,
    min_recall: float = 0.5,
    now_ts: float | None = None,
) -> Any:
    """Delegate to the context economy regression crucible without circular imports."""
    from fractalpus.memory_cells.context_economy_regression_crucible import (
        run_context_economy_crucible,
    )

    return run_context_economy_crucible(
        scenarios,
        min_savings_ratio=min_savings_ratio,
        min_precision=min_precision,
        min_recall=min_recall,
        now_ts=now_ts,
    )


__all__ = [
    "ContextCandidate",
    "ScoredContextItem",
    "ScoredContextSelection",
    "evaluate_context_economy",
    "select_relevant_context",
]
