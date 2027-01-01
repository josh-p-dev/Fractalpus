"""Live behavioral acceptance tests for Sub-Issue #4812.

Covers:
1. Inline ``--input K=V`` copy-paste hints in ``SMARTSCRIPT-GUARD`` denials & advisories.
2. 1-line compiled ``$0`` SmartScripts cheat-card in ``_bind_pre_dispatch_context``.
3. Repeated fallback auto-heal trigger & ``<2ms`` fail-open hot-path latency invariant.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.bus.launch_cells.context_binding import _bind_pre_dispatch_context
from fractalpus.smartscripts.adhoc_interceptor import (
    AUTO_HEAL_FALLBACK_THRESHOLD,
    clear_health_cache,
    evaluate_shell_command,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _create_smartscript_fixture(
    ops_dir: Path,
    skills: list[dict[str, Any]],
) -> Path:
    """Create a real on-disk ``.ops/smartscripts/`` tree with index, active, and manifest files."""
    sm_root = ops_dir / "smartscripts"
    sm_root.mkdir(parents=True, exist_ok=True)

    index_entries: list[dict[str, Any]] = []
    for spec in skills:
        skill_id = spec["skill_id"]
        version = int(spec.get("active_version", 1))
        health_state = str(spec.get("health_state", "healthy"))
        enabled = bool(spec.get("enabled", True))
        degraded = bool(spec.get("degraded", False))
        rollback_disabled = bool(spec.get("rollback_disabled", False))
        input_schema = spec.get("input_schema", [])

        index_entries.append(
            {
                "skill_id": skill_id,
                "active_version": version,
                "health_state": health_state,
            }
        )

        skill_dir = sm_root / skill_id
        _write_json(
            skill_dir / "active.json",
            {
                "skill_id": skill_id,
                "active_version": version,
                "degraded": degraded,
            },
        )
        _write_json(
            skill_dir / f"v{version}.manifest.json",
            {
                "skill_id": skill_id,
                "version": version,
                "enabled": enabled,
                "degraded": degraded,
                "rollback_disabled": rollback_disabled,
                "health_state": health_state,
                "input_schema": input_schema,
            },
        )

    _write_json(
        sm_root / "capability_index.json",
        {
            "schema_version": "1.0",
            "skills": index_entries,
        },
    )
    return sm_root


def test_smartscript_guard_inline_input_hints_deny_and_advisory(tmp_path: Path) -> None:
    """Test 1: Inline ``--input K=V`` copy-paste hints in denials and advisories."""
    ops_dir = tmp_path / ".ops"
    _create_smartscript_fixture(
        ops_dir,
        [
            {
                "skill_id": "retire-and-prune",
                "active_version": 1,
                "health_state": "healthy",
                "enabled": True,
                "input_schema": [
                    {"name": "repo_root", "required": True, "param_type": "str"},
                    {"name": "cid", "required": True, "param_type": "str"},
                    {"name": "worktree_path", "required": True, "param_type": "str"},
                    {"name": "dry_run", "required": False, "param_type": "bool"},
                ],
            }
        ],
    )

    clear_health_cache()
    adhoc_cmd = "fractalpus bus retire --cid abc123 && git worktree remove .ops/worktrees/wt1"

    deny_decision = evaluate_shell_command(
        adhoc_cmd,
        ws_root=tmp_path,
        ops_dir=ops_dir,
        mode="enforce",
        write_ledger=False,
    )
    assert deny_decision.action == "deny"
    assert deny_decision.matched is True
    assert deny_decision.target_id == "retire-and-prune"
    assert deny_decision.replacement_command is not None

    for text in (deny_decision.replacement_command, deny_decision.reason):
        assert "fractalpus smartscripts run retire-and-prune" in text
        assert "--input repo_root=." in text
        assert "--input cid=<CID>" in text
        assert "--input worktree_path=<WORKTREE_PATH>" in text

    advisory_decision = evaluate_shell_command(
        adhoc_cmd,
        ws_root=tmp_path,
        ops_dir=ops_dir,
        mode="advisory",
        write_ledger=False,
    )
    assert advisory_decision.action == "advisory"
    assert advisory_decision.matched is True
    assert advisory_decision.replacement_command is not None

    for text in (advisory_decision.replacement_command, advisory_decision.reason):
        assert "fractalpus smartscripts run retire-and-prune" in text
        assert "--input repo_root=." in text
        assert "--input cid=<CID>" in text
        assert "--input worktree_path=<WORKTREE_PATH>" in text


def test_pre_dispatch_context_smartscripts_cheat_card_and_empty_degradation(
    tmp_path: Path,
) -> None:
    """Test 2: 1-line compiled ``$0`` SmartScripts cheat-card and clean empty degradation."""
    ops_dir = tmp_path / ".ops"
    _create_smartscript_fixture(
        ops_dir,
        [
            {
                "skill_id": "worktree-forge",
                "active_version": 1,
                "health_state": "healthy",
                "enabled": True,
                "input_schema": [
                    {"name": "branch", "required": True, "param_type": "str"},
                    {"name": "worktree_path", "required": True, "param_type": "str"},
                ],
            },
            {
                "skill_id": "pre-pr-verify",
                "active_version": 1,
                "health_state": "healthy",
                "enabled": True,
                "input_schema": [
                    {"name": "repo_root", "required": True, "param_type": "str"},
                ],
            },
            {
                "skill_id": "disabled-skill",
                "active_version": 1,
                "health_state": "degraded",
                "enabled": False,
                "degraded": True,
                "input_schema": [
                    {"name": "target", "required": True, "param_type": "str"},
                ],
            },
        ],
    )

    bound_prompt, meta, _overlay, _auto_id = _bind_pre_dispatch_context(
        SimpleNamespace(),
        prompt_text="Implement feature #4812 cleanly.",
        slot="feat-4812-worker",
        level="L2",
        role="implementer",
        norm_bus_lvl="l2",
        task_family="engineering",
        tags=["smartscripts"],
        title="Sub-Issue #4812",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        no_auto_overlay=True,
    )

    cheat_lines = [
        line for line in bound_prompt.splitlines() if line.startswith("3-Gear SmartScripts")
    ]
    assert len(cheat_lines) == 1
    cheat_line = cheat_lines[0]
    assert "worktree-forge(--input branch=..., worktree_path=...)" in cheat_line
    assert "pre-pr-verify(--input repo_root=...)" in cheat_line
    assert "disabled-skill" not in cheat_line

    assert meta["smartscripts_cheat_card_count"] == 2
    assert meta["smartscripts_cheat_card_skills"] == ["worktree-forge", "pre-pr-verify"]

    # Empty repo with no .ops/smartscripts/ must degrade cleanly with no exception.
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    empty_prompt, empty_meta, _ov2, _aid2 = _bind_pre_dispatch_context(
        SimpleNamespace(),
        prompt_text="Run simple task.",
        slot="empty-worker",
        level="L2",
        role="implementer",
        norm_bus_lvl="l2",
        task_family="engineering",
        tags=[],
        title="Empty Repo Test",
        owned_globs=[],
        resolved_cwd=empty_repo,
        ops_dir=empty_repo / ".ops",
        no_auto_overlay=True,
    )
    assert "3-Gear SmartScripts" not in empty_prompt
    assert "smartscripts_cheat_card_count" not in empty_meta


def test_repeated_fallback_auto_heal_trigger_and_hot_path_latency(tmp_path: Path) -> None:
    """Test 3: Repeated fallback auto-heal trigger at threshold 3 & ``<2ms`` warm hot path."""
    ops_dir = tmp_path / ".ops"
    _create_smartscript_fixture(
        ops_dir,
        [
            {
                "skill_id": "retire-and-prune",
                "active_version": 1,
                "health_state": "healthy",
                "enabled": True,
                "input_schema": [
                    {"name": "repo_root", "required": True, "param_type": "str"},
                    {"name": "cid", "required": True, "param_type": "str"},
                    {"name": "worktree_path", "required": True, "param_type": "str"},
                ],
            }
        ],
    )

    clear_health_cache()
    assert AUTO_HEAL_FALLBACK_THRESHOLD == 3

    bypass_cmd = (
        "fractalpus bus retire --cid abc123 && git worktree remove .ops/worktrees/wt1 "
        '# --raw-adhoc-reason "test fallback"'
    )

    decisions = []
    for _ in range(AUTO_HEAL_FALLBACK_THRESHOLD):
        dec = evaluate_shell_command(
            bypass_cmd,
            ws_root=tmp_path,
            ops_dir=ops_dir,
            mode="enforce",
            write_ledger=True,
        )
        decisions.append(dec)

    # First two fallbacks are fail-open without triggering auto-heal.
    for early_dec in decisions[:-1]:
        assert early_dec.action == "allow"
        assert "[AUTO-HEAL TRIGGERED:" not in early_dec.reason

    # 3rd fallback remains strictly fail-open and emits auto-heal trigger + ticket.
    third = decisions[-1]
    assert third.action == "allow"
    assert "[AUTO-HEAL TRIGGERED:" in third.reason
    assert third.decision_effect is not None
    assert third.decision_effect["auto_heal_triggered"] is True
    assert third.decision_effect["fallback_count"] == 3

    tickets_path = ops_dir / "smartscripts" / "self_heal_tickets.jsonl"
    assert tickets_path.is_file()
    records = [
        json.loads(line)
        for line in tickets_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    auto_heal_records = [r for r in records if r.get("event") == "auto_heal_trigger"]
    assert len(auto_heal_records) >= 1
    latest = auto_heal_records[-1]
    assert latest["auto_heal_requested"] is True
    assert latest["fallback_count"] == 3
    assert latest["target_id"] == "retire-and-prune"

    # Warm-path latency invariant: median < 2.0ms over repeated evaluations.
    adhoc_cmd = "fractalpus bus retire --cid abc123 && git worktree remove .ops/worktrees/wt1"
    # Prime stat-mtime cache.
    evaluate_shell_command(
        adhoc_cmd, ws_root=tmp_path, ops_dir=ops_dir, mode="enforce", write_ledger=False
    )

    latencies_ms: list[float] = []
    for _ in range(50):
        t0 = time.perf_counter()
        evaluate_shell_command(
            adhoc_cmd, ws_root=tmp_path, ops_dir=ops_dir, mode="enforce", write_ledger=False
        )
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    median_ms = statistics.median(latencies_ms)
    assert median_ms < 2.0, f"Warm-path median latency {median_ms:.3f}ms exceeded 2.0ms"
