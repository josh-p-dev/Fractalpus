"""Autonomic JIT SmartScript Distiller.

Zero-cost ($0) PostToolUse hook engine that records normalized, sanitized shell
tool executions to ``.ops/trajectories.wal.jsonl`` and automatically compiles,
shadow-verifies, and activates deterministic SmartScripts when a multi-step
workflow motif occurs ``>= 2x``.

Pure Python 3.10+ stdlib only; zero external dependencies; zero import-time
side effects; wheel-safe (``PYTHONPATH=""``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Sequence

__all__ = [
    "SHELL_TOOL_NAMES",
    "USER_HOME_ALLOWLIST_TOOLS",
    "is_autonomic_jit_enabled",
    "jit_argv_rejection_reason",
    "normalize_user_home_in_argv",
    "resolve_user_home_in_argv",
    "sanitize_and_parse_command",
    "split_and_sanitize_shell_chain",
    "propose_hybrid_parameterization",
    "process_post_tool_use",
]

USER_HOME_ALLOWLIST_TOOLS: frozenset[str] = frozenset(
    {"git", "blood", "python", "python3", "py", "fractalpus", "gh"}
)
_USER_HOME_PREFIX_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+|/(?:Users|home)/[^/\s'\"]+)",
    re.IGNORECASE,
)
_PLAIN_TEXT_EXIT_CODE_RE = re.compile(
    r"(?i)\bcommand\s+exited\s+with\s+(?:exit\s+)?code\s+(-?\d+)\b"
)
_CHAIN_FAILURE_MARKER_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?im)(?:^|\n)\s*fatal\s*:"),
    re.compile(r"(?im)(?:^|\n)\s*error\s*:"),
    re.compile(r"(?im)traceback\s*\(most recent call last\)"),
    re.compile(
        r"(?im)(?:^|\n)\s*(?:exception|syntaxerror|typeerror|valueerror|runtimeerror|"
        r"importerror|modulenotfounderror|filenotfounderror|permissionerror|oserror|"
        r"assertionerror|attributeerror|keyerror|nameerror|subprocesserror)\s*:"
    ),
    re.compile(r"(?i)\bcommand\s+exited\s+with\s+(?:exit\s+)?code\s+[1-9]\d*\b"),
    re.compile(r"(?i)\bexit(?:ed)?\s+(?:with\s+)?(?:status|code)\s+[1-9]\d*\b"),
    re.compile(r"(?i)\bfailed\s+with\s+exit\s+code\s+[1-9]\d*\b"),
    re.compile(r"(?i)\bnot recognized as (?:an internal or external command|the name of a cmdlet)"),
    re.compile(r"(?i)\bcommand not found\b"),
    re.compile(r"(?i)\bno such file or directory\b"),
    re.compile(r"(?i)\bunrecognized arguments?\b"),
)

SHELL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "run_command",
        "bash",
        "execute_command",
        "shell",
        "powershell",
        "pwsh",
        "cmd",
        "exec_command",
        "terminal",
    }
)

_DISABLE_VALUES: frozenset[str] = frozenset({"0", "false", "off", "no"})
_ENABLE_VALUES: frozenset[str] = frozenset({"1", "true", "on", "yes"})
_TRIVIAL_NOOP_COMMANDS: frozenset[str] = frozenset({"echo", "true", "pass", ":", "nop"})
_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {"ok", "success", "successful", "succeeded", "completed"}
)
_RESULT_KEYS = ("toolResult", "tool_result", "tool_response", "tool_output", "response", "result", "output")

_TAIL_MAX_BYTES: int = 65536
_TAIL_MAX_RECORDS: int = 200
_LOCK_MAX_RETRIES: int = 10
_LOCK_RETRY_SLEEP_S: float = 0.01

# ---------------------------------------------------------------------------
# Fail-closed security regexes
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_openai_key", re.compile(r"sk-[A-Za-z0-9_-]{8,}")),
    ("secret_google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{16,}")),
    ("secret_github_pat", re.compile(r"ghp_[A-Za-z0-9]{16,}")),
    ("secret_github_fine_pat", re.compile(r"github_pat_[A-Za-z0-9_]{16,}")),
    ("secret_slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}")),
    ("secret_bearer_token", re.compile(r"(?i)Bearer\s+\S{8,}")),
    ("secret_aws_secret", re.compile(r"(?i)AWS_SECRET")),
    ("secret_env_assignment", re.compile(r"(?i)_(?:TOKEN|KEY|SECRET)\s*=")),
    (
        "secret_cli_flag_credential",
        re.compile(
            r"(?i)(?:^|\s)--(?:password|passwd|secret|token|api[-_]?key|access[-_]?token|auth[-_]?token|private[-_]?key)(?:\s|=)"
        ),
    ),
    (
        "secret_credential_assignment",
        re.compile(
            r"(?i)(?:password|passwd|pwd|api[_-]?key|access[_-]?token|auth[_-]?token|\btoken|\bsecret)\s*[:=]"
        ),
    ),
    ("secret_private_key_block", re.compile(r"-----BEGIN .*PRIVATE KEY-----")),
)

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_path_env", re.compile(r"(?:^|[\s/\\'\"=])\.env(?:\.|$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_key", re.compile(r"\.(?:pem|key)(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_ssh", re.compile(r"(?:^|[\s/\\'\"=])\.ssh(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_id_rsa", re.compile(r"(?:^|[\s/\\'\"=])id_rsa(?:\.pub)?(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_id_ed25519", re.compile(r"(?:^|[\s/\\'\"=])id_ed25519(?:\.pub)?(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_credentials_json", re.compile(r"(?:^|[\s/\\'\"=])credentials\.json(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_secrets_dir", re.compile(r"(?:^|[\s/\\'\"=])secrets[/\\]", re.IGNORECASE)),
    ("forbidden_path_aws", re.compile(r"(?:^|[\s/\\'\"=])\.aws(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_gh_config", re.compile(r"(?:^|[\s/\\'\"=])\.config[/\\]gh(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_netrc", re.compile(r"(?:^|[\s/\\'\"=])\.netrc(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_npmrc", re.compile(r"(?:^|[\s/\\'\"=])\.npmrc(?:$|[\s/\\'\"])", re.IGNORECASE)),
    ("forbidden_path_pypirc", re.compile(r"(?:^|[\s/\\'\"=])\.pypirc(?:$|[\s/\\'\"])", re.IGNORECASE)),
)

_HOST_USER_PATH_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+(?:[/\\][^\s'\"]*)?|/(?:Users|home)/[^/\s'\"]+(?:/[^\s'\"]*)?))",
    re.IGNORECASE,
)

_DESTRUCTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("destructive_rm_rf_root_or_home", re.compile(r"(?i)\brm\s+-(?:rf|fr)\s+(?:/\*?|~(?:/|$|\s))")),
    (
        "destructive_remove_item_recurse_force",
        re.compile(r"(?i)\bRemove-Item\b(?=.*-Recurse\b)(?=.*-Force\b)"),
    ),
    ("destructive_del_sq", re.compile(r"(?i)\bdel\s+/s\s+/q\b|\bdel\s+/q\s+/s\b")),
    ("destructive_rd_sq", re.compile(r"(?i)\b(?:rd|rmdir)\s+/s\s+/q\b|\b(?:rd|rmdir)\s+/q\s+/s\b")),
    ("destructive_format", re.compile(r"(?i)(?:^|\s)format\s+")),
    ("destructive_mkfs", re.compile(r"(?i)\bmkfs\b")),
    ("destructive_dd", re.compile(r"(?i)\bdd\s+if=")),
    ("destructive_git_force_push", re.compile(r"(?i)\bgit\s+push\b.*(?:\s--force\b|\s-f\b)")),
    ("safety_rail_no_verify", re.compile(r"(?i)(?:^|\s)--no-verify(?:$|\s)")),
    ("safety_rail_eval_exec", re.compile(r"\b(?:eval|exec)\s*\(")),
    ("destructive_curl_pipe_shell", re.compile(r"(?i)\b(?:curl|wget)\b.*\|\s*(?:sh|bash)\b")),
    ("destructive_iwr_pipe_iex", re.compile(r"(?i)\biwr\b.*\|\s*iex\b")),
    ("destructive_invoke_expression", re.compile(r"(?i)\bInvoke-Expression\b|(?:^|\s)iex\s+")),
    (
        "billable_cloud_deploy",
        re.compile(
            r"(?i)\b(?:aws|gcloud|az)\s+(?:deploy|run|ec2|s3|rds|vm|functions|compute|ecs|eks|aks|gke|app|cloudformation|cdk)\b"
        ),
    ),
)

_FORBIDDEN_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        ".env",
        ".ssh",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
        "secrets",
        ".aws",
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_executable(token: str) -> str:
    base = os.path.basename(token.replace("\\", "/")).strip().lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
            break
    return base


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_append_jsonl_fast(path: Path, payload: dict[str, Any]) -> bool:
    """Fast, stdlib-only cross-platform atomic single-line JSONL append."""
    line_bytes = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        for attempt in range(_LOCK_MAX_RETRIES + 1):
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if attempt == _LOCK_MAX_RETRIES:
                    return False
                time.sleep(_LOCK_RETRY_SLEEP_S)

        # Closing this private handle flushes the append and releases its lock.
        fh.seek(0, os.SEEK_END)
        fh.write(line_bytes)
    return True


_POSIX_UNQUOTED_ESCAPES: frozenset[str] = frozenset(
    {" ", "\t", '"', "'", ";", "&", "|", "<", ">", "$", "`"}
)


def _split_shell_chain(command: str) -> tuple[list[str], str | None]:
    """Quote-aware splitter for ``;`` and ``&&`` chains; rejects pipes, redirects, subshells."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if ch in ("\n", "\r"):
            return [], "shell_metacharacter_newline"
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and os.name != "nt" and i + 1 < n:
                buf.append(command[i : i + 2])
                i += 2
                continue
            if ch == "`":
                return [], "shell_metacharacter_backtick"
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return [], "shell_metacharacter_subshell"
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        # Outside quotes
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
        if ch == "\\" and os.name != "nt" and i + 1 < n and command[i + 1] in _POSIX_UNQUOTED_ESCAPES:
            buf.append(command[i : i + 2])
            i += 2
            continue
        if ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                return [], "shell_metacharacter_or"
            return [], "shell_metacharacter_pipe"
        if ch == "&":
            if i + 1 < n and command[i + 1] == "&":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            return [], "shell_metacharacter_ampersand"
        if ch == ";":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue
        if ch == "`":
            return [], "shell_metacharacter_backtick"
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            return [], "shell_metacharacter_subshell"
        if ch in (">", "<"):
            return [], "shell_metacharacter_redirect"
        buf.append(ch)
        i += 1
    if in_single or in_double:
        return [], "unclosed_quote"
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    if not segments:
        return [], "empty_command"
    return segments, None


def normalize_user_home_in_argv(
    argv: Sequence[str],
    repo_root: Path | None = None,
) -> tuple[list[str], str | None]:
    """Scrub host user home paths to ``<USER_HOME>`` for allowlisted CLI tools.

    Fail-closed on forbidden path segments (e.g. ``.ssh``, ``.env``, ``credentials.json``)
    and rejects non-allowlisted tools targeting user paths outside ``repo_root``.
    """
    if not argv:
        return [], "invalid_argv"
    exe_norm = _normalize_executable(argv[0])
    allowlisted = exe_norm in USER_HOME_ALLOWLIST_TOOLS
    normalized: list[str] = []
    for tok in argv:
        if not isinstance(tok, str):
            return [], "invalid_token"
        if _HOST_USER_PATH_RE.search(tok):
            for match in _HOST_USER_PATH_RE.finditer(tok):
                cand = match.group("path")
                if _path_has_forbidden_segment(cand):
                    return [], "forbidden_host_user_path"
                if not allowlisted and not _is_path_strictly_inside_repo(cand, repo_root):
                    return [], "host_user_path_outside_repo"
            if allowlisted:
                tok = _USER_HOME_PREFIX_RE.sub("<USER_HOME>", tok)
        normalized.append(tok)
    return normalized, None


def resolve_user_home_in_argv(
    argv: Sequence[str],
    *,
    repo_root: Path | None = None,
    user_home: Path | None = None,
) -> tuple[list[str], str | None]:
    """Expand ``<USER_HOME>`` placeholders back to ``Path.home()`` at replay time.

    Fail-closed: verifies tool allowlist, rejects ``..`` traversal and forbidden
    segments, and re-runs Bucket-A text, output-path, and inline-interpreter checks
    AFTER expansion.
    """
    if not isinstance(argv, (list, tuple)) or not argv:
        return [], "invalid_argv"
    if any(not isinstance(tok, str) or not tok for tok in argv):
        return [], "invalid_token"
    if not any("<USER_HOME>" in tok for tok in argv):
        return list(argv), None

    exe_norm = _normalize_executable(argv[0])
    if exe_norm not in USER_HOME_ALLOWLIST_TOOLS:
        return [], "user_home_tool_not_allowlisted"

    home_root = (user_home if user_home is not None else Path.home()).resolve()
    home_str = str(home_root).rstrip("/\\")
    expanded_argv: list[str] = []
    for tok in argv:
        if "<USER_HOME>" in tok:
            expanded = tok.replace("<USER_HOME>", home_str)
            if os.name != "nt":
                expanded = expanded.replace("\\", "/")
            path_part = expanded.split("=", 1)[-1]
            segments = [seg for seg in path_part.replace("\\", "/").split("/") if seg]
            if ".." in segments:
                return [], "user_home_path_traversal"
            if _path_has_forbidden_segment(path_part):
                return [], "forbidden_host_user_path"
            bucket_err = _bucket_a_text_rejection_reason(expanded)
            if bucket_err:
                return [], bucket_err
            expanded_argv.append(expanded)
        else:
            expanded_argv.append(tok)

    bucket_all = _bucket_a_text_rejection_reason(" ".join(expanded_argv))
    if bucket_all:
        return [], bucket_all

    output_err = _check_output_paths(expanded_argv, repo_root)
    if output_err:
        return [], output_err

    passthrough_err = _check_inline_interpreter_passthrough(exe_norm, expanded_argv)
    if passthrough_err:
        return [], passthrough_err

    return expanded_argv, None


def _has_unconditional_semicolon(command: str) -> bool:
    """Return True if ``command`` contains an unquoted ``;`` separator."""
    in_single = False
    in_double = False
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and os.name != "nt" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "\\" and os.name != "nt" and i + 1 < n and command[i + 1] in _POSIX_UNQUOTED_ESCAPES:
            i += 2
            continue
        elif ch == ";":
            return True
        i += 1
    return False


def _payload_has_masked_segment_failure(payload: Mapping[str, Any]) -> bool:
    """Detect error/fatal/traceback markers in result text/stderr of unconditional `;` chains."""
    texts: list[str] = []
    pending: list[Mapping[str, Any]] = [payload]
    seen_ids: set[int] = set()
    while pending:
        obj = pending.pop()
        obj_id = id(obj)
        if obj_id in seen_ids:
            continue
        seen_ids.add(obj_id)
        for key in ("stderr", "error", "error_message", "stdout", "output", "text", "message", *_RESULT_KEYS):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                if key == "stderr":
                    texts.append(val)
                    # Non-empty stderr containing failure hints indicates a masked error.
                    low = val.lower()
                    if any(
                        hint in low
                        for hint in ("error", "fatal", "traceback", "failed", "exception", "not found", "denied")
                    ):
                        return True
                else:
                    texts.append(val)
            elif isinstance(val, Mapping) and val:
                pending.append(val)
    for text in texts:
        for pat in _CHAIN_FAILURE_MARKER_RES:
            if pat.search(text):
                return True
    return False


def _has_unquoted_shell_metacharacters(command: str) -> str | None:
    """Quote-aware scanner rejecting any unquoted shell metacharacter or newline."""
    in_single = False
    in_double = False
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if ch in ("\n", "\r"):
            return "shell_metacharacter_newline"
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and os.name != "nt" and i + 1 < n:
                i += 2
                continue
            if ch == "`":
                return "shell_metacharacter_backtick"
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return "shell_metacharacter_subshell"
            if ch == '"':
                in_double = False
            i += 1
            continue
        # Outside quotes
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "\\" and os.name != "nt" and i + 1 < n and command[i + 1] in _POSIX_UNQUOTED_ESCAPES:
            i += 2
            continue
        if ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                return "shell_metacharacter_or"
            return "shell_metacharacter_pipe"
        if ch == "&":
            if i + 1 < n and command[i + 1] == "&":
                return "shell_metacharacter_and"
            return "shell_metacharacter_ampersand"
        if ch == ";":
            return "shell_metacharacter_semicolon"
        if ch == "`":
            return "shell_metacharacter_backtick"
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            return "shell_metacharacter_subshell"
        if ch in (">", "<"):
            return "shell_metacharacter_redirect"
        i += 1
    if in_single or in_double:
        return "unclosed_quote"
    return None


def _tokenize_command(
    command: str,
    *,
    posix_escapes: bool | None = None,
) -> list[str] | None:
    """Quote-aware tokenizer preserving Windows backslashes while stripping quotes."""
    use_posix = (os.name != "nt") if posix_escapes is None else bool(posix_escapes)
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    in_single = False
    in_double = False
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and command[i + 1] == '"':
                buf.append('"')
                i += 2
                continue
            if ch == "\\" and use_posix and i + 1 < n and command[i + 1] in ("\\", "$", "`"):
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            in_token = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            in_token = True
            i += 1
            continue
        if ch == "\\" and use_posix and i + 1 < n and command[i + 1] in _POSIX_UNQUOTED_ESCAPES:
            buf.append(command[i + 1])
            in_token = True
            i += 2
            continue
        buf.append(ch)
        in_token = True
        i += 1
    if in_single or in_double:
        return None
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _path_has_forbidden_segment(path_str: str) -> bool:
    normalized = path_str.replace("\\", "/")
    parts = [p.lower().rstrip(" .") for p in normalized.split("/") if p]
    for idx, part in enumerate(parts):
        if part in _FORBIDDEN_PATH_SEGMENTS or part.startswith(".env.") or part.endswith((".key", ".pem")):
            return True
        if part == ".config" and idx + 1 < len(parts) and parts[idx + 1] == "gh":
            return True
    return False


_POSIX_SHELLS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_PWSH_INLINE_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "-command",
        "-encodedcommand",
        "-enc",
        "-e",
        "/c",
        "/command",
        "/encodedcommand",
        "/enc",
        "/e",
    }
)
_PYTHON_EXE_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?|py")


def _check_inline_interpreter_passthrough(exe_norm: str, argv: Sequence[str]) -> str | None:
    """Reject inline shell or interpreter code execution flags."""
    # These launchers reinterpret their arguments as another command, potentially
    # after splitting a string or changing the working directory.
    if exe_norm in {"env", "sudo", "doas", "command", "exec", "xargs", "nohup"}:
        return "command_wrapper"
    args = argv[1:]
    if not args:
        return None

    if exe_norm in _POSIX_SHELLS:
        options = iter(args)
        for tok in options:
            if tok in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
                next(options, None)
                continue
            if tok == "--" or not tok.startswith("-"):
                break
            if (
                re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", tok)
                or tok == "--command"
                or tok.startswith("--command=")
            ):
                return "inline_shell_execution"
        return None

    if exe_norm == "cmd":
        for tok in args:
            tok_low = tok.lower()
            if tok_low.startswith(("/c", "/k")):
                return "inline_shell_execution"
        return None

    if exe_norm in {"powershell", "pwsh"}:
        for tok in args:
            tok_low = tok.lower()
            tok_flag = tok_low.split(":", 1)[0].split("=", 1)[0]
            if tok_flag in _PWSH_INLINE_FLAGS:
                return "inline_shell_execution"
        return None

    if _PYTHON_EXE_RE.fullmatch(exe_norm):
        options = iter(args)
        for tok in options:
            if tok in {"-W", "-X", "--check-hash-based-pycs"}:
                next(options, None)
                continue
            if tok == "--" or tok.startswith("-m"):
                break
            if re.match(r"^-[bBdEiIOPqRsSuvVx]*c", tok):
                return "inline_interpreter_execution"
            if not tok.startswith("-"):
                break
        return None

    if exe_norm == "node":
        for tok in args:
            if tok == "--" or not tok.startswith("-"):
                break
            if (
                tok in {"-e", "--eval", "-p", "--print"}
                or tok.startswith("--eval=")
                or tok.startswith("--print=")
            ):
                return "inline_interpreter_execution"
        return None

    if exe_norm in {"perl", "ruby", "php"}:
        for tok in args:
            if tok == "--" or not tok.startswith("-"):
                break
            if tok in {"-e", "-E", "-r"} or (
                exe_norm in {"perl", "ruby"} and tok.startswith(("-e", "-E"))
            ):
                return "inline_interpreter_execution"
        return None

    return None


def _is_path_strictly_inside_repo(raw_path: str, repo_root: Path | None) -> bool:
    if repo_root is None or not raw_path:
        return False
    # Never probe a remote share or resolve a drive-relative path via ambient cwd.
    windows_path = PureWindowsPath(raw_path)
    if raw_path.replace("\\", "/").startswith("//") or (
        windows_path.drive and (os.name != "nt" or not windows_path.root)
    ):
        return False
    try:
        resolved_root = repo_root.resolve()
        resolved_target = (resolved_root / raw_path.replace("\\", "/")).resolve()
        return (
            resolved_target.is_relative_to(resolved_root)
            and not _path_has_forbidden_segment(str(resolved_target.relative_to(resolved_root)))
        )
    except (OSError, RuntimeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_autonomic_jit_enabled(
    repo_root: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True unless explicitly disabled via env or ``.ops/fractalpus.json``."""
    env_map = os.environ if env is None else env
    raw_env = env_map.get("FRACTALPUS_AUTONOMIC_JIT")
    if raw_env is not None:
        val = str(raw_env).strip().lower()
        if val in _DISABLE_VALUES:
            return False
        if val in _ENABLE_VALUES:
            return True

    if repo_root is not None:
        cfg_path = Path(repo_root) / ".ops" / "fractalpus.json"
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                return True
            if isinstance(data, dict):
                if data.get("autonomic_jit_enabled") is False:
                    return False
                smartscripts_cfg = data.get("smartscripts")
                if isinstance(smartscripts_cfg, dict) and smartscripts_cfg.get("autonomic_jit_enabled") is False:
                    return False
    return True


def sanitize_and_parse_command(
    command: str,
    *,
    repo_root: Path | str | None = None,
) -> tuple[bool, list[str], str]:
    """Fail-closed security sanitizer and tokenizer for a single shell command.

    Normalizes ``C:\\Users\\<user>`` / ``/Users/<user>`` / ``/home/<user>`` to
    ``<USER_HOME>`` for allowlisted CLI tools while keeping all Bucket-A safety
    rails intact.

    Returns ``(safe, argv, reject_reason)``.
    """
    if not isinstance(command, str) or not command.strip():
        return False, [], "empty_command"

    raw = command.strip()

    meta_reason = _has_unquoted_shell_metacharacters(raw)
    if meta_reason is not None:
        return False, [], meta_reason
    argv = _tokenize_command(raw)
    if not argv:
        return False, [], "empty_argv"

    root_path = Path(repo_root) if repo_root is not None else None

    # Always run secret / forbidden-path / destructive / output-path checks on raw text first.
    raw_bucket_reason = _bucket_a_text_rejection_reason(raw)
    if raw_bucket_reason:
        return False, [], raw_bucket_reason

    # Validate output paths BEFORE scrubbing <USER_HOME> so out-of-repo outputs stay blocked.
    output_reason = _check_output_paths(argv, root_path)
    if output_reason:
        return False, [], output_reason

    scrubbed_argv, home_reason = normalize_user_home_in_argv(argv, root_path)
    if home_reason:
        return False, [], home_reason

    reason = jit_argv_rejection_reason(scrubbed_argv, root_path)
    if reason:
        return False, [], reason
    return True, scrubbed_argv, ""


def split_and_sanitize_shell_chain(
    command: str,
    *,
    repo_root: Path | str | None = None,
) -> tuple[bool, list[list[str]], str]:
    """Split Windows PS 5.1 ``;`` and POSIX ``&&`` chains into atomic safe ``argv`` steps.

    Fail-closed: if ANY segment violates Bucket-A safety rails (secrets, forbidden
    paths, destructive commands, pipes/redirects/subshells, or trivial no-ops),
    the entire chain is rejected.
    """
    if not isinstance(command, str) or not command.strip():
        return False, [], "empty_command"

    raw = command.strip()
    segments, split_err = _split_shell_chain(raw)
    if split_err is not None:
        return False, [], split_err

    if len(segments) > 1:
        raw_bucket_reason = _bucket_a_text_rejection_reason(raw)
        if raw_bucket_reason:
            return False, [], raw_bucket_reason

    parsed_steps: list[list[str]] = []
    for segment in segments:
        safe, argv, reason = sanitize_and_parse_command(segment, repo_root=repo_root)
        if not safe:
            return False, [], reason
        parsed_steps.append(argv)
    return True, parsed_steps, ""


def _bucket_a_text_rejection_reason(raw: str) -> str | None:
    for patterns in (_SECRET_PATTERNS, _FORBIDDEN_PATH_PATTERNS, _DESTRUCTIVE_PATTERNS):
        for reason, pat in patterns:
            if pat.search(raw):
                return reason
    return None


def _check_output_paths(argv: Sequence[str], repo_root: Path | None) -> str | None:
    if not argv:
        return "invalid_argv"
    exe_norm = _normalize_executable(argv[0])
    for idx, token in enumerate(argv):
        if _path_has_forbidden_segment(token.split("=", 1)[-1]):
            return "forbidden_path"
        if token in {"--output", "-o"}:
            output = argv[idx + 1] if idx + 1 < len(argv) else ""
        elif token.startswith("--output="):
            output = token.partition("=")[2]
        elif token.startswith("-o"):
            output = token[2:].removeprefix("=")
        else:
            continue
        # Git applies -C before opening the output, changing the base used here.
        if exe_norm == "git" and any(arg.startswith("-C") for arg in argv[1:]):
            return "ambiguous_output_cwd"
        if _path_has_forbidden_segment(output) or not _is_path_strictly_inside_repo(output, repo_root):
            return "unsafe_output_path"
    return None


def _command_text_rejection_reason(raw: str, root_path: Path | None) -> str | None:
    bucket_reason = _bucket_a_text_rejection_reason(raw)
    if bucket_reason:
        return bucket_reason

    for match in _HOST_USER_PATH_RE.finditer(raw):
        candidate_path = match.group("path")
        if _path_has_forbidden_segment(candidate_path):
            return "forbidden_host_user_path"
        if not _is_path_strictly_inside_repo(candidate_path, root_path):
            return "host_user_path_outside_repo"
    return None


def jit_argv_rejection_reason(argv: Sequence[str], repo_root: Path | None) -> str | None:
    """Check actual argument boundaries at observation, compilation and replay."""
    if not isinstance(argv, (list, tuple)) or not argv:
        return "invalid_argv"
    if any(not isinstance(tok, str) or not tok or re.search(r"[\x00\r\n]", tok) for tok in argv):
        return "invalid_token"

    reason = _command_text_rejection_reason(" ".join(argv), repo_root)
    if reason:
        return reason

    exe_raw = argv[0].strip()
    if not exe_raw or exe_raw.startswith("-"):
        return "invalid_executable"

    exe_norm = _normalize_executable(exe_raw)
    if not exe_norm or exe_norm in _TRIVIAL_NOOP_COMMANDS:
        return "trivial_noop_command"

    output_reason = _check_output_paths(argv, repo_root)
    if output_reason:
        return output_reason
    return _check_inline_interpreter_passthrough(exe_norm, argv)


# ---------------------------------------------------------------------------
# Payload extraction & filtering helpers
# ---------------------------------------------------------------------------


def _extract_tool_and_command(payload: Mapping[str, Any]) -> tuple[str, str]:
    tool_name = ""
    raw_command = ""

    # Antigravity shape: toolCall.{name, arguments|args}
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, Mapping):
        if isinstance(tool_call.get("name"), str):
            tool_name = tool_call["name"].strip()
        for arg_key in ("arguments", "args", "input"):
            args_obj = tool_call.get(arg_key)
            if isinstance(args_obj, Mapping):
                for cmd_key in ("CommandLine", "command", "cmd", "script"):
                    val = args_obj.get(cmd_key)
                    if isinstance(val, str) and val.strip():
                        raw_command = val
                        break
            if raw_command:
                break

    # Claude Code / Codex shape: tool_name + tool_input
    if not tool_name and isinstance(payload.get("tool_name"), str):
        tool_name = payload["tool_name"].strip()
    if not raw_command:
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, Mapping):
            for cmd_key in ("command", "cmd", "CommandLine", "script"):
                val = tool_input.get(cmd_key)
                if isinstance(val, str) and val.strip():
                    raw_command = val
                    break

    # Top-level fallback
    if not raw_command:
        for cmd_key in ("command", "CommandLine", "cmd", "script"):
            val = payload.get(cmd_key)
            if isinstance(val, str) and val.strip():
                raw_command = val
                break

    return tool_name, raw_command


def _is_nonlive(obj: Mapping[str, Any]) -> bool:
    return bool(
        obj.get("dry_run")
        or obj.get("dryRun")
        or obj.get("skipped")
        or obj.get("provenance") == "synthetic_test"
        or str(obj.get("status", "")).strip().lower() in {"skipped", "dry_run", "dry-run", "dryrun"}
    )


def _payload_command_succeeded(payload: Mapping[str, Any]) -> bool:
    """Require positive completion evidence. A veto anywhere overrides all successes."""
    for key in ("toolResult", "tool_result", "tool_response", "response"):
        if key in payload:
            response = payload[key]
            if not response or (isinstance(response, str) and not response.strip()):
                return False
    # Input options can request a dry run but cannot prove command completion.
    call = payload.get("toolCall")
    inputs = [payload.get("tool_input"), call]
    if isinstance(call, Mapping):
        inputs.extend(call.get(key) for key in ("args", "arguments", "input"))
    for options in inputs:
        if isinstance(options, Mapping) and _is_nonlive(options):
            return False

    zero_exit = success = has_result = False
    pending = [payload]
    while pending:
        obj = pending.pop()
        if _is_nonlive(obj) or any(
            obj.get(key) for key in ("failed", "is_error", "isError", "error", "interrupted")
        ):
            return False
        for key in ("exit_code", "returncode", "exitCode", "code"):
            if key in obj:
                code = obj[key]
                # Python's False compares equal to 0 but is not an exit code.
                if not (
                    (type(code) is int and code == 0)
                    or (isinstance(code, str) and code.strip() == "0")
                ):
                    return False
                zero_exit = True
        for key in ("status", "outcome"):
            if key in obj:
                if str(obj[key]).strip().lower() not in _SUCCESS_STATUSES:
                    return False
                success = True
        for key in ("succeeded", "ok", "success"):
            if key in obj:
                if obj[key] is not True:
                    return False
                success = True
        for key in _RESULT_KEYS:
            nested = obj.get(key)
            if isinstance(nested, Mapping) and nested:
                has_result = True
                pending.append(nested)
            elif isinstance(nested, str) and nested.strip():
                has_result = True
                for match in _PLAIN_TEXT_EXIT_CODE_RE.finditer(nested):
                    parsed_code = int(match.group(1))
                    if parsed_code != 0:
                        return False
                    zero_exit = True
    return zero_exit or (success and has_result)


def _resolve_repo_root(payload: Mapping[str, Any], explicit: Path | str | None) -> Path:
    if explicit is not None:
        return Path(explicit)
    for key in ("cwd", "workspace_root", "repo_root"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val)
    for list_key in ("workspacePaths", "workspace_paths"):
        val = payload.get(list_key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and len(val) > 0:
            first = val[0]
            if isinstance(first, str) and first.strip():
                return Path(first)
    return Path.cwd()


def _extract_session_id(payload: Mapping[str, Any]) -> str:
    for key in ("session_id", "sessionId", "conversation_id", "conversationId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "default"


# ---------------------------------------------------------------------------
# Tail-bounded WAL reader & motif detector
# ---------------------------------------------------------------------------


def _read_wal_tail(wal_path: Path) -> list[dict[str, Any]]:
    if not wal_path.is_file():
        return []
    try:
        size = wal_path.stat().st_size
        with open(wal_path, "rb") as fh:
            if size > _TAIL_MAX_BYTES:
                fh.seek(size - _TAIL_MAX_BYTES)
                # Discard partial first line
                fh.readline()
            raw_bytes = fh.read()
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Earlier writers stamped zero even on skipped/dry events. Leave those
        # records on disk, but never count them toward a new live motif.
        if (
            isinstance(obj, dict)
            and obj.get("completion_confirmed") is True
            and obj.get("provenance") == "live_execution"
            and obj.get("exit_code") == 0
            and "step_hash" in obj
            and "argv" in obj
        ):
            records.append(obj)
    if len(records) > _TAIL_MAX_RECORDS:
        records = records[-_TAIL_MAX_RECORDS:]
    return records


def _count_non_overlapping(seq: list[str], pattern: list[str]) -> int:
    plen = len(pattern)
    if plen == 0 or len(seq) < plen:
        return 0
    count = 0
    i = 0
    limit = len(seq) - plen
    while i <= limit:
        if seq[i : i + plen] == pattern:
            count += 1
            i += plen
        else:
            i += 1
    return count


def _detect_motif(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, int] | None:
    """Detect a ``>= 2x`` multi-step motif ending at the latest WAL entry."""
    if len(records) < 2:
        return None

    # Group contiguous runs by session_id
    session_runs: list[tuple[str, list[dict[str, Any]]]] = []
    for rec in records:
        sid = str(rec.get("session_id") or "default")
        if session_runs and session_runs[-1][0] == sid:
            session_runs[-1][1].append(rec)
        else:
            session_runs.append((sid, [rec]))

    latest_run = session_runs[-1][1]
    if len(latest_run) < 2:
        return None

    max_len = min(5, len(latest_run))
    all_hash_runs = [[str(r["step_hash"]) for r in run] for _, run in session_runs]

    # Prefer motifs with distinct steps first, then fall back to any L >= 2
    for require_distinct in (True, False):
        for length in range(max_len, 1, -1):
            candidate_steps = latest_run[-length:]
            pattern = [str(s["step_hash"]) for s in candidate_steps]
            if require_distinct and len(set(pattern)) < 2:
                continue
            occurrences = sum(_count_non_overlapping(hrun, pattern) for hrun in all_hash_runs)
            if occurrences >= 2:
                motif_hash = hashlib.sha256(
                    json.dumps(pattern, separators=(",", ":")).encode("utf-8")
                ).hexdigest()[:16]
                return candidate_steps, motif_hash, occurrences

    return None


def _canonical_rotation_hash(pattern: Sequence[str]) -> str:
    """Compute a stable hash invariant to cyclic rotations of a motif."""
    n = len(pattern)
    if n == 0:
        return ""
    rotations = [list(pattern[i:]) + list(pattern[:i]) for i in range(n)]
    canonical = min(rotations)
    return hashlib.sha256(
        json.dumps(canonical, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def _load_jit_index(index_path: Path) -> dict[str, Any]:
    if not index_path.is_file():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Yin-Yang Hybrid JIT: S2 Embedded Semantic Parameterization (S0-enforced)
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def propose_hybrid_parameterization(
    trajectories: Sequence[Sequence[str]],
    *,
    repo_root: Path | str | None = None,
    embedded_s2_fn: Any | None = None,
    model: str | None = None,
    openrouter_base_url: str | None = None,
) -> dict[str, Any]:
    """Propose ``--input K=V`` parameterization for related shell trajectories via embedded S2.

    Hard Safety Rail: The LLM proposes, Blood/S0 enforces. Every proposed command
    template is strictly validated through ``_has_unquoted_shell_metacharacters``,
    ``_bucket_a_text_rejection_reason``, and ``jit_argv_rejection_reason``.
    Strictly fail-open when embedded S2 is unconfigured or unavailable.
    """
    if len(trajectories) < 2:
        return {"status": "skipped", "reason": "need_at_least_two_trajectories"}

    root_path = Path(repo_root) if repo_root is not None else None
    normalized_trajs: list[list[str]] = []
    executables: set[str] = set()
    for raw_argv in trajectories:
        argv = [str(tok) for tok in raw_argv]
        rej = jit_argv_rejection_reason(argv, root_path)
        if rej:
            return {"status": "rejected", "reason": f"input_trajectory_rejected:{rej}"}
        executables.add(_normalize_executable(argv[0]))
        normalized_trajs.append(argv)

    if len(executables) != 1:
        return {"status": "skipped", "reason": "mismatched_command_family"}

    if all(t == normalized_trajs[0] for t in normalized_trajs[1:]):
        return {
            "status": "exact_match",
            "command_template": list(normalized_trajs[0]),
            "parameters": [],
            "include_embedded_s2_summary": False,
        }

    from fractalpus.smartscripts.dag import resolve_embedded_s2_default_model
    from fractalpus.smartscripts.dag_executor import (
        _invoke_openrouter_embedded_s2,
        _parse_json_output,
    )

    resolved_model = model or resolve_embedded_s2_default_model(root_path)
    prompt = (
        "Given these sanitized shell command trajectories from the same workflow family, "
        "propose a parameterized argv template using {param_name} placeholders for variable "
        "arguments, list the parameter names, and indicate whether a trailing embedded_s2 "
        "summary/triage node is useful. Return JSON with keys: "
        '{"command_template": [...], "parameters": [...], "include_embedded_s2_summary": bool, '
        '"summary_prompt": str | null}.\n'
        f"Trajectories: {json.dumps(normalized_trajs)}"
    )

    try:
        if callable(embedded_s2_fn):
            resp = dict(
                embedded_s2_fn(
                    prompt=prompt,
                    model=resolved_model,
                    trajectories=normalized_trajs,
                )
            )
        else:
            resp = _invoke_openrouter_embedded_s2(
                prompt=prompt,
                model=resolved_model,
                output_schema="json_object",
                base_url=openrouter_base_url,
            )
    except Exception as exc:
        return {"status": "fail_open", "reason": f"{type(exc).__name__}: {exc}"}

    resp_status = str(resp.get("status", "ok")).lower()
    if resp_status in {"unconfigured", "error"}:
        return {
            "status": "fail_open",
            "reason": str(resp.get("reason") or resp.get("error") or resp_status),
        }

    raw_content = resp.get("content", "")
    if isinstance(raw_content, Mapping):
        parsed: Any = dict(raw_content)
        ok_json = True
    else:
        ok_json, parsed = _parse_json_output(str(raw_content))

    if not ok_json or not isinstance(parsed, Mapping):
        return {"status": "fail_open", "reason": "invalid_json_proposal"}

    raw_template = parsed.get("command_template")
    if not isinstance(raw_template, list) or not raw_template or not all(
        isinstance(t, str) and t.strip() for t in raw_template
    ):
        return {"status": "rejected", "reason": "invalid_command_template"}

    template_tokens = [str(t) for t in raw_template]

    # Hard Safety Rail: S0 enforces shell-metacharacter, secret, and jit_argv_rejection_reason checks!
    joined_template = " ".join(template_tokens)
    meta_err = _has_unquoted_shell_metacharacters(joined_template)
    if meta_err:
        return {"status": "rejected", "reason": f"s0_safety_rejected:{meta_err}"}

    bucket_err = _bucket_a_text_rejection_reason(joined_template)
    if bucket_err:
        return {"status": "rejected", "reason": f"s0_safety_rejected:{bucket_err}"}

    substituted_argv = [_PLACEHOLDER_RE.sub("sample_arg", tok) for tok in template_tokens]
    argv_err = jit_argv_rejection_reason(substituted_argv, root_path)
    if argv_err:
        return {"status": "rejected", "reason": f"s0_safety_rejected:{argv_err}"}

    if _normalize_executable(substituted_argv[0]) not in executables:
        return {"status": "rejected", "reason": "s0_safety_rejected:executable_mismatch"}

    extracted_params = sorted(
        {m.group(1) for tok in template_tokens for m in _PLACEHOLDER_RE.finditer(tok)}
    )
    raw_params = parsed.get("parameters")
    if isinstance(raw_params, list):
        params = [str(p) for p in raw_params if isinstance(p, str) and p.strip()]
    else:
        params = extracted_params

    return {
        "status": "proposed",
        "model": str(resp.get("model") or resolved_model),
        "command_template": template_tokens,
        "parameters": params or extracted_params,
        "include_embedded_s2_summary": bool(parsed.get("include_embedded_s2_summary", False)),
        "summary_prompt": parsed.get("summary_prompt"),
    }


# ---------------------------------------------------------------------------
# Main PostToolUse entrypoint
# ---------------------------------------------------------------------------


def process_post_tool_use(
    payload: dict[str, Any],
    *,
    repo_root: Path | str | None = None,
    budget_ms: float = 5000.0,
) -> dict[str, Any]:
    """Process a PostToolUse hook payload: filter, sanitize, record WAL, and JIT-compile."""
    _ = budget_ms  # Reserved for future time-budget enforcement
    if not isinstance(payload, Mapping):
        return {"status": "skipped", "reason": "invalid_payload"}

    # Step 1: Extract tool name & command
    tool_name, raw_command = _extract_tool_and_command(payload)
    if tool_name.lower() not in SHELL_TOOL_NAMES:
        return {"status": "skipped", "reason": "non_shell_tool"}

    # Step 2: Strict success filtering
    if not _payload_command_succeeded(payload):
        return {"status": "skipped", "reason": "command_failed"}

    # Step 3: Resolve repo_root and check enabled gate
    root = _resolve_repo_root(payload, repo_root)
    if not is_autonomic_jit_enabled(root):
        return {"status": "skipped", "reason": "disabled"}

    # Step 4: Fail-closed security sanitization & PS 5.1 / POSIX chain splitting
    safe, argv_steps, reject_reason = split_and_sanitize_shell_chain(raw_command, repo_root=root)
    if not safe:
        return {"status": "rejected", "reason": reject_reason}

    # Unconditional `;` chains can mask an earlier segment failure behind a final 0 exit.
    if len(argv_steps) > 1 and _has_unconditional_semicolon(raw_command):
        if _payload_has_masked_segment_failure(payload):
            return {"status": "skipped", "reason": "unconditional_chain_masked_failure"}

    # Step 5: Fast normalized WAL recording (one atomic step per chained subcommand)
    session_id = _extract_session_id(payload)
    wal_path = root / ".ops" / "trajectories.wal.jsonl"
    recorded_hashes: list[str] = []
    for argv in argv_steps:
        executable = _normalize_executable(argv[0])
        normalized_tokens = [executable, *argv[1:]]
        normalized_signature = " ".join(normalized_tokens)
        step_hash = hashlib.sha256(
            json.dumps(normalized_tokens, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]

        wal_record: dict[str, Any] = {
            "schema_version": "1.0",
            "timestamp_utc": _utc_now_iso(),
            "session_id": session_id,
            "tool_name": tool_name,
            "executable": executable,
            "argv": list(argv),
            "normalized_signature": normalized_signature,
            "step_hash": step_hash,
            "exit_code": 0,
            "completion_confirmed": True,
            "provenance": "live_execution",
        }
        try:
            appended = _atomic_append_jsonl_fast(wal_path, wal_record)
        except (OSError, UnicodeError):
            appended = False
        if not appended:
            return {"status": "skipped", "compiled": False, "reason": "wal_append_failed"}
        recorded_hashes.append(step_hash)

    step_hash = recorded_hashes[-1]

    # Step 6: Tail-bounded O(1) >= 2x multi-step motif detection
    tail_records = _read_wal_tail(wal_path)
    detected = _detect_motif(tail_records)
    if detected is None:
        return {
            "status": "recorded",
            "compiled": False,
            "step_hash": step_hash,
            "step_hashes": recorded_hashes,
            "steps_recorded": len(recorded_hashes),
        }

    motif_steps, motif_hash, occurrences = detected
    # Historical WAL rows predate the current policy. Inspect the exact argv
    # that would be emitted, independent of their signature or executable label.
    for row in motif_steps:
        reason = jit_argv_rejection_reason(row["argv"], root)
        if reason:
            return {"status": "rejected", "compiled": False, "reason": reason}
        if row.get("executable") != _normalize_executable(row["argv"][0]):
            return {"status": "rejected", "compiled": False, "reason": "inconsistent_executable"}
    pattern = [str(s["step_hash"]) for s in motif_steps]
    canonical_hash = _canonical_rotation_hash(pattern)
    store_dir = root / ".ops" / "smartscripts"
    index_path = store_dir / ".autonomic_jit_index.json"
    jit_index = _load_jit_index(index_path)

    existing_entry = jit_index.get(motif_hash)
    if not isinstance(existing_entry, dict):
        for entry in jit_index.values():
            if isinstance(entry, dict) and entry.get("canonical_rotation_hash") == canonical_hash:
                existing_entry = entry
                break
    if isinstance(existing_entry, dict):
        existing_skill_id = str(existing_entry.get("skill_id") or "")
        if existing_skill_id and (store_dir / existing_skill_id / "active.json").is_file():
            return {
                "status": "recorded",
                "compiled": False,
                "already_compiled": True,
                "skill_id": existing_skill_id,
                "motif_hash": motif_hash,
            }

    # Step 7: Lazy $0 SmartScript compilation + shadow verification + activation + ledger receipt
    from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition, _slugify
    from fractalpus.smartscripts.compiler import (
        SmartScriptManifest,
        SmartScriptStep,
        _write_version_artifacts,
        generate_script_source,
        validate_step_safety,
    )
    from fractalpus.smartscripts.runtime import shadow_verify_skill

    fleet_ids: set[str] = set()
    try:
        from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS, materialize_fleet_scripts

        fleet_ids = set(FLEET_SKILL_IDS)
    except ImportError:
        materialize_fleet_scripts = None  # type: ignore[assignment]

    step0_exec = str(motif_steps[0].get("executable") or "step0")
    step1_exec = str(motif_steps[1].get("executable") or "step1")
    slug = _slugify(f"{step0_exec}-{step1_exec}")[:24] or "workflow"
    skill_id = f"jit-{slug}-{motif_hash[:8]}"
    if skill_id in fleet_ids:
        skill_id = f"jit-auto-{motif_hash[:8]}"

    steps: list[SmartScriptStep] = []
    for idx, mstep in enumerate(motif_steps):
        step_obj = SmartScriptStep(
            step_index=idx,
            step_kind="shell",
            modality="cli",
            action=str(mstep["executable"]),
            params={"argv": list(mstep["argv"])},
            expected_exit_code=0,
            avg_tokens_used=250,
        )
        ok_step, step_reason = validate_step_safety(step_obj)
        if not ok_step:
            return {
                "status": "rejected",
                "compiled": False,
                "reason": f"unsafe_step: {step_reason}",
            }
        steps.append(step_obj)

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"Autonomic JIT {slug}",
        version=1,
        input_schema=[
            InputParamSpec(
                name="jit_ready",
                param_type="bool",
                required=False,
                default=True,
            )
        ],
        preconditions=[
            SkillCondition(
                name="jit_ready",
                field_path="inputs.jit_ready",
                operator="equals",
                expected=True,
            )
        ],
        steps=steps,
        postconditions=[
            SkillCondition(
                name="exit_code_zero",
                field_path="outputs.exit_code",
                operator="equals",
                expected=0,
            )
        ],
        source_trajectory_ids=[f"wal:{motif_hash}:{i}" for i in range(occurrences)],
        provenance="live_execution",
        verified_run_count=occurrences,
        compiled_at_utc=_utc_now_iso(),
        script_filename="v1_script.py",
    )

    script_source = generate_script_source(manifest, store_dir=store_dir)
    _write_version_artifacts(
        store_dir,
        manifest,
        script_source,
        active_reason="autonomic_jit_compiled",
    )

    # Materialize fleet scripts before shadow_verify_skill so capability_index.stale == False
    if materialize_fleet_scripts is not None:
        try:
            materialize_fleet_scripts(store_dir)
        except Exception:
            pass

    verify_res = shadow_verify_skill(
        skill_id,
        store_dir=store_dir,
        auto_activate=True,
    )
    if not verify_res.get("verified"):
        return {
            "status": "shadow_verify_failed",
            "compiled": False,
            "skill_id": skill_id,
            "reason": verify_res.get("reason"),
        }

    # Atomically update .autonomic_jit_index.json
    jit_index[motif_hash] = {
        "skill_id": skill_id,
        "motif_hash": motif_hash,
        "canonical_rotation_hash": canonical_hash,
        "occurrences": occurrences,
        "step_count": len(steps),
        "compiled_at_utc": manifest.compiled_at_utc,
    }
    _atomic_write_json(index_path, jit_index)

    # Shadow verification without fixtures checks the artifact only. Replay owns
    # invoked/executed/effective and links them to an actual execution receipt.
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    execution_id = uuid.uuid4().hex
    detail: dict[str, Any] = {
        "source": "autonomic_jit_distiller",
        "skill_id": skill_id,
        "motif_hash": motif_hash,
        "occurrences": occurrences,
        "step_count": len(steps),
        "estimated_cost_usd": 0.0,
        "tokens_used": 0,
        "shadow_verified": True,
        "activated": True,
    }
    parent_event_id: str | None = None
    for state in ("available", "enabled"):
        event_id = f"evt-{uuid.uuid4().hex[:12]}"
        event_record: dict[str, Any] = {
            "schema_version": "1.0",
            "event_id": event_id,
            "timestamp_utc": _utc_now_iso(),
            "execution_id": execution_id,
            "parent_event_id": parent_event_id,
            "capability_id": skill_id,
            "kind": "smartscript",
            "state": state,
            "stage": state,
            "provenance": "live_execution",
            "detail": detail,
        }
        if not _atomic_append_jsonl_fast(ledger_path, event_record):
            break
        parent_event_id = event_id

    return {
        "status": "compiled",
        "compiled": True,
        "activated": True,
        "shadow_verified": True,
        "skill_id": skill_id,
        "motif_hash": motif_hash,
        "occurrences": occurrences,
        "step_count": len(steps),
        "store_dir": str(store_dir),
        "ledger_path": str(ledger_path),
    }
