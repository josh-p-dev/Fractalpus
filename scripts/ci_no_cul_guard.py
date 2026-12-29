#!/usr/bin/env python3
"""CI guard ensuring zero stray legacy `cul` naming leaks in user-facing surfaces.

Scans (case-insensitive ``\\bcul\\b``):
  - ``skills/``: text files (``.md``, ``.json``, ``.yaml``, ``.yml``, ``.txt``).
  - ``docs/``: text files (``.md``, ``.json``, ``.yaml``, ``.yml``, ``.txt``,
    ``.html``, ``.mjs``, ``.js``, ``.ts``), excluding ``docs/archive/`` and
    ``docs/ghost-hands/fixtures/``.
  - ``fractalpus/commands/``: Python AST inspection of docstrings,
    ``CommandSpec(...)`` string literals, ``add_parser(...)`` /
    ``add_argument(...)`` string literals, ``print(...)`` string literals,
    and ``lines.append(...)`` string literals. Internal config fallbacks such
    as ``loaded.get("cul")`` are ignored.

Usage:
    python -B scripts/ci_no_cul_guard.py [--repo-root PATH] [--json]
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

CUL_PATTERN = re.compile(r"\bcul\b", re.IGNORECASE)
IMMUTABLE_ARCHIVE_PATH_RE = re.compile(r"archive/research/cul/", re.IGNORECASE)

SKILLS_EXTS = {".md", ".json", ".yaml", ".yml", ".txt"}
DOCS_EXTS = {".md", ".json", ".yaml", ".yml", ".txt", ".html", ".mjs", ".js", ".ts"}
DOCS_EXCLUDED_PREFIXES = (
    ("docs", "archive"),
    ("docs", "ghost-hands", "fixtures"),
)

COMMAND_SPEC_KEYWORDS = {"name", "help", "aliases", "description", "epilog", "summary"}
PARSER_KEYWORDS = {"help", "description", "epilog", "title"}


def _iter_strings(node: ast.AST) -> Iterable[tuple[int, str]]:
    """Yield (lineno, text) for string literal constants inside ``node``."""
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield (getattr(child, "lineno", getattr(node, "lineno", 1)), child.value)


def _call_name(call: ast.Call) -> tuple[str | None, str | None]:
    """Return ``(receiver_name, attr_or_func_name)`` for a Call node."""
    func = call.func
    if isinstance(func, ast.Name):
        return (None, func.id)
    if isinstance(func, ast.Attribute):
        receiver = func.value.id if isinstance(func.value, ast.Name) else None
        return (receiver, func.attr)
    return (None, None)


def _record_match(
    violations: list[dict[str, object]],
    rel_path: str,
    lineno: int,
    text: str,
    source: str,
) -> None:
    if not CUL_PATTERN.search(IMMUTABLE_ARCHIVE_PATH_RE.sub("", text)):
        return
    snippet = " ".join(text.strip().splitlines())
    if len(snippet) > 120:
        snippet = snippet[:117] + "..."
    violations.append(
        {
            "path": rel_path,
            "line": lineno,
            "source": source,
            "snippet": snippet,
        }
    )


def _scan_text_file(
    path: Path,
    repo_root: Path,
    source: str,
    violations: list[dict[str, object]],
) -> None:
    rel_path = path.relative_to(repo_root).as_posix()
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for lineno, line in enumerate(content.splitlines(), start=1):
        _record_match(violations, rel_path, lineno, line, source)


def _is_excluded_doc(path: Path, repo_root: Path) -> bool:
    parts = path.relative_to(repo_root).parts
    return any(parts[: len(prefix)] == prefix for prefix in DOCS_EXCLUDED_PREFIXES)


def _docstring_node(body: list[ast.stmt]) -> ast.Constant | None:
    if not body:
        return None
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return first.value
    return None


def _scan_commands_py(
    path: Path,
    repo_root: Path,
    violations: list[dict[str, object]],
) -> None:
    rel_path = path.relative_to(repo_root).as_posix()
    try:
        source_text = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source_text, filename=rel_path)
    except (OSError, SyntaxError):
        return

    # 1. Module, class, and function docstrings.
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc_node = _docstring_node(node.body)
            if doc_node is not None and isinstance(doc_node.value, str):
                for offset, line in enumerate(doc_node.value.splitlines()):
                    _record_match(
                        violations,
                        rel_path,
                        doc_node.lineno + offset,
                        line,
                        "commands:docstring",
                    )

    # 2. User-facing call arguments: CommandSpec, add_parser, add_argument,
    #    print, and lines.append. Dict/config lookups like .get("cul") are not
    #    inspected and therefore never trigger false positives.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        receiver, name = _call_name(node)

        if name == "CommandSpec":
            for kw in node.keywords:
                if kw.arg is None or kw.arg in COMMAND_SPEC_KEYWORDS:
                    for lineno, text in _iter_strings(kw.value):
                        _record_match(violations, rel_path, lineno, text, "commands:CommandSpec")
            for arg in node.args:
                for lineno, text in _iter_strings(arg):
                    _record_match(violations, rel_path, lineno, text, "commands:CommandSpec")
        elif name in {"add_parser", "add_argument"}:
            for kw in node.keywords:
                if kw.arg in PARSER_KEYWORDS:
                    for lineno, text in _iter_strings(kw.value):
                        _record_match(violations, rel_path, lineno, text, f"commands:{name}")
        elif name == "print" and receiver is None:
            for arg in node.args:
                for lineno, text in _iter_strings(arg):
                    _record_match(violations, rel_path, lineno, text, "commands:print")
        elif name == "append" and receiver == "lines":
            for arg in node.args:
                for lineno, text in _iter_strings(arg):
                    _record_match(violations, rel_path, lineno, text, "commands:lines.append")


def scan_repo(repo_root: Path) -> list[dict[str, object]]:
    violations: list[dict[str, object]] = []

    skills_dir = repo_root / "skills"
    if skills_dir.is_dir():
        for path in sorted(skills_dir.rglob("*")):
            if path.is_file() and path.suffix.lower() in SKILLS_EXTS:
                _scan_text_file(path, repo_root, "skills", violations)

    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        for path in sorted(docs_dir.rglob("*")):
            if (
                path.is_file()
                and path.suffix.lower() in DOCS_EXTS
                and not _is_excluded_doc(path, repo_root)
            ):
                _scan_text_file(path, repo_root, "docs", violations)

    commands_dir = repo_root / "fractalpus" / "commands"
    if commands_dir.is_dir():
        for path in sorted(commands_dir.rglob("*.py")):
            if path.is_file():
                _scan_commands_py(path, repo_root, violations)

    violations.sort(key=lambda v: (str(v["path"]), int(v["line"])))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail on legacy `cul` naming leaks in skills/, docs/, and fractalpus/commands/.",
    )
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parent.parent),
        help="Repository root to scan (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit violations as a JSON array.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    violations = scan_repo(repo_root)

    if args.as_json:
        print(json.dumps(violations, indent=2))
    else:
        for v in violations:
            print(f"{v['path']}:{v['line']}: {v['snippet']}")

    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
