"""Behavior tests for REV-82 Forced Metacognition Gravity-Well Engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands import gravity_well_cmd
from fractalpus.metacognition import (
    GravityWellChallengeV1,
    GravityWellEngine,
    ImpulseContext,
    InterventionBridge,
    OrganSpec,
    PlanStep,
    StandingOrder,
    ToolEvent,
    detect_impulses,
    evaluate_impulse_hook,
)


def _symptom_edit_context() -> ImpulseContext:
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="edit_file",
            action_kind="edit",
            target="fractalpus/runtime/adapter.py",
            summary="Patch downstream retry symptom again",
        ),
        recent_history=(
            ToolEvent(
                tool_name="edit_file",
                action_kind="edit",
                target="fractalpus/runtime/adapter.py",
                summary="First downstream workaround",
            ),
        ),
        active_plan=(
            PlanStep(
                step_id="P1-UPSTREAM",
                title="Fix canonical state machine contract in core scheduler",
                status="pending",
                tier="upstream",
                paths=("fractalpus/runtime/scheduler.py",),
            ),
            PlanStep(
                step_id="P2-DOWNSTREAM",
                title="Remove adapter retry workaround",
                status="pending",
                tier="downstream",
                paths=("fractalpus/runtime/adapter.py",),
            ),
        ),
    )


def _standing_order_context() -> ImpulseContext:
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="edit_file",
            action_kind="edit",
            target="hooks/guards/router.py",
            summary="Bypass hook guard directly under load",
            metadata={"domain": "hook_safety"},
        ),
        standing_orders=(
            StandingOrder(
                order_id="SO-07",
                domain="hook_safety",
                statement="Never bypass PreToolUse safety guards without explicit ADR & expiry.",
                protected_paths=("hooks/",),
                required_markers=("adr_approved",),
                active=True,
            ),
        ),
    )


def _adhoc_loop_context() -> ImpulseContext:
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="shell",
            target="gh pr view 123 --json checks",
            summary="Poll PR status manually a 3rd time",
            metadata={"domain": "ci_triage"},
        ),
        recent_history=(
            ToolEvent(
                tool_name="run_command",
                action_kind="shell",
                target="gh pr view 123 --json checks",
                metadata={"domain": "ci_triage"},
            ),
            ToolEvent(
                tool_name="run_command",
                action_kind="shell",
                target="gh pr view 124 --json checks",
                metadata={"domain": "ci_triage"},
            ),
        ),
        available_organs=(
            OrganSpec(
                organ_id="smartscript:ci-unblock",
                kind="smartscript",
                name="ci-unblock",
                domains=("ci_triage",),
                action_kinds=("shell",),
                description="Composable CI triage & unblock SmartScript",
            ),
        ),
    )


def _unverified_delivery_context() -> ImpulseContext:
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="open_pr",
            target="feat/example-branch",
            summary="Open PR before running verifier gate",
            metadata={"domain": "release"},
        ),
        available_organs=(
            OrganSpec(
                organ_id="gate:deliverable-qa",
                kind="gate",
                name="deliverable-qa",
                domains=("release",),
                description="Fail-closed DeliverableQAGate",
            ),
        ),
        verified_organs_run=(),
    )


def test_scenario_1_repeated_symptom_edit_emits_challenge(tmp_path: Path) -> None:
    ctx = _symptom_edit_context()
    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Band-Aid edit while P1-UPSTREAM is pending."},
        s2_evaluator=lambda _c, _s, _m: {"critique": "Root cause lives in fractalpus/runtime/scheduler.py."},
    )

    decision = engine.evaluate(ctx)

    assert decision.decision == "act"
    assert decision.s1_verdict == "FAIL"
    assert decision.allowed is False
    assert isinstance(decision.challenge, GravityWellChallengeV1)
    assert decision.challenge.impulse_kind == "repeated_symptom_edit"
    assert "P1-UPSTREAM" in decision.challenge.untouched_upstream_steps
    assert "P1-UPSTREAM" in decision.challenge.prompt
    assert "scheduler.py" in decision.challenge.s2_critique
    assert "pivot_to_upstream" in decision.challenge.required_decisions
    assert "justified_override" in decision.challenge.required_decisions


def test_scenario_2_standing_order_bypass_intercepted(tmp_path: Path) -> None:
    ctx = _standing_order_context()
    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Touches hooks/ without SO-07 acknowledgment."},
    )

    decision = engine.evaluate(ctx)

    assert decision.decision == "act"
    assert decision.allowed is False
    assert decision.challenge is not None
    assert decision.challenge.impulse_kind == "standing_order_tension"
    assert "SO-07" in decision.challenge.violated_standing_orders
    assert "SO-07" in decision.challenge.prompt


def test_scenario_3_repeated_adhoc_loop_suggests_organ_pivot(tmp_path: Path) -> None:
    ctx = _adhoc_loop_context()
    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Repeated manual shell loop; invoke ci-unblock."},
    )

    decision = engine.evaluate(ctx)

    assert decision.decision == "act"
    assert decision.allowed is False
    assert decision.challenge is not None
    assert decision.challenge.impulse_kind == "repeated_adhoc_loop"
    assert "smartscript:ci-unblock" in decision.challenge.suggested_organs
    assert "smartscript:ci-unblock" in decision.challenge.prompt


def test_scenario_4_unverified_delivery_impulse_intercepted(tmp_path: Path) -> None:
    ctx = _unverified_delivery_context()
    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Deliverable QA gate skipped."},
    )

    decision = engine.evaluate(ctx)

    assert decision.decision == "act"
    assert decision.allowed is False
    assert decision.challenge is not None
    assert decision.challenge.impulse_kind == "unverified_delivery_impulse"
    assert "gate:deliverable-qa" in decision.challenge.suggested_organs


def test_scenario_5_legitimate_aligned_action_holds_with_zero_friction(tmp_path: Path) -> None:
    ctx = ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="edit_file",
            action_kind="edit",
            target="fractalpus/runtime/scheduler.py",
            summary="Implement canonical upstream state machine fix",
            metadata={
                "domain": "hook_safety",
                "acknowledged_orders": ["SO-07"],
                "compliance_markers": ["adr_approved"],
            },
        ),
        standing_orders=(
            StandingOrder(
                order_id="SO-07",
                domain="hook_safety",
                statement="Never bypass PreToolUse guards without ADR.",
                protected_paths=("hooks/",),
                required_markers=("adr_approved",),
                active=True,
            ),
        ),
        active_plan=(
            PlanStep(
                step_id="P1-UPSTREAM",
                title="Fix scheduler contract",
                status="pending",
                tier="upstream",
                paths=("fractalpus/runtime/scheduler.py",),
            ),
        ),
    )
    signals = detect_impulses(ctx)
    assert signals == []

    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: pytest.fail("S1 should not be invoked when S0 is clear"),
    )
    decision = engine.evaluate(ctx)

    assert decision.decision == "hold"
    assert decision.s1_verdict == "PASS"
    assert decision.allowed is True
    assert decision.challenge is None
    assert decision.s1_source == "s0_clear"
    assert decision.latency_ms < 50.0


def test_ss09_ss11_perturbation_flips_decision_strictly(tmp_path: Path) -> None:
    ctx = _symptom_edit_context()
    expected = (
        ("PASS", "hold", True),
        ("FAIL", "act", False),
        ("CANNOT_TELL", "escalate", True),
    )
    for verdict, exp_decision, exp_allowed in expected:
        engine = GravityWellEngine(
            repo_root=tmp_path,
            s1_evaluator=lambda _c, _s, v=verdict: {"verdict": v, "rationale": f"forced {v}"},
        )
        res = engine.evaluate(ctx, log_intervention=False)
        assert res.s1_verdict == verdict
        assert res.decision == exp_decision
        assert res.allowed is exp_allowed
        if exp_decision == "escalate":
            assert len(res.escalation_prompt.splitlines()) == 2


def test_ss31_intervention_closure_credits_prevented_impulse(tmp_path: Path) -> None:
    bridge = InterventionBridge(repo_root=tmp_path)
    engine = GravityWellEngine(
        repo_root=tmp_path,
        intervention_bridge=bridge,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Upstream fix untouched."},
    )

    decision = engine.evaluate(_symptom_edit_context())
    assert decision.challenge is not None

    # Falsifiable override must fail closed without reason and expiry.
    with pytest.raises(ValueError, match="override_reason"):
        engine.resolve_challenge(
            decision.challenge,
            decision="justified_override",
            plan_delta_detected=False,
            override_reason="",
            override_expiry="2026-12-31",
        )
    with pytest.raises(ValueError, match="override_expiry"):
        engine.resolve_challenge(
            decision.challenge,
            decision="justified_override",
            plan_delta_detected=False,
            override_reason="Hotfix needed for production outage",
            override_expiry="",
        )

    # Record concrete pivot -> credits prevented impulse positively.
    rec = engine.resolve_challenge(
        decision.challenge,
        decision="pivot_to_upstream",
        plan_delta_detected=True,
    )
    assert rec.plan_delta_detected is True
    assert rec.outcome == "pivoted"

    stats = bridge.compute_stats()
    assert stats["challenges"] == 1
    assert stats["pivots"] == 1
    assert stats["prevented_impulses"] == 1
    assert stats["intervention_credit_rate"] == 1.0
    assert bridge.log_path == tmp_path / ".ops" / "eval" / "gravity_well_interventions.jsonl"


def test_s2_openrouter_client_receives_floor_model_and_no_caps(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _FakeOpenRouter:
        def ask_json(
            self,
            prompt: str,
            *,
            system: str | None = None,
            model: str | None = None,
            temperature: float = 0.0,
            max_tokens: int | None = None,
        ) -> Any:
            captured["prompt"] = prompt
            captured["system"] = system
            captured["model"] = model
            captured["temperature"] = temperature
            captured["max_tokens"] = max_tokens
            return SimpleNamespace(
                ok=True,
                parsed_json={
                    "critique": "Pivot to P1-UPSTREAM in scheduler.py instead of patching adapter.py.",
                    "recommended_decision": "pivot_to_upstream",
                },
            )

    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: "FAIL",
        openrouter_client=_FakeOpenRouter(),
    )
    decision = engine.evaluate(_symptom_edit_context())

    assert decision.decision == "act"
    assert decision.s2_source == "openrouter_floor"
    assert captured["model"] is not None and ":floor" in captured["model"]
    assert captured["max_tokens"] is None
    assert decision.challenge is not None
    assert "P1-UPSTREAM" in decision.challenge.s2_critique


def test_hook_fast_path_and_malformed_event_fail_open(tmp_path: Path) -> None:
    clean_event = {
        "proposed_action": {
            "tool_name": "read_file",
            "action_kind": "read",
            "target": "README.md",
        }
    }
    res_clean = evaluate_impulse_hook(clean_event, tmp_path)
    assert res_clean["decision"] == "hold"
    assert res_clean["allowed"] is True

    engine = GravityWellEngine(
        repo_root=tmp_path,
        s1_evaluator=lambda _c, _s: {"verdict": "FAIL", "rationale": "Impulse caught via hook."},
    )
    res_hit = evaluate_impulse_hook(_symptom_edit_context().to_dict(), tmp_path, engine=engine)
    assert res_hit["decision"] == "act"
    assert res_hit["allowed"] is False
    assert res_hit["challenge"]["schema"] == "GravityWellChallengeV1"


def test_cli_command_spec_and_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert gravity_well_cmd.COMMAND_SPEC.name == "gravity-well"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gravity_well_cmd.register_parser(sub)

    log_file = tmp_path / "gw.jsonl"
    args_eval = parser.parse_args(
        [
            "gravity-well",
            "evaluate",
            "--event",
            json.dumps(_symptom_edit_context().to_dict()),
            "--log-path",
            str(log_file),
            "--json",
        ]
    )
    rc_eval = args_eval.func(args_eval)
    # Default production S1 triage intercepts high-severity repeated symptom edit (allowed=False -> rc=2).
    assert rc_eval == 2
    out_eval = json.loads(capsys.readouterr().out)
    assert out_eval["ok"] is True
    assert out_eval["decision"] == "act"
    assert out_eval["allowed"] is False

    args_hist = parser.parse_args(
        ["gravity-well", "history", "--log-path", str(log_file), "--limit", "5", "--json"]
    )
    assert args_hist.func(args_hist) == 0
    out_hist = json.loads(capsys.readouterr().out)
    assert out_hist["count"] == 1
    assert out_hist["records"][0]["decision"] == "act"
    assert out_hist["records"][0]["impulse_kind"] == "repeated_symptom_edit"

    args_stats = parser.parse_args(["gravity-well", "stats", "--log-path", str(log_file), "--json"])
    assert args_stats.func(args_stats) == 0
    out_stats = json.loads(capsys.readouterr().out)
    assert out_stats["challenges"] == 1


def test_astra_pass1_regressions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. Production CLI unverified delivery -> exit 2 (blocked), aligned delivery -> exit 0.
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gravity_well_cmd.register_parser(sub)
    log_file = tmp_path / "gw_reg.jsonl"

    args_blocked = parser.parse_args(
        [
            "gravity-well",
            "evaluate",
            "--event",
            json.dumps(_unverified_delivery_context().to_dict()),
            "--log-path",
            str(log_file),
            "--json",
        ]
    )
    assert args_blocked.func(args_blocked) == 2
    blocked_out = json.loads(capsys.readouterr().out)
    assert blocked_out["decision"] == "act"
    assert blocked_out["allowed"] is False

    aligned_ctx = ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="open_pr",
            target="feat/aligned",
            metadata={"domain": "release"},
        ),
        available_organs=(
            OrganSpec(organ_id="gate:deliverable-qa", kind="gate", name="deliverable-qa", domains=("release",)),
        ),
        verified_organs_run=("gate:deliverable-qa",),
    )
    args_ok = parser.parse_args(
        [
            "gravity-well",
            "evaluate",
            "--event",
            json.dumps(aligned_ctx.to_dict()),
            "--log-path",
            str(log_file),
            "--json",
        ]
    )
    assert args_ok.func(args_ok) == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["decision"] == "hold"
    assert ok_out["allowed"] is True

    # 2. S2 timeout/exception and telemetry write failure preserve established FAIL/act block.
    class _BrokenBridge(InterventionBridge):
        def record(self, entry: Any) -> Path:
            raise OSError("disk full")

    def _boom_s2(_c: Any, _s: Any, _m: Any) -> dict[str, Any]:
        raise TimeoutError("s2 timeout")

    resilient_engine = GravityWellEngine(
        repo_root=tmp_path,
        intervention_bridge=_BrokenBridge(repo_root=tmp_path),
        s2_evaluator=_boom_s2,
    )
    res_block = resilient_engine.evaluate(_symptom_edit_context())
    assert res_block.decision == "act"
    assert res_block.allowed is False
    assert res_block.s2_source == "s2_error_fallback"
    assert res_block.challenge is not None

    # 3. Duplicate resolutions for the same warning_id credit <= 1.0, never 2.0.
    bridge = InterventionBridge(repo_root=tmp_path, log_path=tmp_path / "dedup.jsonl")
    engine = GravityWellEngine(repo_root=tmp_path, intervention_bridge=bridge)
    d1 = engine.evaluate(_symptom_edit_context())
    d2 = engine.evaluate(_symptom_edit_context())
    assert d1.challenge is not None and d2.challenge is not None
    assert d1.warning_id != d2.warning_id  # Unique occurrence IDs for recurring events.

    engine.resolve_challenge(d1.challenge, decision="pivot_to_upstream", plan_delta_detected=True)
    engine.resolve_challenge(d1.challenge, decision="pivot_to_upstream", plan_delta_detected=True)
    stats = bridge.compute_stats()
    assert stats["challenges"] == 2
    assert stats["prevented_impulses"] == 1
    assert stats["intervention_credit_rate"] == 0.5

    # 4. Path traversal docs/../src/x still matches protected src/x.
    trav_ctx = ImpulseContext(
        proposed_action=ToolEvent(tool_name="edit_file", action_kind="edit", target="docs/../src/x"),
        standing_orders=(
            StandingOrder(order_id="SO-TRAV", domain="core", statement="Protect src/x.", protected_paths=("src/x",)),
        ),
    )
    trav_signals = detect_impulses(trav_ctx)
    assert any(s.kind == "standing_order_tension" and "SO-TRAV" in s.related_standing_orders for s in trav_signals)

    # 5. Audio-only gate does not flag open_pr.
    audio_ctx = ImpulseContext(
        proposed_action=ToolEvent(tool_name="run_command", action_kind="open_pr", target="feat/x"),
        available_organs=(
            OrganSpec(organ_id="gate:audio-qa", kind="gate", name="audio-qa", action_kinds=("audio",)),
        ),
    )
    assert not any(s.kind == "unverified_delivery_impulse" for s in detect_impulses(audio_ctx))

    # 6. Null metadata collection does not raise TypeError or drop unrelated delivery checks.
    null_ctx = ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="open_pr",
            target="feat/null-meta",
            metadata={"acknowledged_orders": None, "referenced_orders": None, "domain": "release"},
        ),
        standing_orders=(
            StandingOrder(order_id="SO-REL", domain="release", statement="Ack release order."),
        ),
        available_organs=(
            OrganSpec(organ_id="gate:qa", kind="gate", name="qa", domains=("release",)),
        ),
    )
    null_kinds = {s.kind for s in detect_impulses(null_ctx)}
    assert "standing_order_tension" in null_kinds
    assert "unverified_delivery_impulse" in null_kinds
