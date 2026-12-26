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
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = [
    "SHELL_TOOL_NAMES",
    "is_autonomic_jit_enabled",
    "sanitize_and_parse_command",
    "process_post_tool_use",
]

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
_FAILURE_STATUSES: frozenset[str] = frozenset(
    {"error", "failed", "failure", "timeout", "cancelled", "canceled"}
)

_TAIL_MAX_BYTES: int = 65536
_TAIL_MAX_RECORDS: int = 200
_LOCK_MAX_RETRIES: int = 50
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
    ("secret_env_assignment", re.compile(r"(?i)[A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET)\s*=")),
    (
        "secret_cli_flag_credential",
        re.compile(
            r"(?i)(?:^|\s)--(?:password|passwd|secret|token|api[-_]?key|access[-_]?token|auth[-_]?token|private[-_]?key)\s+\S+"
        ),
    ),
    (
        "secret_credential_assignment",
        re.compile(
            r"(?i)(?:password|passwd|pwd|api[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]"
        ),
    ),
    ("secret_private_key_block", re.compile(r"-----BEGIN .*PRIVATE KEY-----")),
)

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_path_env", re.compile(r"(?:^|[\s/\\'\"=])\.env(?:\.[A-Za-z0-9_-]+)?(?:$|[\s/\\'\"])")),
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
        if os.name == "nt":
            import msvcrt

            locked = False
            for _ in range(_LOCK_MAX_RETRIES):
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(_LOCK_RETRY_SLEEP_S)
            if not locked:
                return False
            try:
                fh.seek(0, os.SEEK_END)
                fh.write(line_bytes)
                fh.flush()
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.seek(0, os.SEEK_END)
                fh.write(line_bytes)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return True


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
        if ch == "\\" and os.name != "nt" and i + 1 < n:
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


def _tokenize_command(command: str) -> list[str] | None:
    """Quote-aware tokenizer preserving Windows backslashes while stripping quotes."""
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
            if ch == "\\" and os.name != "nt" and i + 1 < n and command[i + 1] in ("\\", "$", "`"):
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
        if ch == "\\" and os.name != "nt" and i + 1 < n:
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
    parts = [p.lower() for p in normalized.split("/") if p]
    for idx, part in enumerate(parts):
        if part in _FORBIDDEN_PATH_SEGMENTS or part.startswith(".env."):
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
    args = argv[1:]
    if not args:
        return None

    if exe_norm in _POSIX_SHELLS:
        for tok in args:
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
            if tok_low in {"/c", "/k"} or tok_low.startswith(("/c:", "/k:")):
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
        for tok in args:
            if tok == "--" or tok == "-m" or tok.startswith("-m"):
                break
            if tok == "-c" or (tok.startswith("-c") and len(tok) > 2 and tok != "--check"):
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
    if repo_root is None:
        return False
    try:
        resolved_root = repo_root.resolve()
        resolved_target = Path(raw_path).resolve()
        return resolved_target == resolved_root or resolved_target.is_relative_to(resolved_root)
    except (OSError, ValueError):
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
    """Fail-closed security sanitizer and tokenizer for shell commands.

    Returns ``(safe, argv, reject_reason)``.
    """
    if not isinstance(command, str) or not command.strip():
        return False, [], "empty_command"

    raw = command.strip()

    # 1. Secret patterns
    for reason, pat in _SECRET_PATTERNS:
        if pat.search(raw):
            return False, [], reason

    # 2. Forbidden paths
    for reason, pat in _FORBIDDEN_PATH_PATTERNS:
        if pat.search(raw):
            return False, [], reason

    # 3. Host-user absolute paths (allow only if strictly inside repo_root and no forbidden segments)
    root_path = Path(repo_root) if repo_root is not None else None
    for match in _HOST_USER_PATH_RE.finditer(raw):
        candidate_path = match.group("path")
        if _path_has_forbidden_segment(candidate_path):
            return False, [], "forbidden_host_user_path"
        if not _is_path_strictly_inside_repo(candidate_path, root_path):
            return False, [], "host_user_path_outside_repo"

    # 4. Destructive or safety-rail-violating operations
    for reason, pat in _DESTRUCTIVE_PATTERNS:
        if pat.search(raw):
            return False, [], reason

    # 5. Unquoted shell metacharacters / injection
    meta_reason = _has_unquoted_shell_metacharacters(raw)
    if meta_reason is not None:
        return False, [], meta_reason

    # 6. Tokenization
    argv = _tokenize_command(raw)
    if not argv:
        return False, [], "empty_argv"
    if any(not isinstance(tok, str) or tok == "" for tok in argv):
        return False, [], "empty_token"

    exe_raw = argv[0].strip()
    if not exe_raw or exe_raw.startswith("-"):
        return False, [], "invalid_executable"

    # 7. Trivial no-op command
    exe_norm = _normalize_executable(exe_raw)
    if not exe_norm or exe_norm in _TRIVIAL_NOOP_COMMANDS:
        return False, [], "trivial_noop_command"

    # 8. Inline shell / interpreter passthrough
    inline_reason = _check_inline_interpreter_passthrough(exe_norm, argv)
    if inline_reason is not None:
        return False, [], inline_reason

    return True, argv, ""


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


def _is_nonzero_exit(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, int):
        return val != 0
    if isinstance(val, str):
        stripped = val.strip()
        if stripped and (stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())):
            return int(stripped) != 0
    return False


def _dict_indicates_failure(obj: Mapping[str, Any]) -> bool:
    for code_key in ("exit_code", "returncode", "exitCode", "code"):
        if code_key in obj and _is_nonzero_exit(obj[code_key]):
            return True
    for err_flag in ("is_error", "isError"):
        if obj.get(err_flag) is True:
            return True
    for status_key in ("status", "outcome"):
        val = obj.get(status_key)
        if isinstance(val, str) and val.strip().lower() in _FAILURE_STATUSES:
            return True
    err_val = obj.get("error")
    if isinstance(err_val, str) and err_val.strip():
        return True
    if isinstance(err_val, Mapping) and bool(err_val):
        return True
    for ok_key in ("succeeded", "ok", "success"):
        if obj.get(ok_key) is False:
            return True
    return False


def _payload_command_failed(payload: Mapping[str, Any]) -> bool:
    containers: list[Mapping[str, Any]] = [payload]
    for key in ("toolResult", "tool_response", "response", "result"):
        sub = payload.get(key)
        if isinstance(sub, Mapping):
            containers.append(sub)
            for nested_key in ("result", "output"):
                nested = sub.get(nested_key)
                if isinstance(nested, Mapping):
                    containers.append(nested)
    return any(_dict_indicates_failure(c) for c in containers)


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
        if isinstance(obj, dict) and "step_hash" in obj and "argv" in obj:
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
    if _payload_command_failed(payload):
        return {"status": "skipped", "reason": "command_failed"}

    # Step 3: Resolve repo_root and check enabled gate
    root = _resolve_repo_root(payload, repo_root)
    if not is_autonomic_jit_enabled(root):
        return {"status": "skipped", "reason": "disabled"}

    # Step 4: Fail-closed security sanitization & parsing
    safe, argv, reject_reason = sanitize_and_parse_command(raw_command, repo_root=root)
    if not safe:
        return {"status": "rejected", "reason": reject_reason}

    # Step 5: Fast normalized WAL recording
    executable = _normalize_executable(argv[0])
    normalized_tokens = [executable, *argv[1:]]
    normalized_signature = " ".join(normalized_tokens)
    step_hash = hashlib.sha256(
        json.dumps(normalized_tokens, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    session_id = _extract_session_id(payload)

    wal_path = root / ".ops" / "trajectories.wal.jsonl"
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
        "provenance": "live_execution",
    }
    _atomic_append_jsonl_fast(wal_path, wal_record)

    # Step 6: Tail-bounded O(1) >= 2x multi-step motif detection
    tail_records = _read_wal_tail(wal_path)
    detected = _detect_motif(tail_records)
    if detected is None:
        return {"status": "recorded", "compiled": False, "step_hash": step_hash}

    motif_steps, motif_hash, occurrences = detected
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

    # Emit 4 chained capability ledger events: available -> enabled -> invoked -> effective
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
    for state in ("available", "enabled", "invoked", "effective"):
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
        _atomic_append_jsonl_fast(ledger_path, event_record)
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
