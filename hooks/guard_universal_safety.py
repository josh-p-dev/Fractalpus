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

import base64
import binascii
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent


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
_DESTRUCTIVE_OR_WRAPPER_HINT_RE = re.compile(
    r"\b(?:git|rm|remove-item|ri|rd|rmdir|del|erase|pkill|killall|taskkill|stop-process|"
    r"powershell|pwsh|cmd|bash|sh|iex|invoke-expression|cul_cli|fractalpus|"
    r"sendinput|mouse_event|keybd_event|\.env)\b",
    re.IGNORECASE,
)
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
_FILE_TOOL_NAMES = frozenset({
    "read_file",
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
_DEFAULT_CUL_KILL_SWITCH_PATH = ".ops/cul_kill_switch"
_MAX_BLOB_BYTES = 50 * 1024 * 1024


def _load_project_forbidden_patterns(cwd: str | None) -> list[re.Pattern[str]]:
    return config_loader.resolve_forbidden_patterns(cwd)


def _check_staged_commit_hygiene(repo_dir: str, max_blob_bytes: int = _MAX_BLOB_BYTES) -> str | None:
    try:
        names = subprocess.run(
            ["git", "-C", repo_dir, "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if names.returncode != 0:
            return None
        staged_paths = [line.strip() for line in names.stdout.splitlines() if line.strip()]
        if staged_paths:
            ls_proc = subprocess.run(
                ["git", "-C", repo_dir, "ls-files", "-s", "--", *staged_paths],
                capture_output=True, text=True, timeout=5, check=False,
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
                        capture_output=True, text=True, timeout=5, check=False,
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
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=5, check=False,
        )
        if diff.returncode == 0:
            for line in diff.stdout.splitlines():
                if line.startswith("+") and not line.startswith("+++") and _SECRET_RE.search(line):
                    return "Staged diff matches a secret/private-key pattern. Remove credentials before committing."
    except Exception:
        return None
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
            )
            if cur.returncode == 0:
                branch = cur.stdout.strip()
        if not branch or branch in ("main", "master", "HEAD"):
            return None
        remote_ref = f"refs/remotes/origin/{branch}"
        exists = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "--verify", "--quiet", remote_ref],
            capture_output=True, timeout=2, check=False,
        )
        if exists.returncode != 0:
            return None
        for base_ref in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
            anc = subprocess.run(
                ["git", "-C", repo_dir, "merge-base", "--is-ancestor", remote_ref, base_ref],
                capture_output=True, timeout=2, check=False,
            )
            if anc.returncode == 0:
                return f"Branch '{branch}' is already merged into {base_ref}. Cut a fresh branch instead."
    except Exception:
        return None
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
        raw_path = _DEFAULT_CUL_KILL_SWITCH_PATH
        try:
            loaded = cfg if isinstance(cfg, dict) else config_loader.load_config(cwd)
            cul_cfg = loaded.get("cul") if isinstance(loaded, dict) else None
            if isinstance(cul_cfg, dict):
                configured = cul_cfg.get("kill_switch_path")
                if isinstance(configured, str) and configured.strip():
                    raw_path = configured.strip()
        except Exception:
            raw_path = _DEFAULT_CUL_KILL_SWITCH_PATH
    ks_path = Path(raw_path)
    if not ks_path.is_absolute():
        ks_path = base_dir / ks_path
    return ks_path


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
    if head == "cul_cli":
        subcmd, sub_rest = _extract_subcommand(rem[1:])
        return ("cul_cli", subcmd, rem[1:] if not subcmd else sub_rest)
    if head == "fractalpus":
        if len(rem) >= 2 and _strip_outer_quotes(rem[1]).lower() == "cul":
            subcmd, sub_rest = _extract_subcommand(rem[2:])
            return ("fractalpus", subcmd, rem[2:] if not subcmd else sub_rest)
        return None
    if head in ("python", "python3"):
        idx = 1
        if idx < len(rem) and _strip_outer_quotes(rem[idx]) == "-B":
            idx += 1
        if idx < len(rem) and _cmd_basename(rem[idx]) == "fractalpus_cli.py":
            if idx + 1 < len(rem) and _strip_outer_quotes(rem[idx + 1]).lower() == "cul":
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
                "`mouse_event` / `keybd_event`) is forbidden outside leased CUL runtime paths."
            )

        target = _detect_cul_target(tokens)
        if target is None:
            continue
        kind, subcmd, rest = target

        # Rule B: Direct unguarded `cul_cli operator` bypass without `--owned-window-demo`.
        if kind == "cul_cli" and subcmd == "operator":
            has_demo = any(
                _strip_outer_quotes(tok) == "--owned-window-demo"
                or _strip_outer_quotes(tok).startswith("--owned-window-demo=")
                for tok in rest
            )
            if not has_demo:
                return (
                    "Blocked: direct `cul_cli operator` requires `--owned-window-demo`. "
                    "Use `fractalpus cul operator` for non-demo operator runs."
                )

        # Rule C: Kill-switch fail-closed gate for operator/capture runs.
        if subcmd in ("operator", "capture"):
            ks_path = _resolve_kill_switch_path(rest, cwd, cfg=cfg)
            if ks_path.exists():
                return (
                    f"Blocked: CUL kill-switch sentinel is active at '{ks_path}'. "
                    "Run `fractalpus cul kill-switch clear` before executing operator/capture commands."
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


def _evaluate_single_command(
    text: str,
    cwd: str | None,
    cfg: dict[str, Any],
    rails: dict[str, Any],
    forbidden_patterns: list[re.Pattern[str]],
) -> dict[str, str] | None:
    for pat in forbidden_patterns:
        if pat.search(text):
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

    # Fail closed on unmatched quotes in destructive/wrapper segments.
    for seg in segments:
        _tokens, ok = _shell_split.tokenize_shell_segment(seg)
        if not ok and _DESTRUCTIVE_OR_WRAPPER_HINT_RE.search(seg):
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

    return None


def evaluate_command(cmd: str, cwd: str | None = None) -> dict[str, str]:
    raw_text = (cmd or "").strip()
    if not raw_text or _SELF_TEST_RE.match(raw_text):
        return {"decision": "allow"}

    cfg = config_loader.load_config(cwd)
    sr = cfg.get("safety_rails")
    rails = sr if isinstance(sr, dict) else {}
    forbidden_patterns = _load_project_forbidden_patterns(cwd)

    # Check raw text against forbidden path patterns before normalization.
    for pat in forbidden_patterns:
        if pat.search(raw_text):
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
    ]

    with tempfile.TemporaryDirectory() as tmp_inactive:
        inactive_cases: list[tuple[str, str, str | None]] = [
            ("cul_cli operator --json", "deny", tmp_inactive),
            (r"C:\tools\cul_cli.exe operator --json", "deny", tmp_inactive),
            ("cul_cli.exe operator --owned-window-demo --json", "allow", tmp_inactive),
            ("fractalpus cul operator --json", "allow", tmp_inactive),
            ("python -B scripts/fractalpus_cli.py cul operator --json", "allow", tmp_inactive),
        ]
        for cmd, exp, cwd in cases + inactive_cases:
            got = evaluate_command(cmd, cwd=cwd).get("decision")
            assert got == exp, f"FAIL: {cmd!r} -> {got} (expected {exp})"

    total = len(cases) + len(inactive_cases)

    # Rule C: Kill-switch fail-closed gate (default .ops/cul_kill_switch)
    with tempfile.TemporaryDirectory() as tmp_active:
        ks_file = Path(tmp_active) / ".ops" / "cul_kill_switch"
        ks_file.parent.mkdir(parents=True, exist_ok=True)
        ks_file.write_text("engaged\n", encoding="utf-8")
        active_cases = [
            ("fractalpus cul operator --json", "deny"),
            ("python -B scripts/fractalpus_cli.py cul operator --json", "deny"),
            ("cul_cli operator --owned-window-demo --json", "deny"),
            ("fractalpus cul capture --hwnd owned-demo --json", "deny"),
            ("python -B scripts/fractalpus_cli.py cul capture --hwnd owned-demo --json", "deny"),
            ("cul_cli capture --hwnd owned-demo --json", "deny"),
            ("fractalpus cul status --json", "allow"),
            ("fractalpus cul kill-switch status --json", "allow"),
            ("fractalpus cul kill-switch clear --json", "allow"),
            ("fractalpus cul kill-switch engage --json", "allow"),
            ("fractalpus cul auth --json", "allow"),
            ("fractalpus cul replay --json", "allow"),
            ("cul_cli status --json", "allow"),
            ("cul_cli kill-switch status --json", "allow"),
        ]
        for cmd, exp in active_cases:
            got = evaluate_command(cmd, cwd=tmp_active).get("decision")
            assert got == exp, f"FAIL (kill-switch active): {cmd!r} -> {got} (expected {exp})"
        total += len(active_cases)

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

    # File-tool forbidden_path_patterns check (.env).
    with tempfile.TemporaryDirectory() as tmp_env:
        cfg_file = Path(tmp_env) / "fractalpus.config.json"
        cfg_file.write_text('{"safety_rails": {"forbidden_path_patterns": ["\\\\.env$"]}}\n', encoding="utf-8")
        env_event = _hook_envelope.parse_hook_event(
            {"cwd": tmp_env, "toolCall": {"name": "read_file", "args": {"Path": str(Path(tmp_env) / ".env")}}},
            default_event=_hook_envelope.EventType.PRE_TOOL_USE,
        )
        assert _evaluate_hook_event(env_event).get("decision") == "deny", "FAIL: .env file tool not denied"
        total += 1

    print(f"PASS: all {total} universal safety cases verified.")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        payload = _hook_envelope.read_stdin_json(default=None)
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
        _hook_envelope.emit_response(resp)
    except Exception:
        _hook_envelope.emit_response({})


if __name__ == "__main__":
    main()
