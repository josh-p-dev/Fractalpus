"""Chief-of-Staff PowerShell lexer, unsafe-syntax scanner, and segment splitter."""

from __future__ import annotations

import re


_COS_FRACTALPUS_SUBCMDS = (
    r"(?:board|bus|borax|status|version|models|config|metrics|vitals|train|doctor|"
    r"gear|ship|release|upgrade|install|init|capabilities|fleet|crosscheck|watch|top|"
    r"peer-review|rsi|evolve|smartscripts|script|architect|memory|hands)"
)


_COS_FP_BIN = (
    r'(?:"(?:[^"]*[/\\])?fractalpus(?:\.exe)?"'
    r'|\'(?:[^\']*[/\\])?fractalpus(?:\.exe)?\''
    r'|(?:[^\s"\']*[/\\])?fractalpus(?:\.exe)?)'
)


_COS_PY_BIN = (
    r'(?:"(?:[^"]*[/\\])?(?:python3?|py)(?:\.exe)?"'
    r'|\'(?:[^\']*[/\\])?(?:python3?|py)(?:\.exe)?\''
    r'|(?:[^\s"\']*[/\\])?(?:python3?|py)(?:\.exe)?)'
)


_COS_PY_OPTS = r"(?:-(?:[BuEsSIOvqbPd]+|3(?:\.\d+)?|[WX]\s+\S+)\s+)*"


_COS_PY_SCRIPTS = (
    r"(?:org_bus|org_vitals|borax|borax_stub_audit|anti_theater_guard|"
    r"check_public_hygiene|check_release_parity|clean_room_acceptance|"
    r"live_activation_verify|oss_shield_check|behavioral_crosscheck|"
    r"merge_train|fractalpus_cli|quick_onboard|board|gh_board|ci_router|"
    r"release|bump_version|version_bump|fractal_topology_guard)"
)


_COS_PY_SCRIPT_ARG = (
    rf'(?:"(?:[^"]*[/\\])?{_COS_PY_SCRIPTS}\.py"'
    rf'|\'(?:[^\']*[/\\])?{_COS_PY_SCRIPTS}\.py\''
    rf'|(?:[^\s"\']*[/\\])?{_COS_PY_SCRIPTS}\.py)'
)


_GIT_PATH_VAL = r'(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\']+)'


_GIT_CFG_VAL = r'(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\'=]+(?:=(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\']+))?)'


_GIT_GLOBAL_OPTS = (
    rf"(?:(?:"
    rf"-C\s+{_GIT_PATH_VAL}"
    rf"|-c\s+{_GIT_CFG_VAL}"
    rf"|--(?:git-dir|work-tree|namespace|exec-path|super-prefix|config-env)(?:=|\s+){_GIT_PATH_VAL}"
    rf"|--(?:no-pager|paginate|bare|no-replace-objects|literal-pathspecs|glob-pathspecs|noglob-pathspecs|icase-pathspecs|no-optional-locks|no-lazy-fetch)"
    rf"|-p"
    rf")\s+)*"
)


_COS_OPS_CMD_RE = re.compile(
    rf"^(?:(?:set-location|cd|pushd|popd|rg|pytest|ls|dir|cat|type|head|tail|pwd|whoami|echo|write-output|write-host|"
    rf"select-string|select-object|sort-object|format-table|format-list|convertfrom-json|convertto-json|out-string|"
    rf"get-content|get-childitem|get-item|test-path|measure-object)(?:\s|$)|"
    rf"gh\s+(?:pr\s+(?:merge|view|checks|list)|issue|run|release)(?:\s|$)|"
    rf"git\s+{_GIT_GLOBAL_OPTS}(?:pull(?:\s+[^;&|]+)?\s+--ff-only|pull\s+--ff-only|tag|worktree\s+(?:remove|prune|list)|branch\s+-D|status|log|diff|show|rev-parse|add|commit|push)(?:\s|$)|"
    rf"(?:&\s*)?{_COS_FP_BIN}\s+{_COS_FRACTALPUS_SUBCMDS}(?:\s|$)|"
    rf"(?:&\s*)?{_COS_PY_BIN}\s+{_COS_PY_OPTS}(?:"
    rf"-m\s+(?:pytest|scripts\.org_bus|fractalpus\.rsi\.immutable_rails|fractalpus(?:\.cli)?\s+{_COS_FRACTALPUS_SUBCMDS})"
    rf"|{_COS_PY_SCRIPT_ARG}"
    rf")(?:\s|$))",
    re.IGNORECASE,
)


_QUOTED_MSG_ARG_RE = re.compile(
    r"((?:--body|--title|--message|-m|-b|-t)(?:\s+|=))(?:\"(?:\\.|[^\"\\])*\"|'[^']*')",
    re.IGNORECASE,
)


_GIT_PUSH_RE = re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}push\b(?P<args>[^\r\n]*)", re.IGNORECASE)


_GIT_PUSH_ORIGIN_TAG_RE = re.compile(
    rf"\bgit\s+{_GIT_GLOBAL_OPTS}push(?:\s+(?:-u|--set-upstream))?\s+origin\s+"
    rf"(?:(?:refs/tags/)?v[^\s:;&|]+|(?:refs/heads/)?(?:release/[^\s:;&|]+|chore/release-[^\s:;&|]+))\s*$",
    re.IGNORECASE,
)


_GIT_PUSH_DELETE_BRANCH = r"(?!-)(?!.*\.\.)(?!.*(?:/\.|\.$|\.lock$))[A-Za-z0-9._/-]+"


_GIT_PUSH_ORIGIN_DELETE_RE = re.compile(
    rf"^\s*git\s+{_GIT_GLOBAL_OPTS}push\s+"
    rf"(?:origin\s+(?:--delete|-d)|(?:--delete|-d)\s+origin)\s+"
    rf"(?P<del_branch>{_GIT_PUSH_DELETE_BRANCH})\s*$",
    re.IGNORECASE,
)


_GIT_PUSH_FORBIDDEN_RE = re.compile(
    r"(?:--force(?:-with-lease|-if-includes)?|(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*\b|\b(?:main|master)\b|:)",
    re.IGNORECASE,
)


_PROTECTED_BRANCH_NAMES: frozenset[str] = frozenset({"main", "master", "head"})


_COS_MAX_WRAPPER_DEPTH = 6


_COS_ASSIGN_RE = re.compile(r"^\s*\$[A-Za-z_][A-Za-z0-9_]*\s*=(?!=)(?P<rhs>.*)$", re.DOTALL)


_COS_FOREACH_RE = re.compile(r"^foreach-object(?=\s|\{|$)", re.IGNORECASE)


_COS_WHERE_RE = re.compile(r"^where-object(?=\s|\{|$)", re.IGNORECASE)


_COS_IF_KW_RE = re.compile(r"^(?:if|elseif)(?=\s|\()", re.IGNORECASE)


_COS_ELSE_KW_RE = re.compile(r"^else(?=\s|\{|$)", re.IGNORECASE)


_COS_UNSAFE_CMD_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"(?:invoke-expression|iex|set-content|add-content|out-file|new-item|remove-item|"
    r"clear-content|copy-item|move-item|rename-item|set-item|tee-object)"
    r"(?![A-Za-z0-9_./\\-])",
    re.IGNORECASE,
)


_COS_PS_VAR_ATOM_RE = re.compile(
    r"^\$(?:\?|\$|\^|env:[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*)*$",
    re.IGNORECASE,
)


_COS_NUM_ATOM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


_COS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


_COS_COMP_OPS: frozenset[str] = frozenset({
    "-eq", "-ne", "-gt", "-lt", "-ge", "-le",
    "-ceq", "-cne", "-cgt", "-clt", "-cge", "-cle",
    "-ieq", "-ine", "-igt", "-ilt", "-ige", "-ile",
    "-like", "-notlike", "-clike", "-cnotlike", "-ilike", "-inotlike",
    "-match", "-notmatch", "-cmatch", "-cnotmatch", "-imatch", "-inotmatch",
    "-in", "-notin", "-contains", "-notcontains",
    "-cin", "-cnotin", "-ccontains", "-cnotcontains",
    "-iin", "-inotin", "-icontains", "-inotcontains",
})


_COS_LOGIC_OPS: frozenset[str] = frozenset({"-and", "-or", "-xor"})


def _strip_quoted_msg_args(cmd_text: str) -> str:
    """Replace quoted values for message/body/title flags with empty quotes."""
    if not cmd_text:
        return cmd_text

    def _repl(match: re.Match[str]) -> str:
        prefix = match.group(1)
        full = match.group(0)
        quote = full[len(prefix)]
        return f"{prefix}{quote}{quote}"

    return _QUOTED_MSG_ARG_RE.sub(_repl, cmd_text)


def _has_cos_unsafe_syntax(text: str) -> bool:
    """Return True if `text` contains `$(...)` subshells, unquoted redirects, or unsafe cmdlets."""
    if not text:
        return False
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    unquoted: list[str] = []
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                return True
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "\\", "`"):
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            return True
        if (
            ch == "2"
            and i + 3 < n
            and text[i : i + 4] == "2>&1"
            and (i == 0 or not text[i - 1].isalnum())
            and (i + 4 == n or text[i + 4] in " \t\r\n;|&)")
        ):
            unquoted.append(" ")
            i += 4
            continue
        if ch == ">":
            return True
        if ch == "'":
            in_single = True
            unquoted.append(" ")
            i += 1
            continue
        if ch == '"':
            in_double = True
            unquoted.append(" ")
            i += 1
            continue
        unquoted.append(ch)
        i += 1
    return _COS_UNSAFE_CMD_WORD_RE.search("".join(unquoted)) is not None


def _split_cos_segments(text: str) -> list[str] | None:
    """Split command text at depth-0 semicolons, pipes, ampersands, and newlines.

    Respects quotes, escapes, PowerShell comments, and keeps `(...)` / `{...}`
    balanced and intact. Returns `None` on unbalanced quotes, parens, or braces.
    """
    segments: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0

    def _flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append(seg)
        buf.clear()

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
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', ";", "|", "&", "\\", "(", ")", "{", "}", "\n"):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";|(&{"):
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0 and brace_depth == 0:
            if ch == "\r":
                _flush()
                i += 2 if i + 1 < n and text[i + 1] == "\n" else 1
                continue
            if ch in ("\n", ";"):
                _flush()
                i += 1
                continue
            if ch == "|":
                _flush()
                i += 2 if i + 1 < n and text[i + 1] == "|" else 1
                continue
            if ch == "&":
                # Keep a leading PowerShell call operator and stream merges
                # (2>&1) attached to their command for validation.
                if text.startswith("&&", i):
                    _flush()
                    i += 2
                    continue
                if buf and buf[-1] != ">" and "".join(buf).strip():
                    _flush()
                    i += 1
                    continue
        buf.append(ch)
        i += 1

    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    _flush()
    return segments


def _extract_balanced_block(text: str, start: int, open_ch: str, close_ch: str) -> tuple[str, int] | None:
    """Extract balanced `(inner)` or `{inner}` starting at `start`, returning `(inner, next_idx)`."""
    n = len(text)
    if start >= n or text[start] != open_ch:
        return None
    depth = 0
    in_single = False
    in_double = False
    i = start
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "\\", open_ch, close_ch):
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";|(&{"):
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start + 1 : i], i + 1
        i += 1
    return None
