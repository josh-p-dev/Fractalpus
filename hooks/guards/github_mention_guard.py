"""Pure-stdlib PreToolUse guard cell for GitHub mention hygiene.

Blocks unescaped internal Fractalpus role/bus handles (e.g. @cos, @l0, @skeptic)
in public GitHub-facing writes (`gh pr/issue/release create|edit|comment`,
`git commit -m`) so GitHub never pings unrelated strangers or lists them as
release contributors.

Also provides `sanitize_release_notes(text)` for `.github/workflows/release.yml`
to scrub bare internal handles from auto-generated or CHANGELOG release notes
before publishing.

Pure Python 3.10+ stdlib only, zero `fractalpus.*` imports (passes
`python -I -S -B` isolation canary). LF line endings.
"""

from __future__ import annotations

import importlib.util
import re
import shlex
import sys
import types
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent.parent

_COMMAND_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
    "exec_command",
    "terminal",
})

_COMMAND_ARG_KEYS: tuple[str, ...] = (
    "CommandLine",
    "command",
    "cmd",
    "command_line",
    "script",
)

# Internal Fractalpus bus/role handles that must never be bare-mentioned on GitHub.
_INTERNAL_HANDLE_RE = re.compile(
    r"(?<![A-Za-z0-9_/`])@"
    r"(cos(?:-\d+)?|chief[_-]of[_-]staff|l[0-3]|skeptic|researcher|builder|"
    r"verifier|architect|coordinator|sniper|autopilot)"
    r"\b(?![/.])",
    re.IGNORECASE,
)

# Strict variant for PR/issue/release titles and git commit subject lines where
# GitHub does NOT treat backticks as escaping @mentions in all contexts.
_INTERNAL_HANDLE_STRICT_RE = re.compile(
    r"(?<![A-Za-z0-9_/])@"
    r"(cos(?:-\d+)?|chief[_-]of[_-]staff|l[0-3]|skeptic|researcher|builder|"
    r"verifier|architect|coordinator|sniper|autopilot)"
    r"\b(?![/.])",
    re.IGNORECASE,
)

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")

_GH_WRITE_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset({
    ("pr", "create"),
    ("pr", "edit"),
    ("pr", "comment"),
    ("issue", "create"),
    ("issue", "edit"),
    ("issue", "comment"),
    ("release", "create"),
    ("release", "edit"),
})

_GH_TITLE_FLAGS: frozenset[str] = frozenset({"--title", "-t"})
_GH_BODY_FLAGS: frozenset[str] = frozenset({"--body", "-b", "--notes", "-n"})


def _safe_replacement(handle_stem: str) -> str:
    """Map an internal handle stem (without leading '@') to a safe human label."""
    low = handle_stem.lower()
    if low == "cos" or low.startswith("cos-") or low in {"chief_of_staff", "chief-of-staff"}:
        return "chief-of-staff"
    if len(low) == 2 and low[0] == "l" and low[1] in "0123":
        return low.upper()
    return low


def _strip_markdown_code(text: str) -> str:
    """Replace fenced code blocks and inline code spans with spaces."""
    without_fences = _FENCED_CODE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", without_fences)


def find_internal_mentions(text: str, *, strict: bool = False) -> list[tuple[str, str]]:
    """Return list of `(matched_handle, safe_replacement)` tuples found in `text`.

    When `strict=True` (titles and commit subjects), backticks do NOT escape mentions.
    When `strict=False` (markdown bodies), fenced code blocks and inline backticks are ignored.
    """
    if "@" not in text:
        return []
    haystack = text if strict else _strip_markdown_code(text)
    pattern = _INTERNAL_HANDLE_STRICT_RE if strict else _INTERNAL_HANDLE_RE
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in pattern.finditer(haystack):
        raw = match.group(0)
        stem = match.group(1)
        key = raw.lower()
        if key not in seen:
            seen.add(key)
            found.append((raw, _safe_replacement(stem)))
    return found


def sanitize_release_notes(text: str) -> str:
    """Replace bare internal role handles in release notes with safe human labels.

    Preserves legitimate GitHub usernames (e.g. `@josh-p-dev`), email addresses,
    scoped npm packages, and code spans.
    """
    if "@" not in text:
        return text

    # Split on fenced code blocks and inline code spans so code stays untouched.
    token_re = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)
    parts = token_re.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside fenced or inline code
            out.append(part)
        else:
            out.append(
                _INTERNAL_HANDLE_RE.sub(
                    lambda m: _safe_replacement(m.group(1)),
                    part,
                )
            )
    return "".join(out)


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command line into segments on `;`, `&&`, `||`, or newlines outside quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in ";\n":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
            if ch in "&|" and i + 1 < n and command[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize(segment: str) -> list[str]:
    """Tokenize a shell segment, falling back to non-POSIX or whitespace split on quote errors."""
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        try:
            return shlex.split(segment, posix=False)
        except ValueError:
            return segment.split()


def _normalize_exe(token: str) -> str:
    """Return lowercase basename without `.exe` for a command token."""
    base = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base.removesuffix(".exe")


def _inspect_gh_tokens(tokens: list[str]) -> list[tuple[str, str, str]]:
    """Inspect a `gh ...` command token list. Returns `(context, handle, replacement)`."""
    if len(tokens) < 3:
        return []
    sub1 = tokens[1].lower()
    sub2 = tokens[2].lower()
    if (sub1, sub2) not in _GH_WRITE_SUBCOMMANDS:
        return []

    violations: list[tuple[str, str, str]] = []
    i = 3
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        flag = tok
        val: str | None = None
        if "=" in tok and tok.startswith("-"):
            flag, val = tok.split("=", 1)

        if flag in _GH_TITLE_FLAGS:
            if val is None and i + 1 < n:
                i += 1
                val = tokens[i]
            if val:
                for handle, repl in find_internal_mentions(val, strict=True):
                    violations.append((f"gh {sub1} {sub2} {flag}", handle, repl))
        elif flag in _GH_BODY_FLAGS:
            if val is None and i + 1 < n:
                i += 1
                val = tokens[i]
            if val:
                for handle, repl in find_internal_mentions(val, strict=False):
                    violations.append((f"gh {sub1} {sub2} {flag}", handle, repl))
        i += 1
    return violations


def _inspect_git_commit_tokens(tokens: list[str]) -> list[tuple[str, str, str]]:
    """Inspect a `git ... commit ...` token list. Returns `(context, handle, replacement)`."""
    # Find `commit` subcommand (skipping leading `git -C <dir>` style flags)
    commit_idx = -1
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "commit":
            commit_idx = i
            break
        if tok in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if commit_idx < 0:
        return []

    violations: list[tuple[str, str, str]] = []
    msg_index = 0
    i = commit_idx + 1
    while i < n:
        tok = tokens[i]
        val: str | None = None
        is_msg = False

        if tok in {"-m", "--message"}:
            is_msg = True
            if i + 1 < n:
                i += 1
                val = tokens[i]
        elif tok.startswith("--message="):
            is_msg = True
            val = tok.split("=", 1)[1]
        elif tok.startswith("-m") and len(tok) > 2:
            is_msg = True
            val = tok[2:]
        elif (
            tok.startswith("-")
            and not tok.startswith("--")
            and tok.endswith("m")
            and len(tok) > 2
            and tok[1:-1].isalpha()
        ):
            # Combined short flags like `-am "subject"`
            is_msg = True
            if i + 1 < n:
                i += 1
                val = tokens[i]

        if is_msg and val:
            lines = val.splitlines()
            if msg_index == 0 and lines:
                # Subject line: strict (even backticked @handles are blocked)
                for handle, repl in find_internal_mentions(lines[0], strict=True):
                    violations.append(("git commit -m", handle, repl))
                if len(lines) > 1:
                    body = "\n".join(lines[1:])
                    for handle, repl in find_internal_mentions(body, strict=False):
                        violations.append(("git commit -m body", handle, repl))
            else:
                for handle, repl in find_internal_mentions(val, strict=False):
                    violations.append(("git commit -m body", handle, repl))
            msg_index += 1
        i += 1
    return violations


def inspect_command(command: str) -> list[tuple[str, str, str]]:
    """Inspect a shell command string for unescaped internal GitHub mentions.

    Fast-path returns `[]` in microseconds when `@` is absent or neither `gh`
    nor `git` appears in the command.
    """
    if not command or "@" not in command:
        return []
    low = command.lower()
    if "gh" not in low and "git" not in low:
        return []

    violations: list[tuple[str, str, str]] = []
    for segment in _split_shell_segments(command):
        if "@" not in segment:
            continue
        tokens = _tokenize(segment)
        if not tokens:
            continue
        # Skip leading env assignments or wrappers like `env`
        start = 0
        while start < len(tokens) and ("=" in tokens[start] and not tokens[start].startswith("-")):
            start += 1
        if start >= len(tokens):
            continue
        sub_tokens = tokens[start:]
        exe = _normalize_exe(sub_tokens[0])
        if exe == "gh":
            violations.extend(_inspect_gh_tokens(sub_tokens))
        elif exe == "git":
            violations.extend(_inspect_git_commit_tokens(sub_tokens))
    return violations


def _load_envelope() -> Any:
    cached = sys.modules.get("hooks._hook_envelope")
    if cached is not None:
        return cached
    if "hooks" not in sys.modules:
        pkg = types.ModuleType("hooks")
        pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        pkg.__package__ = "hooks"
        sys.modules["hooks"] = pkg
    env_path = _HOOKS_DIR / "_hook_envelope.py"
    spec = importlib.util.spec_from_file_location("hooks._hook_envelope", str(env_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {env_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks._hook_envelope"] = mod
    spec.loader.exec_module(mod)
    return mod


def _extract_command(payload: dict[str, Any], event: Any | None = None) -> str:
    tool_input = getattr(event, "tool_input", None) if event is not None else None
    if not isinstance(tool_input, dict):
        raw_in = payload.get("tool_input") or payload.get("toolInput") or payload.get("input") or {}
        tool_input = raw_in if isinstance(raw_in, dict) else {}
    for key in _COMMAND_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    event: Any | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse payload and fail-closed on bare internal GitHub mentions."""
    if not isinstance(payload, dict) or not payload:
        return {}
    env = _load_envelope()
    if event is None:
        event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    tool_lower = str(getattr(event, "tool_name", "") or "").strip().lower()
    if tool_lower not in _COMMAND_TOOLS:
        return {}

    command = _extract_command(payload, event=event)
    violations = inspect_command(command)
    if not violations:
        return {}

    ctx, handle, _replacement = violations[0]
    suggestions = ", ".join(f"{h} -> {r}" for _, h, r in violations[:3])
    reason = (
        f"[GITHUB-MENTION-HYGIENE] Blocked {ctx}: internal handle `{handle}` would ping an "
        f"unrelated GitHub user. Use plain text instead ({suggestions})."
    )
    return env.format_hook_response(
        decision="deny",
        reason=reason,
        harness=event.harness,
        event_type=env.EventType.PRE_TOOL_USE,
    )
