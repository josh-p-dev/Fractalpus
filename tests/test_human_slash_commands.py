"""Behavioral tests for clean human-facing `/` slash commands (v5.5.1)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.docs_sync import s0_facts

REPO_ROOT = Path(__file__).resolve().parent.parent

USER_INVOCABLE_SKILLS: tuple[str, ...] = (
    "exorcise",
    "fractalpus",
    "ghost-hands",
    "init-org",
    "podcast",
    "recover-intent",
    "setup-keys",
    "smartscripts",
    "status",
    "upgrade",
)

INTERNAL_HIDDEN_SKILLS: tuple[str, ...] = (
    "astra-sniper",
    "blood",
    "borax-party",
    "chief-of-staff",
    "gh-board",
    "gh-portal",
    "humanizer",
    "jev",
    "l0",
    "l1",
    "l2",
    "l3",
    "ops-delegate",
    "pcp",
    "peer-reviewer",
    "research-plan",
    "rsi-loop",
    "shatter",
    "shift-handoff",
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


def test_exact_10_user_invocable_and_19_hidden_skills() -> None:
    all_skills = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    visible = [name for name in all_skills if not _is_hidden(name)]
    hidden = [name for name in all_skills if _is_hidden(name)]

    assert visible == list(USER_INVOCABLE_SKILLS)
    assert hidden == list(INTERNAL_HIDDEN_SKILLS)
    assert len(all_skills) == 29

    facts = s0_facts.collect_canonical_facts(REPO_ROOT)
    assert facts["skill_count"] == 29
    assert facts["user_invocable_skills"] == list(USER_INVOCABLE_SKILLS)
    assert facts["user_invocable_skill_count"] == 10


def test_plugin_suggested_prompts_exclude_internal_commands() -> None:
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    prompts = plugin.get("suggestedPrompts")
    assert isinstance(prompts, list) and len(prompts) >= 3

    leading_cmds = []
    for prompt in prompts:
        assert isinstance(prompt, str) and prompt.startswith("/")
        cmd = prompt.split()[0].lstrip("/")
        leading_cmds.append(cmd)
        assert cmd in USER_INVOCABLE_SKILLS, f"Unexpected suggested prompt command: /{cmd}"
        for internal in INTERNAL_HIDDEN_SKILLS:
            assert not re.search(rf"(?<![\w-])/{re.escape(internal)}(?![\w-])", prompt), (
                f"Internal command /{internal} leaked into suggestedPrompts: {prompt!r}"
            )

    assert leading_cmds[0] == "fractalpus"
    assert leading_cmds[1] == "podcast"
    for expected in ("fractalpus", "podcast", "init-org", "status", "upgrade", "exorcise", "ghost-hands"):
        assert expected in leading_cmds


def test_agents_slash_commands_autogen_lists_only_user_invocable_skills() -> None:
    agents = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    m = re.search(
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START\s*-->(.*?)"
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END\s*-->",
        agents,
        re.DOTALL,
    )
    assert m is not None, "Missing SLASH_COMMANDS autogen block in rules/AGENTS.md"
    block = m.group(1)

    for skill_name in USER_INVOCABLE_SKILLS:
        assert f"`/{skill_name}`" in block, f"Missing `/{skill_name}` in SLASH_COMMANDS block"

    for internal in INTERNAL_HIDDEN_SKILLS:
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


def test_all_10_user_invocable_skills_document_ask_question_onboarding_and_skill_config() -> None:
    for skill_name in USER_INVOCABLE_SKILLS:
        text = (REPO_ROOT / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert "ask_question" in text, (
            f"skills/{skill_name}/SKILL.md must document native Antigravity ask_question first-run onboarding"
        )
        assert "skill-config" in text, (
            f"skills/{skill_name}/SKILL.md must document durable fractalpus skill-config preferences"
        )
