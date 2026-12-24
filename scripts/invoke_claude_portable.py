"""Portable cross-harness dispatcher for scoped Claude Code CLI invocations.

Project-agnostic (zero hardcoded repository paths or domain strings):
  1. Auto-discovers `claude` (`--claude-exe` -> `CLAUDE_CLI_PATH` -> `shutil.which("claude")`).
  2. Never reads `sys.stdin` implicitly unless `--prompt-stdin` or `--prompt -` is passed
     (prevents non-interactive shell hangs).
  3. Enforces project-declared `forbidden_path_patterns` via `config_loader.resolve_forbidden_patterns`.
  4. Writes `--output` to a sibling temp file and publishes atomically via `os.replace` ONLY
     after `exit_code == 0` so failed/timed-out runs never overwrite clean reports.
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
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

_THIS_DIR = Path(__file__).resolve().parent
_DEFAULT_POLICY_ROOT = _THIS_DIR.parent

try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
    )
except ImportError:  # pragma: no cover - script-mode import fallback
    _loader_spec = _importlib_util.spec_from_file_location("_sibling_loader", _THIS_DIR / "_sibling_loader.py")
    if _loader_spec is None or _loader_spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {_THIS_DIR}")
    _loader_mod = _importlib_util.module_from_spec(_loader_spec)
    sys.modules.setdefault("_sibling_loader", _loader_mod)
    _loader_spec.loader.exec_module(_loader_mod)
    _load_sibling_module = _loader_mod.load_sibling_module

config_loader = _load_sibling_module("config_loader")

DEFAULT_MODEL = "claude-sonnet-4-5"
DEFAULT_TIMEOUT_S = 600


@dataclass(frozen=True)
class ClaudeReviewReceipt:
    model: str
    effort: str | None
    claude_exe: str
    cwd: str
    exit_code: int
    elapsed_s: float
    session_id: str | None
    result_text: str | None
    total_cost_usd: float | None
    usage: dict[str, Any] | None
    output_path: str | None
    output_bytes: int
    output_sha256: str | None
    argv: list[str]
    error: str | None = None
    dry_run: bool = False


def load_forbidden_patterns(cwd: Path, *, policy_root: Path | None = None) -> list[re.Pattern[str]]:
    eff_policy_root = (policy_root or _DEFAULT_POLICY_ROOT).resolve()
    return config_loader.resolve_forbidden_patterns(eff_policy_root)


def validate_forbidden(text: str, paths: Sequence[Path], patterns: Sequence[re.Pattern[str]]) -> None:
    for pat in patterns:
        if text and pat.search(text):
            raise ValueError(f"Refusing Claude dispatch: prompt matches forbidden pattern `{pat.pattern}`.")
        for p in paths:
            if pat.search(str(p)):
                raise ValueError(f"Refusing Claude dispatch: path `{p}` matches forbidden pattern `{pat.pattern}`.")


def discover_claude_exe(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise FileNotFoundError(f"Explicit --claude-exe not found: {explicit}")
    env_p = os.environ.get("CLAUDE_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    if which_p := shutil.which("claude"):
        return Path(which_p)
    raise FileNotFoundError("Could not locate claude executable via --claude-exe, CLAUDE_CLI_PATH, or PATH.")


def build_claude_argv(
    *,
    claude_exe: Path,
    prompt: str,
    model: str,
    effort: str | None = None,
    allowed_tools: str | None = None,
    max_turns: int | None = None,
) -> list[str]:
    argv = [
        str(claude_exe),
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        model,
    ]
    if effort:
        argv.extend(["--effort", effort])
    if allowed_tools:
        argv.extend(["--allowedTools", allowed_tools])
    if max_turns is not None:
        argv.extend(["--max-turns", str(max_turns)])
    return argv


def _load_prompt(args: argparse.Namespace) -> str:
    sources = sum(
        bool(x)
        for x in (
            args.prompt is not None and args.prompt != "-",
            args.prompt_file is not None,
            args.prompt_stdin or args.prompt == "-",
        )
    )
    if sources > 1:
        raise ValueError("Specify at most one of --prompt, --prompt-file, or --prompt-stdin / '--prompt -'.")
    if args.prompt_file is not None:
        return args.prompt_file.read_text(encoding="utf-8")
    if args.prompt_stdin or args.prompt == "-":
        return sys.stdin.read()
    return args.prompt or ""


def _parse_claude_json_output(stdout_text: str) -> tuple[str | None, str | None, float | None, dict[str, Any] | None]:
    """Parse Claude Code JSON output cleanly, falling back to raw stdout if non-JSON."""
    stripped = (stdout_text or "").strip()
    if not stripped:
        return None, None, None, None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped, None, None, None

    if not isinstance(payload, dict):
        return stripped, None, None, None

    raw_result = payload.get("result")
    result_text = raw_result if isinstance(raw_result, str) else (json.dumps(raw_result) if raw_result is not None else stripped)
    raw_session = payload.get("session_id")
    session_id = str(raw_session) if raw_session is not None else None
    raw_cost = payload.get("total_cost_usd")
    total_cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) else None
    raw_usage = payload.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else None
    return result_text, session_id, total_cost_usd, usage


def _atomic_write_output(output_path: Path, content: str) -> tuple[int, str]:
    """Write content to a sibling temp file and atomically replace output_path."""
    raw = content.encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{output_path.name}.", suffix=".tmp", dir=str(output_path.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(str(tmp_path), str(output_path))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return len(raw), hashlib.sha256(raw).hexdigest()


def run_claude(
    *,
    prompt: str,
    cwd: Path,
    model: str = DEFAULT_MODEL,
    effort: str | None = None,
    allowed_tools: str | None = None,
    max_turns: int | None = None,
    claude_exe: str | None = None,
    output_path: Path | None = None,
    timeout: int = DEFAULT_TIMEOUT_S,
    dry_run: bool = False,
    policy_root: Path | None = None,
) -> ClaudeReviewReceipt:
    eff_cwd = cwd.resolve()
    eff_policy_root = (policy_root or _DEFAULT_POLICY_ROOT).resolve()

    paths_to_check: list[Path] = [eff_cwd]
    if output_path is not None:
        paths_to_check.append(output_path.resolve())
    patterns = load_forbidden_patterns(eff_cwd, policy_root=eff_policy_root)
    validate_forbidden(prompt, paths_to_check, patterns)

    if dry_run:
        try:
            exe_path = discover_claude_exe(claude_exe)
        except FileNotFoundError:
            exe_path = Path(claude_exe or "claude")
    else:
        exe_path = discover_claude_exe(claude_exe)

    argv = build_claude_argv(
        claude_exe=exe_path,
        prompt=prompt,
        model=model,
        effort=effort,
        allowed_tools=allowed_tools,
        max_turns=max_turns,
    )

    if dry_run:
        return ClaudeReviewReceipt(
            model=model,
            effort=effort,
            claude_exe=str(exe_path),
            cwd=str(eff_cwd),
            exit_code=0,
            elapsed_s=0.0,
            session_id=None,
            result_text=None,
            total_cost_usd=None,
            usage=None,
            output_path=str(output_path) if output_path is not None else None,
            output_bytes=0,
            output_sha256=None,
            argv=argv,
            error=None,
            dry_run=True,
        )

    t0 = time.monotonic()
    exit_code = 1
    stdout_text = ""
    stderr_text = ""
    error_msg: str | None = None

    try:
        proc = subprocess.run(
            argv,
            cwd=str(eff_cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        exit_code = proc.returncode
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
        if exit_code != 0:
            error_msg = stderr_text.strip() or f"claude exited with code {exit_code}"
    except subprocess.TimeoutExpired:
        exit_code = 124
        error_msg = f"claude timed out after {timeout}s"
    except OSError as exc:
        exit_code = 127
        error_msg = f"Failed to execute claude: {exc}"

    elapsed_s = round(time.monotonic() - t0, 3)
    result_text, session_id, total_cost_usd, usage = _parse_claude_json_output(stdout_text)

    output_bytes = 0
    output_sha256: str | None = None
    if exit_code == 0 and output_path is not None:
        publish_text = result_text if result_text is not None else stdout_text
        output_bytes, output_sha256 = _atomic_write_output(output_path, publish_text)

    return ClaudeReviewReceipt(
        model=model,
        effort=effort,
        claude_exe=str(exe_path),
        cwd=str(eff_cwd),
        exit_code=exit_code,
        elapsed_s=elapsed_s,
        session_id=session_id,
        result_text=result_text,
        total_cost_usd=total_cost_usd,
        usage=usage,
        output_path=str(output_path) if output_path is not None else None,
        output_bytes=output_bytes,
        output_sha256=output_sha256,
        argv=argv,
        error=error_msg,
        dry_run=False,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Portable non-interactive Claude Code CLI dispatcher.")
    parser.add_argument("--json", action="store_true", help="Emit ClaudeReviewReceipt as JSON to stdout.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and build argv without executing claude.")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory for claude.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Claude model (default: {DEFAULT_MODEL}).")
    parser.add_argument("--effort", default=None, help="Optional effort level passed via --effort.")
    parser.add_argument(
        "--allowed-tools",
        "--allowedTools",
        dest="allowed_tools",
        default=None,
        help="Optional comma/space-separated allowed tools passed via --allowedTools.",
    )
    parser.add_argument("--max-turns", type=int, default=None, help="Optional max turns passed via --max-turns.")
    parser.add_argument("--claude-exe", default=None, help="Explicit path to claude executable.")
    parser.add_argument("--prompt", default=None, help="Prompt string, or '-' to read from stdin.")
    parser.add_argument("--prompt-file", type=Path, default=None, help="Path to UTF-8 prompt file.")
    parser.add_argument("--prompt-stdin", action="store_true", help="Read prompt from stdin.")
    parser.add_argument("--output", type=Path, default=None, help="Atomically publish result to this path on exit 0.")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help=f"Timeout in seconds (default: {DEFAULT_TIMEOUT_S}).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    prompt = _load_prompt(args)
    if not prompt:
        parser.error("A non-empty prompt is required via --prompt, --prompt-file, or --prompt-stdin.")

    receipt = run_claude(
        prompt=prompt,
        cwd=args.cwd,
        model=args.model,
        effort=args.effort,
        allowed_tools=args.allowed_tools,
        max_turns=args.max_turns,
        claude_exe=args.claude_exe,
        output_path=args.output,
        timeout=args.timeout,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(asdict(receipt), indent=2))
    elif receipt.result_text:
        print(receipt.result_text)
    elif receipt.error:
        print(receipt.error, file=sys.stderr)

    return receipt.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
