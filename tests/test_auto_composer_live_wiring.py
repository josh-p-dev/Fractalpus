"""Behavioral tests for Auto-Composer live S2/Jev wiring and hyphenated CLI matching."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.smartscripts.auto_composer import (
    PortalNode,
    build_default_jev_fn,
    build_default_s2_llm_fn,
    compose_portal_plan,
    search_portal_catalog,
)


def _sample_cli_catalog() -> list[PortalNode]:
    return [
        PortalNode(
            id="blood:doctor",
            kind="blood",
            description="Run local organism diagnostics and invariant checks.",
            command="fractalpus doctor --json",
            tags=("blood", "doctor", "verify", "diagnostics"),
        ),
        PortalNode(
            id="sovereign:hyper_squad",
            kind="blood",
            description="Run a hyper-parallel ephemeral micro-mind squad via HyperSquadRunner.",
            command="fractalpus sovereign hyper-squad",
            tags=("sovereign", "hyper_squad", "parallel", "minds"),
        ),
        PortalNode(
            id="cli:release-train",
            kind="cli",
            description="Manage the autonomic continuous micro-release train.",
            command="fractalpus release-train",
            tags=("cli", "ops", "release-train"),
        ),
        PortalNode(
            id="cli:contradiction-scan",
            kind="cli",
            description="Detect semantic contradictions between candidate invariants and active beliefs/policies.",
            command="fractalpus contradiction-scan",
            tags=("cli", "consolidation", "contradiction-scan"),
        ),
        PortalNode(
            id="cli:reopen-ideas",
            kind="cli",
            description="Mine deferred ADRs, blocked TODOs, and graveyard notes into Reopen Radar.",
            command="fractalpus reopen-ideas",
            tags=("cli", "intelligence", "reopen-ideas"),
        ),
        PortalNode(
            id="cli:truth-check",
            kind="cli",
            description="Run the 3-stage fail-closed Truth-Check gauntlet and verify signed receipts.",
            command="fractalpus truth-check",
            tags=("cli", "ops", "truth-check"),
        ),
        PortalNode(
            id="cli:merge-train",
            kind="cli",
            description="Batch and merge green disjoint PRs through the merge train.",
            command="fractalpus merge-train",
            tags=("cli", "ops", "merge-train"),
        ),
        PortalNode(
            id="portal:embedded_s2",
            kind="embedded_s2",
            description="Structured JSON reasoning portal (System-2 fail-open).",
            tags=("s2", "reasoning", "json", "synthesis", "deepseek"),
        ),
        PortalNode(
            id="portal:jev_s1",
            kind="jev_s1",
            description="Calibrated System-1 appraisal and branching gate (Jev S1).",
            tags=("s1", "jev", "appraisal", "gate", "verify", "branch"),
        ),
    ]


def test_build_default_s2_llm_fn_returns_none_without_key() -> None:
    fn = build_default_s2_llm_fn(key_resolver=lambda: None)
    assert fn is None


def test_build_default_s2_llm_fn_uses_floor_and_uncapped_config(monkeypatch: Any) -> None:
    captured_init: dict[str, Any] = {}
    captured_ask: dict[str, Any] = {}

    class _FakeOpenRouterClient:
        def __init__(self, **kwargs: Any) -> None:
            captured_init.update(kwargs)

        def ask_json(self, prompt: str, **kwargs: Any) -> Any:
            captured_ask["prompt"] = prompt
            captured_ask.update(kwargs)
            return SimpleNamespace(
                ok=True,
                text="",
                parsed_json={
                    "composition_id": "fake-s2-plan",
                    "goal": "check release train",
                    "nodes": [
                        {
                            "id": "entry",
                            "kind": "det",
                            "target_id": "cli:release-train",
                            "depends_on": [],
                            "output_key": "out",
                        },
                        {
                            "id": "s2_reason",
                            "kind": "embedded_s2",
                            "target_id": "portal:embedded_s2",
                            "input_bindings": {"context": "$entry.out"},
                            "depends_on": ["entry"],
                            "output_key": "plan",
                        },
                        {
                            "id": "jev_gate",
                            "kind": "jev_s1",
                            "target_id": "portal:jev_s1",
                            "input_bindings": {"candidate": "$s2_reason.plan"},
                            "depends_on": ["s2_reason"],
                            "output_key": "verdict",
                        },
                    ],
                },
                error=None,
            )

    import fractalpus.intel.openrouter_client as orc_mod

    monkeypatch.setattr(orc_mod, "resolve_openrouter_key", lambda: "sk-or-test-key")
    monkeypatch.setattr(orc_mod, "OpenRouterClient", _FakeOpenRouterClient)

    llm_fn = build_default_s2_llm_fn()
    assert llm_fn is not None

    # Verify uncapped :floor + sort="price" routing configuration
    expected_model = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    assert captured_init["default_model"] == expected_model
    assert captured_init["daily_budget_usd"] is None
    assert captured_init["auto_provider_routing"] is True

    catalog = _sample_cli_catalog()
    plan = compose_portal_plan(
        "check release-train readiness",
        catalog,
        llm_fn=llm_fn,
    )
    assert plan.metadata["synthesizer"] == "llm_s2"
    assert captured_ask["model"] == expected_model
    assert captured_ask["max_tokens"] is None


def test_build_default_jev_fn_returns_none_without_key() -> None:
    fn = build_default_jev_fn(key_resolver=lambda: None)
    assert fn is None


def test_build_default_jev_fn_uses_hosted_jev_1_16_0_uncapped() -> None:
    captured: dict[str, Any] = {}

    def _fake_ask_pack(state: Any, questions: Any, **kwargs: Any) -> Any:
        captured["state"] = state
        captured["questions"] = questions
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            status="ok",
            answered_model=HOSTED_JEV_MODEL_ID,
            call_id="jev-call-123",
            latency_ms=42.5,
            answer={
                "model": HOSTED_JEV_MODEL_ID,
                "answers": {
                    "covers_goal": {"type": "noul", "noul": 0.91},
                    "missing_safety_gate": {"type": "noul", "noul": 0.08},
                    "verdict": {
                        "type": "choice",
                        "choice": "proceed",
                        "confidence": 0.88,
                        "probabilities": {"proceed": 0.88, "revise": 0.07, "hold": 0.05},
                    },
                },
            },
            http_error_summary=None,
            error_code=None,
            fallback_reason=None,
        )

    jev_fn = build_default_jev_fn(ask_pack_fn=_fake_ask_pack)
    assert jev_fn is not None

    catalog = _sample_cli_catalog()
    plan = compose_portal_plan(
        "run release-train and contradiction scan",
        catalog,
        jev_fn=jev_fn,
    )

    assert captured["kwargs"]["model"] == HOSTED_JEV_MODEL_ID
    assert captured["kwargs"]["enforce_budget"] is False
    assert captured["kwargs"]["budget_run_cap_usd"] is None
    assert captured["kwargs"]["budget_daily_cap_usd"] is None
    q_types = {q["id"]: q["type"] for q in captured["questions"]}
    assert q_types == {
        "covers_goal": "noul",
        "missing_safety_gate": "noul",
        "verdict": "choice",
    }
    verdict_q = next(q for q in captured["questions"] if q["id"] == "verdict")
    assert set(verdict_q["criteria"].keys()) == {"proceed", "revise", "hold"}
    assert plan.jev_appraisal is not None
    assert plan.jev_appraisal["source"] == "jev_s1"
    assert plan.jev_appraisal["model"] == HOSTED_JEV_MODEL_ID
    assert plan.jev_appraisal["covers_goal"] is True
    assert plan.jev_appraisal["missing_safety_gate"] is False
    assert plan.jev_appraisal["verdict"] == "proceed"


def test_compose_auto_wire_gracefully_falls_back_when_keys_absent(monkeypatch: Any) -> None:
    import fractalpus.smartscripts.auto_composer as ac_mod

    monkeypatch.setattr(ac_mod, "build_default_s2_llm_fn", lambda: None)
    monkeypatch.setattr(ac_mod, "build_default_jev_fn", lambda: None)

    plan = compose_portal_plan(
        "run release-train and contradiction scan",
        _sample_cli_catalog(),
        auto_wire=True,
    )
    assert plan.metadata["synthesizer"] == "deterministic_fallback"
    assert plan.jev_appraisal is not None
    assert plan.jev_appraisal["source"] == "deterministic_fallback"


def test_hyphenated_cli_capabilities_match_without_synthesize_stubs() -> None:
    catalog = _sample_cli_catalog()
    cases = [
        ("run release train readiness", "cli:release-train"),
        ("run release-train readiness", "cli:release-train"),
        ("run contradiction scan before release", "cli:contradiction-scan"),
        ("run reopen ideas scan", "cli:reopen-ideas"),
        ("run truth check gauntlet", "cli:truth-check"),
        ("check open PR merge-train", "cli:merge-train"),
    ]
    for goal, expected_id in cases:
        top = search_portal_catalog(catalog, goal, top_k=3)
        assert top[0].id == expected_id, f"Expected {expected_id} first for {goal!r}, got {top[0].id}"

        plan = compose_portal_plan(goal, catalog)
        target_ids = {n.target_id for n in plan.nodes}
        assert expected_id in target_ids, f"Expected {expected_id} in plan for {goal!r}, got {target_ids}"
        assert not any(n.needs_synthesis for n in plan.nodes), f"Unexpected stub for {goal!r}: {plan.nodes}"
        assert not any(
            str(n.spec.get("command", "")).startswith("echo synthesize_") for n in plan.nodes
        )


def test_dogfood_multi_clause_goal_matches_real_cli_tools() -> None:
    goal = (
        "Run doctor diagnostics, check open PR merge-train and release-train readiness, "
        "and run contradiction scan before cutting a micro-release"
    )
    plan = compose_portal_plan(goal, _sample_cli_catalog())
    reused = set(plan.lineage["reused_tools"])
    assert "blood:doctor" in reused
    assert "cli:merge-train" in reused
    assert "cli:release-train" in reused
    assert "cli:contradiction-scan" in reused
    assert "sovereign:hyper_squad" not in reused
    assert not any(n.needs_synthesis for n in plan.nodes)
    assert plan.jev_appraisal is not None
    assert plan.jev_appraisal["covers_goal"] is True
    assert plan.jev_appraisal["verdict"] == "proceed"


def test_compose_cli_supports_offline_flag(monkeypatch: Any, capsys: Any) -> None:
    import fractalpus.commands as commands_mod
    import fractalpus.commands.compose_cmd as compose_cmd

    captured_auto_wire: list[bool] = []
    real_compose = compose_cmd.compose_portal_plan

    def _spy(goal: str, catalog: Any, **kwargs: Any) -> Any:
        captured_auto_wire.append(bool(kwargs.get("auto_wire", False)))
        kwargs["auto_wire"] = False
        return real_compose(goal, catalog, **kwargs)

    monkeypatch.setattr(compose_cmd, "compose_portal_plan", _spy)

    commands_mod.discover_commands()
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd")
    commands_mod.register_all_commands(sub)

    args_offline = parser.parse_args(
        ["compose", "portal", "--goal", "run doctor and release-train", "--offline", "--json"]
    )
    assert args_offline.func(args_offline) == 0
    out_offline = json.loads(capsys.readouterr().out)
    assert out_offline["composition"]["metadata"]["synthesizer"] == "deterministic_fallback"
    assert captured_auto_wire[-1] is False

    args_live = parser.parse_args(
        ["compose", "portal", "--goal", "run doctor and release-train", "--json"]
    )
    assert args_live.func(args_live) == 0
    capsys.readouterr()
    assert captured_auto_wire[-1] is True
