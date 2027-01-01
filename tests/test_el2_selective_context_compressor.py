"""Behavioral and adversarial tests for EL-2 selective context compressor (#8776)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.memory.cone_compactor import compact_context_for_role
from fractalpus.memory.cone_compactor import estimate_tokens as cone_estimate_tokens
from fractalpus.memory_cells.selective_context_compressor import (
    CompressedContext,
    compress_context_for_role,
    estimate_tokens,
)


def _build_large_multi_section_context() -> str:
    """Build a >6,000-character multi-section context across all priority tiers."""
    narrative_para = (
        "Background architecture overview describing how historical telemetry events flow "
        "through ingestion buffers and periodic summary pipelines across local workspaces. "
        "Additional historical notes mention routine formatting cleanups, docstring polishing, "
        "and non-urgent refactoring ideas that help orientation when plenty of room exists. "
    )
    sections = [
        "## [Safety] Core Guardrails",
        "[P0] Never force-push or bypass git safety hooks on main.",
        "Founder ruling: zero secrets or private host paths in tracked files.",
        "",
        "## [Hedge] Epistemic Hedges",
        "Caveat: live Windows latency spikes may cause timeout jitter under heavy load.",
        "blocked_if: upstream schema version changes without backward-compatible alias.",
        "Uncertain: optimal batch size on low-RAM laptops remains unverified.",
        "",
        "## [L0] Executive Scope",
        "- [L0] Approve quarterly roadmap milestones across all product tracks.",
        "- [L0] Assign L1 domain coordinators and track portfolio metrics.",
        "L0 executive notes: " + (narrative_para * 3),
        "",
        "## [L1] Domain Coordinator Notes",
        "- [L1] Decompose epic deliverables into disjoint L2 work packages.",
        "- [L1] Monitor cross-team dependency graphs and integration windows.",
        "L1 coordination prose: " + (narrative_para * 3),
        "",
        "## [L2] Focused Lead Directives",
        "- [L2] Verify worktree isolation before dispatching L3 builders.",
        "- [L2] Collect gate exit codes and open pull request for review.",
        "L2 lead narrative: " + (narrative_para * 3),
        "",
        "## [L3] Acceptance Criteria",
        "- [L3] Pure stdlib implementation with zero external dependencies.",
        "- [L3] Output must stay within budget_tokens for target role.",
        "",
        "## [worker] Leaf Worker Checklist",
        "- [worker] Keep diffs minimal and strictly inside assigned file globs.",
        "",
        "## Narrative Context",
        narrative_para * 10,
    ]
    return "\n".join(sections)


def test_6000_char_context_compressed_to_200_token_l3_budget() -> None:
    context = _build_large_multi_section_context()
    assert len(context) >= 6000

    res = compress_context_for_role(context, role="L3", budget_tokens=200)
    assert isinstance(res, CompressedContext)
    assert res.role == "l3"
    assert res.budget_tokens == 200
    assert res.estimated_tokens <= 200
    assert estimate_tokens(res.text) <= 200
    assert cone_estimate_tokens(res.text) <= 200
    assert res.budget_overflow is False
    assert res.overflow_tokens == 0
    assert res.compression_ratio < 0.25

    # 100% of safety invariants and founder rulings retained verbatim.
    assert "[P0] Never force-push or bypass git safety hooks on main." in res.text
    assert "Founder ruling: zero secrets or private host paths in tracked files." in res.text
    assert res.safety_retained == res.safety_total == 2

    # 100% of epistemic hedges retained verbatim.
    assert "Caveat: live Windows latency spikes may cause timeout jitter under heavy load." in res.text
    assert "blocked_if: upstream schema version changes without backward-compatible alias." in res.text
    assert "Uncertain: optimal batch size on low-RAM laptops remains unverified." in res.text
    assert res.hedge_retained == res.hedge_total == 3

    # Role-matched L3 assertions retained.
    assert "[L3] Pure stdlib implementation with zero external dependencies." in res.text
    assert res.role_assertions_retained >= 1

    # Unrelated role sections excluded.
    assert res.excluded_role_sections >= 3
    assert "Approve quarterly roadmap milestones" not in res.text
    assert "Decompose epic deliverables into disjoint L2" not in res.text
    assert "Verify worktree isolation before dispatching L3" not in res.text
    assert "Keep diffs minimal and strictly inside assigned file globs." not in res.text

    receipt = res.to_dict()
    for key in (
        "text",
        "role",
        "budget_tokens",
        "estimated_tokens",
        "input_chars",
        "output_chars",
        "input_tokens",
        "compression_ratio",
        "safety_retained",
        "safety_total",
        "hedge_retained",
        "hedge_total",
        "role_assertions_retained",
        "narrative_retained",
        "excluded_role_sections",
        "excluded_role_lines",
        "dropped_count",
        "deduped_count",
        "narrative_truncated",
        "budget_overflow",
        "overflow_tokens",
    ):
        assert key in receipt


def test_role_isolation_across_l0_l1_l2_l3_and_worker() -> None:
    context = _build_large_multi_section_context()
    role_markers = {
        "L0": "Approve quarterly roadmap milestones",
        "L1": "Decompose epic deliverables into disjoint L2",
        "L2": "Verify worktree isolation before dispatching L3",
        "L3": "Pure stdlib implementation with zero external dependencies",
        "worker": "Keep diffs minimal and strictly inside assigned file globs",
    }

    for target_role, own_marker in role_markers.items():
        res = compress_context_for_role(context, role=target_role, budget_tokens=220)
        assert res.estimated_tokens <= 220
        assert own_marker in res.text, f"{target_role} missing own assertion"
        for other_role, other_marker in role_markers.items():
            if other_role != target_role:
                assert other_marker not in res.text, f"{target_role} leaked {other_role} assertion"


def test_epistemic_hedges_preserved_verbatim_under_tight_budget() -> None:
    context = (
        "## Context\n"
        + ("Routine prose sentence describing minor cosmetic preferences. " * 25)
        + "\n"
        + "Assumption: cache entries are UTF-8 encoded.\n"
        + "Hypothesis: two passes reduce tail noise by half.\n"
        + "Unknown: behavior under concurrent symlink swaps.\n"
        + "This fallback may fail if disk space is exhausted.\n"
        + "Result is unverified on ARM hardware.\n"
    )
    res = compress_context_for_role(context, role="L3", budget_tokens=80)
    assert res.hedge_total == 5
    assert res.hedge_retained == 5
    for expected in (
        "Assumption: cache entries are UTF-8 encoded.",
        "Hypothesis: two passes reduce tail noise by half.",
        "Unknown: behavior under concurrent symlink swaps.",
        "This fallback may fail if disk space is exhausted.",
        "Result is unverified on ARM hardware.",
    ):
        assert expected in res.text
    assert res.estimated_tokens <= 80


def test_determinism_identical_outputs() -> None:
    context = _build_large_multi_section_context()
    first = compress_context_for_role(context, role="L3", budget_tokens=200)
    second = compress_context_for_role(context, role="L3", budget_tokens=200)
    assert first == second
    assert first.to_dict() == second.to_dict()


def test_cone_compactor_integration_entrypoint() -> None:
    context = _build_large_multi_section_context()
    direct = compress_context_for_role(context, role="L3", budget_tokens=200)
    wired = compact_context_for_role(context, role="L3", budget_tokens=200)
    assert wired == direct
    assert wired.estimated_tokens <= 200
    assert wired.safety_retained == 2
    assert wired.hedge_retained == 3


def test_edge_cases_empty_whitespace_unknown_role_unicode_and_tiny_budget() -> None:
    empty_res = compress_context_for_role("", role="L3", budget_tokens=200)
    assert empty_res.text == ""
    assert empty_res.estimated_tokens == 0
    assert empty_res.compression_ratio == 0.0
    assert empty_res.budget_overflow is False

    ws_res = compress_context_for_role("   \n\t\n  ", role="L3", budget_tokens=200)
    assert ws_res.text == ""
    assert ws_res.estimated_tokens == 0
    assert ws_res.budget_overflow is False

    # Unknown role excludes explicitly tagged L0/L1/L2/L3 sections but keeps untagged & safety/hedges.
    mixed = (
        "[safety] Hard rail: keep audit logs immutable.\n"
        "[L0] Executive-only directive.\n"
        "Untagged acceptance criterion must remain visible.\n"
        "Unicode prose with accents: cafe\u0301, na\u00efve, and arrows \u2192 ok.\n"
    )
    unk = compress_context_for_role(mixed, role="mystery_specialist", budget_tokens=150)
    assert unk.role == "mystery_specialist"
    assert "Hard rail: keep audit logs immutable." in unk.text
    assert "Executive-only directive." not in unk.text
    assert "Untagged acceptance criterion must remain visible." in unk.text
    assert "\u2192" in unk.text

    # Tiny budget where mandatory verbatim safety + hedge alone exceed budget.
    tiny_ctx = (
        "[P0] Safety invariant: never bypass authentication or permission checks.\n"
        "[hedge] Caveat: external API rate limits remain uncertain under burst traffic.\n"
        "Narrative sentence that must be dropped when budget overflows.\n"
    )
    tiny = compress_context_for_role(tiny_ctx, role="L3", budget_tokens=10)
    assert tiny.safety_retained == 1
    assert tiny.hedge_retained == 1
    assert tiny.budget_overflow is True
    assert tiny.overflow_tokens > 0
    assert "never bypass authentication" in tiny.text
    assert "rate limits remain uncertain" in tiny.text
    assert "Narrative sentence that must be dropped" not in tiny.text


def test_malformed_headers_and_deduplication_and_word_boundary_narrative() -> None:
    context = (
        "###    \n"
        "## [L3] Tasks\n"
        "- [L3] Deduplicate identical lines.\n"
        "- [L3]   deduplicate identical lines.\n"
        "Here is a single very long narrative sentence without punctuation breaks "
        "describing routine operational context that should trim cleanly on a word boundary "
        "rather than cutting right in the middle of an identifier token.\n"
    )
    res = compress_context_for_role(context, role="L3", budget_tokens=45)
    assert res.deduped_count == 1
    assert res.estimated_tokens <= 45
    assert "Deduplicate identical lines." in res.text
    if res.narrative_truncated:
        assert res.text.endswith(" ...")


def test_memory_cells_init_py_exists_for_wheel_parity() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    init_path = repo_root / "fractalpus" / "memory_cells" / "__init__.py"
    assert init_path.is_file(), (
        f"Missing __init__.py at {init_path}; memory_cells requires explicit __init__.py for wheel-packaging parity"
    )
