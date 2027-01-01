"""Behavioral tests for the 6-stage podcast pipeline verifier (#7958)."""

from __future__ import annotations

import argparse
import json
import struct
import wave
from pathlib import Path

from fractalpus.commands.podcast_cmd import cmd_podcast, register_parser
from fractalpus.humanizer.podcast_pipeline_verifier import (
    SCHEMA_VERSION,
    verify_podcast_pipeline,
)

SOURCE_TEXT = (
    "Release v2.4 shipped AudioMixer with latency cut to 12ms and "
    "throughput raised to 250% across the streaming pipeline."
)

GROUNDED_SCRIPT = (
    "**Maya:** Let us walk through Release v2.4 and how AudioMixer changed runtime latency.\n"
    "**Leo:** AudioMixer dropped latency down to 12ms while lifting throughput to 250%.\n"
    "**Maya:** Listeners hear cleaner transitions without extra memory overhead.\n"
    "**Leo:** That gives creators reliable local synthesis with clear receipts.\n"
)


def _write_wav(path: Path, *, sample_rate: int = 8000, duration_s: float = 0.25) -> Path:
    n_frames = int(sample_rate * duration_s)
    samples = struct.pack("<" + "h" * n_frames, *([0] * n_frames))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples)
    return path


def _stage(result: dict, stage_id: str) -> dict:
    for item in result["stages"]:
        if item["stage_id"] == stage_id:
            return item
    raise AssertionError(f"stage {stage_id} not found")


def test_happy_path_passes_all_six_stages(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "episode.wav", duration_s=0.3)
    result = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
        reported_cost_usd=0.0,
    )
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["ok"] is True
    assert result["verdict"] == "PASS"
    assert result["failed_stages"] == []
    assert len(result["stages"]) == 6
    assert all(stage["ok"] and stage["status"] == "pass" for stage in result["stages"])
    assert result["provenance"]["tts_class"] == "local"
    assert result["provenance"]["cost_verified"] is True


def test_stage1_empty_source_and_ungrounded_script_fail(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "ep.wav")
    empty_res = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text="   ",
        audio_paths=[wav_path],
        tts_provider="kokoro",
    )
    assert empty_res["ok"] is False
    assert _stage(empty_res, "source_grounding")["ok"] is False

    ungrounded = (
        "**Maya:** Today we chat about cooking pasta and baking bread.\n"
        "**Leo:** Warm sourdough smells wonderful on Sunday mornings.\n"
        "**Maya:** Fresh basil makes the tomato sauce bright and lively.\n"
        "**Leo:** Let us keep the kitchen calm and tidy.\n"
    )
    ungrounded_res = verify_podcast_pipeline(
        script_text=ungrounded,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
    )
    assert ungrounded_res["ok"] is False
    assert _stage(ungrounded_res, "source_grounding")["ok"] is False


def test_stage2_dialogue_structure_failures(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "ep.wav")
    monologue = (
        "**Maya:** Release v2.4 shipped AudioMixer at 12ms and 250%.\n"
        "**Maya:** AudioMixer runs locally with clear timing.\n"
    )
    mono_res = verify_podcast_pipeline(
        script_text=monologue,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
    )
    assert _stage(mono_res, "dialogue_structure")["ok"] is False

    empty_turn = (
        "**Maya:**\n"
        "**Leo:** Release v2.4 shipped AudioMixer at 12ms and 250%.\n"
    )
    empty_res = verify_podcast_pipeline(
        script_text=empty_turn,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
    )
    assert _stage(empty_res, "dialogue_structure")["ok"] is False

    imbalanced = (
        "**Maya:** Release v2.4 shipped AudioMixer at 12ms.\n"
        "**Maya:** Throughput hit 250% on local hardware.\n"
        "**Maya:** AudioMixer avoids heavy buffer copies.\n"
        "**Maya:** Latency stays steady under load.\n"
        "**Maya:** Every frame completes cleanly.\n"
        "**Leo:** Nice summary.\n"
    )
    imb_res = verify_podcast_pipeline(
        script_text=imbalanced,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
        max_speaker_share=0.80,
    )
    assert _stage(imb_res, "dialogue_structure")["ok"] is False


def test_stage3_secret_and_slop_failures(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "ep.wav")
    fake_secret = "sk-" + "or-v1-" + ("a1b2c3d4e5f6" * 2)
    leaked_script = GROUNDED_SCRIPT + f"**Maya:** Do not share {fake_secret}.\n"
    res = verify_podcast_pipeline(
        script_text=leaked_script,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
    )
    assert res["ok"] is False
    assert _stage(res, "anti_slop_cleanliness")["ok"] is False


def test_stage4_audio_artifact_failures(tmp_path: Path) -> None:
    missing = tmp_path / "missing.wav"
    res_missing = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[missing],
        tts_provider="kokoro",
    )
    assert _stage(res_missing, "audio_artifact")["ok"] is False

    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    res_empty = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[empty],
        tts_provider="kokoro",
    )
    assert _stage(res_empty, "audio_artifact")["ok"] is False

    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"not-a-valid-wav-file")
    res_corrupt = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[corrupt],
        tts_provider="kokoro",
    )
    assert _stage(res_corrupt, "audio_artifact")["ok"] is False

    zero_frame = _write_wav(tmp_path / "zero.wav", duration_s=0.0)
    res_zero = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[zero_frame],
        tts_provider="kokoro",
    )
    assert _stage(res_zero, "audio_artifact")["ok"] is False


def test_stage5_tts_provenance_honesty(tmp_path: Path) -> None:
    wav_path = _write_wav(tmp_path / "ep.wav")

    # Cloud claiming $0 without receipt -> fail
    cloud_free_fail = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="elevenlabs",
        reported_cost_usd=0.0,
    )
    assert _stage(cloud_free_fail, "tts_provenance")["ok"] is False

    # Cloud claiming non-zero cost without receipt -> fail
    cloud_unverified = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="openai",
        reported_cost_usd=1.25,
    )
    assert _stage(cloud_unverified, "tts_provenance")["ok"] is False

    # Cloud with valid receipt -> pass
    cloud_verified = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="openai",
        reported_cost_usd=1.25,
        cost_receipt={"receipt_id": "rcpt_001", "amount_usd": 1.25},
    )
    assert _stage(cloud_verified, "tts_provenance")["ok"] is True

    # Local claiming non-zero cost -> fail
    local_nonzero = verify_podcast_pipeline(
        script_text=GROUNDED_SCRIPT,
        source_text=SOURCE_TEXT,
        audio_paths=[wav_path],
        tts_provider="kokoro",
        reported_cost_usd=0.50,
    )
    assert _stage(local_nonzero, "tts_provenance")["ok"] is False


def test_cli_verify_pipeline_pass_and_fail(tmp_path: Path, capsys) -> None:
    script_file = tmp_path / "script.md"
    source_file = tmp_path / "source.txt"
    wav_file = _write_wav(tmp_path / "episode.wav", duration_s=0.3)
    out_file = tmp_path / "receipt.json"
    script_file.write_text(GROUNDED_SCRIPT, encoding="utf-8")
    source_file.write_text(SOURCE_TEXT, encoding="utf-8")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    pass_args = parser.parse_args(
        [
            "podcast",
            "verify-pipeline",
            "--script",
            str(script_file),
            "--source",
            str(source_file),
            "--audio",
            str(wav_file),
            "--tts-provider",
            "kokoro",
            "--reported-cost-usd",
            "0.0",
            "--out",
            str(out_file),
            "--json",
        ]
    )
    rc_pass = cmd_podcast(pass_args)
    out_pass = json.loads(capsys.readouterr().out)
    assert rc_pass == 0
    assert out_pass["verdict"] == "PASS"
    assert out_pass["schema_version"] == SCHEMA_VERSION
    assert out_file.exists()
    assert json.loads(out_file.read_text(encoding="utf-8"))["verdict"] == "PASS"

    fail_args = parser.parse_args(
        [
            "podcast",
            "verify-pipeline",
            "--script",
            str(script_file),
            "--source",
            str(source_file),
            "--audio",
            str(tmp_path / "nope.wav"),
            "--tts-provider",
            "kokoro",
            "--json",
        ]
    )
    rc_fail = cmd_podcast(fail_args)
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert out_fail["verdict"] == "FAIL"
    assert "audio_artifact" in out_fail["failed_stages"]
