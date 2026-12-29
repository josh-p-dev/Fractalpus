"""Automated CLI-to-SKILL drift guard across all skills/*/SKILL.md files."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from fractalpus import cli as root_cli
from fractalpus.docs_sync import s0_facts
from fractalpus.smartscripts import __main__ as smartscripts_cli

REPO_ROOT = Path(__file__).resolve().parent.parent

# Verbs landing in parallel sibling PRs (L1-1 skill-config & L1-2 podcast).
# Once registered in the live CLI, they are automatically enforced via live discovery.
PENDING_PARALLEL_VERBS: frozenset[str] = frozenset({"skill-config", "podcast"})

# Deprecated/removed smartscripts subcommands that must never reappear in SKILL.md docs.
REMOVED_SMARTSCRIPTS_SUBCOMMANDS: frozenset[str] = frozenset(
    {"hunt", "consent", "compose", "promote", "info"}
)

FENCED_SHELL_RE = re.compile(
    r"```(?:bash|sh|shell|powershell|ps1)\r?\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
FRACTALPUS_CMD_RE = re.compile(
    r"^\s*(?:\$\s+)?fractalpus\s+([a-zA-Z0-9_<][a-zA-Z0-9_<>\-]*)(?:\s+([^\r\n#]+))?",
    re.MULTILINE,
)


def _iter_skill_cli_invocations() -> list[tuple[Path, str, str]]:
    """Return (skill_path, top_verb, rest_of_line) for all fenced shell commands."""
    invocations: list[tuple[Path, str, str]] = []
    for skill_path in sorted((REPO_ROOT / "skills").glob("*/SKILL.md")):
        text = skill_path.read_text(encoding="utf-8")
        for block_match in FENCED_SHELL_RE.finditer(text):
            block = block_match.group(1)
            for cmd_match in FRACTALPUS_CMD_RE.finditer(block):
                verb = cmd_match.group(1).strip()
                rest = (cmd_match.group(2) or "").strip()
                if verb.startswith(("<", "-")):
                    continue
                invocations.append((skill_path, verb, rest))
    return invocations


def _live_smartscripts_subcommands() -> set[str]:
    parser = smartscripts_cli.build_parser()
    subcommands: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subcommands.update(action.choices.keys())
    return subcommands


def _live_root_cli_verbs() -> set[str]:
    verbs = set(s0_facts.discover_top_level_cli_commands(REPO_ROOT))
    parser = root_cli.build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            verbs.update(action.choices.keys())
    return verbs


def test_all_skill_cli_top_level_verbs_are_registered() -> None:
    live_verbs = _live_root_cli_verbs()
    allowed_verbs = live_verbs | PENDING_PARALLEL_VERBS

    unknown: list[str] = []
    for skill_path, verb, rest in _iter_skill_cli_invocations():
        if verb not in allowed_verbs:
            rel = skill_path.relative_to(REPO_ROOT).as_posix()
            unknown.append(f"{rel}: `fractalpus {verb} {rest}`".strip())

    assert not unknown, "Unknown top-level `fractalpus` verbs in SKILL.md:\n" + "\n".join(unknown)


def test_smartscripts_skill_subcommands_match_live_parser() -> None:
    live_subs = _live_smartscripts_subcommands()
    bad: list[str] = []

    for skill_path, verb, rest in _iter_skill_cli_invocations():
        if verb != "smartscripts":
            continue
        tokens = rest.split()
        if not tokens:
            continue
        sub = tokens[0]
        if sub.startswith(("<", "-")):
            continue
        if sub in REMOVED_SMARTSCRIPTS_SUBCOMMANDS or sub not in live_subs:
            rel = skill_path.relative_to(REPO_ROOT).as_posix()
            bad.append(f"{rel}: `fractalpus smartscripts {sub}` (live: {sorted(live_subs)})")

    assert not bad, "Drifted `fractalpus smartscripts` subcommands in SKILL.md:\n" + "\n".join(bad)


def test_peer_review_enable_uses_positional_harness_not_flag() -> None:
    bad: list[str] = []
    for skill_path, verb, rest in _iter_skill_cli_invocations():
        if verb == "peer-review" and re.search(r"\benable\b.*\s--harness\b", rest):
            rel = skill_path.relative_to(REPO_ROOT).as_posix()
            bad.append(f"{rel}: `fractalpus peer-review {rest}`")

    assert not bad, (
        "`fractalpus peer-review enable` takes a positional harness (`codex` or `claude-code`), "
        "not `--harness`:\n" + "\n".join(bad)
    )
