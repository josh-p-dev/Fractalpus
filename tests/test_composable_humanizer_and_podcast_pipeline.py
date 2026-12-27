"""Behavioral tests for composable humanizer, podcast pipeline, Kokoro driver, and ops pack."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

from fractalpus.commands.humanizer_cmd import COMMAND_SPEC as HUMANIZER_SPEC
from fractalpus.commands.podcast_cmd import COMMAND_SPEC as PODCAST_SPEC
from fractalpus.humanizer.bridge import (
    build_dialogue,
    get_metaphor_pack,
    score_text,
    translate_text,
)
from fractalpus.podcast.kokoro_driver import _candidate_interpreters, discover_kokoro_runtime
from fractalpus.podcast.pipeline import compile_cues, plan_episode, verify_manifest
from fractalpus.smartscripts.ops_pack import list_ops_pack_specs, run_ops_pack_skill


def test_humanizer_score_and_translate_reduce_jargon() -> None:
    dense = (
        "The orchestrator dispatches each subagent into a worktree with stigmergic "
        "backpressure and a fail-closed circuit breaker."
    )
    scored = score_text(dense, prefer_native=False)
    assert scored["jargon_score"] > 20.0
    assert "orchestrator" in scored["jargon_hits"]

    translated = translate_text(dense, metaphor="kitchen", style="warm_banter", prefer_native=False)
    assert translated["translated_jargon_score"] < translated["original_jargon_score"]
    assert "head chef" in translated["translated_text"].lower()
    assert len(translated["replacements_applied"]) >= 3


def test_humanizer_metaphor_packs_and_dialogue_pipe_to_podcast_cues() -> None:
    pack = get_metaphor_pack("pit_crew", prefer_native=False)
    assert pack["metaphor"] == "pit_crew"
    assert "worktree" in pack["glossary"]

    dialogue = build_dialogue(
        "The orchestrator runs a merge train. Each subagent works in a worktree.",
        hosts=("Maya", "Leo"),
        metaphor="organism",
        prefer_native=False,
    )
    assert dialogue["hosts"] == ["Maya", "Leo"]
    assert len(dialogue["turns"]) >= 2
    assert "**Maya:**" in dialogue["markdown"]

    cues = compile_cues(
        dialogue["markdown"],
        min_minutes=45,
        voices=("af_heart", "am_michael"),
        max_chunk_chars=420,
        prefer_native=False,
    )
    assert cues["schema"] == "CueSheetV1"
    assert cues["chapter_count"] == 1
    assert cues["segment_count"] >= 2
    assert cues["speaker_voice_map"]["Maya"] == "af_heart"
    assert cues["speaker_voice_map"]["Leo"] == "am_michael"


def test_podcast_compile_cues_sanitizes_and_respects_chunk_limit() -> None:
    long_sentence = " ".join(["Testing clear spoken prose for audio synthesis."] * 20)
    script = (
        "## Chapter 1: Clean Audio\n"
        f"**Maya:** Check https://example.com/pr/123 and commit deadbeef1234 with `code`! {long_sentence}\n"
    )
    cues = compile_cues(script, max_chunk_chars=200, prefer_native=False)
    segments = cues["chapters"][0]["segments"]
    assert len(segments) >= 2
    for seg in segments:
        assert len(seg["text"]) <= 200
        assert "https://" not in seg["text"]
        assert "deadbeef1234" not in seg["text"]
        assert "`" not in seg["text"]


def test_podcast_plan_and_verify_manifest_fail_closed() -> None:
    plan = plan_episode(min_minutes=45, wpm=148, chapters=9, buffer_minutes=5, prefer_native=False)
    assert plan["min_seconds"] == 2700.0
    assert plan["target_minutes"] == 50
    assert plan["target_total_words"] == 50 * 148

    too_short = verify_manifest(
        {"actual_duration_seconds": 1200.0, "missing_segments": 0, "silent_chapters": 0},
        min_minutes=45,
        prefer_native=False,
    )
    assert too_short["ok"] is False
    assert any("duration_below_minimum" in r for r in too_short["reasons"])

    silent_fail = verify_manifest(
        {
            "actual_duration_seconds": 2800.0,
            "missing_segments": 0,
            "chapters": [{"id": "ch_01", "is_silent": True}],
        },
        min_minutes=45,
        prefer_native=False,
    )
    assert silent_fail["ok"] is False
    assert any("silent_chapters" in r for r in silent_fail["reasons"])

    missing_fail = verify_manifest(
        {"actual_duration_seconds": 2800.0, "missing_segments": 2, "silent_chapters": 0},
        min_minutes=45,
        prefer_native=False,
    )
    assert missing_fail["ok"] is False
    assert any("missing_segments" in r for r in missing_fail["reasons"])

    passing = verify_manifest(
        {"actual_duration_seconds": 2750.0, "missing_segments": 0, "silent_chapters": 0},
        min_minutes=45,
        prefer_native=False,
    )
    assert passing["ok"] is True
    assert passing["reasons"] == []


def test_kokoro_driver_has_no_hardcoded_user_paths_and_discovers_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver_src = Path("fractalpus/podcast/kokoro_driver.py").read_text(encoding="utf-8")
    assert "C:\\Users\\" not in driver_src
    assert "/Users/" not in driver_src
    assert "/home/" not in driver_src

    monkeypatch.setenv("FRACTALPUS_KOKORO_PYTHON", sys.executable)
    candidates = _candidate_interpreters()
    assert Path(sys.executable) in candidates

    runtime = discover_kokoro_runtime(timeout_s=5.0)
    assert "available" in runtime
    assert "candidates_probed" in runtime


def test_ops_pack_includes_composable_humanizer_and_podcast_recipes() -> None:
    spec_ids = {spec["id"] for spec in list_ops_pack_specs()}
    assert "humanize-briefing" in spec_ids
    assert "podcast-compile" in spec_ids

    briefing = run_ops_pack_skill(
        "humanize-briefing",
        text="The orchestrator enforces fail-closed backpressure.",
        metaphor="kitchen",
        as_dialogue=True,
    )
    assert "markdown" in briefing
    cues = run_ops_pack_skill("podcast-compile", text=briefing["markdown"], min_minutes=10)
    assert cues["schema"] == "CueSheetV1"
    assert cues["segment_count"] >= 1


def test_cli_cells_register_and_handle_stdin(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    HUMANIZER_SPEC.register_parser(sub)
    PODCAST_SPEC.register_parser(sub)

    args = parser.parse_args(["humanizer", "translate", "--input", "-", "--metaphor", "kitchen", "--json"])
    with patch("sys.stdin", io.StringIO("The orchestrator uses a worktree.")):
        rc = args.func(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "head chef" in out["translated_text"].lower()

    plan_args = parser.parse_args(["podcast", "plan", "--min-minutes", "45", "--json"])
    assert plan_args.func(plan_args) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["min_minutes"] == 45


def test_live_cli_entrypoint_dispatches_humanizer_and_podcast(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import fractalpus.commands as commands_pkg
    from fractalpus.cli import main as cli_main

    specs = commands_pkg.discover_commands()
    assert "humanizer" in specs
    assert "podcast" in specs

    rc_hum = cli_main(
        ["humanizer", "score", "--text", "The orchestrator uses a worktree.", "--json"]
    )
    assert rc_hum == 0
    hum_out = json.loads(capsys.readouterr().out)
    assert "jargon_score" in hum_out

    rc_pod = cli_main(["podcast", "plan", "--min-minutes", "45", "--json"])
    assert rc_pod == 0
    pod_out = json.loads(capsys.readouterr().out)
    assert pod_out["min_minutes"] == 45


def test_humanizer_yin_yang_deterministic_flag_sets_engine() -> None:
    res = translate_text(
        "The orchestrator uses a worktree.",
        metaphor="kitchen",
        prefer_native=False,
        deterministic=True,
    )
    assert res["engine"] == "blood_s0_deterministic"


