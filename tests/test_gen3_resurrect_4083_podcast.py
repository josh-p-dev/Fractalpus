"""Behavioral proof suite for #4118 / #4083 studio podcast parity, leak blocker & EBU R128."""

from __future__ import annotations

from array import array
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any
import wave

import pytest

from fractalpus.podcast import (
    BACKEND_RANK_CPU,
    BACKEND_RANK_CUDA,
    BACKEND_RANK_MLX,
    BACKEND_RANK_MPS,
    BACKEND_RANK_ONNX,
    EBU_R128_LOUDNORM_FILTER,
    EBU_R128_TARGET_I_LUFS,
    EBU_R128_TARGET_LRA_LU,
    EBU_R128_TARGET_TP_DBTP,
    build_ebu_r128_ffmpeg_cmd,
    compile_cues,
    discover_accelerator_runtime,
    discover_kokoro_runtime,
    has_leaked_speaker_prefix,
    master_audio_ebu_r128,
    normalize_spoken_text,
    rank_backend_candidate,
    strip_speaker_prefixes,
    verify_manifest,
)
from fractalpus.podcast import accelerator_discovery as ad
from fractalpus.podcast import pipeline as podcast_pipeline


def _write_pcm16_wav(path: Path, *, duration_s: float = 1.0, sample_rate: int = 24000) -> None:
    nframes = max(1, int(round(duration_s * sample_rate)))
    two_pi = 2.0 * math.pi * 440.0 / float(sample_rate)
    pcm = array("h", (int(round(0.2 * 32767.0 * math.sin(two_pi * i))) for i in range(nframes)))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())


def _fake_fast(path: Path | str, **flags: bool) -> dict[str, Any]:
    return {
        "python": str(path),
        "kokoro": flags.get("kokoro", False),
        "soundfile": flags.get("soundfile", False),
        "torch": flags.get("torch", False),
        "mlx_audio": flags.get("mlx_audio", False),
        "kokoro_onnx": flags.get("kokoro_onnx", False),
        "cuda_available": None,
        "cuda_verified": False,
        "device_count": 0,
        "mps_available": None,
        "mlx_available": None,
        "gpu_name": None,
        "probe_mode": "find_spec",
    }


def _fake_deep(
    path: Path | str,
    *,
    kokoro: bool = False,
    soundfile: bool = False,
    torch: bool = False,
    mlx_audio: bool = False,
    kokoro_onnx: bool = False,
    cuda_available: bool = False,
    device_count: int = 0,
    mps_available: bool = False,
    mlx_available: bool = False,
    gpu_name: str | None = None,
    mps_gpu_name: str | None = None,
    mlx_gpu_name: str | None = None,
    probe_errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "python": str(path),
        "kokoro": kokoro,
        "soundfile": soundfile,
        "torch": torch,
        "mlx_audio": mlx_audio,
        "kokoro_onnx": kokoro_onnx,
        "cuda_available": cuda_available,
        "cuda_verified": torch,
        "device_count": device_count,
        "mps_available": mps_available,
        "mlx_available": mlx_available,
        "gpu_name": gpu_name,
        "mps_gpu_name": mps_gpu_name,
        "mlx_gpu_name": mlx_gpu_name,
        "probe_errors": probe_errors or {},
        "probe_mode": "deep_import",
    }


def test_accelerator_ranking_strict_parity() -> None:
    cuda_rank = rank_backend_candidate(
        _fake_deep(
            "py_cuda",
            kokoro=True,
            soundfile=True,
            torch=True,
            cuda_available=True,
            device_count=1,
            gpu_name="RTX 4070",
        ),
        deep_import=True,
    )
    mlx_rank = rank_backend_candidate(
        _fake_deep(
            "py_mlx",
            mlx_audio=True,
            mlx_available=True,
            mlx_gpu_name="Apple M3 Max",
        ),
        deep_import=True,
    )
    mps_rank = rank_backend_candidate(
        _fake_deep(
            "py_mps",
            kokoro=True,
            soundfile=True,
            torch=True,
            mps_available=True,
            mps_gpu_name="Apple Silicon (MPS)",
        ),
        deep_import=True,
    )
    onnx_rank = rank_backend_candidate(
        _fake_deep("py_onnx", kokoro_onnx=True),
        deep_import=True,
    )
    cpu_rank = rank_backend_candidate(
        _fake_deep("py_cpu", kokoro=True, soundfile=True, torch=True),
        deep_import=True,
    )

    assert cuda_rank is not None and cuda_rank[0] == BACKEND_RANK_CUDA == 5
    assert mlx_rank is not None and mlx_rank[0] == BACKEND_RANK_MLX == 4
    assert mps_rank is not None and mps_rank[0] == BACKEND_RANK_MPS == 3
    assert onnx_rank is not None and onnx_rank[0] == BACKEND_RANK_ONNX == 2
    assert cpu_rank is not None and cpu_rank[0] == BACKEND_RANK_CPU == 1
    assert cuda_rank[0] > mlx_rank[0] > mps_rank[0] > onnx_rank[0] > cpu_rank[0]

    # Zero CUDA device count must never rank as CUDA even if cuda_available=True.
    ghost_cuda = rank_backend_candidate(
        _fake_deep(
            "py_ghost",
            kokoro=True,
            soundfile=True,
            torch=True,
            cuda_available=True,
            device_count=0,
            gpu_name="Phantom GPU",
        ),
        deep_import=True,
    )
    assert ghost_cuda is not None
    assert ghost_cuda[0] == BACKEND_RANK_CPU
    assert ghost_cuda[2] == "cpu"


def test_discovery_broken_and_cpu_never_shadow_cuda_or_mlx(tmp_path: Path) -> None:
    broken_py = tmp_path / "broken_python"
    cpu_py = tmp_path / "cpu_python"
    onnx_py = tmp_path / "onnx_python"
    mps_py = tmp_path / "mps_python"
    mlx_py = tmp_path / "mlx_python"
    cuda_py = tmp_path / "cuda_python"

    def _probe_cuda_wins(cand: Path, *, timeout_s: float | None = None, deep_import: bool = False):
        _ = timeout_s
        if cand == broken_py:
            return _fake_fast(cand, kokoro=True, soundfile=True, torch=True) if not deep_import else None
        if cand == cpu_py:
            return (
                _fake_fast(cand, kokoro=True, soundfile=True, torch=True)
                if not deep_import
                else _fake_deep(cand, kokoro=True, soundfile=True, torch=True)
            )
        if cand == onnx_py:
            return (
                _fake_fast(cand, kokoro_onnx=True)
                if not deep_import
                else _fake_deep(cand, kokoro_onnx=True)
            )
        if cand == mps_py:
            return (
                _fake_fast(cand, kokoro=True, soundfile=True, torch=True)
                if not deep_import
                else _fake_deep(cand, kokoro=True, soundfile=True, torch=True, mps_available=True)
            )
        if cand == cuda_py:
            return (
                _fake_fast(cand, kokoro=True, soundfile=True, torch=True)
                if not deep_import
                else _fake_deep(
                    cand,
                    kokoro=True,
                    soundfile=True,
                    torch=True,
                    cuda_available=True,
                    device_count=1,
                    gpu_name="NVIDIA RTX 4070",
                )
            )
        return None

    res = discover_accelerator_runtime(
        candidates=[broken_py, cpu_py, onnx_py, mps_py, cuda_py],
        probe_fn=_probe_cuda_wins,
        platform="win32",
    )
    assert res["available"] is True
    assert res["python"] == str(cuda_py)
    assert res["selected_backend"] == "kokoro"
    assert res["backend"] == "kokoro"
    assert res["device"] == "cuda"
    assert res["accelerator"] == "cuda"
    assert res["cuda_available"] is True
    assert res["gpu_available"] is True
    assert res["device_count"] == 1
    assert res["deep_import_verified"] is True
    assert res["gpu_name"] == "NVIDIA RTX 4070"
    assert any(
        r["python"] == str(broken_py) and r["reason"] == "deep_import_probe_failed"
        for r in res["rejected_candidates"]
    )

    # Apple Silicon MLX wins over broken + CPU + MPS when no CUDA exists.
    def _probe_mlx_wins(cand: Path, *, timeout_s: float | None = None, deep_import: bool = False):
        _ = timeout_s
        if cand == broken_py:
            return None
        if cand == cpu_py:
            return (
                _fake_fast(cand, kokoro=True, soundfile=True, torch=True)
                if not deep_import
                else _fake_deep(cand, kokoro=True, soundfile=True, torch=True)
            )
        if cand == mps_py:
            return (
                _fake_fast(cand, kokoro=True, soundfile=True, torch=True)
                if not deep_import
                else _fake_deep(cand, kokoro=True, soundfile=True, torch=True, mps_available=True)
            )
        if cand == mlx_py:
            return (
                _fake_fast(cand, mlx_audio=True)
                if not deep_import
                else _fake_deep(
                    cand,
                    mlx_audio=True,
                    mlx_available=True,
                    mlx_gpu_name="Apple M3 Max",
                )
            )
        return None

    mlx_res = discover_accelerator_runtime(
        candidates=[broken_py, cpu_py, mps_py, mlx_py],
        probe_fn=_probe_mlx_wins,
        platform="darwin",
        env={
            "FRACTALPUS_KOKORO_MLX_MODEL": "mlx-community/Kokoro-82M-bf16",
            "FRACTALPUS_KOKORO_ONNX_MODEL": "/tmp/model.onnx",
            "FRACTALPUS_KOKORO_ONNX_VOICES": "/tmp/voices.bin",
        },
    )
    assert mlx_res["available"] is True
    assert mlx_res["python"] == str(mlx_py)
    assert mlx_res["selected_backend"] == "mlx_audio"
    assert mlx_res["accelerator"] == "mlx"
    assert mlx_res["mlx_available"] is True
    assert mlx_res["cuda_available"] is False
    assert mlx_res["gpu_available"] is True
    assert mlx_res["deep_import_verified"] is True
    assert mlx_res["mlx_model_env"] == "mlx-community/Kokoro-82M-bf16"
    assert mlx_res["mps_fallback_enabled"] is True


def test_discovery_never_reports_false_cuda_or_mlx_on_broken_probe(tmp_path: Path) -> None:
    # Real subprocess test of DEEP_PROBE_SCRIPT with synthetic broken torch.cuda + mlx without metal.
    fake_site = tmp_path / "fake_site"
    (fake_site / "torch").mkdir(parents=True)
    (fake_site / "torch" / "__init__.py").write_text(
        "class _Cuda:\n"
        "    @staticmethod\n"
        "    def is_available(): return True\n"
        "    @staticmethod\n"
        "    def device_count(): return 0\n"
        "    @staticmethod\n"
        "    def get_device_name(idx): raise RuntimeError('no device')\n"
        "class _Mps:\n"
        "    @staticmethod\n"
        "    def is_available(): return False\n"
        "class _Backends:\n"
        "    mps = _Mps()\n"
        "cuda = _Cuda()\n"
        "backends = _Backends()\n",
        encoding="utf-8",
    )
    (fake_site / "kokoro").mkdir()
    (fake_site / "kokoro" / "__init__.py").write_text("class KPipeline: pass\n", encoding="utf-8")
    (fake_site / "soundfile.py").write_text("# stub\n", encoding="utf-8")
    (fake_site / "mlx_audio").mkdir()
    (fake_site / "mlx_audio" / "__init__.py").write_text("", encoding="utf-8")
    (fake_site / "mlx_audio" / "tts.py").write_text("", encoding="utf-8")
    (fake_site / "mlx").mkdir()
    (fake_site / "mlx" / "__init__.py").write_text("", encoding="utf-8")
    (fake_site / "mlx" / "core.py").write_text("# no metal attr\n", encoding="utf-8")

    wrapper = (
        f"import sys; sys.path.insert(0, {str(fake_site)!r})\n"
        + ad.DEEP_PROBE_SCRIPT
    )
    proc = subprocess.run(
        [sys.executable, "-c", wrapper],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout.strip())
    assert parsed["cuda_verified"] is True
    assert parsed["cuda_available"] is False
    assert parsed["device_count"] == 0
    assert parsed["gpu_name"] is None
    assert parsed["mlx_available"] is False
    assert "cuda" in parsed["probe_errors"]
    assert "mlx" in parsed["probe_errors"]

    # Ensure zero hardcoded user-home paths in discovery and driver sources.
    for rel in ("fractalpus/podcast/accelerator_discovery.py", "fractalpus/podcast/kokoro_driver.py"):
        src = Path(rel).read_text(encoding="utf-8")
        assert "C:\\Users\\" not in src
        assert "/Users/" not in src
        assert "/home/" not in src


def test_discovery_builds_macos_espeak_and_mps_env(tmp_path: Path) -> None:
    fake_dylib = tmp_path / "libespeak-ng.dylib"
    fake_dylib.write_bytes(b"dylib")
    env = ad.build_subprocess_env(
        base_env={"PATH": "/usr/bin"},
        platform="darwin",
        home=tmp_path,
        extra_bin_dirs=[tmp_path / "brew_bin"],
        espeak_candidates=[fake_dylib],
    )
    assert env["PYTORCH_ENABLE_MPS_FALLBACK"] == "1"
    assert env["PHONEMIZER_ESPEAK_LIBRARY"] == str(fake_dylib)
    assert (tmp_path / "brew_bin").as_posix() in env["PATH"]


@pytest.mark.parametrize(
    ("raw_line", "expected_clean"),
    [
        ("Maya: Welcome back to the show.", "Welcome back to the show."),
        ("Leo: Latency stayed flat.", "Latency stayed flat."),
        ("Host 1: Let us inspect the traces.", "Let us inspect the traces."),
        ("**Maya:** Nested check works.", "Nested check works."),
        ("[Leo]: Bracketed tag blocked.", "Bracketed tag blocked."),
        ("SPEAKER_A: Upper tag blocked.", "Upper tag blocked."),
        ("**Maya:** Leo: Double prefix removed.", "Double prefix removed."),
    ],
)
def test_speaker_tag_leak_blocker_sanitizes_and_rejects(
    raw_line: str,
    expected_clean: str,
) -> None:
    assert has_leaked_speaker_prefix(raw_line) is True
    assert strip_speaker_prefixes(raw_line) == expected_clean
    assert normalize_spoken_text(raw_line) == expected_clean
    assert has_leaked_speaker_prefix(expected_clean) is False

    # verify_manifest must fail closed on every speaker-tag format inside cue_sheet segments.
    verdict = verify_manifest(
        {
            "actual_duration_seconds": 3000.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "voice_counts": {"af_heart": 10, "am_michael": 10},
        },
        min_minutes=45,
        expected_voices=2,
        cue_sheet={
            "chapters": [
                {
                    "id": "ch_01",
                    "segments": [{"speaker": "Maya", "voice": "af_heart", "text": raw_line}],
                }
            ]
        },
        prefer_native=False,
    )
    assert verdict["ok"] is False
    assert verdict["leaked_speaker_prefixes"] >= 1
    assert any("leaked_speaker_prefixes" in r for r in verdict["reasons"])

    # compile_cues must emit zero leaked speaker prefixes even with nested prefixes.
    cues = compile_cues(f"## Chapter 1: Test\n{raw_line}\n", prefer_native=False)
    assert cues["leaked_speaker_prefixes"] == 0
    for seg in cues["chapters"][0]["segments"]:
        assert not has_leaked_speaker_prefix(seg["text"])


def test_ebu_r128_cmd_builder_and_fail_closed_empty_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    concat_list = tmp_path / "concat.txt"
    out_wav = tmp_path / "podcast.wav"
    out_mp3 = tmp_path / "podcast.mp3"
    ch_wav = tmp_path / "ch_01.wav"
    _write_pcm16_wav(ch_wav, duration_s=1.0)
    concat_list.write_text(f"file '{ch_wav.as_posix()}'\n", encoding="utf-8")

    cmd = build_ebu_r128_ffmpeg_cmd("ffmpeg", concat_list, out_wav)
    assert "-af" in cmd
    assert cmd[cmd.index("-af") + 1] == EBU_R128_LOUDNORM_FILTER == "loudnorm=I=-16:TP=-1.5:LRA=11"

    # Case 1: ffmpeg exits 0 but writes an empty WAV -> must NOT report ebu_r128_applied=True.
    def _empty_ffmpeg(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        Path(argv[-1]).write_bytes(b"")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(podcast_pipeline.subprocess, "run", _empty_ffmpeg)
    strict_res = master_audio_ebu_r128(
        [ch_wav],
        concat_list,
        out_wav,
        out_mp3,
        output_format="wav",
        ffmpeg_bin="fake-ffmpeg",
        strict_ffmpeg=True,
    )
    assert strict_res["ok"] is False
    assert strict_res["ebu_r128_applied"] is False
    assert strict_res["loudnorm_filter"] == EBU_R128_LOUDNORM_FILTER
    assert strict_res["target_i_lufs"] == EBU_R128_TARGET_I_LUFS
    assert strict_res["target_tp_dbtp"] == EBU_R128_TARGET_TP_DBTP
    assert strict_res["target_lra_lu"] == EBU_R128_TARGET_LRA_LU
    assert "ffmpeg_mastering_empty_output" in strict_res["mastering_warnings"]

    # Case 2: ffmpeg succeeds and writes valid non-empty WAV -> ebu_r128_applied=True + duration.
    def _valid_ffmpeg(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert EBU_R128_LOUDNORM_FILTER in argv
        _write_pcm16_wav(Path(argv[-1]), duration_s=2.0)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(podcast_pipeline.subprocess, "run", _valid_ffmpeg)
    monkeypatch.setattr(podcast_pipeline.shutil, "which", lambda _name: None)
    ok_res = master_audio_ebu_r128(
        [ch_wav],
        concat_list,
        out_wav,
        out_mp3,
        output_format="wav",
        ffmpeg_bin="fake-ffmpeg",
        strict_ffmpeg=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["ebu_r128_applied"] is True
    assert ok_res["mastering_engine"] == "ffmpeg"
    assert ok_res["measured_duration_seconds"] == pytest.approx(2.0, abs=0.05)


def test_verify_manifest_enforces_non_empty_audio_artifact(tmp_path: Path) -> None:
    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(b"")
    missing_wav = tmp_path / "missing.wav"
    good_wav = tmp_path / "good.wav"
    _write_pcm16_wav(good_wav, duration_s=1.0)

    base = {
        "actual_duration_seconds": 2800.0,
        "missing_segments": 0,
        "silent_chapters": 0,
        "leaked_speaker_prefixes": 0,
        "voice_counts": {"af_heart": 50, "am_michael": 50},
    }
    assert "empty_audio_artifact" in verify_manifest(
        base, min_minutes=45, expected_voices=2, audio_path=empty_wav, prefer_native=False
    )["reasons"]
    assert "missing_audio_artifact" in verify_manifest(
        base, min_minutes=45, expected_voices=2, audio_path=missing_wav, prefer_native=False
    )["reasons"]
    ok_verdict = verify_manifest(
        base, min_minutes=45, expected_voices=2, audio_path=good_wav, prefer_native=False
    )
    assert ok_verdict["ok"] is True
    assert ok_verdict["reasons"] == []


def test_podcast_cmd_lazy_imports_and_cli_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Fresh subprocess proves importing podcast_cmd does not eagerly load heavy podcast modules.
    check_code = (
        "import sys; import fractalpus.commands.podcast_cmd; "
        "loaded = [m for m in ('fractalpus.podcast.pipeline', 'fractalpus.podcast.kokoro_driver', "
        "'fractalpus.podcast.cuda_turbo_engine') if m in sys.modules]; "
        "assert not loaded, f'eager imports found: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", check_code],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    from fractalpus.cli import main as cli_main

    monkeypatch.setattr(
        "fractalpus.podcast.kokoro_driver.discover_kokoro_runtime",
        lambda **_kw: {
            "available": True,
            "python": sys.executable,
            "selected_backend": "kokoro",
            "backend": "kokoro",
            "device": "cuda",
            "accelerator": "cuda",
            "cuda_available": True,
            "mlx_available": False,
            "mps_available": False,
            "deep_import_verified": True,
            "rejected_candidates": [],
            "espeak_ng_path": None,
            "ffmpeg_path": None,
        },
    )
    assert cli_main(["podcast", "probe-tts", "--json"]) == 0
    probe_out = json.loads(capsys.readouterr().out)
    assert probe_out["selected_backend"] == "kokoro"
    assert probe_out["deep_import_verified"] is True

    script_file = tmp_path / "ep.md"
    script_file.write_text("## Chapter 1: Intro\n**Maya:** Leo: Clean speech.\n", encoding="utf-8")
    assert cli_main(["podcast", "compile-cues", "--input", str(script_file), "--json"]) == 0
    cues_out = json.loads(capsys.readouterr().out)
    assert cues_out["leaked_speaker_prefixes"] == 0
    assert cues_out["chapters"][0]["segments"][0]["text"] == "Clean speech."

    good_wav = tmp_path / "master.wav"
    _write_pcm16_wav(good_wav, duration_s=1.0)
    manifest_file = tmp_path / "synth_manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "actual_duration_seconds": 2800.0,
                "missing_segments": 0,
                "silent_chapters": 0,
                "leaked_speaker_prefixes": 0,
                "voice_counts": {"af_heart": 10, "am_michael": 10},
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "podcast",
                "verify",
                "--input",
                str(manifest_file),
                "--min-minutes",
                "45",
                "--expected-voices",
                "2",
                "--audio",
                str(good_wav),
                "--json",
            ]
        )
        == 0
    )
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["ok"] is True

    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(b"")
    assert (
        cli_main(
            [
                "podcast",
                "verify",
                "--input",
                str(manifest_file),
                "--min-minutes",
                "45",
                "--expected-voices",
                "2",
                "--audio",
                str(empty_wav),
                "--json",
            ]
        )
        == 1
    )
    fail_out = json.loads(capsys.readouterr().out)
    assert fail_out["ok"] is False
    assert "empty_audio_artifact" in fail_out["reasons"]

    # Smoke-check discover_kokoro_runtime delegation keeps signature compatible.
    assert callable(discover_kokoro_runtime)
