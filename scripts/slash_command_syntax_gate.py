#!/usr/bin/env python3
"""Behavioral CI anti-drift gate for canonical Antigravity slash-command syntax.

Scans copy-paste prompt blocks, bus launch generators, skill handoffs, and
``pcp/`` templates for non-invoking bare ``/command`` references that should
use the canonical ``[<cmd>](slashCommand;<cmd>)`` syntax (semicolon ``;``, no
leading ``/``).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path = [str(REPO_ROOT), *sys.path]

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


def discover_skill_commands(root: Path | None = None) -> frozenset[str]:
    """Dynamically discover slash commands from ``skills/*/SKILL.md`` and ``fractalpus.slash_command_format``."""
    discovered: set[str] = set()
    roots = [REPO_ROOT]
    if root is not None and root.resolve() != REPO_ROOT.resolve():
        roots.append(root.resolve())

    for base in roots:
        skills_dir = base / "skills"
        if skills_dir.is_dir():
            for skill_md in skills_dir.glob("*/SKILL.md"):
                if skill_md.is_file():
                    discovered.add(skill_md.parent.name)

    try:
        from fractalpus import slash_command_format  # type: ignore[attr-defined]
    except ImportError:
        slash_command_format = None

    if slash_command_format is not None:
        for attr in ("SLASH_COMMANDS", "KNOWN_SLASH_COMMANDS", "CANONICAL_COMMANDS"):
            candidate = getattr(slash_command_format, attr, None)
            if isinstance(candidate, (set, frozenset, list, tuple)):
                discovered.update(str(c).lstrip("/") for c in candidate if c)

    return frozenset(discovered)


def _load_commands(root: Path | None = None) -> frozenset[str]:
    """Combine built-in Antigravity commands with dynamically discovered skills."""
    return BUILTIN_ANTIGRAVITY_COMMANDS | discover_skill_commands(root)


DEFAULT_COMMANDS: frozenset[str] = _load_commands()
KNOWN_COMMANDS: frozenset[str] = DEFAULT_COMMANDS


def _compile_bare_slash_re(commands: frozenset[str]) -> re.Pattern[str]:
    sorted_cmds = "|".join(re.escape(c) for c in sorted(commands, key=len, reverse=True))
    return re.compile(
        rf"(?<![A-Za-z0-9_.\-/\\])/(?P<cmd>{sorted_cmds})(?![A-Za-z0-9_\-/])(?!\.[A-Za-z0-9])"
    )


# Build regex matching bare /command (including backticked `/command`) outside paths, URLs, and filenames.
BARE_SLASH_RE = _compile_bare_slash_re(KNOWN_COMMANDS)

# Mask patterns that are never invocable bare slash commands.
URL_RE = re.compile(r"https?://\S+|ftp://\S+|file://\S+|mailto:\S+")
CANONICAL_LINK_RE = re.compile(r"\[([^\]]*)\]\(slashCommand;([^)]+)\)")
ALLOW_RE = re.compile(r"(?:#|<!--)\s*slash-command-gate:\s*allow")
YAML_FRONTMATTER_NAME_RE = re.compile(r"^\s*name\s*:")
FENCE_OPEN_RE = re.compile(r"^```([A-Za-z0-9_-]*)\s*$")
PROMPT_FENCE_LANGS: frozenset[str] = frozenset({"", "text", "txt", "prompt", "markdown", "md"})
VALID_SURFACES: frozenset[str] = frozenset({"auto", "github_doc", "antigravity_internal"})

SCAN_SUFFIXES: frozenset[str] = frozenset({".md", ".py", ".txt", ".json", ".yaml", ".yml"})
SKIP_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache"}
)


def classify_surface(rel_posix: str) -> str:
    """Classify a repo-relative POSIX path under the Dual-Surface Slash Command Law.

    Returns ``"github_doc"`` for human-facing GitHub docs (``README.md``,
    ``llms.txt``, and ``docs/**/*.md``) and ``"antigravity_internal"`` for all
    other surfaces (``skills/*/SKILL.md``, ``rules/AGENTS.md``, ``pcp/**/*.md``,
    ``fractalpus/bus/**/*.py``, etc.).
    """
    normalized = rel_posix.replace("\\", "/").lstrip("./")
    if normalized in {"README.md", "llms.txt"}:
        return "github_doc"
    if normalized.startswith("docs/") and normalized.endswith(".md"):
        return "github_doc"
    return "antigravity_internal"


def _mask_safe_spans(line: str) -> str:
    """Replace URLs and canonical slashCommand links with equal-length spaces."""
    chars = list(line)
    for pattern in (URL_RE, CANONICAL_LINK_RE):
        for match in pattern.finditer(line):
            for idx in range(match.start(), match.end()):
                chars[idx] = " "
    return "".join(chars)


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_excluded(rel_posix: str, excludes: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_posix, pattern) for pattern in excludes)


def _prompt_block_line_numbers(lines: list[str]) -> set[int]:
    """Return 1-indexed line numbers inside Markdown copy-paste prompt fenced blocks."""
    prompt_lines: set[int] = set()
    in_fence = False
    fence_lang = ""
    buf_lines: list[tuple[int, str]] = []

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not in_fence:
            m = FENCE_OPEN_RE.match(stripped)
            if m:
                in_fence = True
                fence_lang = m.group(1).lower()
                buf_lines = []
        else:
            if stripped == "```":
                if fence_lang in PROMPT_FENCE_LANGS:
                    body = "\n".join(text for _, text in buf_lines)
                    is_diagram = (
                        "└──" in body
                        or "├──" in body
                        or ("L0 (" in body and "-> L1 (" in body and "-> L2 (" in body)
                    )
                    if not is_diagram:
                        prompt_lines.update(num for num, _ in buf_lines)
                in_fence = False
                fence_lang = ""
                buf_lines = []
            else:
                buf_lines.append((lineno, line))
    return prompt_lines


def scan_file(
    path: Path,
    root: Path | None = None,
    commands: frozenset[str] | None = None,
    surface: str = "auto",
) -> list[dict[str, Any]]:
    """Scan a single file under the Dual-Surface Slash Command Law."""
    if surface not in VALID_SURFACES:
        raise ValueError(
            f"Unsupported surface {surface!r}; expected one of {sorted(VALID_SURFACES)}"
        )
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    base_root = root if root is not None else REPO_ROOT
    if commands is not None:
        pattern = _compile_bare_slash_re(commands)
    elif base_root.resolve() != REPO_ROOT.resolve():
        pattern = _compile_bare_slash_re(_load_commands(base_root))
    else:
        pattern = BARE_SLASH_RE

    rel_path = _display_path(path, base_root)
    effective_surface = classify_surface(rel_path) if surface == "auto" else surface
    lines = source.splitlines()
    violations: list[dict[str, Any]] = []

    is_markdown = path.suffix.lower() == ".md"
    prompt_lines = _prompt_block_line_numbers(lines) if is_markdown else set()
    in_frontmatter = False

    for lineno, line in enumerate(lines, start=1):
        # Track YAML frontmatter at top of Markdown files.
        if is_markdown and lineno == 1 and line.strip() == "---":
            in_frontmatter = True
            continue
        if in_frontmatter:
            if line.strip() == "---":
                in_frontmatter = False
                continue
            if YAML_FRONTMATTER_NAME_RE.match(line):
                continue
            continue

        if ALLOW_RE.search(line):
            continue

        in_prompt_block = lineno in prompt_lines
        if effective_surface == "github_doc":
            if in_prompt_block:
                masked = _mask_safe_spans(line)
                for match in pattern.finditer(masked):
                    cmd = match.group("cmd")
                    violations.append(
                        {
                            "file": rel_path,
                            "line": lineno,
                            "column": match.start() + 1,
                            "surface": "github_doc",
                            "command": f"/{cmd}",
                            "suggested": f"[{cmd}](slashCommand;{cmd})",
                            "in_prompt_block": True,
                            "message": (
                                f"bare '/{cmd}' inside copy-paste prompt block should use "
                                f"canonical auto-invoke syntax '[{cmd}](slashCommand;{cmd})'"
                            ),
                        }
                    )
            else:
                for match in CANONICAL_LINK_RE.finditer(line):
                    cmd = match.group(2).strip().lstrip("/")
                    violations.append(
                        {
                            "file": rel_path,
                            "line": lineno,
                            "column": match.start() + 1,
                            "surface": "github_doc",
                            "command": match.group(0),
                            "suggested": f"/{cmd}",
                            "in_prompt_block": False,
                            "message": (
                                f"'{match.group(0)}' renders as a broken 404 link on GitHub; "
                                f"use clean '/{cmd}' outside copy-paste prompt blocks"
                            ),
                        }
                    )
            continue

        masked = _mask_safe_spans(line)
        for match in pattern.finditer(masked):
            cmd = match.group("cmd")
            violations.append(
                {
                    "file": rel_path,
                    "line": lineno,
                    "column": match.start() + 1,
                    "surface": "antigravity_internal",
                    "command": f"/{cmd}",
                    "suggested": f"[{cmd}](slashCommand;{cmd})",
                    "in_prompt_block": in_prompt_block,
                    "message": (
                        f"bare '/{cmd}' should use canonical syntax "
                        f"'[{cmd}](slashCommand;{cmd})'"
                    ),
                }
            )

    return violations


def _collect_default_files(root: Path) -> list[Path]:
    """Collect default repo scan targets when --paths is omitted."""
    files: list[Path] = []

    # GitHub human docs (README.md, llms.txt, and top-level docs/*.md)
    for rel in ("README.md", "llms.txt"):
        candidate = root / rel
        if candidate.is_file():
            files.append(candidate)

    docs_dir = root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(p for p in docs_dir.glob("*.md") if p.is_file()))

    # Antigravity-internal surfaces
    rules_agents = root / "rules" / "AGENTS.md"
    if rules_agents.is_file():
        files.append(rules_agents)

    skills_dir = root / "skills"
    if skills_dir.is_dir():
        files.extend(sorted(p for p in skills_dir.glob("*/SKILL.md") if p.is_file()))

    pcp_dir = root / "pcp"
    if pcp_dir.is_dir():
        files.extend(sorted(p for p in pcp_dir.rglob("*.md") if p.is_file()))

    bus_dir = root / "fractalpus" / "bus"
    if bus_dir.is_dir():
        files.extend(
            sorted(
                p
                for p in bus_dir.rglob("*.py")
                if p.is_file() and not any(part in SKIP_DIRS for part in p.parts)
            )
        )

    return files


def _collect_from_paths(raw_paths: list[str], root: Path) -> list[Path]:
    """Resolve user-supplied --paths (files or directories, relative to root or absolute)."""
    files: list[Path] = []
    for raw in raw_paths:
        target = Path(raw)
        if not target.is_absolute():
            candidate = root / raw
            if candidate.exists():
                target = candidate
        if not target.exists():
            continue
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for p in sorted(target.rglob("*")):
                if (
                    p.is_file()
                    and p.suffix.lower() in SCAN_SUFFIXES
                    and not any(part in SKIP_DIRS for part in p.parts)
                ):
                    files.append(p)
    return files


def _dedupe_and_filter(paths: list[Path], root: Path, excludes: list[str]) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        rel_posix = _display_path(path, root)
        if excludes and _is_excluded(rel_posix, excludes):
            continue
        result.append(path)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gate checking for non-invoking bare /command syntax in prompts, skills, bus, and pcp templates."
    )
    parser.add_argument(
        "--paths",
        nargs="+",
        default=None,
        help="Files or directories to scan (relative to --root or absolute). Defaults to full-repo scan.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root for resolving relative paths and reporting (default: repo root).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Glob pattern (repeatable) matched against repo-relative POSIX paths to exclude.",
    )
    parser.add_argument(
        "--prompt-blocks-only",
        action="store_true",
        help="Only report violations inside Markdown fenced copy-paste prompt blocks.",
    )
    parser.add_argument(
        "--surface",
        choices=("auto", "github_doc", "antigravity_internal"),
        default="auto",
        help="Surface enforcement mode (default: auto-classify by repo-relative path).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON receipt output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()
    excludes: list[str] = list(args.exclude or [])

    if args.paths:
        raw_files = _collect_from_paths(args.paths, root)
    else:
        raw_files = _collect_default_files(root)

    files = _dedupe_and_filter(raw_files, root, excludes)
    commands = _load_commands(root)
    violations: list[dict[str, Any]] = []
    for path in files:
        violations.extend(
            scan_file(path, root=root, commands=commands, surface=args.surface)
        )

    if args.prompt_blocks_only:
        violations = [v for v in violations if v.get("in_prompt_block")]

    receipt: dict[str, Any] = {
        "ok": len(violations) == 0,
        "root": root.as_posix(),
        "files_scanned": len(files),
        "violation_count": len(violations),
        "violations": violations,
    }

    if args.as_json:
        print(json.dumps(receipt, indent=2))
    elif violations:
        for v in violations:
            print(f"{v['file']}:{v['line']}:{v['column']}: {v['message']}")
        print(
            f"\nslash-command-syntax-gate: FAIL ({len(violations)} violation(s) "
            f"in {len(files)} file(s))"
        )
    else:
        print(f"slash-command-syntax-gate: OK ({len(files)} file(s) scanned)")

    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
