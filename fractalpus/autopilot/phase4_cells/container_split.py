"""Container splitting and declaration/member map extraction for phase4_cells."""

from __future__ import annotations

import ast
import re
from typing import Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    _SemanticSegment,
    _detect_lang,
)
from fractalpus.autopilot.phase4_cells.segmentation import (
    _norm_body,
    _segment_source,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import (
    _find_matching_delim,
    _strip_comments_and_strings,
)


def _extract_decl_map(rel_path: str, source: str) -> dict[str, str] | None:
    segs = _segment_source(rel_path, source)
    if segs is None:
        return None
    out: dict[str, str] = {}
    for seg in segs:
        if seg.kind == "decl":
            out[seg.key] = _norm_body(seg.text)
    return out


def _detect_member_indent(body_lines: Sequence[str], default: str = "    ") -> str:
    for line in body_lines:
        if line.strip():
            ws_len = len(line) - len(line.lstrip(" \t"))
            if ws_len > 0:
                return line[:ws_len]
    return default


def _split_py_class(text: str) -> tuple[str, list[_SemanticSegment], str] | None:
    """Split a Python class definition into ``(header, body_segments, indent)``."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.ClassDef):
        return None
    cls = tree.body[0]
    lines = text.splitlines()
    if not cls.body:
        return text, [], "    "
    first_stmt = cls.body[0]
    first_start = first_stmt.lineno
    if isinstance(first_stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and first_stmt.decorator_list:
        first_start = min(d.lineno for d in first_stmt.decorator_list)
    header = "\n".join(lines[: first_start - 1])
    body_lines = lines[first_start - 1 :]
    indent = _detect_member_indent(body_lines, "    ")

    segs: list[_SemanticSegment] = []
    other_idx = 0
    for idx, node in enumerate(cls.body):
        start_line = node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            start_line = min(d.lineno for d in node.decorator_list)
        end_line = node.end_lineno or node.lineno
        member_text = "\n".join(lines[start_line - 1 : end_line]).rstrip()
        if (
            idx == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            segs.append(_SemanticSegment("header", "__docstring__", member_text))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            segs.append(_SemanticSegment("decl", f"fn:{node.name}", member_text))
        elif isinstance(node, ast.ClassDef):
            segs.append(_SemanticSegment("decl", f"cls:{node.name}", member_text))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            segs.append(_SemanticSegment("decl", f"var:{node.targets[0].id}", member_text))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            segs.append(_SemanticSegment("decl", f"var:{node.target.id}", member_text))
        else:
            other_idx += 1
            segs.append(_SemanticSegment("other", f"other:{other_idx}", member_text))
    return header, segs, indent


def _detect_brace_container_mode(header: str, lang: str) -> tuple[str, str, str] | None:
    """Return ``(open_delim, close_delim, mode)`` if ``header`` is a mergeable container.

    ``mode`` is ``"comma"`` (comma-separated fields/variants) or ``"member"`` (lines/blocks).
    """
    # Strip leading attributes/decorators/comments to inspect the declaration keyword line
    decl_lines = [
        ln.strip()
        for ln in header.splitlines()
        if ln.strip()
        and not ln.strip().startswith(("//", "/*", "*", "#[", "#![", "@"))
    ]
    if not decl_lines:
        return None
    first = " ".join(decl_lines)
    if lang == "typescript":
        if re.search(r"\benum\s+[A-Za-z_$][A-Za-z0-9_$]*", first):
            return "{", "}", "comma"
        if re.search(r"\b(?:class|interface)\s+[A-Za-z_$][A-Za-z0-9_$]*", first):
            return "{", "}", "member"
    elif lang == "rust":
        if re.search(r"\b(?:struct|enum)\s+[A-Za-z_][A-Za-z0-9_]*", first):
            return "{", "}", "comma"
        if re.search(r"\b(?:impl|trait)\b", first):
            return "{", "}", "member"
    elif lang == "go":
        if re.search(r"\btype\s+[A-Za-z_][A-Za-z0-9_]*\s+(?:struct|interface)\b", first):
            return "{", "}", "member"
        if re.match(r"^(?:const|var)\s*\(", first):
            return "(", ")", "member"
    return None


def _split_brace_container(
    text: str, *, lang: str
) -> tuple[str, str, str, list[_SemanticSegment], str, str, bool] | None:
    """Split a brace/paren container into ``(header, open_d, close_d, members, indent, mode, trailing_comma)``."""
    stripped = _strip_comments_and_strings(text, lang=lang)
    # Find the opening delimiter matching the container kind
    first_brace = stripped.find("{")
    first_paren = stripped.find("(")
    # Check Go const/var block first
    probe_header = text[: first_paren + 1] if first_paren != -1 else text[: first_brace + 1] if first_brace != -1 else text
    info = _detect_brace_container_mode(probe_header, lang) if lang == "go" and first_paren != -1 and (first_brace == -1 or first_paren < first_brace) else None
    if info is None and first_brace != -1:
        info = _detect_brace_container_mode(text[:first_brace], lang)
    if info is None:
        return None
    open_d, close_d, mode = info
    open_pos = stripped.find(open_d)
    if open_pos == -1:
        return None
    close_pos = _find_matching_delim(stripped, open_pos, open_d, close_d)
    if close_pos == -1:
        return None

    header = text[:open_pos].rstrip()
    body = text[open_pos + 1 : close_pos]
    body_stripped = stripped[open_pos + 1 : close_pos]
    body_lines = body.splitlines()
    indent = _detect_member_indent(body_lines, "\t" if lang == "go" else "    ")

    segs: list[_SemanticSegment] = []
    other_idx = 0
    trailing_comma = False

    if mode == "comma":
        trailing_comma = body_stripped.rstrip().endswith(",")
        # Split body at top-level commas (respecting comments/strings/nesting)
        chunks: list[str] = []
        depth_b = depth_p = depth_s = depth_a = 0
        start = 0
        for idx, ch in enumerate(body_stripped):
            if ch == "{":
                depth_b += 1
            elif ch == "}":
                depth_b = max(0, depth_b - 1)
            elif ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif ch == "[":
                depth_s += 1
            elif ch == "]":
                depth_s = max(0, depth_s - 1)
            elif ch == "<":
                depth_a += 1
            elif ch == ">":
                depth_a = max(0, depth_a - 1)
            elif ch == "," and depth_b == 0 and depth_p == 0 and depth_s == 0 and depth_a == 0:
                piece = body[start:idx].strip("\r\n")
                if piece.strip():
                    chunks.append(piece.rstrip())
                start = idx + 1
        tail = body[start:].strip("\r\n")
        if tail.strip():
            chunks.append(tail.rstrip())

        for chunk in chunks:
            # Find first non-meta line to extract member key
            non_meta = [
                ln.strip()
                for ln in chunk.splitlines()
                if ln.strip()
                and not ln.strip().startswith(("//", "/*", "*", "#[", "#![", "@"))
            ]
            key: str | None = None
            if non_meta:
                head_ln = non_meta[0]
                m_rust_field = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\b", head_ln)
                if m_rust_field:
                    key = f"mem:{m_rust_field.group(1)}"
            if key:
                segs.append(_SemanticSegment("decl", key, chunk))
            else:
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", chunk))
    else:
        # "member" mode: line/block-delimited members (methods, fields, interface sigs, const/var entries)
        s_lines = body_stripped.splitlines()
        n = len(body_lines)
        i = 0

        def _deltas(idx: int) -> tuple[int, int, int]:
            cl = s_lines[idx] if idx < len(s_lines) else ""
            return (
                cl.count("{") - cl.count("}"),
                cl.count("(") - cl.count(")"),
                cl.count("[") - cl.count("]"),
            )

        def _is_meta(idx: int) -> tuple[bool, int]:
            st = body_lines[idx].strip()
            if not st:
                return False, idx
            if lang == "rust" and (st.startswith("#[") or st.startswith("#![") or st.startswith("///")):
                db, dp, ds = _deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if lang == "typescript":
                if st.startswith("@"):
                    db, dp, ds = _deltas(idx)
                    j = idx + 1
                    while j < n and (db > 0 or dp > 0 or ds > 0):
                        b2, p2, s2 = _deltas(j)
                        db += b2
                        dp += p2
                        ds += s2
                        j += 1
                    return True, j
                if st.startswith("/**"):
                    j = idx
                    while j < n and "*/" not in body_lines[j]:
                        j += 1
                    return True, min(j + 1, n)
                if st.startswith("//"):
                    return True, idx + 1
            if lang == "go" and st.startswith("//"):
                return True, idx + 1
            return False, idx

        while i < n:
            if not body_lines[i].strip():
                i += 1
                continue
            lead_lines: list[str] = []
            cur = i
            while cur < n:
                is_m, nxt = _is_meta(cur)
                if not is_m:
                    break
                lead_lines.extend(body_lines[cur:nxt])
                cur = nxt
            if lead_lines and (cur >= n or not body_lines[cur].strip()):
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", "\n".join(lead_lines).rstrip()))
                i = cur
                continue
            m_idx = cur if lead_lines else i
            m_line = body_lines[m_idx].strip()
            buf = [body_lines[m_idx]]
            db, dp, ds = _deltas(m_idx)
            j = m_idx + 1
            while j < n and (db > 0 or dp > 0 or ds > 0):
                buf.append(body_lines[j])
                b2, p2, s2 = _deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
            member_text = ("\n".join(lead_lines + buf)).rstrip()
            i = j

            key = None
            if lang == "rust":
                m_fn = re.match(
                    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*fn\s+([A-Za-z_][A-Za-z0-9_]*)\b",
                    m_line,
                )
                if m_fn:
                    key = f"fn:{m_fn.group(1)}"
                else:
                    m_it = re.match(
                        r"^(?:pub(?:\([^)]*\))?\s+)?(type|const)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
                        m_line,
                    )
                    if m_it:
                        key = f"{m_it.group(1)}:{m_it.group(2)}"
            elif lang == "typescript":
                if re.match(r"^(?:public\s+|private\s+|protected\s+)?constructor\s*\(", m_line):
                    key = "ctor:constructor"
                else:
                    m_ts = re.match(
                        r"^(?:public\s+|private\s+|protected\s+|static\s+|readonly\s+|async\s+|abstract\s+|override\s+|get\s+|set\s+)*"
                        r"([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:\??\s*[:=<\(])",
                        m_line,
                    )
                    if m_ts:
                        key = f"mem:{m_ts.group(1)}"
            elif lang == "go":
                m_go = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\b", m_line)
                if m_go:
                    key = f"mem:{m_go.group(1)}"

            if key:
                segs.append(_SemanticSegment("decl", key, member_text))
            else:
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", member_text))

    return header, open_d, close_d, segs, indent, mode, trailing_comma


def _extract_container_member_map(rel_path: str, key: str, text: str) -> dict[str, str] | None:
    """Extract normalized ``{member_key: member_body}`` inside a container decl."""
    lang = _detect_lang(rel_path)
    if lang == "python" and key.startswith("cls:"):
        sp = _split_py_class(text)
        if sp is None:
            return None
        return {s.key: _norm_body(s.text) for s in sp[1] if s.kind == "decl"}
    if lang in ("typescript", "rust", "go"):
        sp = _split_brace_container(text, lang=lang)
        if sp is None:
            return None
        return {s.key: _norm_body(s.text) for s in sp[3] if s.kind == "decl"}
    return None


__all__ = [
    "_detect_brace_container_mode",
    "_detect_member_indent",
    "_extract_container_member_map",
    "_extract_decl_map",
    "_split_brace_container",
    "_split_py_class",
]
