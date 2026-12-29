"""PreToolUse guard detecting shell file-write bypasses at coordinator tiers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import ast

from . import GuardContext, register_guard
from ._context import _shell_split
from ._paths import (
    _is_abs_path_cross_platform,
    _path_is_within,
    _resolve_allowed_coordinator_dirs,
    _resolve_target_path,
    _strip_extended_length_prefix,
    is_allowed_coordinator_path,
)
from ._responses import build_guard_message
from ._roles import _resolve_sniper_context
from ._shell import (
    _PYTEST_MOD_PREFIX_RE,
    _dequote_segment_tokens,
    _expand_command_candidates,
    _is_non_exec_segment,
    _parse_ps_variables,
    _split_segments,
    _strip_unquoted_shell_comment,
)
from .cos_ops import _READONLY_QUOTED_STR_RE
from .lease_escalation import _deny_with_lease_escalation


_SHELL_WRITE_SKIP_PREFIXES: tuple[str, ...] = (
    "#",
    "pytest ",
    "rg ",
    "select-string ",
    "write-host ",
    "git ",
)


_PS_WRITE_CMDLET_RE = re.compile(
    r"^\s*(?:set-content|add-content|out-file)\b(.*)$",
    re.IGNORECASE,
)


_PS_NEW_ITEM_VALUE_RE = re.compile(
    r"^\s*new-item\b(?=.*\s-value\b)(.*)$",
    re.IGNORECASE,
)


_PS_PATH_ARG_RE = re.compile(
    r"(?:-(?:literal|file)?path|-name)\s+(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)


_PS_WRITE_VALUE_FLAGS: frozenset[str] = frozenset({
    "-value",
    "-encoding",
    "-delimiter",
    "-width",
    "-stream",
    "-credential",
    "-filter",
    "-include",
    "-exclude",
    "-inputobject",
    "-itemtype",
    "-type",
    "-newline",
})


_TEE_CMD_RE = re.compile(
    r"^\s*tee(?:\s+-[a-zA-Z]+)*\s+(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)


_CAT_HEREDOC_REDIRECT_RE = re.compile(
    r"\bcat\s+<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?\s*>>?\s*(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)


_SHELL_REDIRECT_RE = re.compile(
    r"(?:^|[^0-9>&=-])>>?(?![=>])\s*(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)"
)


_PS_HERE_STRING_RE = re.compile(
    r'@"\r?\n(?:.*?\r?\n)?"@|@\'\r?\n(?:.*?\r?\n)?\'@',
    re.DOTALL,
)


_READ_ONLY_REDIRECT_CMD_RE = re.compile(
    r"^\s*(?:gh\s+(?:issue|pr)\s+(?:list|view)|git\s+(?:log|status|diff|show))(?:\s|$)",
    re.IGNORECASE,
)


_TEMP_REDIRECT_TARGET_RE = re.compile(
    r"^(?:\$env:(?:TEMP|TMP)[\\/]|/tmp/)",
    re.IGNORECASE,
)


_PATH_TRAVERSAL_SEG_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")


_INLINE_PY_CMD_RE = re.compile(
    r"^(?:python3?|py)(?:\.exe)?\s+(?:-\S+\s+)*-c\b",
    re.IGNORECASE,
)


_INLINE_PY_WRITE_RE = re.compile(
    r"(?:\.write_text\s*\(|\.write_bytes\s*\(|\bopen\s*\([^)]*,\s*['\"][wa+x][bt+]?['\"])",
    re.IGNORECASE,
)


_INLINE_PY_WRITE_OPEN_MODE_RE = re.compile(r"[wax+]", re.IGNORECASE)


_INLINE_PY_DANGEROUS_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})


_IGNORED_REDIRECT_TARGETS: frozenset[str] = frozenset({
    "/dev/null",
    "$null",
    "nul",
    "stdout",
    "stderr",
})


def _extract_ps_write_target(rest: str) -> str | None:
    """Extract target file path from a PowerShell write cmdlet argument list.

    Honors `-Path`, `-LiteralPath`, `-FilePath`, `-Name`, and skips value-taking
    flags (like `-Encoding UTF8`, `-Value ...`) so flag values are never misread
    as positional target paths.
    """
    m_path = _PS_PATH_ARG_RE.search(rest)
    if m_path:
        return m_path.group("val")
    tokens, ok = _shell_split.tokenize_shell_segment(rest)
    if not ok:
        # Fail-closed fallback on malformed quoting.
        tokens = re.findall(r"\"[^\"]+\"|'[^']+'|[^\s]+", rest)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        unq = _shell_split.strip_shell_quotes(tok)
        low = unq.lower()
        if low.startswith("-"):
            if ":" in low:
                i += 1
                continue
            if low in ("-path", "-literalpath", "-filepath", "-name") and i + 1 < len(tokens):
                return tokens[i + 1]
            if low in _PS_WRITE_VALUE_FLAGS and i + 1 < len(tokens):
                i += 2
                continue
            i += 1
            continue
        return tok
    return None


def _eval_static_path_expr(node: ast.AST, env: dict[str, str | None]) -> str | None:
    """Resolve a strictly static constant string or `Path(...)` join expression, or None."""
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Call):
        func = node.func
        is_path_ctor = (
            (isinstance(func, ast.Name) and func.id in ("Path", "PurePath", "PosixPath", "WindowsPath"))
            or (
                isinstance(func, ast.Attribute)
                and func.attr in ("Path", "PurePath", "PosixPath", "WindowsPath")
                and isinstance(func.value, ast.Name)
                and func.value.id == "pathlib"
            )
        )
        if is_path_ctor and node.args and not node.keywords:
            parts: list[str] = []
            for arg in node.args:
                val = _eval_static_path_expr(arg, env)
                if val is None:
                    return None
                parts.append(val)
            return "/".join(p.replace("\\", "/") for p in parts) if parts else None
        if isinstance(func, ast.Attribute) and func.attr == "join" and isinstance(func.value, ast.Attribute) and func.value.attr == "path":
            parts = []
            for arg in node.args:
                val = _eval_static_path_expr(arg, env)
                if val is None:
                    return None
                parts.append(val)
            return "/".join(p.replace("\\", "/") for p in parts) if parts else None
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _eval_static_path_expr(node.left, env)
        right = _eval_static_path_expr(node.right, env)
        if left is None or right is None:
            return None
        return left.rstrip("\\/") + "/" + right.lstrip("\\/")
    return None


def _is_safe_ops_only_inline_py_write(
    stripped_seg: str,
    ws_root: Path | None,
    allowed_dirs: list[Path] | None,
) -> bool:
    """Return True iff every write target in an inline Python segment is strictly static and inside `allowed_dirs` outside `ws_root`."""
    if not allowed_dirs:
        return False
    tokens, ok = _shell_split.tokenize_shell_segment(stripped_seg)
    if not ok or not tokens:
        return False
    code: str | None = None
    for idx, tok in enumerate(tokens[1:], start=1):
        if _shell_split.strip_shell_quotes(tok) == "-c":
            if idx + 1 < len(tokens):
                code = _shell_split.strip_shell_quotes(tokens[idx + 1])
            break
    if not code:
        return False
    import ast

    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return False

    # Build unambiguous single-assignment map for static path variables.
    env: dict[str, str | None] = {}
    assign_counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _INLINE_PY_DANGEROUS_CALLS:
                return False
            if isinstance(node.func, ast.Attribute) and node.func.attr == "chdir":
                return False
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    assign_counts[tgt.id] = assign_counts.get(tgt.id, 0) + 1
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            assign_counts[node.target.id] = assign_counts.get(node.target.id, 0) + 2

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if assign_counts.get(name, 0) == 1:
                env[name] = _eval_static_path_expr(node.value, env)

    write_targets: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("write_text", "write_bytes"):
            resolved_expr = _eval_static_path_expr(func.value, env)
            if resolved_expr is None:
                return False
            write_targets.append(resolved_expr)
            continue
        is_builtin_open = isinstance(func, ast.Name) and func.id == "open"
        is_io_open = (
            isinstance(func, ast.Attribute)
            and func.attr == "open"
            and isinstance(func.value, ast.Name)
            and func.value.id == "io"
        )
        is_path_open = isinstance(func, ast.Attribute) and func.attr == "open" and not is_io_open
        if is_builtin_open or is_io_open or is_path_open:
            mode_node: ast.AST | None = None
            target_node: ast.AST | None = None
            if is_path_open:
                target_node = func.value
                if node.args:
                    mode_node = node.args[0]
            else:
                if node.args:
                    target_node = node.args[0]
                if len(node.args) >= 2:
                    mode_node = node.args[1]
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_node = kw.value
                elif kw.arg == "file" and not is_path_open and target_node is None:
                    target_node = kw.value
            if mode_node is None:
                # Default open() mode is read-only.
                continue
            if not (isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str)):
                return False
            if not _INLINE_PY_WRITE_OPEN_MODE_RE.search(mode_node.value):
                continue
            if target_node is None:
                return False
            resolved_expr = _eval_static_path_expr(target_node, env)
            if resolved_expr is None:
                return False
            write_targets.append(resolved_expr)

    if not write_targets:
        return False

    for raw_target in write_targets:
        cleaned = raw_target.strip()
        if not cleaned or _PATH_TRAVERSAL_SEG_RE.search(cleaned):
            return False
        if not _is_abs_path_cross_platform(cleaned):
            return False
        resolved_path = _resolve_target_path(cleaned, ws_root)
        if resolved_path is None:
            return False
        if ws_root is not None and _path_is_within(resolved_path, ws_root):
            return False
        if not any(_path_is_within(resolved_path, d) for d in allowed_dirs):
            return False
    return True


def _detect_shell_file_write_bypass(
    cmd_text: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
    sniper_files: list[str] | None = None,
    payload: dict[str, Any] | None = None,
) -> str | None:
    """Return offending target path if `cmd_text` directly writes a non-allowed file via shell."""
    if not cmd_text:
        return None

    def _is_disallowed(raw_target: str) -> str | None:
        cleaned = _shell_split.strip_shell_quotes(raw_target.strip())
        if not cleaned or cleaned.startswith("&"):
            return None
        if cleaned.lower() in _IGNORED_REDIRECT_TARGETS:
            return None
        if is_allowed_coordinator_path(cleaned, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
            return None
        if sniper_files:
            from .l2_delegation import _is_target_in_declared_sniper_files

            if _is_target_in_declared_sniper_files(
                cleaned,
                sniper_files,
                ws_root,
                payload=payload,
                allow_globs=True,
            ):
                return None
        return cleaned

    def _is_allowed_temp_redirect(cmd_prefix: str, raw_target: str) -> bool:
        cleaned = _shell_split.strip_shell_quotes(raw_target.strip())
        if not cleaned or _PATH_TRAVERSAL_SEG_RE.search(cleaned):
            return False
        if not _TEMP_REDIRECT_TARGET_RE.match(cleaned):
            return False
        return bool(_READ_ONLY_REDIRECT_CMD_RE.match(cmd_prefix))

    for raw_cmd in _expand_command_candidates(cmd_text):
        # Strip PowerShell multi-line here-strings (@"..."@ and @'...'@) before splitting
        # on newlines/semicolons so body text (e.g. '>', '->', '=>', '=') is not misparsed
        # as shell redirects, while preserving commands after the closing "@ or '@.
        sanitized_cmd = _shell_split.normalize_ps_command(_PS_HERE_STRING_RE.sub("", raw_cmd))

        for seg in _split_segments(sanitized_cmd):
            stripped = seg.strip()
            if not stripped:
                continue
            low = stripped.lower()
            if low.startswith(_SHELL_WRITE_SKIP_PREFIXES) or _PYTEST_MOD_PREFIX_RE.match(stripped):
                continue

            m_ps = _PS_WRITE_CMDLET_RE.match(stripped) or _PS_NEW_ITEM_VALUE_RE.match(stripped)
            if m_ps:
                target_tok = _extract_ps_write_target(m_ps.group(1))
                if target_tok:
                    bad = _is_disallowed(target_tok)
                    if bad:
                        return bad
                continue

            m_tee = _TEE_CMD_RE.match(stripped)
            if m_tee:
                bad = _is_disallowed(m_tee.group("val"))
                if bad:
                    return bad
                continue

            m_heredoc = _CAT_HEREDOC_REDIRECT_RE.search(stripped)
            if m_heredoc:
                bad = _is_disallowed(m_heredoc.group("val"))
                if bad:
                    return bad
                continue

            if _INLINE_PY_CMD_RE.match(stripped) and _INLINE_PY_WRITE_RE.search(stripped):
                if not _is_safe_ops_only_inline_py_write(stripped, ws_root, allowed_dirs):
                    return "<inline-python-write>"
                continue

            # Strip quoted strings before scanning for shell `>` / `>>` redirects
            # so arguments like `rg 'a > b'`, `echo 'x > y'`, or `python -c "print(i>=0)"`
            # don't false-positive, while keeping real redirects outside quotes enforced.
            unquoted = _READONLY_QUOTED_STR_RE.sub(" ", stripped)
            if _shell_split.is_python_redirect_or_comparison(stripped) and ">" not in unquoted:
                continue
            for m_red in _SHELL_REDIRECT_RE.finditer(unquoted):
                target = m_red.group("val")
                cmd_prefix = unquoted[: m_red.start()]
                if _is_allowed_temp_redirect(cmd_prefix, target):
                    continue
                bad = _is_disallowed(target)
                if bad:
                    return bad

    return None


@register_guard(priority=40, phases=("PreToolUse",))
def check_shell_file_write_bypass(ctx: GuardContext) -> dict[str, Any] | None:
    if not ctx.is_cmd:
        return None
    ctx.allowed_globs = list(ctx.topo.get("allowed_coordinator_edit_globs") or [])
    ctx.allowed_dirs = _resolve_allowed_coordinator_dirs(ctx.payload, ctx.ws_root)
    ctx.is_sniper_ctx, ctx.sniper_files = _resolve_sniper_context(ctx.payload, ctx.ws_root)
    ctx.is_l2_sniper = ctx.level == "L2" and ctx.is_sniper_ctx
    ctx.is_declared_l1_sniper = ctx.level == "L1" and ctx.is_sniper_ctx and bool(ctx.sniper_files)
    if ctx.level in ("L0", "L1") or (ctx.level == "L2" and ctx.l2_mode == "strict" and not ctx.is_l2_sniper):
        effective_shell_globs = (
            ctx.allowed_globs + ctx.sniper_files if ctx.is_declared_l1_sniper else ctx.allowed_globs
        )
        bad_write = _detect_shell_file_write_bypass(
            ctx.cmd_text,
            effective_shell_globs,
            ctx.ws_root,
            allowed_dirs=ctx.allowed_dirs,
            sniper_files=ctx.sniper_files if ctx.is_declared_l1_sniper else None,
            payload=ctx.payload,
        )
        if bad_write is not None:
            return _deny_with_lease_escalation(
                build_guard_message(ctx.level, "direct_edit", bad_write, ctx.topo),
                ctx.harness,
                ws_root=ctx.ws_root,
                payload=ctx.payload,
                level=ctx.level,
                active_leases=ctx.active_leases,
                lease_error=ctx.lease_error,
            )
    return None
