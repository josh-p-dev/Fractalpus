#!/usr/bin/env python3
"""Parse pytest/CI logs and emit a deterministic failure reproduction draft."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

MAX_HINTS_PER_FAILURE = 5

_FAILED_RE = re.compile(r"^\s*FAILED\s+(\S+)(?:\s+-\s+(.*?))?\s*$")
_SECTION_HEADER_RE = re.compile(r"^\s*_{3,}\s+(.+?)\s+_{3,}\s*$")
_BANNER_RE = re.compile(r"^\s*={3,}\s+.+?\s+={3,}\s*$")
_E_LINE_RE = re.compile(r"^\s*E\s+(.+?)\s*$")
_ERROR_LINE_RE = re.compile(
    r"^\s*((?:AssertionError|ValueError|TypeError|KeyError|IndexError|"
    r"RuntimeError|AttributeError|ImportError|ModuleNotFoundError|"
    r"FileNotFoundError|OSError|PermissionError|TimeoutError|"
    r"ZeroDivisionError|StopIteration|NameError|SyntaxError|Exception)"
    r":\s*.+?)\s*$"
)


def _extract_sections(text: str) -> dict[str, list[str]]:
    """Extract concise hint lines keyed by pytest failure section header."""
    sections: dict[str, list[str]] = {}
    current_name: str | None = None
    current_hints: list[str] = []

    def _flush() -> None:
        if current_name is not None and current_hints:
            existing = sections.setdefault(current_name, [])
            for hint in current_hints:
                if hint not in existing and len(existing) < MAX_HINTS_PER_FAILURE:
                    existing.append(hint)

    for raw_line in text.splitlines():
        header_match = _SECTION_HEADER_RE.match(raw_line)
        if header_match:
            _flush()
            current_name = header_match.group(1).strip()
            current_hints = []
            continue

        if _BANNER_RE.match(raw_line):
            _flush()
            current_name = None
            current_hints = []
            continue

        if current_name is None or len(current_hints) >= MAX_HINTS_PER_FAILURE:
            continue

        e_match = _E_LINE_RE.match(raw_line)
        if e_match:
            hint = e_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)
            continue

        err_match = _ERROR_LINE_RE.match(raw_line)
        if err_match:
            hint = err_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)

    _flush()
    return sections


def _match_hints(nodeid: str, sections: dict[str, list[str]]) -> list[str]:
    """Match pytest failure section hints to a nodeid."""
    if not sections:
        return []

    parts = nodeid.split("::")
    test_parts = parts[1:] if len(parts) > 1 else parts
    candidates: list[str] = []
    if test_parts:
        joined = ".".join(test_parts)
        candidates.append(joined)
        last = test_parts[-1]
        if last not in candidates:
            candidates.append(last)
        base = last.split("[", 1)[0]
        if base not in candidates:
            candidates.append(base)
        joined_base = joined.split("[", 1)[0]
        if joined_base not in candidates:
            candidates.append(joined_base)

    for candidate in candidates:
        if candidate in sections:
            return list(sections[candidate][:MAX_HINTS_PER_FAILURE])

    for candidate in candidates:
        for header, hints in sections.items():
            if header.endswith(f".{candidate}") or header.startswith(f"{candidate}["):
                return list(hints[:MAX_HINTS_PER_FAILURE])

    return []


def build_draft(text: str) -> dict[str, Any]:
    """Build a deterministic CI failure reproduction draft from log text."""
    seen: dict[str, str] = {}
    order: list[str] = []

    for raw_line in text.splitlines():
        match = _FAILED_RE.match(raw_line)
        if not match:
            continue
        nodeid = match.group(1).strip()
        summary = (match.group(2) or "").strip()
        if nodeid not in seen:
            seen[nodeid] = summary
            order.append(nodeid)
        elif not seen[nodeid] and summary:
            seen[nodeid] = summary

    sections = _extract_sections(text)
    failures: list[dict[str, Any]] = []
    for nodeid in order:
        failures.append(
            {
                "nodeid": nodeid,
                "summary": seen[nodeid],
                "hints": _match_hints(nodeid, sections),
                "repro_command": f"pytest {nodeid} -q",
            }
        )

    count = len(order)
    if count == 0:
        title = "No CI test failures detected"
        repro_command = ""
    elif count == 1:
        title = f"CI failure: {order[0]}"
        repro_command = f"pytest {order[0]} -q"
    else:
        title = f"CI failures ({count}): {order[0]} (+{count - 1} more)"
        repro_command = f"pytest {' '.join(order)} -q"

    return {
        "title": title,
        "failure_count": count,
        "nodeids": order,
        "failures": failures,
        "repro_command": repro_command,
    }


def render_markdown(draft: dict[str, Any]) -> str:
    """Render a draft dictionary as Markdown."""
    lines: list[str] = [f"# {draft['title']}", ""]

    if draft["failure_count"] == 0:
        lines.append("No `FAILED` test lines were found in the provided log.")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "## Repro Command",
            "",
            "```bash",
            draft["repro_command"],
            "```",
            "",
            "## Failures",
            "",
        ]
    )

    for failure in draft["failures"]:
        lines.append(f"### `{failure['nodeid']}`")
        lines.append("")
        if failure["summary"]:
            lines.append(f"- **Summary:** {failure['summary']}")
        lines.append(f"- **Repro:** `{failure['repro_command']}`")
        hints = failure["hints"]
        if hints:
            lines.append("- **Hints:**")
            for hint in hints:
                lines.append(f"  - `{hint}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _read_input(input_path: str | None) -> str:
    if input_path is None or input_path == "-":
        return sys.stdin.read()
    return Path(input_path).read_text(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse pytest/CI logs and emit a deterministic reproduction draft."
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        default=None,
        help="Path to CI/pytest log file (omit or pass '-' to read stdin).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "md"),
        default="md",
        help="Output format (default: md).",
    )
    args = parser.parse_args(argv)

    text = _read_input(args.input_path)
    draft = build_draft(text)

    if args.output_format == "json":
        sys.stdout.write(json.dumps(draft, indent=2) + "\n")
    else:
        sys.stdout.write(render_markdown(draft))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
