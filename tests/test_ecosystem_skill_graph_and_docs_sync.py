"""Behavioral verification for upgraded ecosystem skills, handoff graph, and living-docs sync."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.docs_sync import s0_facts
from fractalpus.skill_prefs.emergent_interview import (
    build_parameterized_execution_spec,
    generate_emergent_interview,
    inspect_project_context,
    render_ask_question_payload,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
SYNC_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_living_docs.py"

UPGRADED_SKILLS: tuple[str, ...] = (
    "fractalpus",
    "podcast",
    "recover-intent",
    "exorcise",
    "init-org",
    "ghost-hands",
    "smartscripts",
    "status",
    "upgrade",
    "setup-keys",
)

BUILTIN_ANTIGRAVITY_COMMANDS: frozenset[str] = frozenset(
    {
        "goal",
        "swarm",
        "plan",
        "compact",
        "schedule",
        "browser",
        "grill-me",
        "teamwork",
        "learn",
        "boost",
    }
)

EMERGENT_INTERVIEW_SYMBOLS: tuple[str, ...] = (
    "emergent_interview",
    "inspect_project_context",
    "generate_emergent_interview",
    "render_ask_question_payload",
    "build_parameterized_execution_spec",
    "ask_question",
)

SLASH_COMMAND_LINK_RE = re.compile(r"\[([^\]]+)\]\(slashCommand;([^)]+)\)")
MALFORMED_SLASH_LINK_RE = re.compile(r"\[/[^\]]+\]\(slashCommand;/[^)]+\)")
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def _skill_path(skill_name: str) -> Path:
    return SKILLS_DIR / skill_name / "SKILL.md"


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER_RE.match(text)
    assert match is not None, "Missing valid LF YAML frontmatter delimited by ---"
    parsed: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line or line.startswith((" ", "\t", "-")):
            continue
        key, value = line.split(":", 1)
        parsed[key.strip()] = value.strip().strip("\"'")
    return parsed


@pytest.mark.parametrize("skill_name", UPGRADED_SKILLS)
def test_upgraded_skill_encoding_frontmatter_and_contracts(skill_name: str) -> None:
    path = _skill_path(skill_name)
    assert path.is_file(), f"Missing upgraded skill file: {path}"

    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} must be BOM-less UTF-8"
    assert b"\r\n" not in raw, f"{path} must use LF line endings (found CRLF)"

    text = raw.decode("utf-8")
    assert "\ufeff" not in text, f"{path} must not contain BOM character"

    fm = _parse_frontmatter(text)
    assert fm.get("name") == skill_name, f"{path} frontmatter name mismatch: {fm.get('name')!r}"
    assert fm.get("description"), f"{path} frontmatter must define a non-empty description"

    for symbol in EMERGENT_INTERVIEW_SYMBOLS:
        assert symbol in text, f"{path} missing emergent interview contract symbol: {symbol}"

    malformed = MALFORMED_SLASH_LINK_RE.findall(text)
    assert not malformed, f"{path} contains malformed slashCommand links: {malformed}"

    links = SLASH_COMMAND_LINK_RE.findall(text)
    assert len(links) >= 1, f"{path} must contain at least one [<cmd>](slashCommand;<cmd>) trigger"
    for label, target in links:
        assert not label.startswith("/"), f"{path} link label must not start with '/': {label!r}"
        assert not target.startswith("/"), f"{path} link target must not start with '/': {target!r}"
        assert label == target, f"{path} link label {label!r} must match target {target!r}"


def test_all_skills_handoff_graph_links_have_zero_broken_targets() -> None:
    all_skill_files = sorted(SKILLS_DIR.glob("*/SKILL.md"))
    assert len(all_skill_files) >= len(UPGRADED_SKILLS)

    known_skills = {p.parent.name for p in all_skill_files}
    valid_targets = known_skills | BUILTIN_ANTIGRAVITY_COMMANDS

    broken: list[str] = []
    malformed: list[str] = []
    total_links = 0

    for skill_file in all_skill_files:
        text = skill_file.read_text(encoding="utf-8")
        bad_syntax = MALFORMED_SLASH_LINK_RE.findall(text)
        if bad_syntax:
            malformed.append(f"{skill_file.parent.name}: {bad_syntax}")

        for label, target in SLASH_COMMAND_LINK_RE.findall(text):
            if target.startswith("<") and target.endswith(">"):
                continue
            total_links += 1
            if target not in valid_targets:
                broken.append(f"{skill_file.parent.name}: [{label}](slashCommand;{target})")

    assert not malformed, f"Malformed slashCommand links found: {malformed}"
    assert not broken, f"Broken slashCommand targets found: {broken}"
    assert total_links >= len(UPGRADED_SKILLS)


@pytest.mark.parametrize("skill_name", UPGRADED_SKILLS)
def test_live_emergent_interview_pipeline_for_upgraded_skills(skill_name: str) -> None:
    ctx = inspect_project_context(REPO_ROOT)
    assert ctx.repo_name
    assert "Python" in ctx.languages

    plan = generate_emergent_interview(skill_name, ctx)
    assert plan.skill_name == skill_name
    assert len(plan.rounds) >= 1

    answers: dict[str, object] = {}
    for round_obj in plan.rounds:
        payload = render_ask_question_payload(round_obj)
        assert isinstance(payload, list)
        assert len(payload) == len(round_obj.questions)
        for question_obj, item in zip(round_obj.questions, payload):
            assert item["question"] == question_obj.question
            assert isinstance(item["options"], list)
            assert len(item["options"]) >= 2
            assert isinstance(item["is_multi_select"], bool)
            if question_obj.is_multi_select:
                answers[question_obj.key] = [item["options"][0]]
            else:
                answers[question_obj.key] = item["options"][0]

    spec = build_parameterized_execution_spec(skill_name, ctx, answers)
    assert spec["skill_name"] == skill_name
    assert isinstance(spec["depth"], str) and spec["depth"]
    assert isinstance(spec["gearing"], str) and spec["gearing"]
    assert isinstance(spec["target_outputs"], list) and len(spec["target_outputs"]) >= 1
    assert isinstance(spec["context_summary"], dict)
    # Must be JSON-serializable end-to-end.
    encoded = json.dumps(spec, sort_keys=True)
    assert skill_name in encoded


def test_live_s0_facts_and_sync_living_docs_check_parity() -> None:
    facts = s0_facts.collect_canonical_facts(REPO_ROOT)
    assert isinstance(facts, dict)
    assert facts.get("skill_count", 0) >= len(UPGRADED_SKILLS)

    proc = subprocess.run(
        [sys.executable, "-B", str(SYNC_SCRIPT_PATH), "--check", "--json", "--offline"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, (
        f"sync_living_docs.py --check failed (rc={proc.returncode}): "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    payload = json.loads(proc.stdout)
    assert payload.get("status") == "ok"
    assert payload.get("mismatches") == []

    tracked_docs = {
        str(doc).replace("\\", "/")
        for doc in payload.get("docs_checked", [])
    }
    expected_subset = {"README.md", "rules/AGENTS.md", "llms.txt"}
    assert expected_subset.issubset(tracked_docs), (
        f"Expected {expected_subset} in living-docs manifest, got {tracked_docs}"
    )


def test_render_slash_commands_for_surface_dual_surface_contract() -> None:
    import scripts.sync_living_docs as sync_mod

    facts = {
        "user_invocable_skills": ["fractalpus", "ship", "brainstorm", "ship"],
    }
    github_rendered = sync_mod.render_slash_commands_for_surface(
        facts, surface="github_doc"
    )
    assert github_rendered == "/brainstorm · /fractalpus · /ship"
    assert "slashCommand;" not in github_rendered

    ag_rendered = sync_mod.render_slash_commands_for_surface(
        facts, surface="antigravity_internal"
    )
    assert ag_rendered == (
        "[brainstorm](slashCommand;brainstorm) · "
        "[fractalpus](slashCommand;fractalpus) · "
        "[ship](slashCommand;ship)"
    )

    empty_gh = sync_mod.render_slash_commands_for_surface(
        {"user_invocable_skills": []}, surface="github_doc"
    )
    assert "No user-invocable" in empty_gh

    with pytest.raises(ValueError, match="Unsupported slash command surface"):
        sync_mod.render_slash_commands_for_surface(facts, surface="unknown_surface")
