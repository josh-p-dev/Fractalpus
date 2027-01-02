"""Behavioral and hygiene tests for ONB-2 (#9841): llms.txt & AGENT-ONBOARDING-INTERVIEW.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.docs_sync.skill_manifest_renderer import (
    SKILL_MANIFEST_END,
    SKILL_MANIFEST_START,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LLMS_TXT = REPO_ROOT / "llms.txt"
ONBOARDING_DOC = REPO_ROOT / "docs" / "guide" / "AGENT-ONBOARDING-INTERVIEW.md"

EXPECTED_HARNESSES = (
    "Antigravity",
    "Claude Code",
    "Codex",
    "Cursor",
    "Windsurf",
    "Gemini CLI",
)

ALWAYS_FORBIDDEN_STALE_PATTERNS = (
    ("Carbon High", re.compile(r"Carbon High", re.IGNORECASE)),
    ("sniper_max_files: 20", re.compile(r"sniper_max_files\s*:\s*20", re.IGNORECASE)),
    ("23-Tool MCP", re.compile(r"23-Tool MCP", re.IGNORECASE)),
    ("pip install fractalpus", re.compile(r"pip\s+install\s+fractalpus\b", re.IGNORECASE)),
)

RAW_SLASH_COMMAND_RE = re.compile(r"slashCommand;")


def _strip_skill_manifest_autogen_block(text: str) -> str:
    """Remove only the auto-generated SKILL_MANIFEST block managed by skill_manifest_renderer.py."""
    start = text.find(SKILL_MANIFEST_START)
    end = text.find(SKILL_MANIFEST_END)
    if start == -1 or end == -1 or end < start:
        return text
    return text[:start] + text[end + len(SKILL_MANIFEST_END) :]


def test_llms_txt_opens_with_agent_onboarding_entry_point() -> None:
    text = LLMS_TXT.read_text(encoding="utf-8")
    opening = text[:2800]

    assert "Agent Onboarding Entry Point" in opening
    assert "docs/guide/AGENT-ONBOARDING-INTERVIEW.md" in opening
    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in opening
    assert re.search(r"NEVER\s+`?git clone`?", opening, re.IGNORECASE)
    assert "command -v fractalpus" in opening
    assert "Get-Command fractalpus" in opening
    assert "python -m fractalpus --version" in opening
    assert "Antigravity" in opening
    assert "Codex" in opening
    assert "Claude Code" in opening

    # Strict order: Phase 0 (Read-Only) -> Phase 1 (Explain + Interview + Consent) -> Phase 2 (Install).
    p0 = opening.find("**Phase 0")
    p1 = opening.find("**Phase 1")
    p2 = opening.find("**Phase 2")
    assert -1 not in (p0, p1, p2) and p0 < p1 < p2
    assert "explicit user consent" in opening[p1:p2].lower()

    # Install-state check must appear strictly before the first runnable fractalpus subcommand.
    check_idx = opening.find("command -v fractalpus")
    first_subcmd = re.search(r"^fractalpus\s+(?:install|init|doctor|start)\b", text, re.MULTILINE)
    assert first_subcmd is not None
    assert check_idx != -1 and check_idx < first_subcmd.start()


def test_onboarding_doc_checks_install_state_before_any_fractalpus_subcommand() -> None:
    text = ONBOARDING_DOC.read_text(encoding="utf-8")

    # Strict order: Phase 0 (Read-Only) -> Phase 1 (Explain + Interview + Consent) -> Phase 2 (Install).
    phase0 = text.find("## Phase 0")
    phase1 = text.find("## Phase 1")
    phase2 = text.find("## Phase 2")
    assert -1 not in (phase0, phase1, phase2) and phase0 < phase1 < phase2

    phase0_body = text[phase0:phase1]
    assert "read-only" in phase0_body.lower()
    assert "command -v fractalpus" in phase0_body
    assert "Get-Command fractalpus" in phase0_body
    assert "python -m fractalpus --version" in phase0_body

    phase1_body = text[phase1:phase2].lower()
    assert "antigravity" in phase1_body
    assert "codex" in phase1_body
    assert "claude code" in phase1_body
    assert "interactive interview" in phase1_body
    assert "explicit consent" in phase1_body or "explicit user consent" in phase1_body

    # First executable fractalpus subcommand in any fenced code block must come in Phase 2 or later.
    code_blocks = list(re.finditer(r"```(?:bash|powershell|sh)\n(.*?)```", text, re.DOTALL))
    assert len(code_blocks) >= 2
    first_subcmd_pos: int | None = None
    for block in code_blocks:
        m = re.search(
            r"^\s*fractalpus\s+(?!-)[a-z][a-z0-9-]*\b",
            block.group(1),
            re.MULTILINE,
        )
        if m is not None:
            first_subcmd_pos = block.start() + m.start()
            break
    assert first_subcmd_pos is not None
    assert first_subcmd_pos > phase2, (
        "No runnable fractalpus subcommand may appear before Phase 0 read-only check and Phase 1 consent gate."
    )

    # Must forbid git clone for end-user installation and point to GitHub Releases.
    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in text
    assert re.search(r"NEVER\s+`?git clone`?", text, re.IGNORECASE)
    assert "gh release download" in text


def test_onboarding_doc_contains_all_six_harnesses_in_matrix() -> None:
    text = ONBOARDING_DOC.read_text(encoding="utf-8")
    matrix_start = text.find("### 2.2 Harness Adaptation Matrix")
    matrix_end = text.find("### 2.3")
    assert matrix_start != -1 and matrix_end != -1 and matrix_start < matrix_end

    matrix_section = text[matrix_start:matrix_end]
    for harness in EXPECTED_HARNESSES:
        assert harness in matrix_section, f"Missing harness {harness!r} in 2.2 adaptation matrix"
        # Ensure each harness has a dedicated markdown table row.
        assert re.search(rf"^\|\s*\*\*{re.escape(harness)}\*\*\s*\|", matrix_section, re.MULTILINE), (
            f"Harness {harness!r} should have its own row in the 2.2 adaptation matrix"
        )


@pytest.mark.parametrize("doc_path", [LLMS_TXT, ONBOARDING_DOC], ids=["llms.txt", "onboarding"])
def test_zero_stale_strings_in_target_docs(doc_path: Path) -> None:
    text = doc_path.read_text(encoding="utf-8")
    for label, pattern in ALWAYS_FORBIDDEN_STALE_PATTERNS:
        match = pattern.search(text)
        assert match is None, f"Stale string {label!r} found in {doc_path.name}: {match.group(0)!r}"

    # Hand-authored sections must contain zero raw slashCommand; tokens.
    # Note: llms.txt's AUTOGEN:SKILL_MANIFEST block is owned by skill_manifest_renderer.py
    # and reflects skills/l0..l3/SKILL.md frontmatter; checked by living-docs sync test below.
    authored_text = (
        _strip_skill_manifest_autogen_block(text) if doc_path == LLMS_TXT else text
    )
    raw_match = RAW_SLASH_COMMAND_RE.search(authored_text)
    assert raw_match is None, (
        f"Raw 'slashCommand;' leak found in hand-authored content of {doc_path.name}"
    )


def test_llms_txt_stays_in_sync_with_living_docs_pipeline() -> None:
    res = run_living_docs_pipeline(REPO_ROOT, write=False, offline=True)
    llms_mismatches = [m for m in res.get("mismatches", []) if m.get("file") == "llms.txt"]
    assert llms_mismatches == [], f"llms.txt living-docs drift: {llms_mismatches}"
    assert res["skill_manifest"]["ok"] is True
