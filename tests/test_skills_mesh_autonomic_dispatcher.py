"""Behavioral tests for ``fractalpus.skills_mesh.autonomic_dispatcher``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh.autonomic_dispatcher import (
    DEFAULT_INDEX_REL_PATH,
    DISPATCH_RECEIPT_SCHEMA_VERSION,
    LIFECYCLE_BOUNDARIES,
    AutonomicDispatcher,
    DispatchReceipt,
    ReflexRule,
    classify_jev_outcome,
    dispatch_event,
    evaluate_s0_filter,
    load_reflex_rules,
    normalize_boundary,
)


def _write_index(repo_root: Path, payload: Any) -> Path:
    index_file = repo_root / DEFAULT_INDEX_REL_PATH
    index_file.parent.mkdir(parents=True, exist_ok=True)
    index_file.write_text(json.dumps(payload), encoding="utf-8")
    return index_file


def test_dispatches_all_eight_lifecycle_boundaries(tmp_path: Path) -> None:
    expected_boundaries = {
        "SessionStart",
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "Stop",
        "bus",
        "wave",
        "autopilot",
    }
    assert set(LIFECYCLE_BOUNDARIES) == expected_boundaries

    _write_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "probe-reflex",
                    "autonomic_hooks": list(LIFECYCLE_BOUNDARIES),
                    "priority": 10,
                }
            ]
        },
    )

    seen: list[str] = []

    def _handler(boundary: str, event: dict[str, Any], rule: ReflexRule) -> str:
        seen.append(boundary)
        return f"ran:{rule.skill_name}:{boundary}"

    dispatcher = AutonomicDispatcher(
        repo_root=tmp_path,
        handlers={"probe-reflex": _handler},
    )

    for boundary in LIFECYCLE_BOUNDARIES:
        receipt = dispatcher.dispatch(boundary, {"event_type": "tick"})
        assert receipt.schema_version == DISPATCH_RECEIPT_SCHEMA_VERSION
        assert receipt.boundary == boundary
        assert "probe-reflex" in receipt.matched_skills
        assert receipt.jev_verdict.outcome == "act"
        assert receipt.jev_verdict.model == HOSTED_JEV_MODEL_ID
        assert receipt.status == "ok"
        assert receipt.latency_ms >= 0.0
        assert not receipt.errors
        as_dict = receipt.to_dict()
        assert as_dict["boundary"] == boundary
        assert "probe-reflex" in as_dict["matched_skills"]

    assert set(seen) == expected_boundaries


def test_boundary_normalization_and_unknown_boundary_fail_open(tmp_path: Path) -> None:
    assert normalize_boundary("sessionstart") == "SessionStart"
    assert normalize_boundary("AUTOPILOT") == "autopilot"
    assert normalize_boundary("nonexistent_boundary") is None

    receipt = dispatch_event("nonexistent_boundary", {"text": "hello"}, repo_root=tmp_path)
    assert receipt.status == "invalid_boundary"
    assert receipt.jev_verdict.outcome == "hold"
    assert any("unknown_boundary" in err for err in receipt.errors)


def test_standalone_index_loading_and_missing_index_fail_open(tmp_path: Path) -> None:
    # Missing index must not raise; emits fail-open error in receipt.
    rules, errors = load_reflex_rules(tmp_path)
    assert rules == []
    assert any("index_not_found" in err for err in errors)

    # Corrupted JSON must also fail open.
    bad_index = tmp_path / DEFAULT_INDEX_REL_PATH
    bad_index.parent.mkdir(parents=True, exist_ok=True)
    bad_index.write_text("{not valid json", encoding="utf-8")
    bad_receipt = dispatch_event("SessionStart", {}, repo_root=tmp_path)
    assert bad_receipt.status == "no_match"
    assert any("index_read_error" in err for err in bad_receipt.errors)

    # Rich dict-form autonomic_hooks with priorities sorts deterministically.
    _write_index(
        tmp_path,
        {
            "skills": {
                "second-skill": {
                    "autonomic_hooks": {
                        "PreToolUse": {
                            "pattern": r"pytest|ruff",
                            "priority": 50,
                        }
                    }
                },
                "first-skill": {
                    "autonomic_hooks": [
                        {
                            "boundary": "PreToolUse",
                            "pattern": r"pytest",
                            "conditions": {"tool_name": "run_command", "min_risk": 1},
                            "priority": 10,
                        }
                    ]
                },
            }
        },
    )

    loaded, load_errors = load_reflex_rules(tmp_path)
    assert not load_errors
    assert [r.skill_name for r in loaded] == ["first-skill", "second-skill"]


def test_s0_prefilter_blocks_non_matching_events_and_handles_bad_regex() -> None:
    rule = ReflexRule(
        skill_name="verify-guard",
        boundaries=("PreToolUse",),
        event_types=("command",),
        patterns=(r"git\s+push",),
        conditions={"dry_run": False, "max_retries": 3},
    )

    hit = evaluate_s0_filter(
        rule,
        "PreToolUse",
        {"event_type": "command", "command": "git push origin feat", "dry_run": False, "retries": 1},
    )
    assert hit.matched is True
    assert hit.reason == "s0_matched"
    assert r"git\s+push" in hit.matched_patterns

    miss_boundary = evaluate_s0_filter(rule, "Stop", {"event_type": "command"})
    assert miss_boundary.matched is False
    assert miss_boundary.reason == "boundary_mismatch"

    miss_cond = evaluate_s0_filter(
        rule,
        "PreToolUse",
        {"event_type": "command", "command": "git push origin feat", "dry_run": True, "retries": 1},
    )
    assert miss_cond.matched is False
    assert "condition_failed:dry_run" in miss_cond.reason

    bad_regex_rule = ReflexRule(
        skill_name="bad-regex",
        boundaries=("PreToolUse",),
        patterns=("[unclosed",),
    )
    bad_res = evaluate_s0_filter(bad_regex_rule, "PreToolUse", {"command": "anything"})
    assert bad_res.matched is False
    assert bad_res.reason.startswith("invalid_regex:")


@pytest.mark.parametrize(
    ("raw_verdict", "expected_outcome", "expected_receipt_status", "expected_handler_status"),
    [
        ("act", "act", "ok", "executed"),
        ({"outcome": "escalate", "confidence": 0.61}, "escalate", "escalated", "skipped_escalated"),
        ({"answers": {"dispatch_outcome": "hold"}}, "hold", "held", "skipped_held"),
        ("totally_unknown_token", "escalate", "escalated", "skipped_escalated"),
    ],
)
def test_jev_three_outcome_gate_routing(
    raw_verdict: Any,
    expected_outcome: str,
    expected_receipt_status: str,
    expected_handler_status: str,
) -> None:
    rule = ReflexRule(
        skill_name="gated-reflex",
        boundaries=("wave",),
        requires_jev=True,
    )
    called = False

    def _handler(boundary: str, event: dict[str, Any], matched: ReflexRule) -> str:
        nonlocal called
        called = True
        return "executed"

    dispatcher = AutonomicDispatcher(
        rules=[rule],
        handlers={"gated-reflex": _handler},
        jev_evaluator=lambda boundary, event, rules: raw_verdict,
    )
    receipt = dispatcher.dispatch("wave", {"event_type": "wave_close"})

    assert receipt.jev_verdict.outcome == expected_outcome
    assert receipt.jev_verdict.model == HOSTED_JEV_MODEL_ID
    assert receipt.status == expected_receipt_status
    assert receipt.handler_outcomes
    assert receipt.handler_outcomes[0].status == expected_handler_status
    assert called is (expected_outcome == "act")


def test_jev_offline_fallback_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    rule = ReflexRule(
        skill_name="needs-jev",
        boundaries=("bus",),
        requires_jev=True,
    )
    dispatcher = AutonomicDispatcher(
        rules=[rule],
        handlers={"needs-jev": lambda b, e, r: "should-not-run"},
        enable_jev=True,
        offline_fallback_outcome="escalate",
    )
    receipt = dispatcher.dispatch("bus", {"event_type": "launch"})
    assert receipt.jev_verdict.outcome == "escalate"
    assert receipt.jev_verdict.status == "offline_fallback"
    assert receipt.jev_verdict.reason == "missing_api_key"
    assert receipt.jev_verdict.model == HOSTED_JEV_MODEL_ID
    assert receipt.status == "escalated"

    verdict = classify_jev_outcome(object())
    assert verdict.outcome == "escalate"
    assert verdict.status == "invalid_response_fallback"


def test_fail_open_isolates_handler_evaluator_and_sink_errors() -> None:
    rules = [
        ReflexRule(skill_name="boom-skill", boundaries=("PostToolUse",), priority=1),
        ReflexRule(skill_name="healthy-skill", boundaries=("PostToolUse",), priority=2),
    ]
    executed: list[str] = []
    emitted: list[DispatchReceipt] = []

    def _boom_handler(b: str, e: dict[str, Any], r: ReflexRule) -> None:
        raise RuntimeError("boom inside handler")

    def _healthy_handler(b: str, e: dict[str, Any], r: ReflexRule) -> str:
        executed.append(r.skill_name)
        return "ok"

    def _failing_sink(receipt: DispatchReceipt) -> None:
        emitted.append(receipt)
        raise OSError("sink disk full")

    dispatcher = AutonomicDispatcher(
        rules=rules,
        handlers={
            "boom-skill": _boom_handler,
            "healthy-skill": _healthy_handler,
        },
        receipt_sink=_failing_sink,
    )
    receipt = dispatcher.dispatch("PostToolUse", {"tool_name": "edit_file"})

    assert executed == ["healthy-skill"]
    assert receipt.status == "partial_error"
    assert any("handler_error:boom-skill" in err for err in receipt.errors)
    outcomes_by_skill = {o.skill_name: o.status for o in receipt.handler_outcomes}
    assert outcomes_by_skill == {
        "boom-skill": "error",
        "healthy-skill": "executed",
    }
    assert emitted

    # Failing Jev evaluator must also fail open to fallback outcome.
    def _boom_eval(b: str, e: dict[str, Any], matched: Any) -> Any:
        raise ConnectionError("jev network down")

    eval_dispatcher = AutonomicDispatcher(
        rules=rules,
        handlers={"healthy-skill": _healthy_handler},
        jev_evaluator=_boom_eval,
        offline_fallback_outcome="hold",
    )
    eval_receipt = eval_dispatcher.dispatch("PostToolUse", {"tool_name": "edit_file"})
    assert eval_receipt.jev_verdict.outcome == "hold"
    assert eval_receipt.jev_verdict.status == "error_fallback"
    assert eval_receipt.status == "held"
    assert any("jev_evaluator_error" in err for err in eval_receipt.errors)


def test_unified_sibling_integration_cycle_envelope_router_portals(tmp_path: Path) -> None:
    """Exercise live AutonomicDispatcher integration with all sibling mesh organs."""
    from fractalpus.skills_mesh.artifact_handoff import build_envelope

    skill_dir = tmp_path / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo-skill\n"
        "description: Demo capability producing IntentGapBundleV1.\n"
        "autonomic_hooks:\n"
        "  - SessionStart\n"
        "produces:\n"
        "  - IntentGapBundleV1\n"
        "---\n\n# Demo\n",
        encoding="utf-8",
    )

    rule = ReflexRule(skill_name="demo-skill", boundaries=("SessionStart",), priority=5)
    dispatcher = AutonomicDispatcher(
        repo_root=tmp_path,
        rules=[rule],
        handlers={"demo-skill": lambda b, e, r: "ran"},
    )

    # 1. Valid envelope passes; invalid envelope fails closed.
    valid_env = build_envelope(
        "IntentGapBundleV1",
        producer="demo-skill",
        payload={"repo_root": str(tmp_path), "intent_summary": "demo intent summary", "gaps": []},
    )
    ok_receipt = dispatcher.dispatch("SessionStart", {"event_type": "boot", "envelope": valid_env})
    assert ok_receipt.status == "ok"

    bad_env = {"schema_type": "IntentGapBundleV1", "schema_version": "1.0", "payload": {}}
    bad_receipt = dispatcher.dispatch("SessionStart", {"event_type": "boot", "envelope": bad_env})
    assert bad_receipt.status == "invalid_envelope"
    assert any("envelope_invalid:" in err for err in bad_receipt.errors)

    # 2. Causal visited_chain cycle is suppressed by ReflexArbitrator.
    cycle_receipt = dispatcher.dispatch(
        "SessionStart",
        {
            "event_type": "boot",
            "root": "root-1",
            "envelope_id": "env-1",
            "visited_chain": [("root-1", "demo-skill", "env-1")],
        },
    )
    assert cycle_receipt.status == "suppressed"
    assert any("blocked_cycle" in err for err in cycle_receipt.errors)

    # 3. Portal projection discovers demo-skill dynamically without circular imports.
    portals, _edges = dispatcher.discover_mesh_portals()
    assert any(getattr(p, "id", "") == "skill:demo-skill" for p in portals)

    # 4. recover_intent_bridge helper returns a receipt fail-open.
    bridge_receipt = dispatcher.run_recover_intent_bridge(live_jev=False, probe_git=False)
    assert Path(bridge_receipt.repo_root).resolve() == tmp_path.resolve()

    # 5. route_followup invokes skill_router cleanly.
    route_receipt = dispatcher.route_followup(ok_receipt, emitted_artifacts=("IntentGapBundleV1",))
    assert route_receipt.schema_version == "SkillRoutingReceiptV1"


def test_peer_review_regressions_gates_arbitration_chain_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover P1/P2 defects surfaced in gpt-6.3-astra peer review on PR #3585."""
    from types import SimpleNamespace

    from fractalpus.skills_mesh.autonomic_dispatcher import (
        _extract_decision_answers,
        evaluate_jev_gate,
        parse_index_payload,
    )

    # (#3) Same-skill dual rules preserve gated priority-1 rule instead of overwriting with priority-2.
    dual_rules = [
        ReflexRule(
            skill_name="dual-skill",
            boundaries=("SessionStart",),
            priority=1,
            requires_jev=True,
            offline_fallback="hold",
        ),
        ReflexRule(
            skill_name="dual-skill",
            boundaries=("SessionStart",),
            priority=2,
            requires_jev=False,
        ),
    ]
    ran: list[int] = []
    dual_disp = AutonomicDispatcher(
        repo_root=tmp_path,
        rules=dual_rules,
        handlers={"dual-skill": lambda b, e, r: ran.append(r.priority)},
        enable_jev=False,
    )
    dual_receipt = dual_disp.dispatch("SessionStart", {"event_type": "boot"})
    assert dual_receipt.status == "held"
    assert ran == []

    # (#4) Strictest-wins offline fallback: hold beats act across separate skills.
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    verdict, _errs = evaluate_jev_gate(
        "SessionStart",
        {"event_type": "boot"},
        [
            ReflexRule(skill_name="a", boundaries=("SessionStart",), requires_jev=True, offline_fallback="act"),
            ReflexRule(skill_name="b", boundaries=("SessionStart",), requires_jev=True, offline_fallback="hold"),
        ],
        enable_jev=False,
    )
    assert verdict.outcome == "hold"

    # (#5) jev_gate_pack implies requires_jev=True when parsing manifest nodes.
    parsed_rules, _perrs = parse_index_payload(
        {
            "nodes": [
                {
                    "name": "gated-pack-skill",
                    "autonomic_hooks": ["SessionStart"],
                    "jev_gate_pack": "safety_pack_v1",
                    "offline_fallback": "hold",
                }
            ]
        }
    )
    assert len(parsed_rules) == 1
    assert parsed_rules[0].requires_jev is True
    assert parsed_rules[0].offline_fallback == "hold"

    # (#6) Production JevDecision shape decision.answer["answers"] is decoded.
    prod_like = SimpleNamespace(
        answer={"answers": {"dispatch_outcome": {"choice": "hold"}}},
    )
    assert _extract_decision_answers(prod_like)["dispatch_outcome"]["choice"] == "hold"

    # (#7) Bounded recursive re-entry through the same dispatcher is suppressed.
    call_count = 0
    re_disp: AutonomicDispatcher

    def _recursive_handler(b: str, e: dict[str, Any], r: ReflexRule) -> None:
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            re_disp.dispatch(b, e)

    re_disp = AutonomicDispatcher(
        repo_root=tmp_path,
        rules=[ReflexRule(skill_name="loop-skill", boundaries=("SessionStart",))],
        handlers={"loop-skill": _recursive_handler},
    )
    re_disp.dispatch("SessionStart", {"event_type": "reenter"})
    assert call_count == 1

    # (#8) Non-serializable envelope fails closed instead of returning ok.
    non_serializable_env = {
        "schema_type": "IntentGapBundleV1",
        "schema_version": "V1",
        "payload": {"bad": object()},
    }
    ns_receipt = re_disp.dispatch("SessionStart", {"event_type": "ns", "envelope": non_serializable_env})
    assert ns_receipt.status == "invalid_envelope"

    # (#10) Rejected/unexecuted receipt does not advance route_followup.
    followup = re_disp.route_followup(ns_receipt, emitted_artifacts=("IntentGapBundleV1",))
    assert followup.selected_skill is None
    assert followup.tie_breaker_source == "skipped_not_executed"
