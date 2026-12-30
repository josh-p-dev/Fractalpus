"""Anti-crawler PreToolUse guard and host-smoothness advisory hook (< 5 ms).

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Blocks unbounded recursive filesystem scans over huge/hot directory trees
while emitting non-blocking advisories for shared Cargo caches in worktrees
and BelowNormal process priority on heavy build/test commands.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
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
    from hooks import _hook_envelope as _env
except ImportError:
    _env = _load_sibling_hook_module("_hook_envelope")


SHELL_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
})

_COMMAND_KEYS: tuple[str, ...] = (
    "CommandLine",
    "commandLine",
    "command",
    "cmd",
    "script",
    "input",
)

_HOT_TREE_SEGMENTS: frozenset[str] = frozenset({
    ".local",
    "appdata",
    "node_modules",
    "target",
    ".cargo",
})

_ROOT_OR_HOME_RE = re.compile(
    r"^(?:"
    r"/+|/\*"
    r"|~(?:[/\\].*)?"
    r"|\$(?:HOME|\{HOME\}|env:USERPROFILE|env:HOME)(?:[/\\].*)?"
    r"|%USERPROFILE%(?:[/\\].*)?"
    r"|[A-Za-z]:[/\\]*"
    r")$",
    re.IGNORECASE,
)

_DOT_ROOT_RE = re.compile(r"^\.(?:[/\\])?$")

_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\r\n]+)")
_TOKEN_RE = re.compile(r"""(?:'[^']*'|"[^"]*"|\S+)""")

_PS_GCI_CMDS: frozenset[str] = frozenset({"get-childitem", "gci", "ls", "dir"})
_PS_RECURSE_RE = re.compile(r"^-(?:r|re|rec|recu|recur|recurs|recurse)$", re.IGNORECASE)
_PS_DEPTH_RE = re.compile(r"^-(?:depth|dep|de)(?::\d+)?$", re.IGNORECASE)
_PS_PATH_FLAG_RE = re.compile(r"^-(?:path|literalpath|lp)$", re.IGNORECASE)

_GREP_RECURSIVE_SHORT_RE = re.compile(r"^-[a-zA-Z]*[rR][a-zA-Z]*$")

_RG_VALUE_FLAGS: frozenset[str] = frozenset({
    "-e", "--regexp", "-f", "--file", "-g", "--glob", "--iglob",
    "-t", "--type", "-T", "--type-not", "-m", "--max-count",
    "-A", "--after-context", "-B", "--before-context", "-C", "--context",
    "-j", "--threads", "-M", "--max-columns", "-d", "--max-depth",
    "--color", "--encoding", "--path-separator",
})

_GREP_VALUE_FLAGS: frozenset[str] = frozenset({
    "-e", "--regexp", "-f", "--file", "-m", "--max-count",
    "-A", "--after-context", "-B", "--before-context", "-C", "--context",
    "--include", "--exclude", "--exclude-dir", "--color",
})

_CARGO_CMD_RE = re.compile(r"(?:^|[;&|\r\n]\s*)cargo(?:\.exe)?\b", re.IGNORECASE)
_CARGO_TARGET_DIR_RE = re.compile(r"\bCARGO_TARGET_DIR\b")

_HEAVY_BUILD_TEST_RE = re.compile(
    r"(?:^|[;&|\r\n]\s*)(?:"
    r"cargo(?:\.exe)?\s+(?:build|test|check)\b"
    r"|pytest(?:\.exe)?\b"
    r"|python(?:3)?(?:\.exe)?\s+-m\s+pytest\b"
    r"|npm(?:\.cmd)?\s+run\s+build\b"
    r"|yarn(?:\.cmd)?\s+build\b"
    r"|pnpm(?:\.cmd)?\s+build\b"
    r")",
    re.IGNORECASE,
)

_PRIORITY_HINT_PRESENT_RE = re.compile(
    r"\b(?:BelowNormal|Idle|nice|ionice|Start-Process\b[^\r\n]*-PriorityClass)\b",
    re.IGNORECASE,
)


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _tokenize(segment: str) -> list[str]:
    return [_strip_quotes(t) for t in _TOKEN_RE.findall(segment)]


def _extract_command(payload: dict[str, Any], event: Any | None) -> str:
    tool_input = getattr(event, "tool_input", None)
    if isinstance(tool_input, dict):
        for key in _COMMAND_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in _COMMAND_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_cwd(payload: dict[str, Any], event: Any | None) -> str:
    ev_cwd = getattr(event, "cwd", "")
    if isinstance(ev_cwd, str) and ev_cwd.strip():
        return ev_cwd.strip()
    p_cwd = payload.get("cwd")
    if isinstance(p_cwd, str) and p_cwd.strip():
        return p_cwd.strip()
    return os.getcwd()


def _is_hot_or_root_path(path_arg: str, *, include_dot: bool = False) -> bool:
    cleaned = path_arg.strip()
    if not cleaned:
        return False
    if include_dot and _DOT_ROOT_RE.match(cleaned):
        return True
    if _ROOT_OR_HOME_RE.match(cleaned):
        return True
    # Check path components for hot trees (.local, AppData, node_modules, target, .cargo)
    normalized = cleaned.replace("\\", "/")
    parts = [p.lower() for p in normalized.split("/") if p and p != "."]
    for part in parts:
        if part in _HOT_TREE_SEGMENTS:
            return True
    return False


def _check_ps_gci(tokens: list[str]) -> str | None:
    has_recurse = False
    has_depth = False
    paths: list[str] = []

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if _PS_RECURSE_RE.match(tok):
            has_recurse = True
        elif _PS_DEPTH_RE.match(tok):
            has_depth = True
            if ":" not in tok and i + 1 < len(tokens):
                i += 1
        elif _PS_PATH_FLAG_RE.match(tok):
            if i + 1 < len(tokens):
                paths.append(tokens[i + 1])
                i += 1
        elif tok.startswith("-"):
            # Skip known value-taking flags so their values aren't misread as paths
            low = tok.lower()
            if low in ("-filter", "-include", "-exclude", "-attributes") and i + 1 < len(tokens):
                i += 1
        else:
            paths.append(tok)
        i += 1

    if not has_recurse or has_depth:
        return None

    if not paths:
        return (
            "[ANTI-CRAWLER GUARD] Unbounded recursive Get-ChildItem/gci/ls/dir without -Depth "
            "or scoped subdirectory. Use a bounded scan instead, e.g.: "
            "`Get-ChildItem -Depth 2 <subdir>` or `rg --files <subdir>`."
        )

    for p in paths:
        if _is_hot_or_root_path(p, include_dot=True):
            return (
                f"[ANTI-CRAWLER GUARD] Unbounded recursive PowerShell scan on '{p}' without -Depth. "
                "Use a bounded or scoped alternative, e.g.: "
                "`Get-ChildItem -Depth 2 <subdir>` or `rg --files <subdir>`."
            )
    return None


def _check_find(tokens: list[str]) -> str | None:
    has_maxdepth = any(t.lower() == "-maxdepth" for t in tokens[1:])
    if has_maxdepth:
        return None

    paths: list[str] = []
    for tok in tokens[1:]:
        if tok.startswith("-") or tok in ("(", "!", "\\("):
            break
        paths.append(tok)

    if not paths:
        paths = ["."]

    for p in paths:
        if _is_hot_or_root_path(p, include_dot=True):
            return (
                f"[ANTI-CRAWLER GUARD] Unbounded `find` scan on '{p}' without `-maxdepth`. "
                "Use a bounded or scoped alternative, e.g.: "
                "`find <subdir> -maxdepth 2` or `rg --files <subdir>`."
            )
    return None


def _check_du_or_tree(cmd: str, tokens: list[str]) -> str | None:
    if cmd == "du":
        for tok in tokens[1:]:
            low = tok.lower()
            if low in ("-d", "--max-depth") or low.startswith("--max-depth="):
                return None
        paths = [t for t in tokens[1:] if not t.startswith("-")]
        for p in paths:
            if _is_hot_or_root_path(p, include_dot=False):
                return (
                    f"[ANTI-CRAWLER GUARD] Unbounded `du` crawl on '{p}'. "
                    "Use a bounded depth or scoped subdirectory, e.g.: "
                    "`du -d 2 <subdir>`."
                )
        return None

    # tree
    for tok in tokens[1:]:
        if tok == "-L":
            return None
    paths = [t for t in tokens[1:] if not t.startswith("-")]
    for p in paths:
        if _is_hot_or_root_path(p, include_dot=False):
            return (
                f"[ANTI-CRAWLER GUARD] Unbounded `tree` crawl on '{p}'. "
                "Use a bounded depth or scoped subdirectory, e.g.: "
                "`tree -L 2 <subdir>`."
            )
    return None


def _check_rg(tokens: list[str]) -> str | None:
    has_explicit_pattern_flag = False
    positionals: list[str] = []

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("--max-depth", "-d") or low.startswith("--max-depth="):
            return None
        if low in ("--files", "-e", "--regexp", "-f", "--file"):
            has_explicit_pattern_flag = True
        if tok == "--":
            positionals.extend(tokens[i + 1:])
            break
        if tok.startswith("-"):
            if "=" not in tok and tok in _RG_VALUE_FLAGS and i + 1 < len(tokens):
                i += 1
        else:
            positionals.append(tok)
        i += 1

    paths = positionals if has_explicit_pattern_flag else positionals[1:]
    for p in paths:
        if _is_hot_or_root_path(p, include_dot=False):
            return (
                f"[ANTI-CRAWLER GUARD] Unbounded `rg` scan on '{p}'. "
                "Scope the search to a small subdirectory or add `--max-depth 2`, e.g.: "
                "`rg --max-depth 2 <pattern> <subdir>`."
            )
    return None


def _check_grep(tokens: list[str]) -> str | None:
    is_recursive = False
    has_explicit_pattern_flag = False
    positionals: list[str] = []

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            positionals.extend(tokens[i + 1:])
            break
        if tok.startswith("-"):
            if tok in ("--recursive", "--dereference-recursive") or _GREP_RECURSIVE_SHORT_RE.match(tok):
                is_recursive = True
            if tok in ("-e", "--regexp", "-f", "--file"):
                has_explicit_pattern_flag = True
            if "=" not in tok and tok in _GREP_VALUE_FLAGS and i + 1 < len(tokens):
                i += 1
        else:
            positionals.append(tok)
        i += 1

    if not is_recursive:
        return None

    paths = positionals if has_explicit_pattern_flag else positionals[1:]
    for p in paths:
        if _is_hot_or_root_path(p, include_dot=False):
            return (
                f"[ANTI-CRAWLER GUARD] Unbounded recursive `grep` scan on '{p}'. "
                "Use `rg <pattern> <subdir>` or scope to a small source directory."
            )
    return None


def _detect_unbounded_crawler(command: str) -> str | None:
    for raw_segment in _SEGMENT_SPLIT_RE.split(command):
        segment = raw_segment.strip()
        if not segment:
            continue
        tokens = _tokenize(segment)
        if not tokens:
            continue

        # Skip leading env assignments (FOO=bar cmd ...) or call operator (&)
        idx = 0
        while idx < len(tokens) and (tokens[idx] == "&" or ("=" in tokens[idx] and not tokens[idx].startswith("-"))):
            idx += 1
        if idx >= len(tokens):
            continue
        tokens = tokens[idx:]

        cmd_base = Path(tokens[0]).name.lower().removesuffix(".exe")

        if cmd_base in _PS_GCI_CMDS:
            reason = _check_ps_gci(tokens)
            if reason:
                return reason
        elif cmd_base == "find":
            reason = _check_find(tokens)
            if reason:
                return reason
        elif cmd_base in ("du", "tree"):
            reason = _check_du_or_tree(cmd_base, tokens)
            if reason:
                return reason
        elif cmd_base == "rg":
            reason = _check_rg(tokens)
            if reason:
                return reason
        elif cmd_base == "grep":
            reason = _check_grep(tokens)
            if reason:
                return reason

    return None


def _is_worktree_cwd(cwd: str) -> bool:
    low = cwd.lower()
    if "-wt-" in low or ".worktrees" in low or "worktree" in low:
        return True
    try:
        # In a git worktree, `.git` is a regular file pointing to the main repo's worktrees dir.
        if (Path(cwd) / ".git").is_file():
            return True
    except OSError:
        pass
    return False


def _collect_advisories(command: str, cwd: str) -> list[str]:
    hints: list[str] = []

    if (
        _CARGO_CMD_RE.search(command)
        and _is_worktree_cwd(cwd)
        and not _CARGO_TARGET_DIR_RE.search(command)
        and not os.environ.get("CARGO_TARGET_DIR")
    ):
        hints.append(
            "[SHARED-CACHE HINT] Running `cargo` in a git worktree without `CARGO_TARGET_DIR` "
            "duplicates build artifacts and slows compilation. Set `CARGO_TARGET_DIR` to a "
            "shared target cache directory."
        )

    if _HEAVY_BUILD_TEST_RE.search(command) and not _PRIORITY_HINT_PRESENT_RE.search(command):
        hints.append(
            "[HOST-SMOOTHNESS HINT] Heavy build/test command detected without `BelowNormal` "
            "priority (or `nice`). Consider running at `BelowNormal` priority to keep the host "
            "responsive."
        )

    return hints


def evaluate(payload: dict[str, Any], event: Any | None = None) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload for unbounded crawlers and host-smoothness hints."""
    if not isinstance(payload, dict):
        return {}

    if event is None:
        event = _env.parse_hook_event(payload, default_event=_env.EventType.PRE_TOOL_USE)

    tool_name = str(getattr(event, "tool_name", "") or "").strip().lower()
    if tool_name not in SHELL_TOOLS:
        return {}

    command = _extract_command(payload, event)
    if not command:
        return {}

    deny_reason = _detect_unbounded_crawler(command)
    if deny_reason:
        return _env.format_hook_response(
            decision="deny",
            reason=deny_reason,
            harness=event.harness,
            event_type=_env.EventType.PRE_TOOL_USE,
        )

    cwd = _extract_cwd(payload, event)
    advisories = _collect_advisories(command, cwd)
    if advisories:
        return _env.format_hook_response(
            decision="allow",
            harness=event.harness,
            event_type=_env.EventType.PRE_TOOL_USE,
            additional_context="\n".join(advisories),
        )

    return {}


def main() -> int:
    payload = _env.read_stdin_json()
    response = evaluate(payload)
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
