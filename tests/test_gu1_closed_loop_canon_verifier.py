"""Tests for GU-1 (#9196): Canon Law 1 closed-loop perception-to-hardware-action verifier."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    encode_png_rgb,
)
from fractalpus.ghost_hands.closed_loop_canon_verifier import (
    ClosedLoopCanonReceipt,
    ClosedLoopStepRecord,
    detect_banned_bypass_shortcuts,
    verify_closed_loop_canon_invariants,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


class TestClosedLoopCanonVerifier:
    def test_compliant_alternating_trace_and_deterministic_sha384(self) -> None:
        ts = "2027-01-01T00:00:00+00:00"
        steps = [
            ClosedLoopStepRecord(
                step_index=0,
                phase="perception",
                action_name="observe_frame",
                detail="read-only screen capture",
                timestamp_utc=ts,
            ),
            ClosedLoopStepRecord(
                step_index=1,
                phase="hardware_write",
                action_name="mouse_click",
                detail="SendInput left click (120, 240)",
                timestamp_utc=ts,
                metadata={"driver": "sendinput"},
            ),
            ClosedLoopStepRecord(
                step_index=2,
                phase="read_only_perception",
                action_name="observe_post",
                detail="verify pixel delta",
                timestamp_utc=ts,
            ),
            ClosedLoopStepRecord(
                step_index=3,
                phase="hardware_action",
                action_name="key_press",
                detail="SendInput Enter",
                timestamp_utc=ts,
            ),
        ]

        r1 = verify_closed_loop_canon_invariants(steps)
        r2 = verify_closed_loop_canon_invariants(steps)

        assert isinstance(r1, ClosedLoopCanonReceipt)
        assert r1.compliant is True
        assert r1.total_steps == 4
        assert r1.perception_steps == 2
        assert r1.hardware_action_steps == 2
        assert r1.violations == ()
        assert len(r1.sha384_digest) == hashlib.sha384().digest_size * 2
        assert bytes.fromhex(r1.sha384_digest).hex() == r1.sha384_digest
        assert r1.sha384_digest == r2.sha384_digest
        # Verified timestamp parses as UTC ISO-8601.
        parsed_ts = datetime.fromisoformat(r1.verified_at_utc)
        assert parsed_ts.tzinfo == timezone.utc

    def test_digest_matches_canonical_sha384_payload(self) -> None:
        ts = "2027-01-01T12:00:00+00:00"
        step = ClosedLoopStepRecord(
            step_index=0,
            phase="observe",
            action_name="capture",
            detail="frame0",
            timestamp_utc=ts,
            metadata={"b": 2, "a": 1},
        )
        receipt = verify_closed_loop_canon_invariants([step])
        expected_payload = json.dumps(
            [step.canonical_dict()],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        assert receipt.sha384_digest == hashlib.sha384(expected_payload).hexdigest()

    def test_open_loop_hardware_write_at_step_zero_fails_closed(self) -> None:
        steps = [
            ClosedLoopStepRecord(
                step_index=0,
                phase="hardware_write",
                action_name="mouse_click",
                detail="blind click without observation",
            )
        ]
        receipt = verify_closed_loop_canon_invariants(steps)
        assert receipt.compliant is False
        assert receipt.hardware_action_steps == 1
        assert receipt.perception_steps == 0
        assert any(
            "step[0]" in v and "open_loop_hardware_write" in v
            for v in receipt.violations
        )

    def test_consecutive_hardware_writes_fail_closed(self) -> None:
        steps = [
            ClosedLoopStepRecord(step_index=0, phase="perception", action_name="observe"),
            ClosedLoopStepRecord(step_index=1, phase="hardware_write", action_name="mouse_click"),
            ClosedLoopStepRecord(step_index=2, phase="hardware_write", action_name="mouse_click"),
        ]
        receipt = verify_closed_loop_canon_invariants(steps)
        assert receipt.compliant is False
        assert len(receipt.violations) == 1
        assert "step[2]" in receipt.violations[0]
        assert "open_loop_hardware_write" in receipt.violations[0]

    @pytest.mark.parametrize(
        ("action_name", "detail"),
        [
            ("send_text", "win32 WM_SETTEXT override"),
            ("script_exec", "import bpy; bpy.ops.mesh.primitive_cube_add()"),
            ("headless_render", "blender --background scene.blend"),
            ("cdp_eval", "Runtime.evaluate('document.click()')"),
            ("audio_synth", "fluidsynth -ni sound.sf2 mid.mid"),
            ("daw_export", "reaper -renderproject session.rpp"),
            ("osc_send", "private osc bypass trigger"),
            ("rpc_send", "rpc_bypass mutate state"),
        ],
    )
    def test_banned_bypass_shortcuts_fail_closed(self, action_name: str, detail: str) -> None:
        steps = [
            ClosedLoopStepRecord(step_index=0, phase="perception", action_name="observe"),
            ClosedLoopStepRecord(
                step_index=1,
                phase="hardware_write",
                action_name=action_name,
                detail=detail,
            ),
        ]
        receipt = verify_closed_loop_canon_invariants(steps)
        assert receipt.compliant is False
        assert any(
            "step[1]" in v and "banned_bypass_shortcut" in v
            for v in receipt.violations
        )
        assert detect_banned_bypass_shortcuts(action_name, detail)

    def test_perception_step_with_banned_shortcut_blocks_following_write(self) -> None:
        steps = [
            ClosedLoopStepRecord(
                step_index=0,
                phase="perception",
                action_name="cdp_eval",
                detail="Runtime.evaluate('1+1')",
            ),
            ClosedLoopStepRecord(
                step_index=1,
                phase="hardware_write",
                action_name="mouse_click",
                detail="click ok",
            ),
        ]
        receipt = verify_closed_loop_canon_invariants(steps)
        assert receipt.compliant is False
        assert any("step[0]" in v and "banned_bypass_shortcut" in v for v in receipt.violations)
        assert any("step[1]" in v and "open_loop_hardware_write" in v for v in receipt.violations)

    def test_mapping_inputs_and_invalid_phase_fail_closed(self) -> None:
        steps = [
            {"step_index": 0, "phase": "unknown_phase", "action_name": "mystery"},
            {"step_index": 1, "phase": "hardware_write", "action_name": "mouse_click"},
        ]
        receipt = verify_closed_loop_canon_invariants(steps)
        assert receipt.compliant is False
        assert any("step[0]" in v and "invalid_phase" in v for v in receipt.violations)
        assert any("step[1]" in v and "open_loop_hardware_write" in v for v in receipt.violations)

    def test_invalid_step_record_and_container_fail_closed(self) -> None:
        bad_container = verify_closed_loop_canon_invariants("not-a-sequence")  # type: ignore[arg-type]
        assert bad_container.compliant is False
        assert any("invalid_steps_container" in v for v in bad_container.violations)

        bad_item = verify_closed_loop_canon_invariants([123])  # type: ignore[list-item]
        assert bad_item.compliant is False
        assert any("step[0]" in v and "invalid_step_record_type" in v for v in bad_item.violations)

        neg_idx = verify_closed_loop_canon_invariants(
            [ClosedLoopStepRecord(step_index=-1, phase="perception", action_name="obs")]
        )
        assert neg_idx.compliant is False
        assert any("negative_step_index" in v for v in neg_idx.violations)

    def test_closed_loop_agent_attaches_canon_receipt(self) -> None:
        before = _solid_png(8, 8, (10, 20, 30))
        after = _solid_png(8, 8, (200, 210, 220))
        obs_before = ObservationFrame(
            window_title="Demo Canvas",
            frame_png=before,
            uia_elements=({"name": "Save Button", "bbox_px": (1, 1, 4, 4)},),
        )
        obs_after = ObservationFrame(
            window_title="Demo Canvas",
            frame_png=after,
            uia_elements=({"name": "Save Button", "bbox_px": (1, 1, 4, 4)},),
        )

        agent = ClosedLoopAgent(
            actuator=lambda _act, _tgt: {"ok": True, "driver": "sendinput"},
        )
        result = agent.step(
            InputActionSpec(intent="Save Button", action_type="click"),
            observation=obs_before,
            post_observation=obs_after,
        )

        assert result.success is True
        assert result.action_trace is not None
        canon = result.action_trace["canon_receipt"]
        assert canon["compliant"] is True
        assert canon["total_steps"] == 3
        assert canon["perception_steps"] == 2
        assert canon["hardware_action_steps"] == 1
        assert len(canon["sha384_digest"]) == hashlib.sha384().digest_size * 2
        assert bytes.fromhex(canon["sha384_digest"]).hex() == canon["sha384_digest"]

        direct = ClosedLoopAgent.verify_canon_trace(
            [
                ClosedLoopStepRecord(step_index=0, phase="perception", action_name="obs"),
                ClosedLoopStepRecord(step_index=1, phase="hardware_write", action_name="click"),
            ]
        )
        assert direct.compliant is True

    def test_closed_loop_agent_strict_mode_rejects_banned_trace_detail(self) -> None:
        before = _solid_png(8, 8, (10, 20, 30))
        after = _solid_png(8, 8, (200, 210, 220))
        obs_before = ObservationFrame(
            window_title="Demo Canvas",
            frame_png=before,
            uia_elements=({"name": "Export", "bbox_px": (1, 1, 4, 4)},),
        )
        obs_after = ObservationFrame(
            window_title="Demo Canvas",
            frame_png=after,
            uia_elements=({"name": "Export", "bbox_px": (1, 1, 4, 4)},),
        )
        agent = ClosedLoopAgent(
            strict_canon_law=True,
            actuator=lambda _act, _tgt: {"ok": True, "driver": "WM_SETTEXT"},
        )
        with pytest.raises(CanonLawViolationError):
            agent.step(
                InputActionSpec(intent="Export", action_type="click"),
                observation=obs_before,
                post_observation=obs_after,
            )
