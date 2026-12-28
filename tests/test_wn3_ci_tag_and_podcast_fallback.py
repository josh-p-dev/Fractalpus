"""Behavioral tests for CI release-tag trigger isolation and podcast ffmpeg->Python mastering fallback."""

from __future__ import annotations

from array import array
import fnmatch
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any
import wave

import pytest

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None

from fractalpus.podcast import pipeline as podcast_pipeline
from fractalpus.podcast.pipeline import PEAK_CEILING, TARGET_RMS, render_episode

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pcm16_wav(path: Path, samples: list[float], sample_rate: int) -> None:
    pcm = array("h", (max(-32768, min(32767, int(round(s * 32767.0)))) for s in samples))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())


def _read_pcm16_stats(path: Path) -> tuple[int, int, int, int, float, float]:
    with wave.open(str(path), "rb") as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    pcm = array("h")
    pcm.frombytes(raw)
    if sys.byteorder != "little":
        pcm.byteswap()
    floats = [s / 32768.0 for s in pcm]
    rms = math.sqrt(sum(x * x for x in floats) / float(len(floats))) if floats else 0.0
    peak = max((abs(x) for x in floats), default=0.0)
    return nchannels, sampwidth, framerate, nframes, rms, peak


def _make_podcast_fixtures(
    tmp_path: Path,
    sample_rate: int = 24000,
) -> tuple[Path, Path, Path, Path, int]:
    script_path = tmp_path / "episode.md"
    script_path.write_text(
        "## Chapter 1: Startup\n\n"
        "**Maya:** Cold start dropped to two hundred milliseconds.\n"
        "**Leo:** Warm pool reuse kept variance tiny.\n\n"
        "## Chapter 2: Recovery\n\n"
        "**Maya:** Broken native codecs fall back automatically.\n"
        "**Leo:** Pure Python loudness mastering produces a verified waveform.\n",
        encoding="utf-8",
    )
    two_pi_over_sr = (2.0 * math.pi) / float(sample_rate)
    ch1 = [0.015 * math.sin(two_pi_over_sr * 440.0 * i) for i in range(sample_rate)]
    ch2 = [0.025 * math.sin(two_pi_over_sr * 660.0 * i) for i in range(sample_rate)]
    burst_len = max(1, sample_rate // 100)
    burst_start = sample_rate // 2
    for j in range(burst_len):
        ch2[burst_start + j] = 0.99 * math.sin(two_pi_over_sr * 880.0 * j)

    ch1_path = tmp_path / "ch_01.wav"
    ch2_path = tmp_path / "ch_02.wav"
    _write_pcm16_wav(ch1_path, ch1, sample_rate)
    _write_pcm16_wav(ch2_path, ch2, sample_rate)
    return script_path, tmp_path / "render_out", ch1_path, ch2_path, len(ch1) + len(ch2)


def _build_batch_writer(
    ch1_path: Path,
    ch2_path: Path,
    sample_rate: int,
    expected_frames: int,
):
    def _writer(
        cue_sheet_path: Path | str,
        batch_out_dir: Path | str,
        *,
        python_exe: str | None = None,
        speed: float = 1.0,
        workers: int = 1,
    ) -> dict[str, Any]:
        cue = json.loads(Path(cue_sheet_path).read_text(encoding="utf-8"))
        assert len(cue["chapters"]) == 2
        return {
            "schema": "SynthManifestV1",
            "sample_rate": sample_rate,
            "total_samples": expected_frames,
            "actual_duration_seconds": round(float(expected_frames) / float(sample_rate), 3),
            "missing_segments": 0,
            "silent_chapters": 0,
            "leaked_speaker_prefixes": 0,
            "voice_counts": {"af_heart": 2, "am_michael": 2},
            "chapters": [
                {
                    "id": "ch_01",
                    "wav_path": str(ch1_path),
                    "is_silent": False,
                    "leaked_speaker_prefixes": 0,
                    "voice_counts": {"af_heart": 1, "am_michael": 1},
                },
                {
                    "id": "ch_02",
                    "wav_path": str(ch2_path),
                    "is_silent": False,
                    "leaked_speaker_prefixes": 0,
                    "voice_counts": {"af_heart": 1, "am_michael": 1},
                },
            ],
        }

    return _writer


def _unquote_yaml_scalar(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1]
    return stripped


def _parse_flow_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [_unquote_yaml_scalar(part) for part in inner.split(",") if part.strip()]


def _parse_on_block_stdlib(text: str) -> dict[str, Any]:
    """Pure-stdlib YAML parser for a GitHub Actions top-level ``on:`` trigger mapping."""
    lines = text.splitlines()
    on_start: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace() and stripped.startswith("on:"):
            on_start = idx + 1
            break
    assert on_start is not None, "Workflow file missing top-level 'on:' block"

    on_block: dict[str, Any] = {}
    trigger_indent: int | None = None
    current_trigger: str | None = None
    sub_indent: int | None = None
    current_subkey: str | None = None

    for line in lines[on_start:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            break
        if trigger_indent is None or indent <= trigger_indent:
            trigger_indent = indent
            key, _, rest = stripped.partition(":")
            current_trigger = _unquote_yaml_scalar(key)
            val = rest.strip()
            on_block[current_trigger] = _parse_flow_list(val) if val.startswith("[") else ({} if not val else _unquote_yaml_scalar(val))
            sub_indent = None
            current_subkey = None
            continue
        if current_trigger is None:
            continue
        if stripped.startswith("- "):
            item = _unquote_yaml_scalar(stripped[2:])
            target = on_block[current_trigger]
            if current_subkey is not None and isinstance(target, dict):
                target.setdefault(current_subkey, []).append(item)
            elif isinstance(target, list):
                target.append(item)
            else:
                on_block[current_trigger] = [item]
            continue
        if sub_indent is None or indent <= sub_indent:
            sub_indent = indent
            key, _, rest = stripped.partition(":")
            current_subkey = _unquote_yaml_scalar(key)
            val = rest.strip()
            if not isinstance(on_block[current_trigger], dict):
                on_block[current_trigger] = {}
            on_block[current_trigger][current_subkey] = (
                _parse_flow_list(val) if val.startswith("[") else ([] if not val else _unquote_yaml_scalar(val))
            )
    return on_block


def _load_workflow_on_block(workflow_path: Path) -> dict[str, Any]:
    text = workflow_path.read_text(encoding="utf-8")
    if yaml is not None:
        parsed = yaml.safe_load(text)
        assert isinstance(parsed, dict)
        on_block = parsed.get("on") if "on" in parsed else parsed.get(True)
        assert isinstance(on_block, dict)
        return on_block
    return _parse_on_block_stdlib(text)


def _load_push_filter(workflow_path: Path) -> dict[str, Any]:
    on_block = _load_workflow_on_block(workflow_path)
    push_cfg = on_block.get("push")
    assert isinstance(push_cfg, dict)
    return push_cfg


def _push_trigger_matches_tag(push_cfg: dict[str, Any], tag_name: str) -> bool:
    tags = push_cfg.get("tags")
    tags_ignore = push_cfg.get("tags-ignore")
    if tags is not None and tags_ignore is not None:
        raise ValueError("GitHub Actions rejects specifying both 'tags' and 'tags-ignore'")
    if tags is not None:
        return any(fnmatch.fnmatchcase(tag_name, str(pattern)) for pattern in tags)
    if tags_ignore is not None:
        return not any(fnmatch.fnmatchcase(tag_name, str(pattern)) for pattern in tags_ignore)
    # Without tag filters, defining only branch filters does not trigger on tags.
    return push_cfg.get("branches") is None and push_cfg.get("branches-ignore") is None


def _push_trigger_matches_branch(push_cfg: dict[str, Any], branch_name: str) -> bool:
    branches = push_cfg.get("branches")
    branches_ignore = push_cfg.get("branches-ignore")
    if branches is not None and branches_ignore is not None:
        raise ValueError("GitHub Actions rejects specifying both 'branches' and 'branches-ignore'")
    if branches is not None:
        return any(fnmatch.fnmatchcase(branch_name, str(pattern)) for pattern in branches)
    if branches_ignore is not None:
        return not any(fnmatch.fnmatchcase(branch_name, str(pattern)) for pattern in branches_ignore)
    return push_cfg.get("tags") is None and push_cfg.get("tags-ignore") is None


@pytest.mark.parametrize(
    ("exc_kind", "exc_factory"),
    [
        (
            "called_process_error_dll",
            lambda cmd: subprocess.CalledProcessError(
                returncode=3221225781,  # Windows 0xC0000135 STATUS_DLL_NOT_FOUND
                cmd=cmd,
                stderr="STATUS_DLL_NOT_FOUND",
            ),
        ),
        (
            "os_error",
            lambda _cmd: OSError("broken ffmpeg binary"),
        ),
    ],
)
def test_render_episode_falls_back_to_python_mastering_when_ffmpeg_crashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
    exc_factory: Any,
) -> None:
    sample_rate = 24000
    script_path, out_dir, ch1_path, ch2_path, expected_frames = _make_podcast_fixtures(
        tmp_path, sample_rate=sample_rate
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    # Pre-seed a stale mp3 to verify fallback removes it instead of measuring stale audio.
    stale_mp3 = out_dir / "podcast.mp3"
    stale_mp3.write_bytes(b"corrupt-stale-mp3")

    fake_ffmpeg = str(tmp_path / "broken-ffmpeg")
    real_subprocess_run = subprocess.run
    ffmpeg_attempts: list[list[str]] = []

    def _which(name: str) -> str | None:
        if name == "ffmpeg":
            return fake_ffmpeg
        if name == "ffprobe":
            return None
        return None

    def _subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == fake_ffmpeg:
            ffmpeg_attempts.append([str(part) for part in cmd])
            raise exc_factory(list(cmd))
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(podcast_pipeline.shutil, "which", _which)
    monkeypatch.setattr(podcast_pipeline.subprocess, "run", _subprocess_run)
    monkeypatch.setattr(
        podcast_pipeline,
        "run_kokoro_batch",
        _build_batch_writer(ch1_path, ch2_path, sample_rate, expected_frames),
    )

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=0,
        voices=("af_heart", "am_michael"),
        output_format="mp3",
        workers=2,
    )

    assert len(ffmpeg_attempts) == 1, f"Expected ffmpeg attempt before fallback ({exc_kind})"
    assert receipt["ok"] is True
    assert receipt["verification"]["ok"] is True
    assert receipt["verification"]["reasons"] == []
    assert receipt["mastering_engine"] == "python"
    assert receipt["mastering_fallback_used"] is True
    assert any(
        str(warning).startswith("ffmpeg_mastering_failed:")
        for warning in receipt["mastering_warnings"]
    )
    assert receipt["podcast_mp3"] is None
    assert not stale_mp3.exists()

    podcast_wav = Path(str(receipt["podcast_wav"]))
    assert podcast_wav.is_file()
    nchannels, sampwidth, framerate, nframes, rms, peak = _read_pcm16_stats(podcast_wav)
    assert nchannels == 1
    assert sampwidth == 2
    assert framerate == sample_rate
    assert nframes == expected_frames
    assert 0.04 <= rms <= TARGET_RMS + 0.02
    assert peak <= PEAK_CEILING + (1.0 / 32768.0)

    persisted = json.loads((out_dir / "podcast_receipt.json").read_text(encoding="utf-8"))
    assert persisted["ok"] is True
    assert persisted["mastering_fallback_used"] is True
    assert persisted["mastering_engine"] == "python"


def test_render_episode_falls_back_cleanly_when_ffmpeg_fails_on_mp3_encode_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_rate = 24000
    script_path, out_dir, ch1_path, ch2_path, expected_frames = _make_podcast_fixtures(
        tmp_path, sample_rate=sample_rate
    )
    fake_ffmpeg = str(tmp_path / "half-broken-ffmpeg")
    real_subprocess_run = subprocess.run
    call_count = 0

    def _which(name: str) -> str | None:
        return fake_ffmpeg if name == "ffmpeg" else None

    def _subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal call_count
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == fake_ffmpeg:
            call_count += 1
            if call_count == 1:
                Path(str(cmd[-1])).write_bytes(b"partial-wav")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            Path(str(cmd[-1])).write_bytes(b"")
            raise subprocess.CalledProcessError(returncode=1, cmd=list(cmd), stderr="libmp3lame missing")
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(podcast_pipeline.shutil, "which", _which)
    monkeypatch.setattr(podcast_pipeline.subprocess, "run", _subprocess_run)
    monkeypatch.setattr(
        podcast_pipeline,
        "run_kokoro_batch",
        _build_batch_writer(ch1_path, ch2_path, sample_rate, expected_frames),
    )

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=0,
        voices=("af_heart", "am_michael"),
        output_format="mp3",
    )

    assert call_count == 2
    assert receipt["ok"] is True
    assert receipt["mastering_engine"] == "python"
    assert receipt["mastering_fallback_used"] is True
    assert receipt["podcast_mp3"] is None
    assert not (out_dir / "podcast.mp3").exists()

    podcast_wav = Path(str(receipt["podcast_wav"]))
    _nch, sampwidth, _sr, nframes, _rms, _peak = _read_pcm16_stats(podcast_wav)
    assert sampwidth == 2
    assert nframes == expected_frames


def test_render_episode_fails_closed_when_both_ffmpeg_and_python_fallback_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_rate = 24000
    script_path, out_dir, ch1_path, ch2_path, expected_frames = _make_podcast_fixtures(
        tmp_path, sample_rate=sample_rate
    )
    missing_ch2 = tmp_path / "missing_ch_02.wav"
    fake_ffmpeg = str(tmp_path / "broken-ffmpeg")
    real_subprocess_run = subprocess.run

    def _which(name: str) -> str | None:
        return fake_ffmpeg if name == "ffmpeg" else None

    def _subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == fake_ffmpeg:
            raise subprocess.CalledProcessError(returncode=1, cmd=list(cmd), stderr="boom")
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(podcast_pipeline.shutil, "which", _which)
    monkeypatch.setattr(podcast_pipeline.subprocess, "run", _subprocess_run)
    monkeypatch.setattr(
        podcast_pipeline,
        "run_kokoro_batch",
        _build_batch_writer(ch1_path, missing_ch2, sample_rate, expected_frames),
    )

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=0,
        voices=("af_heart", "am_michael"),
    )

    assert receipt["ok"] is False
    assert receipt["mastering_engine"] == "none"
    assert receipt["mastering_fallback_used"] is False
    assert "missing_audio_artifact" in receipt["verification"]["reasons"]
    assert any(
        str(warning).startswith("ffmpeg_mastering_failed:")
        for warning in receipt["mastering_warnings"]
    )


def test_ci_workflow_excludes_release_tags_while_release_workflow_owns_them() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    release_path = REPO_ROOT / ".github" / "workflows" / "release.yml"

    ci_push = _load_push_filter(ci_path)
    release_push = _load_push_filter(release_path)

    # GitHub Actions forbids combining `tags` and `tags-ignore` on the same push trigger.
    assert ci_push.get("tags") is None
    assert ci_push.get("tags-ignore") is not None

    # Release tags must trigger release.yml exclusively, never ci.yml.
    for tag in ("v5.0.0", "v5.0.1", "v10.2.0-rc.1"):
        assert _push_trigger_matches_tag(ci_push, tag) is False
        assert _push_trigger_matches_tag(release_push, tag) is True

    # Main branch pushes and pull_request triggers remain intact on ci.yml.
    assert _push_trigger_matches_branch(ci_push, "main") is True
    ci_on = _load_workflow_on_block(ci_path)
    assert isinstance(ci_on, dict)
    assert any(trigger == "pull_request" for trigger in ci_on)
