"""Pure-stdlib PreToolUse guard cell protecting the primary root checkout.

Blocks non-exempt callers (L2, L3, workers, non-`chief_of_staff` L1, and
unresolved/empty caller levels — failing closed) from switching branches
(`git checkout -b/-B/<branch>`, `git switch ...`) or directly editing source
files inside the primary root checkout (where `.git` is a directory). Linked
worktrees (where `.git` is a file, or paths under `.worktrees/` / `worktrees/`),
`.ops/` runtime state, Antigravity brain artifacts, read-only git commands,
`git worktree add/list/remove`, L0, and L1 `chief_of_staff` ops remain allowed.

Every denial includes a crisp copy-pasteable `git worktree add` fix hint.

Pure Python 3.10+ stdlib only, zero `fractalpus.*` imports (passes
`python -I -S -B` isolation canary). LF line endings.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any

from ._context import (
    _DIRECT_EDIT_TOOLS_LOWER,
    _extract_caller_id,
    _extract_command_text,
    _extract_target_paths,
    _get_pcp_engine,
    _hook_envelope,
    _is_command_tool,
)
from ._paths import _is_antigravity_brain_artifact_path, _resolve_target_path
from ._responses import _deny_response
from ._roles import _resolve_is_chief_of_staff

_WORKTREE_DIR_SEGMENTS: frozenset[str] = frozenset({".worktrees", "worktrees"})

_GIT_OPTS_WITH_VALUE: frozenset[str] = frozenset({
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--exec-path",
    "--super-prefix",
})

_CD_COMMANDS: frozenset[str] = frozenset({
    "cd",
    "chdir",
    "set-location",
    "sl",
    "pushd",
})

_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")


def _normalize_exe(token: str) -> str:
    """Return lowercase basename without `.exe` for a command token."""
    base = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base.removesuffix(".exe")


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command line on `;`, `&&`, `||`, or newlines outside quotes."""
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
    """Tokenize a shell segment, preserving Windows backslashes safely."""
    is_win_like = os.name == "nt" or "\\" in segment
    try:
        tokens = shlex.split(segment, posix=not is_win_like)
    except ValueError:
        try:
            tokens = shlex.split(segment, posix=False)
        except ValueError:
            tokens = segment.split()
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned


def _resolve_ws_root(payload: dict[str, Any], event: Any | None = None) -> Path | None:
    """Extract the workspace root / cwd from payload or event."""
    for raw in (
        payload.get("cwd"),
        getattr(event, "cwd", "") if event is not None else "",
        payload.get("workspace_root"),
        payload.get("repo_root"),
    ):
        if isinstance(raw, str) and raw.strip():
            try:
                return Path(raw.strip()).resolve(strict=False)
            except (OSError, ValueError):
                continue
    ws_paths = payload.get("workspacePaths") or payload.get("workspace_paths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                try:
                    return Path(item.strip()).resolve(strict=False)
                except (OSError, ValueError):
                    continue
    return None


def _resolve_caller_level(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve caller level (normalized uppercase) from payload or non-default shift card."""
    raw_level = str(payload.get("level") or "").strip().upper()
    if raw_level:
        return raw_level
    raw_role = str(payload.get("role") or payload.get("composable_role") or "").strip().lower()
    if raw_role == "worker":
        return "WORKER"
    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    if not conv_id and art_path is None:
        return ""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        if isinstance(result, tuple):
            card = result[0] if len(result) > 0 else None
            source = str(result[1]) if len(result) > 1 else ""
        else:
            card = result
            source = ""
        if source != "interactive_default" and isinstance(card, dict):
            card_level = str(card.get("level") or "").strip().upper()
            if card_level:
                return card_level
            card_role = str(card.get("role") or card.get("composable_role") or "").strip().lower()
            if card_role == "worker":
                return "WORKER"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _is_exempt_caller(payload: dict[str, Any], ws_root: Path | None, level: str) -> bool:
    """Return True only for L0 or L1 `chief_of_staff`; fail closed otherwise.

    Unresolved/empty caller levels and non-`chief_of_staff` L1 callers are not
    exempt and remain protected by root-checkout enforcement.
    """
    if level == "L0":
        return True
    return bool(level == "L1" and _resolve_is_chief_of_staff(payload, ws_root))


def _is_in_worktree_segment(path: Path) -> bool:
    """Return True if any path component indicates a linked worktree folder."""
    return any(part.lower() in _WORKTREE_DIR_SEGMENTS for part in path.parts)


def _is_ops_runtime_path(path: Path) -> bool:
    """Return True if `path` lies inside a `.ops/` directory (briefs, DONE.json, state)."""
    return any(part.lower() == ".ops" for part in path.parts)


def _is_primary_root_checkout(path: Path) -> tuple[bool, Path | None]:
    """Return `(is_primary, repo_root)` for `path`.

    A linked worktree has a `.git` *file* (or lives under `.worktrees/` / `worktrees/`).
    A primary root checkout has a `.git` *directory*.
    """
    if _is_in_worktree_segment(path):
        return False, None
    start = path
    if (start.exists() and start.is_file()) or not start.exists():
        start = start.parent
    for candidate in (start, *start.parents):
        dot_git = candidate / ".git"
        try:
            if dot_git.is_file():
                return False, candidate
            if dot_git.is_dir():
                return True, candidate
        except OSError:
            continue
    return False, None


def _sanitize_branch_hint(branch: str) -> str:
    """Return a safe branch placeholder or name for the `git worktree add` hint."""
    cleaned = (branch or "").strip()
    if not cleaned or not _SAFE_BRANCH_RE.match(cleaned) or cleaned.startswith("-"):
        return "<branch>"
    return cleaned


def _build_deny_reason(action: str, repo_root: Path | None, branch_hint: str = "") -> str:
    """Build a crisp denial message with a copy-pasteable `git worktree add` command."""
    branch = _sanitize_branch_hint(branch_hint)
    slug = branch.replace("/", "-") if branch != "<branch>" else "<branch>"
    fix_cmd = f"git worktree add .worktrees/{slug} -b {branch} origin/main"
    root_label = f" ({repo_root})" if repo_root is not None else ""
    return (
        f"[ROOT-CHECKOUT-GUARD] Blocked {action} inside primary root checkout{root_label}. "
        f"Use an isolated linked worktree instead: `{fix_cmd}`"
    )


def _inspect_git_branch_switch(tokens: list[str]) -> tuple[str | None, str, str]:
    """Return `(action_label, branch_hint, git_c_dir)` if tokens switch/create a branch."""
    git_c_dir = ""
    i = 1
    n = len(tokens)
    subcmd = ""
    sub_idx = -1
    while i < n:
        tok = tokens[i]
        if tok in _GIT_OPTS_WITH_VALUE:
            if tok == "-C" and i + 1 < n:
                git_c_dir = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            git_c_dir = tok[2:]
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        subcmd = tok.lower()
        sub_idx = i
        break

    if sub_idx < 0 or subcmd not in {"checkout", "switch"}:
        return None, "", git_c_dir

    args = tokens[sub_idx + 1 :]
    if not args:
        return None, "", git_c_dir

    if subcmd == "switch":
        branch = ""
        j = 0
        while j < len(args):
            a = args[j]
            if a in {"-c", "-C", "--create", "--force-create"}:
                if j + 1 < len(args):
                    branch = args[j + 1]
                return f"git switch {a}", branch, git_c_dir
            if a in {"--detach", "-d", "--orphan"}:
                if j + 1 < len(args):
                    branch = args[j + 1]
                return f"git switch {a}", branch, git_c_dir
            if not a.startswith("-"):
                branch = a
                return "git switch", branch, git_c_dir
            j += 1
        return None, "", git_c_dir

    # subcmd == "checkout"
    # Allow pure path restore: `git checkout -- <file>`
    if "--" in args:
        dd = args.index("--")
        before_dd = args[:dd]
        if not before_dd:
            return None, "", git_c_dir
        for flag in ("-b", "-B", "--orphan"):
            if flag in before_dd:
                idx = before_dd.index(flag)
                branch = before_dd[idx + 1] if idx + 1 < len(before_dd) else ""
                return f"git checkout {flag}", branch, git_c_dir
        return "git checkout", before_dd[0], git_c_dir

    for j, a in enumerate(args):
        if a in {"-b", "-B", "--orphan"}:
            branch = args[j + 1] if j + 1 < len(args) else ""
            return f"git checkout {a}", branch, git_c_dir
    for a in args:
        if not a.startswith("-"):
            return "git checkout", a, git_c_dir
    return None, "", git_c_dir


def _extract_cd_target(tokens: list[str]) -> str | None:
    """Return target directory for `cd` / `Set-Location` / `pushd`, or None."""
    if not tokens:
        return None
    exe = _normalize_exe(tokens[0])
    if exe not in _CD_COMMANDS:
        return None
    for tok in tokens[1:]:
        if tok.lower() in {"/d", "-path", "-literalpath"}:
            continue
        if tok.startswith("-") and exe in {"set-location", "sl"}:
            continue
        return tok
    return None


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    event: Any | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse payload and block root-checkout mutations for non-exempt callers.

    Fails closed for unresolved/empty caller levels and non-`chief_of_staff` L1
    callers. L0, L1 `chief_of_staff`, linked worktrees, `.ops/` runtime files,
    Antigravity brain artifacts, read-only git commands, and
    `git worktree add/list/remove` remain allowed.
    """
    if not isinstance(payload, dict) or not payload:
        return {}

    env = _hook_envelope
    if event is None:
        event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    tool_name = str(getattr(event, "tool_name", "") or "").strip()
    tool_lower = tool_name.lower()
    harness = str(getattr(getattr(event, "harness", None), "value", "codex") or "codex")
    ws_root = _resolve_ws_root(payload, event=event)
    level = _resolve_caller_level(payload, ws_root)

    if _is_exempt_caller(payload, ws_root, level):
        return {}

    tool_input = getattr(event, "tool_input", None)
    if not isinstance(tool_input, dict):
        tool_input = payload.get("tool_input") or payload.get("toolInput") or payload.get("input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    # 1. Direct file edit tools targeting the primary root checkout.
    if tool_lower in _DIRECT_EDIT_TOOLS_LOWER:
        for raw_path in _extract_target_paths(tool_name, tool_input):
            resolved = _resolve_target_path(raw_path, ws_root)
            if resolved is None:
                continue
            if _is_ops_runtime_path(resolved) or _is_antigravity_brain_artifact_path(resolved):
                continue
            is_primary, repo_root = _is_primary_root_checkout(resolved)
            if is_primary:
                return _deny_response(
                    _build_deny_reason(f"{tool_name} on `{raw_path}`", repo_root),
                    harness,
                )
        return {}

    # 2. Shell/command tools switching or creating branches in the primary root checkout.
    if _is_command_tool(tool_name):
        command = _extract_command_text(tool_input)
        if not command or "git" not in command.lower():
            return {}
        eff_cwd = ws_root
        for segment in _split_shell_segments(command):
            tokens = _tokenize(segment)
            if not tokens:
                continue
            cd_target = _extract_cd_target(tokens)
            if cd_target is not None:
                next_cwd = _resolve_target_path(cd_target, eff_cwd)
                if next_cwd is not None:
                    eff_cwd = next_cwd
                continue
            start = 0
            while start < len(tokens) and "=" in tokens[start] and not tokens[start].startswith("-"):
                start += 1
            if start >= len(tokens):
                continue
            sub_tokens = tokens[start:]
            if _normalize_exe(sub_tokens[0]) != "git":
                continue
            action, branch_hint, git_c_dir = _inspect_git_branch_switch(sub_tokens)
            if not action:
                continue
            target_dir = _resolve_target_path(git_c_dir, eff_cwd) if git_c_dir else eff_cwd
            if target_dir is None:
                continue
            is_primary, repo_root = _is_primary_root_checkout(target_dir)
            if is_primary:
                return _deny_response(
                    _build_deny_reason(action, repo_root, branch_hint=branch_hint),
                    harness,
                )
        return {}

    return {}
