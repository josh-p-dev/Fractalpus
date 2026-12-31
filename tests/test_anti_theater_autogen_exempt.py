"""Tests for FRACTALPUS:AUTOGEN block exemption in anti_theater_guard."""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import anti_theater_guard as atg

_MODEL = "gemini-" + "4-neon-high"
_JEV_URL = "https://api." + "typesafe.ai/v1"


def test_closed_autogen_block_exempts_inner_lines_only(tmp_path: Path) -> None:
    doc = tmp_path / "README.md"
    lines = [
        "# Header",
        "<!-- FRACTALPUS:AUTOGEN:START -->",
        f"Model: {_MODEL}",
        f"Endpoint: {_JEV_URL}",
        "<!-- FRACTALPUS:AUTOGEN:END -->",
        f"Outside: {_MODEL}",
    ]
    doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exempt = atg._autogen_block_line_numbers(tmp_path, "README.md")
    assert exempt == {2, 3, 4, 5}

    added = {idx: text for idx, text in enumerate(lines, start=1)}
    findings = atg._check_diff_ssot_shadows("README.md", added, exempt_lines=exempt)
    assert [f["line"] for f in findings] == [6]
    assert findings[0]["rule"] == "ssot_shadow_literal"


def test_named_autogen_block_case_and_whitespace_tolerant(tmp_path: Path) -> None:
    doc = tmp_path / "docs" / "snapshot.markdown"
    doc.parent.mkdir(parents=True)
    lines = [
        "Before",
        "<!--  fractalpus:autogen:snapshot:start  -->",
        f"Model: {_MODEL}",
        "<!--  fractalpus:autogen:snapshot:end  -->",
        "After",
    ]
    doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exempt = atg._autogen_block_line_numbers(tmp_path, "docs/snapshot.markdown")
    assert exempt == {2, 3, 4}

    added = {idx: text for idx, text in enumerate(lines, start=1)}
    findings = atg._check_diff_ssot_shadows(
        "docs/snapshot.markdown", added, exempt_lines=exempt
    )
    assert findings == []


def test_unclosed_autogen_block_fails_closed(tmp_path: Path) -> None:
    doc = tmp_path / "NOTES.md"
    lines = [
        "<!-- FRACTALPUS:AUTOGEN:START -->",
        f"Model: {_MODEL}",
        f"Endpoint: {_JEV_URL}",
    ]
    doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exempt = atg._autogen_block_line_numbers(tmp_path, "NOTES.md")
    assert exempt == set()

    added = {idx: text for idx, text in enumerate(lines, start=1)}
    findings = atg._check_diff_ssot_shadows("NOTES.md", added, exempt_lines=exempt)
    assert {f["line"] for f in findings} == {2, 3}


def test_non_doc_file_is_not_exempted(tmp_path: Path) -> None:
    py_file = tmp_path / "sample.py"
    lines = [
        "# <!-- FRACTALPUS:AUTOGEN:START -->",
        f'MODEL = "{_MODEL}"',
        "# <!-- FRACTALPUS:AUTOGEN:END -->",
    ]
    py_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    exempt = atg._autogen_block_line_numbers(tmp_path, "sample.py")
    assert exempt == set()

    added = {idx: text for idx, text in enumerate(lines, start=1)}
    findings = atg._check_diff_ssot_shadows("sample.py", added, exempt_lines=exempt)
    assert [f["line"] for f in findings] == [2]
