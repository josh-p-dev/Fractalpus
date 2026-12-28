"""3-Gear SmartScript v2 tests for adhoc_interceptor & adhoc_intent_router DAG."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.adhoc_interceptor import (
    CommandFacts,
    ThreeGearRouteReceipt,
    clear_health_cache,
    evaluate_shell_command,
    extract_command_facts,
    load_adhoc_intent_router_dag,
    route_command_3gear,
    suggest_smartscript_for_command,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
INTERCEPTOR_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "adhoc_interceptor.py"
DAG_PATH = REPO_ROOT / "smartscripts" / "adhoc_intent_router.smartscript.json"

SMARTSCRIPTS = (
    "merge-closeout",
    "retire-and-prune",
    "seed-epic-tree",
    "pre-pr-verify",
    "ci-unblock",
    "shift-rotate",
)


def _seed_ws(ws_root: Path) -> Path:
    ss_dir = ws_root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    skills: list[dict[str, Any]] = []
    for sid in SMARTSCRIPTS:
        skills.append({"skill_id": sid, "active_version": "v1", "health_state": "healthy"})
        sdir = ss_dir / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "active.json").write_text(json.dumps({"active_version": "v1"}) + "\n", encoding="utf-8")
        (sdir / "v1.manifest.json").write_text(
            json.dumps(
                {
                    "skill_id": sid,
                    "version": "v1",
                    "enabled": True,
                    "degraded": False,
                    "rollback_disabled": False,
                    "health_state": "healthy",
                }
            )
            + "\n",
            encoding="utf-8",
        )
    (ss_dir / "capability_index.json").write_text(
        json.dumps({"schema_version": "1.0", "skills": skills}) + "\n",
        encoding="utf-8",
    )
    return ws_root


def test_smartscript_v2_dag_schema_and_3gear_nodes() -> None:
    assert DAG_PATH.is_file()
    dag = load_adhoc_intent_router_dag(REPO_ROOT)
    assert dag["schema_version"] == "smartscript.v2"
    assert dag["id"] == "adhoc-intent-router"
    assert dag["extends"] == "base-3gear-core"
    node_ids = [n["id"] for n in dag["nodes"]]
    assert "s0_lexical_extract" in node_ids
    assert "s0_exact_match" in node_ids
    assert "s1_jev_intent_gate" in node_ids
    assert "s2_openrouter_explain" in node_ids


def test_regex_count_reduced_to_formal_s0_invariants_only() -> None:
    src = INTERCEPTOR_PATH.read_text(encoding="utf-8")
    matches = re.findall(r"re\.compile\(", src)
    # Dropped from 68 -> 26 (all remaining are S0 formal invariants: secret redaction,
    # version parsing, quoted message flag stripping, bypass/input extraction, env assign,
    # trajectory step schema parsing).
    assert len(matches) <= 30, f"Too many re.compile calls: {len(matches)}"


def test_no_hardcoded_model_slugs_in_interceptor() -> None:
    src = INTERCEPTOR_PATH.read_text(encoding="utf-8")
    assert '"jev-1.16.0"' not in src
    assert "'jev-1.16.0'" not in src
    assert '"deepseek/deepseek-v4.1-flash-1214"' not in src
    assert "'deepseek/deepseek-v4.1-flash-1214'" not in src
    assert "MODEL_SLUG_JEV_1_16_0" in src
    assert "OPENROUTER_DEEPSEEK_V41_1214_MODEL" in src


@pytest.mark.parametrize(
    "cmd",
    [
        'git grep "rotate-shift"',
        'git grep "shift-rotate" fractalpus/',
        'rg "shift-rotate" docs/',
        'grep -rn "gh pr merge" src/',
        'Select-String -Path README.md -Pattern "shift-rotate"',
        'echo "gh pr merge 1; git worktree remove x"',
    ],
)
def test_readonly_search_and_literals_never_false_positive(tmp_path: Path, cmd: str) -> None:
    clear_health_cache()
    ws = _seed_ws(tmp_path / "ws")
    facts = extract_command_facts(cmd)
    assert isinstance(facts, CommandFacts)

    decision = evaluate_shell_command(cmd, ws_root=ws, write_ledger=False)
    assert decision.action == "allow", f"False positive on {cmd!r}: {decision}"
    assert decision.matched is False
    assert decision.rule_id != "shift-rotate"

    route = route_command_3gear(cmd, ws_root=ws, enable_s1=True, enable_s2=True)
    assert isinstance(route, ThreeGearRouteReceipt)
    assert route.action == "allow"
    assert route.matched is False
    assert route.gear_used in ("s0_lexical", "s1_jev")


def test_route_command_3gear_s1_jev_match_and_s2_escalation(tmp_path: Path) -> None:
    clear_health_cache()
    ws = _seed_ws(tmp_path / "ws")
    ambiguous_cmd = "my-custom-release-helper --merge-and-clean --pr 42"

    # Case 1: S1 Jev routes directly to healthy SmartScript
    def fake_s1_hit(_cmd: str, _facts: CommandFacts, healthy: list[str], _ops: Path | None) -> dict[str, Any]:
        assert "merge-closeout" in healthy
        return {
            "ok": True,
            "jev_call_id": "jev-test-001",
            "jev_model": "jev-1.16.0",
            "jev_latency_ms": 42.5,
            "jev_choice": "merge-closeout",
            "jev_confidence": 0.91,
            "is_operational": True,
            "escalate_s2": False,
        }

    r_hit = route_command_3gear(
        ambiguous_cmd,
        ws_root=ws,
        mode="advisory",
        enable_s1=True,
        enable_s2=False,
        s1_runner=fake_s1_hit,
    )
    assert r_hit.matched is True
    assert r_hit.action == "advisory"
    assert r_hit.target_id == "merge-closeout"
    assert r_hit.gear_used == "s1_jev"
    assert r_hit.jev_call_id == "jev-test-001"
    assert r_hit.jev_confidence == pytest.approx(0.91)

    # Case 2: S1 ambiguous -> escalates to S2 OpenRouter
    def fake_s1_uncertain(_cmd: str, _facts: CommandFacts, _healthy: list[str], _ops: Path | None) -> dict[str, Any]:
        return {
            "ok": True,
            "jev_call_id": "jev-test-002",
            "jev_model": "jev-1.16.0",
            "jev_latency_ms": 51.0,
            "jev_choice": "none_benign",
            "jev_confidence": 0.42,
            "is_operational": True,
            "escalate_s2": True,
        }

    def fake_s2(
        _cmd: str,
        _facts: CommandFacts,
        _healthy: list[str],
        _ws: Path | None,
        _ops: Path | None,
        _s1: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "openrouter_model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "cache_hit": False,
            "s2_explanation": "Looks like a merge closeout wrapper.",
            "s2_suggestion": "Use merge-closeout SmartScript.",
            "target_id": "merge-closeout",
            "tool_calls": [{"tool": "git_log", "args": {"limit": 5}, "count": 5}],
        }

    r_s2 = route_command_3gear(
        ambiguous_cmd,
        ws_root=ws,
        mode="advisory",
        enable_s1=True,
        enable_s2=True,
        s1_runner=fake_s1_uncertain,
        s2_runner=fake_s2,
    )
    assert r_s2.matched is True
    assert r_s2.gear_used == "s2_openrouter"
    assert r_s2.target_id == "merge-closeout"
    assert r_s2.openrouter_model == "deepseek/deepseek-v4.1-flash-1214:floor"
    assert r_s2.s2_explanation == "Looks like a merge closeout wrapper."
    assert len(r_s2.tool_calls) == 1


def test_suggest_smartscript_for_command_s0_short_circuit(tmp_path: Path) -> None:
    clear_health_cache()
    ws = _seed_ws(tmp_path / "ws")
    res = suggest_smartscript_for_command(
        "gh pr merge 10 --squash; git worktree remove ../wt-10",
        ws_root=ws,
        use_s1_jev=True,
    )
    assert res["matched"] is True
    assert res["match_tier"] == "s0_exact"
    assert res["target_id"] == "merge-closeout"
