"""Plain-English CLI error recovery hints for top downstream failure modes.

Strictly lightweight Python 3.10+ stdlib only (zero heavy imports on the happy
path; ``traceback`` is lazy-imported only when verbose/debug mode is enabled).
"""
from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

_GH_AUTH_RE = re.compile(
    r"(gh auth login"
    r"|not logged into any github hosts"
    r"|to get started with github cli"
    r"|http 401[:\s]+bad credentials"
    r"|\bgh_token\b"
    r"|github_token.*(?:missing|invalid|unauthorized|expired))",
    re.IGNORECASE,
)

_CLAUDE_AUTH_RE = re.compile(
    r"(claude\s+(?:auth\s+)?login"
    r"|anthropic_api_key"
    r"|claude[^\n]{0,80}(?:not logged in|unauthenticated|unauthorized|401|api key|login|auth))",
    re.IGNORECASE,
)

_CODEX_AUTH_RE = re.compile(
    r"(codex\s+(?:auth\s+)?login"
    r"|openai_api_key"
    r"|codex[^\n]{0,80}(?:not logged in|unauthenticated|unauthorized|401|api key|login|auth))",
    re.IGNORECASE,
)

_GIT_INDEX_LOCK_RE = re.compile(
    r"(\.git[/\\]index\.lock|unable to create[^\n]{0,120}index\.lock)",
    re.IGNORECASE,
)

_LOCK_PATH_RE = re.compile(
    r"((?:[A-Za-z0-9_.\-/\\]+)?\.lock)\b",
    re.IGNORECASE,
)

_BOM_JSON_RE = re.compile(
    r"(unexpected utf-8 bom|decode using utf-8-sig)",
    re.IGNORECASE,
)

_NETWORK_ERR_TYPES = frozenset(
    {
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "URLError",
        "gaierror",
        "HTTPError",
    }
)

_NETWORK_MSG_RE = re.compile(
    r"(temporary failure in name resolution"
    r"|getaddrinfo failed"
    r"|network is unreachable"
    r"|name or service not known"
    r"|failed to establish a new connection"
    r"|nodename nor servname provided"
    r"|connection refused"
    r"|connection reset by peer"
    r"|remote end closed connection"
    r"|max retries exceeded with url)",
    re.IGNORECASE,
)

_NETWORK_TIMEOUT_RE = re.compile(
    r"(timed out|timeout|urlerror|http|https|socket|network|dns|connect)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ErrorHint:
    """Actionable plain-English explanation and 1-line fix for a CLI error."""

    code: str
    summary: str
    fix: str
    detail: str = ""


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        nxt = cur.__cause__ if cur.__cause__ is not None else cur.__context__
        cur = nxt
    return chain


def _combined_text(exc: BaseException) -> str:
    parts: list[str] = []
    for item in _exception_chain(exc):
        msg = str(item).strip()
        if msg:
            parts.append(msg)
        for attr in ("stderr", "stdout", "reason", "filename"):
            val = getattr(item, attr, None)
            if isinstance(val, bytes):
                text = val.decode("utf-8", errors="replace").strip()
            elif val is not None:
                text = str(val).strip()
            else:
                text = ""
            if text:
                parts.append(text)
    return "\n".join(parts)


def _match_lockfile_hint(chain: list[BaseException], text: str) -> ErrorHint | None:
    if _GIT_INDEX_LOCK_RE.search(text):
        return ErrorHint(
            code="stale_git_index_lock",
            summary="A stale Git lock file (.git/index.lock) is blocking this command.",
            fix="rm -f .git/index.lock",
            detail="Make sure no other git process is running, then remove the stale lock file.",
        )

    is_file_exists = any(isinstance(item, FileExistsError) for item in chain)
    if is_file_exists or "lock file" in text.lower() or "lockfile" in text.lower():
        lock_match = _LOCK_PATH_RE.search(text)
        if lock_match:
            lock_path = lock_match.group(1)
            return ErrorHint(
                code="stale_lockfile",
                summary=f"A stale lock file ({lock_path}) is blocking this command.",
                fix=f"rm -f {lock_path}",
                detail="Verify no active process holds the lock, then remove it and retry.",
            )
    return None


def _match_network_hint(chain: list[BaseException], text: str) -> ErrorHint | None:
    for item in chain:
        cls_names = {cls.__name__ for cls in type(item).__mro__}
        if cls_names & _NETWORK_ERR_TYPES:
            return ErrorHint(
                code="network_error",
                summary="Could not reach the network service needed for this command.",
                fix="Check your internet connection/VPN/proxy and retry (or pass --verbose for details).",
            )
        if isinstance(item, TimeoutError) and _NETWORK_TIMEOUT_RE.search(text):
            return ErrorHint(
                code="network_timeout",
                summary="A network request timed out before completing.",
                fix="Check your internet connection/VPN/proxy and retry the command.",
            )

    if _NETWORK_MSG_RE.search(text):
        return ErrorHint(
            code="network_error",
            summary="Could not reach the network service needed for this command.",
            fix="Check your internet connection/VPN/proxy and retry (or pass --verbose for details).",
        )
    return None


def match_error_hint(exc: BaseException) -> ErrorHint | None:
    """Return an ``ErrorHint`` if ``exc`` matches a known top failure mode."""
    chain = _exception_chain(exc)
    text = _combined_text(exc)

    if _BOM_JSON_RE.search(text):
        return ErrorHint(
            code="json_utf8_bom",
            summary="A JSON file contains a UTF-8 BOM header and could not be parsed.",
            fix='python -c "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text(encoding=\'utf-8-sig\'), encoding=\'utf-8\')" <file.json>',
            detail="Re-save the file as UTF-8 without BOM and re-run the command.",
        )

    lock_hint = _match_lockfile_hint(chain, text)
    if lock_hint is not None:
        return lock_hint

    if _GH_AUTH_RE.search(text):
        return ErrorHint(
            code="gh_auth_missing",
            summary="GitHub CLI (gh) is not authenticated or credentials were rejected.",
            fix="gh auth login",
        )

    if _CLAUDE_AUTH_RE.search(text):
        return ErrorHint(
            code="claude_auth_missing",
            summary="Claude CLI is not authenticated or missing API credentials.",
            fix="claude auth login",
        )

    if _CODEX_AUTH_RE.search(text):
        return ErrorHint(
            code="codex_auth_missing",
            summary="Codex CLI is not authenticated or missing API credentials.",
            fix="codex login",
        )

    return _match_network_hint(chain, text)


def is_verbose_error_mode(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when ``--verbose`` or ``FRACTALPUS_DEBUG`` is enabled."""
    effective_argv = sys.argv[1:] if argv is None else argv
    if "--verbose" in effective_argv:
        return True
    effective_env = os.environ if env is None else env
    raw = str(effective_env.get("FRACTALPUS_DEBUG", "")).strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def resolve_nonzero_exit_code(exc: BaseException) -> int:
    """Return a guaranteed non-zero exit code for ``exc``."""
    rc = getattr(exc, "returncode", None)
    if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
        return rc
    return 1


def format_error_hint(
    hint: ErrorHint,
    exc: BaseException | None = None,
    *,
    verbose: bool = False,
) -> str:
    """Format a concise plain-English hint, appending traceback only if verbose."""
    lines = [
        f"Error: {hint.summary}",
        f"Fix: {hint.fix}",
    ]
    if hint.detail:
        lines.append(f"Note: {hint.detail}")
    if verbose:
        import traceback

        tb_text = ""
        if exc is not None:
            tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
        else:
            tb_text = traceback.format_exc().rstrip()
        if tb_text and tb_text != "NoneType: None":
            lines.append("")
            lines.append(tb_text)
    else:
        lines.append("Tip: Re-run with --verbose or FRACTALPUS_DEBUG=1 for the full traceback.")
    return "\n".join(lines) + "\n"
