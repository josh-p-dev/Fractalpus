"""Behavioral tests for Dual-Surface Slash Command Law across docs and internal surfaces."""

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


def _github_human_doc_paths() -> list[Path]:
    return [
        p
        for p in (
            REPO_ROOT / "README.md",
            REPO_ROOT / "llms.txt",
            REPO_ROOT / "docs" / "AGENT-SETUP.md",
        )
        if p.is_file()
    ]


def _antigravity_internal_paths() -> list[Path]:
    paths: list[Path] = [REPO_ROOT / "rules" / "AGENTS.md"]
    skills_dir = REPO_ROOT / "skills"
    if skills_dir.is_dir():
        paths.extend(sorted(skills_dir.glob("*/SKILL.md")))
    pcp_dir = REPO_ROOT / "pcp"
    if pcp_dir.is_dir():
        paths.extend(sorted(pcp_dir.rglob("*.md")))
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


def test_github_human_docs_have_zero_canonical_slash_links_and_use_clean_cmds() -> None:
    violations: list[str] = []
    clean_cmd_hits = 0

    for path in _github_human_doc_paths():
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()

        prompt_line_nums: set[int] = set()
        if path.suffix.lower() == ".md":
            for start_line, body in _iter_prompt_blocks(text):
                for offset in range(1, len(body.splitlines()) + 1):
                    prompt_line_nums.add(start_line + offset)

        for lineno, line in enumerate(lines, start=1):
            if lineno in prompt_line_nums:
                continue
            for match in CANONICAL_LINK_RE.finditer(line):
                violations.append(
                    f"{rel}:{lineno}: broken GitHub link {match.group(0)!r} outside prompt fence (use /{match.group(1)})"
                )
        outside_text = "\n".join(
            line for lineno, line in enumerate(lines, start=1) if lineno not in prompt_line_nums
        )
        if BARE_PROMPT_CMD_RE.search(outside_text):
            clean_cmd_hits += 1

    assert clean_cmd_hits >= 1, "Expected clean /cmd references in GitHub human docs"
    assert not violations, (
        "Found [cmd](slashCommand;cmd) links outside prompt fences in GitHub human docs:\n"
        + "\n".join(violations)
    )


def test_antigravity_internal_surfaces_preserve_canonical_slash_command_links() -> None:
    canonical_hits = 0
    for path in _antigravity_internal_paths():
        text = path.read_text(encoding="utf-8")
        if CANONICAL_LINK_RE.search(text):
            canonical_hits += 1
    assert canonical_hits >= 10, (
        f"Expected canonical [cmd](slashCommand;cmd) links across Antigravity-internal surfaces, got {canonical_hits}"
    )


def test_readme_text_prompt_blocks_are_wrapped_to_86_chars_and_step1_has_no_preinstall_cmds() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    # Every fenced ```text prompt block in README.md must be wrapped to <= 86 chars/line.
    text_blocks = list(re.finditer(r"```text\r?\n(.*?)\r?\n```", readme_text, flags=re.DOTALL))
    assert text_blocks, "Expected at least one fenced ```text prompt block in README.md"

    overlong: list[str] = []
    for idx, match in enumerate(text_blocks, start=1):
        block_start_line = readme_text[: match.start()].count("\n") + 1
        for offset, line in enumerate(match.group(1).splitlines(), start=1):
            if len(line) > 86:
                overlong.append(
                    f"README.md:{block_start_line + offset} (block #{idx}): "
                    f"len={len(line)} > 86: {line!r}"
                )
    assert not overlong, (
        "Found README.md ```text prompt block lines exceeding 86 chars:\n" + "\n".join(overlong)
    )

    # Step 1 install prompt must not invoke pre-install /fractalpus or @prompt: calls.
    step1_match = re.search(
        r"^###\s+[^\n]*Step\s*1[^\n]*\r?\n(.*?)(?=^###\s+|^##\s+|\Z)",
        readme_text,
        flags=re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if step1_match is not None:
        step1_blocks = re.findall(
            r"```text\r?\n(.*?)\r?\n```", step1_match.group(1), flags=re.DOTALL
        )
        assert step1_blocks, "Expected a ```text install prompt block in Step 1"
        step1_prompt = step1_blocks[0]
        assert not re.search(r"(?<![A-Za-z0-9_./-])/fractalpus\b", step1_prompt), (
            "Step 1 install prompt must not invoke pre-install /fractalpus"
        )
        assert not re.search(r"(?<![A-Za-z0-9_])@prompt:[A-Za-z0-9_:-]+", step1_prompt), (
            "Step 1 install prompt must not invoke pre-install Prompt Vault macros"
        )


def test_readme_start_here_prompts_use_clean_cmds_and_zero_broken_slash_links() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    blocks = _iter_prompt_blocks(readme_text)
    assert blocks, "Expected copy-paste prompt blocks in README.md"

    bare_violations: list[str] = []
    canonical_count = 0
    for start_line, body in blocks:
        canonical_count += len(CANONICAL_LINK_RE.findall(body))
        masked = CANONICAL_LINK_RE.sub(lambda m: " " * len(m.group(0)), body)
        masked = re.sub(r"https?://\S+", lambda m: " " * len(m.group(0)), masked)
        for offset, line in enumerate(masked.splitlines(), start=1):
            for match in BARE_PROMPT_CMD_RE.finditer(line):
                bare_violations.append(
                    f"README.md:{start_line + offset}: bare {match.group(0)!r} inside copy-paste prompt block"
                )

    assert not bare_violations, (
        "Found bare /cmd references inside README.md copy-paste prompt blocks:\n"
        + "\n".join(bare_violations)
    )
    assert canonical_count >= 15, (
        f"Expected >= 15 canonical [cmd](slashCommand;cmd) links across README.md prompt blocks, got {canonical_count}"
    )
