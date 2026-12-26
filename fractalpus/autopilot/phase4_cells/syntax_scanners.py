"""Lexical delimiter, comment/string stripping, conflict-marker, and comma-splitting scanners."""

from __future__ import annotations

from fractalpus.autopilot.phase4_cells._shared import (
    SemanticViolation,
    _CONFLICT_MARKER_RE,
)


def _check_conflict_markers(rel_path: str, source: str) -> list[SemanticViolation]:
    violations: list[SemanticViolation] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        if _CONFLICT_MARKER_RE.match(line):
            violations.append(
                SemanticViolation(
                    stage="ast_parse",
                    severity="ERROR",
                    file_path=rel_path,
                    symbol=None,
                    message=f"Leftover git conflict marker at line {lineno}: {line.strip()[:40]}",
                    line=lineno,
                )
            )
            break
    return violations


def _strip_comments_and_strings(source: str, *, lang: str) -> str:
    """Replace comments and string literal contents with spaces while preserving length and newlines."""
    out: list[str] = []
    n = len(source)
    i = 0
    while i < n:
        ch = source[i]
        # Line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i)
            if nl == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (nl - i))
            i = nl
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                chunk = source[i:]
                out.append("".join("\n" if c == "\n" else " " for c in chunk))
                break
            chunk = source[i : end + 2]
            out.append("".join("\n" if c == "\n" else " " for c in chunk))
            i = end + 2
            continue
        # String literals
        if ch in ('"', "`") or (ch == "'" and lang in ("typescript", "go")):
            quote = ch
            out.append(quote)
            i += 1
            while i < n:
                c = source[i]
                if c == "\n":
                    out.append("\n")
                    i += 1
                    if quote != "`":
                        break
                    continue
                if c == "\\" and quote != "`" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append(" ")
                i += 1
            continue
        # Rust char literal vs lifetime
        if ch == "'" and lang == "rust":
            if i + 2 < n and source[i + 1] == "\\" and i + 3 < n and source[i + 3] == "'":
                out.append("'  '")
                i += 4
                continue
            if i + 2 < n and source[i + 1] != "\n" and source[i + 2] == "'":
                out.append("' '")
                i += 3
                continue
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_matching_delim(
    stripped_source: str, open_pos: int, open_ch: str, close_ch: str
) -> int:
    """Return index of matching ``close_ch`` for ``open_ch`` at ``open_pos``, or -1."""
    depth = 0
    n = len(stripped_source)
    for i in range(open_pos, n):
        c = stripped_source[i]
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _scan_balanced_delimiters(rel_path: str, source: str, *, lang: str) -> list[SemanticViolation]:
    """Lexical syntax & balanced delimiter check for TS/JS, Rust, and Go."""
    stack: list[tuple[str, int]] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closers = {")": "(", "]": "[", "}": "{"}
    n = len(source)
    i = 0
    line = 1
    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        # Line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i)
            if nl == -1:
                break
            i = nl
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unterminated block comment starting at line {line}",
                        line=line,
                    )
                ]
            line += source[i : end + 2].count("\n")
            i = end + 2
            continue
        # String literals
        if ch in ('"', "`") or (ch == "'" and lang in ("typescript", "go")):
            quote = ch
            start_line = line
            i += 1
            closed = False
            while i < n:
                c = source[i]
                if c == "\n":
                    line += 1
                    if quote != "`":
                        break
                if c == "\\" and quote != "`":
                    i += 2
                    continue
                if c == quote:
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unterminated string literal ({quote}) starting at line {start_line}",
                        line=start_line,
                    )
                ]
            continue
        # Rust char literal vs lifetime ('a vs 'a')
        if ch == "'" and lang == "rust":
            # Check char literal like 'x' or '\n'
            if i + 2 < n and source[i + 1] == "\\" and i + 3 < n and source[i + 3] == "'":
                i += 4
                continue
            if i + 2 < n and source[i + 1] != "\n" and source[i + 2] == "'":
                i += 3
                continue
            i += 1
            continue
        if ch in pairs:
            stack.append((ch, line))
        elif ch in closers:
            if not stack or stack[-1][0] != closers[ch]:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unmatched closing delimiter '{ch}' at line {line}",
                        line=line,
                    )
                ]
            stack.pop()
        i += 1

    if stack:
        open_ch, open_line = stack[-1]
        return [
            SemanticViolation(
                stage="ast_parse",
                severity="ERROR",
                file_path=rel_path,
                symbol=None,
                message=f"Unclosed delimiter '{open_ch}' opened at line {open_line}",
                line=open_line,
            )
        ]
    return []


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(text):
                i += 1
                buf.append(text[i])
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            buf.append(ch)
        elif ch in "([{<":
            depth += 1
            buf.append(ch)
        elif ch in ")]}>":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


__all__ = [
    "_check_conflict_markers",
    "_find_matching_delim",
    "_scan_balanced_delimiters",
    "_split_top_level_commas",
    "_strip_comments_and_strings",
]
