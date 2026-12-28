"""Behavioral tests for ``fractalpus.skills_mesh.recover_intent_bridge``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh import recover_intent_bridge as bridge


def _make_greenfield_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "greenfield_repo"
    repo.mkdir(parents=True)
    return repo


def _make_brownfield_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "brownfield_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    (repo / "src" / "worker.py").write_text("def run() -> None:\n    pass\n", encoding="utf-8")
    (repo / "src" / "api.py").write_text("def handle() -> str:\n    return 'ok'\n", encoding="utf-8")
    (repo / "README.md").write_text("# Brownfield App\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    ops = repo / ".ops" / "intent_archaeology"
    ops.mkdir(parents=True)
    (repo / ".ops" / "MISSION.json").write_text(
        json.dumps({"status": "active", "scope_repo": repo.name}),
        encoding="utf-8",
    )
    (ops / "audit_report.json").write_text(
        json.dumps({
            "requirements": [
                {"gap_id": "g-hollow", "verdict": "HOLLOWED_OUT", "title": "Auth flow stubbed out"},
                {"gap_id": "g-friction", "verdict": "REPEATED_FRICTION", "title": "Manual release steps"},
                {"gap_id": "g-dropped", "verdict": "DROPPED", "title": "Deferred caching idea"},
                {"gap_id": "g-split", "verdict": "MULTI_SUBSYSTEM", "title": "Cross-cutting refactor"},
            ]
        }),
        encoding="utf-8",
    )
    return repo


def test_detect_repo_signals_distinguishes_greenfield_and_brownfield(tmp_path: Path) -> None:
    green = _make_greenfield_repo(tmp_path)
    brown = _make_brownfield_repo(tmp_path)

    green_sig = bridge.detect_repo_signals(green, probe_git=False)
    brown_sig = bridge.detect_repo_signals(brown, probe_git=False)

    assert green_sig.repo_kind == "greenfield"
    assert green_sig.code_file_count == 0
    assert green_sig.brownfield_score < brown_sig.brownfield_score

    assert brown_sig.repo_kind == "brownfield"
    assert brown_sig.code_file_count >= 3
    assert brown_sig.has_ops_state is True
    assert brown_sig.has_existing_intent_audit is True
    assert "README.md" in brown_sig.prior_art_files
    assert "AGENTS.md" in brown_sig.prior_art_files


def test_jev_gate_three_outcomes_via_transport(tmp_path: Path) -> None:
    brown = _make_brownfield_repo(tmp_path)
    signals = bridge.detect_repo_signals(brown, probe_git=False)
    captured_models: list[str] = []

    def _make_transport(scores: dict[str, float]) -> Any:
        def _transport(payload: dict[str, Any]) -> dict[str, Any]:
            captured_models.append(str(payload.get("model")))
            return {"model": payload["model"], "scores": scores}

        return _transport

    act_decision = bridge.evaluate_jev_gate(
        signals,
        gaps=[{"gap_id": "g1", "verdict": "HOLLOWED_OUT"}],
        jev_transport=_make_transport({"should_defer_or_hold": 0.10, "needs_human_escalation": 0.15}),
    )
    escalate_decision = bridge.evaluate_jev_gate(
        signals,
        gaps=[{"gap_id": "g1", "verdict": "HOLLOWED_OUT"}],
        jev_transport=_make_transport({"should_defer_or_hold": 0.20, "needs_human_escalation": 0.55}),
    )
    hold_decision = bridge.evaluate_jev_gate(
        signals,
        gaps=[{"gap_id": "g1", "verdict": "HOLLOWED_OUT"}],
        jev_transport=_make_transport({"should_defer_or_hold": 0.85, "needs_human_escalation": 0.10}),
    )

    assert act_decision.outcome == "act"
    assert escalate_decision.outcome == "escalate"
    assert hold_decision.outcome == "hold"

    assert act_decision.evaluation_source == "hosted_jev"
    assert escalate_decision.jev_invoked is True
    assert hold_decision.jev_status == "ok"
    assert set(captured_models) == {HOSTED_JEV_MODEL_ID}


def test_jev_gate_offline_fallback_is_deterministic_and_uses_ssot_model(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    green_sig = bridge.detect_repo_signals(_make_greenfield_repo(tmp_path), probe_git=False)
    brown_sig = bridge.detect_repo_signals(_make_brownfield_repo(tmp_path), probe_git=False)

    green_gate = bridge.evaluate_jev_gate(green_sig, live_jev=True)
    brown_gate = bridge.evaluate_jev_gate(
        brown_sig,
        gaps=[{"gap_id": "g1", "verdict": "DROPPED"}],
        live_jev=True,
    )

    assert green_gate.outcome == "hold"
    assert green_gate.evaluation_source == "deterministic_fallback"
    assert green_gate.model == HOSTED_JEV_MODEL_ID
    assert green_gate.jev_status == "unavailable"

    assert brown_gate.outcome == "act"
    assert brown_gate.evaluation_source == "deterministic_fallback"
    assert brown_gate.model == HOSTED_JEV_MODEL_ID


def test_jev_gate_error_escalates_fail_open(tmp_path: Path) -> None:
    brown_sig = bridge.detect_repo_signals(_make_brownfield_repo(tmp_path), probe_git=False)

    def _boom(_payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("network unreachable")

    decision = bridge.evaluate_jev_gate(
        brown_sig,
        gaps=[{"gap_id": "g1", "verdict": "HOLLOWED_OUT"}],
        jev_transport=_boom,
    )

    assert decision.outcome == "escalate"
    assert decision.jev_invoked is True
    assert decision.jev_status == "error"
    assert decision.evaluation_source == "deterministic_fallback"
    assert "network unreachable" in (decision.fallback_reason or "")


def test_route_gaps_to_all_four_downstream_skills(tmp_path: Path) -> None:
    brown = _make_brownfield_repo(tmp_path)
    gaps = [
        {"gap_id": "g1", "verdict": "HOLLOWED_OUT", "title": "Placeholder handler"},
        {"gap_id": "g2", "verdict": "REPEATED_FRICTION", "title": "Manual check loop"},
        {"gap_id": "g3", "verdict": "DROPPED", "title": "Archived idea in graveyard"},
        {"gap_id": "g4", "verdict": "MULTI_SUBSYSTEM", "title": "Oversized refactor"},
    ]
    dispatched_targets: list[str] = []

    def _dispatch(handoff: bridge.DownstreamHandoffV1) -> None:
        dispatched_targets.append(handoff.target_skill)

    handoffs, errors = bridge.route_gaps_to_downstream(
        brown,
        gaps,
        gate_outcome="act",
        dispatcher=_dispatch,
    )

    assert not errors
    target_set = {h.target_skill for h in handoffs}
    assert target_set == {"unhollow", "hunt-smartscripts", "reopen-ideas", "shatter"}
    assert set(dispatched_targets) == target_set
    assert all(h.status == "dispatched" for h in handoffs)
    assert all(h.envelope_schema == "IntentGapBundleV1" for h in handoffs)
    assert all(h.source_skill == "recover-intent" for h in handoffs)
    assert all(h.gap_count >= 1 for h in handoffs)


def test_route_gaps_dispatcher_exception_is_fail_open(tmp_path: Path) -> None:
    brown = _make_brownfield_repo(tmp_path)
    gaps = [
        {"gap_id": "g1", "verdict": "HOLLOWED_OUT", "title": "Stub"},
        {"gap_id": "g2", "verdict": "DROPPED", "title": "Old idea"},
    ]

    def _flaky_dispatch(handoff: bridge.DownstreamHandoffV1) -> None:
        if handoff.target_skill == "unhollow":
            raise RuntimeError("downstream unavailable")

    handoffs, errors = bridge.route_gaps_to_downstream(
        brown,
        gaps,
        gate_outcome="act",
        dispatcher=_flaky_dispatch,
    )

    by_target = {h.target_skill: h for h in handoffs}
    assert by_target["unhollow"].status == "failed_open"
    assert by_target["reopen-ideas"].status == "dispatched"
    assert any("unhollow" in err for err in errors)


def test_session_start_bridge_end_to_end_brownfield_and_greenfield(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    brown = _make_brownfield_repo(tmp_path)
    green = _make_greenfield_repo(tmp_path)

    empty_root = tmp_path / "empty_sessions"
    empty_root.mkdir(parents=True)
    isolated_roots = {
        "claude_code": empty_root,
        "codex_cli": empty_root,
        "antigravity": empty_root,
    }

    brown_receipt = bridge.run_session_start_recover_intent_bridge(
        brown,
        extra_roots=isolated_roots,
        probe_git=False,
        live_jev=False,
    )
    assert brown_receipt.ok is True
    assert brown_receipt.event == "SessionStart"
    assert brown_receipt.repo_signals.repo_kind == "brownfield"
    assert brown_receipt.gate.outcome == "act"
    assert brown_receipt.should_trigger is True
    assert {h.target_skill for h in brown_receipt.handoffs} == {
        "unhollow",
        "hunt-smartscripts",
        "reopen-ideas",
        "shatter",
    }
    assert brown_receipt.to_dict()["schema_version"] == "RecoverIntentBridgeReceiptV1"

    green_receipt = bridge.run_session_start_recover_intent_bridge(
        green,
        extra_roots=isolated_roots,
        probe_git=False,
        live_jev=False,
    )
    assert green_receipt.ok is True
    assert green_receipt.repo_signals.repo_kind == "greenfield"
    assert green_receipt.gate.outcome == "hold"
    assert green_receipt.should_trigger is False
    assert not green_receipt.handoffs


def test_realized_live_excluded_and_handoff_to_envelope_validates(tmp_path: Path) -> None:
    """REALIZED_LIVE entries are never reopened; DownstreamHandoffV1.to_envelope() passes validator."""
    from fractalpus.skills_mesh.artifact_handoff import assert_valid_envelope

    repo = _make_brownfield_repo(tmp_path)
    audit_path = repo / ".ops" / "intent_archaeology" / "audit_report.json"
    audit_path.write_text(
        json.dumps({"requirements": [{"gap_id": "done-1", "verdict": "REALIZED_LIVE", "title": "Already shipped"}]}),
        encoding="utf-8",
    )
    receipt = bridge.run_session_start_recover_intent_bridge(
        repo,
        probe_git=False,
        live_jev=False,
    )
    assert receipt.handoffs == ()

    handoffs, errors = bridge.route_gaps_to_downstream(
        repo,
        [{"gap_id": "g-open", "verdict": "HOLLOWED_OUT", "title": "Real stub"}],
        gate_outcome="act",
    )
    assert not errors
    assert handoffs
    env = handoffs[0].to_envelope()
    assert assert_valid_envelope(env, expected_type="IntentGapBundleV1").ok is True
