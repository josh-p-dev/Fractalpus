"""Behavioral tests for crash-safe per-seat Tier B human-consent pause & resume gates (#7070)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands import closed_loop_agent, orchestrator, safety_walls


def _tier_b_cases() -> list[tuple[str, str, str, str]]:
    return [
        ("payments_checkout", "click checkout pay now", "https://shop.example.com/checkout", "browser"),
        ("external_post", "post_public announcement", "https://social.example.com/post", "browser"),
        ("destructive_delete", "delete_prod database", "prod-db-cluster", "browser"),
        ("login_mfa_captcha", "verify captcha turnstile", "https://auth.example.com/login", "browser"),
    ]


@pytest.mark.parametrize(("seat_suffix", "action", "target", "surface"), _tier_b_cases())
def test_tier_b_categories_pause_and_persist_receipt(
    tmp_path: Path,
    seat_suffix: str,
    action: str,
    target: str,
    surface: str,
) -> None:
    consent_file = tmp_path / ".ops" / "ghost_hands_consent_state.json"
    gate = safety_walls.SafetyWallGate(repo_root=tmp_path, consent_state_path=consent_file)
    seat_id = f"seat-{seat_suffix}"

    decision = gate.evaluate(action, target, surface=surface, seat_id=seat_id)
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.tier == safety_walls.ActionTier.TIER_B_HUMAN_CONFIRM.value

    state = gate.get_seat_state(seat_id)
    assert state is not None
    assert state.status == "paused"
    assert state.action_fingerprint
    assert state.consent_token
    assert state.receipt_id
    assert consent_file.exists()

    persisted = json.loads(consent_file.read_text(encoding="utf-8"))
    assert persisted["seats"][seat_id]["status"] == "paused"
    assert persisted["seats"][seat_id]["action_fingerprint"] == state.action_fingerprint


def test_crash_restart_recovers_paused_seat_and_enforces_fail_closed_resume(tmp_path: Path) -> None:
    consent_file = tmp_path / ".ops" / "ghost_hands_consent_state.json"
    gate1 = safety_walls.SafetyWallGate(repo_root=tmp_path, consent_state_path=consent_file)

    gate1.evaluate(
        "click checkout pay now",
        "https://shop.example.com/checkout",
        surface="browser",
        seat_id="seat-a",
    )
    paused = gate1.get_seat_state("seat-a")
    assert paused is not None

    # Simulate process restart with a fresh SafetyWallGate reading from disk.
    gate2 = safety_walls.SafetyWallGate(repo_root=tmp_path, consent_state_path=consent_file)
    recovered = gate2.get_seat_state("seat-a")
    assert recovered is not None
    assert recovered.status == "paused"
    assert recovered.action_fingerprint == paused.action_fingerprint
    assert recovered.consent_token == paused.consent_token

    # Reject missing decision.
    with pytest.raises(safety_walls.PermissionDeniedError):
        gate2.resume_seat(
            "seat-a",
            action_fingerprint=recovered.action_fingerprint,
            consent_token=recovered.consent_token,
        )

    # Reject missing token.
    with pytest.raises(safety_walls.PermissionDeniedError):
        gate2.resume_seat(
            "seat-a",
            human_decision="approve",
            action_fingerprint=recovered.action_fingerprint,
        )

    # Reject mismatched / stale / corrupted token.
    with pytest.raises(safety_walls.PermissionDeniedError):
        gate2.resume_seat(
            "seat-a",
            human_decision="approve",
            action_fingerprint=recovered.action_fingerprint,
            consent_token="corrupted-token-xyz",
        )

    # Reject mismatched fingerprint.
    with pytest.raises(safety_walls.PermissionDeniedError):
        gate2.resume_seat(
            "seat-a",
            human_decision="approve",
            action_fingerprint="0" * 64,
            consent_token=recovered.consent_token,
        )

    # Seat remains paused after all failed attempts.
    assert gate2.get_seat_state("seat-a").status == "paused"  # type: ignore[union-attr]

    # Valid resume succeeds.
    resumed = gate2.resume_seat(
        "seat-a",
        human_decision="approved",
        action_fingerprint=recovered.action_fingerprint,
        consent_token=recovered.consent_token,
        receipt_id=recovered.receipt_id,
    )
    assert resumed.status == "resumed"

    # Idempotent replay returns cleanly without duplicating state or raising.
    replayed = gate2.resume_seat(
        "seat-a",
        human_decision="approved",
        action_fingerprint=recovered.action_fingerprint,
        consent_token=recovered.consent_token,
        receipt_id=recovered.receipt_id,
    )
    assert replayed.status == "resumed"
    assert replayed.receipt_id == resumed.receipt_id


def test_stage_b_paused_seat_cannot_auto_unpause_or_bypass(tmp_path: Path) -> None:
    consent_file = tmp_path / ".ops" / "ghost_hands_consent_state.json"
    gate = safety_walls.SafetyWallGate(repo_root=tmp_path, consent_state_path=consent_file)

    paused = gate.pause_seat(
        "seat-stage-b",
        reason="Stage B (#5610) remains paused.",
        rule_id="STAGE_B_PAUSED",
        stage_b_paused=True,
    )
    assert paused.stage_b_paused is True

    with pytest.raises(safety_walls.PermissionDeniedError, match="Stage B"):
        gate.resume_seat(
            "seat-stage-b",
            human_decision="approve",
            action_fingerprint=paused.action_fingerprint,
            consent_token=paused.consent_token,
            receipt_id=paused.receipt_id,
        )
    assert gate.get_seat_state("seat-stage-b").status == "paused"  # type: ignore[union-attr]


def test_sibling_seats_progress_non_blocking_when_one_seat_pauses(tmp_path: Path) -> None:
    consent_file = tmp_path / ".ops" / "ghost_hands_consent_state.json"
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(
            repo_root=str(tmp_path),
            consent_state_path=str(consent_file),
        )
    )

    obs = closed_loop_agent.ObservationFrame(
        window_title="Studio",
        uia_snapshot={"state": "before"},
        uia_elements=(
            {"name": "Click", "role": "button", "bbox_px": (10, 10, 80, 30)},
        ),
    )
    post_obs = closed_loop_agent.ObservationFrame(
        window_title="Studio Done",
        uia_snapshot={"state": "after"},
        uia_elements=(
            {"name": "Clicked", "role": "button", "bbox_px": (10, 10, 80, 30)},
        ),
    )

    tasks = [
        {
            "seat_id": "seat-a",
            "agent_id": "agent-a",
            "intent": "click checkout pay now",
            "target": "https://shop.example.com/checkout",
            "surface": "browser",
        },
        {
            "seat_id": "seat-a",
            "agent_id": "agent-a",
            "intent": "click Render",
            "surface": "desktop",
            "observation": obs,
            "post_observation": post_obs,
        },
        {
            "seat_id": "seat-b",
            "agent_id": "agent-b",
            "intent": "click",
            "action_type": "click",
            "surface": "desktop",
            "observation": obs,
            "post_observation": post_obs,
        },
    ]

    report = orch.run_multi_agent_task(
        tasks,
        actuator_factory=lambda _aid: lambda _spec, _target: {"ok": True},
    )
    assert report.paused_count == 2
    assert report.succeeded_count == 1
    assert orch.get_seat_pause_state("seat-a") is not None
    assert orch.get_seat_pause_state("seat-a").status == "paused"  # type: ignore[union-attr]
    assert orch.get_seat_pause_state("seat-b") is None
    assert consent_file.exists()
