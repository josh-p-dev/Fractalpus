"""Phase 30 Real-Studio Polish & PolyHaven CC0 Hardware-Click Download Tests.

Covers:
1. Phase 29 Real-Studio Polish Fixes:
   - ``docker/ghost_seats/audio.Dockerfile`` CMD uses ``exec lmms --allowroot``.
   - ``_query_container_wm_class`` and ``run_real_daw_docker_seat`` poll
     ``wmctrl -lx`` before ``xprop`` and launch ``lmms --allowroot`` for LMMS.
   - ``_read_mono_pcm_samples`` & ``verify_orchestral_wav_quality`` handle
     leading silence before multi-band audio and reject pure-silence WAVs.
2. Real Chromium PolyHaven/CC0 XTest Hardware-Click Download:
   - ``build_polyhaven_cc0_click_steps`` pure ``xdotool_xtest`` steps.
   - ``run_chromium_polyhaven_cc0_download`` plan mode (``live=False``).
   - Canon Law 1 rejections via ``enforce_canon_law_1``.
   - Hard Privacy Rail rejection of tracked repo paths outside ``.ops/captures``.
   - Live mode SHA-256 & ``PurityReceiptChain`` verification with mocked Docker.
"""

from __future__ import annotations

import hashlib
import math
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import real_blender_chromium_driver as rbc
from fractalpus.ghost_hands import real_daw_showcase_driver as rdaw
from fractalpus.ghost_hands.input_purity_gate import InputPurityViolation
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pcm16_mono_wav(
    path: Path,
    *,
    sample_rate: int = 44100,
    leading_silence_s: float = 0.0,
    tone_duration_s: float = 0.0,
    freqs_hz: tuple[float, ...] = (),
) -> Path:
    """Synthesize a 16-bit mono PCM WAV file."""
    silence_frames = int(sample_rate * leading_silence_s)
    tone_frames = int(sample_rate * tone_duration_s)

    samples: list[int] = [0] * silence_frames
    if tone_frames > 0 and freqs_hz:
        amp = 0.25 / len(freqs_hz)
        for i in range(tone_frames):
            t = i / sample_rate
            val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs_hz) * amp
            samples.append(max(-32767, min(32767, int(val * 32767.0))))
    elif tone_frames > 0:
        samples.extend([0] * tone_frames)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


# ---------------------------------------------------------------------------
# 1. Phase 29 Real-Studio Polish Fixes
# ---------------------------------------------------------------------------


def test_audio_dockerfile_cmd_uses_exec_lmms_allowroot() -> None:
    dockerfile = REPO_ROOT / "docker" / "ghost_seats" / "audio.Dockerfile"
    assert dockerfile.is_file(), f"Missing {dockerfile}"
    text = dockerfile.read_text(encoding="utf-8")
    cmd_lines = [line.strip() for line in text.splitlines() if line.strip().startswith("CMD ")]
    assert cmd_lines, "Expected CMD instruction in audio.Dockerfile"
    cmd_line = cmd_lines[-1]
    assert "exec lmms --allowroot" in cmd_line
    assert 'exec lmms"' not in cmd_line


def test_query_container_wm_class_polls_wmctrl_before_xprop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_argvs: list[list[str]] = []

    def _fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n',
            stderr="",
        )

    monkeypatch.setattr(rbc, "_run_subprocess_checked", _fake_run)
    raw = rbc._query_container_wm_class("docker", "test-browser-seat", 99)

    assert "chromium" in raw.lower()
    assert captured_argvs
    shell_script = captured_argvs[0][-1]
    wmctrl_idx = shell_script.find("wmctrl -lx")
    xprop_idx = shell_script.find("xprop")
    assert wmctrl_idx != -1, f"Expected 'wmctrl -lx' in probe script: {shell_script}"
    assert xprop_idx != -1, f"Expected 'xprop' in probe script: {shell_script}"
    assert wmctrl_idx < xprop_idx, "wmctrl -lx must be polled before xprop"


def test_run_real_daw_docker_seat_polls_wmctrl_and_launches_lmms_allowroot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_argvs: list[list[str]] = []
    out_dir = tmp_path / "daw_out"

    def _fake_subprocess_run(
        argv: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        if len(argv) >= 3 and argv[1] == "image" and argv[2] == "inspect":
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="[]", stderr="")
        # Simulate live PulseAudio WAV capture (fail-closed gate requires a real non-silent WAV).
        sample_rate = 44100
        duration_s = 1.5
        n_samples = int(sample_rate * duration_s)
        partials = ((110.0, 0.30), (440.0, 0.25), (660.0, 0.20), (3300.0, 0.12), (4400.0, 0.10))
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            env = 0.55 * (0.25 + 0.75 * abs(math.sin(math.pi * t / duration_s)))
            sample = sum(amp * math.sin(2.0 * math.pi * freq * t) for freq, amp in partials) * env
            frames.extend(struct.pack("<h", max(-32767, min(32767, int(sample * 32767.0)))))
        with wave.open(str(out_dir / "lmms_orchestral_live.wav"), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(frames))
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout='WM_CLASS(STRING) = "lmms", "LMMS"\n',
            stderr="",
        )

    monkeypatch.setattr(rdaw.shutil, "which", lambda _bin: "/usr/bin/docker")
    monkeypatch.setattr(rdaw.subprocess, "run", _fake_subprocess_run)

    result = rdaw.run_real_daw_docker_seat(
        output_dir=out_dir,
        daw="lmms",
        display=99,
        live=True,
    )

    assert result["ok"] is True
    assert result["verification_level"] == "live_verified"
    run_calls = [argv for argv in captured_argvs if len(argv) >= 2 and argv[1] == "run"]
    assert run_calls, "Expected a 'docker run' subprocess invocation"
    shell_script = run_calls[0][-1]
    assert "lmms --allowroot" in shell_script
    wmctrl_idx = shell_script.find("wmctrl -lx")
    xprop_idx = shell_script.find("xprop")
    assert wmctrl_idx != -1
    assert xprop_idx != -1
    assert wmctrl_idx < xprop_idx


def test_orchestral_wav_leading_silence_skips_to_multiband_audio(tmp_path: Path) -> None:
    wav_path = _write_pcm16_mono_wav(
        tmp_path / "leading_silence_orchestral.wav",
        sample_rate=44100,
        leading_silence_s=1.0,
        tone_duration_s=1.0,
        freqs_hz=(110.0, 440.0, 3000.0),
    )

    sample_rate, samples = rdaw._read_mono_pcm_samples(wav_path)
    assert sample_rate == 44100
    assert samples, "Expected non-empty samples after skipping 1.0s leading silence"

    result = rdaw.verify_orchestral_wav_quality(wav_path)
    bands = result["band_energy_ratios"]
    assert bands["low"] > 0.0
    assert bands["mid"] > 0.0
    assert bands["high"] > 0.0
    assert "zero_spectral_energy" not in result["failure_reasons"]


def test_orchestral_wav_pure_silence_fails_zero_spectral_energy(tmp_path: Path) -> None:
    wav_path = _write_pcm16_mono_wav(
        tmp_path / "pure_silence.wav",
        sample_rate=44100,
        leading_silence_s=2.0,
        tone_duration_s=0.0,
    )

    _, samples = rdaw._read_mono_pcm_samples(wav_path)
    assert samples == []

    result = rdaw.verify_orchestral_wav_quality(wav_path)
    bands = result["band_energy_ratios"]
    assert bands["low"] == 0.0
    assert bands["mid"] == 0.0
    assert bands["high"] == 0.0
    assert result["passed"] is False
    assert "zero_spectral_energy" in result["failure_reasons"]


# ---------------------------------------------------------------------------
# 2. Real Chromium PolyHaven/CC0 XTest Hardware-Click Download
# ---------------------------------------------------------------------------


def test_build_polyhaven_cc0_click_steps_pure_xtest() -> None:
    steps = rbc.build_polyhaven_cc0_click_steps()
    assert steps, "Expected non-empty PolyHaven CC0 click steps"
    for step in steps:
        assert step["backend"] == "xdotool_xtest"
    rbc.enforce_canon_law_1(steps)


def test_run_chromium_polyhaven_cc0_download_plan_mode(tmp_path: Path) -> None:
    receipt = rbc.run_chromium_polyhaven_cc0_download(
        output_dir=tmp_path / "cc0_plan",
        live=False,
    )

    assert receipt["verification_level"] == "unit_verified"
    assert receipt["chain_verified"] is True
    assert receipt["purity_chain_verified"] is True
    assert receipt["xdotool_commands"]
    for cmd in receipt["xdotool_commands"]:
        assert cmd[0] == "xdotool"
    chain_entries = receipt["purity_chain"].get("entries") or receipt["purity_chain"].get("steps")
    assert chain_entries


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "curl -fsSL https://polyhaven.com/a/rusty_metal_02",
        "python -c 'import urllib.request'",
        "Runtime.evaluate('document.querySelector(\"a\").click()')",
        "chromium --headless https://polyhaven.com/a/rusty_metal_02",
        "chromium --remote-debugging-port=9222 https://polyhaven.com/a/rusty_metal_02",
    ],
)
def test_enforce_canon_law_1_rejects_banned_shortcuts(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolation):
        rbc.enforce_canon_law_1([banned_cmd])


def test_run_chromium_polyhaven_cc0_download_rejects_tracked_repo_path() -> None:
    tracked_dir = REPO_ROOT / "tests" / "forbidden_capture_out"
    with pytest.raises(PrivatePathViolationError):
        rbc.run_chromium_polyhaven_cc0_download(
            output_dir=tracked_dir,
            live=False,
            repo_root=REPO_ROOT,
        )


def test_run_chromium_polyhaven_cc0_download_live_sha256_and_chain(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "cc0_live_out"
    texture_payload = b"POLYHAVEN_CC0_TEXTURE_PNG_BYTES_PHASE30_PROOF" * 32
    expected_sha256 = hashlib.sha256(texture_payload).hexdigest()

    def _fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        if len(argv) >= 2 and argv[1] == "exec":
            joined = " ".join(argv)
            if "WM_CLASS" in joined:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n',
                    stderr="",
                )
            if "Control_L+s" in argv:
                (out_dir / "rusty_metal_02_diff_1k.jpg").write_bytes(texture_payload)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(rbc.shutil, "which", lambda _bin: "/usr/bin/docker")
    monkeypatch.setattr(rbc, "_probe_gpu", lambda: (False, "cpu-only-test"))
    monkeypatch.setattr(rbc, "_run_subprocess_checked", _fake_run)
    monkeypatch.setattr(rbc.time, "sleep", lambda _s: None)

    receipt = rbc.run_chromium_polyhaven_cc0_download(
        output_dir=out_dir,
        live=True,
        download_wait_s=5.0,
    )

    assert receipt["verification_level"] == "live_verified"
    assert receipt["chain_verified"] is True
    assert receipt["purity_chain_verified"] is True
    downloaded = receipt["downloaded_files"]
    assert downloaded, "Expected downloaded CC0 texture file record"
    record = downloaded[0]
    assert record["name"] == "rusty_metal_02_diff_1k.jpg"
    assert record["size_bytes"] > 0
    assert record["size_bytes"] == len(texture_payload)
    assert record["sha256"] == expected_sha256
