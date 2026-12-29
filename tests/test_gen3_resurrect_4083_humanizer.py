"""Behavioral proof suite for Studio Humanizer (#4116 / Epic #4083).

Verifies:
1. Fail-closed rejection of silent canned `_CHAPTER_BLUEPRINTS` fallback on empty
   source_text and on live S2 generation failures.
2. Maya (a_1) -> Leo (a_2 = +-+-+, E+ A- C+ N- O+) dyadic critique, concrete
   receipt/metaphor grounding, and clean `**Speaker:** text` cue-sheet alignment.
3. Fail-closed anti-slop gate (`ProseSlopAuditor` + `humanizer audit-slop --strict-zero`)
   catching robotic filler/sycophancy, contrast crutches, spoken PR/CLI/path leaks,
   and secret/local-path leaks while passing clean narrative dialogue.
4. Full-document chunked S1 grounding catching a hallucinated timeline planted past
   char 4000+ (proving zero `[:3500]` truncation blinder).
5. `humanizer_cmd.py` lazy imports & CLI behavior.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.humanizer.anti_slop_prose_gate import (
    ProseSlopAuditor,
    resolve_jev_model_slug,
)
from fractalpus.humanizer.bridge import build_dialogue
from fractalpus.humanizer.dyadic_showrunner import (
    DEFAULT_A1_POLE_CODE,
    DEFAULT_A2_POLE_CODE,
    compile_host_personas,
    run_dyadic_showrunner_act,
)
from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast


def test_canned_chapter_blueprints_fail_closed_on_empty_source(tmp_path: Path) -> None:
    """Empty source_text must refuse silent canned _CHAPTER_BLUEPRINTS fallback."""
    with pytest.raises(ValueError, match="Empty source_text"):
        produce_longform_podcast(
            topic="Telemetry Architecture",
            out_dir=tmp_path / "empty_src",
            source_text="",
            repo_root=tmp_path,
            min_minutes=1,
            chapters=2,
            render=False,
            deterministic=True,
        )


def test_live_s2_failure_fails_closed_without_silent_canned_fallback(tmp_path: Path) -> None:
    """When live S2 (deterministic=False) fails, fail closed with explicit diagnostics."""
    source_doc = (
        "## Chapter 1: Latency Budget\n"
        "The telemetry pipeline reduced p99 latency from 420ms to 85ms across 12 workers.\n"
    )

    def _failing_s2_client(_payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("upstream_openrouter_503")

    receipt = produce_longform_podcast(
        topic="Telemetry Latency Budget",
        out_dir=tmp_path / "live_s2_fail",
        source_text=source_doc,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        render=False,
        deterministic=False,
        client_fn=_failing_s2_client,
    )
    assert receipt["ok"] is False
    assert "live_s2_generation_failed_closed" in str(receipt.get("error") or "")


def test_maya_leo_dyadic_critique_and_cue_sheet_alignment() -> None:
    """Maya (a_1) -> Leo (a_2 = E+ A- C+ N- O+) enforces alternating turns & a_2 closure."""
    personas = compile_host_personas("Maya", "Leo")
    assert personas["a1_pole_code"] == DEFAULT_A1_POLE_CODE
    assert personas["a2_pole_code"] == DEFAULT_A2_POLE_CODE
    assert "antagonistic" in personas["a2_prompt"].lower()
    assert "conscientious" in personas["a2_prompt"].lower()
    assert personas["final_responder"] == "a_2"

    source = "The queue cut p99 latency to 42ms with 99.9% delivery across 3 regions."
    turns = [
        {"speaker": "Maya", "text": "The queue cut p99 latency to 42ms with 99.9% delivery across 3 regions."},
    ]
    closed_turns, receipt = run_dyadic_showrunner_act(
        turns,
        source_text=source,
        host_a="Maya",
        host_b="Leo",
        closing_line="Leo here: 42ms and 99.9% delivery hold up only if we verify tail retries under load.",
    )
    assert len(closed_turns) == 2
    assert closed_turns[0]["speaker"] == "Maya"
    assert closed_turns[-1]["speaker"] == "Leo"
    assert receipt.final_responder == "a_2"
    assert receipt.turn_sequence == ["a_1", "a_2"]

    dialogue = build_dialogue(
        "The orchestrator routes worktrees through a fail-closed merge train.",
        hosts=("Maya", "Leo"),
        metaphor="kitchen",
        prefer_native=False,
        deterministic=True,
    )
    assert dialogue["final_responder"] == "a_2"
    assert dialogue["a2_pole_code"] == "+-+-+"
    md = dialogue["markdown"]
    assert "**Maya:**" in md
    assert "**Leo:**" in md


def test_anti_slop_auditor_and_cli_strict_zero_fail_closed(capsys: pytest.CaptureFixture[str]) -> None:
    """ProseSlopAuditor and audit-slop --strict-zero reject slop, leaks, and secrets."""
    from fractalpus.cli import main as cli_main

    auditor = ProseSlopAuditor(strict_zero=True)
    synthetic_secret = "".join(["sk", "-or-v1-", "synthetic", "token123456"])
    synthetic_win_path = "".join(["C:", "\\Users\\", "alice\\", "secret.txt"])
    sloppy_script = (
        "## Chapter 1: Audit\n"
        "**Maya:** Great question! That's not just a cache, it's a paradigm shift.\n"
        f"**Leo:** Check PR #4116 with --strict-zero and {synthetic_secret} at {synthetic_win_path}.\n"
    )
    res = auditor.audit(sloppy_script)
    assert res["ok"] is False
    kinds = {f["kind"] for f in res["findings"]}
    assert "sycophant_opener" in kinds
    assert "contrast_not_x_its_y" in kinds
    assert "tree_simulator_minutiae" in kinds
    assert "leaked_artifact" in kinds
    assert any("secret_token" in str(f.get("detail") or "") for f in res["findings"])

    rc_fail = cli_main(["humanizer", "audit-slop", "--strict-zero", "--text", sloppy_script, "--json"])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False

    clean_script = (
        "## Chapter 1: Queue Throughput\n"
        "**Maya:** Queue latency dropped from 420ms to 85ms once batch writes landed.\n"
        "**Leo:** That holds up on the median, though tail retries still spike when disk flush stalls.\n"
    )
    rc_ok = cli_main(["humanizer", "audit-slop", "--strict-zero", "--text", clean_script, "--json"])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True


def test_full_doc_chunked_s1_grounding_catches_late_hallucination_past_4000_chars(
    tmp_path: Path,
) -> None:
    """Chunked S1 grounding must inspect beyond char 4000+ (zero [:3500] truncation blinder)."""
    padding_sentence = "The telemetry queue processed 1200 events per second with zero dropped frames. "
    source_doc = "## Chapter 1: Telemetry\n" + (padding_sentence * 12)
    late_hallucination = "We spent six months out in crunch weeks rebuilding the SSD array."

    # Build a clean script > 4500 chars with a hallucinated timeline planted at the very end
    clean_turn_a = "**Maya:** " + (padding_sentence * 6)
    clean_turn_b = "**Leo:** " + (padding_sentence * 6)
    long_script_body = "\n\n".join([clean_turn_a, clean_turn_b] * 5)
    assert len(long_script_body) > 4200
    full_body = f"{long_script_body}\n\n**Leo:** {late_hallucination}"

    seen_chunks: list[str] = []

    def _mock_s2(_payload: dict[str, Any]) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant", "content": full_body}}]}

    def _mock_jev(chunk: str, _meta: dict[str, Any]) -> dict[str, Any]:
        seen_chunks.append(chunk)
        flagged = "six months out" in chunk.lower()
        return {"invents_unsupported_facts_or_timelines": 0.95 if flagged else 0.02}

    receipt = produce_longform_podcast(
        topic="Telemetry",
        out_dir=tmp_path / "chunked_s1",
        source_text=source_doc,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        render=False,
        deterministic=False,
        client_fn=_mock_s2,
        jev_fn=_mock_jev,
    )
    assert len(seen_chunks) >= 2
    assert any("six months out" in c for c in seen_chunks)
    assert receipt["ok"] is False
    assert "source_grounding_failed_closed" in str(receipt.get("error") or "")
    assert isinstance(resolve_jev_model_slug(), str) and resolve_jev_model_slug()


def test_humanizer_cmd_top_level_imports_are_lazy() -> None:
    """fractalpus/commands/humanizer_cmd.py must keep heavy humanizer/QA imports lazy."""
    cmd_path = Path(__file__).resolve().parents[1] / "fractalpus" / "commands" / "humanizer_cmd.py"
    tree = ast.parse(cmd_path.read_text(encoding="utf-8"))
    top_level_modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_modules.add(node.module)
    forbidden = {
        "fractalpus.humanizer.anti_slop_prose_gate",
        "fractalpus.humanizer.bridge",
        "fractalpus.quality.deliverable_qa_gate",
    }
    assert forbidden.isdisjoint(top_level_modules)
