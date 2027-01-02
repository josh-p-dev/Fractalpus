"""Portable cross-harness dispatcher for Claude Code (`claude -p`) sessions.

Cross-OS, pure Python 3.10+ stdlib:
  1. Auto-discovers `claude` (`--claude-exe` -> `CLAUDE_CLI_PATH` -> `PATH` ->
     `~/.local/bin/claude(.exe)` -> `%APPDATA%/npm/claude.cmd` ->
     `~/.claude/local/claude(.exe)` -> `/opt/homebrew/bin/claude` ->
     `/usr/local/bin/claude`).
  2. Always pipes prompts via stdin (never passes large prompts in argv).
  3. Enforces fail-closed read-only flags in `audit`/`review` mode vs scoped
     writable flags in `challenger` mode.
  4. Enforces `banned_models` isolation before spawning `claude`.
  5. Writes `-o` output atomically via sibling temp file ONLY on `exit_code == 0`,
     and emits a `SHA-384` `.meta.json` receipt with exact JSON token/cost telemetry.
  6. Extracts `[P0]`/`[P1]`/`[P2]` Auto-Scars from output into `receipt.scars`.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util as _importlib_util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:

    def windows_silent_subprocess_kwargs(
        creationflags: int = 0, *, platform: str | None = None
    ) -> dict[str, Any]:
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}


_THIS_DIR = Path(__file__).resolve().parent
_DEFAULT_POLICY_ROOT = _THIS_DIR.parent

CONCRETE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_EFFORTS: tuple[str, ...] = ("auto",) + CONCRETE_EFFORTS
VALID_MODES: tuple[str, ...] = ("audit", "review", "challenger")
DEFAULT_AUDIT_DISALLOWED_TOOLS: tuple[str, ...] = ("Edit", "Write", "NotebookEdit")

CLAUDE_AUTH_HINT = "Run 'claude auth login' (or '/login' inside claude) to authenticate your local Claude Code CLI."

_AUTH_FAILURE_PATTERNS: tuple[str, ...] = (
    "not logged in",
    "please run /login",
    "claude auth login",
    "authentication required",
    "invalid api key",
    "unauthorized",
)


def _detect_auth_failure(text: str) -> bool:
    """Return True if output text indicates Claude CLI authentication is required."""
    low = (text or "").lower()
    return any(pat in low for pat in _AUTH_FAILURE_PATTERNS)


_SCAR_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?\[(P[012])\](?:\*\*)?\s*[:\-]?\s*(.+?)\s*$")


def _try_load_config_loader() -> Any | None:
    try:
        from scripts import config_loader as mod

        return mod
    except ImportError:
        pass
    cfg_path = _THIS_DIR / "config_loader.py"
    if cfg_path.is_file():
        spec = _importlib_util.spec_from_file_location("config_loader", cfg_path)
        if spec and spec.loader:
            mod = _importlib_util.module_from_spec(spec)
            sys.modules.setdefault("config_loader", mod)
            spec.loader.exec_module(mod)
            return mod
    return None


@dataclass(frozen=True)
class ClaudeRunReceipt:
    exit_code: int
    result_text: str | None = None
    error: str | None = None
    skipped: bool = False
    status: str = "completed"
    reason: str | None = None
    output_path: str | None = None
    meta_path: str | None = None
    sha384: str | None = None
    input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    output_tokens: int | None = None
    total_cost_usd: float | None = None
    session_id: str | None = None
    duration_ms: int | None = None
    model: str | None = None
    effort: str | None = None
    mode: str = "audit"
    scars: list[dict[str, Any]] = field(default_factory=list)
    auth_required: bool = False
    auth_hint: str | None = None


def _is_usable_exe(candidate: Path) -> bool:
    try:
        return candidate.is_file()
    except OSError:
        return False


def discover_claude_cli(
    explicit: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> str | None:
    """Discover the `claude` CLI executable across Windows, macOS, and Linux."""
    eff_env = env if env is not None else os.environ
    eff_home = Path(home) if home is not None else Path.home()
    is_win = sys.platform == "win32"

    # 1. Explicit argument
    if explicit and str(explicit).strip():
        exp_str = str(explicit).strip()
        exp_path = Path(exp_str).expanduser()
        if _is_usable_exe(exp_path):
            return str(exp_path)
        found = shutil.which(exp_str, path=eff_env.get("PATH"))
        if found:
            return found

    # 2. CLAUDE_CLI_PATH env var
    env_cli = str(eff_env.get("CLAUDE_CLI_PATH") or "").strip()
    if env_cli:
        env_path = Path(env_cli).expanduser()
        if _is_usable_exe(env_path):
            return str(env_path)

    # 3. PATH lookup
    which_path = eff_env.get("PATH") if env is not None else None
    found_on_path = shutil.which("claude", path=which_path)
    if found_on_path:
        return found_on_path

    # 4. ~/.local/bin/claude(.exe)
    local_bin_names = ("claude.exe", "claude") if is_win else ("claude", "claude.exe")
    for name in local_bin_names:
        cand = eff_home / ".local" / "bin" / name
        if _is_usable_exe(cand):
            return str(cand)

    # 5. %APPDATA%/npm/claude.cmd
    appdata = str(eff_env.get("APPDATA") or "").strip()
    if appdata:
        npm_cmd = Path(appdata) / "npm" / "claude.cmd"
        if _is_usable_exe(npm_cmd):
            return str(npm_cmd)

    # 6. ~/.claude/local/claude(.exe)
    for name in local_bin_names:
        cand = eff_home / ".claude" / "local" / name
        if _is_usable_exe(cand):
            return str(cand)

    # 7. /opt/homebrew/bin/claude & 8. /usr/local/bin/claude
    for unix_cand in (Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")):
        if _is_usable_exe(unix_cand):
            return str(unix_cand)

    return None


def _check_banned_model(model: str | None, *, policy_root: Path) -> tuple[bool, str | None]:
    """Check whether `model` is banned by `banned_models` in config_loader."""
    if not model or not str(model).strip():
        return False, None
    raw = str(model).strip()
    cfg_loader = _try_load_config_loader()
    if cfg_loader is None:
        return False, None
    try:
        loaded = cfg_loader.load_config(policy_root)
        bm = loaded.get("banned_models") if isinstance(loaded, dict) else None
        if isinstance(bm, dict):
            raw_allow = bm.get("allow_overrides")
            if isinstance(raw_allow, dict):
                low = raw.lower()
                for key in ("claude_code", "claude-code", "*"):
                    vals = raw_allow.get(key)
                    if isinstance(vals, (list, tuple, set)) and any(
                        str(v).strip().lower() == low for v in vals
                    ):
                        return False, None
        if hasattr(cfg_loader, "is_model_banned"):
            banned, matched = cfg_loader.is_model_banned(raw, cwd=policy_root, cfg=loaded)
            return bool(banned), str(matched) if matched else None
    except (OSError, ValueError, TypeError, AttributeError):
        return False, None
    return False, None


def resolve_effort(effort: str | None, *, prompt: str, mode: str) -> str | None:
    """Resolve `effort` (including `auto`) into a concrete Claude effort level."""
    if effort is None:
        return None
    cleaned = str(effort).strip().lower()
    if not cleaned:
        return None
    if cleaned in CONCRETE_EFFORTS:
        return cleaned
    if cleaned == "auto":
        if mode in ("audit", "review") or len(prompt) >= 4000:
            return "high"
        return "medium"
    raise ValueError(f"Invalid effort {effort!r}. Expected one of: {', '.join(VALID_EFFORTS)}")


def extract_auto_scars(text: str | None) -> list[dict[str, Any]]:
    """Extract `[P0]`/`[P1]`/`[P2]` findings from Claude output into structured scar records."""
    if not text or not isinstance(text, str):
        return []
    scars: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line in text.splitlines():
        m = _SCAR_LINE_RE.match(line)
        if not m:
            continue
        severity = m.group(1).upper()
        summary = m.group(2).strip()
        key = (severity, summary)
        if key in seen:
            continue
        seen.add(key)
        scars.append(
            {
                "severity": severity,
                "summary": summary,
                "raw_line": line.strip(),
                "source": "claude-code",
            }
        )
    return scars


def _coerce_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val >= 0:
        return val
    return None


def _coerce_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    return None


def parse_claude_json_payload(stdout_text: str) -> dict[str, Any]:
    """Parse `--output-format json` payload from Claude CLI."""
    raw = (stdout_text or "").strip()
    if not raw:
        return {}
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            payload = parsed
        elif isinstance(parsed, list):
            for item in reversed(parsed):
                if isinstance(item, dict) and ("result" in item or "usage" in item):
                    payload = item
                    break
    except (ValueError, json.JSONDecodeError):
        for line in reversed(raw.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        payload = obj
                        break
                except (ValueError, json.JSONDecodeError):
                    continue
    if not isinstance(payload, dict):
        return {"result_text": raw}

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    result_text = payload.get("result")
    if result_text is None:
        result_text = payload.get("text")
    if result_text is None and isinstance(payload.get("content"), str):
        result_text = payload.get("content")

    cost = _coerce_nonneg_float(payload.get("total_cost_usd"))
    if cost is None:
        cost = _coerce_nonneg_float(payload.get("cost_usd"))

    return {
        "result_text": str(result_text) if result_text is not None else "",
        "input_tokens": _coerce_nonneg_int(usage.get("input_tokens")),
        "cache_read_input_tokens": _coerce_nonneg_int(usage.get("cache_read_input_tokens")),
        "output_tokens": _coerce_nonneg_int(usage.get("output_tokens")),
        "total_cost_usd": cost,
        "session_id": str(payload["session_id"]) if payload.get("session_id") else None,
        "duration_ms": _coerce_nonneg_int(payload.get("duration_ms")),
        "is_error": bool(payload.get("is_error", False)),
    }


def build_claude_argv(
    claude_exe: str,
    *,
    mode: str = "audit",
    model: str | None = None,
    fallback_model: str | None = None,
    effort: str | None = None,
    allowed_tools: Sequence[str] | None = None,
    disallowed_tools: Sequence[str] | None = None,
    add_dirs: Sequence[Path | str] | None = None,
    max_budget_usd: float | None = None,
    json_schema: dict[str, Any] | str | None = None,
    no_session_persistence: bool = True,
) -> list[str]:
    """Build the `claude -p` argv list (never includes the prompt)."""
    norm_mode = (mode or "audit").strip().lower()
    if norm_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(VALID_MODES)}")

    argv: list[str] = [claude_exe, "-p", "--output-format", "json"]

    if no_session_persistence:
        argv.append("--no-session-persistence")

    if model:
        argv.extend(["--model", str(model)])
    if fallback_model:
        argv.extend(["--fallback-model", str(fallback_model)])
    if effort:
        argv.extend(["--effort", str(effort)])
    if max_budget_usd is not None:
        argv.extend(["--max-budget-usd", str(max_budget_usd)])
    if json_schema is not None:
        schema_str = json.dumps(json_schema) if isinstance(json_schema, dict) else str(json_schema)
        argv.extend(["--json-schema", schema_str])
    if add_dirs:
        for d in add_dirs:
            argv.extend(["--add-dir", str(d)])

    if norm_mode in ("audit", "review"):
        merged_disallowed = list(DEFAULT_AUDIT_DISALLOWED_TOOLS)
        if disallowed_tools:
            for tool in disallowed_tools:
                t = str(tool).strip()
                if t and t not in merged_disallowed:
                    merged_disallowed.append(t)
        argv.extend(
            [
                "--permission-mode",
                "plan",
                "--disallowedTools",
                ",".join(merged_disallowed),
                "--permission-prompts",
                "none",
            ]
        )
    else:
        # challenger (scoped writable)
        argv.extend(["--permission-mode", "acceptEdits"])
        if allowed_tools:
            cleaned_allowed = [str(t).strip() for t in allowed_tools if str(t).strip()]
            if cleaned_allowed:
                argv.extend(["--allowedTools", ",".join(cleaned_allowed)])
        if disallowed_tools:
            cleaned_disallowed = [str(t).strip() for t in disallowed_tools if str(t).strip()]
            if cleaned_disallowed:
                argv.extend(["--disallowedTools", ",".join(cleaned_disallowed)])
        argv.extend(["--permission-prompts", "none"])

    return argv


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(str(tmp_path), str(target))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_meta_json(meta_target: Path | None, receipt: ClaudeRunReceipt) -> None:
    if meta_target is None:
        return
    meta_payload = asdict(receipt)
    meta_payload["completed_utc"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_text(meta_target, json.dumps(meta_payload, indent=2) + "\n")


def run_claude(
    prompt: str,
    *,
    cwd: Path | str | None = None,
    model: str | None = None,
    fallback_model: str | None = None,
    effort: str | None = None,
    mode: str = "audit",
    allowed_tools: Sequence[str] | None = None,
    disallowed_tools: Sequence[str] | None = None,
    add_dirs: Sequence[Path | str] | None = None,
    max_budget_usd: float | None = None,
    json_schema: dict[str, Any] | str | None = None,
    output_path: Path | str | None = None,
    meta_json_path: Path | str | None = None,
    timeout: int = 300,
    dry_run: bool = False,
    claude_exe: str | None = None,
    no_session_persistence: bool = True,
    policy_root: Path | None = None,
) -> ClaudeRunReceipt:
    """Execute `claude -p` with stdin piping, fail-closed modes, and atomic receipts."""
    eff_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    eff_policy_root = Path(policy_root).resolve() if policy_root is not None else eff_cwd
    norm_mode = (mode or "audit").strip().lower()
    if norm_mode not in VALID_MODES:
        return ClaudeRunReceipt(
            exit_code=1,
            error=f"Invalid mode {mode!r}. Expected one of: {', '.join(VALID_MODES)}",
            status="error",
            model=model,
            effort=effort,
            mode=norm_mode,
        )

    # Banned-models isolation (before discovery/dispatch)
    for cand_model in (model, fallback_model):
        banned, matched = _check_banned_model(cand_model, policy_root=eff_policy_root)
        if banned:
            return ClaudeRunReceipt(
                exit_code=1,
                error=f"Model {cand_model!r} is rejected by banned_models policy (matched: {matched!r}).",
                status="blocked_banned_model",
                reason=f"banned_models:{matched}",
                model=model,
                effort=effort,
                mode=norm_mode,
            )

    try:
        eff_effort = resolve_effort(effort, prompt=prompt, mode=norm_mode)
    except ValueError as exc:
        return ClaudeRunReceipt(
            exit_code=1,
            error=str(exc),
            status="error",
            model=model,
            effort=effort,
            mode=norm_mode,
        )

    discovered = discover_claude_cli(explicit=claude_exe)
    if not discovered:
        if dry_run:
            discovered = claude_exe or "claude"
        else:
            return ClaudeRunReceipt(
                exit_code=0,
                skipped=True,
                status="unavailable",
                reason="claude CLI executable not found",
                error="claude CLI executable not found",
                model=model,
                effort=eff_effort,
                mode=norm_mode,
            )

    argv = build_claude_argv(
        discovered,
        mode=norm_mode,
        model=model,
        fallback_model=fallback_model,
        effort=eff_effort,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        add_dirs=add_dirs,
        max_budget_usd=max_budget_usd,
        json_schema=json_schema,
        no_session_persistence=no_session_persistence,
    )

    if dry_run:
        return ClaudeRunReceipt(
            exit_code=0,
            result_text=json.dumps({"dry_run": True, "argv": argv}, indent=2),
            status="dry_run",
            model=model,
            effort=eff_effort,
            mode=norm_mode,
        )

    out_target = Path(output_path).resolve() if output_path is not None else None
    meta_target = (
        Path(meta_json_path).resolve()
        if meta_json_path is not None
        else (Path(f"{out_target}.meta.json") if out_target is not None else None)
    )

    t0 = time.monotonic()
    popen_kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            argv,
            input=prompt,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=str(eff_cwd),
            timeout=timeout,
            check=False,
            **popen_kwargs,
        )
    except subprocess.TimeoutExpired:
        receipt = ClaudeRunReceipt(
            exit_code=124,
            error=f"claude timed out after {timeout}s",
            status="timeout",
            output_path=None,
            meta_path=str(meta_target) if meta_target is not None else None,
            model=model,
            effort=eff_effort,
            mode=norm_mode,
        )
        _write_meta_json(meta_target, receipt)
        return receipt
    except OSError as exc:
        receipt = ClaudeRunReceipt(
            exit_code=1,
            error=f"Failed to execute claude CLI: {exc}",
            status="error",
            output_path=None,
            meta_path=str(meta_target) if meta_target is not None else None,
            model=model,
            effort=eff_effort,
            mode=norm_mode,
        )
        _write_meta_json(meta_target, receipt)
        return receipt

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    parsed = parse_claude_json_payload(proc.stdout or "")
    result_text = parsed.get("result_text")
    is_payload_error = bool(parsed.get("is_error", False))
    exit_code = int(proc.returncode)
    if exit_code == 0 and is_payload_error:
        exit_code = 1

    duration_ms = parsed.get("duration_ms")
    if duration_ms is None:
        duration_ms = elapsed_ms

    if exit_code != 0:
        err_detail = (proc.stderr or "").strip() or (result_text or "").strip() or f"claude exited with code {exit_code}"
        combined_err = f"{proc.stderr or ''}\n{result_text or ''}"
        auth_req = _detect_auth_failure(combined_err)
        receipt = ClaudeRunReceipt(
            exit_code=exit_code,
            result_text=result_text,
            error=err_detail,
            status="failed",
            output_path=None,
            meta_path=str(meta_target) if meta_target is not None else None,
            sha384=None,
            input_tokens=parsed.get("input_tokens"),
            cache_read_input_tokens=parsed.get("cache_read_input_tokens"),
            output_tokens=parsed.get("output_tokens"),
            total_cost_usd=parsed.get("total_cost_usd"),
            session_id=parsed.get("session_id"),
            duration_ms=duration_ms,
            model=model,
            effort=eff_effort,
            mode=norm_mode,
            scars=[],
            auth_required=auth_req,
            auth_hint=CLAUDE_AUTH_HINT if auth_req else None,
        )
        _write_meta_json(meta_target, receipt)
        return receipt

    final_text = result_text if isinstance(result_text, str) else ""
    digest = hashlib.sha384(final_text.encode("utf-8")).hexdigest()
    scars = extract_auto_scars(final_text)

    written_output: str | None = None
    if out_target is not None:
        _atomic_write_text(out_target, final_text)
        written_output = str(out_target)

    receipt = ClaudeRunReceipt(
        exit_code=0,
        result_text=final_text,
        error=None,
        skipped=False,
        status="completed",
        reason=None,
        output_path=written_output,
        meta_path=str(meta_target) if meta_target is not None else None,
        sha384=digest,
        input_tokens=parsed.get("input_tokens"),
        cache_read_input_tokens=parsed.get("cache_read_input_tokens"),
        output_tokens=parsed.get("output_tokens"),
        total_cost_usd=parsed.get("total_cost_usd"),
        session_id=parsed.get("session_id"),
        duration_ms=duration_ms,
        model=model,
        effort=eff_effort,
        mode=norm_mode,
        scars=scars,
    )

    _write_meta_json(meta_target, receipt)

    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for portable Claude Code runner."""
    parser = argparse.ArgumentParser(description="Portable Claude Code (`claude -p`) runner")
    parser.add_argument("--claude-exe", default=None, help="Explicit path to claude executable")
    parser.add_argument("--cwd", type=Path, default=None, help="Working directory")
    parser.add_argument("--prompt", default=None, help="Prompt string, or '-' to read from stdin")
    parser.add_argument("--prompt-stdin", action="store_true", help="Read prompt from stdin")
    parser.add_argument("--mode", default="audit", choices=VALID_MODES, help="Execution mode")
    parser.add_argument("--model", default=None, help="Model slug")
    parser.add_argument("--fallback-model", default=None, help="Fallback model slug")
    parser.add_argument("--effort", default=None, choices=VALID_EFFORTS, help="Effort level")
    parser.add_argument("--allowed-tools", default=None, help="Comma-separated allowed tools (challenger mode)")
    parser.add_argument("--disallowed-tools", default=None, help="Comma-separated disallowed tools")
    parser.add_argument("--add-dir", action="append", default=None, help="Additional directory (repeatable)")
    parser.add_argument("--max-budget-usd", type=float, default=None, help="Max USD budget")
    parser.add_argument("--json-schema", default=None, help="JSON schema string")
    parser.add_argument("-o", "--output", dest="output_path", default=None, help="Atomic output file path")
    parser.add_argument("--meta-json", dest="meta_json_path", default=None, help="Metadata receipt JSON path")
    parser.add_argument("--timeout", type=int, default=300, help="Subprocess timeout in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Preview argv without spawning claude")
    parser.add_argument(
        "--persist-session",
        action="store_true",
        help="Allow session persistence (disabled by default)",
    )
    parser.add_argument("--json", action="store_true", help="Print receipt as JSON")

    args = parser.parse_args(argv)

    prompt_text: str | None = None
    if args.prompt_stdin or args.prompt == "-":
        prompt_text = sys.stdin.read()
    elif args.prompt is not None:
        prompt_text = args.prompt

    if not prompt_text or not prompt_text.strip():
        sys.stderr.write("Error: prompt is required via --prompt, --prompt-stdin, or --prompt -\n")
        return 2

    allowed = [t.strip() for t in args.allowed_tools.split(",") if t.strip()] if args.allowed_tools else None
    disallowed = [t.strip() for t in args.disallowed_tools.split(",") if t.strip()] if args.disallowed_tools else None

    receipt = run_claude(
        prompt_text,
        cwd=args.cwd,
        model=args.model,
        fallback_model=args.fallback_model,
        effort=args.effort,
        mode=args.mode,
        allowed_tools=allowed,
        disallowed_tools=disallowed,
        add_dirs=args.add_dir,
        max_budget_usd=args.max_budget_usd,
        json_schema=args.json_schema,
        output_path=args.output_path,
        meta_json_path=args.meta_json_path,
        timeout=args.timeout,
        dry_run=bool(args.dry_run),
        claude_exe=args.claude_exe,
        no_session_persistence=not bool(args.persist_session),
    )

    if args.json:
        print(json.dumps(asdict(receipt), indent=2))
    elif receipt.result_text:
        print(receipt.result_text)
    elif receipt.error:
        sys.stderr.write(f"{receipt.error}\n")

    return receipt.exit_code


if __name__ == "__main__":
    sys.exit(main())
