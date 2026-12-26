"""Source segmentation helpers for Phase 4 semantic merge and gating."""

from __future__ import annotations

import ast
import re

from fractalpus.autopilot.phase4_cells._shared import (
    _GO_FUNC_DECL_RE,
    _GO_METHOD_DECL_RE,
    _GO_PKG_RE,
    _GO_TYPE_DECL_RE,
    _GO_VAR_CONST_RE,
    _RS_FN_DECL_RE,
    _RS_ITEM_DECL_RE,
    _RS_USE_START_RE,
    _TS_CLASS_DECL_RE,
    _TS_FUNC_DECL_RE,
    _TS_TYPE_DECL_RE,
    _TS_VAR_DECL_RE,
    _SemanticSegment,
    _detect_lang,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import (
    _scan_balanced_delimiters,
    _strip_comments_and_strings,
)


def _segment_python(source: str) -> list[_SemanticSegment] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lines = source.splitlines(keepends=True)
    segments: list[_SemanticSegment] = []
    other_idx = 0
    for idx, node in enumerate(tree.body):
        start_line = node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            start_line = min(d.lineno for d in node.decorator_list)
        end_line = node.end_lineno or node.lineno
        text = "".join(lines[start_line - 1 : end_line]).rstrip("\r\n")
        if (
            idx == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            segments.append(_SemanticSegment("header", "__docstring__", text))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            segments.append(_SemanticSegment("decl", f"fn:{node.name}", text))
        elif isinstance(node, ast.ClassDef):
            segments.append(_SemanticSegment("decl", f"cls:{node.name}", text))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            segments.append(_SemanticSegment("decl", f"var:{node.targets[0].id}", text))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            segments.append(_SemanticSegment("decl", f"var:{node.target.id}", text))
        else:
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", text))
    return segments


def _norm_rs_impl_key(header_line: str) -> str | None:
    """Normalize a Rust ``impl ...`` header line into ``impl:<target>``."""
    s = header_line.strip()
    if s.startswith("unsafe "):
        s = s[len("unsafe ") :].strip()
    if not re.match(r"^impl(?:\s*<|\s+)", s):
        return None
    rest = s[len("impl") :].strip()
    # Strip optional leading generic param list `impl<T: Clone>`
    if rest.startswith("<"):
        depth = 0
        end_idx = -1
        for idx, ch in enumerate(rest):
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        if end_idx != -1:
            rest = rest[end_idx + 1 :].strip()
    # Truncate at `{` or ` where `
    brace_idx = rest.find("{")
    if brace_idx != -1:
        rest = rest[:brace_idx].strip()
    where_m = re.search(r"\bwhere\b", rest)
    if where_m:
        rest = rest[: where_m.start()].strip()
    rest = re.sub(r"\s+", " ", rest)
    return f"impl:{rest}" if rest else None


def _extract_go_receiver_type(recv: str) -> str:
    """Extract normalized receiver type name from Go method receiver spec."""
    tokens = recv.strip().split()
    if not tokens:
        return ""
    type_tok = tokens[-1].lstrip("*")
    # Strip generic type params like `Set[T]`
    bracket_idx = type_tok.find("[")
    if bracket_idx != -1:
        type_tok = type_tok[:bracket_idx]
    return type_tok.strip()


def _segment_brace_lang(source: str, *, lang: str) -> list[_SemanticSegment]:
    """Segment TS/JS, Rust, or Go into top-level imports and named declarations."""
    lines = source.splitlines()
    stripped_full = _strip_comments_and_strings(source, lang=lang)
    stripped_lines = stripped_full.splitlines()
    segments: list[_SemanticSegment] = []
    i = 0
    n = len(lines)
    other_idx = 0

    def _line_deltas(idx: int) -> tuple[int, int, int]:
        cl = stripped_lines[idx] if idx < len(stripped_lines) else ""
        return (
            cl.count("{") - cl.count("}"),
            cl.count("(") - cl.count(")"),
            cl.count("[") - cl.count("]"),
        )

    def _collect_block(start: int, *, wait_semicolon: bool = False) -> tuple[str, int]:
        buf = [lines[start]]
        db, dp, ds = _line_deltas(start)
        j = start + 1
        while j < n:
            if db > 0 or dp > 0 or ds > 0:
                buf.append(lines[j])
                b2, p2, s2 = _line_deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
                continue
            if wait_semicolon and not stripped_lines[j - 1].rstrip().endswith(";"):
                buf.append(lines[j])
                b2, p2, s2 = _line_deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
                continue
            break
        return "\n".join(buf), j

    def _is_leading_meta(idx: int) -> tuple[bool, int]:
        """If ``lines[idx]`` starts an attribute/decorator/doc-comment, return (True, next_idx)."""
        st = lines[idx].strip()
        if not st:
            return False, idx
        if lang == "rust":
            if st.startswith("#[") or st.startswith("#!["):
                db, dp, ds = _line_deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _line_deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if st.startswith("///") or st.startswith("//!"):
                return True, idx + 1
        elif lang == "typescript":
            if st.startswith("@"):
                db, dp, ds = _line_deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _line_deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if st.startswith("/**"):
                j = idx
                while j < n and "*/" not in lines[j]:
                    j += 1
                return True, min(j + 1, n)
            if st.startswith("//"):
                return True, idx + 1
        elif lang == "go":
            if st.startswith("//"):
                return True, idx + 1
        return False, idx

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Go package header
        if lang == "go" and _GO_PKG_RE.match(line):
            segments.append(_SemanticSegment("header", "go:package", line))
            i += 1
            continue

        # Collect contiguous leading attributes / decorators / doc-comments
        lead_lines: list[str] = []
        cursor = i
        while cursor < n:
            is_meta, nxt = _is_leading_meta(cursor)
            if not is_meta:
                break
            lead_lines.extend(lines[cursor:nxt])
            cursor = nxt

        # If leading metadata is followed by EOF or blank line, emit as 'other'
        if lead_lines and (cursor >= n or not lines[cursor].strip()):
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", "\n".join(lead_lines)))
            i = cursor
            continue

        decl_idx = cursor if lead_lines else i
        decl_line = lines[decl_idx]
        decl_stripped = decl_line.strip()

        # Imports (without attached leading attributes/doc-comments, or keep separate)
        if not lead_lines:
            if lang == "typescript" and (
                decl_stripped.startswith("import ") or decl_stripped.startswith("import{")
            ):
                # Multi-line import ends at semicolon or closing line with `from '...'`
                text, i = _collect_block(decl_idx, wait_semicolon=False)
                # If `from` wasn't seen yet and not a bare side-effect import, keep reading
                cl_joined = text
                while i < n and not re.search(r"""\bfrom\s+['"][^'"]+['"]""", cl_joined) and not re.match(r"""^import\s+['"][^'"]+['"]""", decl_stripped):
                    if cl_joined.rstrip().endswith(";"):
                        break
                    text += "\n" + lines[i]
                    cl_joined = text
                    i += 1
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue
            if lang == "rust" and _RS_USE_START_RE.match(decl_line):
                text, i = _collect_block(decl_idx, wait_semicolon=True)
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue
            if lang == "go" and decl_stripped.startswith("import "):
                text, i = _collect_block(decl_idx)
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue

        # Named declarations
        key: str | None = None
        if lang == "typescript":
            m = (
                _TS_FUNC_DECL_RE.match(decl_line)
                or _TS_CLASS_DECL_RE.match(decl_line)
                or _TS_VAR_DECL_RE.match(decl_line)
                or _TS_TYPE_DECL_RE.match(decl_line)
            )
            if m:
                key = f"decl:{m.group(1)}"
        elif lang == "rust":
            m_fn = _RS_FN_DECL_RE.match(decl_line)
            if m_fn:
                key = f"fn:{m_fn.group(1)}"
            else:
                m_it = _RS_ITEM_DECL_RE.match(decl_line)
                if m_it:
                    key = f"{m_it.group(1)}:{m_it.group(2)}"
                else:
                    impl_key = _norm_rs_impl_key(decl_line)
                    if impl_key:
                        key = impl_key
        elif lang == "go":
            m_fn = _GO_FUNC_DECL_RE.match(decl_line)
            if m_fn:
                key = f"fn:{m_fn.group(1)}"
            else:
                m_meth = _GO_METHOD_DECL_RE.match(decl_line)
                if m_meth:
                    recv_type = _extract_go_receiver_type(m_meth.group(1))
                    mname = m_meth.group(2)
                    key = f"meth:{recv_type}.{mname}" if recv_type else f"meth:{mname}"
                else:
                    m_ty = _GO_TYPE_DECL_RE.match(decl_line)
                    if m_ty:
                        key = f"decl:{m_ty.group(1)}"
                    else:
                        m_vc_blk = re.match(r"^(const|var)\s*\(", decl_stripped)
                        if m_vc_blk:
                            key = f"{m_vc_blk.group(1)}:block"
                        else:
                            m_vc = _GO_VAR_CONST_RE.match(decl_line)
                            if m_vc:
                                key = f"decl:{m_vc.group(1)}"

        # Disambiguate Rust impl blocks if a second impl appears later? No, keep key so 3-way merge matches same impl.
        # Disambiguate Go const/var blocks if multiple exist in same file.
        if lang == "go" and key in ("const:block", "var:block"):
            existing_count = sum(1 for s in segments if s.key.startswith(key))
            if existing_count > 0:
                key = f"{key}:{existing_count + 1}"

        # Collect declaration body
        decl_text, next_i = _collect_block(decl_idx)
        full_text = ("\n".join(lead_lines) + "\n" + decl_text) if lead_lines else decl_text
        i = next_i
        if key:
            segments.append(_SemanticSegment("decl", key, full_text))
        else:
            # If lead_lines were followed by something non-declaration (e.g. a Rust use), still check
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", full_text))

    return segments


def _segment_source(rel_path: str, source: str) -> list[_SemanticSegment] | None:
    lang = _detect_lang(rel_path)
    if lang == "python":
        return _segment_python(source)
    if lang in ("typescript", "rust", "go"):
        if _scan_balanced_delimiters(rel_path, source, lang=lang):
            return None
        return _segment_brace_lang(source, lang=lang)
    return None


def _norm_body(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


__all__ = [
    "_extract_go_receiver_type",
    "_norm_body",
    "_norm_rs_impl_key",
    "_segment_brace_lang",
    "_segment_python",
    "_segment_source",
]
