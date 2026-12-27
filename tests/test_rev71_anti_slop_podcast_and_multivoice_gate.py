"""Behavioral tests for anti-slop prose gating, multi-voice podcast verification, and pure-Python mastering."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import wave

import numpy as np
import pytest
import soundfile as sf

from fractalpus.cli import main as cli_main
from fractalpus.commands.podcast_cmd import COMMAND_SPEC as PODCAST_COMMAND_SPEC
from fractalpus.humanizer import bridge as humanizer_bridge
from fractalpus.humanizer.anti_slop_prose_gate import ProseSlopAuditor, audit_prose_slop
from fractalpus.podcast import pipeline as podcast_pipeline
from fractalpus.podcast.pipeline import (
    PEAK_CEILING,
    TARGET_RMS,
    _master_chapters_python,
    compile_cues,
    normalize_spoken_text,
    render_episode,
    verify_manifest,
)
from fractalpus.smartscripts.humanizer_portal_pack import run_podcast_longform_portal


@pytest.mark.parametrize(
    ("label", "line_a", "line_b"),
    [
        (
            "bold_colon_inside",
            "**Maya:** Latency jumped forty percent after the batcher stalled.",
            "**Leo:** We measured the queue depth right at the socket boundary.",
        ),
        (
            "bold_colon_outside",
            "**Maya**: Retries tripled before the timeout tripped.",
            "**Leo**: Dropping redundant serialization cut tail pause in half.",
        ),
        (
            "bare_colon",
            "Maya: Every checkpoint wrote duplicate metadata rows.",
            "Leo: Deduplicating on write fixed recovery time immediately.",
        ),
        (
            "bullet_dash",
            "- Maya: The cold path stayed fast during the whole soak test.",
            "- Leo: Warm buffers kept memory flat under sustained load.",
        ),
        (
            "bracketed",
            "[Maya]: Alert noise fell once we dropped speculative thresholds.",
            "[Leo]: On-call engineers can trace every alert to one metric now.",
        ),
    ],
)
def test_compile_cues_universal_speaker_formats_and_h1_skip(
    label: str,
    line_a: str,
    line_b: str,
) -> None:
    script = (
        f"# Episode 71: Universal Parser ({label})\n\n"
        "## Chapter 1: Real Dialogue\n\n"
        f"{line_a}\n"
        f"{line_b}\n"
        f"{line_a}\n"
        f"{line_b}\n"
    )
    cues = compile_cues(
        script,
        min_minutes=10,
        voices=("af_heart", "am_michael"),
        prefer_native=False,
    )
    assert cues["schema"] == "CueSheetV1"
    assert cues["chapter_count"] == 1
    assert cues["chapters"][0]["title"] == "Chapter 1: Real Dialogue"
    assert cues["speaker_voice_map"] == {"Maya": "af_heart", "Leo": "am_michael"}
    assert "Narrator" not in cues["speaker_voice_map"]
    assert cues["voice_counts"] == {"af_heart": 2, "am_michael": 2}
    assert cues["leaked_speaker_prefixes"] == 0

    for ch in cues["chapters"]:
        for seg in ch["segments"]:
            assert seg["speaker"] in {"Maya", "Leo"}
            assert seg["speaker"] != "Narrator"
            assert not seg["text"].startswith(("Maya:", "Leo:", "Narrator:"))
            assert "Episode 71" not in seg["text"]


def test_normalize_spoken_text_handles_versions_prs_subcent_and_artifacts() -> None:
    assert normalize_spoken_text("Shipped v4.0.0 yesterday.") == "Shipped version 4.0 yesterday."
    assert normalize_spoken_text("Preparing v5.0.0 now.") == "Preparing version 5 now."
    assert normalize_spoken_text("Upgraded to v1.16.0 safely.") == "Upgraded to version 1.16 safely."
    assert normalize_spoken_text("Merged PR #2845 cleanly.") == "Merged PR 2845 cleanly."
    assert normalize_spoken_text("Cost dropped to $0.00294 per call.") == "Cost dropped to 0.29 cents per call."

    dirty = "Read `config` at https://example.com/a/b commit a1b2c3d4e5 for v4.0.0 PR #2845 ($0.00294)."
    normalized = normalize_spoken_text(dirty)
    assert "https://" not in normalized
    assert "a1b2c3d4e5" not in normalized
    assert "`" not in normalized
    assert "version 4.0" in normalized
    assert "PR 2845" in normalized
    assert "0.29 cents" in normalized


def test_verify_manifest_enforces_multivoice_balance_and_zero_leaks() -> None:
    # Ep 02 regression: single voice despite expected_voices=2.
    one_voice = verify_manifest(
        {
            "actual_duration_seconds": 2900.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "voice_counts": {"af_heart": 392},
        },
        min_minutes=45,
        expected_voices=2,
        prefer_native=False,
    )
    assert one_voice["ok"] is False
    assert any("insufficient_distinct_voices" in r for r in one_voice["reasons"])

    # Severe voice imbalance (95/5).
    imbalanced = verify_manifest(
        {
            "actual_duration_seconds": 2900.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "voice_counts": {"af_heart": 95, "am_michael": 5},
        },
        min_minutes=45,
        expected_voices=2,
        prefer_native=False,
    )
    assert imbalanced["ok"] is False
    assert any("voice_imbalance" in r for r in imbalanced["reasons"])

    # Leaked speaker prefix detected via cue_sheet segment text.
    leaked_via_cue = verify_manifest(
        {
            "actual_duration_seconds": 2900.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "voice_counts": {"af_heart": 50, "am_michael": 50},
        },
        min_minutes=45,
        expected_voices=2,
        cue_sheet={
            "chapters": [
                {
                    "id": "ch_01",
                    "segments": [{"speaker": "Maya", "voice": "af_heart", "text": "Maya: hello world"}],
                }
            ]
        },
        prefer_native=False,
    )
    assert leaked_via_cue["ok"] is False
    assert leaked_via_cue["leaked_speaker_prefixes"] >= 1
    assert any("leaked_speaker_prefixes" in r for r in leaked_via_cue["reasons"])

    # Leaked speaker prefix detected via manifest count field.
    leaked_via_manifest = verify_manifest(
        {
            "actual_duration_seconds": 2900.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "leaked_speaker_prefixes": 3,
            "voice_counts": {"af_heart": 50, "am_michael": 50},
        },
        min_minutes=45,
        expected_voices=2,
        prefer_native=False,
    )
    assert leaked_via_manifest["ok"] is False
    assert any("leaked_speaker_prefixes" in r for r in leaked_via_manifest["reasons"])

    # Balanced 2-voice manifest meeting duration with zero leaks passes.
    passing = verify_manifest(
        {
            "actual_duration_seconds": 2900.0,
            "missing_segments": 0,
            "silent_chapters": 0,
            "leaked_speaker_prefixes": 0,
            "voice_counts": {"af_heart": 196, "am_michael": 196},
        },
        min_minutes=45,
        expected_voices=2,
        prefer_native=False,
    )
    assert passing["ok"] is True
    assert passing["distinct_active_voices"] == 2
    assert passing["leaked_speaker_prefixes"] == 0
    assert passing["reasons"] == []


def test_discover_native_binary_finds_home_bin_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "fake_home"
    ext = ".exe" if os.name == "nt" else ""
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setattr(humanizer_bridge.shutil, "which", lambda _name: None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    assert humanizer_bridge.discover_native_binary() is None

    local_bin = fake_home / ".local" / "bin" / f"fractalpus-native{ext}"
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.write_bytes(b"fake-bin")
    assert humanizer_bridge.discover_native_binary() == str(local_bin.resolve())

    local_bin.unlink()
    fp_bin = fake_home / ".fractalpus" / "bin" / f"fractalpus-native{ext}"
    fp_bin.parent.mkdir(parents=True, exist_ok=True)
    fp_bin.write_bytes(b"fake-bin")
    assert humanizer_bridge.discover_native_binary() == str(fp_bin.resolve())


def _write_test_chapter_wavs(out_dir: Path, sample_rate: int = 24000) -> tuple[Path, Path, int]:
    t = np.linspace(0.0, 1.0, sample_rate, endpoint=False, dtype=np.float32)
    ch1 = 0.01 * np.sin(2.0 * np.pi * 440.0 * t)
    ch2 = 0.02 * np.sin(2.0 * np.pi * 660.0 * t)
    # Inject a short loud burst so RMS normalization pushes the burst past PEAK_CEILING.
    burst_len = max(1, sample_rate // 100)
    ch2[sample_rate // 2 : sample_rate // 2 + burst_len] = 0.99 * np.sin(
        2.0 * np.pi * 880.0 * t[:burst_len]
    )

    ch1_path = out_dir / "ch_01.wav"
    ch2_path = out_dir / "ch_02.wav"
    sf.write(str(ch1_path), ch1, sample_rate, subtype="FLOAT")
    sf.write(str(ch2_path), ch2, sample_rate, subtype="FLOAT")
    return ch1_path, ch2_path, int(ch1.size + ch2.size)


def test_master_chapters_python_stitches_and_limits_without_ffmpeg(tmp_path: Path) -> None:
    sample_rate = 24000
    ch1_path, ch2_path, expected_frames = _write_test_chapter_wavs(tmp_path, sample_rate=sample_rate)
    out_wav = tmp_path / "mastered.wav"

    assert _master_chapters_python([ch1_path, ch2_path], out_wav) is True
    assert out_wav.is_file()

    with wave.open(str(out_wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == sample_rate
        assert wf.getnframes() == expected_frames
        raw = wf.readframes(wf.getnframes())

    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(np.square(pcm))))
    peak = float(np.max(np.abs(pcm)))
    quantization_margin = 1.0 / 32768.0

    assert 0.04 <= rms <= TARGET_RMS + 0.02
    assert peak <= PEAK_CEILING + quantization_margin


def test_render_episode_uses_python_mastering_when_ffmpeg_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_path = tmp_path / "ep.md"
    script_path.write_text(
        "## Chapter 1: Startup\n\n"
        "**Maya:** Cold start dropped to two hundred milliseconds.\n"
        "**Leo:** Warm pool reuse kept variance tiny.\n\n"
        "## Chapter 2: Shutdown\n\n"
        "**Maya:** Drain completes inside the deadline.\n"
        "**Leo:** In-flight writes flush cleanly before exit.\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "render_out"
    sample_rate = 24000
    ch1_path, ch2_path, expected_frames = _write_test_chapter_wavs(tmp_path, sample_rate=sample_rate)

    def _real_wav_batch_writer(
        cue_sheet_path: Path | str,
        batch_out_dir: Path | str,
        *,
        python_exe: str | None = None,
        speed: float = 1.0,
        workers: int = 1,
    ) -> dict[str, object]:
        cue = json.loads(Path(cue_sheet_path).read_text(encoding="utf-8"))
        assert len(cue["chapters"]) == 2
        assert workers == 3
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

    monkeypatch.setattr(podcast_pipeline.shutil, "which", lambda _name: None)
    monkeypatch.setattr(podcast_pipeline, "run_kokoro_batch", _real_wav_batch_writer)

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=0,
        voices=("af_heart", "am_michael"),
        workers=3,
    )
    assert receipt["ok"] is True
    assert receipt["podcast_mp3"] is None
    podcast_wav = Path(str(receipt["podcast_wav"]))
    assert podcast_wav.is_file()

    with wave.open(str(podcast_wav), "rb") as wf:
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == expected_frames
        raw = wf.readframes(wf.getnframes())

    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    assert float(np.max(np.abs(pcm))) <= PEAK_CEILING + (1.0 / 32768.0)


def test_prose_slop_auditor_flags_cliches_sycophancy_metaphors_and_leaks() -> None:
    auditor = ProseSlopAuditor(strict_zero=True)

    contrast_res = auditor.audit(
        "**Maya:** That's not an engine, that's a symphony.\n"
        "**Leo:** It isn't just a tool; it's a paradigm.\n"
        "**Maya:** This release is less about speed and more about trust.\n"
    )
    assert contrast_res["ok"] is False
    assert contrast_res["contrast_not_x_its_y_count"] >= 3

    sycophant_res = auditor.audit(
        "Maya: Right. And I love that we caught it early.\n"
        "Leo: Exactly!\n"
    )
    assert sycophant_res["ok"] is False
    assert sycophant_res["sycophant_opener_count"] == 2

    for term in ("kitchen", "pit crew", "seagull"):
        metaphor_script = (
            "## Chapter 1: First Pass\n\n"
            f"**Maya:** We treated the review like a {term} drill.\n\n"
            "## Chapter 2: Second Pass\n\n"
            f"**Leo:** Still thinking about that {term} comparison here.\n"
        )
        rep_res = auditor.audit(metaphor_script)
        assert rep_res["ok"] is False
        assert rep_res["metaphor_repetition_count"] >= 1

    leaks_script = (
        "**Maya:** See https://example.com/logs and `inline_flag` in fractalpus/podcast/pipeline.py.\n"
        "**Leo:** Compare commit a1b2c3d4e5 with "
        + "C:\\Us" + "ers\\alice\\notes.txt"
        + " and "
        + "/ho" + "me/bob/out.log.\n"
    )
    leak_res = audit_prose_slop(leaks_script, strict_zero=True)
    assert leak_res["ok"] is False
    assert leak_res["leaked_artifact_count"] >= 6

    clean_script = (
        "## Chapter 1: Tail Latency\n\n"
        "**Maya:** Peak pause time jumped from twelve milliseconds to ninety when disk flushing stalled.\n"
        "**Leo:** Batching writes every fifty milliseconds fixed throughput, though worst-case recovery needs a cap.\n"
        "**Maya:** Let's keep the deadline hard and drop speculative retries until we have real outage traces.\n"
    )
    clean_res = auditor.audit(clean_script)
    assert clean_res["ok"] is True
    assert clean_res["total_slop_findings"] == 0
    assert clean_res["findings"] == []


def test_longform_podcast_portal_deterministic_produces_clean_balanced_script(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "portal_out"
    repo_root = tmp_path / "empty_repo"
    repo_root.mkdir()

    receipt = run_podcast_longform_portal(
        topic="bounded concurrency and honest failure gates",
        out_dir=out_dir,
        source_text="Throughput reached 1420 requests per second with 12ms median latency.",
        repo_root=repo_root,
        min_minutes=6,
        chapters=3,
        wpm=148,
        hosts=("Maya", "Leo"),
        voices=("af_heart", "am_michael"),
        render=False,
        deterministic=True,
    )
    assert receipt["ok"] is True
    assert receipt["portal_id"] == "podcast-longform-portal"
    assert receipt["chapters"] >= 3

    script = Path(str(receipt["script_path"])).read_text(encoding="utf-8")
    slop = ProseSlopAuditor(strict_zero=True).audit(script)
    assert slop["ok"] is True
    assert slop["contrast_not_x_its_y_count"] == 0
    assert slop["sycophant_opener_count"] == 0

    cues = compile_cues(
        script,
        min_minutes=6,
        voices=("af_heart", "am_michael"),
        prefer_native=False,
    )
    assert cues["schema"] == "CueSheetV1"
    assert len(cues["chapters"]) >= 3
    assert cues["leaked_speaker_prefixes"] == 0

    vc = cues["voice_counts"]
    assert {"af_heart", "am_michael"}.issubset(set(vc))
    total = sum(vc.values())
    assert total > 0
    for count in vc.values():
        share = float(count) / float(total)
        assert 0.35 <= share <= 0.65


def test_cli_podcast_and_humanizer_audit_slop_contracts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Parser accepts --workers on podcast render.
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    PODCAST_COMMAND_SPEC.register_parser(sub)
    render_args = parser.parse_args(
        [
            "podcast",
            "render",
            "--script",
            str(tmp_path / "script.md"),
            "--out-dir",
            str(tmp_path / "out"),
            "--workers",
            "4",
        ]
    )
    assert render_args.workers == 4

    # 2. podcast produce --deterministic --no-render --json
    produce_out_dir = tmp_path / "cli_produce"
    rc_prod = cli_main(
        [
            "podcast",
            "produce",
            "--topic",
            "deterministic verification gates",
            "--out-dir",
            str(produce_out_dir),
            "--repo-root",
            str(tmp_path),
            "--min-minutes",
            "4",
            "--chapters",
            "2",
            "--deterministic",
            "--no-render",
            "--json",
        ]
    )
    assert rc_prod == 0
    prod_payload = json.loads(capsys.readouterr().out)
    assert prod_payload["ok"] is True
    assert prod_payload["portal_id"] == "podcast-longform-portal"

    # 3. podcast verify fails on 1-voice Ep 02 manifest, passes on balanced 2-voice manifest.
    ep02_manifest = tmp_path / "ep02_manifest.json"
    ep02_manifest.write_text(
        json.dumps(
            {
                "actual_duration_seconds": 2850.0,
                "missing_segments": 0,
                "silent_chapters": 0,
                "voice_counts": {"af_heart": 392},
            }
        ),
        encoding="utf-8",
    )
    rc_fail = cli_main(
        [
            "podcast",
            "verify",
            "--input",
            str(ep02_manifest),
            "--min-minutes",
            "45",
            "--expected-voices",
            "2",
            "--json",
        ]
    )
    assert rc_fail == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["ok"] is False

    good_manifest = tmp_path / "good_manifest.json"
    good_manifest.write_text(
        json.dumps(
            {
                "actual_duration_seconds": 2850.0,
                "missing_segments": 0,
                "silent_chapters": 0,
                "leaked_speaker_prefixes": 0,
                "voice_counts": {"af_heart": 196, "am_michael": 196},
            }
        ),
        encoding="utf-8",
    )
    rc_pass = cli_main(
        [
            "podcast",
            "verify",
            "--input",
            str(good_manifest),
            "--min-minutes",
            "45",
            "--expected-voices",
            "2",
            "--json",
        ]
    )
    assert rc_pass == 0
    pass_payload = json.loads(capsys.readouterr().out)
    assert pass_payload["ok"] is True

    # 4. humanizer audit-slop fails on slop text, passes on clean dialogue.
    rc_slop = cli_main(
        [
            "humanizer",
            "audit-slop",
            "--text",
            "Maya: Right. That's not a parser, that's a symphony.",
            "--strict-zero",
            "--json",
        ]
    )
    assert rc_slop == 1
    slop_payload = json.loads(capsys.readouterr().out)
    assert slop_payload["ok"] is False

    rc_clean = cli_main(
        [
            "humanizer",
            "audit-slop",
            "--text",
            "**Maya:** Flush latency stayed under twelve milliseconds during the whole soak run.",
            "--strict-zero",
            "--json",
        ]
    )
    assert rc_clean == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["ok"] is True
