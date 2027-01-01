"""Behavioral & falsification tests for role/task living-memory context router (DO-1 #8576)."""

from __future__ import annotations

from datetime import datetime, timezone

from fractalpus.memory.role_task_context_router import (
    DEFAULT_MAX_CHARS,
    route_role_task_context,
)
from fractalpus.memory.scar_eviction_policy import (
    apply_scar_eviction_policy,
    evaluate_scar_eviction,
)


def test_ten_mixed_scars_evicts_expired_excludes_other_roles_keeps_matching() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    fresh = now.isoformat()
    scars = [
        # 3 expired scars (must be pruned before routing and counted in evicted_count)
        {
            "record_id": "scar-exp-1",
            "role_id": "builder",
            "task_family": "memory",
            "summary": "Expired builder cache hint",
            "ttl_expired": True,
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-exp-2",
            "role_id": "verifier",
            "task_family": "memory",
            "summary": "Expired verifier hint",
            "ttl_expired": True,
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-exp-3",
            "role_id": "builder",
            "task_family": "memory",
            "summary": "Expired TTL without timestamp",
            "ttl_expired": True,
        },
        # 4 unrelated-role scars (must be excluded from builder context)
        {
            "record_id": "scar-ver-1",
            "role_id": "verifier",
            "task_family": "audit",
            "summary": "Verifier-only audit checklist item",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-arch-1",
            "role_id": "architect",
            "task_family": "design",
            "summary": "Architect-only RFC template note",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-ops-1",
            "role_id": "chief_of_staff",
            "task_family": "release",
            "summary": "CoS-only merge train note",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-scout-1",
            "role_id": "scout",
            "task_family": "research",
            "summary": "Scout-only survey instruction",
            "updated_at_utc": fresh,
        },
        # 3 matching-role scars (must be preserved)
        {
            "record_id": "scar-bld-1",
            "role_id": "builder",
            "task_family": "memory",
            "owned_globs": ["fractalpus/memory/*.py"],
            "summary": "Preserve pure stdlib in memory modules",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-bld-2",
            "role_id": "builder",
            "task_family": "memory",
            "owned_globs": ["tests/test_do1_*.py"],
            "summary": "Verify TTL eviction records reason codes",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-bld-3",
            "role_id": "builder",
            "task_family": "memory",
            "summary": "Compact context on markdown section boundaries",
            "updated_at_utc": fresh,
        },
    ]

    sections = [
        {
            "heading": "Builder Acceptance Criteria",
            "body": "Filter living-issue sections and scars by role, task, globs, and TTL.",
            "role_id": "builder",
            "task_family": "memory",
            "owned_globs": ["fractalpus/memory/role_task_context_router.py"],
        },
        {
            "heading": "Architect Notes",
            "body": "Unrelated architect design notes that must not crowd out builder criteria.",
            "role_id": "architect",
            "task_family": "design",
        },
    ]

    result = route_role_task_context(
        sections,
        scars,
        role_id="builder",
        task_family="memory",
        owned_globs=["fractalpus/memory/role_task_context_router.py", "tests/test_do1_role_task_context_router.py"],
        max_chars=DEFAULT_MAX_CHARS,
        now_utc=now,
    )

    assert result.evicted_count == 3
    assert "ttl_expired" in result.evicted_reason_codes
    assert result.excluded_role_count == 5  # 4 other-role scars + 1 architect section
    assert result.char_count <= 600
    assert len(result.text) <= 600
    assert "scar-bld-1" in result.kept_scars
    assert "scar-bld-2" in result.kept_scars
    assert "scar-bld-3" in result.kept_scars
    assert "scar-exp-1" not in result.text
    assert "scar-ver-1" not in result.text
    assert "scar-arch-1" not in result.text
    assert "Builder Acceptance Criteria" in result.kept_sections
    assert "Architect Notes" not in result.kept_sections


def test_ttl_expired_direct_eviction_and_safety_rail_protection() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    expired = {
        "record_id": "scar-ttl-gone",
        "summary": "Temporary workaround expired",
        "ttl_expired": True,
        "updated_at_utc": now.isoformat(),
    }
    safety = {
        "record_id": "p0-safety-rail",
        "summary": "P0 guardrail: never leak secrets",
        "severity": "p0",
        "ttl_expired": True,
        "updated_at_utc": now.isoformat(),
    }

    d_exp = evaluate_scar_eviction(expired, now_utc=now)
    assert d_exp.action == "evict"
    assert "ttl_expired" in d_exp.reason_codes

    report = apply_scar_eviction_policy([expired, safety], now_utc=now)
    assert report.evicted_count == 1
    assert report.kept_count == 1
    assert report.kept_entries[0]["record_id"] == "p0-safety-rail"


def test_compaction_stops_at_markdown_section_boundary_without_mid_word_slicing() -> None:
    sec_a = {
        "heading": "Section Alpha",
        "body": "Keep this complete invariant sentence intact.",
        "role_id": "builder",
    }
    sec_b = {
        "heading": "Section Beta",
        "body": "This second section is intentionally long so that including it would exceed the tight budget limit.",
        "role_id": "builder",
    }
    result = route_role_task_context(
        [sec_a, sec_b],
        [],
        role_id="builder",
        max_chars=80,
    )
    assert result.char_count <= 80
    assert result.kept_sections == ("Section Alpha",)
    assert "Section Beta" not in result.text
    assert result.text.endswith("intact.")
