"""Tests for GY-2 (#9219): Ghost Hands Orchestrator Step-Determinism & Zero-Bypass Verifier."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import (
    closed_loop_agent,
    orchestrator,
    perception,
)
from fractalpus.ghost_hands import orchestrator_determinism_verifier as odv


def _sample_steps(*, timestamp: str = "2027-01-01T00:00:00+00:00") -> list[odv.OrchestratorStepRecord]:
    return [
        odv.OrchestratorStepRecord(
            step_index=0,
            seat_id="seat-a",
            agent_id="agent-a",
            action_type="click",
            intent="focus timeline",
            target="http://localhost:8080/timeline",
            surface="desktop",
            timestamp=timestamp,
        ),
        odv.OrchestratorStepRecord(
            step_index=1,
            seat_id="seat-a",
            agent_id="agent-a",
            action_type="key_press",
            intent="open export dialog",
            target="http://localhost:8080/dialog",
            surface="desktop",
            metadata={"key": "e"},
            timestamp=timestamp,
        ),
    ]


def _make_obs(rgb: tuple[int, int, int]) -> closed_loop_agent.ObservationFrame:
    r, g, b = rgb
    png = perception.encode_png(12, 12, bytes([r, g, b, 255]) * (12 * 12))
    return closed_loop_agent.ObservationFrame(
        frame_png=png,
        uia_elements=({"role": "button", "name": "click", "bbox": (1, 1, 10, 10)},),
    )


def test_deterministic_hardware_transcript_reproduces_exact_sha384() -> None:
    baseline = _sample_steps(timestamp="2027-01-01T00:00:00+00:00")
    replay = _sample_steps(timestamp="2027-01-01T05:12:34+00:00")

    expected_digest = odv.compute_orchestrator_transcript_sha384(baseline)
    sha384_hex_len = hashlib.sha384().digest_size * 2
    assert len(expected_digest) == sha384_hex_len
    assert all(ch in "0123456789abcdef" for ch in expected_digest)

    receipt = odv.verify_orchestrator_determinism(
        baseline,
        replay_steps=replay,
        baseline_sha384=expected_digest,
        verified_at="2027-01-01T06:00:00+00:00",
    )
    assert receipt.deterministic is True
    assert receipt.compliant is True
    assert receipt.ok is True
    assert receipt.sha384_digest == expected_digest
    assert receipt.baseline_sha384 == expected_digest
    assert receipt.step_count == 2
    assert receipt.violations == ()
    assert receipt.verified_at == "2027-01-01T06:00:00+00:00"

    as_dict = receipt.to_dict()
    assert as_dict["deterministic"] is True
    assert as_dict["compliant"] is True
    assert as_dict["sha384_digest"] == expected_digest


def test_reordered_replay_step_fails_closed() -> None:
    baseline = _sample_steps()
    reordered = [baseline[1], baseline[0]]

    receipt = odv.verify_orchestrator_determinism(baseline, replay_steps=reordered)
    codes = {v.code for v in receipt.violations}
    assert receipt.deterministic is False
    assert receipt.ok is False
    assert "REPLAY_ORDER_MISMATCH" in codes
    assert "REPLAY_DIGEST_MISMATCH" in codes
    assert "REPLAY_NON_MONOTONIC_STEP_ORDER" in codes


def test_mutated_replay_step_payload_fails_closed_with_step_index() -> None:
    baseline = _sample_steps()
    mutated = [
        baseline[0],
        odv.OrchestratorStepRecord(
            step_index=1,
            seat_id="seat-a",
            agent_id="agent-a",
            action_type="key_press",
            intent="open different dialog",
            target="http://localhost:8080/dialog",
            surface="desktop",
            metadata={"key": "e"},
        ),
    ]

    receipt = odv.verify_orchestrator_determinism(baseline, replay_steps=mutated)
    assert receipt.deterministic is False
    assert receipt.compliant is True
    drift = [v for v in receipt.violations if v.code == "REPLAY_PAYLOAD_DRIFT"]
    assert len(drift) == 1
    assert drift[0].step_index == 1
    assert "intent" in drift[0].detail
    assert any(v.code == "REPLAY_DIGEST_MISMATCH" for v in receipt.violations)


def test_replay_length_mismatch_and_invalid_baseline_fail_closed() -> None:
    baseline = _sample_steps()
    receipt = odv.verify_orchestrator_determinism(
        baseline,
        replay_steps=[baseline[0]],
        baseline_sha384="not-a-valid-sha384",
    )
    codes = {v.code for v in receipt.violations}
    assert receipt.deterministic is False
    assert "REPLAY_LENGTH_MISMATCH" in codes
    assert "REPLAY_DIGEST_MISMATCH" in codes
    assert "INVALID_BASELINE_SHA384" in codes


def test_empty_and_negative_index_transcripts_fail_closed() -> None:
    empty_receipt = odv.verify_orchestrator_determinism([])
    assert empty_receipt.deterministic is False
    assert empty_receipt.step_count == 0
    assert empty_receipt.violations[0].code == "EMPTY_TRANSCRIPT"

    neg_receipt = odv.verify_orchestrator_determinism(
        [
            odv.OrchestratorStepRecord(
                step_index=-1,
                seat_id="seat-a",
                agent_id="agent-a",
                action_type="click",
            )
        ]
    )
    assert neg_receipt.deterministic is False
    assert any(v.code == "NEGATIVE_STEP_INDEX" and v.step_index == -1 for v in neg_receipt.violations)


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"action_type": "cdp_eval"}, "BYPASS_ACTION_CDP_EVAL"),
        ({"command": "Runtime.evaluate('1+1')"}, "BYPASS_CDP_RUNTIME_EVAL"),
        ({"action_type": "urllib_download"}, "BYPASS_ACTION_URLLIB_DOWNLOAD"),
        ({"command": "curl -L https://example.com/file.bin"}, "BYPASS_CURL_DOWNLOAD"),
        ({"action_type": "wm_settext"}, "BYPASS_ACTION_WM_SETTEXT"),
        ({"command": "studio-app --background --python script.py"}, "BYPASS_BACKGROUND_PYTHON"),
        ({"command": "daw-app -renderproject session.rpp"}, "BYPASS_RENDER_PROJECT"),
        ({"command": "osc://127.0.0.1:9000/track/1"}, "BYPASS_PRIVATE_OSC_RPC"),
        ({"action_type": "rpc_bypass"}, "BYPASS_ACTION_RPC_BYPASS"),
        ({"metadata": {"use_bpy": True}}, "BYPASS_FLAG_USE_BPY"),
        ({"metadata": {"backend": "wm_settext"}}, "BYPASS_MODE_WM_SETTEXT"),
        ({"hardware_verified": False}, "UNVERIFIED_NON_HARDWARE_ACTION"),
    ],
)
def test_banned_canon_law1_bypass_fails_closed_with_exact_step_index(
    kwargs: dict[str, Any],
    expected_code: str,
) -> None:
    steps = [
        _sample_steps()[0],
        odv.OrchestratorStepRecord(
            step_index=7,
            seat_id="seat-b",
            agent_id="agent-b",
            action_type=str(kwargs.get("action_type", "click")),
            intent="attempt action",
            command=str(kwargs.get("command", "")),
            metadata=kwargs.get("metadata", {}),
            hardware_verified=bool(kwargs.get("hardware_verified", True)),
        ),
    ]
    # Note: step_index 0 -> 7 is strictly monotonic so deterministic=True.
    receipt = odv.verify_orchestrator_determinism(steps)
    assert receipt.deterministic is True
    assert receipt.compliant is False
    assert receipt.ok is False

    matching = [v for v in receipt.violations if v.code == expected_code]
    assert matching, f"Expected {expected_code} in {[v.code for v in receipt.violations]}"
    assert matching[0].step_index == 7


def test_orchestrator_integration_wires_determinism_verifier(tmp_path: Path) -> None:
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(
            repo_root=str(tmp_path),
            world_state_storage_dir=str(tmp_path / "ws"),
        )
    )
    snap = orch.status()
    assert "orchestrator_determinism_verifier" in snap["wired_modules"]

    def actuator_factory(_agent_id: str) -> Any:
        def _act(spec: closed_loop_agent.InputActionSpec, _info: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "action": spec.action_type, "backend": "os_hardware"}

        return _act

    tasks = [
        {
            "seat_id": "seat-a",
            "agent_id": "seat-a",
            "intent": "click",
            "action_type": "click",
            "target": "http://localhost:8080/ok",
            "surface": "desktop",
            "observation": _make_obs((10, 10, 10)),
            "post_observation": _make_obs((200, 10, 10)),
        }
    ]
    first = orch.run_multi_agent_task(tasks, actuator_factory=actuator_factory)
    assert first.ok is True
    assert first.determinism_receipt is not None
    assert first.determinism_receipt["deterministic"] is True
    assert first.determinism_receipt["compliant"] is True
    digest = first.determinism_receipt["sha384_digest"]
    assert len(digest) == hashlib.sha384().digest_size * 2

    second = orch.run_multi_agent_task(
        tasks,
        actuator_factory=actuator_factory,
        baseline_sha384=digest,
    )
    assert second.ok is True
    assert second.determinism_receipt is not None
    assert second.determinism_receipt["sha384_digest"] == digest

    mismatched = orch.run_multi_agent_task(
        tasks,
        actuator_factory=actuator_factory,
        baseline_sha384="0" * 96,
    )
    assert mismatched.ok is False
    assert mismatched.determinism_receipt is not None
    assert mismatched.determinism_receipt["deterministic"] is False
    assert any(
        v["code"] == "BASELINE_DIGEST_MISMATCH"
        for v in mismatched.determinism_receipt["violations"]
    )

    bypass = orch.run_multi_agent_task(
        [
            {
                "seat_id": "seat-b",
                "agent_id": "seat-b",
                "intent": "bypass via eval",
                "action_type": "cdp_eval",
            }
        ],
        actuator_factory=actuator_factory,
    )
    assert bypass.ok is False
    assert bypass.failed_count == 1
    assert bypass.results[0]["rule_id"] == "CANON_LAW_1_HOLLOWING_REFUSED"
    assert bypass.determinism_receipt is not None
    assert bypass.determinism_receipt["compliant"] is False
    assert any(
        v["step_index"] == 0 and v["code"] == "BYPASS_ACTION_CDP_EVAL"
        for v in bypass.determinism_receipt["violations"]
    )
