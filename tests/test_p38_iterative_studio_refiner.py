"""Tests for P38-1 iterative studio refiner, crash-safe persistence, and ClosedLoopAgent seam."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    ClosedLoopStepResult,
    InputActionSpec,
    ObservationFrame,
)
from fractalpus.ghost_hands.iterative_studio_refiner import (
    CanonLawViolationError,
    CreativeProjectCheckpoint,
    IterativeStudioRefiner,
    RefinementAction,
    RefinementPlan,
    RefinementThresholds,
    StudioProjectStore,
    validate_canon_law_1_action,
)
from fractalpus.ghost_hands.multimodal_critic import PrivatePathViolationError


def _write_png_rgb(
    path: Path,
    width: int,
    height: int,
    fill_rgb: tuple[int, int, int],
    *,
    patterned: bool = True,
) -> Path:
    """Write a minimal valid RGB PNG file using only the Python standard library."""
    r, g, b = fill_rgb
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            if patterned and ((x // 4 + y // 4) % 2 == 0):
                raw.extend((min(255, r + 40), max(0, g - 25), min(255, b + 55)))
            else:
                raw.extend((r, g, b))

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return path


def _write_wav_pcm(
    path: Path,
    *,
    amplitude: float = 0.6,
    freq_hz: float = 440.0,
    duration_s: float = 0.15,
    sample_rate: int = 16000,
) -> Path:
    """Write a real 16-bit mono PCM WAV file using the standard library."""
    path.parent.mkdir(parents=True, exist_ok=True)
    num_samples = int(duration_s * sample_rate)
    frames = bytearray()
    for i in range(num_samples):
        val = amplitude * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate))
        sample = max(-32768, min(32767, int(val * 32767)))
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _ok_step(spec: InputActionSpec) -> ClosedLoopStepResult:
    return ClosedLoopStepResult(
        success=True,
        paused=False,
        wall_triggered=None,
        dispatched=True,
        grounding_source="element_store",
        target={"action_type": spec.action_type},
        delta=None,
        cache_written=False,
        attempts=1,
        cost_usd=0.0,
        execution_kind="local_zero_cost",
        reason=f"executed:{spec.action_type}",
    )


def _ops_capture_dir(tmp_path: Path) -> tuple[Path, Path]:
    """Create a synthetic repo root with a gitignored .ops/captures directory."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    capture_dir = repo_root / ".ops" / "captures"
    capture_dir.mkdir(parents=True, exist_ok=True)
    return repo_root, capture_dir


def test_multi_iteration_convergence_with_real_png_and_wav(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    before_png = _write_png_rgb(cap_dir / "before.png", 32, 32, (20, 20, 20))
    after_frozen_png = _write_png_rgb(cap_dir / "after_frozen.png", 32, 32, (20, 20, 20))
    after_good_png = _write_png_rgb(cap_dir / "after_good.png", 32, 32, (200, 180, 140))
    silent_wav = _write_wav_pcm(cap_dir / "silent.wav", amplitude=0.0)
    good_wav = _write_wav_pcm(cap_dir / "good.wav", amplitude=0.75)

    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(
        project_id="studio-converge",
        apps=("blender", "daw", "chromium"),
        phase="refine",
        artifact_paths={
            "before_frame": str(before_png),
            "after_frame": str(after_frozen_png),
            "audio_wav": str(silent_wav),
        },
    )

    executed: list[str] = []

    def _step_executor(spec: InputActionSpec) -> ClosedLoopStepResult:
        executed.append(spec.action_type)
        # Simulate hardware action improving both the rendered frame and audio output.
        ckpt.artifact_paths["after_frame"] = str(after_good_png)
        ckpt.artifact_paths["audio_wav"] = str(good_wav)
        return _ok_step(spec)

    refiner = IterativeStudioRefiner(
        store,
        _step_executor,
        thresholds=RefinementThresholds(
            min_visual_score=0.75,
            min_audio_score=0.75,
            min_motion_delta_score=0.10,
            plateau_patience=2,
        ),
    )

    report = refiner.run(ckpt)
    assert report.status == "converged"
    assert report.iterations_completed == 2
    assert report.wall_triggered is None
    assert executed
    assert report.final_scores["visual_score"] >= 0.75
    assert report.final_scores["audio_score"] >= 0.75
    assert report.final_scores["motion_delta_score"] >= 0.10
    assert Path(report.checkpoint_path).exists()


def test_plateau_escalation_stops_honestly(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    before_png = _write_png_rgb(cap_dir / "before.png", 16, 16, (30, 30, 30))
    after_png = _write_png_rgb(cap_dir / "after.png", 16, 16, (30, 30, 30))
    wav_path = _write_wav_pcm(cap_dir / "flat.wav", amplitude=0.0)

    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(
        project_id="studio-plateau",
        artifact_paths={
            "before_frame": str(before_png),
            "after_frame": str(after_png),
            "audio_wav": str(wav_path),
        },
    )

    refiner = IterativeStudioRefiner(
        store,
        _ok_step,
        thresholds=RefinementThresholds(
            min_visual_score=0.80,
            min_audio_score=0.80,
            min_motion_delta_score=0.10,
            min_improvement_delta=0.02,
            plateau_patience=2,
        ),
    )

    report = refiner.run(ckpt)
    assert report.status == "plateau_escalated"
    assert report.iterations_completed == 3
    assert len(report.history) == 3
    assert report.history[-1].status == "plateau_escalated"


def test_checkpoint_save_resume_and_rollback(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    before_png = _write_png_rgb(cap_dir / "b.png", 16, 16, (10, 10, 10))
    after_png = _write_png_rgb(cap_dir / "a.png", 16, 16, (210, 210, 210))
    wav_path = _write_wav_pcm(cap_dir / "tone.wav", amplitude=0.8)

    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(
        project_id="studio-resume",
        artifact_paths={
            "before_frame": str(before_png),
            "after_frame": str(after_png),
            "audio_wav": str(wav_path),
        },
    )

    # First run limited to 1 iteration with failing scores to record a verified checkpoint.
    def _low_eval(iteration: int, _c: CreativeProjectCheckpoint) -> tuple[dict[str, float], tuple[str, ...]]:
        if iteration == 1:
            return (
                {"visual_score": 0.4, "audio_score": 0.4, "motion_delta_score": 0.05, "overall_score": 0.4},
                ("low_visual_score", "low_audio_score"),
            )
        return (
            {"visual_score": 0.9, "audio_score": 0.9, "motion_delta_score": 0.5, "overall_score": 0.9},
            (),
        )

    refiner_1 = IterativeStudioRefiner(
        store,
        _ok_step,
        thresholds=RefinementThresholds(max_iterations=1, plateau_patience=3),
    )
    first_report = refiner_1.run(ckpt, evaluator=_low_eval)
    assert first_report.status == "iteration_limit_reached"
    assert first_report.iterations_completed == 1

    # Resume from persisted checkpoint; iteration 1 must NOT be re-run.
    resumed_ckpt = store.resume_from_checkpoint("studio-resume")
    assert resumed_ckpt.iteration == 1
    assert resumed_ckpt.status == "resumed"
    rb_id = resumed_ckpt.rollback_snapshots[0].snapshot_id

    seen_iterations: list[int] = []

    def _resume_eval(iteration: int, c: CreativeProjectCheckpoint) -> tuple[dict[str, float], tuple[str, ...]]:
        seen_iterations.append(iteration)
        return _low_eval(iteration, c)

    refiner_2 = IterativeStudioRefiner(
        store,
        _ok_step,
        thresholds=RefinementThresholds(plateau_patience=3),
    )
    second_report = refiner_2.run(resumed_ckpt, evaluator=_resume_eval)
    assert second_report.status == "converged"
    assert seen_iterations == [2]

    # Rollback to the iteration-1 snapshot.
    rolled = store.rollback_to_snapshot("studio-resume", rb_id)
    assert rolled.status == "rolled_back"
    assert rolled.iteration == 1
    assert rolled.critic_scores["overall_score"] == 0.4


@pytest.mark.parametrize(
    "bad_action",
    [
        {"action_type": "type", "intent": "run python", "text": "import bpy; bpy.ops.render.render()"},
        {"action_type": "type", "intent": "headless", "text": "blender --background scene.blend"},
        {"action_type": "type", "intent": "synth", "text": "fluidsynth -ni soundfont.sf2"},
        {"action_type": "type", "intent": "render", "text": "reaper -renderproject mix.rpp"},
        {"action_type": "type", "intent": "win32", "text": "SendMessage WM_SETTEXT"},
        {"action_type": "type", "intent": "cdp", "text": "Runtime.evaluate('document.title')"},
        {"action_type": "click", "intent": "fake gui", "metadata": {"window_class": "TkTopLevel"}},
    ],
)
def test_canon_law_1_hard_ban_rejection(bad_action: dict[str, Any]) -> None:
    with pytest.raises(CanonLawViolationError):
        validate_canon_law_1_action(bad_action)


def test_refiner_rejects_canon_law_1_action_in_plan(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(project_id="studio-ban")

    bad_plan = RefinementPlan(
        iteration=1,
        defects=("low_visual_score",),
        actions=(
            RefinementAction(
                action_id="bad_bpy",
                app="blender",
                domain="lighting",
                intent="Use bpy shortcut",
                action_type="type",
                text="import bpy",
            ),
        ),
    )

    refiner = IterativeStudioRefiner(store, _ok_step)
    with pytest.raises(CanonLawViolationError):
        refiner.run(
            ckpt,
            evaluator=lambda _i, _c: (
                {"visual_score": 0.1, "audio_score": 0.1, "motion_delta_score": 0.0, "overall_score": 0.1},
                ("low_visual_score",),
            ),
            planner=lambda _i, _s, _d: bad_plan,
        )


def test_hard_privacy_rail_rejects_tracked_repo_capture_path(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    tracked_png = _write_png_rgb(repo_root / "assets" / "tracked.png", 8, 8, (100, 100, 100))

    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(
        project_id="studio-privacy",
        artifact_paths={"after_frame": str(tracked_png)},
    )

    with pytest.raises((PrivatePathViolationError, ValueError)):
        store.save_checkpoint(ckpt)

    refiner = IterativeStudioRefiner(store, _ok_step)
    with pytest.raises((PrivatePathViolationError, ValueError)):
        refiner.evaluate_artifacts({"after_frame": str(tracked_png)})


def test_hard_wall_pauses_and_persists_checkpoint(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(project_id="studio-wall")

    refiner = IterativeStudioRefiner(store, _ok_step)
    report = refiner.run(
        ckpt,
        evaluator=lambda _i, _c: (
            {"visual_score": 0.2, "audio_score": 0.2, "motion_delta_score": 0.0, "overall_score": 0.2},
            ("low_visual_score",),
        ),
        observation_provider=lambda _a: ObservationFrame(
            window_title="Cloudflare Verify You Are Human captcha turnstile",
        ),
    )
    assert report.status == "paused_hard_wall"
    assert report.wall_triggered == "captcha_or_turnstile"
    loaded = store.load_checkpoint("studio-wall")
    assert loaded.status == "paused_hard_wall"
    assert loaded.wall_triggered == "captcha_or_turnstile"


def test_occluded_or_expired_target_marked_stale_without_false_success(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(project_id="studio-occluded")

    def _occluded_step(_spec: InputActionSpec) -> ClosedLoopStepResult:
        return ClosedLoopStepResult(
            success=False,
            paused=False,
            wall_triggered=None,
            dispatched=False,
            grounding_source="none",
            target=None,
            delta=None,
            cache_written=False,
            attempts=1,
            cost_usd=0.0,
            execution_kind="local_zero_cost",
            reason="target_occluded_by_modal",
        )

    refiner = IterativeStudioRefiner(
        store,
        _occluded_step,
        thresholds=RefinementThresholds(max_iterations=1, plateau_patience=2),
    )
    report = refiner.run(
        ckpt,
        evaluator=lambda _i, _c: (
            {"visual_score": 0.2, "audio_score": 0.2, "motion_delta_score": 0.0, "overall_score": 0.2},
            ("low_visual_score",),
        ),
    )
    assert report.iterations_completed == 1
    assert report.history[0].stale_targets
    assert any(d.startswith("occluded_or_stale_target:") for d in report.history[0].defects)


def test_closed_loop_agent_live_run_iterative_studio_refinement_entrypoint(tmp_path: Path) -> None:
    repo_root, cap_dir = _ops_capture_dir(tmp_path)
    before_png = _write_png_rgb(cap_dir / "before.png", 24, 24, (15, 15, 15))
    after_png = _write_png_rgb(cap_dir / "after.png", 24, 24, (220, 200, 180))
    wav_path = _write_wav_pcm(cap_dir / "mix.wav", amplitude=0.75)

    store = StudioProjectStore(cap_dir / "store", privacy_rail_enforced=True, repo_root=repo_root)
    ckpt = CreativeProjectCheckpoint(
        project_id="agent-live-seam",
        artifact_paths={
            "before_frame": str(before_png),
            "after_frame": str(after_png),
            "audio_wav": str(wav_path),
        },
    )

    agent = ClosedLoopAgent(
        observer=lambda: ObservationFrame(window_title="Blender Studio"),
    )
    report = agent.run_iterative_studio_refinement(
        ckpt,
        store=store,
        thresholds=RefinementThresholds(
            min_visual_score=0.70,
            min_audio_score=0.70,
            min_motion_delta_score=0.10,
            plateau_patience=2,
        ),
    )
    assert report.project_id == "agent-live-seam"
    assert report.status == "converged"
    assert report.iterations_completed == 1
    assert Path(report.checkpoint_path).exists()
