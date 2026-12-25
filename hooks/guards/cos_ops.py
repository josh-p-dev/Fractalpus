"""Chief-of-Staff ops, bus-control, and read-only meta command exemption checks."""

from __future__ import annotations

import re

from ._cos_ps_lexer import (
    _COS_ASSIGN_RE,
    _COS_COMP_OPS,
    _COS_ELSE_KW_RE,
    _COS_FOREACH_RE,
    _COS_IDENT_RE,
    _COS_IF_KW_RE,
    _COS_MAX_WRAPPER_DEPTH,
    _COS_OPS_CMD_RE,
    _COS_UNSAFE_CMD_WORD_RE,
    _COS_WHERE_RE,
    _GIT_PUSH_FORBIDDEN_RE,
    _GIT_PUSH_ORIGIN_DELETE_RE,
    _GIT_PUSH_ORIGIN_TAG_RE,
    _GIT_PUSH_RE,
    _PROTECTED_BRANCH_NAMES,
    _extract_balanced_block,
    _has_cos_unsafe_syntax,
    _split_cos_segments,
    _strip_quoted_msg_args,
)
from ._cos_ps_parser import (
    _is_safe_cos_assignment_rhs,
    _is_safe_cos_condition,
    _is_safe_ps_atom,
    _split_top_level_by_char,
    _tokenize_ps_expr,
)
from ._shell import (
    _BUS_CONTROL_SUBCMD_RE,
    _ORG_BUS_CMD_RE,
    _dequote_segment_tokens,
    _expand_command_candidates,
    _is_non_exec_segment,
    _normalize_line_continuations,
    _parse_ps_variables,
    _split_segments,
    _strip_unquoted_shell_comment,
)


def _is_exempt_bus_control_cmd(cmd_text: str) -> bool:
    """Return True if all non-empty non-comment segments are exempt org_bus control commands."""
    if not cmd_text or not cmd_text.strip():
        return False
    cmd_text = _normalize_line_continuations(cmd_text)
    saw_bus = False
    for seg in _split_segments(cmd_text):
        stripped = _strip_unquoted_shell_comment(seg.strip())
        if not stripped:
            continue
        deq = _dequote_segment_tokens(stripped)
        if _ORG_BUS_CMD_RE.search(deq) and _BUS_CONTROL_SUBCMD_RE.search(deq):
            saw_bus = True
            continue
        return False
    return saw_bus


_READONLY_QUOTED_STR_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')


_READONLY_SHELL_NAV_RE = re.compile(
    r"^(?:set-location|cd|get-childitem|ls|dir|test-path|write-output|echo|pwd|"
    r"get-content|cat|type|select-string|rg)(?:\s|$)",
    re.IGNORECASE,
)


_READONLY_FRACTALPUS_PREFIX_RE = re.compile(
    r"^(?:fractalpus|(?:python3?|py)\s+(?:-[BI]\s+)*-m\s+fractalpus(?:\.cli)?)\s+(.+)$",
    re.IGNORECASE,
)


_READONLY_FRACTALPUS_SUBCMD_RE = re.compile(
    r"^(?:(?:status|version|--version|metrics|vitals|top|"
    r"models\s+show|bus\s+status|board\s+(?:list|show|board|audit)|gear\s+show|"
    r"upgrade\s+(?:--check|--dry-run))(?:\s|$)|"
    r"doctor(?:\s+(?!.*(?:--fix|--repair|--apply|--write|-f\b)).*)?$)",
    re.IGNORECASE,
)


_READONLY_GH_RE = re.compile(
    r"^gh\s+(?:pr\s+(?:list|view|status|checks)|issue\s+(?:list|view|status)|"
    r"run\s+(?:list|view)|release\s+(?:list|view))(?:\s|$)",
    re.IGNORECASE,
)


_READONLY_GIT_RE = re.compile(
    r"^git\s+(?:-C\s+\S+\s+)?(status|log|diff|show|branch|rev-parse|worktree|remote)(?:\s+(.*))?$",
    re.IGNORECASE,
)


_READONLY_GIT_BRANCH_MUT_RE = re.compile(
    r"(?:^|\s)(?:-[dDmMcC]\b|--(?:delete|move|copy|edit-description|set-upstream-to|unset-upstream)\b)",
)


_READONLY_GIT_WORKTREE_LIST_RE = re.compile(r"^list(?:\s|$)", re.IGNORECASE)


_READONLY_GIT_REMOTE_RO_RE = re.compile(r"^(?:-v|--verbose|show(?:\s+\S+)?)$", re.IGNORECASE)


_READONLY_GIT_DIFF_OUT_RE = re.compile(r"(?:^|\s)--output(?:=|\s)", re.IGNORECASE)


def _is_exempt_readonly_meta_cmd(cmd_text: str) -> bool:
    """Return True if every non-empty segment is a strict read-only/meta command without unsafe redirects or subshells."""
    if not cmd_text or not cmd_text.strip():
        return False
    norm = _normalize_line_continuations(cmd_text)
    if "$(" in norm or "`" in norm:
        return False
    unquoted = _READONLY_QUOTED_STR_RE.sub("", norm)
    for redir_m in re.finditer(r"(?:>>?|[0-9&]>>?)\s*(\S*)", unquoted):
        target = redir_m.group(1)
        if not target or ".." in target or not re.match(r"^(?:\.[/\\])?\.local[/\\]\S+$", target):
            return False
    # Remove validated safe .local/ redirects before matching strict read-only command segments.
    norm = re.sub(r"(?:>>?|[0-9&]>>?)\s*(?:\.[/\\])?\.local[/\\]\S+", "", norm)
    saw_cmd = False
    for seg in _split_segments(norm):
        stripped = _strip_unquoted_shell_comment(seg.strip())
        if not stripped:
            continue
        saw_cmd = True
        if _READONLY_SHELL_NAV_RE.match(stripped):
            continue
        if _READONLY_GH_RE.match(stripped):
            continue
        fp_m = _READONLY_FRACTALPUS_PREFIX_RE.match(stripped)
        if fp_m:
            sub = fp_m.group(1).strip()
            if _READONLY_FRACTALPUS_SUBCMD_RE.match(sub):
                continue
            return False
        git_m = _READONLY_GIT_RE.match(stripped)
        if git_m:
            subcmd = git_m.group(1).lower()
            rest = (git_m.group(2) or "").strip()
            if subcmd == "branch" and _READONLY_GIT_BRANCH_MUT_RE.search(rest):
                return False
            if subcmd == "worktree" and not _READONLY_GIT_WORKTREE_LIST_RE.match(rest):
                return False
            if subcmd == "remote" and rest and not _READONLY_GIT_REMOTE_RO_RE.match(rest):
                return False
            if subcmd == "diff" and _READONLY_GIT_DIFF_OUT_RE.search(rest):
                return False
            continue
        return False
    return saw_cmd


def _is_safe_where_object(seg: str, depth: int) -> bool:
    """Validate `Where-Object` in both scriptblock and property-comparison forms."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    m = _COS_WHERE_RE.match(seg)
    if not m:
        return False
    rest = seg[m.end() :].strip()
    if not rest:
        return False
    m_fs = re.match(r"^-filterscript(?:\s+|$)", rest, re.IGNORECASE)
    if m_fs:
        rest = rest[m_fs.end() :].strip()
    if rest.startswith("{"):
        blk = _extract_balanced_block(rest, 0, "{", "}")
        if blk is None or rest[blk[1] :].strip():
            return False
        body = blk[0].strip()
        if not body:
            return False
        return _is_safe_cos_condition(body, depth + 1) or _is_exempt_cos_ops_cmd(body, _depth=depth + 1)
    if _has_cos_unsafe_syntax(rest) or any(ch in rest for ch in ("{", "}")):
        return False
    tokens = _tokenize_ps_expr(rest)
    if not tokens:
        return False
    idx = 0
    if tokens[idx].lower() == "-property":
        idx += 1
        if idx >= len(tokens):
            return False
    prop_tok = tokens[idx]
    if not _COS_IDENT_RE.match(prop_tok):
        return False
    remaining = tokens[idx + 1 :]
    if not remaining:
        return True
    if len(remaining) == 2 and remaining[0].lower() in _COS_COMP_OPS and _is_safe_ps_atom(remaining[1], depth + 1):
        return True
    return False


def _is_safe_foreach_object(seg: str, depth: int) -> bool:
    """Validate `ForEach-Object` by recursively validating every `{ ... }` scriptblock."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    m = _COS_FOREACH_RE.match(seg)
    if not m:
        return False
    rest = seg[m.end() :].strip()
    if not rest:
        return False
    blocks: list[str] = []
    pos = 0
    n = len(rest)
    saw_member = False
    while pos < n:
        while pos < n and rest[pos].isspace():
            pos += 1
        if pos >= n:
            break
        m_flag = re.match(r"^-(?:begin|process|end)(?=\s|\{)", rest[pos:], re.IGNORECASE)
        if m_flag:
            pos += m_flag.end()
            while pos < n and rest[pos].isspace():
                pos += 1
            blk = _extract_balanced_block(rest, pos, "{", "}")
            if blk is None:
                return False
            blocks.append(blk[0])
            pos = blk[1]
            continue
        m_mem = re.match(r"^-membername\s+([A-Za-z_][A-Za-z0-9_]*)\b", rest[pos:], re.IGNORECASE)
        if m_mem and not blocks:
            saw_member = True
            pos += m_mem.end()
            continue
        if rest[pos] == "{":
            blk = _extract_balanced_block(rest, pos, "{", "}")
            if blk is None:
                return False
            blocks.append(blk[0])
            pos = blk[1]
            continue
        return False
    if saw_member and not blocks:
        return True
    if not blocks:
        return False
    return all(_is_exempt_cos_ops_cmd(b, _depth=depth + 1) for b in blocks)


def _is_safe_if_chain(seg: str, depth: int) -> bool:
    """Validate `if (...) { ... } [elseif (...) { ... }]* [else { ... }]` (and standalone clauses)."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    pos = 0
    n = len(seg)
    clauses = 0
    saw_else = False
    while pos < n:
        while pos < n and seg[pos].isspace():
            pos += 1
        if pos >= n:
            break
        rem = seg[pos:]
        m_if = _COS_IF_KW_RE.match(rem)
        if m_if and not saw_else:
            kw = m_if.group(0).lower()
            if kw == "if" and clauses > 0:
                return False
            pos += m_if.end()
            while pos < n and seg[pos].isspace():
                pos += 1
            cond_blk = _extract_balanced_block(seg, pos, "(", ")")
            if cond_blk is None:
                return False
            cond_expr, pos = cond_blk
            while pos < n and seg[pos].isspace():
                pos += 1
            body_blk = _extract_balanced_block(seg, pos, "{", "}")
            if body_blk is None:
                return False
            body_text, pos = body_blk
            if not _is_safe_cos_condition(cond_expr, depth + 1):
                return False
            if not _is_exempt_cos_ops_cmd(body_text, _depth=depth + 1):
                return False
            clauses += 1
            continue
        m_else = _COS_ELSE_KW_RE.match(rem)
        if m_else and not saw_else:
            pos += m_else.end()
            while pos < n and seg[pos].isspace():
                pos += 1
            body_blk = _extract_balanced_block(seg, pos, "{", "}")
            if body_blk is None:
                return False
            body_text, pos = body_blk
            if not _is_exempt_cos_ops_cmd(body_text, _depth=depth + 1):
                return False
            clauses += 1
            saw_else = True
            continue
        return False
    return clauses > 0


def _is_safe_cos_git_push(scrubbed_seg: str, m_push: re.Match[str]) -> bool:
    """Allow safe tag/release pushes and non-protected branch deletes only."""
    m_del = _GIT_PUSH_ORIGIN_DELETE_RE.match(scrubbed_seg)
    if m_del:
        raw_branch = m_del.group("del_branch")
        low_branch = raw_branch.lower()
        if low_branch.startswith("refs/"):
            if not low_branch.startswith("refs/heads/"):
                return False
            norm_branch = raw_branch[len("refs/heads/") :]
        else:
            norm_branch = raw_branch
        if not norm_branch or norm_branch.startswith("/") or norm_branch.endswith("/"):
            return False
        if norm_branch.lower() in _PROTECTED_BRANCH_NAMES:
            return False
        return True
    push_args = m_push.group("args") or ""
    if _GIT_PUSH_FORBIDDEN_RE.search(push_args):
        return False
    return _GIT_PUSH_ORIGIN_TAG_RE.search(scrubbed_seg) is not None


def _is_exempt_cos_ops_cmd(cmd_text: str, *, _depth: int = 0) -> bool:
    """Return True if every command segment is a read-only/git/gh/board/bus/borax/worktree ops command."""
    if _depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    if not cmd_text or not cmd_text.strip():
        return False
    norm_cmd = _normalize_line_continuations(cmd_text)
    segments = _split_cos_segments(norm_cmd)
    if not segments:
        return False
    for seg in segments:
        if _COS_FOREACH_RE.match(seg):
            if not _is_safe_foreach_object(seg, _depth):
                return False
            continue
        if _COS_WHERE_RE.match(seg):
            if not _is_safe_where_object(seg, _depth):
                return False
            continue
        if _COS_IF_KW_RE.match(seg) or _COS_ELSE_KW_RE.match(seg):
            if not _is_safe_if_chain(seg, _depth):
                return False
            continue
        m_assign = _COS_ASSIGN_RE.match(seg)
        if m_assign:
            if not _is_safe_cos_assignment_rhs(m_assign.group("rhs"), _depth):
                return False
            continue
        if _has_cos_unsafe_syntax(seg):
            return False
        if _COS_OPS_CMD_RE.search(seg) is None:
            return False
        scrubbed_seg = _strip_quoted_msg_args(seg)
        m_push = _GIT_PUSH_RE.search(scrubbed_seg)
        if m_push and not _is_safe_cos_git_push(scrubbed_seg, m_push):
            return False
    return True
