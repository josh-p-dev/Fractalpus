"""Behavioral hygiene tests for ONB-3 (#9843) onboarding docs overhaul.

Verifies:
1. Zero broken `pip install fractalpus` install commands and zero raw
   `slashCommand;` leaks in authored prose across docs/README.md,
   docs/AGENT-SETUP.md, and docs/guide/FIRST-5-MINUTES.md.
2. docs/README.md defines unmistakable Beginner, Power-User, and
   Coding-Agent journey sections, and every relative link resolves on disk.
3. docs/AGENT-SETUP.md documents all 6 harnesses (Antigravity, Claude Code,
   Codex, Cursor, Windsurf, Gemini CLI), uses GitHub Release installation,
   and stays aligned with live fractalpus.config.json model defaults.
4. docs/guide/FIRST-5-MINUTES.md introduces the 1-click agent prompt and
   GitHub Release installation before post-install `fractalpus start`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_README = REPO_ROOT / "docs" / "README.md"
AGENT_SETUP = REPO_ROOT / "docs" / "AGENT-SETUP.md"
FIRST_5_MIN = REPO_ROOT / "docs" / "guide" / "FIRST-5-MINUTES.md"

TARGET_DOCS = (DOCS_README, AGENT_SETUP, FIRST_5_MIN)
REQUIRED_HARNESSES = (
    "Antigravity",
    "Claude Code",
    "Codex",
    "Cursor",
    "Windsurf",
    "Gemini CLI",
)

# Autogen skill manifest is synced verbatim from skills/*/SKILL.md by sync_living_docs.py
_AUTOGEN_SKILL_BLOCK_RE = re.compile(
    r"<!--\s*FRACTALPUS:AUTOGEN:SKILL_MANIFEST:START\s*-->.*?"
    r"<!--\s*FRACTALPUS:AUTOGEN:SKILL_MANIFEST:END\s*-->",
    re.DOTALL,
)
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_PIP_INSTALL_FRACTALPUS_RE = re.compile(r"(?im)\bpip3?\s+install\s+fractalpus\b(?!\s*@)")
_GIT_CLONE_RE = re.compile(r"(?im)\bgit\s+clone\b")


def _fenced_blocks(text: str) -> list[str]:
    return [m.group(1) for m in _FENCED_BLOCK_RE.finditer(text)]


def test_no_broken_pip_install_fractalpus_commands() -> None:
    violations: list[str] = []
    for path in TARGET_DOCS:
        text = path.read_text(encoding="utf-8")
        for idx, block in enumerate(_fenced_blocks(text), start=1):
            if _PIP_INSTALL_FRACTALPUS_RE.search(block):
                violations.append(f"{path.relative_to(REPO_ROOT)}: fenced block #{idx}")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _PIP_INSTALL_FRACTALPUS_RE.search(line) and "never" not in line.lower():
                violations.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()}")
    assert violations == [], f"Found broken pip install fractalpus commands: {violations}"


def test_no_raw_slashcommand_leaks_in_authored_docs() -> None:
    violations: list[str] = []
    for path in TARGET_DOCS:
        # Exclude only the machine-generated SKILL_MANIFEST block whose source is skills/*/SKILL.md
        authored = _AUTOGEN_SKILL_BLOCK_RE.sub("", path.read_text(encoding="utf-8"))
        for line_no, line in enumerate(authored.splitlines(), start=1):
            if "slashCommand;" in line:
                violations.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()}")
    assert violations == [], f"Found raw slashCommand; leaks: {violations}"


def test_docs_readme_has_three_journeys_and_valid_relative_links() -> None:
    text = DOCS_README.read_text(encoding="utf-8")
    lower = text.lower()
    assert "## 1. beginner journey" in lower
    assert "## 2. power-user journey" in lower
    assert "## 3. coding-agent journey" in lower

    broken_links: list[str] = []
    for match in _MD_LINK_RE.finditer(text):
        raw_target = match.group(1).strip()
        if raw_target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        file_part = raw_target.split("#", 1)[0]
        if not file_part:
            continue
        resolved = (DOCS_README.parent / file_part).resolve()
        if not resolved.exists():
            broken_links.append(f"{raw_target} -> {resolved}")

    assert broken_links == [], f"Broken relative links in docs/README.md: {broken_links}"


def test_agent_setup_covers_six_harnesses_and_github_release_only() -> None:
    text = AGENT_SETUP.read_text(encoding="utf-8")
    for harness in REQUIRED_HARNESSES:
        assert f"**{harness}**" in text, f"Missing {harness} row in docs/AGENT-SETUP.md"

    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in text
    assert "https://github.com/josh-p-dev/Fractalpus/releases/download/" in text

    clone_blocks = [
        block for block in _fenced_blocks(text) if _GIT_CLONE_RE.search(block)
    ]
    assert clone_blocks == [], f"User install docs must not use git clone blocks: {clone_blocks}"


def test_agent_setup_models_reference_canonical_config_without_shadow_literals() -> None:
    config = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    assert "models" in config
    text = AGENT_SETUP.read_text(encoding="utf-8")

    for tier in ("l0", "l1", "l2", "l3", "worker", "subagent", "peer_sniper"):
        assert tier in config["models"], f"Missing models.{tier} in fractalpus.config.json"
        row_pattern = re.compile(
            rf"\|\s*`{tier}`\s*\|\s*`string`\s*\|\s*`see fractalpus\.config\.json`\s*\|"
        )
        assert row_pattern.search(text), (
            f"docs/AGENT-SETUP.md models.{tier} must point to canonical fractalpus.config.json"
        )


def test_first_five_minutes_installs_before_fractalpus_start() -> None:
    text = FIRST_5_MIN.read_text(encoding="utf-8")
    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in text

    prompt_pos = text.find("Consent-First Onboarding Prompt")
    release_pos = text.find("releases/latest")
    start_cmd_pos = text.find("```bash\nfractalpus start\n```")

    assert prompt_pos != -1, "Missing Consent-First Onboarding Prompt section"
    assert release_pos != -1, "Missing GitHub Release link"
    assert start_cmd_pos != -1, "Missing post-install fractalpus start command"
    assert prompt_pos < start_cmd_pos, "Onboarding prompt must appear before fractalpus start"
    assert release_pos < start_cmd_pos, "GitHub Release install must appear before fractalpus start"

    # Prompt itself must be read-only first, consent-gated, and cleanly wrapped <= 78 chars (non-URL).
    prompt_match = re.search(r"```text\r?\n(.*?)\r?\n```", text, flags=re.DOTALL)
    assert prompt_match is not None, "FIRST-5-MINUTES must include a fenced ```text onboarding prompt"
    prompt_text = prompt_match.group(1)
    long_lines = [
        (i, len(line), line)
        for i, line in enumerate(prompt_text.splitlines(), start=1)
        if "http://" not in line and "https://" not in line and len(line) > 78
    ]
    assert long_lines == [], f"FIRST-5-MINUTES prompt has unwrapped lines > 78 chars: {long_lines}"

    lower_prompt = prompt_text.lower()
    assert "do not install anything or modify any files" in lower_prompt
    assert "first (read-only):" in lower_prompt
    assert "antigravity" in lower_prompt
    assert "codex" in lower_prompt
    assert "claude code" in lower_prompt
    assert "explicit consent" in lower_prompt

    # Phase 0 -> Phase 1 -> Phase 2 ordering in FIRST-5-MINUTES.md
    p0 = text.find("Phase 0 (Read-Only)")
    p1 = text.find("Phase 1 (Explain, Interview & Consent Gate)")
    p2 = text.find("Phase 2 (Consent-Gated Install)")
    assert -1 not in (p0, p1, p2) and p0 < p1 < p2

    clone_blocks = [
        line.strip()
        for block in _fenced_blocks(text)
        for line in block.splitlines()
        if _GIT_CLONE_RE.search(line)
        and "do not" not in line.lower()
        and "never" not in line.lower()
    ]
    assert clone_blocks == [], f"FIRST-5-MINUTES must not instruct users to git clone: {clone_blocks}"
