"""Behavioral and hygiene tests for ONB-2 / EMERG-4: llms.txt & EMERGENT-ONBOARDING.md."""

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
ONBOARDING_DOC = REPO_ROOT / "docs" / "guide" / "EMERGENT-ONBOARDING.md"
AGENT_SETUP_DOC = REPO_ROOT / "docs" / "AGENT-SETUP.md"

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
    opening = text[:4500]
    lower_opening = opening.lower()

    assert "Adaptive Onboarding" in opening
    assert "EMERGENT-ONBOARDING.md" in opening
    assert ("AGENT-ONBOARDING-" + "INTERVIEW.md") not in text
    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in opening
    assert re.search(r"NEVER\s+`?git clone`?", opening, re.IGNORECASE)
    assert "Antigravity" in opening
    assert "Codex" in opening
    assert "Claude Code" in opening

    # Read-only-first and explicit scoped approval before any changes.
    assert "read-only before explicit scoped approval" in lower_opening
    assert "informed consent before changing anything" in lower_opening
    assert "never request secrets in chat" in lower_opening

    # Install-state check must appear strictly before the first runnable fractalpus subcommand.
    check_idx = text.find("command -v fractalpus")
    first_subcmd = re.search(r"^fractalpus\s+(?:install|init|doctor|start)\b", text, re.MULTILINE)
    assert first_subcmd is not None
    assert check_idx != -1 and check_idx < first_subcmd.start()


def test_emergent_onboarding_doc_covers_core_principles() -> None:
    text = ONBOARDING_DOC.read_text(encoding="utf-8")
    lower = text.lower()

    # Core emergent behavioral principles (unscripted, not Phase 0/1/2).
    assert ("AGENT-ONBOARDING-" + "INTERVIEW.md") not in text
    assert "read-only" in lower
    assert "under 50 words" in lower
    assert "at most one meaningful question" in lower
    assert "explicit scoped approval" in lower or "explicit approval" in lower

    # Independent permissions contract.
    assert "autonomy is not spend" in lower
    assert "expertise is not complexity" in lower
    assert "brevity is not inexperience" in lower
    assert "available integrations are not permission to enable" in lower

    # Progressive retrieval URLs.
    assert "## Progressive Retrieval" in text
    assert "https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/llms.txt" in text
    assert "https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/docs/AGENT-SETUP.md" in text
    assert "https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/docs/ARCHITECTURE.md" in text

    # GitHub Release wheel only; zero git clone in fenced shell blocks.
    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in text
    assert re.search(r"never\s+`?git clone`?", text, re.IGNORECASE)
    for block in re.finditer(r"```(?:bash|powershell|sh)\r?\n(.*?)```", text, re.DOTALL):
        assert not re.search(r"\bgit\s+clone\b", block.group(1), re.IGNORECASE), (
            "EMERGENT-ONBOARDING.md must not instruct users to git clone in shell blocks."
        )


def test_agent_setup_contains_all_six_harnesses_in_matrix() -> None:
    text = AGENT_SETUP_DOC.read_text(encoding="utf-8")
    matrix_start = text.find("### 6-Harness Setup Matrix")
    assert matrix_start != -1, "Missing '### 6-Harness Setup Matrix' in docs/AGENT-SETUP.md"
    matrix_end = text.find("\n### ", matrix_start + 1)
    assert matrix_end != -1 and matrix_start < matrix_end

    matrix_section = text[matrix_start:matrix_end]
    for harness in EXPECTED_HARNESSES:
        assert harness in matrix_section, f"Missing harness {harness!r} in 6-Harness Setup Matrix"
        # Ensure each harness has a dedicated markdown table row.
        assert re.search(rf"^\|\s*\*\*{re.escape(harness)}\*\*\s*\|", matrix_section, re.MULTILINE), (
            f"Harness {harness!r} should have its own row in the 6-Harness Setup Matrix"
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
