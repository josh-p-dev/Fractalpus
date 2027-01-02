"""Universal cross-project PreToolUse safety hook (< 25 ms pure Python stdlib).

Project-agnostic: zero hardcoded repo paths or domain names. Enforces universal
Fractalpus hard safety rails across Antigravity (`toolCall.args.CommandLine`)
and Codex/external hook payloads (`tool_input.command` / `input.command`):
  1. No force-pushing / history-rewriting, `--no-verify`, or `core.hooksPath` bypass.
  2. No direct push to `origin main` / `origin master` or onto an already-merged PR branch.
  3. No `rm -rf` / `Remove-Item -Recurse` / `ri -r` / `rd /s` on git worktrees.
  4. No blanket kill-by-process-name (`pkill`/`killall`/`taskkill /im`/`Stop-Process -Name`).
  5. No staging files > configured `max_staged_blob_mb` (default 50 MB) or secret/private-key patterns on `git commit`.
  6. Optional project-specific forbidden path regexes loaded via `config_loader.py` (checked on both shell commands and file tools).
  7. PowerShell backtick/call-operator normalization, recursive wrapper extraction (`powershell`, `pwsh`, `cmd /c`, `bash -c`, `sh -c`, `iex`), and fail-closed handling of undecodable `-EncodedCommand` and malformed quoting on destructive commands.

Enforcement boundary note: inspects direct CLI command strings sent to shell tools;
not a kernel sandbox against indirect subprocess scripts.
"""
from __future__ import annotations

import ast
import base64
import binascii
import fnmatch
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, NamedTuple

_HOOKS_DIR = Path(__file__).resolve().parent
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def _load_sibling_hook_module(name: str) -> Any:
    """Load a sibling module inside `hooks/` without mutating sys.path."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _HOOKS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load sibling hook module {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


try:
    from hooks import _hook_envelope, _shell_split
except ImportError:
    _hook_envelope = _load_sibling_hook_module("_hook_envelope")
    _shell_split = _load_sibling_hook_module("_shell_split")

config_loader = _hook_envelope.load_script_module("config_loader")

_MAX_EXPAND_DEPTH = 5
_CMD_BOUNDARY = r"(?:^|[;&|(){}\r\n]\s*)"

_FORCE_PUSH_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+push\b[^\r\n;&|]*(?:--force\b|--force-with-lease\b|\s-f\b)",
    re.IGNORECASE,
)
_NO_VERIFY_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+(?:(?:push|commit)\b[^\r\n;&|]*--no-verify\b|commit\b[^\r\n;&|]*\s-n\b)",
    re.IGNORECASE,
)
_HOOKS_PATH_BYPASS_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?-c\s+['\"]?core\.hooksPath\s*=",
    re.IGNORECASE,
)
_DIRECT_MAIN_PUSH_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+push\b(?:\s+-[^\s]+)*\s+origin\s+(?:main|master|HEAD:main|HEAD:master)(?=$|\s|[;&|(){}])",
    re.IGNORECASE,
)
_GIT_PUSH_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+-C\s+['\"]?([^'\"\s]+)['\"]?)?\s+push\b([^\r\n;&|(){}]*)",
    re.IGNORECASE,
)
_RM_RF_WORKTREE_RE = re.compile(
    _CMD_BOUNDARY + r"(?:rm\s+-[rRfF]*r[rRfF]*|(?:Remove-Item|ri)\b[^\r\n;&|]*-(?:r|re|rec|recu|recur|recurs|recurse)\b|(?:rd|rmdir|del|erase)\b[^\r\n;&|]*/s\b)[^\r\n;&|]*(?:worktree|_wt\b)",
    re.IGNORECASE,
)
_ROOT_OR_HOME_TARGET_RE = re.compile(
    r"^(?:/+|/\*|~(?:/+|/\*)?|\$(?:HOME|\{HOME\}|env:USERPROFILE|env:HOME)(?:/+|/\*)?|%USERPROFILE%(?:/+|/\*)?)$",
    re.IGNORECASE,
)
_RM_RF_ROOT_HOME_RE = re.compile(
    _CMD_BOUNDARY
    + r"(?:rm\s+(?:-[rRfFivpdx]+\s+|--recursive\s+|--force\s+|--no-preserve-root\s+|--\s+)*|"
    + r"(?:Remove-Item|ri)\b[^\r\n;&|]*-(?:r|re|rec|recu|recur|recurs|recurse)\b[^\r\n;&|]*|"
    + r"(?:rd|rmdir|del|erase)\b[^\r\n;&|]*/s\b[^\r\n;&|]*)"
    + r"['\"]?(?:/+|/\*|~(?:/+|/\*)?|\$(?:HOME|\{HOME\}|env:USERPROFILE|env:HOME)(?:/+|/\*)?|%USERPROFILE%(?:/+|/\*)?)['\"]?(?=$|\s|[;&|(){}])",
    re.IGNORECASE,
)
_KILL_BY_NAME_RE = re.compile(
    _CMD_BOUNDARY + r"(?:pkill|killall|taskkill\s+[^\r\n;&|]*/im\b|Stop-Process\s+[^\r\n;&|]*-Name\b)",
    re.IGNORECASE,
)
_GIT_COMMIT_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+-C\s+['\"]?([^'\"\s]+)['\"]?)?\s+commit\b",
    re.IGNORECASE,
)
_SECRET_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{20,}|AIzaSy[a-zA-Z0-9_-]{30,}|"
    r"hf_[a-zA-Z0-9]{20,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY)",
)
_SELF_TEST_RE = re.compile(
    r"^['\"]?[^\s'\";|&]*python3?(?:\.exe)?['\"]?\s+(?:-B\s+)?['\"]?[^\s'\";|&]*guard_universal_safety\.py['\"]?\s+--self-test\s*$",
    re.IGNORECASE,
)
_RAW_INPUT_INJECTION_RE = re.compile(
    r"\b(?:user32\.SendInput|SendInput|mouse_event|keybd_event)\b",
    re.IGNORECASE,
)
_WORKTREE_TARGET_RE = re.compile(r"(?:worktree|_wt\b)", re.IGNORECASE)
_DESTRUCTIVE_OR_WRAPPER_CMDS = frozenset({
    "git",
    "rm",
    "remove-item",
    "ri",
    "rd",
    "rmdir",
    "del",
    "erase",
    "pkill",
    "killall",
    "taskkill",
    "stop-process",
    "robocopy",
    "powershell",
    "pwsh",
    "cmd",
    "bash",
    "sh",
    "iex",
    "invoke-expression",
    "ghost-hands-cli",
    "ghost_hands_cli",
    "cul_cli",
    "fractalpus",
})
_ENV_FILE_REF_RE = re.compile(
    r"(?:^|[\\/\s'\"=])\.env(?:\.[^\\/\s'\"]*)?(?=$|[\s'\";|&(){}])",
    re.IGNORECASE,
)
_FALLBACK_FORBIDDEN_PATTERNS: list[re.Pattern[str]] = [
    _ENV_FILE_REF_RE,
    re.compile(r"(?:^|[\\/\s'\"=])(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)(?=$|[\s'\";|&(){}])", re.IGNORECASE),
    re.compile(
        r"(?:^|[\\/\s'\"=])(?!\$[A-Za-z_][A-Za-z0-9_]*\.(?:pem|key|p12|pfx)(?=$|[\s'\";|&(){}]))[^\\/\s'\"=]+\.(?:pem|key|p12|pfx)(?=$|[\s'\";|&(){}])",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|[\\/\s'\"=])\.aws[\\/]credentials(?=$|[\s'\";|&(){}])", re.IGNORECASE),
    re.compile(r"(?:^|[\\/\s'\"=])(?:application_default_credentials|credentials)\.json(?=$|[\s'\";|&(){}])", re.IGNORECASE),
]
_PS_ENCODED_FLAGS = frozenset({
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
})
_PS_VALUE_FLAGS = frozenset({
    "-executionpolicy", "-ep", "-windowstyle", "-w",
    "-inputformat", "-if", "-outputformat", "-of",
    "-version", "-configurationname", "-custompipename",
    "-workingdirectory", "-wd", "-file", "-f",
})
_PS_EXES = frozenset({"powershell", "pwsh"})
_DELETE_CMDS = frozenset({"rm", "remove-item", "ri", "rd", "del", "erase", "rmdir"})
_PS_RECURSE_FLAGS = frozenset({"-r", "-re", "-rec", "-recu", "-recur", "-recurs", "-recurse"})
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SAFE_CMD_BASENAMES = frozenset({
    "git",
    "rg",
    "grep",
    "select-string",
    "findstr",
    "pytest",
    "cargo",
    "get-content",
    "cat",
    "type",
    "ls",
    "dir",
    "echo",
    "write-output",
})
_READONLY_GIT_SUBCOMMANDS = frozenset({"diff", "grep", "log", "show", "status", "ls-files", "rev-parse"})
_READONLY_SEARCH_CMDS = frozenset({"rg", "grep", "select-string", "findstr"})
_GREP_RG_VALUE_FLAGS = frozenset({
    "-A", "-B", "-C", "-m", "-t", "-T", "-g", "-j", "-O",
    "--glob", "--type", "--type-not", "--max-count", "--color", "--encoding", "--threads",
})
_SELECT_STRING_VALUE_FLAGS = frozenset({
    "-path", "-literalpath", "-context", "-include", "-exclude", "-encoding",
})
_FILE_TOOL_NAMES = frozenset({
    "read_file",
    "view_file",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "read",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
})
_SHELL_TOOL_NAMES = frozenset({
    "run_command",
    "bash",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
})
_FILE_PATH_KEYS = frozenset({
    "Path",
    "TargetFile",
    "AbsolutePath",
    "absolute_path",
    "file_path",
    "path",
    "filePath",
    "target_path",
})
_APPLY_PATCH_PATH_KEYS = frozenset({"patch", "input", "raw_input"})
_APPLY_PATCH_HEADER_RE = re.compile(
    r"^\*{3}\s+(?:Update File|Add File|Delete File|Move to):\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_DEFAULT_GHOST_HANDS_KILL_SWITCH_PATH = ".ops/ghost_hands_kill_switch"
_LEGACY_CUL_KILL_SWITCH_PATH = ".ops/cul_kill_switch"
_MAX_BLOB_BYTES = 50 * 1024 * 1024
_PRE_PR_BYPASS_ENV = "FRACTALPUS_SKIP_PRE_PR_GATE"
_PRE_PR_BYPASS_FLAG = "--bypass-pre-pr-receipt"
_GH_VALUE_FLAGS = frozenset({"-R", "--repo", "--hostname"})
_HEX_40_RE = re.compile(r"[0-9a-fA-F]{40}")
_PRIOR_ENV_BYPASS_RE = re.compile(
    r"^(?:(?:export|set)\s+|\$env:)FRACTALPUS_SKIP_PRE_PR_GATE\s*=\s*(.+)$",
    re.IGNORECASE,
)
_PRIOR_GH_REPO_RE = re.compile(
    r"^(?:(?:export|set)\s+|\$env:)GH_REPO\s*=\s*(.+)$",
    re.IGNORECASE,
)
_CD_CMDS = frozenset({"cd", "set-location", "sl", "pushd", "push-location"})
_ROBOCOPY_DANGEROUS_FLAGS = frozenset({"/mir", "/purge", "-mir", "-purge"})
_ROBOCOPY_SAFE_JUNCTION_FLAGS = frozenset({"/xj", "/xjd", "-xj", "-xjd"})
_ROBOCOPY_DENY_REASON = (
    "Blocked: Windows `robocopy` with `/MIR` or `/PURGE` MUST include `/XJ` (or `/XJD`) "
    "to prevent recursive deletion across NTFS junctions/symlinks."
)


def _log_degraded(context: str, exc: BaseException) -> None:
    """Emit a single-line redacted stderr diagnostic without Python tracebacks."""
    try:
        detail = _hook_envelope.redact_secret_text(f"{type(exc).__name__}: {exc}", max_len=200)
        detail = " ".join(detail.splitlines()).strip()
        sys.stderr.write(f"[guard_universal_safety:degraded:{context}] {detail}\n")
        sys.stderr.flush()
    except Exception:
        pass


_LEGACY_KEY_EXT_PATTERN = (
    r'''(?:^|[\\/\s'"=])[^\\/\s'"=]+\.(?:pem|key|p12|pfx)(?=$|[\s'";|&(){}])'''
)


def _load_project_forbidden_patterns(cwd: str | None) -> list[re.Pattern[str]]:
    merged: list[re.Pattern[str]] = []
    seen: set[tuple[str, int]] = set()

    def _add(pat: re.Pattern[str]) -> None:
        key = (pat.pattern, pat.flags)
        if key not in seen:
            seen.add(key)
            merged.append(pat)

    for pat in _FALLBACK_FORBIDDEN_PATTERNS:
        _add(pat)
    try:
        for pat in config_loader.resolve_forbidden_patterns(cwd):
            if pat.pattern == _LEGACY_KEY_EXT_PATTERN:
                continue
            _add(pat)
    except Exception as exc:
        _log_degraded("forbidden_patterns", exc)
    return merged


def _check_staged_commit_hygiene(repo_dir: str, max_blob_bytes: int = _MAX_BLOB_BYTES) -> str | None:
    try:
        names = subprocess.run(
            ["git", "-C", repo_dir, "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True, timeout=2, check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if names.returncode != 0:
            return None
        staged_paths = [line.strip() for line in names.stdout.splitlines() if line.strip()]
        if staged_paths:
            ls_proc = subprocess.run(
                ["git", "-C", repo_dir, "ls-files", "-s", "--", *staged_paths],
                capture_output=True, text=True, timeout=2, check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if ls_proc.returncode == 0:
                entries: list[tuple[str, str]] = []
                for row in ls_proc.stdout.splitlines():
                    parts = row.split(None, 3)
                    if len(parts) < 4:
                        continue
                    entries.append((parts[1], parts[3]))
                if entries:
                    batch_input = "\n".join(sha for sha, _ in entries) + "\n"
                    cat_proc = subprocess.run(
                        ["git", "-C", repo_dir, "cat-file", "--batch-check=%(objectsize)"],
                        input=batch_input,
                        capture_output=True, text=True, timeout=2, check=False,
                        creationflags=_WIN32_NO_WINDOW,
                    )
                    if cat_proc.returncode == 0:
                        sizes = cat_proc.stdout.splitlines()
                        for (_sha, rel), sz_line in zip(entries, sizes):
                            sz_text = sz_line.strip()
                            if sz_text.isdigit():
                                sz = int(sz_text)
                                if sz > max_blob_bytes:
                                    mb = sz / (1024 * 1024)
                                    limit_mb = max_blob_bytes / (1024 * 1024)
                                    return (
                                        f"Staged Git blob '{rel}' is {mb:.1f} MB "
                                        f"(> {limit_mb:.0f} MB limit). Store large artifacts outside git."
                                    )
        diff = subprocess.run(
            ["git", "-C", repo_dir, "diff", "--cached", "-U0"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=2, check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if diff.returncode == 0:
            for line in diff.stdout.splitlines():
                if line.startswith("+") and not line.startswith("+++") and _SECRET_RE.search(line):
                    return "Staged diff matches a secret/private-key pattern. Remove credentials before committing."
    except Exception as exc:
        _log_degraded("staged_commit_hygiene", exc)
        return f"Blocked (fail-closed): staged commit hygiene check failed ({type(exc).__name__})."
    return None


def _check_merged_branch_push(repo_dir: str, push_args: str) -> str | None:
    try:
        tokens = [t.strip("'\"") for t in push_args.split() if t and not t.startswith("-")]
        branch: str | None = None
        if len(tokens) >= 2 and tokens[0] == "origin":
            branch = tokens[1].split(":")[-1]
        else:
            cur = subprocess.run(
                ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=2, check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if cur.returncode == 0:
                branch = cur.stdout.strip()
        if not branch or branch in ("main", "master", "HEAD"):
            return None
        remote_ref = f"refs/remotes/origin/{branch}"
        exists = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "--verify", "--quiet", remote_ref],
            capture_output=True, timeout=2, check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if exists.returncode != 0:
            return None
        for base_ref in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
            anc = subprocess.run(
                ["git", "-C", repo_dir, "merge-base", "--is-ancestor", remote_ref, base_ref],
                capture_output=True, timeout=2, check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if anc.returncode == 0:
                return f"Branch '{branch}' is already merged into {base_ref}. Cut a fresh branch instead."
    except Exception as exc:
        _log_degraded("merged_branch_push", exc)
        return f"Blocked (fail-closed): merged-branch push verification failed ({type(exc).__name__})."
    return None


def _strip_outer_quotes(token: str) -> str:
    return _shell_split.strip_shell_quotes(token)


def _cmd_basename(token: str) -> str:
    cleaned = _strip_outer_quotes(token).replace("\\", "/")
    base = cleaned.rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _skip_leading_env_assignments(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return tokens[idx:]


def _is_safe_segment(tokens: list[str]) -> bool:
    rem = _skip_leading_env_assignments(tokens)
    if not rem:
        return True
    head = _cmd_basename(rem[0])
    if head in _SAFE_CMD_BASENAMES:
        return True
    if head in ("python", "python3"):
        idx = 1
        if idx < len(rem) and rem[idx] == "-B":
            idx += 1
        if idx + 1 < len(rem) and rem[idx] == "-m" and rem[idx + 1].lower() == "pytest":
            return True
    return False


def _is_readonly_inspection_segment(tokens: list[str]) -> bool:
    if _is_safe_segment(tokens):
        return True
    rem = _skip_leading_env_assignments(tokens)
    if not rem:
        return True
    if _cmd_basename(rem[0]) == "git":
        i = 1
        n = len(rem)
        while i < n:
            tok = rem[i]
            if tok in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < n:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            return tok.lower() in _READONLY_GIT_SUBCOMMANDS
    return False


def _can_decode_ps_encoded(encoded: str) -> bool:
    """Return True only if token safely decodes as printable UTF-16LE base64."""
    raw = _strip_outer_quotes(encoded).strip()
    if not raw or len(raw) < 4 or not _BASE64_RE.fullmatch(raw):
        return False
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded_bytes = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return False
    if not decoded_bytes or len(decoded_bytes) % 2 != 0:
        return False
    try:
        text = decoded_bytes.decode("utf-16-le")
    except UnicodeDecodeError:
        return False
    text = text.lstrip("\ufeff").rstrip("\x00").strip()
    if not text:
        return False
    printable_count = sum(1 for c in text if c.isprintable() or c in ("\t", "\r", "\n"))
    return (printable_count / len(text)) >= 0.85


def _check_undecodable_ps_encoded(normalized: str) -> str | None:
    """Fail closed if powershell/pwsh uses -EncodedCommand/-enc/-e with invalid payload."""
    for seg in _shell_split.split_shell_segments(normalized):
        tokens, _ok = _shell_split.tokenize_shell_segment(seg)
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            continue
        exe = _cmd_basename(rem[0])
        if exe not in _PS_EXES:
            continue
        i = 1
        while i < len(rem):
            flag = _strip_outer_quotes(rem[i]).lower()
            if flag in _PS_ENCODED_FLAGS:
                if i + 1 >= len(rem):
                    return "Blocked: PowerShell `-EncodedCommand` is missing its payload."
                if not _can_decode_ps_encoded(rem[i + 1]):
                    return "Blocked: undecodable PowerShell `-EncodedCommand` payload (fail-closed)."
                break
            if flag in _PS_VALUE_FLAGS:
                i += 2
                continue
            i += 1
    return None


def _is_recursive_flag(token: str) -> bool:
    low = _strip_outer_quotes(token).lower()
    if low in _PS_RECURSE_FLAGS or low in ("/s", "--recursive"):
        return True
    # Combined POSIX flags like -rf, -fr, -rfi, -rvf.
    if low.startswith("-") and not low.startswith("--") and len(low) >= 2:
        if low[1:].isalpha() and "r" in low[1:] and all(c in "rfivpdx" for c in low[1:]):
            return True
    return False


def _is_destructive_root_or_home_target(target: str) -> bool:
    norm = re.sub(r"/+", "/", target.replace("\\", "/").strip())
    return bool(norm and _ROOT_OR_HOME_TARGET_RE.match(norm))


def _check_root_or_home_recursive_delete(normalized: str) -> str | None:
    """Segment/token-aware check for recursive deletion of filesystem root or home directory."""
    for seg in _shell_split.split_shell_segments(normalized):
        tokens, _ok = _shell_split.tokenize_shell_segment(seg)
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            continue
        head = _cmd_basename(rem[0])
        if head not in _DELETE_CMDS:
            continue
        has_recursive = any(_is_recursive_flag(tok) for tok in rem[1:])
        if not has_recursive:
            continue
        non_flag_targets = [
            _strip_outer_quotes(tok)
            for tok in rem[1:]
            if tok and not tok.startswith("-") and tok.lower() not in ("/s", "/q", "/f")
        ]
        if any(_is_destructive_root_or_home_target(t) for t in non_flag_targets):
            return "Blocked: never recursively delete filesystem root (`/`) or home directory (`~` / `$HOME`)."
    return None


def _check_robocopy_junction_safety(normalized: str) -> str | None:
    """Segment/token-aware guard requiring /XJ or /XJD on robocopy /MIR or /PURGE."""
    for seg in _shell_split.split_shell_segments(normalized):
        tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not tokens:
            continue
        if ok and _is_readonly_inspection_segment(tokens):
            continue
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            continue
        if _cmd_basename(rem[0]) != "robocopy":
            continue
        norm_flags = {_strip_outer_quotes(tok).lower() for tok in rem[1:]}
        if not any(flag in _ROBOCOPY_DANGEROUS_FLAGS for flag in norm_flags):
            continue
        if not any(flag in _ROBOCOPY_SAFE_JUNCTION_FLAGS for flag in norm_flags):
            return _ROBOCOPY_DENY_REASON
    return None


def _check_worktree_recursive_delete(normalized: str) -> str | None:
    """Segment/token-aware check for recursive deletion of git worktrees."""
    for seg in _shell_split.split_shell_segments(normalized):
        tokens, _ok = _shell_split.tokenize_shell_segment(seg)
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            continue
        head = _cmd_basename(rem[0])
        if head not in _DELETE_CMDS:
            continue
        has_recursive = any(_is_recursive_flag(tok) for tok in rem[1:])
        if not has_recursive:
            continue
        non_flag_targets = [_strip_outer_quotes(tok) for tok in rem[1:] if tok and not tok.startswith("-") and tok.lower() not in ("/s", "/q", "/f")]
        if any(_WORKTREE_TARGET_RE.search(t) for t in non_flag_targets):
            return "Blocked: never recursively delete a git worktree; use `git worktree remove`."
    return None


def _expand_commands(cmd: str, max_depth: int = _MAX_EXPAND_DEPTH) -> list[str]:
    """Return deduplicated list of normalized outer command and wrapped inner commands."""
    ordered: list[str] = []
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(cmd, 0)]

    while queue:
        current, depth = queue.pop(0)
        norm = _shell_split.normalize_ps_command(current).strip()
        if norm and norm not in seen:
            seen.add(norm)
            ordered.append(norm)
        if depth >= max_depth:
            continue
        for inner in _shell_split.detect_wrapper_commands(current):
            inner_clean = inner.strip()
            if inner_clean and inner_clean not in seen:
                queue.append((inner_clean, depth + 1))
    return ordered


def _extract_kill_switch_path_arg(tokens: list[str]) -> str | None:
    i = 0
    n = len(tokens)
    while i < n:
        tok = _strip_outer_quotes(tokens[i])
        if tok == "--kill-switch-path" and i + 1 < n:
            return _strip_outer_quotes(tokens[i + 1])
        if tok.startswith("--kill-switch-path="):
            return _strip_outer_quotes(tok.split("=", 1)[1])
        i += 1
    return None


def _resolve_kill_switch_path(
    tokens: list[str],
    cwd: str | None,
    cfg: dict[str, Any] | None = None,
) -> Path:
    base_dir = Path(cwd) if cwd else Path.cwd()
    explicit = _extract_kill_switch_path_arg(tokens)
    if explicit:
        raw_path = explicit
    else:
        raw_path = _DEFAULT_GHOST_HANDS_KILL_SWITCH_PATH
        try:
            loaded = cfg if isinstance(cfg, dict) else config_loader.load_config(cwd)
            gh_cfg = loaded.get("ghost_hands") if isinstance(loaded, dict) else None
            if not isinstance(gh_cfg, dict) and isinstance(loaded, dict):
                gh_cfg = loaded.get("cul")
            if isinstance(gh_cfg, dict):
                configured = gh_cfg.get("kill_switch_path")
                if isinstance(configured, str) and configured.strip():
                    raw_path = configured.strip()
        except Exception as exc:
            _log_degraded("kill_switch_path", exc)
            raw_path = _DEFAULT_GHOST_HANDS_KILL_SWITCH_PATH
    ks_path = Path(raw_path)
    if not ks_path.is_absolute():
        ks_path = base_dir / ks_path
    return ks_path


def _find_active_kill_switch(
    tokens: list[str],
    cwd: str | None,
    cfg: dict[str, Any] | None = None,
) -> Path | None:
    """Return the active kill-switch sentinel path (checking legacy fallback if no explicit path)."""
    ks_path = _resolve_kill_switch_path(tokens, cwd, cfg=cfg)
    if ks_path.exists():
        return ks_path
    if not _extract_kill_switch_path_arg(tokens):
        base_dir = Path(cwd) if cwd else Path.cwd()
        legacy_path = base_dir / _LEGACY_CUL_KILL_SWITCH_PATH
        if legacy_path.exists():
            return legacy_path
    return None


def _extract_subcommand(tokens: list[str]) -> tuple[str, list[str]]:
    i = 0
    n = len(tokens)
    while i < n:
        tok = _strip_outer_quotes(tokens[i])
        if tok == "--kill-switch-path":
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok.lower(), tokens[i + 1 :]
    return "", []


def _detect_cul_target(tokens: list[str]) -> tuple[str, str, list[str]] | None:
    rem = _skip_leading_env_assignments(tokens)
    if not rem:
        return None
    head = _cmd_basename(rem[0])
    if head in ("ghost-hands-cli", "ghost_hands_cli", "cul_cli"):
        subcmd, sub_rest = _extract_subcommand(rem[1:])
        return (head, subcmd, rem[1:] if not subcmd else sub_rest)
    if head == "fractalpus":
        if len(rem) >= 2 and _strip_outer_quotes(rem[1]).lower() in ("hands", "ghost-hands", "cul"):
            subcmd, sub_rest = _extract_subcommand(rem[2:])
            return ("fractalpus", subcmd, rem[2:] if not subcmd else sub_rest)
        return None
    if head in ("python", "python3"):
        idx = 1
        if idx < len(rem) and _strip_outer_quotes(rem[idx]) == "-B":
            idx += 1
        if idx < len(rem) and _cmd_basename(rem[idx]) == "fractalpus_cli.py":
            if idx + 1 < len(rem) and _strip_outer_quotes(rem[idx + 1]).lower() in ("hands", "ghost-hands", "cul"):
                subcmd, sub_rest = _extract_subcommand(rem[idx + 2 :])
                return ("fractalpus", subcmd, rem[idx + 2 :] if not subcmd else sub_rest)
    return None


def _check_cul_safety(text: str, cwd: str | None, cfg: dict[str, Any] | None = None) -> str | None:
    for seg in _shell_split.split_shell_segments(text):
        tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not tokens:
            continue
        if ok and _is_safe_segment(tokens):
            continue

        # Rule A: Raw unleased OS input injection bypass.
        if _RAW_INPUT_INJECTION_RE.search(seg):
            return (
                "Blocked: raw OS input injection (`SendInput` / `user32.SendInput` / "
                "`mouse_event` / `keybd_event`) is forbidden outside leased Ghost Hands runtime paths."
            )

        target = _detect_cul_target(tokens)
        if target is None:
            continue
        kind, subcmd, rest = target

        # Rule B: Direct unguarded `ghost-hands-cli operator` / legacy `cul_cli operator` bypass without `--owned-window-demo`.
        if kind in ("ghost-hands-cli", "ghost_hands_cli", "cul_cli") and subcmd == "operator":
            has_demo = any(
                _strip_outer_quotes(tok) == "--owned-window-demo"
                or _strip_outer_quotes(tok).startswith("--owned-window-demo=")
                for tok in rest
            )
            if not has_demo:
                return (
                    f"Blocked: direct `{kind} operator` requires `--owned-window-demo`. "
                    "Use `fractalpus hands operator` for non-demo operator runs."
                )

        # Rule C: Kill-switch fail-closed gate for operator/capture runs.
        if subcmd in ("operator", "capture"):
            ks_path = _find_active_kill_switch(rest, cwd, cfg=cfg)
            if ks_path is not None:
                return (
                    f"Blocked: Ghost Hands kill-switch sentinel is active at '{ks_path}'. "
                    "Run `fractalpus hands kill-switch clear` before executing operator/capture commands."
                )
    return None


def _canonicalize_segment_for_regex(seg: str) -> str:
    """Replace a quoted or path-prefixed command head with its unquoted basename."""
    tokens, _ok = _shell_split.tokenize_shell_segment(seg)
    if not tokens:
        return seg
    rem = _skip_leading_env_assignments(tokens)
    if not rem:
        return seg
    head = _cmd_basename(rem[0])
    if len(rem) == 1:
        return head
    return " ".join([head, *rem[1:]])


def _is_truthy_env_value(val: str) -> bool:
    return _strip_outer_quotes(val).strip().lower() in ("1", "true", "yes", "on")


def _is_gh_pr_create_args(args: list[str]) -> bool:
    """Return True if `gh` CLI arguments invoke the `pr create` subcommand."""
    i = 0
    n = len(args)
    found_pr = False
    while i < n:
        tok = _strip_outer_quotes(args[i])
        if tok == "--":
            break
        if tok in _GH_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if not found_pr:
            if tok.lower() != "pr":
                return False
            found_pr = True
            i += 1
            continue
        return tok.lower() == "create"
    return False


_GH_PR_CREATE_VALUE_FLAGS = frozenset({
    *_GH_VALUE_FLAGS, "-B", "--base", "-t", "--title", "-b", "--body", "-F", "--body-file",
    "-H", "--head", "-a", "--assignee", "-l", "--label", "-m", "--milestone",
    "-p", "--project", "-r", "--reviewer", "-T", "--template", "--recover",
})


def _gh_pr_flag_value(args: list[str], short_flag: str, long_flag: str, *, label: str) -> str | None:
    """Read a literal `gh pr create` flag value, ignoring flag-like text inside other option values."""
    target: str | None = None
    tokens = iter(args)
    for token in tokens:
        unq = _strip_outer_quotes(token)
        if unq == "--":
            break
        flag, equals, value = unq.partition("=")
        matched = False
        raw_val = ""
        if flag in (short_flag, long_flag):
            matched = True
            raw_val = value if equals else next(tokens, "")
        elif short_flag and unq.startswith(short_flag) and len(unq) > len(short_flag) and not unq.startswith("--"):
            matched = True
            raw_val = unq[len(short_flag):]
        if matched:
            ref = _strip_outer_quotes(raw_val).strip()
            if not ref or ref.startswith("-") or target is not None:
                raise ValueError(f"Missing or ambiguous PR {label}")
            target = ref
        elif not equals and flag in _GH_PR_CREATE_VALUE_FLAGS:
            next(tokens, None)
    return target


def _gh_pr_base(args: list[str]) -> str | None:
    """Read a literal PR target, ignoring flag-like text in titles and bodies."""
    return _gh_pr_flag_value(args, "-B", "--base", label="base")


def _gh_pr_head(args: list[str]) -> str | None:
    """Read an explicit literal PR `--head`/`-H` ref, ignoring flag-like text in other option values."""
    return _gh_pr_flag_value(args, "-H", "--head", label="head")


def _gh_pr_repo(args: list[str]) -> str | None:
    """Read an explicit literal PR `--repo`/`-R` override, ignoring flag-like text in other option values."""
    return _gh_pr_flag_value(args, "-R", "--repo", label="repo")


def _normalize_gh_repo(raw: str | None) -> str:
    """Normalize a GitHub repo slug or URL to lowercase `owner/repo`, or empty string if unparseable."""
    text = (raw or "").strip().strip("'\"")
    if not text:
        return ""
    if text.endswith(".git"):
        text = text[:-4]
    text = text.rstrip("/")
    m = re.match(r"^(?:https?://|ssh://|git://)?(?:[^@/]+@)?github\.com[:/]([^/\s]+/[^/\s]+)$", text, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"github\.com/[^/\s]+/[^/\s]+", text, re.IGNORECASE):
        return text.split("/", 1)[1].lower()
    if re.fullmatch(r"[^/\s:]+/[^/\s:]+", text):
        return text.lower()
    return ""


def _has_valid_pre_pr_receipt(paths: list[Path], head_sha: str) -> bool:
    """Return True if any candidate path holds a valid passing receipt for `head_sha`."""
    for path in paths:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("head_sha") or "").strip().lower() != head_sha:
            continue
        if data.get("all_passed") is not True:
            continue
        ts = data.get("timestamp_utc") or data.get("timestamp")
        if not (isinstance(ts, str) and ts.strip()):
            continue
        disposition = str(data.get("disposition") or "").strip().lower()
        if data.get("no_applicable_tests") is True or disposition == "no_applicable_tests":
            evidence = (
                data.get("no_applicable_tests_reason")
                or data.get("verified_by")
                or data.get("reason")
            )
            if isinstance(evidence, str) and evidence.strip():
                return True
            continue
        has_evidence = False
        if "executed_checks" in data:
            exec_checks = data.get("executed_checks")
            if isinstance(exec_checks, bool) or not isinstance(exec_checks, int) or exec_checks <= 0:
                continue
            has_evidence = True
        invalid_container = False
        for key in ("checks", "results", "gates", "steps"):
            if key in data:
                container = data.get(key)
                if not isinstance(container, (list, dict)) or len(container) == 0:
                    invalid_container = True
                    break
                has_evidence = True
        if invalid_container or not has_evidence:
            continue
        return True
    return False


_SCAR_SUFFIXES = {
    "python": (".py", ".pyw", ".pyi"),
    "rust": (".rs",),
    "typescript": (".ts", ".tsx", ".mts", ".cts"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "blood": (".blood", ".bld"),
    "shell": (".sh", ".bash", ".zsh", ".ps1", ".cmd", ".bat"),
}

_WAVE_INDEX_RE = re.compile(r"(?:rev|wave)[_-]?(\d+)", re.IGNORECASE)


def _parse_wave_index_value(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        if value.strip().isdecimal():
            return int(value)
        match = _WAVE_INDEX_RE.search(value.strip())
        if match:
            return int(match.group(1))
    return None


def _resolve_current_wave_index(repo_root: Path) -> int | None:
    mission_path = repo_root / ".ops" / "MISSION.json"
    try:
        data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    active_wave = data.get("active_wave")
    active = active_wave if isinstance(active_wave, dict) else {}
    for key in ("wave_index", "revision", "wave"):
        for source in (active, data):
            idx = _parse_wave_index_value(source.get(key))
            if idx is not None:
                return idx
    return None


def _read_git_blob_stdlib(repo_root: Path, head_ref: str, rel: str) -> str | None:
    """Read committed file content from `head_ref:rel`, returning None only if absent in `head_ref`."""
    spec = f"{head_ref}:{rel}"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", spec],
        capture_output=True,
        timeout=15,
        check=False,
        creationflags=_WIN32_NO_WINDOW,
    )
    if proc.returncode == 0:
        return proc.stdout.decode("utf-8-sig", errors="replace")
    check_proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", spec],
        capture_output=True,
        timeout=15,
        check=False,
        creationflags=_WIN32_NO_WINDOW,
    )
    if check_proc.returncode != 0:
        head_proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{head_ref}^{{commit}}"],
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if head_proc.returncode == 0:
            return None
    err = (proc.stderr or check_proc.stderr or b"").decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"git show {spec} failed (rc={proc.returncode}): {err or 'unknown error'}")


def _scar_glob_matches(path: str, pattern: str) -> bool:
    """Match repo-relative components. Only ** may cross directory boundaries."""
    parts = path.split("/")
    positions = {0}
    for token in pattern.removeprefix("./").split("/"):
        if token == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                i + 1 for i in positions if i < len(parts) and fnmatch.fnmatchcase(parts[i], token)
            }
        if not positions:
            return False
    return len(parts) in positions


def _scar_eager_import(node: ast.AST, module: str) -> int | None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return None
    if isinstance(node, ast.Import):
        if any(alias.name.split(".")[0] == module for alias in node.names):
            return node.lineno
    elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == module:
        return node.lineno
    children = ast.iter_child_nodes(node)
    if isinstance(node, ast.If) and (
        isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
        or isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING"
        and isinstance(node.test.value, ast.Name) and node.test.value.id == "typing"
    ):
        children = iter(node.orelse)
    elif isinstance(node, ast.Try):
        for handler in node.handlers:
            types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
            if any(
                (isinstance(t, ast.Name) and t.id in ("ImportError", "ModuleNotFoundError"))
                or (isinstance(t, ast.Attribute) and t.attr == "ImportError"
                    and isinstance(t.value, ast.Name) and t.value.id == "builtins")
                for t in types
            ):
                children = iter((*node.handlers, *node.orelse, *node.finalbody))
                break
    for child in children:
        line = _scar_eager_import(child, module)
        if line is not None:
            return line
    return None


def _scar_ast_line(tree: ast.Module, predicate: str) -> int | None:
    if predicate.startswith("ast:import:"):
        return _scar_eager_import(tree, predicate.removeprefix("ast:import:"))
    call = re.fullmatch(r"ast:call:([\w.]+)(?::(missing_kwarg|kwarg_true):(\w+))?", predicate)
    if not call and predicate not in ("ast:bare_except", "ast:except_pass", "ast:assert_false"):
        raise ValueError("Unsupported scar AST predicate")
    for node in ast.walk(tree):
        if call and isinstance(node, ast.Call):
            func = node.func
            attrs = []
            while isinstance(func, ast.Attribute):
                attrs.append(func.attr)
                func = func.value
            if not isinstance(func, ast.Name) or ".".join((func.id, *reversed(attrs))) != call[1]:
                continue
            kwargs = {kw.arg: kw.value for kw in node.keywords}
            value = kwargs.get(call[3])
            # An unpacked **mapping may supply the keyword.
            if (
                not call[2]
                or (call[2] == "missing_kwarg" and value is None and None not in kwargs)
                or (call[2] == "kwarg_true" and isinstance(value, ast.Constant) and value.value is True)
            ):
                return node.lineno
        elif isinstance(node, ast.ExceptHandler):
            if predicate == "ast:bare_except" and node.type is None:
                return node.lineno
            if predicate == "ast:except_pass" and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                return node.lineno
        elif predicate == "ast:assert_false" and isinstance(node, ast.Assert):
            if isinstance(node.test, ast.Constant) and node.test.value is False:
                return node.lineno
    return None


def _evaluate_compiled_scar_rules_stdlib(
    repo_root: Path, changed_files: list[str], head_ref: str = "HEAD",
) -> str | None:
    rules_path = repo_root / ".ops" / "rsi" / "compiled_scar_rules.json"
    context = ".ops/rsi/compiled_scar_rules.json"
    try:
        try:
            raw = rules_path.read_bytes()
        except FileNotFoundError:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("rules", []), list):
            raise ValueError("Expected an object with a rules list")
        if not data.get("rules"):
            return None

        current_wave_index = _resolve_current_wave_index(repo_root)

        # Compile once per rule, then read and parse each applicable committed blob at most once.
        active = []
        for rule in data["rules"]:
            if not isinstance(rule, dict):
                raise ValueError("Invalid scar rule")
            if not rule.get("active", True) or rule.get("severity") not in ("P0", "P1"):
                continue
            raw_created = rule.get("created_wave_index")
            created_idx = raw_created if type(raw_created) is int else None
            if created_idx is None or created_idx == 0:
                parsed_wave = _parse_wave_index_value(rule.get("wave_id"))
                if parsed_wave is not None:
                    created_idx = parsed_wave
            expires_after = rule.get("expires_after_waves", 5)
            if (
                current_wave_index is not None
                and type(created_idx) is int
                and type(expires_after) is int
                and expires_after > 0
                and (current_wave_index - created_idx >= expires_after)
            ):
                continue
            context = str(rule["rule_id"])
            globs = rule.get("affected_globs") or []
            if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
                raise ValueError("Invalid affected_globs")
            language = str(rule.get("language", "")).lower()
            suffixes = () if language in ("", "*", "any", "all", "generic") else _SCAR_SUFFIXES.get(language)
            if suffixes is None:
                continue
            pattern = rule["pattern_or_ast_predicate"]
            if not isinstance(pattern, str) or not pattern:
                raise ValueError("Missing scar pattern")
            is_ast = rule.get("kind") == "ast_predicate" or pattern.startswith("ast:")
            active.append((rule, suffixes, globs, None if is_ast else re.compile(pattern, re.MULTILINE)))

        if not active:
            return None

        for rel in changed_files:
            norm_rel = rel.replace("\\", "/")
            while norm_rel.startswith("./"):
                norm_rel = norm_rel[2:]
            if norm_rel == ".ops" or norm_rel.startswith(".ops/"):
                continue
            source = None
            tree = None
            for rule, suffixes, globs, regex in active:
                if suffixes and not norm_rel.lower().endswith(suffixes):
                    continue
                if regex is None and not norm_rel.lower().endswith(_SCAR_SUFFIXES["python"]):
                    continue
                if globs and not any(_scar_glob_matches(norm_rel, g) for g in globs):
                    continue
                context = f"{rule['rule_id']} in {norm_rel}"
                if source is None:
                    source = _read_git_blob_stdlib(repo_root, head_ref, norm_rel)
                    if source is None:
                        break
                if regex is None:
                    if tree is None:
                        tree = ast.parse(source, filename=norm_rel)
                    line = _scar_ast_line(tree, rule["pattern_or_ast_predicate"])
                else:
                    match = regex.search(source)
                    line = source.count("\n", 0, match.start()) + 1 if match else None
                if line is not None:
                    return f"Blocked by compiled scar rule {context}:{line}: {rule.get('reason') or 'violation'}"
    except (
        OSError, ValueError, KeyError, SyntaxError, re.error,
        RecursionError, OverflowError, RuntimeError, subprocess.SubprocessError,
    ) as exc:
        _log_degraded("compiled_scar_rules", exc)
        return f"Blocked by compiled scar rule check: cannot evaluate {context} ({type(exc).__name__})."
    return None


_DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico")


class _PrBase(NamedTuple):
    ref: str
    sha: str
    merge_sha: str


def _resolve_pre_pr_diff_stats(
    resolved_cwd: str, target: str | None = None, head: str = "HEAD",
) -> tuple[list[str], int, _PrBase | None]:
    """Distinguish a repository without a base from a failed diff."""
    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", resolved_cwd, *args], capture_output=True, timeout=15,
            check=False, creationflags=_WIN32_NO_WINDOW,
        )

    if target is not None:
        git("check-ref-format", f"refs/heads/{target}").check_returncode()
        candidates = (
            (f"origin/{target}", f"refs/remotes/origin/{target}"),
            (target, f"refs/heads/{target}"),
        )
    else:
        candidates = tuple((ref, ref) for ref in ("origin/main", "main", "origin/master", "master", "HEAD~1"))
    for base, candidate in candidates:
        probe = git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
        if probe.returncode == 0:
            base_sha = probe.stdout.decode("utf-8", "replace").strip().lower()
            break
        if probe.returncode != 1:
            probe.check_returncode()
    else:
        if target is not None:
            raise ValueError("Unresolved PR base")
        return [], 0, None

    mb_proc = git("merge-base", base_sha, head)
    if target is not None:
        mb_proc.check_returncode()
    merge_base_sha = (
        mb_proc.stdout.decode("utf-8", "replace").strip().lower()
        if mb_proc.returncode == 0
        else ""
    )
    diff = git("diff", "--numstat", "-z", merge_base_sha or base_sha, head)
    diff.check_returncode()

    files: list[str] = []
    code_loc = 0
    # -z preserves arbitrary filenames. Renames have separate old and new paths.
    fields = iter(diff.stdout.decode("utf-8", "surrogateescape").split("\0"))
    for row in fields:
        if not row:
            continue
        added, deleted, path = row.split("\t", 2)
        if not path:
            next(fields, None)
            path = next(fields, "")
            if not path:
                raise ValueError("Incomplete Git rename")
        files.append(path)
        if not path.startswith("docs/") and not path.lower().endswith(_DOC_SUFFIXES):
            code_loc += sum(int(n) for n in (added, deleted) if n != "-")
    return files, code_loc, _PrBase(base, base_sha, merge_base_sha)


_ASTRA_COMPLETED_VERDICTS = frozenset({"PASS", "FAIL", "BLOCK MERGE", "CHANGES_REQUESTED"})
_ASTRA_BAD_STATUSES = frozenset({"error", "timeout", "timed_out", "aborted", "crashed"})
_ASTRA_BAD_DISPOSITIONS = frozenset({"unverified_hold"})


def _astra_execution_error(data: dict[str, Any]) -> str | None:
    """Reject errored/timed-out/unverified audit executions at top-level or nested review_disposition."""
    scopes: list[tuple[str, dict[str, Any]]] = [("", data)]
    raw_disp = data.get("review_disposition")
    if raw_disp is not None:
        if not isinstance(raw_disp, dict):
            return "audit execution invalid (corrupt review_disposition)"
        scopes.append(("review_disposition.", raw_disp))
    for prefix, obj in scopes:
        if "diff_verified" in obj and obj["diff_verified"] is not True:
            return f"audit execution failed ({prefix}diff_verified)"
        exit_code = obj.get("exit_code")
        if exit_code is not None and (type(exit_code) is not int or exit_code != 0):
            return f"audit execution failed ({prefix}exit_code={exit_code})"
        if obj.get("timed_out") is True or obj.get("error"):
            return f"audit execution errored/timed out ({prefix}error)"
        status = str(obj.get("status") or "").strip().lower()
        if status in _ASTRA_BAD_STATUSES:
            return f"audit {prefix}status={status[:32]}"
        if prefix:
            nested_verdict = str(obj.get("verdict") or "").strip().upper()
            if nested_verdict and nested_verdict not in _ASTRA_COMPLETED_VERDICTS:
                return f"audit {prefix}verdict={nested_verdict[:32]}"
            disposition = str(obj.get("disposition") or "").strip().lower()
            if disposition in _ASTRA_BAD_DISPOSITIONS:
                return f"audit {prefix}disposition={disposition[:32]}"
    return None


def _base_advance_is_disjoint(
    resolved_cwd: str,
    base: _PrBase,
    pr_files: list[str] | tuple[str, ...] | None,
    rec_base: str = "",
) -> bool:
    """Return True iff rec_base is in base.merge_sha..base.sha and advance is disjoint from pr_files."""
    if not resolved_cwd or not base.merge_sha or not base.sha or pr_files is None:
        return False
    if base.merge_sha == base.sha:
        return False
    if rec_base and rec_base != base.merge_sha and not (
        _is_git_ancestor(resolved_cwd, base.merge_sha, rec_base)
        and _is_git_ancestor(resolved_cwd, rec_base, base.sha)
    ):
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", resolved_cwd, "diff", "--name-only", "-z", f"{base.merge_sha}..{base.sha}"],
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    base_files = {
        p.replace("\\", "/")
        for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0")
        if p
    }
    pr_set = {p.replace("\\", "/") for p in pr_files if p}
    return base_files.isdisjoint(pr_set)


def _has_valid_shift_left_astra_receipt(
    paths: list[Path],
    head_sha: str,
    base: _PrBase | None,
    *,
    explicit: bool,
    allow_p1: bool = False,
    allow_p0: bool = False,
    resolved_cwd: str = "",
    pr_files: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    detail = "missing"
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            detail = "corrupt"
            continue
        if not isinstance(data, dict):
            detail = "corrupt"
            continue
        if str(data.get("head_sha") or "").strip().lower() != head_sha:
            detail = "stale/wrong SHA"
            continue
        verdict = str(data.get("verdict") or "").strip().upper()
        if allow_p1 or allow_p0:
            if verdict not in _ASTRA_COMPLETED_VERDICTS:
                detail = f"verdict={verdict[:32] or 'missing'}"
                continue
        elif verdict != "PASS":
            detail = f"verdict={verdict[:32] or 'missing'}"
            continue
        if not any(isinstance(ts, str) and ts.strip() for ts in (data.get("timestamp_utc"), data.get("timestamp"))):
            detail = "missing timestamp"
            continue
        if base:
            rec_merge_base = str(data.get("merge_base_sha") or "").strip().lower()
            rec_base = str(data.get("base_sha") or "").strip().lower()
            if explicit:
                if data.get("base_ref") != base.ref:
                    detail = "mismatched base_ref"
                    continue
                if rec_merge_base != base.merge_sha:
                    detail = "mismatched merge_base_sha"
                    continue
                if rec_base != base.sha:
                    if not (
                        base.merge_sha
                        and _base_advance_is_disjoint(resolved_cwd, base, pr_files, rec_base=rec_base)
                    ):
                        detail = "mismatched base_sha"
                        continue
            if not rec_merge_base and not rec_base:
                detail = "missing base_sha"
                continue
            if rec_merge_base == head_sha or (not rec_merge_base and rec_base == head_sha):
                detail = "empty diff base==HEAD"
                continue
            if rec_merge_base:
                if rec_merge_base not in (base.merge_sha, base.sha):
                    detail = "mismatched merge_base_sha"
                    continue
            elif rec_base not in (base.merge_sha, base.sha):
                detail = "mismatched base_sha"
                continue
        p0 = data.get("p0_count")
        if type(p0) is not int or p0 < 0:
            detail = "invalid p0_count"
            continue
        p1 = data.get("p1_count")
        if type(p1) is not int or p1 < 0:
            detail = "invalid p1_count"
            continue
        # Reject errored/timed-out/unverified audit executions before relaxing verdict checks.
        exec_err = _astra_execution_error(data)
        if exec_err:
            detail = exec_err
            continue
        raw_disp = data.get("review_disposition")
        if isinstance(raw_disp, dict):
            rd_p0 = raw_disp.get("p0_count")
            if rd_p0 is not None and (type(rd_p0) is not int or rd_p0 < 0):
                detail = "invalid review_disposition.p0_count"
                continue
            if rd_p0 and rd_p0 > p0:
                p0 = rd_p0
        if verdict != "PASS" and p0 == 0 and p1 == 0:
            detail = f"unverified {verdict} with 0 findings"
            continue
        if p0 and not allow_p0:
            detail = f"p0_count>0 ({p0})"
            continue
        if p1 and not allow_p1:
            detail = f"p1_count>0 ({p1})"
            continue
        return True, ""
    return False, detail


def _find_receipt_p0_detail(
    paths: list[Path],
    commit_sha: str,
    base: _PrBase | None,
    *,
    explicit: bool,
) -> str | None:
    """Detect recorded P0s independently of base-tip advancement or execution errors."""
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("head_sha") or "").strip().lower() != commit_sha:
            continue
        if base:
            rec_base_ref = str(data.get("base_ref") or "").strip()
            if (
                explicit
                and rec_base_ref
                and rec_base_ref.removeprefix("origin/") != base.ref.removeprefix("origin/")
            ):
                continue
            rec_merge_base = str(data.get("merge_base_sha") or "").strip().lower()
            rec_base = str(data.get("base_sha") or "").strip().lower()
            if not rec_merge_base and not rec_base:
                continue
            if rec_merge_base == commit_sha or (not rec_merge_base and rec_base == commit_sha):
                continue
            # Reachability scopes negative evidence. Only approvals must match
            # today's merge base, which can advance when main is merged in.
        p0_val = 0
        raw_p0 = data.get("p0_count")
        if type(raw_p0) is int and raw_p0 > 0:
            p0_val = raw_p0
        raw_disp = data.get("review_disposition")
        if isinstance(raw_disp, dict):
            rd_p0 = raw_disp.get("p0_count")
            if type(rd_p0) is int and rd_p0 > p0_val:
                p0_val = rd_p0
        if p0_val > 0:
            return f"p0_count>0 ({p0_val})"
    return None


def _is_git_ancestor(resolved_cwd: str, ancestor_sha: str, descendant_sha: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", resolved_cwd, "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _list_branch_ancestor_shas(
    resolved_cwd: str,
    base: _PrBase | None,
    head_sha: str,
    *,
    first_parent: bool = False,
) -> tuple[list[str], bool]:
    """List all reachable ancestors in range_base..head_sha without truncating history."""
    if not base:
        return [], True
    range_base = base.merge_sha or base.sha
    if not range_base or range_base == head_sha:
        return [], True
    cmd = ["git", "-C", resolved_cwd, "rev-list"]
    if first_parent:
        cmd.append("--first-parent")
    cmd.append(f"{range_base}..{head_sha}")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
    except Exception:
        return [], False
    if proc.returncode != 0:
        return [], False
    ancestors: list[str] = []
    for line in proc.stdout.splitlines():
        sha = line.strip().lower()
        if sha and sha != head_sha and _HEX_40_RE.fullmatch(sha):
            ancestors.append(sha)
    return ancestors, True


def _unconfirmed_rebase_p0(
    cwd: str, receipt_dirs: list[Path], base: _PrBase, lineage: set[str],
    clean: list[str], *, explicit: bool,
) -> str | None:
    """Use branch reflog transitions to link rewritten tips to their old receipts."""
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, check=True, timeout=15,
            encoding="utf-8", errors="replace", creationflags=_WIN32_NO_WINDOW,
        ).stdout.strip()

    try:
        # Reflogs are interleaved newest first. Pair each branch update with
        # its own preceding tip, even after checkout -b at the replayed tip.
        pending: dict[str, str] = {}
        for entry in git("reflog", "show", "--all", "--format=%H %gD %gs").splitlines():
            old_tip, _, rest = entry.partition(" ")
            selector, _, action = rest.partition(" ")
            ref = selector.partition("@{")[0]
            if not ref.startswith("refs/heads/"):
                continue
            tip = pending.pop(ref, None)
            if action.startswith("rebase (finish)"):
                pending[ref] = old_tip
            if tip not in lineage or any(_is_git_ancestor(cwd, tip, sha) for sha in clean):
                continue
            for sha in git("rev-list", f"{base.sha}..{old_tip}").splitlines():
                paths = [d / f"{sha}.astra.json" for d in receipt_dirs]
                detail = _find_receipt_p0_detail(paths, sha, base, explicit=explicit)
                if detail:
                    return f"unresolved pre-rebase P0 on {sha[:8]} ({detail})"
                lineage.add(sha)
    except (OSError, subprocess.SubprocessError):
        return "incomplete rebase history scan"
    return None


def _has_rev60_one_pass_astra_receipt(
    resolved_cwd: str,
    receipt_dirs: list[Path],
    head_sha: str,
    base: _PrBase | None,
    *,
    explicit: bool,
    pr_files: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """Rev 60 Law 1: 1-pass-per-PR Shift-Left Astra gate with fail-closed P0 safety."""
    head_paths = [d / f"{head_sha}.astra.json" for d in receipt_dirs]
    head_p0 = _find_receipt_p0_detail(head_paths, head_sha, base, explicit=explicit)
    if head_p0:
        return False, head_p0
    valid, detail = _has_valid_shift_left_astra_receipt(
        head_paths,
        head_sha,
        base,
        explicit=explicit,
        allow_p1=False,
        resolved_cwd=resolved_cwd,
        pr_files=pr_files,
    )
    if valid:
        return True, ""

    # If exact-HEAD has a completed receipt with p0_count == 0 (e.g. p1_count > 0),
    # allow ONLY if a prior ancestor commit on the feature's first-parent lineage already
    # had a valid Astra receipt (>= 2 passes ran with 0 P0s — never trap on Pass 2+ P1s).
    head_p0_clean, head_p0_detail = _has_valid_shift_left_astra_receipt(
        head_paths,
        head_sha,
        base,
        explicit=explicit,
        allow_p1=True,
        resolved_cwd=resolved_cwd,
        pr_files=pr_files,
    )
    if head_p0_clean:
        fp_ancestors, fp_ok = _list_branch_ancestor_shas(
            resolved_cwd, base, head_sha, first_parent=True,
        )
        if not fp_ok:
            return False, "incomplete first-parent ancestry scan"
        for anc_sha in fp_ancestors:
            anc_paths = [d / f"{anc_sha}.astra.json" for d in receipt_dirs]
            anc_valid, _ = _has_valid_shift_left_astra_receipt(
                anc_paths,
                anc_sha,
                base,
                explicit=explicit,
                allow_p1=True,
                allow_p0=True,
                resolved_cwd=resolved_cwd,
                pr_files=pr_files,
            )
            if anc_valid:
                return True, ""
        return False, detail
    if head_p0_detail.startswith("audit "):
        return False, head_p0_detail

    # If exact-HEAD receipt exists and failed even p0_count == 0 (e.g. p0_count > 0 or corrupt),
    # fail-closed: never let an older ancestor override a newer HEAD failure.
    if detail != "missing":
        return False, detail

    # Rev 60 1-Pass-Per-PR Cure Flow: exact-HEAD .astra.json is absent.
    # 1. Check ALL reachable ancestors (no commit cap) for unresolved P0s, even after base-tip drift.
    # 2. Restrict Pass-1 approval eligibility to the feature's first-parent lineage.
    all_ancestors, all_ok = _list_branch_ancestor_shas(
        resolved_cwd, base, head_sha, first_parent=False,
    )
    if not all_ok:
        return False, "incomplete ancestry scan"
    fp_ancestors, fp_ok = _list_branch_ancestor_shas(
        resolved_cwd, base, head_sha, first_parent=True,
    )
    if not fp_ok:
        return False, "incomplete first-parent ancestry scan"
    fp_set = set(fp_ancestors)

    clean_all_shas: list[str] = []
    clean_fp_shas: list[str] = []
    p0_entries: list[tuple[str, str]] = []
    for anc_sha in all_ancestors:
        anc_paths = [d / f"{anc_sha}.astra.json" for d in receipt_dirs]
        p0_detail = _find_receipt_p0_detail(anc_paths, anc_sha, base, explicit=explicit)
        if p0_detail is not None:
            p0_entries.append((anc_sha, p0_detail))
            # A second file for this SHA cannot confirm its own P0.
            continue
        anc_valid, _ = _has_valid_shift_left_astra_receipt(
            anc_paths,
            anc_sha,
            base,
            explicit=explicit,
            allow_p1=True,
            resolved_cwd=resolved_cwd,
            pr_files=pr_files,
        )
        if anc_valid:
            clean_all_shas.append(anc_sha)
            if anc_sha in fp_set:
                clean_fp_shas.append(anc_sha)

    for p0_sha, p0_detail in p0_entries:
        if not any(_is_git_ancestor(resolved_cwd, p0_sha, c_sha) for c_sha in clean_all_shas):
            return (
                False,
                f"unresolved Pass-1 P0 on ancestor {p0_sha[:8]} ({p0_detail}); "
                "requires descendant p0_count == 0 confirmation receipt",
            )
    if clean_fp_shas:
        if base:
            problem = _unconfirmed_rebase_p0(
                resolved_cwd, receipt_dirs, base, fp_set | {head_sha}, clean_all_shas, explicit=explicit,
            )
            if problem:
                return False, problem
        return True, ""
    return False, detail


def _explicit_require_create_receipt(cfg: dict[str, Any] | None) -> bool | None:
    """Return explicit boolean policy from `pr_verify_gate` / `bon_mav`, or `None` if unset.

    Checks both `require_create_receipt` and `require_receipt` in each section to match
    native PR gate policy (`guards_ext_pr_policy.blood`). Returns `True` if any explicit
    boolean is `True` (fail-closed).
    """
    if not isinstance(cfg, dict):
        return None
    explicit: list[bool] = []
    for section in ("pr_verify_gate", "bon_mav"):
        sec = cfg.get(section)
        if isinstance(sec, dict):
            for key in ("require_create_receipt", "require_receipt"):
                val = sec.get(key)
                if isinstance(val, bool):
                    explicit.append(val)
    if not explicit:
        return None
    return any(explicit)


def _read_own_repo_explicit_receipt_policy(repo_root: str) -> tuple[bool | None, bool]:
    """Read explicit receipt-policy booleans solely from `repo_root`'s own config files.

    Returns `(explicit_bool_or_none, malformed)`. Checks `fractalpus.config.json` and
    `.ops/{ORG_CONFIG.json,fractalpus.json,fractalpus.local.json}` independently of
    primary-repo inheritance so a strict linked worktree cannot be weakened by a primary
    override.
    """
    root = Path(repo_root)
    paths = [
        root / "fractalpus.config.json",
        root / ".ops" / "ORG_CONFIG.json",
        root / ".ops" / "fractalpus.json",
        root / ".ops" / "fractalpus.local.json",
    ]
    explicit: list[bool] = []
    for path in paths:
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            continue
        except OSError:
            return None, True
        try:
            data = json.loads(raw)
        except ValueError:
            return None, True
        if not isinstance(data, dict):
            return None, True
        val = _explicit_require_create_receipt(data)
        if val is not None:
            explicit.append(val)
    if not explicit:
        return None, False
    return any(explicit), False


def _is_codex_cli_installed(cfg: dict[str, Any] | None = None) -> bool:
    """Return True when the `codex` CLI binary is available on PATH or configured explicitly."""
    env_codex = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_codex and (os.path.isfile(env_codex) or shutil.which(env_codex)):
        return True
    if isinstance(cfg, dict):
        for section_name in ("pre_pr", "astra_pool", "codex"):
            sec = cfg.get(section_name)
            if isinstance(sec, dict):
                for key in ("codex_bin", "codex_path"):
                    raw = sec.get(key)
                    if isinstance(raw, str) and raw.strip():
                        candidate = raw.strip()
                        if os.path.isfile(candidate) or shutil.which(candidate):
                            return True
        for key in ("codex_bin", "codex_path"):
            raw = cfg.get(key)
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip()
                if os.path.isfile(candidate) or shutil.which(candidate):
                    return True
    names = ("codex", "codex.cmd", "codex.exe") if os.name == "nt" else ("codex",)
    return any(shutil.which(name) is not None for name in names)


def _has_recorded_head_astra_p0(receipt_dirs: list[Path], head_sha: str) -> bool:
    """Return True if an existing HEAD `.astra.json` receipt records `p0_count > 0`."""
    for rdir in receipt_dirs:
        path = rdir / f"{head_sha}.astra.json"
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            p0 = data.get("p0_count")
            if type(p0) is int and p0 > 0:
                return True
    return False


def _resolve_require_create_receipt(cfg: dict[str, Any] | None, repo_root: str) -> bool:
    """Resolve whether a missing `.ops/pre_pr_receipts/<head_sha>.json` blocks `gh pr create`.

    Defaults to `False` (opt-in) when neither `pr_verify_gate` nor `bon_mav` explicitly sets a
    boolean. Malformed repo config fails closed. When running inside a linked git worktree
    (and inheritance is not disabled), neither a worktree-local `False` may weaken an
    explicitly strict primary repo nor a primary `False` may weaken an explicitly strict
    linked worktree.
    """
    explicit = _explicit_require_create_receipt(cfg)
    effective = False if explicit is None else explicit
    if not effective:
        wt_explicit, wt_malformed = _read_own_repo_explicit_receipt_policy(repo_root)
        if wt_malformed or wt_explicit is True:
            return True
    if not effective and not _is_truthy_env_value(os.environ.get("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "")):
        try:
            primary_root = config_loader.resolve_primary_repo_root(repo_root)
            if primary_root is not None:
                primary_cfg = config_loader.load_config(primary_root, inherit_worktree_config=False)
                if _explicit_require_create_receipt(primary_cfg) is True:
                    return True
                prim_explicit, prim_malformed = _read_own_repo_explicit_receipt_policy(primary_root)
                if prim_malformed or prim_explicit is True:
                    return True
        except Exception as exc:
            _log_degraded("pre_pr_primary_config", exc)
            return True
    return effective


def _resolve_checkout_gh_repo(resolved_cwd: str, cfg: dict[str, Any]) -> str:
    """Resolve normalized `owner/repo` for the checkout via `github.repo` config or `origin` remote."""
    gh_cfg = cfg.get("github") if isinstance(cfg, dict) else None
    configured = _normalize_gh_repo(gh_cfg.get("repo") if isinstance(gh_cfg, dict) else "")
    if configured:
        return configured
    try:
        proc = subprocess.run(
            ["git", "-C", resolved_cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if proc.returncode == 0:
            return _normalize_gh_repo(proc.stdout)
    except Exception:
        pass
    return ""


# Reason+Expiry: prevents blind red PRs failing 7s local gates; valid while GitHub PRs are created via gh pr create.
def _check_pre_pr_receipt_guard(
    text: str, cwd: str | None, rails: dict[str, Any], cfg: dict[str, Any] | None = None,
) -> str | None:
    if not rails.get("block_unverified_pr_create", True):
        return None
    if _is_truthy_env_value(os.environ.get(_PRE_PR_BYPASS_ENV, "")):
        return None

    initial_cwd = cwd or os.getcwd()
    effective_cwd = initial_cwd
    segment_env_bypass = False
    segment_gh_repo = os.environ.get("GH_REPO", "").strip()
    pending_cd_targets: list[str] = []

    for seg in _shell_split.split_shell_segments(text):
        env_m = _PRIOR_ENV_BYPASS_RE.match(seg.strip())
        if env_m:
            if _is_truthy_env_value(env_m.group(1)):
                segment_env_bypass = True
            continue
        gh_repo_m = _PRIOR_GH_REPO_RE.match(seg.strip())
        if gh_repo_m:
            segment_gh_repo = _strip_outer_quotes(gh_repo_m.group(1)).strip()
            continue

        tokens, _ok = _shell_split.tokenize_shell_segment(seg)
        if not tokens:
            continue
        if _is_readonly_inspection_segment(tokens):
            continue

        inline_bypass = False
        inline_gh_repo: str | None = None
        idx = 0
        while idx < len(tokens):
            m = _ENV_ASSIGN_RE.match(tokens[idx])
            if not m:
                break
            key = tokens[idx][: m.end() - 1]
            val = tokens[idx][m.end() :]
            if key == _PRE_PR_BYPASS_ENV and _is_truthy_env_value(val):
                inline_bypass = True
            elif key == "GH_REPO":
                inline_gh_repo = _strip_outer_quotes(val).strip()
            idx += 1

        rem = tokens[idx:]
        if not rem:
            continue

        head = _cmd_basename(rem[0])
        if head in _CD_CMDS:
            cd_idx = 1
            if cd_idx < len(rem) and _strip_outer_quotes(rem[cd_idx]).lower() in ("-path", "-literalpath"):
                cd_idx += 1
            if cd_idx < len(rem):
                target = _strip_outer_quotes(rem[cd_idx]).strip()
                if target:
                    pending_cd_targets.append(target)
            continue

        if inline_bypass or segment_env_bypass:
            continue

        if head != "gh":
            continue
        if not _is_gh_pr_create_args(rem[1:]):
            continue

        if any(
            (unq := _strip_outer_quotes(tok)) == _PRE_PR_BYPASS_FLAG
            or unq.startswith(f"{_PRE_PR_BYPASS_FLAG}=")
            for tok in rem[1:]
        ):
            continue

        resolved_cwd = effective_cwd
        unresolved_cd = False
        if pending_cd_targets:
            for cd_target in pending_cd_targets:
                try:
                    cand = Path(cd_target)
                    if not cand.is_absolute():
                        cand = Path(resolved_cwd) / cand
                    if cand.is_dir():
                        resolved_cwd = str(cand)
                    else:
                        unresolved_cd = True
                except OSError:
                    unresolved_cd = True
            effective_cwd = resolved_cwd
            pending_cd_targets.clear()
        if unresolved_cd:
            return "Blocked (fail-closed): unable to resolve directory change target before `gh pr create`."

        try:
            top_proc = subprocess.run(
                ["git", "-C", resolved_cwd, "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            head_proc = subprocess.run(
                ["git", "-C", resolved_cwd, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
        except Exception as exc:
            _log_degraded("pre_pr_receipt_guard", exc)
            return f"Blocked (fail-closed): Pre-PR receipt verification failed ({type(exc).__name__})."

        if head_proc.returncode != 0:
            return None
        raw_head = head_proc.stdout.strip()
        if not _HEX_40_RE.fullmatch(raw_head):
            return None
        head_sha = raw_head.lower()
        try:
            explicit_head = _gh_pr_head(rem[1:])
        except ValueError as exc:
            return f"Blocked (fail-closed): unable to parse PR `--head` ({exc})."
        if explicit_head is not None:
            try:
                eh_proc = subprocess.run(
                    ["git", "-C", resolved_cwd, "rev-parse", "--verify", "--quiet", f"{explicit_head}^{{commit}}"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    creationflags=_WIN32_NO_WINDOW,
                )
            except Exception as exc:
                _log_degraded("pre_pr_explicit_head", exc)
                return f"Blocked (fail-closed): unable to verify explicit `--head` ({type(exc).__name__})."
            eh_raw = eh_proc.stdout.strip()
            if eh_proc.returncode != 0 or not _HEX_40_RE.fullmatch(eh_raw):
                return f"Blocked (fail-closed): unable to resolve explicit `--head` {explicit_head!r} to a commit SHA."
            head_sha = eh_raw.lower()

        repo_root_str = top_proc.stdout.strip() if top_proc.returncode == 0 else ""
        repo_root = Path(repo_root_str or resolved_cwd)
        candidates = [repo_root / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"]
        fallback_path = Path(resolved_cwd) / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"
        if fallback_path not in candidates:
            candidates.append(fallback_path)

        # Resolve policy from the Git top-level root (not a subdirectory with a nested `.ops/`),
        # and fail closed (never inherit the caller's opt-out) if target config loading fails.
        active_cfg = cfg if isinstance(cfg, dict) else {}
        active_rails = rails
        if os.path.normcase(os.path.abspath(str(repo_root))) != os.path.normcase(os.path.abspath(initial_cwd)):
            try:
                loaded_target_cfg = config_loader.load_config(str(repo_root))
                if isinstance(loaded_target_cfg, dict):
                    active_cfg = loaded_target_cfg
                    target_sr = active_cfg.get("safety_rails")
                    active_rails = target_sr if isinstance(target_sr, dict) else {}
                else:
                    active_cfg = {}
                    active_rails = {}
            except Exception as exc:
                _log_degraded("pre_pr_target_config", exc)
                active_cfg = {}
                active_rails = {}

        # Optional receipt policy applies ONLY to the verified repository, and ONLY to
        # confirmed missing HEAD receipts; inaccessible, failed, malformed, or mismatched
        # receipts are still rejected.
        has_receipt_file = False
        for path in candidates:
            try:
                os.lstat(path)
                has_receipt_file = True
                break
            except FileNotFoundError:
                continue
            except OSError:
                has_receipt_file = True
                break

        require_create_receipt = _resolve_require_create_receipt(active_cfg, str(repo_root))
        try:
            explicit_flag_repo_raw = _gh_pr_repo(rem[1:])
        except ValueError as exc:
            return f"Blocked (fail-closed): unable to parse PR `--repo` ({exc})."
        explicit_repo_raw = explicit_flag_repo_raw or inline_gh_repo or segment_gh_repo
        if explicit_repo_raw:
            target_repo = _normalize_gh_repo(explicit_repo_raw)
            checkout_repo = _resolve_checkout_gh_repo(resolved_cwd, active_cfg)
            mismatched_target = not checkout_repo or target_repo != checkout_repo
            explicit_opt_out = _explicit_require_create_receipt(active_cfg) is False
            if not target_repo or (
                mismatched_target and (not explicit_flag_repo_raw or explicit_opt_out)
            ):
                require_create_receipt = True

        if (require_create_receipt or has_receipt_file) and not _has_valid_pre_pr_receipt(candidates, head_sha):
            return (
                f"Blocked: missing valid Pre-PR verification receipt for HEAD {head_sha[:8]} "
                f"(.ops/pre_pr_receipts/{head_sha}.json). Run "
                "`python -B -m fractalpus.ci_local --pre-pr-parity --write-pre-pr-receipt` "
                "(or `pre-pr-verify`) first, or pass `--bypass-pre-pr-receipt` / "
                "`FRACTALPUS_SKIP_PRE_PR_GATE=1` for emergency hotfixes."
            )

        pre_pr_cfg = active_cfg.get("pre_pr")
        if not isinstance(pre_pr_cfg, dict):
            pre_pr_cfg = {}
        require_astra = pre_pr_cfg.get(
            "require_shift_left_astra",
            active_rails.get("require_shift_left_astra", False),
        )
        min_code_loc = pre_pr_cfg.get("shift_left_astra_min_code_loc", 30)
        if type(min_code_loc) is not int or min_code_loc < 0:
            min_code_loc = 30

        try:
            target = _gh_pr_base(rem[1:])
            changed_files, code_loc, base = _resolve_pre_pr_diff_stats(resolved_cwd, target, head_sha)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            _log_degraded("pre_pr_diff", exc)
            return f"Blocked: unable to verify pre-PR diff for HEAD {head_sha[:8]} ({type(exc).__name__})."
        if changed_files:
            violation = _evaluate_compiled_scar_rules_stdlib(repo_root, changed_files, head_ref=head_sha)
            if violation:
                return violation
        if require_astra and code_loc > min_code_loc:
            receipt_dirs = [path.parent for path in candidates]
            strict_astra = bool(pre_pr_cfg.get("require_shift_left_astra_strict", False))
            if (
                strict_astra
                or _is_codex_cli_installed(active_cfg)
                or _has_recorded_head_astra_p0(receipt_dirs, head_sha)
            ):
                valid, detail = _has_rev60_one_pass_astra_receipt(
                    resolved_cwd,
                    receipt_dirs,
                    head_sha,
                    base,
                    explicit=target is not None,
                    pr_files=changed_files,
                )
                if not valid:
                    return (
                        f"Blocked: shift-left Astra receipt for HEAD {head_sha[:8]} is invalid ({detail}). "
                        f"Expected .ops/pre_pr_receipts/{head_sha}.astra.json (or a Rev 60 Pass-1 ancestor "
                        f"receipt with p0_count == 0 on {base.ref}..HEAD). Run "
                        f"`python -B -m fractalpus.astra_pool.cli audit-pr --cwd . --base {base.ref} --effort high`."
                    )

    return None


def _has_destructive_or_wrapper_hint(seg: str, tokens: list[str]) -> bool:
    """Return True if a malformed segment has a destructive/wrapper command head,
    raw input injection, or explicit `.env` file reference.
    """
    if _RAW_INPUT_INJECTION_RE.search(seg):
        return True
    if _ENV_FILE_REF_RE.search(seg):
        return True

    rem = _skip_leading_env_assignments(tokens)
    candidate_heads: list[str] = []
    if rem:
        candidate_heads.append(rem[0])
        if rem[0] == "&" and len(rem) > 1:
            candidate_heads.append(rem[1])
    for idx, tok in enumerate(rem[:-1]):
        if tok == "&":
            candidate_heads.append(rem[idx + 1])

    stripped = seg.lstrip()
    if stripped:
        if stripped.startswith("&"):
            stripped = stripped[1:].lstrip()
        first_raw = stripped.split(None, 1)[0]
        if first_raw:
            candidate_heads.append(first_raw)

    for raw_head in candidate_heads:
        cleaned = _strip_outer_quotes(raw_head).strip("'\"")
        head = _cmd_basename(cleaned)
        if head in _DESTRUCTIVE_OR_WRAPPER_CMDS:
            return True
        if "(" in head and head.split("(", 1)[0] in _DESTRUCTIVE_OR_WRAPPER_CMDS:
            return True

    return False


def _strip_readonly_search_pattern_args(text: str) -> str:
    """Strip only the search pattern arg token(s) from read-only search commands.

    File paths and malformed/unrecognized segments are kept untouched (fail-closed).
    """
    segments = _shell_split.split_shell_segments(text)
    if not segments:
        return text
    rebuilt: list[str] = []
    for seg in segments:
        tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not ok or not tokens:
            rebuilt.append(seg)
            continue
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            rebuilt.append(seg)
            continue
        cmd_idx = len(tokens) - len(rem)
        head = _cmd_basename(tokens[cmd_idx])
        is_git_grep = False
        arg_start = cmd_idx + 1

        if head == "git":
            i = cmd_idx + 1
            n = len(tokens)
            while i < n:
                tok_clean = _strip_outer_quotes(tokens[i])
                if tok_clean in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < n:
                    i += 2
                    continue
                if tok_clean.startswith("-"):
                    i += 1
                    continue
                if tok_clean.lower() == "grep":
                    is_git_grep = True
                    arg_start = i + 1
                break
            if not is_git_grep:
                rebuilt.append(seg)
                continue
        elif head not in _READONLY_SEARCH_CMDS:
            rebuilt.append(seg)
            continue

        out = list(tokens)
        n = len(out)
        has_explicit_pattern = False
        stripped_positional = False
        i = arg_start

        if is_git_grep or head in ("rg", "grep"):
            after_double_dash = False
            while i < n:
                tok_clean = _strip_outer_quotes(out[i])
                if after_double_dash:
                    if not has_explicit_pattern and not stripped_positional:
                        out[i] = ""
                        stripped_positional = True
                    break
                if tok_clean == "--":
                    after_double_dash = True
                    i += 1
                    continue
                if tok_clean in ("-e", "--regexp"):
                    has_explicit_pattern = True
                    if i + 1 < n:
                        out[i + 1] = ""
                        i += 2
                    else:
                        i += 1
                    continue
                if tok_clean.startswith("--regexp="):
                    has_explicit_pattern = True
                    out[i] = ""
                    i += 1
                    continue
                if tok_clean in ("-f", "--file"):
                    has_explicit_pattern = True
                    i += 2
                    continue
                if tok_clean.startswith("--file="):
                    has_explicit_pattern = True
                    i += 1
                    continue
                if tok_clean in _GREP_RG_VALUE_FLAGS:
                    i += 2
                    continue
                if tok_clean.startswith("-"):
                    i += 1
                    continue
                if not has_explicit_pattern and not stripped_positional:
                    out[i] = ""
                    stripped_positional = True
                i += 1
        elif head == "select-string":
            while i < n:
                tok_clean = _strip_outer_quotes(out[i])
                tok_lower = tok_clean.lower()
                if tok_lower == "-pattern":
                    has_explicit_pattern = True
                    if i + 1 < n:
                        out[i + 1] = ""
                        i += 2
                    else:
                        i += 1
                    continue
                if tok_lower.startswith("-pattern:"):
                    has_explicit_pattern = True
                    out[i] = ""
                    i += 1
                    continue
                if tok_lower in _SELECT_STRING_VALUE_FLAGS:
                    i += 2
                    continue
                if tok_clean.startswith("-"):
                    i += 1
                    continue
                if not has_explicit_pattern and not stripped_positional:
                    out[i] = ""
                    stripped_positional = True
                i += 1
        elif head == "findstr":
            while i < n:
                tok_clean = _strip_outer_quotes(out[i])
                tok_lower = tok_clean.lower()
                if tok_lower.startswith("/c:"):
                    has_explicit_pattern = True
                    out[i] = ""
                    i += 1
                    continue
                if tok_lower.startswith("/g:"):
                    has_explicit_pattern = True
                    i += 1
                    continue
                if tok_clean.startswith("/"):
                    i += 1
                    continue
                if not has_explicit_pattern and not stripped_positional:
                    out[i] = ""
                    stripped_positional = True
                i += 1

        rebuilt.append(" ".join(t for t in out if t))
    return "; ".join(rebuilt)


_SAFE_PROSE_CMDS = frozenset({"gh", "git", "fractalpus"})
_SAFE_PROSE_FLAGS = frozenset({"--notes", "--comment", "--body", "--title", "--summary", "-m"})
_SAFE_PROSE_EQ_FLAGS = frozenset({"--notes", "--comment", "--body", "--title", "--summary"})


def _is_safe_quoted_prose_literal(token: str) -> bool:
    """Return True only for a standalone quoted literal with no substitution/file-ref."""
    if len(token) < 2:
        return False
    quote = token[0]
    if quote not in ("'", '"') or token[-1] != quote:
        return False
    inner = token[1:-1]
    if "$(" in inner or "`" in inner or "@(" in inner:
        return False
    if inner.lstrip().startswith("@"):
        return False
    return True


def _strip_safe_prose_flag_values(text: str) -> str:
    """Strip standalone quoted literal prose values from safe metadata CLI flags.

    Fail-closed: operates per tokenized shell segment, only on allowlisted
    metadata CLIs (gh/git/fractalpus), leaving unparseable segments, unquoted
    values, and values containing substitutions intact for scanning.
    """
    segments = _shell_split.split_shell_segments(text)
    if not segments:
        return text
    rebuilt: list[str] = []
    for seg in segments:
        tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not ok or not tokens:
            rebuilt.append(seg)
            continue
        rem = _skip_leading_env_assignments(tokens)
        if not rem:
            rebuilt.append(seg)
            continue
        cmd_idx = len(tokens) - len(rem)
        head = _cmd_basename(tokens[cmd_idx])
        if head not in _SAFE_PROSE_CMDS:
            rebuilt.append(seg)
            continue
        out = list(tokens)
        i = cmd_idx + 1
        n = len(out)
        while i < n:
            tok = out[i]
            tok_clean = _strip_outer_quotes(tok)
            if tok_clean == "--":
                break
            if tok_clean in _SAFE_PROSE_FLAGS and i + 1 < n:
                if _is_safe_quoted_prose_literal(out[i + 1]):
                    out[i + 1] = ""
                i += 2
                continue
            if "=" in tok:
                flag_part, val_part = tok.split("=", 1)
                if _strip_outer_quotes(flag_part) in _SAFE_PROSE_EQ_FLAGS and _is_safe_quoted_prose_literal(val_part):
                    out[i] = f"{flag_part}="
            i += 1
        rebuilt.append(" ".join(t for t in out if t))
    return "; ".join(rebuilt)


def _evaluate_single_command(
    text: str,
    cwd: str | None,
    cfg: dict[str, Any],
    rails: dict[str, Any],
    forbidden_patterns: list[re.Pattern[str]],
) -> dict[str, str] | None:
    pattern_text = _strip_safe_prose_flag_values(_strip_readonly_search_pattern_args(text))
    for pat in forbidden_patterns:
        if pat.search(pattern_text):
            return {
                "decision": "deny",
                "reason": f"Blocked by Fractalpus safety hook: command matches project forbidden_path_pattern `{pat.pattern}`.",
            }

    enc_err = _check_undecodable_ps_encoded(text)
    if enc_err:
        return {"decision": "deny", "reason": enc_err}

    cul_err = _check_cul_safety(text, cwd, cfg=cfg)
    if cul_err:
        return {"decision": "deny", "reason": cul_err}

    segments = _shell_split.split_shell_segments(text)
    canon_segments = [_canonicalize_segment_for_regex(seg) for seg in segments]
    canon_targets = [text, *canon_segments]

    if rails.get("block_force_push", True) and any(_FORCE_PUSH_RE.search(t) for t in canon_targets):
        return {"decision": "deny", "reason": "Blocked: never force-push or rewrite shared git history."}
    if rails.get("block_no_verify", True) and any(
        _NO_VERIFY_RE.search(t) or _HOOKS_PATH_BYPASS_RE.search(t) for t in canon_targets
    ):
        return {"decision": "deny", "reason": "Blocked: never pass `--no-verify` or override `core.hooksPath`."}
    if rails.get("block_direct_main_push", True) and any(_DIRECT_MAIN_PUSH_RE.search(t) for t in canon_targets):
        return {"decision": "deny", "reason": "Blocked: direct push to `origin main/master` bypasses PR review. Push a feature branch."}
    if rails.get("block_rm_rf_worktree", True):
        wt_err = _check_worktree_recursive_delete(text)
        if wt_err:
            return {"decision": "deny", "reason": wt_err}
    if rails.get("block_rm_rf_root", True):
        root_err = _check_root_or_home_recursive_delete(text)
        if root_err:
            return {"decision": "deny", "reason": root_err}
    if rails.get("block_kill_by_name", True):
        for seg, canon in zip(segments, canon_segments):
            tokens, ok = _shell_split.tokenize_shell_segment(seg)
            if not tokens:
                continue
            if ok and _is_readonly_inspection_segment(tokens):
                continue
            if _KILL_BY_NAME_RE.search(seg) or _KILL_BY_NAME_RE.search(canon):
                return {"decision": "deny", "reason": "Blocked: never kill processes by process name. Stop strictly by exact numeric PID."}
    if rails.get("block_unsafe_robocopy_mirror", True):
        rcopy_err = _check_robocopy_junction_safety(text)
        if rcopy_err:
            return {"decision": "deny", "reason": rcopy_err}

    # Fail closed on unmatched quotes in destructive/wrapper segments.
    for seg in segments:
        seg_tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not ok and _has_destructive_or_wrapper_hint(seg, seg_tokens):
            if rails.get("block_rm_rf_worktree", True) and _RM_RF_WORKTREE_RE.search(seg):
                return {"decision": "deny", "reason": "Blocked: never recursively delete a git worktree; use `git worktree remove`."}
            if rails.get("block_rm_rf_root", True) and _RM_RF_ROOT_HOME_RE.search(seg):
                return {"decision": "deny", "reason": "Blocked: never recursively delete filesystem root (`/`) or home directory (`~` / `$HOME`)."}
            return {
                "decision": "deny",
                "reason": "Blocked: malformed quoting in destructive/wrapper command (fail-closed).",
            }

    push_match = None
    for t in canon_targets:
        push_match = _GIT_PUSH_RE.search(t)
        if push_match:
            break
    if push_match:
        repo_dir = push_match.group(1) or cwd or os.getcwd()
        err = _check_merged_branch_push(repo_dir, push_match.group(2) or "")
        if err:
            return {"decision": "deny", "reason": f"Blocked: {err}"}

    commit_match = None
    for t in canon_targets:
        commit_match = _GIT_COMMIT_RE.search(t)
        if commit_match:
            break
    if commit_match:
        repo_dir = commit_match.group(1) or cwd or os.getcwd()
        max_mb = rails.get("max_staged_blob_mb", 50)
        max_bytes = int(float(max_mb) * 1024 * 1024) if isinstance(max_mb, (int, float)) else _MAX_BLOB_BYTES
        err = _check_staged_commit_hygiene(repo_dir, max_blob_bytes=max_bytes)
        if err:
            return {"decision": "deny", "reason": f"Blocked: {err}"}

    pr_err = _check_pre_pr_receipt_guard(text, cwd, rails, cfg)
    if pr_err:
        return {"decision": "deny", "reason": pr_err}

    return None


def evaluate_command(cmd: str, cwd: str | None = None) -> dict[str, str]:
    raw_text = (cmd or "").strip()
    if not raw_text or _SELF_TEST_RE.match(raw_text):
        return {"decision": "allow"}

    try:
        loaded_cfg = config_loader.load_config(cwd)
        cfg = loaded_cfg if isinstance(loaded_cfg, dict) else {}
    except Exception as exc:
        _log_degraded("load_config", exc)
        cfg = {}
    sr = cfg.get("safety_rails")
    rails = sr if isinstance(sr, dict) else {}
    forbidden_patterns = _load_project_forbidden_patterns(cwd)

    # Check pattern-stripped text against forbidden path patterns before normalization.
    pattern_text = _strip_safe_prose_flag_values(_strip_readonly_search_pattern_args(raw_text))
    for pat in forbidden_patterns:
        if pat.search(pattern_text):
            return {
                "decision": "deny",
                "reason": f"Blocked by Fractalpus safety hook: command matches project forbidden_path_pattern `{pat.pattern}`.",
            }

    # Expand outer normalized command plus all nested wrapper commands (bounded depth).
    for candidate in _expand_commands(raw_text, max_depth=_MAX_EXPAND_DEPTH):
        res = _evaluate_single_command(candidate, cwd, cfg, rails, forbidden_patterns)
        if res is not None:
            return res

    return {"decision": "allow"}


def _extract_file_paths(tool_input: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key, value in tool_input.items():
        if key in _FILE_PATH_KEYS and isinstance(value, str) and value.strip():
            paths.append(value.strip())
        elif key in _APPLY_PATCH_PATH_KEYS and isinstance(value, str) and value.strip():
            for match in _APPLY_PATCH_HEADER_RE.finditer(value):
                patch_path = match.group(1).strip()
                if patch_path:
                    paths.append(patch_path)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    for sub_key, sub_val in item.items():
                        if sub_key in _FILE_PATH_KEYS and isinstance(sub_val, str) and sub_val.strip():
                            paths.append(sub_val.strip())
                        elif sub_key in _APPLY_PATCH_PATH_KEYS and isinstance(sub_val, str) and sub_val.strip():
                            for match in _APPLY_PATCH_HEADER_RE.finditer(sub_val):
                                patch_path = match.group(1).strip()
                                if patch_path:
                                    paths.append(patch_path)
    return paths


def _extract_shell_command(tool_input: dict[str, Any]) -> str:
    for key in ("CommandLine", "command", "cmd", "script"):
        val = tool_input.get(key)
        if isinstance(val, str):
            return val
    return ""


def _evaluate_hook_event(event: Any) -> dict[str, str]:
    cwd = event.cwd or None
    tool_name = (event.tool_name or "").lower()
    tool_input = event.tool_input if isinstance(event.tool_input, dict) else {}

    if tool_name in _FILE_TOOL_NAMES:
        forbidden_patterns = _load_project_forbidden_patterns(cwd)
        for path in _extract_file_paths(tool_input):
            for pat in forbidden_patterns:
                if pat.search(path):
                    return {
                        "decision": "deny",
                        "reason": f"Blocked by Fractalpus safety hook: file path matches project forbidden_path_pattern `{pat.pattern}`.",
                    }
        return {"decision": "allow"}

    if tool_name in _SHELL_TOOL_NAMES or tool_name == "":
        cmd = _extract_shell_command(tool_input)
        return evaluate_command(cmd, cwd=cwd)

    # Any other non-shell tool is allowed (even if its input carries a CommandLine key).
    return {"decision": "allow"}


def extract_command_and_harness(payload: dict[str, Any]) -> tuple[str, str, str | None]:
    event = _hook_envelope.parse_hook_event(payload, default_event=_hook_envelope.EventType.PRE_TOOL_USE)
    tool_input = event.tool_input if isinstance(event.tool_input, dict) else {}
    cmd = _extract_shell_command(tool_input)
    harness_val = event.harness.value if hasattr(event.harness, "value") else str(event.harness)
    return cmd, harness_val, (event.cwd or None)


def format_response(res: dict[str, str], harness: str) -> dict[str, Any]:
    h = _hook_envelope.Harness.ANTIGRAVITY if harness == "antigravity" else _hook_envelope.Harness.CODEX
    return _hook_envelope.format_hook_response(
        decision=res.get("decision", "allow"),
        reason=res.get("reason", ""),
        harness=h,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )


def _run_self_test() -> int:
    cases: list[tuple[str, str, str | None]] = [
        ("git push --force origin feat/x", "deny", None),
        ("git push --no-verify origin feat/x", "deny", None),
        ("git commit -n -m 'skip hooks'", "deny", None),
        ("git push -n origin feat/x", "allow", None),
        ("git push origin main-docs", "allow", None),
        ("git -c core.hooksPath=/dev/null push origin feat/x", "deny", None),
        ("git push origin main", "deny", None),
        ("rm -rf /tmp/my_worktree", "deny", None),
        # Destructive root/home wipes (DEFECT-6)
        ("rm -rf /", "deny", None),
        ("rm -rf /*", "deny", None),
        ("rm -rf ///", "deny", None),
        ("rm -rf ~", "deny", None),
        ("rm -rf ~/*", "deny", None),
        ("rm -fr /", "deny", None),
        ("rm -r -f /", "deny", None),
        ("rm --recursive --force /", "deny", None),
        ("rm -rf $HOME", "deny", None),
        ("rm -rf $HOME/*", "deny", None),
        ('rm -rf "/"', "deny", None),
        ('rm -rf "~/"', "deny", None),
        ("rm -rf /; echo hi", "deny", None),
        # Safe recursive deletes must stay allowed
        ("rm -rf ./build", "allow", None),
        ("rm -rf /tmp/foo", "allow", None),
        ("rm -rf dist/", "allow", None),
        ("rm -rf /path/to/subdir", "allow", None),
        ("Stop-Process -Name python -Force", "deny", None),
        ("pkill -9 uvicorn", "deny", None),
        ("Stop-Process -Id 12345 -Force", "allow", None),
        ("git status --short", "allow", None),
        ("python -B hooks/guard_universal_safety.py --self-test", "allow", None),
        # PowerShell backtick obfuscation & call operator bypasses
        ("Remove-It`em -Path C:\\repo\\_wt -Recurse -Force", "deny", None),
        ("R`emove-Item C:\\repo\\_wt -Recurse", "deny", None),
        ("ri C:\\repo\\_wt -r -fo", "deny", None),
        ("rd /s /q C:\\repo\\_wt", "deny", None),
        ("del /s /q C:\\repo\\_wt", "deny", None),
        ("erase /s /q C:\\repo\\_wt", "deny", None),
        ("rmdir /s /q C:\\repo\\_wt", "deny", None),
        ("Stop-Pro`cess -Name python -Force", "deny", None),
        ("g`it push --force origin feat/x", "deny", None),
        ('& "git" push --force origin feat/x', "deny", None),
        ("& 'rm' -rf /tmp/my_worktree", "deny", None),
        # Wrapper extraction bypasses
        ('powershell -Command "git push --force origin feat/x"', "deny", None),
        ('pwsh -c "Remove-Item -Path C:\\repo\\_wt -Recurse"', "deny", None),
        ('cmd /c "rd /s /q C:\\repo\\_wt"', "deny", None),
        ('bash -c "rm -rf /tmp/my_worktree"', "deny", None),
        ('iex "git push origin main"', "deny", None),
        # Undecodable PowerShell -EncodedCommand / -enc / -e (fail-closed)
        ("powershell -EncodedCommand NOT_VALID_BASE64!!!", "deny", None),
        ("pwsh -enc ???", "deny", None),
        ("powershell -e", "deny", None),
        # Malformed quoting on destructive command (fail-closed)
        ('git push --force "origin feat/x', "deny", None),
        # Safe delete & inspection commands must stay allowed
        ("Remove-Item C:\\tmp\\safe.txt", "allow", None),
        ("git worktree remove /tmp/my_worktree", "allow", None),
        ('echo "rd /s /q _wt"', "allow", None),
        ("rg Remove-Item", "allow", None),
        ("echo hello", "allow", None),
        ('Write-Output "safe"', "allow", None),
        # Rule A: Raw unleased OS input injection
        ('python -c "import ctypes; ctypes.windll.user32.SendInput(1, 0, 0)"', "deny", None),
        ('powershell -Command "Add-Type -MemberDefinition \'[DllImport(\\"user32.dll\\")] public static extern uint SendInput();\'\"', "deny", None),
        ('python -c "import ctypes; ctypes.windll.user32.mouse_event(0,0,0,0,0)"', "deny", None),
        ('python -c "import ctypes; ctypes.windll.user32.keybd_event(0,0,0,0)"', "deny", None),
        # Safe inspection/build/test/VCS commands must NOT false-positive
        ("pytest -k SendInput", "allow", None),
        ("python -B -m pytest -k SendInput", "allow", None),
        ("cargo test", "allow", None),
        ("cargo build", "allow", None),
        ("rg SendInput", "allow", None),
        ("git grep SendInput", "allow", None),
        ("grep SendInput", "allow", None),
        ("Select-String SendInput", "allow", None),
        # NTFS junction safety: robocopy /MIR or /PURGE requires /XJ or /XJD
        (r"robocopy C:\src C:\dst /MIR", "deny", None),
        (r"robocopy.exe C:\src C:\dst /mir /r:1 /w:1", "deny", None),
        (r"robocopy C:\src C:\dst /PURGE", "deny", None),
        (r'cmd /c "robocopy C:\src C:\dst /MIR"', "deny", None),
        (r"robocopy C:\src C:\dst /MIR /XJ", "allow", None),
        (r"robocopy C:\src C:\dst /MIR /XJD", "allow", None),
        (r"robocopy C:\src C:\dst /PURGE /xj", "allow", None),
        (r"robocopy C:\src C:\dst /E", "allow", None),
        (r'echo "robocopy C:\src C:\dst /MIR"', "allow", None),
        # Windows PowerShell trailing-backslash paths & here-strings (sk_07)
        (r'Get-ChildItem "D:\Fractalpus\"', "allow", None),
        (r'if (Test-Path "D:\Fractalpus\") { Get-ChildItem }', "allow", None),
        (r'Copy-Item "C:\temp\" "\\server\share\"', "allow", None),
        ("@'\nimport sys\nprint('hi')\n'@ | python -B -", "allow", None),
        ('@"\nhello; world | pipe\n"@ | python -B -', "allow", None),
        ("@'\ngit push --force origin main\n'@ | iex", "deny", None),
        (r'Select-String "git" "D:\Fractalpus\README.md"', "allow", None),
        (r'rm -rf "D:\Fractalpus', "deny", None),
        ('rm -rf /tmp/my_worktree"', "deny", None),
        ('powershell -Command "git push --force', "deny", None),
    ]

    with tempfile.TemporaryDirectory() as tmp_inactive:
        inactive_cases: list[tuple[str, str, str | None]] = [
            ("ghost-hands-cli operator --json", "deny", tmp_inactive),
            ("cul_cli operator --json", "deny", tmp_inactive),
            (r"C:\tools\cul_cli.exe operator --json", "deny", tmp_inactive),
            ("ghost-hands-cli.exe operator --owned-window-demo --json", "allow", tmp_inactive),
            ("cul_cli.exe operator --owned-window-demo --json", "allow", tmp_inactive),
            ("fractalpus hands operator --json", "allow", tmp_inactive),
            ("fractalpus ghost-hands operator --json", "allow", tmp_inactive),
            ("fractalpus cul operator --json", "allow", tmp_inactive),
            ("python -B scripts/fractalpus_cli.py hands operator --json", "allow", tmp_inactive),
            ("python -B scripts/fractalpus_cli.py cul operator --json", "allow", tmp_inactive),
        ]
        for cmd, exp, cwd in cases + inactive_cases:
            got = evaluate_command(cmd, cwd=cwd).get("decision")
            assert got == exp, f"FAIL: {cmd!r} -> {got} (expected {exp})"

    total = len(cases) + len(inactive_cases)

    # Rule C: Kill-switch fail-closed gate (default .ops/ghost_hands_kill_switch)
    with tempfile.TemporaryDirectory() as tmp_active:
        ks_file = Path(tmp_active) / ".ops" / "ghost_hands_kill_switch"
        ks_file.parent.mkdir(parents=True, exist_ok=True)
        ks_file.write_text("engaged\n", encoding="utf-8")
        active_cases = [
            ("fractalpus hands operator --json", "deny"),
            ("fractalpus cul operator --json", "deny"),
            ("python -B scripts/fractalpus_cli.py hands operator --json", "deny"),
            ("python -B scripts/fractalpus_cli.py cul operator --json", "deny"),
            ("ghost-hands-cli operator --owned-window-demo --json", "deny"),
            ("cul_cli operator --owned-window-demo --json", "deny"),
            ("fractalpus hands capture --hwnd owned-demo --json", "deny"),
            ("fractalpus cul capture --hwnd owned-demo --json", "deny"),
            ("python -B scripts/fractalpus_cli.py cul capture --hwnd owned-demo --json", "deny"),
            ("cul_cli capture --hwnd owned-demo --json", "deny"),
            ("fractalpus hands status --json", "allow"),
            ("fractalpus cul status --json", "allow"),
            ("fractalpus hands kill-switch status --json", "allow"),
            ("fractalpus cul kill-switch status --json", "allow"),
            ("fractalpus cul kill-switch clear --json", "allow"),
            ("fractalpus cul kill-switch engage --json", "allow"),
            ("fractalpus cul auth --json", "allow"),
            ("fractalpus cul replay --json", "allow"),
            ("ghost-hands-cli status --json", "allow"),
            ("cul_cli status --json", "allow"),
            ("cul_cli kill-switch status --json", "allow"),
        ]
        for cmd, exp in active_cases:
            got = evaluate_command(cmd, cwd=tmp_active).get("decision")
            assert got == exp, f"FAIL (kill-switch active): {cmd!r} -> {got} (expected {exp})"
        total += len(active_cases)

    # Rule C: Kill-switch fail-closed gate (legacy .ops/cul_kill_switch fallback)
    with tempfile.TemporaryDirectory() as tmp_legacy:
        legacy_ks_file = Path(tmp_legacy) / ".ops" / "cul_kill_switch"
        legacy_ks_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_ks_file.write_text("engaged\n", encoding="utf-8")
        legacy_cases = [
            ("fractalpus hands operator --json", "deny"),
            ("ghost-hands-cli operator --owned-window-demo --json", "deny"),
            ("fractalpus hands capture --hwnd owned-demo --json", "deny"),
            ("fractalpus hands status --json", "allow"),
        ]
        for cmd, exp in legacy_cases:
            got = evaluate_command(cmd, cwd=tmp_legacy).get("decision")
            assert got == exp, f"FAIL (legacy kill-switch active): {cmd!r} -> {got} (expected {exp})"
        total += len(legacy_cases)

    # Rule C: Kill-switch fail-closed gate (explicit --kill-switch-path)
    with tempfile.TemporaryDirectory() as tmp_custom:
        custom_ks = Path(tmp_custom) / "custom_sentinel.flag"
        custom_ks.write_text("engaged\n", encoding="utf-8")
        missing_ks = Path(tmp_custom) / "does_not_exist.flag"
        custom_cases = [
            (f'fractalpus cul operator --kill-switch-path "{custom_ks}"', "deny"),
            (f'cul_cli operator --owned-window-demo --kill-switch-path "{custom_ks}"', "deny"),
            (f'fractalpus cul operator --kill-switch-path="{custom_ks}"', "deny"),
            (f'fractalpus cul operator --kill-switch-path "{missing_ks}"', "allow"),
            (f'cul_cli operator --owned-window-demo --kill-switch-path "{missing_ks}"', "allow"),
        ]
        for cmd, exp in custom_cases:
            got = evaluate_command(cmd, cwd=tmp_custom).get("decision")
            assert got == exp, f"FAIL (custom kill-switch): {cmd!r} -> {got} (expected {exp})"
        total += len(custom_cases)

    # A2-G3: Non-shell tool with CommandLine key must be allowed; args: null must not crash.
    non_shell_event = _hook_envelope.parse_hook_event(
        {"toolCall": {"name": "search_notes", "args": {"CommandLine": "git push --force origin main"}}},
        default_event=_hook_envelope.EventType.PRE_TOOL_USE,
    )
    assert _evaluate_hook_event(non_shell_event).get("decision") == "allow", "FAIL: A2-G3 non-shell tool denied"
    null_args_event = _hook_envelope.parse_hook_event(
        {"toolCall": {"name": "run_command", "args": None}},
        default_event=_hook_envelope.EventType.PRE_TOOL_USE,
    )
    assert _evaluate_hook_event(null_args_event).get("decision") == "allow", "FAIL: args: null crashed"
    total += 2

    # File-tool forbidden_path_patterns check (.env + immutable Bucket-A floor under sparse/empty configs).
    with tempfile.TemporaryDirectory() as tmp_env:
        ops_cfg = Path(tmp_env) / ".ops" / "fractalpus.json"
        ops_cfg.parent.mkdir(parents=True, exist_ok=True)
        for cfg_payload in (
            {"safety_rails": {"forbidden_path_patterns": []}},
            {"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}},
        ):
            ops_cfg.write_text(json.dumps(cfg_payload) + "\n", encoding="utf-8")
            for rel_target in (".env", ".ssh/id_rsa", ".ssh/id_ed25519", "server.pem"):
                ev = _hook_envelope.parse_hook_event(
                    {"cwd": tmp_env, "toolCall": {"name": "read_file", "args": {"Path": str(Path(tmp_env) / rel_target)}}},
                    default_event=_hook_envelope.EventType.PRE_TOOL_USE,
                )
                assert _evaluate_hook_event(ev).get("decision") == "deny", (
                    f"FAIL: {rel_target} file tool not denied under sparse config {cfg_payload}"
                )
                total += 1

    # Pre-PR receipt guard (Contract A / Contract C)
    prev_skip_env = os.environ.pop(_PRE_PR_BYPASS_ENV, None)
    prev_cfg_env = os.environ.pop("FRACTALPUS_CONFIG", None)
    prev_inherit_env = os.environ.pop("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", None)
    prev_user_cfg_env = os.environ.get("FRACTALPUS_USER_CONFIG")
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_git:
            os.environ["FRACTALPUS_USER_CONFIG"] = str(Path(tmp_git) / "no-such-user-config.json")
            repo = Path(tmp_git)

            def fixture_git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", tmp_git, *args], capture_output=True, text=True,
                    check=True, timeout=15, creationflags=_WIN32_NO_WINDOW,
                ).stdout.strip()

            fixture_git("init", "-b", "feature")
            fixture_git("config", "user.name", "Test")
            fixture_git("config", "user.email", "test@example.invalid")
            head_sha = fixture_git("commit-tree", fixture_git("write-tree"), "-m", "init")
            fixture_git("update-ref", "HEAD", head_sha)
            receipts_dir = repo / ".ops" / "pre_pr_receipts"
            receipts_dir.mkdir(parents=True, exist_ok=True)
            (repo / ".ops" / "fractalpus.json").write_text(
                json.dumps(
                    {
                        "pr_verify_gate": {"require_create_receipt": True},
                        "pre_pr": {
                            "require_shift_left_astra": True,
                            "require_shift_left_astra_strict": True,
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            head_receipt = receipts_dir / f"{head_sha}.json"
            repo_cwd = str(repo)

            # 1. No receipt -> deny (reason includes head_sha[:8] and pre-pr-verify)
            res1 = evaluate_command('gh pr create --title "test"', cwd=repo_cwd)
            assert res1.get("decision") == "deny", f"FAIL (pre-pr #1): {res1}"
            reason1 = res1.get("reason", "")
            assert head_sha[:8] in reason1 and "pre-pr-verify" in reason1, (
                f"FAIL (pre-pr #1 reason): {reason1!r}"
            )

            # 2. Wrong-SHA receipt file -> deny
            wrong_sha = "0" * 40 if head_sha != "0" * 40 else "1" * 40
            wrong_receipt = receipts_dir / f"{wrong_sha}.json"
            wrong_receipt.write_text(
                json.dumps(
                    {
                        "head_sha": wrong_sha,
                        "timestamp_utc": "2026-12-25T07:00:00Z",
                        "all_passed": True,
                    }
                ),
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "deny", (
                "FAIL (pre-pr #2): wrong-SHA receipt allowed"
            )
            wrong_receipt.unlink()

            # 3. Matching file, all_passed: false -> deny
            head_receipt.write_text(
                json.dumps(
                    {
                        "head_sha": head_sha,
                        "timestamp_utc": "2026-12-25T07:00:00Z",
                        "all_passed": False,
                    }
                ),
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "deny", (
                "FAIL (pre-pr #3): all_passed=false allowed"
            )

            # 4. Matching file, mismatched head_sha inside JSON -> deny
            head_receipt.write_text(
                json.dumps(
                    {
                        "head_sha": wrong_sha,
                        "timestamp_utc": "2026-12-25T07:00:00Z",
                        "all_passed": True,
                    }
                ),
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "deny", (
                "FAIL (pre-pr #4): mismatched head_sha JSON allowed"
            )

            # 5. Matching file, missing/empty timestamp_utc -> deny
            head_receipt.write_text(
                json.dumps(
                    {
                        "head_sha": head_sha,
                        "timestamp_utc": "   ",
                        "all_passed": True,
                    }
                ),
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "deny", (
                "FAIL (pre-pr #5): empty timestamp_utc allowed"
            )

            # 6. Matching file, corrupt JSON -> deny
            head_receipt.write_text("{corrupt json", encoding="utf-8")
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "deny", (
                "FAIL (pre-pr #6): corrupt JSON allowed"
            )

            head_receipt.unlink()

            # 7. --bypass-pre-pr-receipt without receipt -> allow
            assert (
                evaluate_command('gh pr create --title "test" --bypass-pre-pr-receipt', cwd=repo_cwd).get("decision")
                == "allow"
            ), "FAIL (pre-pr #7): CLI bypass denied"

            # 8. Inline env bypass without receipt -> allow
            assert (
                evaluate_command('FRACTALPUS_SKIP_PRE_PR_GATE=1 gh pr create --title "test"', cwd=repo_cwd).get(
                    "decision"
                )
                == "allow"
            ), "FAIL (pre-pr #8): env bypass denied"

            # 9. Echo containing gh pr create without receipt -> allow
            assert evaluate_command('echo "gh pr create --title test"', cwd=repo_cwd).get("decision") == "allow", (
                "FAIL (pre-pr #9): echo denied"
            )

            # 10. Non-create gh subcommand without receipt -> allow
            assert evaluate_command("gh pr view 123", cwd=repo_cwd).get("decision") == "allow", (
                "FAIL (pre-pr #10): gh pr view denied"
            )

            # 11. Wrapped PowerShell gh pr create without receipt -> deny
            assert (
                evaluate_command('powershell -Command "gh pr create --title test"', cwd=repo_cwd).get("decision")
                == "deny"
            ), "FAIL (pre-pr #11): wrapped powershell gh pr create allowed"

            # 12. Valid receipt -> allow
            head_receipt.write_text(
                json.dumps(
                    {
                        "head_sha": head_sha,
                        "timestamp_utc": "2026-12-25T07:00:00Z",
                        "all_passed": True,
                        "executed_checks": 1,
                    }
                ),
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "allow", (
                "FAIL (pre-pr #12): valid receipt denied"
            )
            head_receipt.unlink()

            # Compare against the empty main branch, keeping the local CI receipt current.
            fixture_git("branch", "main", head_sha)

            def fixture_change(name: str, content: str) -> str:
                (repo / name).write_text(content, encoding="utf-8")
                fixture_git("add", "--", name)
                sha = fixture_git("commit-tree", fixture_git("write-tree"), "-p", "HEAD", "-m", name)
                fixture_git("update-ref", "HEAD", sha)
                (receipts_dir / f"{sha}.json").write_text(
                    json.dumps(
                        {
                            "head_sha": sha,
                            "all_passed": True,
                            "executed_checks": 1,
                            "timestamp_utc": "2026-12-25T07:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
                return sha

            fixture_change("guide.md", "documentation\n" * 40)
            assert evaluate_command("gh pr create", repo_cwd)["decision"] == "allow", "docs required Astra"
            code_sha = fixture_change("feature.py", "x = 1\n" * 30 + "subprocess.run(cmd)\n")
            astra_path = receipts_dir / f"{code_sha}.astra.json"
            passing = {
                "head_sha": code_sha, "base_sha": head_sha, "merge_base_sha": head_sha,
                "verdict": "PASS", "p0_count": 0, "p1_count": 0,
                "timestamp_utc": "2026-12-25T07:00:00Z",
            }
            for overrides, detail in (
                (None, "missing"),
                ({"verdict": "FAIL"}, "verdict=FAIL"),
                ({"head_sha": wrong_sha}, "wrong SHA"),
                ({"base_sha": "", "merge_base_sha": ""}, "missing base_sha"),
                ({"base_sha": code_sha, "merge_base_sha": ""}, "empty diff base==HEAD"),
                ({"base_sha": wrong_sha, "merge_base_sha": ""}, "mismatched base_sha"),
                ({"merge_base_sha": wrong_sha}, "mismatched merge_base_sha"),
                ({"p0_count": 1}, "p0_count>0"),
                ({"p1_count": 1}, "p1_count>0"),
                ({"p0_count": False}, "invalid p0_count"),
                ({"timestamp_utc": " "}, "missing timestamp"),
            ):
                if overrides is not None:
                    astra_path.write_text(json.dumps({**passing, **overrides}), encoding="utf-8")
                result = evaluate_command("gh pr create", repo_cwd)
                assert result["decision"] == "deny" and detail in result["reason"], (detail, result)
                assert astra_path.name in result["reason"] and "fractalpus.astra_pool.cli audit-pr" in result["reason"]
                total += 1
            astra_path.write_text(json.dumps(passing), encoding="utf-8")
            assert evaluate_command("gh pr create", repo_cwd)["decision"] == "allow", "valid Astra PASS denied"

            scar_path = repo / ".ops" / "rsi" / "compiled_scar_rules.json"
            scar_path.parent.mkdir(exist_ok=True)
            rule = {
                "rule_id": "TEST-01", "language": "python", "severity": "P1", "active": True,
                "affected_globs": ["**/*.py"], "reason": "timeout required", "kind": "ast_predicate",
                "pattern_or_ast_predicate": "ast:call:subprocess.run:missing_kwarg:timeout",
            }
            scar_path.write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
            result = evaluate_command("gh pr create", repo_cwd)
            assert result["decision"] == "deny" and "TEST-01 in feature.py:31: timeout required" in result["reason"], result
            total += 3
            (receipts_dir / f"{code_sha}.json").unlink()

            # 14. Config safety_rails.block_unverified_pr_create = false without receipt -> allow
            # Per config_loader.load_config(), per-repo config lives at .ops/fractalpus.json
            # (fractalpus.config.json is plugin-root only).
            cfg_disable = repo / ".ops" / "fractalpus.json"
            cfg_disable.write_text(
                json.dumps({"safety_rails": {"block_unverified_pr_create": False}}) + "\n",
                encoding="utf-8",
            )
            assert evaluate_command('gh pr create --title "test"', cwd=repo_cwd).get("decision") == "allow", (
                "FAIL (pre-pr #14): config disable denied"
            )

        # 13. Outside any git repo -> allow
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_nongit:
            assert evaluate_command('gh pr create --title "test"', cwd=tmp_nongit).get("decision") == "allow", (
                "FAIL (pre-pr #13): non-git dir denied"
            )
    finally:
        if prev_skip_env is not None:
            os.environ[_PRE_PR_BYPASS_ENV] = prev_skip_env
        if prev_cfg_env is not None:
            os.environ["FRACTALPUS_CONFIG"] = prev_cfg_env
        if prev_inherit_env is not None:
            os.environ["FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT"] = prev_inherit_env
        if prev_user_cfg_env is None:
            os.environ.pop("FRACTALPUS_USER_CONFIG", None)
        else:
            os.environ["FRACTALPUS_USER_CONFIG"] = prev_user_cfg_env
    total += 14

    print(f"PASS: all {total} universal safety cases verified.")
    return 0


def _read_stdin_payload() -> tuple[dict[str, Any] | None, Exception | None]:
    """Read raw stdin and parse JSON, distinguishing empty/`{}` from malformed JSON."""
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return ({}, None)
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read()
        if not raw_bytes:
            return ({}, None)
        raw_text = raw_bytes.decode("utf-8-sig", errors="replace")
    else:
        raw_text = stream.read()
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        return ({}, None)
    try:
        parsed = json.loads(cleaned)
    except Exception as exc:
        return (None, exc)
    if not isinstance(parsed, dict):
        return (None, ValueError(f"Expected JSON object, got {type(parsed).__name__}"))
    return (parsed, None)


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        payload, parse_err = _read_stdin_payload()
        if parse_err is not None:
            _log_degraded("stdin_json", parse_err)
            _hook_envelope.emit_response(
                _hook_envelope.format_hook_response(
                    decision="deny",
                    reason="Blocked (fail-closed): malformed hook JSON payload.",
                    harness=_hook_envelope.Harness.ANTIGRAVITY,
                    event_type=_hook_envelope.EventType.PRE_TOOL_USE,
                )
            )
            return
        if not isinstance(payload, dict) or not payload:
            _hook_envelope.emit_response({})
            return
        event = _hook_envelope.parse_hook_event(payload, default_event=_hook_envelope.EventType.PRE_TOOL_USE)
        res = _evaluate_hook_event(event)
        resp = _hook_envelope.format_hook_response(
            decision=res.get("decision", "allow"),
            reason=res.get("reason", ""),
            harness=event.harness,
            event_type=_hook_envelope.EventType.PRE_TOOL_USE,
        )
        if event.harness == _hook_envelope.Harness.ANTIGRAVITY:
            resp = _hook_envelope.sanitize_antigravity_hook_response(resp)
        _hook_envelope.emit_response(resp)
    except Exception as exc:
        _log_degraded("main", exc)
        _hook_envelope.emit_response(
            _hook_envelope.format_hook_response(
                decision="deny",
                reason=f"Blocked (fail-closed): safety hook error ({type(exc).__name__}).",
                harness=_hook_envelope.Harness.ANTIGRAVITY,
                event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            )
        )


if __name__ == "__main__":
    main()
