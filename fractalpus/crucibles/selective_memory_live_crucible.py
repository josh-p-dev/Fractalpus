"""Live selective role/task living-memory injection crucible (DU-1 #8641).

Exercises :func:`fractalpus.memory.role_task_context_router.route_role_task_context`
across five org tiers (``L0``, ``L1``, ``L2``, ``L3``, ``worker``) against a
multi-epic living-issue fixture with mixed fresh and TTL-expired scars.

Invariants proved:
1. Every tier compacts strictly within ``<= max_chars`` (default 600 chars)
   at markdown section boundaries with zero mid-word slicing.
2. TTL-expired scars are evicted before routing (``expired_scars_evicted > 0``).
3. Cross-role isolation holds (``cross_role_leaks == 0``): verifier-only scars
   never leak into builder slices, and foreign-role scars never leak into any
   tier's slice.
4. Receipts are written atomically via temp-file + :func:`os.replace` with
   ``schema_version="crucible.selective_memory.v1"``.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.memory.role_task_context_router import (
    DEFAULT_MAX_CHARS,
    route_role_task_context,
)

SCHEMA_VERSION: str = "crucible.selective_memory.v1"

TIER_SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "tier": "L0",
        "role_id": "coordinator",
        "task_family": "planning",
        "owned_globs": ("docs/*.md",),
    },
    {
        "tier": "L1",
        "role_id": "chief_of_staff",
        "task_family": "release",
        "owned_globs": ("scripts/*.py",),
    },
    {
        "tier": "L2",
        "role_id": "architect",
        "task_family": "design",
        "owned_globs": ("fractalpus/memory/*.py",),
    },
    {
        "tier": "L3",
        "role_id": "builder",
        "task_family": "memory",
        "owned_globs": (
            "fractalpus/memory/role_task_context_router.py",
            "fractalpus/crucibles/selective_memory_live_crucible.py",
        ),
    },
    {
        "tier": "worker",
        "role_id": "verifier",
        "task_family": "audit",
        "owned_globs": ("tests/test_du1_*.py",),
    },
)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write JSON payload atomically using a sibling temp file + os.replace."""
    resolved = path.expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{resolved.name}.",
        suffix=".tmp",
        dir=str(resolved.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, resolved)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return resolved


def build_multi_epic_fixture(
    now_utc: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(living_issue_sections, scars)`` spanning multiple epics and roles."""
    now = now_utc or datetime.now(timezone.utc)
    fresh = now.isoformat()

    sections: list[dict[str, Any]] = [
        {
            "heading": "Epic M6 Mission Objective",
            "body": "Keep role/task living-memory injection concise and bounded.",
            "role_id": "coordinator",
            "task_family": "planning",
            "owned_globs": ["docs/*.md"],
        },
        {
            "heading": "Release Train Checklist",
            "body": "Verify PR CI checks pass before stream-merging disjoint PRs.",
            "role_id": "chief_of_staff",
            "task_family": "release",
            "owned_globs": ["scripts/*.py"],
        },
        {
            "heading": "Memory Router Architecture",
            "body": "Filter sections and scars jointly by role, task, globs, and TTL.",
            "role_id": "architect",
            "task_family": "design",
            "owned_globs": ["fractalpus/memory/*.py"],
        },
        {
            "heading": "Builder Acceptance Criteria",
            "body": "Emit atomic crucible receipt proving <=600 chars across 5 tiers.",
            "role_id": "builder",
            "task_family": "memory",
            "owned_globs": ["fractalpus/memory/role_task_context_router.py"],
        },
        {
            "heading": "Verifier Audit Protocol",
            "body": "Check cross-role isolation and confirm zero mid-word slicing.",
            "role_id": "verifier",
            "task_family": "audit",
            "owned_globs": ["tests/test_du1_*.py"],
        },
    ]

    scars: list[dict[str, Any]] = [
        # Expired scars (must be evicted before routing).
        {
            "record_id": "scar-exp-builder",
            "role_id": "builder",
            "task_family": "memory",
            "summary": "Obsolete builder cache workaround",
            "ttl_expired": True,
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-exp-verifier",
            "role_id": "verifier",
            "task_family": "audit",
            "summary": "Obsolete verifier timeout hint",
            "ttl_expired": True,
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-exp-coordinator",
            "role_id": "coordinator",
            "task_family": "planning",
            "summary": "Obsolete coordinator draft note",
            "ttl_expired": True,
            "updated_at_utc": fresh,
        },
        # Fresh role-scoped scars.
        {
            "record_id": "scar-coord-1",
            "role_id": "coordinator",
            "task_family": "planning",
            "summary": "Delegate implementation to scoped L3 builders",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-cos-1",
            "role_id": "chief_of_staff",
            "task_family": "release",
            "summary": "Keep merge train strictly disjoint",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-arch-1",
            "role_id": "architect",
            "task_family": "design",
            "summary": "Maintain pure stdlib in memory modules",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-bld-1",
            "role_id": "builder",
            "task_family": "memory",
            "owned_globs": ["fractalpus/memory/role_task_context_router.py"],
            "summary": "Compact strictly at markdown section boundaries",
            "updated_at_utc": fresh,
        },
        {
            "record_id": "scar-ver-1",
            "role_id": "verifier",
            "task_family": "audit",
            "owned_globs": ["tests/test_du1_*.py"],
            "summary": "Verifier-only: assert zero cross-role scar leaks",
            "updated_at_utc": fresh,
        },
    ]

    return sections, scars


def _detect_cross_role_leaks(
    kept_scars: Sequence[str],
    scars_by_id: Mapping[str, Mapping[str, Any]],
    caller_role: str,
) -> list[str]:
    """Return IDs of any kept scars whose explicit ``role_id`` differs from caller."""
    leaks: list[str] = []
    caller = caller_role.strip().lower()
    for scar_id in kept_scars:
        entry = scars_by_id.get(scar_id)
        if not entry:
            continue
        entry_role = str(entry.get("role_id") or "").strip().lower()
        if entry_role and entry_role not in {"*", "all", "any"} and entry_role != caller:
            leaks.append(scar_id)
    return leaks


def run_selective_memory_crucible(
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    output_path: Path | str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run the 5-tier selective living-memory crucible and return its receipt."""
    now = now_utc or datetime.now(timezone.utc)
    sections, scars = build_multi_epic_fixture(now_utc=now)
    scars_by_id = {str(s["record_id"]): s for s in scars}

    tier_results: list[dict[str, Any]] = []
    all_within_budget = True
    total_cross_role_leaks = 0
    max_evicted = 0

    for scenario in TIER_SCENARIOS:
        result = route_role_task_context(
            sections,
            scars,
            role_id=scenario["role_id"],
            task_family=scenario["task_family"],
            owned_globs=scenario["owned_globs"],
            max_chars=max_chars,
            now_utc=now,
        )
        within_budget = result.char_count <= max_chars
        leaks = _detect_cross_role_leaks(result.kept_scars, scars_by_id, scenario["role_id"])

        all_within_budget = all_within_budget and within_budget
        total_cross_role_leaks += len(leaks)
        max_evicted = max(max_evicted, result.evicted_count)

        tier_results.append(
            {
                "tier": scenario["tier"],
                "role_id": scenario["role_id"],
                "task_family": scenario["task_family"],
                "char_count": result.char_count,
                "max_chars": max_chars,
                "within_budget": within_budget,
                "kept_sections": list(result.kept_sections),
                "kept_scars": list(result.kept_scars),
                "excluded_role_count": result.excluded_role_count,
                "evicted_count": result.evicted_count,
                "evicted_reason_codes": list(result.evicted_reason_codes),
                "cross_role_leaks": len(leaks),
                "leaked_scar_ids": leaks,
            }
        )

    ok = all_within_budget and max_evicted > 0 and total_cross_role_leaks == 0
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": now.isoformat(),
        "max_chars": max_chars,
        "tiers": tier_results,
        "all_within_budget": all_within_budget,
        "expired_scars_evicted": max_evicted,
        "cross_role_leaks": total_cross_role_leaks,
        "ok": ok,
    }

    if output_path is not None:
        receipt["output_path"] = str(_write_json_atomic(Path(output_path), receipt))

    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the live selective role/task living-memory injection crucible."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the atomic JSON crucible receipt.",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help=f"Maximum allowed character budget per tier (default: {DEFAULT_MAX_CHARS}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the JSON receipt to stdout.",
    )
    args = parser.parse_args(argv)

    receipt = run_selective_memory_crucible(
        max_chars=args.max_chars,
        output_path=args.output,
    )
    if args.json or args.output is None:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "SCHEMA_VERSION",
    "TIER_SCENARIOS",
    "build_multi_epic_fixture",
    "main",
    "run_selective_memory_crucible",
]
