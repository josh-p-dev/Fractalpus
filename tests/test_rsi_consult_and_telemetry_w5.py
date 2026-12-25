"""Regression & unit tests for Issues #1583 and #1584.

Covers:
1. ``fractalpus.rsi.consult`` SmartScripts ``"skills"`` schema, unhealthy/disabled
   filtering, bounded fallbacks (dot-notation ``v1.manifest.json``, nested
   ``v1/manifest.json``, direct ``manifest.json``, ``health.json``,
   ``graveyard.jsonl`` deduplication), cache invalidation on fallback mutations,
   deterministic sorted ``pcp/`` walk under the 120-file cap, and strict
   ``<= 900`` char prompt budget.
2. ``fractalpus.rsi.harvest.harvest_wave`` fail-open index refresh: ``dry_run``
   does not materialize indexes, live run atomically writes deduped active
   ``graveyard_scars_index.json`` and healthy ``capability_index.json``, stale
   refresh vs fresh skip, and malformed source fail-open handling.
3. ``fractalpus.rsi.telemetry_miner.TelemetryMiner`` anonymized Wave 1-4 schema
   alignment: ``pr_merged`` variants + negative controls, CI bool/int/fraction/
   list/nested/fallback parsing, ``model_tier`` fallback chain, steps &
   compactions fallback vs multi-conv sum, ``duration_s`` aliases & timestamp
   diffs, ``retry_count``/``stall_seconds``/``budget_utilization``/``gear``,
   legacy backward compatibility, and path/secret sanitization.

All tests operate strictly inside isolated ``tmp_path`` sandboxes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import pytest

# Ensure the worktree shadows any external editable install.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path or sys.path[0] != str(REPO_ROOT):
    sys.path.insert(0, str(REPO_ROOT))


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(json.dumps(rec, sort_keys=True) + "\n" for rec in records)
    path.write_text(content, encoding="utf-8")
    return path


def _write_raw(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _bump_mtime(path: Path, delta_s: float = 5.0) -> None:
    st = path.stat()
    new_ns = st.st_mtime_ns + int(delta_s * 1_000_000_000)
    os.utime(path, ns=(new_ns, new_ns))


def _set_mtime_ns(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


# ---------------------------------------------------------------------------
# 1. rsi consult (fractalpus/rsi/consult.py) — Issue #1583
# ---------------------------------------------------------------------------


class TestRsiConsultIssue1583:
    def test_skills_schema_and_filtering(self, tmp_path: Path) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        ops_dir = tmp_path / ".ops"
        index_path = ops_dir / "smartscripts" / "capability_index.json"
        _write_json(
            index_path,
            {
                "schema_version": "1.0",
                "skills": [
                    {
                        "skill_id": "pre-pr-verify",
                        "workflow_name": "Verify Pull Request Suite",
                        "script_filename": "run_verify.py",
                        "steps": [{"action": "pytest_check"}],
                        "health_state": "healthy",
                    },
                    {
                        "skill_id": "bad-health-state",
                        "workflow_name": "Unhealthy State Skill",
                        "script_filename": "bad_state.py",
                        "health_state": "quarantined",
                    },
                    {
                        "skill_id": "bad-degraded-state",
                        "workflow_name": "Degraded State Skill",
                        "script_filename": "bad_deg_state.py",
                        "health_state": "degraded",
                    },
                    {
                        "skill_id": "bad-retired-state",
                        "workflow_name": "Retired State Skill",
                        "script_filename": "bad_ret_state.py",
                        "health_state": "retired",
                    },
                    {
                        "skill_id": "bad-quarantined-flag",
                        "workflow_name": "Quarantined Flag Skill",
                        "script_filename": "bad_qflag.py",
                        "health_state": "healthy",
                        "quarantined": True,
                    },
                    {
                        "skill_id": "bad-degraded-flag",
                        "workflow_name": "Degraded Flag Skill",
                        "script_filename": "bad_dflag.py",
                        "health_state": "healthy",
                        "degraded": True,
                    },
                    {
                        "skill_id": "bad-disabled-flag",
                        "workflow_name": "Disabled Flag Skill",
                        "script_filename": "bad_dis.py",
                        "health_state": "healthy",
                        "enabled": False,
                    },
                    {
                        "skill_id": "bad-rollback-flag",
                        "workflow_name": "Rollback Disabled Skill",
                        "script_filename": "bad_rb.py",
                        "health_state": "healthy",
                        "rollback_disabled": True,
                    },
                ],
            },
        )

        # Match by step action / script_filename / workflow_name.
        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s1",
            level="L3",
            role="worker",
            owned_globs=("fractalpus/*.py",),
            tags=("pytest_check",),
            brief_text="Run verify pull request suite before merging",
            wave_id="w5-skills",
            use_cache=False,
        )
        block = res["prompt_block"]
        assert len(block) <= MAX_TOTAL_CHARS
        assert "pre-pr-verify" in block
        assert "Verify Pull Request Suite" in block
        for forbidden in (
            "bad-health-state",
            "bad-degraded-state",
            "bad-retired-state",
            "bad-quarantined-flag",
            "bad-degraded-flag",
            "bad-disabled-flag",
            "bad-rollback-flag",
        ):
            assert forbidden not in block

    def test_skills_schema_searchable_by_script_filename_and_step_action(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import consult_context

        ops_dir = tmp_path / ".ops"
        _write_json(
            ops_dir / "smartscripts" / "capability_index.json",
            {
                "schema_version": "1.0",
                "skills": [
                    {
                        "skill_id": "lint-gate",
                        "workflow_name": "Static Hygiene Gate",
                        "script_filename": "hygiene_runner.py",
                        "steps": [{"action": "ruff_audit"}],
                        "health_state": "healthy",
                    }
                ],
            },
        )

        res_cmd = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            brief_text="invoke hygiene_runner.py",
            use_cache=False,
        )
        assert "lint-gate" in res_cmd["prompt_block"]

        res_step = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            brief_text="run ruff_audit check",
            use_cache=False,
        )
        assert "lint-gate" in res_step["prompt_block"]

    @pytest.mark.parametrize("index_mode", ["absent", "corrupt"])
    def test_smartscripts_fallback_dot_notation_manifest(
        self, tmp_path: Path, index_mode: str
    ) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        ops_dir = tmp_path / ".ops"
        ss_root = ops_dir / "smartscripts"
        if index_mode == "corrupt":
            _write_raw(ss_root / "capability_index.json", "{not-valid-json")

        skill_dir = ss_root / "dot-skill"
        _write_json(
            skill_dir / "active.json",
            {"active_version": 1, "skill_id": "dot-skill"},
        )
        _write_json(
            skill_dir / "v1.manifest.json",
            {
                "skill_id": "dot-skill",
                "workflow_name": "Dot Notation Workflow",
                "script_filename": "dot_runner.py",
                "tags": ["verify", "dotlayout"],
                "steps": [{"action": "smoke_check"}],
                "enabled": True,
                "degraded": False,
                "rollback_disabled": False,
            },
        )

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("dotlayout",),
            brief_text="Execute dot notation workflow",
            wave_id=f"w5-dot-{index_mode}",
            use_cache=False,
        )
        assert len(res["prompt_block"]) <= MAX_TOTAL_CHARS
        assert "dot-skill" in res["prompt_block"]
        assert "Dot Notation Workflow" in res["prompt_block"]

    def test_smartscripts_fallback_nested_v1_and_direct_manifest_layouts(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        ops_dir = tmp_path / ".ops"
        ss_root = ops_dir / "smartscripts"

        # Nested v1/manifest.json layout
        nested_dir = ss_root / "nested-skill"
        _write_json(
            nested_dir / "active.json",
            {"active_version": 1, "skill_id": "nested-skill"},
        )
        _write_json(
            nested_dir / "v1" / "manifest.json",
            {
                "skill_id": "nested-skill",
                "workflow_name": "Nested V1 Workflow",
                "script_filename": "nested_run.py",
                "tags": ["layouttest"],
                "steps": [{"action": "nested_step"}],
                "enabled": True,
            },
        )

        # Direct manifest.json layout (no active.json)
        direct_dir = ss_root / "direct-skill"
        _write_json(
            direct_dir / "manifest.json",
            {
                "skill_id": "direct-skill",
                "workflow_name": "Direct Manifest Workflow",
                "script_filename": "direct_run.py",
                "tags": ["layouttest"],
                "steps": [{"action": "direct_step"}],
                "enabled": True,
            },
        )

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("layouttest",),
            brief_text="Run layouttest workflows",
            wave_id="w5-layouts",
            use_cache=False,
        )
        assert len(res["prompt_block"]) <= MAX_TOTAL_CHARS
        assert "nested-skill" in res["prompt_block"]
        assert "direct-skill" in res["prompt_block"]

    @pytest.mark.parametrize(
        "health_payload",
        [
            {"health_state": "unhealthy"},
            {"health_state": "quarantined"},
            {"health_state": "degraded"},
            {"health_state": "healthy", "quarantined": True},
            {"health_state": "healthy", "degraded": True},
            {"health_state": "healthy", "enabled": False},
        ],
    )
    def test_smartscripts_fallback_respects_health_json(
        self, tmp_path: Path, health_payload: dict[str, Any]
    ) -> None:
        from fractalpus.rsi.consult import consult_context

        ops_dir = tmp_path / ".ops"
        ss_root = ops_dir / "smartscripts"

        bad_dir = ss_root / "sick-skill"
        _write_json(bad_dir / "active.json", {"active_version": 1, "skill_id": "sick-skill"})
        _write_json(
            bad_dir / "v1.manifest.json",
            {
                "skill_id": "sick-skill",
                "workflow_name": "Should Be Excluded",
                "script_filename": "sick.py",
                "tags": ["healthtest"],
                "enabled": True,
            },
        )
        _write_json(bad_dir / "health.json", health_payload)

        good_dir = ss_root / "healthy-skill"
        _write_json(
            good_dir / "active.json", {"active_version": 1, "skill_id": "healthy-skill"}
        )
        _write_json(
            good_dir / "v1.manifest.json",
            {
                "skill_id": "healthy-skill",
                "workflow_name": "Should Appear",
                "script_filename": "healthy.py",
                "tags": ["healthtest"],
                "enabled": True,
            },
        )
        _write_json(good_dir / "health.json", {"health_state": "healthy"})

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("healthtest",),
            brief_text="Run healthtest skill",
            use_cache=False,
        )
        assert "healthy-skill" in res["prompt_block"]
        assert "sick-skill" not in res["prompt_block"]

    @pytest.mark.parametrize("index_mode", ["absent", "corrupt"])
    def test_graveyard_jsonl_fallback_and_dedup_latest_state(
        self, tmp_path: Path, index_mode: str
    ) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        ops_dir = tmp_path / ".ops"
        if index_mode == "corrupt":
            _write_raw(ops_dir / "graveyard_scars_index.json", "[broken")

        _write_jsonl(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": "scar-live",
                    "title": "Check worktree branch before edit",
                    "status": "active",
                    "tags": ["branchcheck"],
                },
                {
                    "id": "scar-retired",
                    "title": "Legacy retired rule",
                    "status": "active",
                    "tags": ["branchcheck"],
                },
                {
                    "id": "scar-inactive",
                    "title": "Soon inactive rule",
                    "status": "active",
                    "tags": ["branchcheck"],
                },
                {
                    "scar_id": "scar-bool-off",
                    "title": "Soon disabled bool rule",
                    "active": True,
                    "tags": ["branchcheck"],
                },
                # Later records supersede earlier active records:
                {
                    "id": "scar-retired",
                    "title": "Legacy retired rule",
                    "status": "retired",
                    "tags": ["branchcheck"],
                },
                {
                    "id": "scar-inactive",
                    "title": "Soon inactive rule",
                    "status": "inactive",
                    "tags": ["branchcheck"],
                },
                {
                    "scar_id": "scar-bool-off",
                    "title": "Soon disabled bool rule",
                    "active": False,
                    "tags": ["branchcheck"],
                },
                {
                    "id": "scar-live",
                    "title": "Updated live worktree scar advice",
                    "status": "active",
                    "tags": ["branchcheck"],
                },
            ],
        )

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("branchcheck",),
            brief_text="Perform branchcheck before editing",
            wave_id=f"w5-gy-{index_mode}",
            use_cache=False,
        )
        block = res["prompt_block"]
        assert len(block) <= MAX_TOTAL_CHARS
        assert "scar-live" in block
        assert "Updated live worktree scar advice" in block
        assert "scar-retired" not in block
        assert "scar-inactive" not in block
        assert "scar-bool-off" not in block

    def test_cache_invalidation_on_fallback_graveyard_and_smartscript_changes(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import consult_context

        ops_dir = tmp_path / ".ops"
        gy_path = ops_dir / "graveyard.jsonl"
        skill_dir = ops_dir / "smartscripts" / "cache-skill"
        active_path = skill_dir / "active.json"
        manifest_v1 = skill_dir / "v1.manifest.json"
        manifest_v2 = skill_dir / "v2.manifest.json"

        _write_jsonl(
            gy_path,
            [
                {
                    "id": "scar-alpha",
                    "title": "Alpha scar advice",
                    "status": "active",
                    "tags": ["cachetest"],
                }
            ],
        )
        _write_json(active_path, {"active_version": 1, "skill_id": "cache-skill"})
        _write_json(
            manifest_v1,
            {
                "skill_id": "cache-skill",
                "workflow_name": "Cache Skill V1",
                "script_filename": "run_v1.py",
                "tags": ["cachetest"],
                "enabled": True,
            },
        )

        kwargs = dict(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s-cache",
            level="L3",
            role="worker",
            tags=("cachetest",),
            brief_text="Run cachetest workflow",
            wave_id="w5-cache",
            use_cache=True,
        )

        r1 = consult_context(**kwargs)
        assert r1["cache_hit"] is False
        assert "Alpha scar advice" in r1["prompt_block"]
        assert "Cache Skill V1" in r1["prompt_block"]

        r2 = consult_context(**kwargs)
        assert r2["cache_hit"] is True
        assert r2["prompt_block"] == r1["prompt_block"]

        # 1) Mutate fallback graveyard.jsonl -> cache must invalidate.
        time.sleep(0.02)
        _write_jsonl(
            gy_path,
            [
                {
                    "id": "scar-alpha",
                    "title": "Alpha scar UPDATED advice text",
                    "status": "active",
                    "tags": ["cachetest"],
                }
            ],
        )
        _bump_mtime(gy_path, 2.0)

        r3 = consult_context(**kwargs)
        assert r3["cache_hit"] is False
        assert "Alpha scar UPDATED advice text" in r3["prompt_block"]

        # 2) Mutate fallback v1.manifest.json -> cache must invalidate.
        time.sleep(0.02)
        _write_json(
            manifest_v1,
            {
                "skill_id": "cache-skill",
                "workflow_name": "Cache Skill V1 Mutated Workflow",
                "script_filename": "run_v1.py",
                "tags": ["cachetest"],
                "enabled": True,
            },
        )
        _bump_mtime(manifest_v1, 4.0)

        r4 = consult_context(**kwargs)
        assert r4["cache_hit"] is False
        assert "Cache Skill V1 Mutated Workflow" in r4["prompt_block"]

        # 3) Mutate fallback active.json -> v2 -> cache must invalidate.
        time.sleep(0.02)
        _write_json(
            manifest_v2,
            {
                "skill_id": "cache-skill",
                "workflow_name": "Cache Skill V2 Active",
                "script_filename": "run_v2.py",
                "tags": ["cachetest"],
                "enabled": True,
            },
        )
        _write_json(active_path, {"active_version": 2, "skill_id": "cache-skill"})
        _bump_mtime(active_path, 6.0)

        r5 = consult_context(**kwargs)
        assert r5["cache_hit"] is False
        assert "Cache Skill V2 Active" in r5["prompt_block"]

    def test_deterministic_sorted_pcp_walk_under_120_file_cap(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        def _seed_tree(root: Path, reverse_create: bool) -> None:
            pcp_dir = root / "pcp"
            entries: list[Path] = []
            # 10 lexicographically early files in dir "a_early"
            for i in range(10):
                entries.append(pcp_dir / "a_early" / f"doc_{i:03d}_needle.md")
            # 130 filler files in dir "b_mid" (total > 120 cap)
            for i in range(130):
                entries.append(pcp_dir / "b_mid" / f"filler_{i:03d}_needle.md")
            # 5 lexicographically late files in dir "z_late" (must be cut off by 120 cap)
            for i in range(5):
                entries.append(pcp_dir / "z_late" / f"late_{i:03d}_needle.md")

            ordered = list(reversed(entries)) if reverse_create else entries
            for p in ordered:
                _write_raw(p, f"# {p.stem}\n")

        root_fwd = tmp_path / "fwd"
        root_rev = tmp_path / "rev"
        _seed_tree(root_fwd, reverse_create=False)
        _seed_tree(root_rev, reverse_create=True)

        r_fwd = consult_context(
            repo_root=root_fwd,
            ops_dir=root_fwd / ".ops",
            tags=("needle",),
            brief_text="Lookup needle prior art docs",
            use_cache=False,
        )
        r_rev = consult_context(
            repo_root=root_rev,
            ops_dir=root_rev / ".ops",
            tags=("needle",),
            brief_text="Lookup needle prior art docs",
            use_cache=False,
        )

        assert len(r_fwd["prompt_block"]) <= MAX_TOTAL_CHARS
        assert r_fwd["prompt_block"] == r_rev["prompt_block"]
        assert "a_early/doc_000_needle.md" in r_fwd["prompt_block"]
        assert "z_late/" not in r_fwd["prompt_block"]

    def test_prompt_block_strictly_bounded_at_max_total_chars(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import MAX_TOTAL_CHARS, consult_context

        assert MAX_TOTAL_CHARS == 900
        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": f"scar-{i:02d}",
                    "title": f"Long scar title {i} " + ("detail " * 30),
                    "antibody_advice": "Apply strict verification " + ("step " * 30),
                    "status": "active",
                    "tags": ["budgetstress"],
                }
                for i in range(25)
            ],
        )
        _write_json(
            ops_dir / "smartscripts" / "capability_index.json",
            {
                "skills": [
                    {
                        "skill_id": f"skill-{i:02d}",
                        "workflow_name": f"Long workflow name {i} " + ("check " * 20),
                        "script_filename": f"run_{i}.py",
                        "tags": ["budgetstress"],
                        "health_state": "healthy",
                    }
                    for i in range(20)
                ]
            },
        )
        for i in range(20):
            _write_raw(
                tmp_path / "pcp" / f"budgetstress_long_prior_art_{i:02d}.md",
                "# Prior art\n",
            )

        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("budgetstress",),
            brief_text="Run budgetstress full context test",
            max_chars=5000,  # even requesting > 900 must clamp to MAX_TOTAL_CHARS
            use_cache=False,
        )
        assert len(res["prompt_block"]) <= MAX_TOTAL_CHARS
        assert res["chars"] == len(res["prompt_block"])

    def test_enrich_launch_brief_skips_duplicate_scars_but_keeps_skills_and_prior_art(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import enrich_launch_brief

        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": "scar-dup-01",
                    "title": "Avoid duplicate scar injection",
                    "status": "active",
                    "tags": ["dedupcheck"],
                }
            ],
        )
        _write_json(
            ops_dir / "smartscripts" / "capability_index.json",
            {
                "skills": [
                    {
                        "skill_id": "dedup-skill",
                        "workflow_name": "DedupCheck Workflow",
                        "script_filename": "dedup_run.py",
                        "tags": ["dedupcheck"],
                        "health_state": "healthy",
                    }
                ]
            },
        )
        _write_raw(tmp_path / "pcp" / "dedupcheck_guide.md", "# Prior Art\n")

        brief_with_scars = (
            "Task brief for dedupcheck.\n\n"
            "## Relevant Graveyard Scars (receipt_verified)\n"
            "- [scar-dup-01] Existing scar\n"
        )
        enriched = enrich_launch_brief(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s-dedup",
            level="L3",
            role="worker",
            owned_globs=("fractalpus/*.py",),
            tags=("dedupcheck",),
            brief_text=brief_with_scars,
            wave_id="w5-dedup",
        )
        assert "### Active Scars" not in enriched
        assert "### SmartScripts" in enriched
        assert "dedup-skill" in enriched
        assert "### Prior Art" in enriched
        assert "pcp/dedupcheck_guide.md" in enriched

        brief_without_scars = "Task brief for dedupcheck without scars."
        enriched_plain = enrich_launch_brief(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot="s-dedup",
            level="L3",
            role="worker",
            owned_globs=("fractalpus/*.py",),
            tags=("dedupcheck",),
            brief_text=brief_without_scars,
            wave_id="w5-dedup",
        )
        assert "### Active Scars" in enriched_plain
        assert "scar-dup-01" in enriched_plain

    def test_is_active_scar_excludes_unverified_superseded_and_invalid_entries(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.consult import _is_active_scar, consult_context

        assert _is_active_scar({"id": "s-ok", "status": "active"}) is True
        assert (
            _is_active_scar(
                {"id": "s-unver", "status": "active", "trust_tier": "unverified_note"}
            )
            is False
        )
        assert (
            _is_active_scar(
                {"id": "s-noreceipt", "status": "active", "receipt_verified": False}
            )
            is False
        )
        assert (
            _is_active_scar(
                {"id": "s-sup", "status": "active", "superseded_by": "scar-next"}
            )
            is False
        )
        assert (
            _is_active_scar(
                {
                    "id": "s-inv",
                    "status": "active",
                    "invalid_at": "2026-12-20T00:00:00Z",
                }
            )
            is False
        )

        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": "scar-verified-keep",
                    "title": "Keep active verified scar",
                    "status": "active",
                    "trust_tier": "receipt_verified",
                    "receipt_verified": True,
                    "tags": ["scarfilter"],
                },
                {
                    "id": "scar-unverified-note",
                    "title": "Exclude unverified note",
                    "status": "active",
                    "trust_tier": "unverified_note",
                    "tags": ["scarfilter"],
                },
                {
                    "id": "scar-receipt-false",
                    "title": "Exclude receipt_verified false",
                    "status": "active",
                    "receipt_verified": False,
                    "tags": ["scarfilter"],
                },
                {
                    "id": "scar-superseded",
                    "title": "Exclude superseded scar",
                    "status": "active",
                    "superseded_by": "scar-verified-keep",
                    "tags": ["scarfilter"],
                },
                {
                    "id": "scar-invalid-at",
                    "title": "Exclude invalid_at scar",
                    "status": "active",
                    "invalid_at": "2026-12-20T00:00:00Z",
                    "tags": ["scarfilter"],
                },
            ],
        )
        res = consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            tags=("scarfilter",),
            brief_text="Run scarfilter check",
            use_cache=False,
        )
        block = res["prompt_block"]
        assert "scar-verified-keep" in block
        for excluded in (
            "scar-unverified-note",
            "scar-receipt-false",
            "scar-superseded",
            "scar-invalid-at",
        ):
            assert excluded not in block


# ---------------------------------------------------------------------------
# 2. harvest_wave (fractalpus/rsi/harvest.py) — Issue #1583
# ---------------------------------------------------------------------------


class TestHarvestWaveIndexRefreshIssue1583:
    def _seed_sources(self, ops_dir: Path) -> tuple[Path, Path]:
        gy_path = _write_jsonl(
            ops_dir / "graveyard.jsonl",
            [
                {
                    "id": "scar-keep",
                    "title": "Keep this active scar",
                    "status": "active",
                    "tags": ["ci"],
                },
                {
                    "id": "scar-drop",
                    "title": "Superseded scar",
                    "status": "active",
                    "tags": ["ci"],
                },
                {
                    "id": "scar-drop",
                    "title": "Superseded scar",
                    "status": "retired",
                    "tags": ["ci"],
                },
                {
                    "scar_id": "scar-bool-drop",
                    "title": "Disabled via active=false",
                    "active": False,
                    "tags": ["ci"],
                },
            ],
        )

        ss_root = ops_dir / "smartscripts"
        # Healthy active skill
        healthy_dir = ss_root / "alpha-healthy"
        _write_json(
            healthy_dir / "active.json",
            {"active_version": 1, "skill_id": "alpha-healthy"},
        )
        _write_json(
            healthy_dir / "v1.manifest.json",
            {
                "skill_id": "alpha-healthy",
                "workflow_name": "Alpha Healthy Workflow",
                "script_filename": "alpha.py",
                "steps": [{"action": "verify"}],
                "enabled": True,
                "degraded": False,
                "rollback_disabled": False,
            },
        )
        _write_json(healthy_dir / "health.json", {"health_state": "healthy"})

        # Quarantined skill via health.json
        q_dir = ss_root / "beta-quarantined"
        _write_json(
            q_dir / "active.json",
            {"active_version": 1, "skill_id": "beta-quarantined"},
        )
        _write_json(
            q_dir / "v1.manifest.json",
            {
                "skill_id": "beta-quarantined",
                "workflow_name": "Beta Quarantined",
                "script_filename": "beta.py",
                "enabled": True,
            },
        )
        _write_json(q_dir / "health.json", {"health_state": "quarantined"})

        # Disabled skill via manifest
        dis_dir = ss_root / "gamma-disabled"
        _write_json(
            dis_dir / "active.json",
            {"active_version": 1, "skill_id": "gamma-disabled"},
        )
        _write_json(
            dis_dir / "v1.manifest.json",
            {
                "skill_id": "gamma-disabled",
                "workflow_name": "Gamma Disabled",
                "script_filename": "gamma.py",
                "enabled": False,
            },
        )

        return gy_path, ss_root

    def test_dry_run_does_not_write_indexes(self, tmp_path: Path) -> None:
        from fractalpus.rsi.harvest import harvest_wave

        ops_dir = tmp_path / ".ops"
        self._seed_sources(ops_dir)

        snap = harvest_wave(ops_dir, wave_id="w5-dry", dry_run=True)
        assert snap["dry_run"] is True
        assert not (ops_dir / "graveyard_scars_index.json").exists()
        assert not (ops_dir / "smartscripts" / "capability_index.json").exists()

    def test_live_run_materializes_deduped_scars_and_healthy_skills(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.harvest import harvest_wave

        ops_dir = tmp_path / ".ops"
        self._seed_sources(ops_dir)

        snap = harvest_wave(ops_dir, wave_id="w5-live", dry_run=False)
        assert snap["dry_run"] is False

        scars_index = ops_dir / "graveyard_scars_index.json"
        cap_index = ops_dir / "smartscripts" / "capability_index.json"
        assert scars_index.is_file()
        assert cap_index.is_file()

        scars_data = json.loads(scars_index.read_text(encoding="utf-8"))
        scars_list = scars_data["scars"]
        scar_ids = [s.get("id") or s.get("scar_id") for s in scars_list]
        assert scar_ids == ["scar-keep"]

        cap_data = json.loads(cap_index.read_text(encoding="utf-8"))
        assert "skills" in cap_data
        skill_ids = [s["skill_id"] for s in cap_data["skills"]]
        assert skill_ids == ["alpha-healthy"]
        assert cap_data["skills"][0]["workflow_name"] == "Alpha Healthy Workflow"
        assert cap_data["skills"][0]["health_state"] == "healthy"

    def test_stale_index_refreshed_and_fresh_index_skipped(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.harvest import harvest_wave

        ops_dir = tmp_path / ".ops"
        gy_path, ss_root = self._seed_sources(ops_dir)
        scars_index = ops_dir / "graveyard_scars_index.json"
        cap_index = ss_root / "capability_index.json"

        harvest_wave(ops_dir, wave_id="w5-init", dry_run=False)
        assert scars_index.is_file()
        assert cap_index.is_file()

        # Make indexes clearly newer than sources -> second harvest should skip rewriting.
        future_ns = max(gy_path.stat().st_mtime_ns, (ss_root / "alpha-healthy" / "v1.manifest.json").stat().st_mtime_ns) + 10_000_000_000
        _set_mtime_ns(scars_index, future_ns)
        _set_mtime_ns(cap_index, future_ns)
        scars_raw_before = scars_index.read_text(encoding="utf-8")
        cap_raw_before = cap_index.read_text(encoding="utf-8")

        harvest_wave(ops_dir, wave_id="w5-fresh", dry_run=False)
        assert scars_index.stat().st_mtime_ns == future_ns
        assert cap_index.stat().st_mtime_ns == future_ns
        assert scars_index.read_text(encoding="utf-8") == scars_raw_before
        assert cap_index.read_text(encoding="utf-8") == cap_raw_before

        # Now update sources so source mtime_ns > index mtime_ns -> must refresh.
        _write_jsonl(
            gy_path,
            [
                {
                    "id": "scar-keep",
                    "title": "Keep this active scar",
                    "status": "active",
                },
                {
                    "id": "scar-new",
                    "title": "Newly added scar",
                    "status": "active",
                },
            ],
        )
        _set_mtime_ns(gy_path, future_ns + 5_000_000_000)

        new_manifest = ss_root / "alpha-healthy" / "v1.manifest.json"
        _write_json(
            new_manifest,
            {
                "skill_id": "alpha-healthy",
                "workflow_name": "Alpha Healthy Refreshed",
                "script_filename": "alpha.py",
                "steps": [{"action": "verify"}],
                "enabled": True,
            },
        )
        _set_mtime_ns(new_manifest, future_ns + 5_000_000_000)

        harvest_wave(ops_dir, wave_id="w5-stale", dry_run=False)
        refreshed_scars = json.loads(scars_index.read_text(encoding="utf-8"))
        refreshed_ids = {s.get("id") or s.get("scar_id") for s in refreshed_scars["scars"]}
        assert refreshed_ids == {"scar-keep", "scar-new"}

        refreshed_cap = json.loads(cap_index.read_text(encoding="utf-8"))
        assert refreshed_cap["skills"][0]["workflow_name"] == "Alpha Healthy Refreshed"

    def test_fail_open_on_malformed_graveyard_and_manifest(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.rsi.harvest import harvest_wave

        ops_dir = tmp_path / ".ops"
        _write_raw(
            ops_dir / "graveyard.jsonl",
            "{not json at all\n"
            + json.dumps({"id": "scar-ok", "title": "Valid line", "status": "active"})
            + "\n[1, 2, 3]\n",
        )
        bad_skill = ops_dir / "smartscripts" / "broken-skill"
        _write_json(bad_skill / "active.json", {"active_version": 1, "skill_id": "broken-skill"})
        _write_raw(bad_skill / "v1.manifest.json", "{corrupt manifest")

        good_skill = ops_dir / "smartscripts" / "good-skill"
        _write_json(good_skill / "active.json", {"active_version": 1, "skill_id": "good-skill"})
        _write_json(
            good_skill / "v1.manifest.json",
            {
                "skill_id": "good-skill",
                "workflow_name": "Good Skill",
                "script_filename": "good.py",
                "enabled": True,
            },
        )

        # Must not raise despite corrupt graveyard line and corrupt manifest.
        snap = harvest_wave(ops_dir, wave_id="w5-malformed", dry_run=False)
        assert snap["snapshot_id"].startswith("snap-")

        scars_data = json.loads((ops_dir / "graveyard_scars_index.json").read_text(encoding="utf-8"))
        assert [s["id"] for s in scars_data["scars"]] == ["scar-ok"]

        cap_data = json.loads(
            (ops_dir / "smartscripts" / "capability_index.json").read_text(encoding="utf-8")
        )
        assert [s["skill_id"] for s in cap_data["skills"]] == ["good-skill"]


# ---------------------------------------------------------------------------
# 3. TelemetryMiner (fractalpus/rsi/telemetry_miner.py) — Issue #1584
# ---------------------------------------------------------------------------


class TestTelemetryMinerIssue1584:
    def _mine_single(
        self,
        tmp_path: Path,
        *,
        done: dict[str, Any] | None = None,
        pcp: dict[str, Any] | None = None,
        telemetry: dict[str, Any] | None = None,
        name: str = "wave4_run",
        leaf: str = "slot_01",
    ) -> Any:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        run_dir = tmp_path / name
        leaf_dir = run_dir / leaf
        leaf_dir.mkdir(parents=True, exist_ok=True)
        if done is not None:
            _write_json(leaf_dir / "DONE.json", done)
        if pcp is not None:
            _write_json(leaf_dir / "pcp_card.json", pcp)
        if telemetry is not None:
            _write_json(leaf_dir / "manifest_telemetry_001.json", telemetry)
        miner = TelemetryMiner(repo_root=tmp_path)
        bundle = miner.mine_run_dirs([run_dir])
        assert len(bundle.records) == 1
        return bundle.records[0]

    @pytest.mark.parametrize(
        "done_patch,expected",
        [
            ({"pr_merged": True}, True),
            ({"pr_merged": False}, False),
            ({"merged": True}, True),
            ({"merged_sha": "abc1234"}, True),
            ({"merge_sha": "def5678"}, True),
            ({"merge_commit_sha": "111aaaa"}, True),
            ({"merged_main_sha": "222bbbb"}, True),
            ({"merged_origin_main_sha": "333cccc"}, True),
            ({"merged_at": "2026-12-20T01:02:03Z"}, True),
            ({"pr_status": "merged"}, True),
            ({"pr_status": "MERGED"}, True),
            ({"pr_status": "open"}, False),
            ({"merged_prs": [1501, 1502]}, True),
            ({"merged_prs": []}, False),
            ({"wave4_prs_merged": [{"pr": 1550}]}, True),
            ({"wave4_prs_merged": []}, False),
            ({"pr": {"merged": True}}, True),
            ({"verification": {"merged_sha": "999eeee"}}, True),
            # Negative control: pr_url / pr_number alone must NOT set pr_merged=True
            ({"pr_url": "https://example.invalid/org/repo/pull/42"}, False),
            ({"pr_number": 42, "pr_url": "https://example.invalid/org/repo/pull/42"}, False),
            ({"merged_sha": "   "}, False),
        ],
    )
    def test_pr_merged_variants_and_negative_controls(
        self, tmp_path: Path, done_patch: dict[str, Any], expected: bool
    ) -> None:
        done = {"conversation_id": "conv-pr", "status": "completed", **done_patch}
        rec = self._mine_single(tmp_path, done=done)
        assert rec.pr_merged is expected

    @pytest.mark.parametrize(
        "done_patch,expected_passed,expected_failed",
        [
            ({"ci_passed": True}, 1, 0),
            ({"ci_passed": False}, 0, 1),
            ({"ci_passed": 3, "ci_failed": 0}, 3, 0),
            ({"ci_failed": True}, 0, 1),
            ({"ci_failed": False, "ci_passed": True}, 1, 0),
            ({"ci_failed": 2}, 0, 2),
            ({"ci_caught": True}, 0, 1),
            ({"ci_status": "pass"}, 1, 0),
            ({"ci_status": "green"}, 1, 0),
            ({"ci_status": "failed"}, 0, 1),
            ({"ci_checks_passed": "8/8"}, 8, 0),
            ({"ci_checks_passed": "6/8"}, 6, 2),
            ({"ci_checks_failed": 3}, 0, 3),
            ({"ci_failures": ["unit_a", "unit_b"]}, 0, 2),
            ({"ci_failed_jobs": ["lint"]}, 0, 1),
            ({"ci": {"passed": True}}, 1, 0),
            ({"ci_receipt": {"ci_passed": False}}, 0, 1),
            ({"verification": {"ci_status": "green"}}, 1, 0),
            ({"verification_gate": {"ci_failed": 2}}, 0, 2),
            # Explicit ci_passed=False with ci_failed=0 infers ci_failed=1
            ({"ci_passed": False, "ci_failed": 0}, 0, 1),
        ],
    )
    def test_ci_field_variants(
        self,
        tmp_path: Path,
        done_patch: dict[str, Any],
        expected_passed: int,
        expected_failed: int,
    ) -> None:
        done = {"conversation_id": "conv-ci", "status": "completed", **done_patch}
        rec = self._mine_single(tmp_path, done=done)
        assert rec.ci_passed == expected_passed
        assert rec.ci_failed == expected_failed

    def test_ci_fallback_to_manifest_telemetry_conversations(
        self, tmp_path: Path
    ) -> None:
        rec = self._mine_single(
            tmp_path,
            done={"conversation_id": "conv-ci-fb", "status": "completed"},
            telemetry={
                "conversations": [
                    {"conversation_id": "c1", "ci_passed": True, "ci_failed": False},
                    {"conversation_id": "c2", "ci_passed": False, "ci_failed": True},
                ]
            },
        )
        assert rec.ci_passed >= 1
        assert rec.ci_failed >= 1

    @pytest.mark.parametrize(
        "done,pcp,telemetry,expected_tier",
        [
            (
                {"model": "tier-from-done"},
                {"model": "tier-from-pcp"},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-from-done",
            ),
            (
                {"model": "   ", "model_tier": "tier-from-done-tier"},
                {"model": "tier-from-pcp"},
                None,
                "tier-from-done-tier",
            ),
            (
                {"conversation_id": "c1"},
                {"model": "tier-from-pcp-model"},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-from-pcp-model",
            ),
            (
                {"conversation_id": "c1"},
                {"model_tier": "tier-from-pcp-tier"},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-from-pcp-tier",
            ),
            (
                {"conversation_id": "c1"},
                {"effective_model_arg": "tier-effective-arg"},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-effective-arg",
            ),
            (
                {"conversation_id": "c1"},
                {"requested_model": "tier-requested"},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-requested",
            ),
            (
                {"conversation_id": "c1"},
                {"model": ""},
                {"conversations": [{"model": "tier-from-conv"}]},
                "tier-from-conv",
            ),
            (
                {"conversation_id": "c1"},
                {},
                {"conversations": [{"model_tier": "tier-from-conv-tier"}]},
                "tier-from-conv-tier",
            ),
            (
                {"conversation_id": "c1"},
                {},
                None,
                "unknown",
            ),
        ],
    )
    def test_model_tier_fallback_chain(
        self,
        tmp_path: Path,
        done: dict[str, Any],
        pcp: dict[str, Any],
        telemetry: dict[str, Any] | None,
        expected_tier: str,
    ) -> None:
        rec = self._mine_single(tmp_path, done=done, pcp=pcp, telemetry=telemetry)
        assert rec.model_tier == expected_tier

    def test_steps_and_compactions_fallback_vs_multi_conv_sum(
        self, tmp_path: Path
    ) -> None:
        # 1) All-zero conv_entries falls back to non-zero done_data (incl compaction_count)
        rec_fb = self._mine_single(
            tmp_path,
            name="wave4_zero_conv",
            done={
                "conversation_id": "conv-fb",
                "steps": 42,
                "ops_steps": 10,
                "strategy_steps": 32,
                "compaction_count": 3,
            },
            telemetry={
                "conversations": [
                    {
                        "conversation_id": "conv-fb",
                        "steps": 0,
                        "ops_steps": 0,
                        "strategy_steps": 0,
                        "compactions": 0,
                    }
                ]
            },
        )
        assert rec_fb.steps == 42
        assert rec_fb.ops_steps == 10
        assert rec_fb.strategy_steps == 32
        assert rec_fb.compactions == 3

        # 2) Nested done_data["metrics"] fallback when top-level absent
        rec_metrics = self._mine_single(
            tmp_path,
            name="wave4_nested_metrics",
            done={
                "conversation_id": "conv-metrics",
                "metrics": {
                    "steps": 25,
                    "ops_steps": 5,
                    "strategy_steps": 20,
                    "compaction_count": 2,
                },
            },
        )
        assert rec_metrics.steps == 25
        assert rec_metrics.ops_steps == 5
        assert rec_metrics.strategy_steps == 20
        assert rec_metrics.compactions == 2

        # 3) Non-zero multi-conversation entries are summed (preserving legacy behavior)
        rec_sum = self._mine_single(
            tmp_path,
            name="wave4_multi_sum",
            done={
                "conversation_id": "conv-sum",
                "steps": 999,
                "compactions": 99,
            },
            telemetry={
                "conversations": [
                    {"steps": 12, "ops_steps": 4, "strategy_steps": 8, "compactions": 1},
                    {"steps": 18, "ops_steps": 6, "strategy_steps": 12, "compactions": 2},
                ]
            },
        )
        assert rec_sum.steps == 30
        assert rec_sum.ops_steps == 10
        assert rec_sum.strategy_steps == 20
        assert rec_sum.compactions == 3

    @pytest.mark.parametrize(
        "done,pcp,expected_duration",
        [
            ({"duration_s": 12.5}, {}, 12.5),
            ({"elapsed_s": 33.25}, {}, 33.25),
            ({"wall_seconds": 44.0}, {}, 44.0),
            ({"duration_seconds": 55.5}, {}, 55.5),
            (
                {"completed_utc": "2026-12-20T10:02:00Z"},
                {"launch_utc": "2026-12-20T10:00:00Z"},
                120.0,
            ),
            (
                {"finished_utc": "2026-12-20T10:01:30Z"},
                {"started_utc": "2026-12-20T10:00:00Z"},
                90.0,
            ),
            (
                {"updated_utc": "2026-12-20T10:03:00Z"},
                {"created_utc": "2026-12-20T10:00:00Z"},
                180.0,
            ),
            (
                {"timestamp_utc": "2026-12-20T10:00:45Z"},
                {"launch_utc": "2026-12-20T10:00:00Z"},
                45.0,
            ),
            (
                {"ts_utc": "2026-12-20T10:00:30Z"},
                {"launch_utc": "2026-12-20T10:00:00Z"},
                30.0,
            ),
            (
                {},
                {
                    "launch_utc": "2026-12-20T10:00:00Z",
                    "retired_utc": "2026-12-20T10:05:00Z",
                },
                300.0,
            ),
        ],
    )
    def test_duration_aliases_and_timestamp_diffs(
        self,
        tmp_path: Path,
        done: dict[str, Any],
        pcp: dict[str, Any],
        expected_duration: float,
    ) -> None:
        rec = self._mine_single(
            tmp_path,
            done={"conversation_id": "conv-dur", **done},
            pcp=pcp,
        )
        assert rec.duration_s == pytest.approx(expected_duration)

    def test_retry_stall_budget_util_and_gear_aliases(self, tmp_path: Path) -> None:
        rec_retries = self._mine_single(
            tmp_path,
            name="wave4_retries",
            done={
                "conversation_id": "conv-r",
                "retries": 3,
                "stall_s": 75.5,
                "steps": 40,
                "step_budget": 50,
                "effort": "high",
            },
        )
        assert rec_retries.retry_count == 3
        assert rec_retries.stall_seconds == pytest.approx(75.5)
        assert rec_retries.budget_utilization == pytest.approx(0.8)
        assert rec_retries.gear == "high"

        rec_attempts = self._mine_single(
            tmp_path,
            name="wave4_attempts",
            done={
                "conversation_id": "conv-a",
                "attempts": 4,
                "max_stall_seconds": 12.0,
                "budget_utilization": 0.65,
            },
        )
        assert rec_attempts.retry_count == 3
        assert rec_attempts.stall_seconds == pytest.approx(12.0)
        assert rec_attempts.budget_utilization == pytest.approx(0.65)
        assert rec_attempts.gear == "default"

        rec_ci_attempts = self._mine_single(
            tmp_path,
            name="wave4_ci_attempts",
            done={
                "conversation_id": "conv-ca",
                "ci_attempts": 1,
            },
        )
        assert rec_ci_attempts.retry_count == 0

    def test_legacy_fields_and_path_secret_sanitization(self, tmp_path: Path) -> None:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        win_home = "C:" + "\\Us" + "ers\\alice"
        posix_home = "/ho" + "me/bob"
        fake_sk = "sk" + "-1234567890abcdef"
        fake_ghp = "ghp" + "_1234567890abcdef1234"

        rec = self._mine_single(
            tmp_path,
            name="wave1_legacy",
            done={
                "conversation_id": f"{win_home}\\{fake_sk}_conv",
                "level": "L2",
                "role": "coordinator",
                "model": "tier-legacy",
                "steps": 14,
                "ops_steps": 3,
                "strategy_steps": 11,
                "compactions": 1,
                "ci_passed": 2,
                "ci_failed": 0,
                "duration_s": 21.0,
                "status": "completed",
                "pr_merged": True,
                "stall_seconds": 0.0,
                "retry_count": 0,
                "gear": "normal",
                "budget_utilization": 0.28,
            },
        )
        assert "alice" not in rec.trace_id
        assert fake_sk not in rec.trace_id
        assert "<HOME>" in rec.trace_id
        assert "<REDACTED>" in rec.trace_id
        assert rec.level == "L2"
        assert rec.role == "coordinator"
        assert rec.model_tier == "tier-legacy"
        assert rec.steps == 14
        assert rec.ci_passed == 2
        assert rec.pr_merged is True
        assert rec.gear == "normal"

        # Direct sanitize_text check with Windows home, POSIX home, workspace, tokens
        raw = (
            f"err in {win_home}\\repo and {posix_home}/work "
            r"and D:\Fractalpus-worktrees\demo token=supersecret123 "
            f"{fake_ghp}"
        )
        cleaned = TelemetryMiner.sanitize_text(raw, repo_name="example-org/demo-repo")
        for leaked in ("alice", "bob", "supersecret123", fake_ghp):
            assert leaked not in cleaned
        assert "<HOME>" in cleaned
        assert "<WORKSPACE>" in cleaned
        assert "<REDACTED>" in cleaned
