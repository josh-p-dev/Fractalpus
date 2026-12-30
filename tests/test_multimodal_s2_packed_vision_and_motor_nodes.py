"""Behavioral tests for Packed Vision Fan-Out, Multimodal S2 Payloads, Temporal AV Ring Buffer, and SmartScript Hardware Motor Nodes."""

from __future__ import annotations

import base64
import hashlib
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    PackedVisionQuestionResult,
    encode_png_rgb,
    run_packed_vision_fanout,
)
from fractalpus.ghost_hands.visual_cells.capture_ring_buffer import (
    TemporalAVRingBuffer,
    enforce_capture_ring_buffer,
    get_shared_av_ring_buffer,
)
from fractalpus.intel.openrouter_client import (
    _redact_messages,
    build_image_url_block,
    build_input_audio_block,
    build_multimodal_message,
    build_video_url_block,
    compute_cache_key,
)
from fractalpus.smartscripts.dag import DagNode
from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    DeoptPolicyRequiredError,
    InputPurityViolationError,
    execute_motor_node,
    hw_click,
    hw_drag,
    hw_hotkey,
    hw_move,
    hw_scroll,
    hw_type,
    input_purity_gate,
)


def _make_png(width: int = 32, height: int = 32, rgb: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


# ---------------------------------------------------------------------------
# 1. Packed Multi-Question jev-1.16.0 Vision Fan-Out
# ---------------------------------------------------------------------------


class TestPackedVisionFanOut:
    def test_single_pass_returns_structured_box_noul_error_modal_metacog_and_receipts(self) -> None:
        png = _make_png(64, 48, (10, 90, 200))
        expected_digest = hashlib.sha256(png).hexdigest()
        calls: list[dict[str, Any]] = []

        def fake_ask_pack(
            state: dict[str, Any],
            questions: list[dict[str, Any]],
            assets: dict[str, Any] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            calls.append({"state": state, "questions": questions, "assets": assets})
            return {
                "model": "jev-1.16.0",
                "answers": {
                    "box": {"box": [0.1, 0.5, 0.2, 0.8], "confidence": 0.92},
                    "noul": {"noul": 0.88},
                    "error_modal": {"noul": 0.05},
                    "metacog": {"choice": "act", "confidence": 0.91, "rationale": "clear_target"},
                },
                "_provenance": {
                    "resolved_cost_usd": 0.0012,
                    "input_tokens": 420,
                    "output_tokens": 64,
                },
            }

        pyramid = JevVisualPyramid(ask_pack_fn=fake_ask_pack)
        res = run_packed_vision_fanout(
            png,
            query="Submit button",
            pyramid=pyramid,
            noul_predicate="Submit button is visible and enabled",
            force_stdlib=True,
        )

        assert isinstance(res, PackedVisionQuestionResult)
        assert len(calls) == 1
        assert [q["id"] for q in calls[0]["questions"]] == ["box", "noul", "error_modal", "metacog"]
        assert "frame_0" in (calls[0]["assets"] or {})

        assert res.frame_digest == expected_digest
        assert res.cache_hit is False
        assert res.requests_made == 1
        assert res.answered_model == "jev-1.16.0"
        assert isinstance(res.estimated_cost_usd, float)
        assert res.estimated_cost_usd >= 0.0

        assert res.box.found is True
        assert res.box.bbox_px is not None
        assert res.box.confidence == pytest.approx(0.92)
        assert res.noul.passed is True
        assert res.noul.score == pytest.approx(0.88)
        assert res.error_modal.detected is False
        assert res.metacog.decision == "act"

        assert len(res.vision_receipts) == 1
        receipt = res.vision_receipts[0]
        assert receipt["kind"] == "packed_vision_fanout"
        assert receipt["frame_digest"] == expected_digest
        assert receipt["answered_model"] == "jev-1.16.0"
        assert receipt["estimated_cost_usd"] == res.estimated_cost_usd
        assert receipt["execution_kind"] == "hosted_api"
        assert receipt["questions"] == ["box", "noul", "error_modal", "metacog"]

    def test_error_modal_forces_escalate_decision(self) -> None:
        png = _make_png(32, 32, (200, 30, 30))

        def fake_ask_pack(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "model": "jev-1.16.0",
                "answers": {
                    "box": {"box": [0.2, 0.4, 0.2, 0.6], "confidence": 0.90},
                    "noul": {"noul": 0.85},
                    "error_modal": {"noul": 0.93, "label": "crash_dialog"},
                    "metacog": {"choice": "act", "confidence": 0.89},
                },
                "_provenance": {"resolved_cost_usd": 0.001},
            }

        pyramid = JevVisualPyramid(ask_pack_fn=fake_ask_pack)
        res = pyramid.run_packed_vision_fanout(png, query="Save button", force_stdlib=True)

        assert res.error_modal.detected is True
        assert res.error_modal.label == "crash_dialog"
        assert res.metacog.decision == "escalate"
        assert "error_modal_detected" in res.metacog.rationale

    def test_sha256_frame_digest_cache_reuse_and_invalidation_on_new_frame(self) -> None:
        png_a = _make_png(32, 32, (10, 20, 30))
        png_b = _make_png(32, 32, (200, 100, 50))
        call_count = 0

        def fake_ask_pack(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return {
                "model": "jev-1.16.0",
                "answers": {
                    "box": {"box": [0.0, 0.5, 0.0, 0.5], "confidence": 0.8},
                    "noul": {"noul": 0.75},
                    "error_modal": {"noul": 0.02},
                    "metacog": {"choice": "hold", "confidence": 0.3},
                },
                "_provenance": {"resolved_cost_usd": 0.0008},
            }

        pyramid = JevVisualPyramid(ask_pack_fn=fake_ask_pack)
        first = pyramid.run_packed_vision_fanout(png_a, query="OK button", force_stdlib=True)
        second = pyramid.run_packed_vision_fanout(png_a, query="OK button", force_stdlib=True)
        third = pyramid.run_packed_vision_fanout(png_b, query="OK button", force_stdlib=True)

        assert call_count == 2
        assert first.cache_hit is False
        assert first.requests_made == 1
        assert second.cache_hit is True
        assert second.requests_made == 0
        assert second.estimated_cost_usd == 0.0
        assert second.frame_digest == first.frame_digest
        assert third.cache_hit is False
        assert third.requests_made == 1
        assert third.frame_digest != first.frame_digest


# ---------------------------------------------------------------------------
# 2. Real Multimodal S2 Payload Support
# ---------------------------------------------------------------------------


class TestMultimodalS2Payloads:
    def test_build_image_video_audio_blocks_and_message(self, tmp_path: Path) -> None:
        raw_img = b"\x89PNG\r\n\x1a\nfake"
        raw_vid = b"\x00\x00\x00\x18ftypmp42"
        raw_aud = b"RIFF\x24\x00\x00\x00WAVEfmt "

        img_path = tmp_path / "shot.png"
        img_path.write_bytes(raw_img)
        vid_path = tmp_path / "clip.mp4"
        vid_path.write_bytes(raw_vid)
        aud_path = tmp_path / "voice.wav"
        aud_path.write_bytes(raw_aud)

        # Bytes
        img_block = build_image_url_block(raw_img, mime_type="image/png", detail="high")
        assert img_block["type"] == "image_url"
        assert img_block["image_url"]["detail"] == "high"
        assert img_block["image_url"]["url"].startswith("data:image/png;base64,")

        # Path
        vid_block = build_video_url_block(vid_path)
        assert vid_block["type"] == "video_url"
        assert vid_block["video_url"]["url"].startswith("data:video/mp4;base64,")

        # URL
        url_block = build_image_url_block("https://example.com/frame.jpg")
        assert url_block["image_url"]["url"] == "https://example.com/frame.jpg"

        # Data URI
        b64_img = base64.b64encode(raw_img).decode("ascii")
        uri_block = build_image_url_block(f"data:image/png;base64,{b64_img}")
        assert uri_block["image_url"]["url"] == f"data:image/png;base64,{b64_img}"

        # Audio from bytes, Path, and data URI
        aud_block_bytes = build_input_audio_block(raw_aud, audio_format="wav")
        assert aud_block_bytes["type"] == "input_audio"
        assert aud_block_bytes["input_audio"]["format"] == "wav"
        assert aud_block_bytes["input_audio"]["data"] == base64.b64encode(raw_aud).decode("ascii")

        aud_block_path = build_input_audio_block(aud_path, audio_format="")
        assert aud_block_path["input_audio"]["format"] == "wav"

        b64_aud = base64.b64encode(raw_aud).decode("ascii")
        aud_block_uri = build_input_audio_block(f"data:audio/wav;base64,{b64_aud}")
        assert aud_block_uri["input_audio"]["format"] == "wav"
        assert aud_block_uri["input_audio"]["data"] == b64_aud

        # Combined multimodal message
        msg = build_multimodal_message(
            "user",
            "Analyze this capture",
            images=[img_path],
            videos=[vid_block],
            audios=[aud_block_bytes],
        )
        assert msg["role"] == "user"
        assert [p["type"] for p in msg["content"]] == ["text", "image_url", "video_url", "input_audio"]

    def test_mime_and_format_validation_rejects_invalid_inputs(self) -> None:
        with pytest.raises(ValueError, match="image"):
            build_image_url_block(b"abc", mime_type="text/plain")
        with pytest.raises(ValueError, match="image"):
            build_image_url_block(b"abc", mime_type=None)
        with pytest.raises(ValueError, match="detail"):
            build_image_url_block(b"abc", mime_type="image/png", detail="ultra")
        with pytest.raises(ValueError, match="video"):
            build_video_url_block(b"abc", mime_type="image/png")
        with pytest.raises(ValueError, match="audio format"):
            build_input_audio_block(b"abc", audio_format="avi")

    def test_redact_messages_redacts_text_secrets_and_preserves_media_blocks(self) -> None:
        img_block = build_image_url_block(b"sk-" + b"1234567890abcdef_not_a_real_secret", mime_type="image/png")
        aud_block = build_input_audio_block(b"audio-payload-bytes", audio_format="wav")
        fake_key = "sk-" + "abcdefghijklmnop"
        fake_win_path = "C:" + "\\Users\\" + "alice\\secret.txt"
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"Token {fake_key} Bearer xyz123456789 at {fake_win_path}",
                    },
                    img_block,
                    aud_block,
                ],
            }
        ]

        redacted = _redact_messages(messages)
        parts = redacted[0]["content"]
        text_part = parts[0]["text"]
        assert fake_key not in text_part
        assert "[REDACTED_API_KEY]" in text_part
        assert "Bearer [REDACTED]" in text_part
        assert "alice" not in text_part
        assert parts[1] == img_block
        assert parts[2] == aud_block

    def test_compute_cache_key_hashes_media_deterministically(self) -> None:
        img_a = build_image_url_block(b"frame-bytes-A", mime_type="image/png")
        img_b = build_image_url_block(b"frame-bytes-B", mime_type="image/png")
        aud_a = build_input_audio_block(b"audio-bytes-A", audio_format="wav")
        aud_b = build_input_audio_block(b"audio-bytes-B", audio_format="wav")

        key_a1 = compute_cache_key({"messages": [img_a, aud_a], "timestamp": 100})
        key_a2 = compute_cache_key({"messages": [img_a, aud_a], "timestamp": 200, "request_id": "req-2"})
        key_diff_img = compute_cache_key({"messages": [img_b, aud_a]})
        key_diff_aud = compute_cache_key({"messages": [img_a, aud_b]})

        assert key_a1 == key_a2
        assert key_a1 != key_diff_img
        assert key_a1 != key_diff_aud


# ---------------------------------------------------------------------------
# 3. Temporal AV Capture Ring Buffer
# ---------------------------------------------------------------------------


class TestTemporalAVRingBuffer:
    def test_push_frames_dirty_tiles_audio_and_fifo_eviction_by_count_bytes_window(self) -> None:
        # Eviction by max_frames
        buf_frames = TemporalAVRingBuffer(max_frames=2, max_audio_chunks=5, max_bytes=10_000, window_seconds=60.0)
        buf_frames.push_frame(b"f1", timestamp_s=10.0, dirty_tiles=[(0, 0, 10, 10)])
        buf_frames.push_frame(b"f2", timestamp_s=11.0, dirty_tiles=[(10, 10, 5, 5)])
        buf_frames.push_frame(b"f3", timestamp_s=12.0, dirty_tiles=[])
        snap = buf_frames.snapshot()
        assert [f.frame_bytes for f in snap.frames] == [b"f2", b"f3"]
        assert snap.frames[0].dirty_tiles == ((10, 10, 5, 5),)

        # Eviction by max_bytes
        buf_bytes = TemporalAVRingBuffer(max_frames=10, max_audio_chunks=10, max_bytes=10, window_seconds=60.0)
        buf_bytes.push_frame(b"123456", timestamp_s=1.0)
        buf_bytes.push_audio(b"abcd", timestamp_s=2.0)
        buf_bytes.push_frame(b"789012", timestamp_s=3.0)
        stats = buf_bytes.stats()
        assert stats["total_bytes"] <= 10
        assert buf_bytes.snapshot().frames[-1].frame_bytes == b"789012"

        # Eviction by window_seconds
        buf_win = TemporalAVRingBuffer(max_frames=10, max_audio_chunks=10, max_bytes=10_000, window_seconds=5.0)
        buf_win.push_frame(b"old", timestamp_s=100.0)
        buf_win.push_audio(b"old_a", timestamp_s=101.0)
        buf_win.push_frame(b"new", timestamp_s=108.0)
        win_snap = buf_win.snapshot()
        assert [f.frame_bytes for f in win_snap.frames] == [b"new"]
        assert len(win_snap.audio_chunks) == 0

    def test_concurrent_shared_buffer_and_export_s2_multimodal_blocks(self) -> None:
        channel = f"test_av_{uuid.uuid4().hex[:8]}"
        shared = get_shared_av_ring_buffer(channel)
        assert shared is get_shared_av_ring_buffer(channel)
        shared.clear()

        def worker(idx: int) -> None:
            buf = get_shared_av_ring_buffer(channel)
            ts = time.time() + idx * 0.01
            buf.push_frame(
                f"frame-{idx}".encode(),
                timestamp_s=ts,
                mime_type="image/png",
                video_bytes=f"vid-{idx}".encode(),
                video_mime_type="video/mp4",
            )
            buf.push_audio(f"aud-{idx}".encode(), timestamp_s=ts, duration_s=0.1, audio_format="wav")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        blocks = shared.export_s2_multimodal_blocks(include_audio=True, include_video=True)
        types = [b["type"] for b in blocks]
        assert types.count("image_url") == 6
        assert types.count("video_url") == 6
        assert types.count("input_audio") == 6
        assert all(b["image_url"]["url"].startswith("data:image/png;base64,") for b in blocks if b["type"] == "image_url")
        assert all(b["video_url"]["url"].startswith("data:video/mp4;base64,") for b in blocks if b["type"] == "video_url")
        assert all(b["input_audio"]["format"] == "wav" for b in blocks if b["type"] == "input_audio")
        shared.clear()

    def test_enforce_capture_ring_buffer_remains_functional(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "fractalpus.ghost_hands.visual_cells.capture_ring_buffer.validate_private_capture_path",
            lambda p: Path(p).resolve(),
        )
        monkeypatch.setattr(
            "fractalpus.ghost_hands.visual_cells.capture_ring_buffer._emit_visual_decision_effect",
            lambda **_kwargs: None,
        )
        old_file = tmp_path / "old.png"
        new_file = tmp_path / "new.png"
        old_file.write_bytes(b"a" * 200)
        new_file.write_bytes(b"b" * 100)
        now = time.time()
        os.utime(old_file, (now - 10, now - 10))
        os.utime(new_file, (now - 1, now - 1))
        # Trigger FIFO eviction by max_bytes=150
        result = enforce_capture_ring_buffer(tmp_path, max_bytes=150, ttl_hours=24.0, now_ts=now)
        assert result["remaining_files"] == 1
        assert result["remaining_bytes"] <= 150
        assert result["evicted_fifo"] == ["old.png"]


# ---------------------------------------------------------------------------
# 4. SmartScript Hardware Motor Nodes
# ---------------------------------------------------------------------------


class TestHardwareMotorNodes:
    def test_all_six_builders_and_dag_node_compatibility(self) -> None:
        policy = DeoptPolicy()
        nodes = [
            hw_move(10, 20, deopt_policy=policy, node_id="n_move"),
            hw_click(15, 25, button="left", clicks=2, deopt_policy=policy, node_id="n_click", depends_on=("n_move",)),
            hw_drag(10, 20, 100, 200, deopt_policy=policy, node_id="n_drag"),
            hw_scroll(50, 60, dy=-5, deopt_policy=policy, node_id="n_scroll"),
            hw_type("hello world", deopt_policy=policy, node_id="n_type"),
            hw_hotkey(["ctrl", "s"], deopt_policy=policy, node_id="n_hotkey"),
        ]
        expected_actions = ["hw_move", "hw_click", "hw_drag", "hw_scroll", "hw_type", "hw_hotkey"]
        for node, expected_action in zip(nodes, expected_actions, strict=True):
            dag_node = node.to_dag_node()
            assert isinstance(dag_node, DagNode)
            assert dag_node.kind == "ghost_hands_act"
            assert dag_node.spec["action"] == expected_action
            assert dag_node.spec["deopt_policy"]["enabled"] is True
            assert dag_node.spec["deopt_policy"]["escalation_target"] == "vision_s2"
        assert nodes[1].to_dag_node().depends_on == ("n_move",)

    @pytest.mark.parametrize(
        "bad_spec",
        [
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"note": "subprocess.run(['ls'])"}},
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"cmd": "echo hi"}},
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"note": "bpy.ops.mesh.add()"}},
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"note": "Runtime.evaluate"}},
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"note": "page.evaluate('1+1')"}},
            {"action": "hw_click", "params": {"x": 1, "y": 2}, "metadata": {"note": "osc://127.0.0.1:9000/play"}},
            {"action": "dom_click", "params": {"selector": "#btn"}},
        ],
    )
    def test_input_purity_gate_rejects_bypass_shortcuts(self, bad_spec: dict[str, Any]) -> None:
        with pytest.raises(InputPurityViolationError):
            input_purity_gate(bad_spec)

    def test_mandatory_deopt_policy_enforced(self) -> None:
        with pytest.raises((DeoptPolicyRequiredError, ValueError)):
            hw_click(10, 20, deopt_policy=None)
        with pytest.raises((DeoptPolicyRequiredError, ValueError)):
            DeoptPolicy(enabled=False)

    def test_execute_motor_node_deopts_and_succeeds(self) -> None:
        policy = DeoptPolicy(min_pixel_delta=0.05, vision_confidence_threshold=0.8)
        node = hw_click(100, 200, deopt_policy=policy, node_id="click_ok")

        # 1. Visual mismatch
        r_mismatch = execute_motor_node(
            node,
            post_check=lambda _n, _d: {"pixel_delta": 0.01, "vision_confidence": 0.9},
        )
        assert r_mismatch.ok is False
        assert r_mismatch.deoptimized is True
        assert r_mismatch.deopt_reason == "visual_mismatch"
        assert r_mismatch.escalation_target == "vision_s2"

        # 2. Modal interruption
        r_modal = execute_motor_node(
            node,
            post_check=lambda _n, _d: {"modal_detected": True, "pixel_delta": 0.2},
        )
        assert r_modal.ok is False
        assert r_modal.deoptimized is True
        assert r_modal.deopt_reason == "modal_interruption"
        assert r_modal.escalation_target == "vision_s2"
        assert r_modal.modal_detected is True

        # 3. Human preemption
        r_preempt = execute_motor_node(
            node,
            preemption_check=lambda: True,
        )
        assert r_preempt.ok is False
        assert r_preempt.deoptimized is True
        assert r_preempt.deopt_reason == "human_preemption"
        assert r_preempt.escalation_target == "vision_s2"
        assert r_preempt.human_preempted is True

        # 4. Success when post-check passes
        r_ok = execute_motor_node(
            node,
            post_check=lambda _n, _d: {"ok": True, "pixel_delta": 0.25, "vision_confidence": 0.95},
        )
        assert r_ok.ok is True
        assert r_ok.deoptimized is False
        assert r_ok.status == "ok"
        assert r_ok.escalation_target is None
        assert r_ok.driver_receipt is not None
