"""Universal cross-project PreToolUse safety hook (< 25 ms pure Python stdlib).

Project-agnostic: zero hardcoded repo paths or domain names. Enforces universal
Fractalpus hard safety rails across Antigravity (`toolCall.args.CommandLine`)
and Codex/external hook payloads (`tool_input.command` / `input.command`):
  1. No force-pushing / history-rewriting, `--no-verify`, or `core.hooksPath` bypass.
  2. No direct push to `origin main` / `origin master` or onto an already-merged PR branch.
  3. No `rm -rf` / `Remove-Item -Recurse` on git worktrees.
  4. No blanket kill-by-process-name (`pkill`/`killall`/`taskkill /im`/`Stop-Process -Name`).
  5. No staging files > configured `max_staged_blob_mb` (default 50 MB) or secret/private-key patterns on `git commit`.
  6. Optional project-specific forbidden path regexes loaded via `config_loader.py`.

Enforcement boundary note: inspects direct CLI command strings sent to shell tools;
not a kernel sandbox against indirect subprocess scripts.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script_module(name: str) -> Any:
    """Load a sibling script module without mutating sys.path."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script module {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


config_loader = _load_script_module("config_loader")

_CMD_BOUNDARY = r"(?:^|[;&|\r\n]\s*)"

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
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+[^\r\n;&|]*?)?\s+push\b(?:\s+-[^\s]+)*\s+origin\s+(?:main|master|HEAD:main|HEAD:master)(?=$|\s|[;&|])",
    re.IGNORECASE,
)
_GIT_PUSH_RE = re.compile(
    _CMD_BOUNDARY + r"git(?:\.exe)?(?:\s+-C\s+['\"]?([^'\"\s]+)['\"]?)?\s+push\b([^\r\n;&|]*)",
    re.IGNORECASE,
)
_RM_RF_WORKTREE_RE = re.compile(
    _CMD_BOUNDARY + r"(?:rm\s+-[rRfF]*r[rRfF]*|Remove-Item\b[^\r\n;&|]*-Recurse)[^\r\n;&|]*(?:worktree|_wt\b)",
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
})
_DEFAULT_CUL_KILL_SWITCH_PATH = ".ops/cul_kill_switch"
_MAX_BLOB_BYTES = 50 * 1024 * 1024


def _load_safety_rails(cwd: str | None) -> dict[str, Any]:
    cfg = config_loader.load_config(cwd)
    sr = cfg.get("safety_rails")
    return sr if isinstance(sr, dict) else {}


def _load_project_forbidden_patterns(cwd: str | None) -> list[re.Pattern[str]]:
    return config_loader.resolve_forbidden_patterns(cwd)


def _check_staged_commit_hygiene(repo_dir: str, max_blob_bytes: int = _MAX_BLOB_BYTES) -> str | None:
    try:
        # Measure ACTUAL staged Git index blobs via `ls-files -s` + `cat-file -s` (not working-tree files!)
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
                for row in ls_proc.stdout.splitlines():
                    parts = row.split(None, 3)
                    if len(parts) < 4:
                        continue
                    blob_sha, rel = parts[1], parts[3]
                    sz_proc = subprocess.run(
                        ["git", "-C", repo_dir, "cat-file", "-s", blob_sha],
                        capture_output=True, text=True, timeout=5, check=False,
                    )
                    if sz_proc.returncode == 0 and sz_proc.stdout.strip().isdigit():
                        sz = int(sz_proc.stdout.strip())
                        if sz > max_blob_bytes:
                            mb = sz / (1024 * 1024)
                            limit_mb = max_blob_bytes / (1024 * 1024)
                            return f"Staged Git blob '{rel}' is {mb:.1f} MB (> {limit_mb:.0f} MB limit). Store large artifacts outside git."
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
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _cmd_basename(token: str) -> str:
    cleaned = _strip_outer_quotes(token).replace("\\", "/")
    base = cleaned.rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _split_command_segments(cmd: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
        elif ch == '"' and not in_single:
            if i == 0 or cmd[i - 1] != "\\":
                in_double = not in_double
            buf.append(ch)
            i += 1
        elif not in_single and not in_double:
            if ch in (";", "\r", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
            elif ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2 if (i + 1 < n and cmd[i + 1] == "|") else 1
            elif ch == "&" and i + 1 < n and cmd[i + 1] == "&":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
            else:
                buf.append(ch)
                i += 1
        else:
            buf.append(ch)
            i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append(seg)
    return segments


def _tokenize_segment(seg: str) -> list[str]:
    try:
        raw_tokens = shlex.split(seg, posix=False)
    except ValueError:
        raw_tokens = seg.split()
    return [_strip_outer_quotes(tok) for tok in raw_tokens if tok]


def _skip_leading_env_assignments(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return tokens[idx:]


_READONLY_GIT_SUBCOMMANDS = frozenset({"diff", "grep", "log", "show", "status", "ls-files", "rev-parse"})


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


def _extract_kill_switch_path_arg(tokens: list[str]) -> str | None:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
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
        tok = tokens[i]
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
        if len(rem) >= 2 and rem[1].lower() == "cul":
            subcmd, sub_rest = _extract_subcommand(rem[2:])
            return ("fractalpus", subcmd, rem[2:] if not subcmd else sub_rest)
        return None
    if head in ("python", "python3"):
        idx = 1
        if idx < len(rem) and rem[idx] == "-B":
            idx += 1
        if idx < len(rem) and _cmd_basename(rem[idx]) == "fractalpus_cli.py":
            if idx + 1 < len(rem) and rem[idx + 1].lower() == "cul":
                subcmd, sub_rest = _extract_subcommand(rem[idx + 2 :])
                return ("fractalpus", subcmd, rem[idx + 2 :] if not subcmd else sub_rest)
    return None


def _check_cul_safety(text: str, cwd: str | None, cfg: dict[str, Any] | None = None) -> str | None:
    for seg in _split_command_segments(text):
        tokens = _tokenize_segment(seg)
        if not tokens or _is_safe_segment(tokens):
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
                tok == "--owned-window-demo" or tok.startswith("--owned-window-demo=")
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


def evaluate_command(cmd: str, cwd: str | None = None) -> dict[str, str]:
    text = cmd.strip()
    if not text or _SELF_TEST_RE.match(text):
        return {"decision": "allow"}

    cfg = config_loader.load_config(cwd)
    sr = cfg.get("safety_rails")
    rails = sr if isinstance(sr, dict) else {}
    for pat in _load_project_forbidden_patterns(cwd):
        if pat.search(text):
            return {
                "decision": "deny",
                "reason": f"Blocked by Fractalpus safety hook: command matches project forbidden_path_pattern `{pat.pattern}`.",
            }

    cul_err = _check_cul_safety(text, cwd, cfg=cfg)
    if cul_err:
        return {"decision": "deny", "reason": cul_err}

    if rails.get("block_force_push", True) and _FORCE_PUSH_RE.search(text):
        return {"decision": "deny", "reason": "Blocked: never force-push or rewrite shared git history."}
    if rails.get("block_no_verify", True) and (_NO_VERIFY_RE.search(text) or _HOOKS_PATH_BYPASS_RE.search(text)):
        return {"decision": "deny", "reason": "Blocked: never pass `--no-verify` or override `core.hooksPath`."}
    if rails.get("block_direct_main_push", True) and _DIRECT_MAIN_PUSH_RE.search(text):
        return {"decision": "deny", "reason": "Blocked: direct push to `origin main/master` bypasses PR review. Push a feature branch."}
    if rails.get("block_rm_rf_worktree", True) and _RM_RF_WORKTREE_RE.search(text):
        return {"decision": "deny", "reason": "Blocked: never `rm -rf` a git worktree; use `git worktree remove`."}
    if rails.get("block_kill_by_name", True):
        for seg in _split_command_segments(text):
            tokens = _tokenize_segment(seg)
            if not tokens or _is_readonly_inspection_segment(tokens):
                continue
            if _KILL_BY_NAME_RE.search(seg):
                return {"decision": "deny", "reason": "Blocked: never kill processes by process name. Stop strictly by exact numeric PID."}

    push_match = _GIT_PUSH_RE.search(text)
    if push_match:
        repo_dir = push_match.group(1) or cwd or os.getcwd()
        err = _check_merged_branch_push(repo_dir, push_match.group(2) or "")
        if err:
            return {"decision": "deny", "reason": f"Blocked: {err}"}

    commit_match = _GIT_COMMIT_RE.search(text)
    if commit_match:
        repo_dir = commit_match.group(1) or cwd or os.getcwd()
        max_mb = rails.get("max_staged_blob_mb", 50)
        max_bytes = int(float(max_mb) * 1024 * 1024) if isinstance(max_mb, (int, float)) else _MAX_BLOB_BYTES
        err = _check_staged_commit_hygiene(repo_dir, max_blob_bytes=max_bytes)
        if err:
            return {"decision": "deny", "reason": f"Blocked: {err}"}

    return {"decision": "allow"}


def extract_command_and_harness(payload: dict[str, Any]) -> tuple[str, str, str | None]:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    if isinstance(payload.get("toolCall"), dict):
        cmd = payload["toolCall"].get("args", {}).get("CommandLine", "")
        return str(cmd or ""), "antigravity", cwd
    if isinstance(payload.get("tool_input"), dict):
        ti = payload["tool_input"]
        cmd = ti.get("command") or ti.get("cmd") or ti.get("script") or ""
        return str(cmd), "codex_or_generic", cwd
    if isinstance(payload.get("input"), dict):
        inp = payload["input"]
        cmd = inp.get("command") or inp.get("cmd") or ""
        return str(cmd), "codex_or_generic", cwd
    return "", "antigravity", cwd


def format_response(res: dict[str, str], harness: str) -> dict[str, Any]:
    if harness == "antigravity":
        return res
    # Codex / snake_case hook contract (`hookSpecificOutput.permissionDecision: "deny"`, neutral `{}` on allow)
    if res.get("decision") in ("deny", "force_ask"):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": res.get("reason", "Blocked by universal safety guard"),
            }
        }
    return {}


def _run_self_test() -> int:
    cases: list[tuple[str, str, str | None]] = [
        ("git push --force origin feat/x", "deny", None),
        ("git push --no-verify origin feat/x", "deny", None),
        ("git commit -n -m 'skip hooks'", "deny", None),
        ("git push -n origin feat/x", "allow", None),  # -n is --dry-run on git push (Astra P2 #14!)
        ("git push origin main-docs", "allow", None),  # feature branch starting with main- (Astra P2 #14!)
        ("git -c core.hooksPath=/dev/null push origin feat/x", "deny", None),
        ("git push origin main", "deny", None),
        ("rm -rf /tmp/my_worktree", "deny", None),
        ("Stop-Process -Name python -Force", "deny", None),
        ("pkill -9 uvicorn", "deny", None),
        ("Stop-Process -Id 12345 -Force", "allow", None),
        ("git status --short", "allow", None),
        # Self-test with optional -B
        ("python -B hooks/guard_universal_safety.py --self-test", "allow", None),
        # Rule A: Raw unleased OS input injection
        ("python -c \"import ctypes; ctypes.windll.user32.SendInput(1, 0, 0)\"", "deny", None),
        ("powershell -Command \"Add-Type -MemberDefinition '[DllImport(\\\"user32.dll\\\")] public static extern uint SendInput();'\"", "deny", None),
        ("python -c \"import ctypes; ctypes.windll.user32.mouse_event(0,0,0,0,0)\"", "deny", None),
        ("python -c \"import ctypes; ctypes.windll.user32.keybd_event(0,0,0,0)\"", "deny", None),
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
            # Rule B: Direct cul_cli operator bypass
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
            # Control / status commands MUST still be allowed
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

    print(f"PASS: all {total} universal safety cases verified.")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            sys.stdout.write("{}")
            return
        payload = json.loads(raw)
        cmd, harness, cwd = extract_command_and_harness(payload)
        res = evaluate_command(cmd, cwd=cwd)
        sys.stdout.write(json.dumps(format_response(res, harness)))
    except Exception:
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
