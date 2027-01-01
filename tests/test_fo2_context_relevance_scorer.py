from __future__ import annotations

from fractalpus.memory_cells.context_relevance_scorer import (
    ContextCandidate,
    ScoredContextItem,
    ScoredContextSelection,
    select_relevant_context,
)
from fractalpus.memory_cells.selective_context_compressor import (
    select_and_compress_context,
)


def test_role_scoped_filtering_excludes_off_role_and_retains_safety_and_untagged() -> None:
    candidates = [
        ContextCandidate(
            item_id="l3-match",
            text="Implement parser token budget enforcement in the builder module.",
            roles=("L3",),
            level="L3",
            kind="handoff_capsule",
        ),
        ContextCandidate(
            item_id="l1-noise",
            text="Portfolio-wide quarterly strategy narrative for executive briefing.",
            roles=("L1",),
            level="L1",
            kind="memory",
        ),
        ContextCandidate(
            item_id="unrelated-role",
            text="Marketing campaign calendar and social media schedule.",
            target_role="marketing",
            kind="memory",
        ),
        ContextCandidate(
            item_id="safety-l1",
            text="Invariant: never bypass validation gates or drop audit receipts.",
            roles=("L1",),
            priority="safety",
            kind="scar",
        ),
        ContextCandidate(
            item_id="hedge-pin",
            text="Hedge note: verify fallback path when cache is cold.",
            roles=("L2",),
            pin_tier="hedge",
            kind="scar",
        ),
        ContextCandidate(
            item_id="untagged-global",
            text="Shared repository convention: keep runtime pure stdlib.",
            roles=(),
            target_role=None,
            kind="memory",
        ),
    ]

    selection = select_relevant_context(
        candidates,
        role="L3",
        query="parser token budget",
        budget_tokens=400,
    )

    selected_ids = {item.candidate.item_id for item in selection.selected}
    dropped_by_id = {item.candidate.item_id: item for item in selection.dropped}

    assert "l3-match" in selected_ids
    assert "safety-l1" in selected_ids
    assert "hedge-pin" in selected_ids
    assert "untagged-global" in selected_ids

    assert "l1-noise" in dropped_by_id
    assert dropped_by_id["l1-noise"].reason == "off_role_excluded"
    assert "unrelated-role" in dropped_by_id
    assert dropped_by_id["unrelated-role"].reason == "off_role_excluded"
    assert selection.off_role_excluded_count == 2


def test_value_density_packing_prefers_compact_high_signal_over_large_noise() -> None:
    high_signal = ContextCandidate(
        item_id="compact-signal",
        text="Fix context relevance scorer value density tie break.",
        roles=("L3",),
        tags=("context_relevance", "scoring"),
        domain_terms=("value_density", "tie_break"),
        kind="handoff_capsule",
    )
    large_low_signal = ContextCandidate(
        item_id="large-filler",
        text=" ".join(
            [
                "General background note about unrelated historical refactoring steps."
                for _ in range(25)
            ]
        ),
        roles=("L3",),
        kind="memory",
    )

    selection = select_relevant_context(
        [large_low_signal, high_signal],
        role="L3",
        query="context relevance scorer value density",
        domain_terms=("value_density",),
        budget_tokens=40,
    )

    selected_ids = [item.candidate.item_id for item in selection.selected]
    assert "compact-signal" in selected_ids
    assert "large-filler" not in selected_ids
    assert selection.used_tokens <= selection.budget_tokens


def test_deterministic_ordering_across_repeated_calls_and_permutations() -> None:
    items = [
        ContextCandidate(
            item_id="item-c",
            text="Module gamma handles deterministic ordering checks.",
            roles=("L3",),
            age_seconds=120.0,
        ),
        ContextCandidate(
            item_id="item-a",
            text="Module alpha handles deterministic ordering checks.",
            roles=("L3",),
            age_seconds=120.0,
        ),
        ContextCandidate(
            item_id="item-b",
            text="Module beta handles deterministic ordering checks.",
            roles=("L3",),
            age_seconds=120.0,
        ),
    ]

    first = select_relevant_context(
        items,
        role="L3",
        query="deterministic ordering",
        budget_tokens=200,
    )
    second = select_relevant_context(
        items,
        role="L3",
        query="deterministic ordering",
        budget_tokens=200,
    )
    permuted = select_relevant_context(
        [items[2], items[0], items[1]],
        role="L3",
        query="deterministic ordering",
        budget_tokens=200,
    )

    expected_order = [item.candidate.item_id for item in first.selected]
    assert [item.candidate.item_id for item in second.selected] == expected_order
    assert [item.candidate.item_id for item in permuted.selected] == expected_order
    assert expected_order == ["item-a", "item-b", "item-c"]


def test_recency_weighting_favors_fresher_items_on_ties() -> None:
    stale = ContextCandidate(
        item_id="stale-item",
        text="Context scoring policy alpha requires deterministic ranking.",
        roles=("L3",),
        age_seconds=60 * 60 * 24 * 30.0,
    )
    fresh = ContextCandidate(
        item_id="fresh-item",
        text="Context scoring policy beta requires deterministic ranking.",
        roles=("L3",),
        age_seconds=30.0,
    )

    selection = select_relevant_context(
        [stale, fresh],
        role="L3",
        query="context scoring policy deterministic ranking",
        budget_tokens=200,
    )

    assert len(selection.selected) == 2
    assert selection.selected[0].candidate.item_id == "fresh-item"
    assert selection.selected[0].relevance_score >= selection.selected[1].relevance_score


def test_strict_token_budget_enforcement() -> None:
    candidates = [
        ContextCandidate(
            item_id=f"chunk-{idx}",
            text=f"Evidence item {idx}: " + ("token budget check " * 8),
            roles=("L3",),
            kind="issue_summary",
        )
        for idx in range(10)
    ]

    selection = select_relevant_context(
        candidates,
        role="L3",
        query="token budget check",
        budget_tokens=80,
    )

    assert selection.used_tokens <= selection.budget_tokens
    assert selection.remaining_tokens == selection.budget_tokens - selection.used_tokens
    assert selection.selected_count < selection.input_count
    assert selection.dropped_count == selection.input_count - selection.selected_count
    assert all(
        item.reason == "budget_exceeded"
        for item in selection.dropped
        if item.reason != "duplicate"
    )


def test_empty_candidates_and_zero_budget_receipts() -> None:
    empty_sel = select_relevant_context([], role="L3", query="anything", budget_tokens=100)
    assert empty_sel.selected == ()
    assert empty_sel.dropped == ()
    assert empty_sel.input_count == 0
    assert empty_sel.selected_count == 0
    assert empty_sel.dropped_count == 0
    assert empty_sel.used_tokens == 0
    assert empty_sel.remaining_tokens == 100
    assert empty_sel.rendered_text == ""

    candidate = ContextCandidate(
        item_id="only-one",
        text="Important task detail for builder.",
        roles=("L3",),
    )
    zero_budget_sel = select_relevant_context(
        [candidate],
        role="L3",
        query="task detail",
        budget_tokens=0,
    )
    assert zero_budget_sel.selected == ()
    assert zero_budget_sel.used_tokens == 0
    assert zero_budget_sel.selected_count == 0
    assert zero_budget_sel.dropped_count == 1
    assert zero_budget_sel.dropped[0].reason == "budget_exceeded"


def test_duplicate_candidate_deduplication_receipt() -> None:
    candidates = [
        ContextCandidate(
            item_id="dup-1",
            text="Keep runtime stdlib only.",
            roles=("L3",),
            priority="normal",
        ),
        ContextCandidate(
            item_id="dup-2",
            text="  keep   runtime stdlib only. ",
            roles=("L3",),
            priority="high",
        ),
    ]

    selection = select_relevant_context(
        candidates,
        role="L3",
        query="stdlib runtime",
        budget_tokens=100,
    )

    assert selection.selected_count == 1
    assert selection.dropped_count == 1
    assert selection.dropped[0].reason == "duplicate"


def test_select_and_compress_context_end_to_end_integration() -> None:
    candidates = [
        ContextCandidate(
            item_id="l3-spec",
            text="Build context relevance scorer with deterministic value-density packing.",
            roles=("L3",),
            kind="handoff_capsule",
        ),
        ContextCandidate(
            item_id="l1-off-role",
            text="Unrelated executive roadmap memo about hiring forecasts.",
            roles=("L1",),
            kind="memory",
        ),
    ]

    selection, compressed = select_and_compress_context(
        candidates,
        role="L3",
        query="context relevance scorer value-density",
        budget_tokens=120,
    )

    assert isinstance(selection, ScoredContextSelection)
    assert selection.off_role_excluded_count == 1
    assert selection.used_tokens <= selection.budget_tokens
    assert "deterministic" in selection.rendered_text
    assert compressed.text
    assert compressed.role == "l3"
    assert compressed.estimated_tokens <= 120


def test_to_dict_serialization_on_selection_and_item() -> None:
    candidate = ContextCandidate(
        item_id="ser-1",
        text="Serialize scored context receipts cleanly.",
        roles=("L3",),
        kind="prior_art",
    )
    selection = select_relevant_context(
        [candidate],
        role="L3",
        query="serialize scored context",
        budget_tokens=100,
    )

    assert len(selection.selected) == 1
    item = selection.selected[0]
    assert isinstance(item, ScoredContextItem)

    item_dict = item.to_dict()
    assert item_dict["item_id"] == "ser-1"
    assert item_dict["role_match"] is True
    assert isinstance(item_dict["relevance_score"], float)
    assert isinstance(item_dict["token_estimate"], int)
    assert isinstance(item_dict["value_density"], float)
    assert isinstance(item_dict["breakdown"], dict)

    sel_dict = selection.to_dict()
    assert sel_dict["role"] == "l3"
    assert sel_dict["budget_tokens"] == 100
    assert sel_dict["selected_count"] == 1
    assert sel_dict["dropped_count"] == 0
    assert isinstance(sel_dict["selected"], list)
    assert isinstance(sel_dict["dropped"], list)
    assert isinstance(sel_dict["generated_at"], str)
    assert sel_dict["rendered_text"] == selection.rendered_text
