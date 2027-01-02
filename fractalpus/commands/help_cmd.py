"""Cellular CLI command: ``fractalpus help`` — unified dynamic discovery."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec, discover_commands
from fractalpus.commands.registry_index_cache import (
    default_cache_path,
    get_or_build_commands_index,
    get_or_build_skills_index,
)

_CLI_REF_RE = re.compile(r"\bfractalpus\s+([a-z][a-z0-9_-]*)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _find_skills_dir() -> Path | None:
    """Locate the live ``skills/`` directory relative to the repo or package root."""
    candidate = Path(__file__).resolve().parents[2] / "skills"
    if candidate.is_dir():
        return candidate
    cwd_candidate = Path.cwd() / "skills"
    if cwd_candidate.is_dir():
        return cwd_candidate
    return None


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML-like frontmatter from a ``SKILL.md`` document."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: dict[str, Any] = {}
    fm_lines = lines[1:end_idx]
    i = 0
    while i < len(fm_lines):
        raw = fm_lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        if ":" not in raw:
            i += 1
            continue
        key, val = raw.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if val in (">-", ">", "|-", "|"):
            parts: list[str] = []
            i += 1
            while i < len(fm_lines) and (fm_lines[i].startswith((" ", "\t")) or not fm_lines[i].strip()):
                stripped = fm_lines[i].strip()
                if stripped:
                    parts.append(stripped)
                i += 1
            meta[key] = " ".join(parts)
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [item.strip().strip("'\"") for item in inner.split(",") if item.strip()] if inner else []
        else:
            meta[key] = val.strip("'\"")
        i += 1

    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def _extract_command_refs(text: str, alias_to_canonical: dict[str, str]) -> list[str]:
    """Extract ordered unique canonical CLI commands referenced in ``text``."""
    refs: list[str] = []
    seen: set[str] = set()
    for match in _CLI_REF_RE.finditer(text):
        token = match.group(1).lower()
        canonical = alias_to_canonical.get(token)
        if canonical and canonical not in seen:
            seen.add(canonical)
            refs.append(canonical)
    return refs


def _alias_map_from_commands(entries: list[dict[str, Any]]) -> dict[str, str]:
    alias_to_canonical: dict[str, str] = {}
    for entry in entries:
        name = entry["name"]
        alias_to_canonical[name.lower()] = name
        for alias in entry.get("aliases", ()):
            alias_to_canonical[str(alias).lower()] = name
    return alias_to_canonical


def _build_command_entries() -> list[dict[str, Any]]:
    registry = discover_commands()
    entries: list[dict[str, Any]] = []
    for spec in sorted(registry.values(), key=lambda s: (s.group or "general", s.name)):
        group = spec.group or "general"
        aliases = list(spec.aliases)
        entry: dict[str, Any] = {
            "name": spec.name,
            "help": spec.help or "",
            "aliases": aliases,
            "group": group,
        }
        if spec.tier:
            entry["tier"] = spec.tier
        entries.append(entry)
    return entries


def _discover_commands_and_aliases(
    *,
    cache_path: Path | None = None,
    commands_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return discovered command entries and a lookup map from name/alias to canonical name."""
    cmd_dir = commands_dir if commands_dir is not None else Path(__file__).resolve().parent
    repo_root = cmd_dir.parents[1] if len(cmd_dir.parents) >= 2 else cmd_dir.parent
    entries = get_or_build_commands_index(
        cmd_dir,
        _build_command_entries,
        cache_path=cache_path,
        repo_root=repo_root,
    )
    return entries, _alias_map_from_commands(entries)


def _scan_skills(root: Path, alias_to_canonical: dict[str, str]) -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    for skill_md in sorted(root.glob("*/SKILL.md")):
        try:
            text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = _parse_frontmatter(text)
        name = str(meta.get("name") or skill_md.parent.name).strip()
        description = str(meta.get("description") or "").strip()
        raw_aliases = meta.get("aliases")
        aliases = [str(a).strip() for a in raw_aliases] if isinstance(raw_aliases, list) else []

        linked_commands: list[str] = []
        seen_cmds: set[str] = set()
        for candidate in (name.lower(), *(a.lower() for a in aliases)):
            canonical = alias_to_canonical.get(candidate)
            if canonical and canonical not in seen_cmds:
                seen_cmds.add(canonical)
                linked_commands.append(canonical)
        for cmd in _extract_command_refs(f"{description}\n{body}", alias_to_canonical):
            if cmd not in seen_cmds:
                seen_cmds.add(cmd)
                linked_commands.append(cmd)

        try:
            rel_path = skill_md.relative_to(root.parent).as_posix()
        except ValueError:
            rel_path = str(skill_md)

        entry: dict[str, Any] = {
            "name": name,
            "description": description,
            "path": rel_path,
            "commands": linked_commands,
        }
        if aliases:
            entry["aliases"] = aliases
        skills.append(entry)

    return skills


def _discover_skills(
    alias_to_canonical: dict[str, str],
    skills_dir: Path | None = None,
    *,
    cache_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Scan ``skills/*/SKILL.md`` dynamically with fingerprint-keyed registry caching."""
    root = skills_dir if skills_dir is not None else _find_skills_dir()
    if root is None or not root.is_dir():
        return []

    resolved_cache = cache_path if cache_path is not None else default_cache_path(root.parent)
    context_key = json.dumps(sorted(alias_to_canonical.items()), separators=(",", ":"))
    return get_or_build_skills_index(
        root,
        lambda: _scan_skills(root, alias_to_canonical),
        cache_path=resolved_cache,
        context_key=context_key,
    )


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _score_command(cmd: dict[str, Any], q_lower: str, q_tokens: list[str]) -> int:
    name = cmd["name"].lower()
    aliases = [a.lower() for a in cmd.get("aliases", ())]
    help_text = cmd.get("help", "").lower()
    group = cmd.get("group", "").lower()

    score = 0
    if q_lower == name:
        score += 100
    elif q_lower in aliases:
        score += 95
    elif name.startswith(q_lower):
        score += 60
    elif q_lower in name:
        score += 45
    elif any(q_lower in a for a in aliases):
        score += 40

    if q_lower in help_text:
        score += 20
    if q_lower in group:
        score += 10

    hay_tokens = set(_tokenize(f"{name} {' '.join(aliases)} {help_text} {group}"))
    for tok in q_tokens:
        if tok in hay_tokens:
            score += 15
    return score


def _score_skill(skill: dict[str, Any], q_lower: str, q_tokens: list[str]) -> int:
    name = skill["name"].lower()
    aliases = [a.lower() for a in skill.get("aliases", ())]
    desc = skill.get("description", "").lower()
    cmds = [c.lower() for c in skill.get("commands", ())]

    score = 0
    if q_lower == name:
        score += 100
    elif q_lower in aliases:
        score += 95
    elif name.startswith(q_lower):
        score += 60
    elif q_lower in name:
        score += 45
    elif any(q_lower in a for a in aliases):
        score += 40
    elif q_lower in cmds:
        score += 35

    if q_lower in desc:
        score += 20

    hay_tokens = set(_tokenize(f"{name} {' '.join(aliases)} {desc} {' '.join(cmds)}"))
    for tok in q_tokens:
        if tok in hay_tokens:
            score += 15
    return score


def search_help(
    query: str | None = None,
    *,
    skills_dir: Path | None = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Build structured help discovery results for commands and skills."""
    resolved_cache = (
        cache_path
        if cache_path is not None
        else (default_cache_path(skills_dir.parent) if skills_dir is not None else default_cache_path())
    )
    commands, alias_to_canonical = _discover_commands_and_aliases(cache_path=resolved_cache)
    skills = _discover_skills(alias_to_canonical, skills_dir=skills_dir, cache_path=resolved_cache)

    cleaned = (query or "").strip()
    if not cleaned:
        return {
            "query": None,
            "commands": commands,
            "skills": skills,
            "resolved_commands": [c["name"] for c in commands],
        }

    q_lower = cleaned.lower()
    q_tokens = _tokenize(cleaned)

    scored_cmds = [
        (score, cmd)
        for cmd in commands
        if (score := _score_command(cmd, q_lower, q_tokens)) > 0
    ]
    scored_cmds.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    matched_commands = [cmd for _, cmd in scored_cmds]

    scored_skills = [
        (score, skill)
        for skill in skills
        if (score := _score_skill(skill, q_lower, q_tokens)) > 0
    ]
    scored_skills.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    matched_skills = [skill for _, skill in scored_skills]

    resolved: list[str] = []
    seen: set[str] = set()
    for cmd in matched_commands:
        if cmd["name"] not in seen:
            seen.add(cmd["name"])
            resolved.append(cmd["name"])
    for skill in matched_skills:
        for cmd_name in skill.get("commands", ()):
            if cmd_name not in seen:
                seen.add(cmd_name)
                resolved.append(cmd_name)

    return {
        "query": cleaned,
        "commands": matched_commands,
        "skills": matched_skills,
        "resolved_commands": resolved,
    }


def _format_summary(commands: list[dict[str, Any]]) -> str:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for cmd in commands:
        grouped.setdefault(cmd.get("group") or "general", []).append(cmd)

    lines: list[str] = ["Fractalpus CLI Commands:"]
    for group in sorted(grouped):
        lines.append(f"\n[{group}]")
        for cmd in sorted(grouped[group], key=lambda c: c["name"]):
            aliases = cmd.get("aliases") or []
            alias_str = f" (aliases: {', '.join(aliases)})" if aliases else ""
            help_text = cmd.get("help") or ""
            lines.append(f"  {cmd['name']}{alias_str} - {help_text}" if help_text else f"  {cmd['name']}{alias_str}")

    lines.append("\nTip: Run 'fractalpus help <keyword>' (or '--search <query>') to search commands and skills.")
    return "\n".join(lines)


def _format_search_results(result: dict[str, Any]) -> str:
    query = result["query"]
    commands = result["commands"]
    skills = result["skills"]
    resolved = result["resolved_commands"]

    lines: list[str] = [f"Search results for '{query}':"]
    if commands:
        lines.append("\nCommands:")
        for cmd in commands:
            aliases = cmd.get("aliases") or []
            alias_str = f" (aliases: {', '.join(aliases)})" if aliases else ""
            help_text = cmd.get("help") or ""
            group = cmd.get("group") or "general"
            lines.append(f"  {cmd['name']}{alias_str} [{group}] - {help_text}")
    if skills:
        lines.append("\nSkills:")
        for skill in skills:
            desc = skill.get("description") or ""
            linked = skill.get("commands") or []
            link_str = f" -> {', '.join(f'fractalpus {c}' for c in linked)}" if linked else ""
            lines.append(f"  {skill['name']}{link_str} - {desc}")
    if resolved:
        lines.append(f"\nResolved commands: {', '.join(resolved)}")
    if not commands and not skills:
        lines.append("  No matching commands or skills found.")
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_help = subparsers.add_parser(
        "help",
        help="Search and discover Fractalpus CLI commands and skills dynamically.",
    )
    p_help.add_argument(
        "keyword",
        nargs="?",
        default=None,
        help="Optional keyword to search across commands and skills.",
    )
    p_help.add_argument(
        "--search",
        default=None,
        help="Explicit search query across commands and skills.",
    )
    p_help.add_argument("--json", action="store_true", help="Output structured JSON.")
    p_help.set_defaults(func=cmd_help)
    return p_help


def cmd_help(args: argparse.Namespace) -> int:
    query = getattr(args, "search", None) or getattr(args, "keyword", None)
    result = search_help(query)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    elif result["query"] is None:
        print(_format_summary(result["commands"]))
    else:
        print(_format_search_results(result))
    return 0


COMMAND_SPEC = CommandSpec(
    name="help",
    help="Search and discover Fractalpus CLI commands and skills dynamically.",
    register_parser=register_parser,
    handler=cmd_help,
    group="core",
)
