"""Pure-stdlib shell splitting, normalization, and wrapper extraction helpers.

Designed for fail-closed security guards running on Windows (PowerShell / cmd)
and POSIX (bash / sh) command strings with zero import-time side effects.
"""

from __future__ import annotations

import base64
import binascii
import os
import re

__all__ = [
    "normalize_ps_command",
    "split_shell_segments",
    "tokenize_shell_segment",
    "strip_shell_quotes",
    "detect_wrapper_commands",
    "is_python_redirect_or_comparison",
]

_PS_SIMPLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "0": "\x00",
    "`": "`",
    "'": "'",
}

_MAX_WRAPPER_DEPTH = 4

_PS_EXES = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_CMD_EXES = frozenset({"cmd", "cmd.exe"})
_SH_EXES = frozenset({"bash", "bash.exe", "sh", "sh.exe"})
_IEX_CMDS = frozenset({"iex", "invoke-expression"})

_PS_COMMAND_FLAGS = frozenset({"-command", "-c", "-com"})
_PS_ENCODED_FLAGS = frozenset(
    {
        "-e",
        "-ec",
        "-en",
        "-enc",
        "-enco",
        "-encod",
        "-encode",
        "-encoded",
        "-encodedc",
        "-encodedco",
        "-encodedcom",
        "-encodedcomm",
        "-encodedcomma",
        "-encodedcomman",
        "-encodedcommand",
    }
)
_IEX_NO_SPACE_RE = re.compile(r"^(?:iex|invoke-expression)\s*\(", re.IGNORECASE)
_PS_VALUE_FLAGS = frozenset(
    {
        "-executionpolicy",
        "-ep",
        "-windowstyle",
        "-w",
        "-inputformat",
        "-if",
        "-outputformat",
        "-of",
        "-version",
        "-configurationname",
        "-custompipename",
        "-workingdirectory",
        "-wd",
        "-file",
        "-f",
    }
)

_PYTHON_EXES = frozenset({"python", "python.exe", "python3", "python3.exe", "py", "py.exe"})
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_COMPARISON_OP_RE = re.compile(r"(==|!=|<=|>=|->|=>)")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:\\")
_WIN_UNC_PATH_RE = re.compile(r"^\\\\[^\\/\s]+\\")
_WIN_REL_DOT_PATH_RE = re.compile(r"^\.\.?\\")
_WIN_PATH_CLOSE_BOUNDARY = frozenset(" \t\r\n;|&(){}]),")
_HERE_STRING_CLOSE_BOUNDARY = frozenset(" \t\r\n;|&)}")
_ECHO_PIPE_CMDS = frozenset({"echo", "write-output"})


def _is_win_path_closing_quote(text: str, quote_start: int, bs_idx: int) -> bool:
    """Return True if `\\"` at `bs_idx` inside `"..."` is a trailing Windows path backslash."""
    n = len(text)
    if quote_start < 0 or bs_idx <= quote_start or bs_idx + 1 >= n:
        return False
    if text[bs_idx] != "\\" or text[bs_idx + 1] != '"':
        return False
    after_idx = bs_idx + 2
    if after_idx < n and text[after_idx] not in _WIN_PATH_CLOSE_BOUNDARY:
        return False
    inner = text[quote_start + 1 : bs_idx + 1]
    if (
        _WIN_DRIVE_PATH_RE.match(inner)
        or _WIN_UNC_PATH_RE.match(inner)
        or _WIN_REL_DOT_PATH_RE.match(inner)
    ):
        return True
    prefix = inner[:-1]
    if "\\" in prefix and '\\"' not in prefix and not any(c.isspace() for c in prefix):
        return True
    return False


def _match_ps_here_string_open(text: str, i: int) -> tuple[str, int] | None:
    """If `text[i:]` starts a PowerShell here-string (`@'` or `@"` + `[ \\t]*` + newline),
    return `(quote_char, body_start_idx)`, else `None`.
    """
    n = len(text)
    if i + 1 >= n or text[i] != "@" or text[i + 1] not in ("'", '"'):
        return None
    j = i + 2
    while j < n and text[j] in (" ", "\t"):
        j += 1
    if j < n and text[j] == "\r" and j + 1 < n and text[j + 1] == "\n":
        return (text[i + 1], j + 2)
    if j < n and text[j] == "\n":
        return (text[i + 1], j + 1)
    return None


def _find_ps_here_string_end(text: str, i: int) -> tuple[int, bool] | None:
    """Scan a PowerShell here-string starting at `i`.

    Returns `(end_idx, closed)` where `end_idx` is the index immediately after the
    closing `'@` or `"@` (or `len(text)` if unclosed), or `None` if `text[i:]` does
    not begin a PowerShell here-string.
    """
    opened = _match_ps_here_string_open(text, i)
    if opened is None:
        return None
    quote_char, body_start = opened
    close_marker = quote_char + "@"
    n = len(text)
    pos = body_start
    while pos < n:
        if text.startswith(close_marker, pos):
            after = pos + 2
            if after >= n or text[after] in _HERE_STRING_CLOSE_BOUNDARY:
                return (after, True)
        nl = text.find("\n", pos)
        if nl == -1:
            break
        pos = nl + 1
    return (n, False)


def _basename_lower(token: str) -> str:
    """Return lower-cased executable basename from a possibly quoted path token."""
    raw = strip_shell_quotes(token).strip()
    # Handle both POSIX and Windows separators regardless of host OS.
    raw = raw.replace("\\", "/")
    return os.path.basename(raw).lower()


def _is_segment_delimiter_at(text: str, index: int) -> int:
    """Return delimiter length (1 or 2) if text[index:] starts with a delimiter, else 0."""
    ch = text[index]
    if ch == "\n":
        return 1
    if ch == "\r":
        if index + 1 < len(text) and text[index + 1] == "\n":
            return 2
        return 1
    if ch == ";":
        return 1
    if ch == "&":
        if index + 1 < len(text) and text[index + 1] == "&":
            return 2
        return 0
    if ch == "|":
        if index + 1 < len(text) and text[index + 1] == "|":
            return 2
        return 1
    if ch == "$" and index + 1 < len(text) and text[index + 1] == "(":
        return 2
    if ch in ("(", ")", "{", "}"):
        return 1
    return 0


def _strip_leading_ps_call_op(text: str) -> str:
    """Remove PowerShell call operators (`& "exe"`, `& 'exe'`, `& exe`) at command starts."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    double_quote_start = -1
    at_cmd_start = True

    while i < n:
        ch = text[i]

        if in_single:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            out.append(ch)
            if ch == "\\" and _is_win_path_closing_quote(text, double_quote_start, i):
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == "`" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        # Outside quotes.
        if ch == "@":
            hs = _find_ps_here_string_end(text, i)
            if hs is not None:
                end_idx, _closed = hs
                out.append(text[i:end_idx])
                i = end_idx
                at_cmd_start = False
                continue

        delim_len = _is_segment_delimiter_at(text, i)
        if delim_len > 0:
            out.append(text[i : i + delim_len])
            i += delim_len
            at_cmd_start = True
            continue

        if at_cmd_start:
            if ch in (" ", "\t"):
                out.append(ch)
                i += 1
                continue
            if ch == "&":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt and nxt not in ("&", ">", "|", ";", "\n", "\r"):
                    j = i + 1
                    while j < n and text[j] in (" ", "\t"):
                        j += 1
                    if j < n and text[j] not in ("&", ">", "|", ";", "\n", "\r"):
                        i = j
                        at_cmd_start = False
                        continue
            at_cmd_start = False

        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
            double_quote_start = i
        elif ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(text[i + 1])
            i += 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def normalize_ps_command(command: str) -> str:
    """Normalize PowerShell backtick obfuscation and call operators.

    - Leaves content inside single quotes `'...'` completely untouched.
    - Outside single quotes, converts PowerShell backtick escapes:
      `` `n `` -> ``\\n``, `` `r `` -> ``\\r``, `` `t `` -> ``\\t``,
      `` `0 `` -> ``\\x00``, `` `` `` -> `` ` ``, `` `' `` -> ``'``,
      `` `" `` -> ``"`` (outside double quotes) or ``\\"`` (inside double quotes),
      and drops backticks before any other character (e.g. ``g`it`` -> ``git``).
    - Removes leading PowerShell call operators (`& "exe"`, `& 'exe'`) at command
      start or right after `;`, `|`, `&&`, `||`, or `\\n`.
    """
    if not command:
        return ""

    out: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_double = False
    double_quote_start = -1

    while i < n:
        ch = command[i]

        if in_single:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and command[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if not in_double and ch == "@":
            hs = _find_ps_here_string_end(command, i)
            if hs is not None:
                end_idx, _closed = hs
                out.append(command[i:end_idx])
                i = end_idx
                continue

        if ch == "`" and i + 1 < n:
            nxt = command[i + 1]
            # Line continuation (` + newline).
            if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                i += 3
                continue
            if nxt == "\n":
                i += 2
                continue
            if nxt == '"':
                out.append('\\"' if in_double else '"')
                i += 2
                continue
            mapped = _PS_SIMPLE_ESCAPES.get(nxt)
            if mapped is not None:
                out.append(mapped)
            else:
                out.append(nxt)
            i += 2
            continue

        if in_double:
            out.append(ch)
            if ch == "\\" and _is_win_path_closing_quote(command, double_quote_start, i):
                i += 1
                continue
            if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "\\"):
                out.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
            double_quote_start = i

        out.append(ch)
        i += 1

    return _strip_leading_ps_call_op("".join(out))


def split_shell_segments(command: str) -> list[str]:
    """Split a shell command string on `&&`, `||`, `;`, `|`, newlines, `$(`, `(`, `)`, `{`, and `}`.

    Respects `'...'` (including PowerShell `''`), `"..."` (including `\\"` and
    `` `" ``), PowerShell here-strings (`@'...'@` and `@"..."@`), PowerShell
    backtick escapes outside single quotes, and POSIX backslash escapes outside
    single quotes. Drops empty/whitespace-only segments.
    """
    if not command:
        return []

    segments: list[str] = []
    current: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_double = False
    double_quote_start = -1

    def _flush() -> None:
        seg = "".join(current).strip()
        if seg:
            segments.append(seg)
        current.clear()

    while i < n:
        ch = command[i]

        if in_single:
            current.append(ch)
            if ch == "'":
                if i + 1 < n and command[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == "\\" and _is_win_path_closing_quote(command, double_quote_start, i):
                current.append(ch)
                i += 1
                continue
            if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "\\"):
                current.append(ch)
                current.append(command[i + 1])
                i += 2
                continue
            if ch == "`" and i + 1 < n and command[i + 1] in ('"', "`"):
                current.append(ch)
                current.append(command[i + 1])
                i += 2
                continue
            current.append(ch)
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        # Outside quotes.
        if ch == "@":
            hs = _find_ps_here_string_end(command, i)
            if hs is not None:
                end_idx, _closed = hs
                current.append(command[i:end_idx])
                i = end_idx
                continue

        if ch == "`" and i + 1 < n:
            current.append(ch)
            current.append(command[i + 1])
            i += 2
            continue

        if ch == "\\" and i + 1 < n and command[i + 1] in ("'", '"', ";", "|", "&", "\\", "\n"):
            current.append(ch)
            current.append(command[i + 1])
            i += 2
            continue

        delim_len = _is_segment_delimiter_at(command, i)
        if delim_len > 0:
            _flush()
            i += delim_len
            continue

        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
            double_quote_start = i

        current.append(ch)
        i += 1

    _flush()
    return segments


def tokenize_shell_segment(segment: str) -> tuple[list[str], bool]:
    """Tokenize a single shell segment, failing closed on malformed quoting.

    Returns ``(tokens, ok)`` where ``ok`` is ``False`` on unmatched quotes
    (``'`` or ``"``), unclosed PowerShell here-strings, or a dangling escape
    character at the end of the segment. Token text preserves outer quotes so
    callers can inspect or call :func:`strip_shell_quotes`.
    """
    if not segment:
        return ([], True)

    tokens: list[str] = []
    current: list[str] = []
    n = len(segment)
    i = 0
    in_single = False
    in_double = False
    double_quote_start = -1

    def _flush() -> None:
        if current:
            tokens.append("".join(current))
            current.clear()

    while i < n:
        ch = segment[i]

        if in_single:
            current.append(ch)
            if ch == "'":
                if i + 1 < n and segment[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == "\\":
                if _is_win_path_closing_quote(segment, double_quote_start, i):
                    current.append(ch)
                    i += 1
                    continue
                if i + 1 >= n:
                    _flush()
                    return (tokens, False)
                nxt = segment[i + 1]
                current.append(ch)
                current.append(nxt)
                i += 2
                continue
            if ch == "`":
                if i + 1 >= n:
                    _flush()
                    return (tokens, False)
                nxt = segment[i + 1]
                current.append(ch)
                current.append(nxt)
                i += 2
                continue
            current.append(ch)
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        # Outside quotes.
        if ch == "@":
            hs = _find_ps_here_string_end(segment, i)
            if hs is not None:
                end_idx, closed = hs
                current.append(segment[i:end_idx])
                if not closed:
                    _flush()
                    return (tokens, False)
                i = end_idx
                continue

        if ch.isspace():
            _flush()
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                _flush()
                return (tokens, False)
            nxt = segment[i + 1]
            if nxt in ("'", '"', "\\", "`", " ", "\t", ";", "|", "&"):
                current.append(ch)
                current.append(nxt)
                i += 2
                continue
            current.append(ch)
            i += 1
            continue

        if ch == "`":
            if i + 1 >= n:
                _flush()
                return (tokens, False)
            current.append(ch)
            current.append(segment[i + 1])
            i += 2
            continue

        if ch == "'":
            in_single = True
            current.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            double_quote_start = i
            current.append(ch)
            i += 1
            continue

        current.append(ch)
        i += 1

    _flush()
    if in_single or in_double:
        return (tokens, False)
    return (tokens, True)


def strip_shell_quotes(token: str) -> str:
    """Strip matching outer or mid-token `'...'` / `"..."` quotes and unescape inner sequences.

    Handles whole-token quotes (`"git"`, `'git'`), mid-token/adjacent quoting
    (`g"i"t`, `Remove-"Item"`), and PowerShell here-strings (`@'...'@`, `@"..."@`).
    If quotes are unmatched, returns ``token`` unchanged.
    """
    if not token or ("'" not in token and '"' not in token):
        return token

    out: list[str] = []
    i = 0
    n = len(token)
    in_single = False
    in_double = False
    double_quote_start = -1

    while i < n:
        ch = token[i]

        if in_single:
            if ch == "'":
                if i + 1 < n and token[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
                i += 1
                continue
            out.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "\\" and _is_win_path_closing_quote(token, double_quote_start, i):
                out.append(ch)
                i += 1
                continue
            if ch == "\\" and i + 1 < n and token[i + 1] in ('"', "\\"):
                out.append(token[i + 1])
                i += 2
                continue
            if ch == "`" and i + 1 < n and token[i + 1] in ('"', "`"):
                out.append(token[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                double_quote_start = -1
                i += 1
                continue
            out.append(ch)
            i += 1
            continue

        # Outside quotes.
        if ch == "@":
            hs = _find_ps_here_string_end(token, i)
            if hs is not None:
                end_idx, closed = hs
                if not closed:
                    return token
                opened = _match_ps_here_string_open(token, i)
                assert opened is not None
                _q, body_start = opened
                body = token[body_start : end_idx - 2]
                if body.endswith("\r\n"):
                    body = body[:-2]
                elif body.endswith("\n"):
                    body = body[:-1]
                out.append(body)
                i = end_idx
                continue

        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            double_quote_start = i
            i += 1
            continue
        if ch == "\\" and i + 1 < n and token[i + 1] in ('"', "'", "\\", "`"):
            out.append(token[i + 1])
            i += 2
            continue
        if ch == "`" and i + 1 < n:
            out.append(token[i + 1])
            i += 2
            continue

        out.append(ch)
        i += 1

    if in_single or in_double:
        return token
    return "".join(out)


def _extract_balanced_parens(text: str, open_idx: int) -> str | None:
    """Return substring inside balanced `(...)` starting at `open_idx`, or None."""
    n = len(text)
    if open_idx < 0 or open_idx >= n or text[open_idx] != "(":
        return None

    depth = 0
    in_single = False
    in_double = False
    double_quote_start = -1
    i = open_idx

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
            if ch == "\\" and _is_win_path_closing_quote(text, double_quote_start, i):
                i += 1
                continue
            if ch in ("\\", "`") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        if ch == "@":
            hs = _find_ps_here_string_end(text, i)
            if hs is not None:
                i = hs[0]
                continue

        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "(", ")", "\\"):
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            double_quote_start = i
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i]
        i += 1

    return None


def _extract_iex_calls(command: str) -> list[str]:
    """Scan command text outside quotes for `iex(...)` / `invoke-expression(...)` calls."""
    results: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_double = False
    double_quote_start = -1
    at_cmd_start = True

    while i < n:
        ch = command[i]

        if in_single:
            if ch == "'":
                if i + 1 < n and command[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == "\\" and _is_win_path_closing_quote(command, double_quote_start, i):
                i += 1
                continue
            if ch in ("\\", "`") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
                double_quote_start = -1
            i += 1
            continue

        if ch == "@":
            hs = _find_ps_here_string_end(command, i)
            if hs is not None:
                i = hs[0]
                at_cmd_start = False
                continue

        delim_len = _is_segment_delimiter_at(command, i)
        if delim_len > 0:
            i += delim_len
            at_cmd_start = True
            continue

        if at_cmd_start:
            if ch in (" ", "\t"):
                i += 1
                continue
            m = _IEX_NO_SPACE_RE.match(command[i:])
            if m:
                open_idx = i + m.end() - 1
                inner = _extract_balanced_parens(command, open_idx)
                if inner is not None:
                    unquoted = strip_shell_quotes(inner.strip()).strip()
                    if unquoted:
                        results.append(unquoted)
                i = open_idx + 1
                at_cmd_start = True
                continue
            at_cmd_start = False

        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and command[i + 1] in ("'", '"', ";", "|", "&", "\\", "\n"):
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
            double_quote_start = i

        i += 1

    return results


def _decode_ps_encoded_command(encoded: str) -> str | None:
    """Safely decode a PowerShell UTF-16LE Base64 encoded command token."""
    raw = strip_shell_quotes(encoded).strip()
    if not raw or not _BASE64_RE.fullmatch(raw):
        return None
    # Guard against obviously non-base64 tiny fragments.
    if len(raw) < 4:
        return None

    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded_bytes = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return None

    if not decoded_bytes or len(decoded_bytes) % 2 != 0:
        return None

    try:
        text = decoded_bytes.decode("utf-16-le")
    except UnicodeDecodeError:
        return None

    text = text.lstrip("\ufeff").rstrip("\x00").strip()
    if not text:
        return None

    printable_count = sum(1 for c in text if c.isprintable() or c in ("\t", "\r", "\n"))
    if printable_count / len(text) < 0.85:
        return None

    return text


def _extract_wrapper_from_segment(segment: str) -> list[str]:
    """Extract direct inner command(s) from a single shell segment."""
    tokens, _ok = tokenize_shell_segment(segment)
    if not tokens:
        return []

    exe = _basename_lower(tokens[0])
    extracted: list[str] = []

    if exe in _PS_EXES:
        i = 1
        while i < len(tokens):
            flag = strip_shell_quotes(tokens[i]).lower()
            if flag in _PS_COMMAND_FLAGS:
                if i + 1 < len(tokens):
                    if i + 2 == len(tokens):
                        inner = strip_shell_quotes(tokens[i + 1]).strip()
                    else:
                        inner = " ".join(tokens[i + 1 :]).strip()
                        inner = strip_shell_quotes(inner).strip()
                    if inner:
                        extracted.append(inner)
                break
            if flag in _PS_ENCODED_FLAGS:
                if i + 1 < len(tokens):
                    decoded = _decode_ps_encoded_command(tokens[i + 1])
                    if decoded:
                        extracted.append(decoded)
                break
            if flag in _PS_VALUE_FLAGS:
                i += 2
                continue
            i += 1
        return extracted

    if exe in _CMD_EXES:
        i = 1
        while i < len(tokens):
            flag = strip_shell_quotes(tokens[i]).lower()
            if flag in ("/c", "/k"):
                if i + 1 < len(tokens):
                    if i + 2 == len(tokens):
                        inner = strip_shell_quotes(tokens[i + 1]).strip()
                    else:
                        inner = " ".join(tokens[i + 1 :]).strip()
                        if inner.startswith('""') and inner.endswith('""') and len(inner) >= 4:
                            inner = inner[2:-2].strip()
                        elif inner.startswith('"') and inner.endswith('"') and len(inner) >= 2:
                            inner = inner[1:-1].strip()
                    if inner:
                        extracted.append(inner)
                break
            i += 1
        return extracted

    if exe in _SH_EXES:
        i = 1
        while i < len(tokens):
            flag = strip_shell_quotes(tokens[i])
            if flag == "-c" or (flag.startswith("-") and "c" in flag[1:] and not flag.startswith("--")):
                if i + 1 < len(tokens):
                    if i + 2 == len(tokens):
                        inner = strip_shell_quotes(tokens[i + 1]).strip()
                    else:
                        inner = " ".join(tokens[i + 1 :]).strip()
                    if inner:
                        extracted.append(inner)
                break
            if flag == "--":
                break
            i += 1
        return extracted

    if exe in _IEX_CMDS:
        if len(tokens) >= 2:
            rest = " ".join(tokens[1:]).strip()
            # Strip enclosing parentheses if present (e.g. `iex ("git status")`).
            if rest.startswith("(") and rest.endswith(")"):
                rest = rest[1:-1].strip()
            unquoted = strip_shell_quotes(rest).strip()
            if unquoted:
                extracted.append(unquoted)
        return extracted

    # Handle `iex("...")` / `invoke-expression("...")` with no space before `(`.
    stripped_seg = segment.strip()
    m = _IEX_NO_SPACE_RE.match(stripped_seg)
    if m:
        inner = _extract_balanced_parens(stripped_seg, m.end() - 1)
        if inner is not None:
            unquoted = strip_shell_quotes(inner.strip()).strip()
            if unquoted:
                extracted.append(unquoted)
        return extracted

    return []


def detect_wrapper_commands(command: str) -> list[str]:
    """Extract inner commands from shell wrappers and encoded PowerShell payloads.

    Supports ``powershell`` / ``pwsh`` (``-Command``, ``-c``, ``-EncodedCommand``,
    ``-enc``, ``-enco``, ``-ec``, ``-e`` and unambiguous prefixes), ``cmd`` /
    ``cmd.exe`` (``/c``), ``bash`` / ``sh`` (``-c``), and ``iex`` /
    ``Invoke-Expression`` (including ``iex("...")`` with no space before ``(``).
    Performs bounded iterative expansion (depth cap = 4) with deduplication to
    avoid infinite recursion.
    """
    if not command:
        return []

    results: list[str] = []
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(command, 0)]

    while queue:
        current, depth = queue.pop(0)
        if depth >= _MAX_WRAPPER_DEPTH:
            continue

        normalized = normalize_ps_command(current)
        for inner in _extract_iex_calls(normalized):
            if inner and inner not in seen:
                seen.add(inner)
                results.append(inner)
                queue.append((inner, depth + 1))

        segments = split_shell_segments(normalized)
        for seg_idx, seg in enumerate(segments):
            for inner in _extract_wrapper_from_segment(seg):
                if inner and inner not in seen:
                    seen.add(inner)
                    results.append(inner)
                    queue.append((inner, depth + 1))

            # Handle piped `... | iex` / `... | Invoke-Expression` (including here-strings).
            if seg_idx > 0:
                seg_tokens, _ok = tokenize_shell_segment(seg)
                if len(seg_tokens) == 1 and _basename_lower(seg_tokens[0]) in _IEX_CMDS:
                    prev_seg = segments[seg_idx - 1]
                    prev_tokens, _prev_ok = tokenize_shell_segment(prev_seg)
                    if len(prev_tokens) >= 2 and _basename_lower(prev_tokens[0]) in _ECHO_PIPE_CMDS:
                        piped_inner = strip_shell_quotes(" ".join(prev_tokens[1:]).strip()).strip()
                    else:
                        piped_inner = strip_shell_quotes(prev_seg.strip()).strip()
                    if piped_inner and piped_inner not in seen:
                        seen.add(piped_inner)
                        results.append(piped_inner)
                        queue.append((piped_inner, depth + 1))

    return results


def is_python_redirect_or_comparison(segment: str) -> bool:
    """Return True if a segment looks like a Python comparison/redirect context."""
    stripped = segment.strip()
    if not stripped:
        return False

    tokens, _ok = tokenize_shell_segment(stripped)
    if not tokens:
        return False

    exe = _basename_lower(tokens[0])
    if exe in _PYTHON_EXES:
        for idx, tok in enumerate(tokens[1:], start=1):
            flag = strip_shell_quotes(tok)
            if flag == "-c" and idx + 1 < len(tokens):
                code = strip_shell_quotes(tokens[idx + 1])
                if any(ch in code for ch in ("<", ">")) or _COMPARISON_OP_RE.search(code):
                    return True
                # If the remaining args contain a comparison or angle bracket.
                rest = " ".join(tokens[idx + 1 :])
                if any(ch in rest for ch in ("<", ">")) or _COMPARISON_OP_RE.search(rest):
                    return True
                return False

    if _COMPARISON_OP_RE.search(stripped):
        return True

    return False
