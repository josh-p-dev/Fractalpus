"""Behavioral tests for the MG14 humanizer & podcast FOOM showcase."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.humanizer.investigative_engine import detect_secret_or_path_leaks
from fractalpus.podcast.pipeline import verify_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "render_foom_showcase.py"
COMMITTED_REPORT_PATH = REPO_ROOT / "docs" / "reports" / "FOOM_HUMANIZER_INVESTIGATION.md"
COMMITTED_CUESHEET_PATH = REPO_ROOT / "docs" / "reports" / "foom_podcast_cuesheet.json"

REQUIRED_REPORT_MARKERS = (
    "v3.9.2",
    "v4.0.0",
    "v4.1.0",
    "v5.0.0",
    "Caught Ourselves Lying & Fixed It",
    "## Kokoro-82M GPU Synthesis & Verification Receipt",
)
EXPECTED_VOICES = ("af_heart", "am_michael")
MAX_SEGMENT_CHARS = 420

_URL_RE = re.compile(r"https?://\S+")
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def _load_showcase_module() -> Any:
    assert SCRIPT_PATH.is_file(), f"Missing showcase script: {SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("render_foom_showcase", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["render_foom_showcase"] = module
    spec.loader.exec_module(module)
    return module


def _assert_valid_cuesheet(cuesheet: dict[str, Any]) -> None:
    assert cuesheet.get("schema") == "CueSheetV1"
    chapters = cuesheet.get("chapters")
    assert isinstance(chapters, list) and len(chapters) > 0

    observed_voices: set[str] = set()
    total_segments = 0
    for chapter in chapters:
        segments = chapter.get("segments")
        assert isinstance(segments, list) and len(segments) > 0
        for seg in segments:
            total_segments += 1
            text = seg.get("text", "")
            assert isinstance(text, str) and text.strip()
            assert len(text) <= MAX_SEGMENT_CHARS
            assert _URL_RE.search(text) is None, f"URL leaked into spoken text: {text!r}"
            assert _SHA_RE.search(text) is None, f"Commit SHA leaked into spoken text: {text!r}"
            assert detect_secret_or_path_leaks(text) == [], (
                f"Local path or secret leaked into spoken text: {text!r}"
            )
            observed_voices.add(seg.get("voice", ""))

    assert total_segments > 0
    assert set(EXPECTED_VOICES).issubset(observed_voices)

    speaker_voice_map = cuesheet.get("speaker_voice_map")
    assert isinstance(speaker_voice_map, dict) and len(speaker_voice_map) >= 2
    assert set(EXPECTED_VOICES).issubset(set(speaker_voice_map.values()))


def _assert_valid_report(report_text: str, *, require_receipt_keys: bool = False) -> None:
    for marker in REQUIRED_REPORT_MARKERS:
        assert marker in report_text, f"Missing required report marker: {marker!r}"
    if require_receipt_keys:
        assert "claims_preserved_ratio" in report_text
        assert "secret_leak_count" in report_text
    assert detect_secret_or_path_leaks(report_text) == []


def test_cli_deterministic_showcase_generates_verified_artifacts(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--out-dir",
            str(out_dir),
            "--deterministic",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed ({proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}"

    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["deterministic"] is True
    assert receipt["claims_preserved_ratio"] == 1.0
    assert receipt["secret_leak_count"] == 0
    assert receipt["cuesheet_schema"] == "CueSheetV1"
    assert receipt["chapter_count"] > 0
    assert receipt["segment_count"] > 0
    assert receipt["max_segment_chars"] <= MAX_SEGMENT_CHARS
    assert set(EXPECTED_VOICES).issubset(set(receipt["voices"]))
    assert receipt["audio_rendered"] is False
    assert isinstance(receipt["audio_hashes"], dict)
    assert isinstance(receipt["episode_plan"], dict)
    assert isinstance(receipt["tts_probe"], dict)

    report_path = out_dir / "FOOM_HUMANIZER_INVESTIGATION.md"
    cuesheet_path = out_dir / "foom_podcast_cuesheet.json"
    script_path = out_dir / "foom_dialogue_script.md"
    assert report_path.is_file()
    assert cuesheet_path.is_file()
    assert script_path.is_file()

    report_text = report_path.read_text(encoding="utf-8")
    _assert_valid_report(report_text, require_receipt_keys=True)

    cuesheet = json.loads(cuesheet_path.read_text(encoding="utf-8"))
    _assert_valid_cuesheet(cuesheet)

    script_text = script_path.read_text(encoding="utf-8")
    assert script_text.strip()
    assert detect_secret_or_path_leaks(script_text) == []


def test_audio_out_dir_guard_rejects_paths_inside_git_and_missing_dir(tmp_path: Path) -> None:
    mod = _load_showcase_module()

    inside_repo = REPO_ROOT / "docs" / "reports" / "bad_audio"
    outside_repo = tmp_path / "audio_outside_git"

    assert mod.is_path_inside_git_repo(inside_repo) is True
    assert mod.is_path_inside_git_repo(outside_repo) is False

    with pytest.raises(ValueError):
        mod.run_showcase(
            out_dir=tmp_path / "out_reject",
            repo_root=REPO_ROOT,
            audio_out_dir=inside_repo,
            render_audio=False,
            deterministic=True,
        )

    proc_inside = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--out-dir",
            str(tmp_path / "cli_reject_inside"),
            "--audio-out-dir",
            str(inside_repo),
            "--deterministic",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_inside.returncode == 2

    with pytest.raises(ValueError):
        mod.run_showcase(
            out_dir=tmp_path / "out_missing_audio_dir",
            repo_root=REPO_ROOT,
            audio_out_dir=None,
            render_audio=True,
            deterministic=True,
        )

    proc_missing_dir = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--out-dir",
            str(tmp_path / "cli_reject_missing"),
            "--render-audio",
            "--deterministic",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_missing_dir.returncode == 2


def test_sha256_and_synthesis_receipt_helpers(tmp_path: Path) -> None:
    mod = _load_showcase_module()

    audio_dir = tmp_path / "audio"
    nested = audio_dir / "chapters"
    nested.mkdir(parents=True)

    wav_file = nested / "ch_01.wav"
    mp3_file = audio_dir / "episode.mp3"
    manifest_file = audio_dir / "synth_manifest.json"
    ignored_file = audio_dir / "scratch_notes.txt"

    wav_bytes = b"RIFF-fake-wav-payload"
    mp3_bytes = b"ID3-fake-mp3-payload"
    manifest_bytes = b'{"ok": true, "actual_duration_seconds": 2705.0}'

    wav_file.write_bytes(wav_bytes)
    mp3_file.write_bytes(mp3_bytes)
    manifest_file.write_bytes(manifest_bytes)
    ignored_file.write_text("ignore this file", encoding="utf-8")

    expected_wav_sha = hashlib.sha256(wav_bytes).hexdigest()
    expected_mp3_sha = hashlib.sha256(mp3_bytes).hexdigest()
    expected_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    assert mod.compute_sha256(wav_file) == expected_wav_sha

    hashes = mod.hash_audio_artifacts(audio_dir)
    hash_keys = list(hashes)
    assert hash_keys == sorted(hash_keys)
    assert hashes == {
        "chapters/ch_01.wav": expected_wav_sha,
        "episode.mp3": expected_mp3_sha,
        "synth_manifest.json": expected_manifest_sha,
    }
    assert "scratch_notes.txt" not in hashes

    leaked_local_path = "C:\\" + "Users\\" + "dev_example\\local_voice_cache\\ch_01.wav"
    tts_probe = {
        "gpu_name": "NVIDIA RTX Test GPU",
        "cuda_available": True,
        "kokoro_available": True,
        "ffmpeg_path": None,
        "notes": f"loaded from {leaked_local_path}",
    }
    manifest = {
        "actual_duration_seconds": 2712.5,
        "missing_segments": 0,
        "silent_chapters": 0,
        "chapters": [
            {
                "id": "ch_01",
                "title": "Opening Act",
                "duration_seconds": 301.25,
                "rms": 0.142,
                "wav_path": leaked_local_path,
            }
        ],
    }
    verification = {
        "ok": True,
        "min_minutes": 45,
        "actual_duration_seconds": 2712.5,
        "reasons": [],
    }

    receipt_md = mod.format_synthesis_receipt_markdown(
        tts_probe,
        audio_rendered=True,
        audio_hashes=hashes,
        manifest=manifest,
        verification=verification,
    )
    assert "## Kokoro-82M GPU Synthesis & Verification Receipt" in receipt_md
    assert "NVIDIA RTX Test GPU" in receipt_md
    assert "ffmpeg" in receipt_md.lower()
    assert "ch_01" in receipt_md
    assert "301.25" in receipt_md
    assert "0.142" in receipt_md
    assert expected_wav_sha in receipt_md
    assert expected_mp3_sha in receipt_md
    assert expected_manifest_sha in receipt_md
    assert "dev_example" not in receipt_md
    assert detect_secret_or_path_leaks(receipt_md) == []


def test_scrub_public_text_strips_local_paths_and_api_keys() -> None:
    mod = _load_showcase_module()

    win_user_path = "C:\\" + "Users\\" + "alice_example\\Documents\\repo"
    unix_user_path = "/" + "home/" + "bob_example/work/project"
    drive_repo_path = "D:\\" + "ExampleWorkspace\\Fractalpus\\scripts"
    openrouter_token = "sk-" + "or-v1-" + "AbCdEf1234567890"
    github_token = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0"

    dirty = " | ".join(
        [
            f"win={win_user_path}",
            f"unix={unix_user_path}",
            f"drive={drive_repo_path}",
            f"or={openrouter_token}",
            f"gh={github_token}",
        ]
    )
    cleaned = mod.scrub_public_text(dirty)

    assert "alice_example" not in cleaned
    assert "bob_example" not in cleaned
    assert "ExampleWorkspace" not in cleaned
    assert openrouter_token not in cleaned
    assert github_token not in cleaned
    assert detect_secret_or_path_leaks(cleaned) == []


def test_verify_manifest_enforces_fail_closed_checks() -> None:
    valid = {
        "actual_duration_seconds": 2700.0,
        "missing_segments": 0,
        "silent_chapters": 0,
        "chapters": [{"id": "ch_01", "is_silent": False}],
    }
    res_valid = verify_manifest(valid, min_minutes=45, prefer_native=False)
    assert res_valid["ok"] is True
    assert res_valid["reasons"] == []

    short_manifest = {
        "actual_duration_seconds": 1200.0,
        "missing_segments": 0,
        "silent_chapters": 0,
        "chapters": [{"id": "ch_01", "is_silent": False}],
    }
    res_short = verify_manifest(short_manifest, min_minutes=45, prefer_native=False)
    assert res_short["ok"] is False
    assert any("duration_below_minimum" in r for r in res_short["reasons"])

    missing_manifest = {
        "actual_duration_seconds": 2800.0,
        "missing_segments": 3,
        "silent_chapters": 0,
        "chapters": [{"id": "ch_01", "is_silent": False}],
    }
    res_missing = verify_manifest(missing_manifest, min_minutes=45, prefer_native=False)
    assert res_missing["ok"] is False
    assert any("missing_segments" in r for r in res_missing["reasons"])

    silent_count_manifest = {
        "actual_duration_seconds": 2800.0,
        "missing_segments": 0,
        "silent_chapters": 1,
        "chapters": [{"id": "ch_01", "is_silent": False}],
    }
    res_silent_count = verify_manifest(silent_count_manifest, min_minutes=45, prefer_native=False)
    assert res_silent_count["ok"] is False
    assert any("silent_chapters" in r for r in res_silent_count["reasons"])

    silent_flag_manifest = {
        "actual_duration_seconds": 2800.0,
        "missing_segments": 0,
        "silent_chapters": 0,
        "chapters": [{"id": "ch_01", "is_silent": True}],
    }
    res_silent_flag = verify_manifest(silent_flag_manifest, min_minutes=45, prefer_native=False)
    assert res_silent_flag["ok"] is False
    assert any("silent_chapters" in r for r in res_silent_flag["reasons"])


def test_committed_showcase_artifacts_when_present() -> None:
    if not COMMITTED_REPORT_PATH.is_file():
        pytest.skip("docs/reports/FOOM_HUMANIZER_INVESTIGATION.md not yet present in this worktree")
    if not COMMITTED_CUESHEET_PATH.is_file():
        pytest.skip("docs/reports/foom_podcast_cuesheet.json not yet present in this worktree")

    report_text = COMMITTED_REPORT_PATH.read_text(encoding="utf-8")
    _assert_valid_report(report_text, require_receipt_keys=False)

    cuesheet = json.loads(COMMITTED_CUESHEET_PATH.read_text(encoding="utf-8"))
    _assert_valid_cuesheet(cuesheet)
