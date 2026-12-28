"""Behavioral tests for the hybrid S0 + Jev 1.16 skills mesh router (#3496)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh.skill_router import (
    DEFAULT_INDEX_RELPATH,
    RECEIPT_SCHEMA_VERSION,
    RoutingReceipt,
    build_followup_chain,
    emit_feedback_event,
    load_skill_graph,
    normalize_skill_graph,
    route_next_skill,
    score_s0_candidates,
)


def _build_representative_mesh_index() -> dict[str, Any]:
    """Representative 12-capability mesh graph fixture (test-only data)."""
    return {
        "schema_version": "1.0",
        "skills": {
            "recover-intent": {
                "produces": ["IntentGapBundleV1"],
                "consumes": ["BrownfieldRepoState"],
                "autonomic_hooks": ["SessionStart"],
                "signals": ["brownfield_gap", "missing_vision"],
                "priority": 1.1,
            },
            "unhollow": {
                "produces": ["UnhollowPlanV1"],
                "consumes": ["IntentGapBundleV1"],
                "autonomic_hooks": ["PostToolUse"],
                "signals": ["hollow_stubs", "placeholder_surface"],
                "priority": 1.0,
            },
            "specialize": {
                "produces": ["SquadForgeManifestV1"],
                "consumes": ["UnhollowPlanV1"],
                "autonomic_hooks": ["PreInvocation"],
                "signals": ["missing_specialists"],
                "priority": 1.0,
            },
            "shatter": {
                "produces": ["ShatterSlicePlanV1"],
                "consumes": ["SquadForgeManifestV1"],
                "autonomic_hooks": ["PreInvocation"],
                "signals": ["large_wave", "multi_subsystem"],
                "priority": 1.0,
            },
            "truth-check": {
                "produces": ["TruthCheckReceiptV1"],
                "consumes": ["ShatterSlicePlanV1"],
                "autonomic_hooks": ["PostToolUse"],
                "signals": ["unverified_claim", "pr_ready"],
                "priority": 1.05,
            },
            "handoff-capsule": {
                "produces": ["ShiftHandoffCapsuleV1"],
                "consumes": ["TruthCheckReceiptV1"],
                "autonomic_hooks": ["Stop"],
                "signals": ["compaction_pressure", "shift_end"],
                "priority": 1.0,
            },
            "hunt-smartscripts": {
                "produces": ["HuntedToolManifestV1"],
                "consumes": ["FrictionTraceV1"],
                "autonomic_hooks": ["Stop"],
                "signals": ["repeated_shell_pattern"],
                "priority": 1.0,
            },
            "trial-brief": {
                "produces": ["TrialBriefV1"],
                "consumes": ["HuntedToolManifestV1"],
                "autonomic_hooks": ["PreToolUse"],
                "signals": ["candidate_tool_ready"],
                "priority": 1.0,
            },
            "distill-mind": {
                "produces": ["MicroMindBlueprintV1"],
                "consumes": ["TrialBriefV1"],
                "autonomic_hooks": ["Stop"],
                "signals": ["eval_dataset_ready"],
                "priority": 1.0,
            },
            "rsi-loop": {
                "produces": ["RsiPatchPlanV1"],
                "consumes": ["FrictionDigestV1"],
                "autonomic_hooks": ["Stop"],
                "signals": ["mast_friction_spike"],
                "priority": 1.0,
            },
            "borax-party": {
                "produces": ["AntiSlopVerdictV1"],
                "consumes": ["CandidateDiffV1"],
                "autonomic_hooks": ["PreToolUse"],
                "signals": ["slop_risk", "anti_theater_flag"],
                "priority": 1.0,
            },
            "exorcise": {
                "produces": ["BrownfieldRepoState"],
                "consumes": ["LegacyRepoAuditV1"],
                "autonomic_hooks": ["SessionStart"],
                "signals": ["legacy_cruft"],
                "priority": 1.0,
            },
        },
        "edges": [
            {"source": "recover-intent", "target": "unhollow", "artifact": "IntentGapBundleV1", "weight": 1.2},
            {"source": "unhollow", "target": "specialize", "artifact": "UnhollowPlanV1", "weight": 1.2},
            {"source": "specialize", "target": "shatter", "artifact": "SquadForgeManifestV1", "weight": 1.2},
            {"source": "shatter", "target": "truth-check", "artifact": "ShatterSlicePlanV1", "weight": 1.2},
            {"source": "truth-check", "target": "handoff-capsule", "artifact": "TruthCheckReceiptV1", "weight": 1.2},
            {"source": "hunt-smartscripts", "target": "trial-brief", "artifact": "HuntedToolManifestV1", "weight": 1.1},
            {"source": "trial-brief", "target": "distill-mind", "artifact": "TrialBriefV1", "weight": 1.1},
            {"source": "exorcise", "target": "recover-intent", "artifact": "BrownfieldRepoState", "weight": 1.1},
        ],
    }


def _write_index(tmp_path: Path, payload: dict[str, Any]) -> Path:
    index_path = tmp_path / DEFAULT_INDEX_RELPATH
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(payload), encoding="utf-8")
    return index_path


def test_twelve_representative_repo_states_accuracy_and_chains(tmp_path: Path) -> None:
    """Routing 12 representative downstream states achieves >= 90% accuracy with sibling chains."""
    _write_index(tmp_path, _build_representative_mesh_index())
    graph = load_skill_graph(repo_root=tmp_path)

    cases: list[dict[str, Any]] = [
        {
            "name": "post_exorcise_brownfield",
            "completed_skill": "exorcise",
            "emitted_artifacts": ["BrownfieldRepoState"],
            "hook_event": "SessionStart",
            "repo_signals": ["brownfield_gap"],
            "expected": "recover-intent",
            "expected_chain_prefix": "unhollow",
        },
        {
            "name": "post_recover_intent",
            "completed_skill": "recover-intent",
            "emitted_artifacts": ["IntentGapBundleV1"],
            "hook_event": "PostToolUse",
            "repo_signals": ["hollow_stubs"],
            "expected": "unhollow",
            "expected_chain_prefix": "specialize",
        },
        {
            "name": "post_unhollow",
            "completed_skill": "unhollow",
            "emitted_artifacts": ["UnhollowPlanV1"],
            "hook_event": "PreInvocation",
            "repo_signals": ["missing_specialists"],
            "expected": "specialize",
            "expected_chain_prefix": "shatter",
        },
        {
            "name": "post_specialize",
            "completed_skill": "specialize",
            "emitted_artifacts": ["SquadForgeManifestV1"],
            "hook_event": "PreInvocation",
            "repo_signals": ["large_wave"],
            "expected": "shatter",
            "expected_chain_prefix": "truth-check",
        },
        {
            "name": "post_shatter",
            "completed_skill": "shatter",
            "emitted_artifacts": ["ShatterSlicePlanV1"],
            "hook_event": "PostToolUse",
            "repo_signals": ["pr_ready"],
            "expected": "truth-check",
            "expected_chain_prefix": "handoff-capsule",
        },
        {
            "name": "post_truth_check",
            "completed_skill": "truth-check",
            "emitted_artifacts": ["TruthCheckReceiptV1"],
            "hook_event": "Stop",
            "repo_signals": ["shift_end"],
            "expected": "handoff-capsule",
            "expected_chain_prefix": None,
        },
        {
            "name": "friction_trace_emitted",
            "completed_skill": None,
            "emitted_artifacts": ["FrictionTraceV1"],
            "hook_event": "Stop",
            "repo_signals": ["repeated_shell_pattern"],
            "expected": "hunt-smartscripts",
            "expected_chain_prefix": "trial-brief",
        },
        {
            "name": "post_hunt_smartscripts",
            "completed_skill": "hunt-smartscripts",
            "emitted_artifacts": ["HuntedToolManifestV1"],
            "hook_event": "PreToolUse",
            "repo_signals": ["candidate_tool_ready"],
            "expected": "trial-brief",
            "expected_chain_prefix": "distill-mind",
        },
        {
            "name": "post_trial_brief",
            "completed_skill": "trial-brief",
            "emitted_artifacts": ["TrialBriefV1"],
            "hook_event": "Stop",
            "repo_signals": ["eval_dataset_ready"],
            "expected": "distill-mind",
            "expected_chain_prefix": None,
        },
        {
            "name": "rsi_friction_digest",
            "completed_skill": None,
            "emitted_artifacts": ["FrictionDigestV1"],
            "hook_event": "Stop",
            "repo_signals": ["mast_friction_spike"],
            "expected": "rsi-loop",
            "expected_chain_prefix": None,
        },
        {
            "name": "slop_diff_gate",
            "completed_skill": None,
            "emitted_artifacts": ["CandidateDiffV1"],
            "hook_event": "PreToolUse",
            "repo_signals": ["slop_risk"],
            "expected": "borax-party",
            "expected_chain_prefix": None,
        },
        {
            "name": "legacy_audit_entry",
            "completed_skill": None,
            "emitted_artifacts": ["LegacyRepoAuditV1"],
            "hook_event": "SessionStart",
            "repo_signals": ["legacy_cruft"],
            "expected": "exorcise",
            "expected_chain_prefix": "recover-intent",
        },
    ]

    correct = 0
    for case in cases:
        receipt = route_next_skill(
            graph=graph,
            repo_root=tmp_path,
            completed_skill=case["completed_skill"],
            emitted_artifacts=case["emitted_artifacts"],
            hook_event=case["hook_event"],
            repo_signals=case["repo_signals"],
            enable_jev=False,
        )
        assert isinstance(receipt, RoutingReceipt)
        d = receipt.to_dict()
        assert d["schema_version"] == RECEIPT_SCHEMA_VERSION
        for required_key in (
            "selected_skill",
            "candidates",
            "s0_matches",
            "tie_breaker_source",
            "confidence",
            "reason",
            "followup_chain",
        ):
            assert required_key in d

        assert receipt.selected_skill in receipt.s0_matches
        assert 0.0 < receipt.confidence <= 1.0
        if receipt.selected_skill == case["expected"]:
            correct += 1
        expected_prefix = case["expected_chain_prefix"]
        if expected_prefix is not None:
            assert receipt.followup_chain
            assert receipt.followup_chain[0] == expected_prefix

    accuracy = correct / len(cases)
    assert accuracy >= 0.90, f"Expected >= 90% accuracy across 12 states, got {accuracy:.2%}"


def test_deterministic_route_flip_under_perturbation() -> None:
    """Perturbing edge weights, artifact weights, or Jev choice scores flips route deterministically."""
    graph = normalize_skill_graph(
        {
            "skills": {
                "source-skill": {"produces": ["SharedEnvelopeV1"]},
                "branch-alpha": {"consumes": ["SharedEnvelopeV1"], "priority": 1.0},
                "branch-beta": {"consumes": ["SharedEnvelopeV1"], "priority": 1.0},
                "branch-gamma": {"consumes": ["UrgentArtifactV1"], "priority": 1.5},
            },
            "edges": [
                {"source": "source-skill", "target": "branch-alpha", "artifact": "SharedEnvelopeV1", "weight": 1.0},
                {"source": "source-skill", "target": "branch-beta", "artifact": "SharedEnvelopeV1", "weight": 1.0},
            ],
        }
    )

    # 1. Edge-weight perturbation flips from branch-alpha to branch-beta.
    r_alpha = route_next_skill(
        graph=graph,
        completed_skill="source-skill",
        emitted_artifacts=["SharedEnvelopeV1"],
        edge_weight_overrides={"source-skill->branch-alpha": 2.0, "source-skill->branch-beta": 0.5},
        enable_jev=False,
    )
    r_beta = route_next_skill(
        graph=graph,
        completed_skill="source-skill",
        emitted_artifacts=["SharedEnvelopeV1"],
        edge_weight_overrides={"source-skill->branch-alpha": 0.5, "source-skill->branch-beta": 2.0},
        enable_jev=False,
    )
    assert r_alpha.selected_skill == "branch-alpha"
    assert r_beta.selected_skill == "branch-beta"

    # 2. Higher-priority conflicting artifact flips to branch-gamma.
    r_gamma = route_next_skill(
        graph=graph,
        completed_skill="source-skill",
        emitted_artifacts=["SharedEnvelopeV1", "UrgentArtifactV1"],
        artifact_weights={"UrgentArtifactV1": 3.0},
        enable_jev=False,
    )
    assert r_gamma.selected_skill == "branch-gamma"

    # 3. Jev choice score perturbation breaks close tie and flips cleanly.
    r_jev_a = route_next_skill(
        graph=graph,
        completed_skill="source-skill",
        emitted_artifacts=["SharedEnvelopeV1"],
        jev_choice_scores={"branch-alpha": 0.85, "branch-beta": 0.15},
    )
    r_jev_b = route_next_skill(
        graph=graph,
        completed_skill="source-skill",
        emitted_artifacts=["SharedEnvelopeV1"],
        jev_choice_scores={"branch-alpha": 0.12, "branch-beta": 0.88},
    )
    assert r_jev_a.selected_skill == "branch-alpha"
    assert r_jev_b.selected_skill == "branch-beta"
    assert r_jev_b.tie_breaker_source == "jev_choice"
    assert r_jev_b.model == HOSTED_JEV_MODEL_ID
    assert r_jev_b.confidence == pytest.approx(0.88, abs=1e-4)


def test_jev_ask_pack_choice_integration_and_offline_fallback(tmp_path: Path) -> None:
    """Injected Jev choice callable receives HOSTED_JEV_MODEL_ID and falls back cleanly on errors."""
    graph = normalize_skill_graph(
        {
            "skills": {
                "origin": {"produces": ["DeltaEnvelopeV1"]},
                "cand-one": {"consumes": ["DeltaEnvelopeV1"], "priority": 1.0},
                "cand-two": {"consumes": ["DeltaEnvelopeV1"], "priority": 1.0},
            }
        }
    )

    captured: dict[str, Any] = {}

    def fake_ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        model: str,
        caller_scope: str,
        receipt_ledger_path: Path,
        emit_receipt: bool,
    ) -> Any:
        captured["state"] = state
        captured["questions"] = questions
        captured["model"] = model
        captured["caller_scope"] = caller_scope
        return SimpleNamespace(
            status="ok",
            call_id="call-test-3496",
            input_tokens=100,
            output_tokens=0,
            requested_model=model,
            answered_model=model,
            answers={
                "next_capability": {
                    "choice": "cand-two",
                    "probabilities": {"cand-one": 0.21, "cand-two": 0.79},
                }
            },
        )

    receipt = route_next_skill(
        graph=graph,
        repo_root=tmp_path,
        completed_skill="origin",
        emitted_artifacts=["DeltaEnvelopeV1"],
        jev_ask_pack=fake_ask_pack,
    )
    assert captured["model"] == HOSTED_JEV_MODEL_ID
    assert captured["questions"][0]["type"] == "choice"
    assert set(captured["questions"][0]["choices"]) == {"cand-one", "cand-two"}
    assert receipt.selected_skill == "cand-two"
    assert receipt.tie_breaker_source == "jev_choice"
    assert receipt.model == HOSTED_JEV_MODEL_ID
    assert receipt.confidence == pytest.approx(0.79, abs=1e-4)
    assert receipt.jev_receipt is not None
    assert receipt.jev_receipt["call_id"] == "call-test-3496"
    assert receipt.candidates[0]["skill"] == "cand-two"

    # Raising error in Jev callable degrades deterministically without crashing.
    def broken_ask_pack(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("network offline")

    fallback = route_next_skill(
        graph=graph,
        repo_root=tmp_path,
        completed_skill="origin",
        emitted_artifacts=["DeltaEnvelopeV1"],
        jev_ask_pack=broken_ask_pack,
    )
    assert fallback.selected_skill in {"cand-one", "cand-two"}
    assert fallback.tie_breaker_source == "deterministic_fallback"
    assert fallback.jev_receipt is not None
    assert "fallback_error:RuntimeError" in fallback.jev_receipt["status"]


def test_dynamic_graph_accepts_arbitrary_skills_and_list_shape(tmp_path: Path) -> None:
    """Arbitrary newly dropped skills route dynamically with zero hardcoded registries."""
    _write_index(
        tmp_path,
        {
            "schema_version": "1.0",
            "skills": [
                {"name": "alpha-synth", "produces": ["SynthArtifactV9"]},
                {"name": "beta-verify", "consumes": ["SynthArtifactV9"], "produces": ["VerifiedV9"]},
                {"name": "gamma-ship", "consumes": ["VerifiedV9"]},
            ],
        },
    )
    graph = load_skill_graph(repo_root=tmp_path)
    assert {"alpha-synth", "beta-verify", "gamma-ship"}.issubset(graph.nodes.keys())

    receipt = route_next_skill(
        graph=graph,
        completed_skill="alpha-synth",
        emitted_artifacts=["SynthArtifactV9"],
        enable_jev=False,
    )
    assert receipt.selected_skill == "beta-verify"
    assert receipt.followup_chain == ["gamma-ship"]
    assert build_followup_chain(graph, "alpha-synth") == ["beta-verify", "gamma-ship"]


def test_no_match_excluded_visited_and_feedback_event(tmp_path: Path) -> None:
    """Handles empty/no-match states, cycle exclusion, and JSONL feedback emission."""
    graph = normalize_skill_graph(
        {
            "skills": {
                "step-a": {"produces": ["ArtA"]},
                "step-b": {"consumes": ["ArtA"], "produces": ["ArtB"]},
                "step-c": {"consumes": ["ArtB"], "enabled": False},
            }
        }
    )

    no_match = route_next_skill(
        graph=graph,
        emitted_artifacts=["UnknownEnvelopeV0"],
        enable_jev=False,
    )
    assert no_match.selected_skill is None
    assert no_match.tie_breaker_source == "no_match"
    assert no_match.s0_matches == []
    assert no_match.confidence == 0.0

    # Visited skill exclusion prevents routing back to step-b.
    excluded = score_s0_candidates(
        graph,
        emitted_artifacts=["ArtA"],
        completed_skill="step-a",
        visited_skills=["step-b"],
    )
    assert excluded == []

    # Disabled node is excluded from candidates.
    disabled = score_s0_candidates(graph, emitted_artifacts=["ArtB"])
    assert disabled == []

    # Feedback event appends valid JSONL atomically.
    receipt = route_next_skill(
        graph=graph,
        completed_skill="step-a",
        emitted_artifacts=["ArtA"],
        enable_jev=False,
    )
    fb_path = tmp_path / ".ops" / "skills_mesh_feedback.jsonl"
    record = emit_feedback_event(receipt, feedback_path=fb_path, outcome="accepted")
    assert record["persisted"] is True
    assert fb_path.is_file()
    lines = [ln for ln in fb_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert lines
    parsed = json.loads(lines[-1])
    assert parsed["selected_skill"] == "step-b"
    assert parsed["outcome"] == "accepted"


def test_offline_env_without_api_key_falls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When JEV_API_KEY is absent, close ties degrade cleanly to deterministic fallback."""
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    graph = normalize_skill_graph(
        {
            "skills": {
                "p": {"produces": ["Env1"]},
                "c1": {"consumes": ["Env1"]},
                "c2": {"consumes": ["Env1"]},
            }
        }
    )
    receipt = route_next_skill(
        graph=graph,
        repo_root=tmp_path,
        completed_skill="p",
        emitted_artifacts=["Env1"],
        enable_jev=True,
    )
    assert receipt.selected_skill in {"c1", "c2"}
    assert receipt.tie_breaker_source == "deterministic_fallback"
    assert receipt.jev_receipt is not None
    assert receipt.jev_receipt["status"] == "skipped_no_api_key"


def test_extract_jev_choice_supports_production_answer_dict() -> None:
    """Production JevDecision stores nested answers under ``decision.answer['answers']``."""
    from fractalpus.skills_mesh.skill_router import _extract_jev_choice

    prod_decision = SimpleNamespace(
        status="ok",
        answer={
            "answers": {
                "next_capability": {
                    "choice": "cand-two",
                    "probabilities": {"cand-one": 0.01, "cand-two": 0.99},
                }
            }
        },
    )
    picked, probs = _extract_jev_choice(prod_decision, "next_capability", ["cand-one", "cand-two"])
    assert picked == "cand-two"
    assert probs["cand-two"] == pytest.approx(0.99)
