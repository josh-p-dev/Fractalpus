"""Unit tests for benchmarks/evidence_capsule.py."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.evidence_capsule import (
    EvidenceCapsule,
    build_capsule,
    format_capsule_markdown,
    format_capsules_markdown,
    main,
)


def test_deterministic_extraction() -> None:
    snippet = (
        "  Parallel scouts   reduce discovery latency.  "
        "However, very small repos gain little benefit.  "
    )
    first = build_capsule(snippet, source="docs/arch.md", citation="L10-L20")
    second = build_capsule(snippet, source="docs/arch.md", citation="L10-L20")
    assert first == second
    assert first["claim"] == "Parallel scouts reduce discovery latency."
    assert first["source"] == "docs/arch.md"
    assert first["citation"] == "L10-L20"
    assert first["counter_examples"] == [
        "However, very small repos gain little benefit."
    ]
    assert first["tags"] == []


def test_dataclass_to_dict() -> None:
    capsule = EvidenceCapsule(
        claim="Cache hits stay high.",
        source="metrics.json",
        citation="run-42",
        summary="Cache hits stay high across shifts.",
        counter_examples=["Cold start drops hit rate."],
        tags=["perf", "cache"],
    )
    assert capsule.to_dict() == {
        "claim": "Cache hits stay high.",
        "source": "metrics.json",
        "citation": "run-42",
        "summary": "Cache hits stay high across shifts.",
        "counter_examples": ["Cold start drops hit rate."],
        "tags": ["perf", "cache"],
    }


def test_source_and_citation_handling() -> None:
    no_citation = build_capsule("Simple fact.", source="README.md")
    assert no_citation["source"] == "README.md"
    assert no_citation["citation"] == ""

    with_citation = build_capsule("Simple fact.", source="README.md", citation="sec-2")
    assert with_citation["source"] == "README.md"
    assert with_citation["citation"] == "sec-2"


def test_counter_example_markers_and_deduplication() -> None:
    snippet = (
        "The parser handles standard JSON. "
        "However, comments are rejected. "
        "Caveat: trailing commas fail. "
        "All keys work except binary strings. "
        "Known limitation: depth is capped at 32. "
        "Warning: large inputs spike memory. "
        "Note: empty input returns None."
    )
    capsule = build_capsule(
        snippet,
        source="parser.py",
        counter_examples=[
            "However, comments are rejected.",
            "Manual caveat from review.",
        ],
    )
    assert capsule["claim"] == "The parser handles standard JSON."
    assert capsule["counter_examples"] == [
        "However, comments are rejected.",
        "Caveat: trailing commas fail.",
        "All keys work except binary strings.",
        "Known limitation: depth is capped at 32.",
        "Warning: large inputs spike memory.",
        "Note: empty input returns None.",
        "Manual caveat from review.",
    ]


def test_truncation_to_max_chars() -> None:
    long_text = (
        "Deterministic summarization keeps plan artifacts compact and readable "
        "even when raw scout excerpts span multiple long sentences with extra detail."
    )
    capsule = build_capsule(long_text, source="notes.md", max_chars=60)
    summary = str(capsule["summary"])
    assert len(summary) <= 60
    assert summary.endswith("...")


def test_format_capsule_markdown_and_collection() -> None:
    capsule = build_capsule(
        "Use stdlib only. However, avoid dynamic eval.",
        source="policy.md",
        citation="L1-L5",
        tags=["security", "stdlib"],
    )
    md = format_capsule_markdown(capsule)
    assert "**Claim:** Use stdlib only." in md
    assert "**Source:** policy.md (L1-L5)" in md
    assert "**Counter-examples / Caveats:**" in md
    assert "- However, avoid dynamic eval." in md
    assert "`security`" in md and "`stdlib`" in md

    section = format_capsules_markdown([capsule])
    assert section.startswith("## Evidence Capsules")
    assert "### 1." in section

    empty_section = format_capsules_markdown([])
    assert "No evidence capsules" in empty_section


def test_cli_with_file_and_formats(tmp_path: Path, capsys) -> None:
    input_file = tmp_path / "snippet.txt"
    input_file.write_text(
        "Evidence stays grounded. Caveat: stale caches mislead.",
        encoding="utf-8",
    )

    rc_json = main(
        [
            "--input",
            str(input_file),
            "--source",
            "scout.md",
            "--citation",
            "L12",
            "--format",
            "json",
        ]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "scout.md"
    assert payload["citation"] == "L12"
    assert payload["counter_examples"] == ["Caveat: stale caches mislead."]

    rc_md = main(
        [
            "--input",
            str(input_file),
            "--source",
            "scout.md",
            "--format",
            "markdown",
        ]
    )
    assert rc_md == 0
    out_md = capsys.readouterr().out
    assert "**Claim:** Evidence stays grounded." in out_md
    assert "**Source:** scout.md" in out_md


def test_cli_stdin(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("Stdin works cleanly. Note: line breaks normalize."),
    )
    rc = main(["--source", "stdin", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "stdin"
    assert payload["claim"] == "Stdin works cleanly."
    assert payload["counter_examples"] == ["Note: line breaks normalize."]
