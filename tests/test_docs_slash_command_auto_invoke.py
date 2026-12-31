"""Behavioral tests for canonical ``[cmd](slashCommand;cmd)`` auto-invoke links in docs."""

from __future__ import annotations

import re
from pathlib import Path

from fractalpus.docs_sync.s0_facts import _render_slash_commands

REPO_ROOT = Path(__file__).resolve().parents[1]

BUILTIN_ANTIGRAVITY_COMMANDS: frozenset[str] = frozenset(
    {
        "boost",
        "browser",
        "compact",
        "goal",
        "grill-me",
        "learn",
        "plan",
        "schedule",
        "swarm",
        "teamwork",
    }
)


def _discover_tracked_prompt_commands() -> tuple[str, ...]:
    discovered: set[str] = set(BUILTIN_ANTIGRAVITY_COMMANDS)
    skills_dir = REPO_ROOT / "skills"
    if skills_dir.is_dir():
        for skill_md in skills_dir.glob("*/SKILL.md"):
            if skill_md.is_file():
                discovered.add(skill_md.parent.name)
    return tuple(sorted(discovered, key=len, reverse=True))


TRACKED_PROMPT_COMMANDS = _discover_tracked_prompt_commands()

BARE_PROMPT_CMD_RE = re.compile(
    r"(?<![A-Za-z0-9_;./-])/(?:"
    + "|".join(re.escape(cmd) for cmd in TRACKED_PROMPT_COMMANDS)
    + r")(?![A-Za-z0-9_-])"
)

CANONICAL_LINK_RE = re.compile(r"\[([a-z0-9-]+)\]\(slashCommand;\1\)")
FENCE_OPEN_RE = re.compile(r"^```([A-Za-z0-9_-]*)\s*$")
PROMPT_FENCE_LANGS = {"", "text", "txt", "prompt", "markdown", "md"}


def _iter_prompt_blocks(text: str) -> list[tuple[int, str]]:
    """Return ``(start_line, block_body)`` for copy-paste prompt fenced blocks."""
    lines = text.splitlines()
    blocks: list[tuple[int, str]] = []
    in_fence = False
    fence_lang = ""
    start_line = 0
    buf: list[str] = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not in_fence:
            m = FENCE_OPEN_RE.match(stripped)
            if m:
                in_fence = True
                fence_lang = m.group(1).lower()
                start_line = idx
                buf = []
        else:
            if stripped == "```":
                if fence_lang in PROMPT_FENCE_LANGS:
                    body = "\n".join(buf)
                    # Skip ASCII tree/topology diagrams (not copy-paste prompts).
                    is_diagram = (
                        "└──" in body
                        or "├──" in body
                        or ("L0 (" in body and "-> L1 (" in body and "-> L2 (" in body)
                    )
                    if not is_diagram:
                        blocks.append((start_line, body))
                in_fence = False
                fence_lang = ""
                buf = []
            else:
                buf.append(line)
    return blocks


def _active_doc_paths() -> list[Path]:
    paths: list[Path] = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "llms.txt",
        REPO_ROOT / "rules" / "AGENTS.md",
    ]
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        paths.extend(sorted(docs_dir.glob("*.md")))
        guide_dir = docs_dir / "guide"
        if guide_dir.is_dir():
            paths.extend(sorted(guide_dir.glob("*.md")))
    return [p for p in paths if p.is_file()]


def test_render_slash_commands_emits_canonical_auto_invoke_syntax() -> None:
    rendered = _render_slash_commands(
        {
            "user_invocable_skills": [
                "fractalpus",
                "exorcise",
                "podcast",
                "recover-intent",
                "exorcise",  # duplicate should be deduplicated
            ]
        }
    )
    assert rendered == (
        "[exorcise](slashCommand;exorcise) · "
        "[fractalpus](slashCommand;fractalpus) · "
        "[podcast](slashCommand;podcast) · "
        "[recover-intent](slashCommand;recover-intent)"
    )
    assert not BARE_PROMPT_CMD_RE.search(rendered)
    assert "`/" not in rendered


def test_render_slash_commands_fallback_and_empty() -> None:
    rendered = _render_slash_commands({"skills": ["status", "upgrade"]})
    assert rendered == "[status](slashCommand;status) · [upgrade](slashCommand;upgrade)"
    assert "`/" not in rendered

    empty_rendered = _render_slash_commands({"user_invocable_skills": []})
    assert "No user-invocable" in empty_rendered


def test_rules_agents_autogen_slash_commands_uses_canonical_syntax() -> None:
    agents_md = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    start_marker = "<!-- FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START -->"
    end_marker = "<!-- FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END -->"
    assert start_marker in agents_md and end_marker in agents_md

    block = agents_md.split(start_marker, 1)[1].split(end_marker, 1)[0].strip()
    assert block, "SLASH_COMMANDS autogen block must not be empty"
    items = [item.strip() for item in block.split(" · ") if item.strip()]
    assert len(items) >= 1
    for item in items:
        assert CANONICAL_LINK_RE.fullmatch(item), (
            f"Expected canonical [cmd](slashCommand;cmd) in rules/AGENTS.md, got: {item!r}"
        )
    assert not BARE_PROMPT_CMD_RE.search(block)


def test_prompt_blocks_across_docs_use_slash_command_auto_invoke_links() -> None:
    violations: list[str] = []
    canonical_hits = 0

    for path in _active_doc_paths():
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for start_line, body in _iter_prompt_blocks(text):
            if CANONICAL_LINK_RE.search(body):
                canonical_hits += 1
            for match in BARE_PROMPT_CMD_RE.finditer(body):
                violations.append(f"{rel}:{start_line}: bare {match.group(0)!r} in prompt block")

    assert canonical_hits >= 1, "Expected at least one canonical [cmd](slashCommand;cmd) in doc prompt blocks"
    assert not violations, "Found bare /cmd tokens in copy-paste prompt blocks:\n" + "\n".join(violations)


def test_readme_start_here_prompts_have_no_bare_cmds_and_include_v521_flagships() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    start_here_match = re.search(r"^##\s+.*Start Here.*$", readme_text, flags=re.MULTILINE | re.IGNORECASE)
    assert start_here_match is not None, "README.md must contain a Start Here section"

    rest = readme_text[start_here_match.start() :]
    next_h2 = re.search(r"^##\s+", rest[len(start_here_match.group(0)) :], flags=re.MULTILINE)
    section_text = (
        rest[: len(start_here_match.group(0)) + next_h2.start()] if next_h2 is not None else rest
    )

    blocks = _iter_prompt_blocks(section_text)
    assert blocks, "Expected copy-paste prompt blocks in README.md Start Here section"

    violations: list[str] = []
    canonical_cmds: set[str] = set()
    for start_line, body in blocks:
        for match in BARE_PROMPT_CMD_RE.finditer(body):
            violations.append(f"README.md Start Here (block +{start_line}): bare {match.group(0)!r}")
        for match in CANONICAL_LINK_RE.finditer(body):
            canonical_cmds.add(match.group(1))

    assert not violations, "Found bare /cmd tokens in README.md Start Here prompts:\n" + "\n".join(violations)

    expected_flagships = {
        "ambitionmaxx",
        "brainstorm",
        "mega-plan",
        "megaswarm",
        "anti-monkey-paw",
        "ship",
    }
    missing = expected_flagships - canonical_cmds
    assert not missing, (
        f"README.md Start Here prompts missing canonical v5.21+ flagship commands: {sorted(missing)}"
    )
