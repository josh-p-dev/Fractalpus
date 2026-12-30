"""Behavioral tests for container_daw_audio_runner and gh-container-daw CLI.

Covers:
1. Hardware-only DAW action plan & continuous trajectory verification.
2. Canon Law 1 hard-ban rejection (InputPurityViolationError).
3. Real WAV export & evaluate_wav_file() spectral quality verification (rich vs silent vs clipped).
4. Hard Privacy Rail (validate_daw_output_dir) rejecting tracked/traversal paths and accepting
   git-ignored .ops/captures and outside-git tmp_path.
5. Sealed purity receipt passes audit_capture_bundle(..., strict=True) with non-zero pixel delta
   and honest verification_level == "unit_verified".
6. Headroom-governed concurrency scales dynamically with mem_available_bytes & cpu_count.
7. CLI main([...]) exit codes and COMMAND_SPEC.name == "gh-container-daw".
"""

from __future__ import annotations

import itertools
import json
import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.commands import gh_container_daw_cmd
from fractalpus.ghost_hands.audio_quality_gate import evaluate_wav_file
from fractalpus.ghost_hands.crucibles.container_daw_audio_runner import (
    DEFAULT_SAMPLE_RATE,
    InputPurityViolationError,
    PrivatePathViolationError,
    build_daw_action_plan,
    compute_daw_concurrency,
    run_container_daw_audio_harness,
    validate_daw_actions,
    validate_daw_output_dir,
)
from fractalpus.ghost_hands.purity_auditor import audit_capture_bundle

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pcm16_wav(path: Path, samples: list[float], sample_rate: int = DEFAULT_SAMPLE_RATE) -> Path:
    """Write a mono 16-bit PCM WAV file from normalized float samples in [-1, 1]."""
    clamped = [max(-1.0, min(1.0, s)) for s in samples]
    pcm = struct.pack(f"<{len(clamped)}h", *(round(s * 32767.0) for s in clamped))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return path


# ---------------------------------------------------------------------------
# 1. Hardware-only DAW action plan & continuous trajectory verification
# ---------------------------------------------------------------------------


def test_build_daw_action_plan_has_valid_hardware_trajectory() -> None:
    plan = build_daw_action_plan(duration_s=4.0, display=99)
    actions = plan["hardware_input_events"]
    assert len(actions) > 0

    validation = validate_daw_actions(actions)
    assert validation["ok"] is True

    traj = plan["cursor_trajectory"]
    assert len(traj) >= 2
    for prev, curr in itertools.pairwise(traj):
        dt = curr["t_ms"] - prev["t_ms"]
        assert dt > 0, f"Non-monotonic t_ms: {prev} -> {curr}"
        dist = math.hypot(curr["x"] - prev["x"], curr["y"] - prev["y"])
        assert dist <= 350.0, f"Step too large: {dist:.1f}px"
        velocity = dist / dt
        assert velocity <= 25.0, f"Velocity too high: {velocity:.2f}px/ms"


def test_build_daw_action_plan_rejects_invalid_display_and_duration() -> None:
    with pytest.raises(ValueError):
        build_daw_action_plan(display=1)
    with pytest.raises(ValueError):
        build_daw_action_plan(duration_s=0.0)
    with pytest.raises(ValueError):
        build_daw_action_plan(duration_s=-2.0)


# ---------------------------------------------------------------------------
# 2. Canon Law 1 hard-ban rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_token",
    [
        "fluidsynth",
        "reaper -renderproject",
        "pythonosc",
        "xmlrpc",
        "jsonrpc",
        "WM_SETTEXT",
        "bpy",
        "--background",
    ],
)
def test_validate_daw_actions_rejects_banned_shortcuts(forbidden_token: str) -> None:
    actions = [
        {
            "action": "key_press",
            "backend": "xdotool_xtest",
            "command": f"exec {forbidden_token} demo.proj",
            "t_ms": 100,
        }
    ]
    with pytest.raises(InputPurityViolationError):
        validate_daw_actions(actions)


@pytest.mark.parametrize("banned_backend", ["mock", "synthetic", "cdp", "osc", "rpc", "cli"])
def test_validate_daw_actions_rejects_banned_backends(banned_backend: str) -> None:
    actions = [
        {
            "action": "mouse_click",
            "backend": banned_backend,
            "x": 100,
            "y": 100,
            "t_ms": 100,
        }
    ]
    with pytest.raises(InputPurityViolationError):
        validate_daw_actions(actions)


def test_validate_daw_actions_rejects_teleport_step() -> None:
    actions = [
        {"action": "mouse_move", "backend": "x11_xtest", "x": 10, "y": 10, "t_ms": 0},
        {"action": "mouse_move", "backend": "x11_xtest", "x": 600, "y": 10, "t_ms": 100},
    ]
    with pytest.raises(InputPurityViolationError):
        validate_daw_actions(actions)


# ---------------------------------------------------------------------------
# 3. Real WAV export & evaluate_wav_file() spectral quality verification
# ---------------------------------------------------------------------------


def test_harness_exports_passing_musical_wav(tmp_path: Path) -> None:
    receipt = run_container_daw_audio_harness(output_dir=tmp_path, live=False, duration_s=2.0)
    assert receipt["passed"] is True

    audio_quality = receipt["audio_quality"]
    assert audio_quality["passed"] is True
    metrics = audio_quality["metrics"]
    assert metrics["rms_dbfs"] > -40.0
    assert metrics["spectral_flatness"] < 0.5
    assert metrics["clipped_sample_ratio"] == 0.0

    wav_path = tmp_path / "daw_score.wav"
    assert wav_path.is_file()
    re_eval = evaluate_wav_file(wav_path)
    assert re_eval.passed is True


def test_evaluate_wav_file_rejects_silent_and_clipped_wav(tmp_path: Path) -> None:
    n_samples = DEFAULT_SAMPLE_RATE  # 1 second

    silent_path = _write_pcm16_wav(tmp_path / "silent.wav", [0.0] * n_samples)
    silent_receipt = evaluate_wav_file(silent_path)
    assert silent_receipt.passed is False

    clipped_samples = [1.0 if (i // 40) % 2 == 0 else -1.0 for i in range(n_samples)]
    clipped_path = _write_pcm16_wav(tmp_path / "clipped.wav", clipped_samples)
    clipped_receipt = evaluate_wav_file(clipped_path)
    assert clipped_receipt.passed is False


# ---------------------------------------------------------------------------
# 4. Hard Privacy Rail (validate_daw_output_dir)
# ---------------------------------------------------------------------------


def test_validate_daw_output_dir_rejects_tracked_and_traversal_paths() -> None:
    tracked_path = _REPO_ROOT / "fractalpus" / "bad_out"
    with pytest.raises(PrivatePathViolationError):
        validate_daw_output_dir(tracked_path, repo_root=_REPO_ROOT)

    traversal_path = _REPO_ROOT / ".ops" / "captures" / ".." / ".." / "fractalpus" / "escape"
    with pytest.raises(PrivatePathViolationError):
        validate_daw_output_dir(traversal_path, repo_root=_REPO_ROOT)


def test_validate_daw_output_dir_accepts_ignored_and_outside_paths(tmp_path: Path) -> None:
    outside = validate_daw_output_dir(tmp_path / "daw_out", repo_root=_REPO_ROOT)
    assert outside.is_absolute()

    ignored = validate_daw_output_dir(
        _REPO_ROOT / ".ops" / "captures" / "container_daw_test_ok",
        repo_root=_REPO_ROOT,
    )
    assert ignored.is_absolute()


# ---------------------------------------------------------------------------
# 5. Sealed purity receipt & strict audit_capture_bundle verification
# ---------------------------------------------------------------------------


def test_sealed_receipt_passes_strict_capture_bundle_audit(tmp_path: Path) -> None:
    receipt = run_container_daw_audio_harness(output_dir=tmp_path, live=False, duration_s=1.5)
    assert receipt["verification_level"] == "unit_verified"
    assert receipt["pixel_delta"] > 0

    pre_png = tmp_path / "daw_pre.png"
    post_png = tmp_path / "daw_post.png"
    assert pre_png.is_file() and post_png.is_file()
    assert pre_png.read_bytes() != post_png.read_bytes()

    receipt_path = tmp_path / "daw_audio_purity_receipt.json"
    assert receipt_path.is_file()
    raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert raw["verification_level"] == "unit_verified"
    assert raw["shortcut_bypass_detected"] is False
    assert raw["chain_hash"]

    audit = audit_capture_bundle(receipt_path, strict=True)
    assert audit.ok is True


# ---------------------------------------------------------------------------
# 6. Headroom-governed concurrency scaling
# ---------------------------------------------------------------------------


def test_compute_daw_concurrency_scales_with_headroom() -> None:
    low = compute_daw_concurrency(mem_available_bytes=2 * 1024**3, cpu_count=2)
    high = compute_daw_concurrency(mem_available_bytes=32 * 1024**3, cpu_count=16)

    low_cap = int(low["recommended_seats"])
    high_cap = int(high["recommended_seats"])
    assert low_cap >= 1
    assert high_cap > low_cap


# ---------------------------------------------------------------------------
# 7. CLI main([...]) contract
# ---------------------------------------------------------------------------


def test_cli_command_spec_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert gh_container_daw_cmd.COMMAND_SPEC.name == "gh-container-daw"

    rc_plan = gh_container_daw_cmd.main(["--plan", "--json"])
    assert rc_plan == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["hardware_input_events"]

    out_dir = tmp_path / "cli_out"
    rc_run = gh_container_daw_cmd.main(["--run", "--output-dir", str(out_dir), "--duration-s", "1.0", "--json"])
    assert rc_run == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["passed"] is True

    rc_bad_display = gh_container_daw_cmd.main(["--display", "1"])
    assert rc_bad_display == 2

    tracked_bad = _REPO_ROOT / "fractalpus" / "bad_cli_out"
    rc_bad_dir = gh_container_daw_cmd.main(["--output-dir", str(tracked_bad)])
    assert rc_bad_dir == 2


def test_live_docker_daw_uses_python3_entrypoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from fractalpus.ghost_hands.crucibles import container_daw_audio_runner as runner

    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        captured.append(cmd)
        (tmp_path / "daw_score.wav").write_bytes(b"RIFF" + b"\x00" * 64)
        (tmp_path / "daw_pre.png").write_bytes(b"\x89PNGpre")
        (tmp_path / "daw_post.png").write_bytes(b"\x89PNGpost")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner.subprocess, "run", _fake_run)
    ok, msg = runner._run_live_docker_daw(
        out_dir=tmp_path,
        image="fractalpus/ghost-seat:latest",
        display=99,
        duration_s=6.0,
    )
    assert ok is True
    assert msg == "ok"
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[:5] == ["docker", "run", "--rm", "--entrypoint", "python3"]
    assert f"{tmp_path.resolve()}:/workspace/output" in cmd
    assert "DISPLAY=:99" in cmd
    assert "--display" in cmd and "99" in cmd
    assert "--duration-s" in cmd and "6.0" in cmd
    assert "--out" in cmd and "/workspace/output" in cmd
