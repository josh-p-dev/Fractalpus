"""Chief-of-Staff PowerShell expression tokenizer and condition/RHS validator."""

from __future__ import annotations

import re

from ._cos_ps_lexer import (
    _COS_ASSIGN_RE,
    _COS_COMP_OPS,
    _COS_IDENT_RE,
    _COS_LOGIC_OPS,
    _COS_MAX_WRAPPER_DEPTH,
    _COS_NUM_ATOM_RE,
    _COS_PS_VAR_ATOM_RE,
    _extract_balanced_block,
    _has_cos_unsafe_syntax,
    _split_cos_segments,
)


def _split_top_level_by_char(text: str, sep: str) -> list[str] | None:
    """Split `text` on `sep` at quote/paren/brace depth 0, or None on imbalance."""
    parts: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0
    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
        elif ch == sep and paren_depth == 0 and brace_depth == 0:
            parts.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    parts.append("".join(buf).strip())
    return parts


def _split_top_level_logic_ops(expr: str) -> list[str] | None:
    """Split a PowerShell condition expression on top-level `-and`/`-or`/`-xor`."""
    parts: list[str] = []
    buf: list[str] = []
    n = len(expr)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0
    while i < n:
        ch = expr[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                buf.append(ch)
                buf.append(expr[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(expr[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
        elif ch == "-" and paren_depth == 0 and brace_depth == 0:
            prev_ok = i == 0 or expr[i - 1].isspace() or expr[i - 1] == ")"
            if prev_ok:
                m = re.match(r"^-(?:and|or|xor)(?=\s|\(|$)", expr[i:], re.IGNORECASE)
                if m:
                    parts.append("".join(buf).strip())
                    buf.clear()
                    i += m.end()
                    continue
        buf.append(ch)
        i += 1
    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    parts.append("".join(buf).strip())
    return parts


def _is_safe_ps_quoted_literal(tok: str) -> bool:
    """Return True if `tok` is a single balanced quoted string literal without `$(` subshells."""
    if len(tok) < 2:
        return False
    quote = tok[0]
    if quote == "'":
        if tok[-1] != "'":
            return False
        i = 1
        while i < len(tok) - 1:
            if tok[i] == "'":
                if i + 1 < len(tok) - 1 and tok[i + 1] == "'":
                    i += 2
                    continue
                return False
            i += 1
        return True
    if quote == '"':
        if tok[-1] != '"':
            return False
        i = 1
        while i < len(tok) - 1:
            if tok[i] in ("`", "\\") and i + 1 < len(tok) - 1:
                i += 2
                continue
            if tok[i] == "$" and i + 1 < len(tok) and tok[i + 1] == "(":
                return False
            if tok[i] == '"':
                return False
            i += 1
        return True
    return False


def _is_safe_ps_atom(tok: str, depth: int) -> bool:
    """Return True if `tok` is a safe PowerShell value atom (var, literal, array, or safe sub-expr)."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = tok.strip()
    if not s:
        return False
    if _COS_PS_VAR_ATOM_RE.match(s) or _COS_NUM_ATOM_RE.match(s):
        return True
    if _is_safe_ps_quoted_literal(s):
        return True
    if s.startswith("@("):
        blk = _extract_balanced_block(s, 1, "(", ")")
        if blk is None or s[blk[1] :].strip():
            return False
        inner = blk[0].strip()
        if not inner:
            return True
        items = _split_top_level_by_char(inner, ",")
        if items is None:
            return False
        return all(_is_safe_ps_atom(item, depth + 1) for item in items if item)
    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            return _is_safe_cos_condition(blk[0], depth + 1)
    return False


def _tokenize_ps_expr(expr: str) -> list[str] | None:
    """Tokenize a simple PowerShell expression keeping quotes, `(...)`, and `@(...)` grouped."""
    tokens: list[str] = []
    n = len(expr)
    i = 0
    while i < n:
        while i < n and expr[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        ch = expr[i]
        if ch == "'":
            i += 1
            while i < n:
                if expr[i] == "'":
                    if i + 1 < n and expr[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                return None
            tokens.append(expr[start:i])
            continue
        if ch == '"':
            i += 1
            while i < n:
                if expr[i] in ("`", "\\") and i + 1 < n:
                    i += 2
                    continue
                if expr[i] == '"':
                    i += 1
                    break
                i += 1
            else:
                return None
            tokens.append(expr[start:i])
            continue
        if ch == "@" and i + 1 < n and expr[i + 1] == "(":
            blk = _extract_balanced_block(expr, i + 1, "(", ")")
            if blk is None:
                return None
            tokens.append(expr[start : blk[1]])
            i = blk[1]
            continue
        if ch == "(":
            blk = _extract_balanced_block(expr, i, "(", ")")
            if blk is None:
                return None
            tokens.append(expr[start : blk[1]])
            i = blk[1]
            continue
        if ch in ("{", "}", ";", "|"):
            return None
        while i < n and not expr[i].isspace() and expr[i] not in ("(", ")", "{", "}", ";", "|", "'", '"'):
            i += 1
        tokens.append(expr[start:i])
    return tokens


def _is_safe_cos_condition(expr: str, depth: int) -> bool:
    """Validate a PowerShell `if`/`elseif`/`Where-Object` condition expression fail-closed."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = expr.strip()
    if not s or _has_cos_unsafe_syntax(s):
        return False
    # Reject top-level command separators inside conditions.
    top_parts = _split_cos_segments(s)
    if top_parts is None or len(top_parts) != 1:
        return False
    logic_parts = _split_top_level_logic_ops(s)
    if logic_parts is None:
        return False
    if len(logic_parts) > 1:
        if any(not p for p in logic_parts):
            return False
        return all(_is_safe_cos_condition(p, depth + 1) for p in logic_parts)

    m_not = re.match(r"^(?:-not(?=\s|\()|!)\s*(.+)$", s, re.IGNORECASE | re.DOTALL)
    if m_not:
        return _is_safe_cos_condition(m_not.group(1), depth + 1)

    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            return _is_safe_cos_condition(blk[0], depth + 1)

    tokens = _tokenize_ps_expr(s)
    if tokens:
        if len(tokens) == 1 and _is_safe_ps_atom(tokens[0], depth + 1):
            return True
        if (
            len(tokens) == 3
            and _is_safe_ps_atom(tokens[0], depth + 1)
            and tokens[1].lower() in _COS_COMP_OPS
            and _is_safe_ps_atom(tokens[2], depth + 1)
        ):
            return True

    # Fallback: allow a single non-assignment exempt CoS command (e.g. `Test-Path $wt`).
    if _COS_ASSIGN_RE.match(s):
        return False
    if any(ch in s for ch in ("{", "}")):
        return False
    from .cos_ops import _is_exempt_cos_ops_cmd

    return _is_exempt_cos_ops_cmd(s, _depth=depth + 1)


def _is_safe_cos_assignment_rhs(rhs: str, depth: int) -> bool:
    """Validate the right-hand side of a PowerShell `$var = <rhs>` statement."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = rhs.strip()
    if not s or _has_cos_unsafe_syntax(s):
        return False
    if _is_safe_ps_atom(s, depth + 1):
        return True
    if _COS_ASSIGN_RE.match(s):
        return False
    from .cos_ops import _is_exempt_cos_ops_cmd

    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            inner = blk[0].strip()
            return _is_safe_cos_assignment_rhs(inner, depth + 1) or _is_exempt_cos_ops_cmd(
                inner, _depth=depth + 1
            )
    return _is_exempt_cos_ops_cmd(s, _depth=depth + 1)
