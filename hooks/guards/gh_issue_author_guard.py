"""Self-registering PreToolUse guard cell steering raw `gh issue create` calls.

Pure Python 3.10+ stdlib only, zero subprocesses, zero network calls, and a
sub-millisecond fast path for all non-`gh issue create` commands.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response

_MIN_BODY_CHARS = 80
_HEADING_OR_LIST_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+\S+|[-*]\s+\S+|\d+\.\s+\S+)")

# Lightweight S0 Bucket-A secret/token detection (no external deps).
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("openai_or_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

# Lightweight S0 local host path detection (Bucket-A public hygiene).
_LOCAL_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'`]+)|(?:/Users/[^\s\"'`]+)|(?:/home/[A-Za-z0-9._-]+/[^\s\"'`]+)"
)


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command line into segments outside quotes."""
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
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        try:
            return shlex.split(segment, posix=False)
        except ValueError:
            return segment.split()


def _normalize_exe(token: str) -> str:
    base = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base.removesuffix(".exe")


def _extract_flag_value(tokens: list[str], short_flags: set[str], long_flags: set[str]) -> str | None:
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if tok in short_flags or tok in long_flags:
            if i + 1 < n:
                return tokens[i + 1]
            return None
        for lf in long_flags:
            prefix = f"{lf}="
            if tok.startswith(prefix):
                return tok[len(prefix) :]
        i += 1
    return None


def _check_body_file(body_path_str: str, ws_root: Path | None) -> tuple[bool, str]:
    """Run lightweight S0 structural & Bucket-A airlock checks on `--body-file`."""
    raw = body_path_str.strip().strip('"').strip("'")
    if not raw:
        return False, "empty --body-file path"
    path = Path(raw)
    if not path.is_absolute() and ws_root is not None:
        candidate = ws_root / path
        if candidate.is_file():
            path = candidate
    if not path.is_file():
        return False, f"--body-file `{raw}` does not exist locally"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"--body-file `{raw}` is not readable ({exc})"

    stripped = text.strip()
    if len(stripped) < _MIN_BODY_CHARS:
        return False, f"--body-file `{raw}` is too hollow ({len(stripped)} chars < {_MIN_BODY_CHARS})"
    if not _HEADING_OR_LIST_RE.search(stripped):
        return False, f"--body-file `{raw}` lacks Living Spec markdown structure (heading or list)"

    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(stripped):
            return False, f"--body-file `{raw}` failed Bucket-A airlock (potential {label})"
    if _LOCAL_PATH_RE.search(stripped):
        return False, f"--body-file `{raw}` failed Bucket-A airlock (local host path detected)"
    return True, ""


def _inspect_gh_issue_create(cmd_text: str, ws_root: Path | None) -> tuple[str | None, str]:
    """Return `(deny_reason, repo_hint)` if command invokes disallowed raw `gh issue create`."""
    if not cmd_text:
        return None, "owner/repo"
    low = cmd_text.lower()
    if "gh" not in low or "issue" not in low or "create" not in low:
        return None, "owner/repo"

    for segment in _split_shell_segments(cmd_text):
        seg_low = segment.lower()
        if "gh" not in seg_low or "issue" not in seg_low or "create" not in seg_low:
            continue
        tokens = _tokenize(segment)
        start = 0
        while start < len(tokens) and "=" in tokens[start] and not tokens[start].startswith("-"):
            start += 1
        sub = tokens[start:]
        if len(sub) < 3:
            continue
        if _normalize_exe(sub[0]) != "gh":
            continue
        if sub[1].lower() != "issue" or sub[2].lower() != "create":
            continue

        rest = sub[3:]
        if any(tok == "--hotfix" or tok.startswith("--hotfix=") for tok in rest):
            continue

        repo = _extract_flag_value(rest, {"-R"}, {"--repo"}) or "owner/repo"
        body_file = _extract_flag_value(rest, {"-F"}, {"--body-file"})
        if body_file is not None:
            ok, err = _check_body_file(body_file, ws_root)
            if ok:
                continue
            return (
                (
                    f"[GH-ISSUE-AUTHOR-GUARD] Blocked raw `gh issue create` ({err}). "
                    f'Fix (1 line): fractalpus board create -R {repo} --title "..." --auto-enrich'
                ),
                repo,
            )

        return (
            (
                "[GH-ISSUE-AUTHOR-GUARD] Blocked raw `gh issue create` — hollow/unstructured issue creation "
                "bypasses Living Spec authoring. "
                f'Fix (1 line): fractalpus board create -R {repo} --title "..." --auto-enrich '
                "(or pass --hotfix / a valid --body-file <path>)."
            ),
            repo,
        )
    return None, "owner/repo"


@register_guard(priority=50, phases=("PreToolUse",))
def check_gh_issue_author_guard(ctx: GuardContext) -> dict[str, Any] | None:
    """Block/steer raw hollow `gh issue create` calls while keeping a `<2ms` fast path."""
    if not ctx.is_cmd or not ctx.cmd_text:
        return None
    reason, _repo = _inspect_gh_issue_create(ctx.cmd_text, ctx.ws_root)
    if reason is not None:
        return _deny_response(reason, ctx.harness)
    return None
