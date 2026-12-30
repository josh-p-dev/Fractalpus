"""Behavioral tests for clean human-facing `/` slash commands (v5.5.1)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.docs_sync import s0_facts

REPO_ROOT = Path(__file__).resolve().parent.parent

CORE_USER_INVOCABLE_SKILLS: frozenset[str] = frozenset(
    {
        "exorcise",
        "fractalpus",
        "init-org",
        "status",
        "upgrade",
    }
)

CORE_INTERNAL_HIDDEN_SKILLS: frozenset[str] = frozenset(
    {
        "l0",
        "l1",
        "l2",
        "l3",
    }
)


def _frontmatter(skill_name: str) -> str:
    text = (REPO_ROOT / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
    m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    assert m is not None, f"skills/{skill_name}/SKILL.md missing YAML frontmatter"
    return m.group(1)


def _is_hidden(skill_name: str) -> bool:
    fm = _frontmatter(skill_name)
    m = re.search(r"^disable-slash-command\s*:\s*([^#\r\n]*)", fm, re.MULTILINE | re.IGNORECASE)
    if m is None:
        return False
    return m.group(1).strip().strip('"').strip("'").lower() in {"true", "yes", "on", "1"}


def _classify_skills() -> tuple[list[str], list[str], list[str]]:
    all_skills = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    visible = [name for name in all_skills if not _is_hidden(name)]
    hidden = [name for name in all_skills if _is_hidden(name)]
    return all_skills, visible, hidden


def test_skill_visibility_classification_matches_s0_facts() -> None:
    all_skills, visible, hidden = _classify_skills()

    assert len(all_skills) >= 1
    assert len(visible) >= 1
    assert set(visible).isdisjoint(hidden)
    assert CORE_USER_INVOCABLE_SKILLS <= set(visible)
    assert CORE_INTERNAL_HIDDEN_SKILLS <= set(hidden)

    facts = s0_facts.collect_canonical_facts(REPO_ROOT)
    assert facts["skill_count"] == len(all_skills)
    assert facts["user_invocable_skills"] == visible
    assert facts["user_invocable_skill_count"] == len(visible)


def test_plugin_suggested_prompts_exclude_internal_commands() -> None:
    _all_skills, visible, hidden = _classify_skills()
    visible_set = set(visible)

    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    prompts = plugin.get("suggestedPrompts")
    assert isinstance(prompts, list) and len(prompts) >= 1

    for prompt in prompts:
        assert isinstance(prompt, str) and prompt.startswith("/")
        cmd = prompt.split()[0].lstrip("/")
        assert cmd in visible_set, f"Unexpected suggested prompt command: /{cmd}"
        for internal in hidden:
            assert not re.search(rf"(?<![\w-])/{re.escape(internal)}(?![\w-])", prompt), (
                f"Internal command /{internal} leaked into suggestedPrompts: {prompt!r}"
            )


def test_agents_slash_commands_autogen_lists_only_user_invocable_skills() -> None:
    _all_skills, visible, hidden = _classify_skills()

    agents = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    m = re.search(
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START\s*-->(.*?)"
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END\s*-->",
        agents,
        re.DOTALL,
    )
    assert m is not None, "Missing SLASH_COMMANDS autogen block in rules/AGENTS.md"
    block = m.group(1)

    for skill_name in visible:
        assert f"`/{skill_name}`" in block, f"Missing `/{skill_name}` in SLASH_COMMANDS block"

    for internal in hidden:
        assert f"`/{internal}`" not in block, (
            f"Hidden internal skill `/{internal}` leaked into SLASH_COMMANDS block"
        )


def test_render_slash_commands_prefers_user_invocable_skills() -> None:
    rendered = s0_facts._render_slash_commands(
        {
            "skills": ["alpha", "beta", "gamma"],
            "user_invocable_skills": ["alpha", "gamma"],
        }
    )
    assert rendered == "`/alpha` · `/gamma`"

    fallback = s0_facts._render_slash_commands({"skills": ["alpha", "beta"]})
    assert fallback == "`/alpha` · `/beta`"
