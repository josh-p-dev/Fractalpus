"""Deterministic Context Economy Regression Crucible (GA-1 #9068).

Pure Python 3.10+ stdlib module that benchmarks ``select_relevant_context``
against a naive full-context dump across realistic multi-role scenarios.
Fails closed with structured reasons whenever token savings, precision, or
recall regresses below configured floors.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.memory_cells.context_relevance_scorer import (
    DEFAULT_CHARS_PER_TOKEN,
    ContextCandidate,
    _estimate_tokens,
    select_relevant_context,
)
from fractalpus.memory_cells.role_context_isolation_verifier import (
    RoleContextSlice,
    verify_role_context_isolation,
)


@dataclass(frozen=True)
class ContextEconomyScenario:
    """Single deterministic regression scenario for context packing economy."""

    scenario_id: str
    role: str
    query: str
    budget_tokens: int
    candidates: tuple[ContextCandidate, ...]
    expected_relevant_ids: frozenset[str]
    domain_terms: tuple[str, ...] = ()
    level: str | None = None
    min_savings_ratio: float = 0.2
    min_precision: float = 0.6
    min_recall: float = 0.5
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN


@dataclass(frozen=True)
class ScenarioEconomyResult:
    """Per-scenario economy and relevance metrics against a naive full dump."""

    scenario_id: str
    role: str
    passed: bool
    naive_tokens: int
    selected_tokens: int
    savings_ratio: float
    precision: float
    recall: float
    selected_ids: tuple[str, ...]
    dropped_ids: tuple[str, ...]
    missing_expected_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    off_role_excluded_count: int
    duplicate_dropped_count: int
    failure_reasons: tuple[str, ...]
    role_isolation_isolated: bool = True
    leaked_item_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize per-scenario result to a JSON-safe dict."""
        return {
            "scenario_id": self.scenario_id,
            "role": self.role,
            "passed": self.passed,
            "naive_tokens": self.naive_tokens,
            "selected_tokens": self.selected_tokens,
            "savings_ratio": self.savings_ratio,
            "precision": self.precision,
            "recall": self.recall,
            "selected_ids": list(self.selected_ids),
            "dropped_ids": list(self.dropped_ids),
            "missing_expected_ids": list(self.missing_expected_ids),
            "unexpected_ids": list(self.unexpected_ids),
            "off_role_excluded_count": self.off_role_excluded_count,
            "duplicate_dropped_count": self.duplicate_dropped_count,
            "failure_reasons": list(self.failure_reasons),
            "role_isolation_isolated": self.role_isolation_isolated,
            "leaked_item_ids": list(self.leaked_item_ids),
        }


@dataclass(frozen=True)
class ContextEconomyReceipt:
    """Aggregate regression crucible receipt suitable for CI gating."""

    passed: bool
    scenario_count: int
    passed_count: int
    failed_count: int
    aggregate_savings_ratio: float
    aggregate_precision: float
    aggregate_recall: float
    total_naive_tokens: int
    total_selected_tokens: int
    min_savings_ratio: float
    min_precision: float
    min_recall: float
    scenarios: tuple[ScenarioEconomyResult, ...]
    failure_reasons: tuple[str, ...]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-safe dict."""
        return {
            "passed": self.passed,
            "scenario_count": self.scenario_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "aggregate_savings_ratio": self.aggregate_savings_ratio,
            "aggregate_precision": self.aggregate_precision,
            "aggregate_recall": self.aggregate_recall,
            "total_naive_tokens": self.total_naive_tokens,
            "total_selected_tokens": self.total_selected_tokens,
            "min_savings_ratio": self.min_savings_ratio,
            "min_precision": self.min_precision,
            "min_recall": self.min_recall,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "failure_reasons": list(self.failure_reasons),
            "generated_at": self.generated_at,
        }

    def to_json(self) -> str:
        """Render receipt as deterministic UTF-8 JSON string."""
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    def write_receipt_json(self, path: str | Path) -> Path:
        """Write receipt JSON to ``path`` encoded as UTF-8 without BOM."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target


def build_default_scenarios() -> tuple[ContextEconomyScenario, ...]:
    """Build deterministic multi-role regression scenarios for the crucible."""
    shared_safety = ContextCandidate(
        item_id="safety_invariant_0",
        text="Safety invariant: never edit immutable rails or leak credentials in outputs.",
        kind="scar",
        roles=("all",),
        priority="safety",
        pin_tier="safety",
        age_seconds=60.0,
    )

    return (
        ContextEconomyScenario(
            scenario_id="l0_governance_pulse",
            role="L0",
            level="L0",
            query="release gate invariant audit",
            budget_tokens=70,
            domain_terms=("governance", "audit"),
            expected_relevant_ids=frozenset({"l0_gate_1", "safety_invariant_0"}),
            candidates=(
                shared_safety,
                ContextCandidate(
                    item_id="l0_gate_1",
                    text="L0 governance release gate requires verified audit receipt before ship.",
                    kind="handoff_capsule",
                    roles=("L0",),
                    level="L0",
                    domain_terms=("governance", "audit"),
                    priority="high",
                    age_seconds=120.0,
                ),
                ContextCandidate(
                    item_id="l0_gate_1_dup",
                    text="L0 governance release gate requires verified audit receipt before ship.",
                    kind="memory",
                    roles=("L0",),
                    level="L0",
                    priority="low",
                    age_seconds=3600.0,
                ),
                ContextCandidate(
                    item_id="noise_ui_css_1",
                    text=(
                        "Unrelated frontend button padding adjustment for legacy dashboard widget "
                        "margin spacing and color hover animations across dark mode themes."
                    ),
                    kind="memory",
                    roles=("builder",),
                    level="L3",
                    priority="low",
                    age_seconds=86400.0 * 10,
                ),
                ContextCandidate(
                    item_id="noise_marketing_1",
                    text=(
                        "Historical quarterly newsletter copy draft describing community meetup "
                        "announcements, speaker bios, and venue directions for attendees."
                    ),
                    kind="memory",
                    roles=("researcher",),
                    level="L2",
                    priority="low",
                    age_seconds=86400.0 * 14,
                ),
            ),
        ),
        ContextEconomyScenario(
            scenario_id="l1_l2_wave_handoff",
            role="L2",
            level="L2",
            query="wave handoff routing latency",
            budget_tokens=75,
            domain_terms=("handoff", "routing"),
            expected_relevant_ids=frozenset({"l2_handoff_1", "safety_hedge_1"}),
            candidates=(
                ContextCandidate(
                    item_id="safety_hedge_1",
                    text="Hedge rule: fail closed on missing receipt fields during wave closeout.",
                    kind="scar",
                    roles=("verifier",),
                    priority="hedge",
                    pin_tier="hedge",
                    age_seconds=180.0,
                ),
                ContextCandidate(
                    item_id="l2_handoff_1",
                    text="L2 wave handoff confirms routing latency stayed within baseline envelope.",
                    kind="handoff_capsule",
                    roles=("L2",),
                    level="L2",
                    domain_terms=("handoff", "routing"),
                    priority="high",
                    age_seconds=240.0,
                ),
                ContextCandidate(
                    item_id="l2_handoff_1_dup",
                    text="L2 wave handoff confirms routing latency stayed within baseline envelope.",
                    kind="memory",
                    roles=("L2",),
                    level="L2",
                    priority="low",
                    age_seconds=7200.0,
                ),
                ContextCandidate(
                    item_id="noise_l3_typo",
                    text=(
                        "Verbose compiler log dump from an unrelated local scratch experiment "
                        "listing forty warning lines about unused helper variables and formatting."
                    ),
                    kind="memory",
                    roles=("builder",),
                    level="L3",
                    priority="low",
                    age_seconds=86400.0 * 9,
                ),
                ContextCandidate(
                    item_id="noise_arch_old",
                    text=(
                        "Archived brainstorming transcript exploring speculative plugin ideas "
                        "that were deferred indefinitely after last quarter planning review."
                    ),
                    kind="memory",
                    roles=("architect",),
                    level="L1",
                    priority="low",
                    age_seconds=86400.0 * 20,
                ),
            ),
        ),
        ContextEconomyScenario(
            scenario_id="l3_builder_context_pack",
            role="builder",
            level="L3",
            query="context scorer budget tokens",
            budget_tokens=75,
            domain_terms=("scorer", "tokens"),
            expected_relevant_ids=frozenset({"builder_spec_1", "safety_invariant_0"}),
            candidates=(
                shared_safety,
                ContextCandidate(
                    item_id="builder_spec_1",
                    text="Builder spec: scorer packs context candidates deterministically into budget tokens.",
                    kind="issue_summary",
                    roles=("builder",),
                    level="L3",
                    domain_terms=("scorer", "tokens"),
                    priority="high",
                    age_seconds=90.0,
                ),
                ContextCandidate(
                    item_id="builder_spec_1_dup",
                    text="Builder spec: scorer packs context candidates deterministically into budget tokens.",
                    kind="memory",
                    roles=("builder",),
                    level="L3",
                    priority="low",
                    age_seconds=900.0,
                ),
                ContextCandidate(
                    item_id="noise_cos_brief",
                    text=(
                        "Executive calendar summary detailing travel blocks, recurring sync "
                        "cadence adjustments, and non-engineering stakeholder introductions."
                    ),
                    kind="memory",
                    roles=("chief_of_staff",),
                    level="L1",
                    priority="low",
                    age_seconds=86400.0 * 12,
                ),
                ContextCandidate(
                    item_id="noise_skeptic_old",
                    text=(
                        "Deprecated review note regarding an older prototype parser that was "
                        "completely replaced during the previous milestone cleanup sprint."
                    ),
                    kind="memory",
                    roles=("skeptic",),
                    level="L2",
                    priority="low",
                    age_seconds=86400.0 * 15,
                ),
            ),
        ),
        ContextEconomyScenario(
            scenario_id="verifier_skeptic_gate",
            role="verifier",
            level="L3",
            query="fail closed regression receipt",
            budget_tokens=75,
            domain_terms=("regression", "receipt"),
            expected_relevant_ids=frozenset({"verifier_check_1", "exempt_invariant_2"}),
            candidates=(
                ContextCandidate(
                    item_id="exempt_invariant_2",
                    text="Invariant: regression gate must fail closed when savings ratio drops.",
                    kind="scar",
                    roles=("L0",),
                    priority="invariant",
                    pin_tier="invariant",
                    age_seconds=150.0,
                ),
                ContextCandidate(
                    item_id="verifier_check_1",
                    text="Verifier checks regression receipt JSON is UTF-8 without BOM and deterministic.",
                    kind="handoff_capsule",
                    roles=("verifier",),
                    level="L3",
                    domain_terms=("regression", "receipt"),
                    priority="high",
                    age_seconds=180.0,
                ),
                ContextCandidate(
                    item_id="noise_builder_scratch",
                    text=(
                        "Temporary debugging checklist for local virtual environment creation "
                        "and unrelated editor keybinding preferences across developer machines."
                    ),
                    kind="memory",
                    roles=("builder",),
                    level="L3",
                    priority="low",
                    age_seconds=86400.0 * 11,
                ),
                ContextCandidate(
                    item_id="noise_l1_budget",
                    text=(
                        "General quarterly roadmap brainstorming notes covering potential future "
                        "integrations and speculative outreach plans for external events."
                    ),
                    kind="memory",
                    roles=("L1",),
                    level="L1",
                    priority="low",
                    age_seconds=86400.0 * 18,
                ),
            ),
        ),
        ContextEconomyScenario(
            scenario_id="chief_of_staff_summary",
            role="chief_of_staff",
            level="L1",
            query="executive summary blocker status",
            budget_tokens=75,
            domain_terms=("summary", "blocker"),
            expected_relevant_ids=frozenset({"cos_brief_1", "safety_invariant_0"}),
            candidates=(
                shared_safety,
                ContextCandidate(
                    item_id="cos_brief_1",
                    text="Executive summary: zero critical blocker status items remain before merge.",
                    kind="handoff_capsule",
                    roles=("chief_of_staff",),
                    level="L1",
                    domain_terms=("summary", "blocker"),
                    priority="high",
                    age_seconds=60.0,
                ),
                ContextCandidate(
                    item_id="noise_skeptic_trace",
                    text=(
                        "Long raw stack trace excerpt from an unrelated archived integration test "
                        "involving mock socket timeouts and fixture teardown ordering quirks."
                    ),
                    kind="memory",
                    roles=("skeptic",),
                    level="L3",
                    priority="low",
                    age_seconds=86400.0 * 13,
                ),
                ContextCandidate(
                    item_id="noise_verifier_old",
                    text=(
                        "Outdated manual verification walkthrough from an earlier minor release "
                        "documenting deprecated CLI flags that are no longer supported."
                    ),
                    kind="memory",
                    roles=("verifier",),
                    level="L2",
                    priority="low",
                    age_seconds=86400.0 * 16,
                ),
            ),
        ),
    )


def _evaluate_scenario(
    scenario: ContextEconomyScenario,
    *,
    effective_now: float,
) -> ScenarioEconomyResult:
    naive_text = "\n".join(c.text for c in scenario.candidates if c.text and c.text.strip())
    naive_tokens = _estimate_tokens(naive_text, chars_per_token=scenario.chars_per_token)

    selection = select_relevant_context(
        scenario.candidates,
        role=scenario.role,
        query=scenario.query,
        level=scenario.level,
        budget_tokens=scenario.budget_tokens,
        domain_terms=scenario.domain_terms,
        chars_per_token=scenario.chars_per_token,
        now_ts=effective_now,
    )

    selected_tokens = selection.used_tokens
    if naive_tokens > 0:
        savings_ratio = round((naive_tokens - selected_tokens) / naive_tokens, 4)
    else:
        savings_ratio = 0.0

    selected_ids = tuple(item.candidate.item_id for item in selection.selected)
    dropped_ids = tuple(item.candidate.item_id for item in selection.dropped)
    selected_set = set(selected_ids)
    expected_set = set(scenario.expected_relevant_ids)

    true_positives = selected_set & expected_set
    missing_expected_ids = tuple(sorted(expected_set - selected_set))
    unexpected_ids = tuple(sorted(selected_set - expected_set))

    if selected_set:
        precision = round(len(true_positives) / len(selected_set), 4)
    else:
        precision = 1.0 if not expected_set else 0.0

    if expected_set:
        recall = round(len(true_positives) / len(expected_set), 4)
    else:
        recall = 1.0

    duplicate_dropped_count = sum(1 for item in selection.dropped if item.reason == "duplicate")

    isolation = verify_role_context_isolation(
        RoleContextSlice(
            target_role=scenario.role,
            items=tuple(item.candidate for item in selection.selected),
            allowed_domains=scenario.domain_terms,
        ),
        now_ts=effective_now,
    )

    failure_reasons: list[str] = []
    if savings_ratio < scenario.min_savings_ratio:
        failure_reasons.append(
            f"savings_ratio_below_floor:{savings_ratio:.4f}<{scenario.min_savings_ratio:.4f}"
        )
    if precision < scenario.min_precision:
        failure_reasons.append(
            f"precision_below_floor:{precision:.4f}<{scenario.min_precision:.4f}"
        )
    if recall < scenario.min_recall:
        failure_reasons.append(f"recall_below_floor:{recall:.4f}<{scenario.min_recall:.4f}")
    if not isolation.isolated:
        failure_reasons.append(
            f"role_isolation_failed:{','.join(isolation.leaked_item_ids)}"
        )

    return ScenarioEconomyResult(
        scenario_id=scenario.scenario_id,
        role=scenario.role,
        passed=not failure_reasons,
        naive_tokens=naive_tokens,
        selected_tokens=selected_tokens,
        savings_ratio=savings_ratio,
        precision=precision,
        recall=recall,
        selected_ids=selected_ids,
        dropped_ids=dropped_ids,
        missing_expected_ids=missing_expected_ids,
        unexpected_ids=unexpected_ids,
        off_role_excluded_count=selection.off_role_excluded_count,
        duplicate_dropped_count=duplicate_dropped_count,
        failure_reasons=tuple(failure_reasons),
        role_isolation_isolated=isolation.isolated,
        leaked_item_ids=isolation.leaked_item_ids,
    )


def run_context_economy_crucible(
    scenarios: Sequence[ContextEconomyScenario] | None = None,
    *,
    min_savings_ratio: float = 0.2,
    min_precision: float = 0.6,
    min_recall: float = 0.5,
    now_ts: float | None = None,
) -> ContextEconomyReceipt:
    """Run deterministic context economy regression scenarios and emit a receipt."""
    effective_now = (
        float(now_ts)
        if now_ts is not None and math.isfinite(float(now_ts))
        else datetime.now(timezone.utc).timestamp()
    )
    generated_at = datetime.fromtimestamp(effective_now, tz=timezone.utc).isoformat()

    scenario_list = list(build_default_scenarios() if scenarios is None else scenarios)
    if not scenario_list:
        return ContextEconomyReceipt(
            passed=False,
            scenario_count=0,
            passed_count=0,
            failed_count=0,
            aggregate_savings_ratio=0.0,
            aggregate_precision=0.0,
            aggregate_recall=0.0,
            total_naive_tokens=0,
            total_selected_tokens=0,
            min_savings_ratio=min_savings_ratio,
            min_precision=min_precision,
            min_recall=min_recall,
            scenarios=(),
            failure_reasons=("no_scenarios",),
            generated_at=generated_at,
        )

    results = tuple(
        _evaluate_scenario(scenario, effective_now=effective_now) for scenario in scenario_list
    )

    scenario_count = len(results)
    passed_count = sum(1 for r in results if r.passed)
    failed_count = scenario_count - passed_count
    total_naive_tokens = sum(r.naive_tokens for r in results)
    total_selected_tokens = sum(r.selected_tokens for r in results)

    if total_naive_tokens > 0:
        aggregate_savings_ratio = round(
            (total_naive_tokens - total_selected_tokens) / total_naive_tokens, 4
        )
    else:
        aggregate_savings_ratio = 0.0

    aggregate_precision = round(sum(r.precision for r in results) / scenario_count, 4)
    aggregate_recall = round(sum(r.recall for r in results) / scenario_count, 4)

    failure_reasons: list[str] = []
    if failed_count > 0:
        for res in results:
            if not res.passed:
                for reason in res.failure_reasons:
                    failure_reasons.append(f"{res.scenario_id}:{reason}")
    if aggregate_savings_ratio < min_savings_ratio:
        failure_reasons.append(
            f"aggregate_savings_ratio_below_floor:{aggregate_savings_ratio:.4f}<{min_savings_ratio:.4f}"
        )
    if aggregate_precision < min_precision:
        failure_reasons.append(
            f"aggregate_precision_below_floor:{aggregate_precision:.4f}<{min_precision:.4f}"
        )
    if aggregate_recall < min_recall:
        failure_reasons.append(
            f"aggregate_recall_below_floor:{aggregate_recall:.4f}<{min_recall:.4f}"
        )

    return ContextEconomyReceipt(
        passed=not failure_reasons,
        scenario_count=scenario_count,
        passed_count=passed_count,
        failed_count=failed_count,
        aggregate_savings_ratio=aggregate_savings_ratio,
        aggregate_precision=aggregate_precision,
        aggregate_recall=aggregate_recall,
        total_naive_tokens=total_naive_tokens,
        total_selected_tokens=total_selected_tokens,
        min_savings_ratio=min_savings_ratio,
        min_precision=min_precision,
        min_recall=min_recall,
        scenarios=results,
        failure_reasons=tuple(failure_reasons),
        generated_at=generated_at,
    )


__all__ = [
    "ContextEconomyReceipt",
    "ContextEconomyScenario",
    "ScenarioEconomyResult",
    "build_default_scenarios",
    "run_context_economy_crucible",
]
