"""CLI for disjoint headless Claude missions."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

COMMAND_NAME = "claude-pool"
HELP = "Run disjoint headless Claude missions"
_CLI_BINARY = "claude"
_USAGE_LINE = (
    "fractalpus claude-pool status | "
    "fractalpus claude-pool run --manifest <path> --dry-run"
)
_INSTALL_LOGIN_HINT = "npm install -g @anthropic-ai/claude-code && claude login"
_LOGIN_HINT = "claude login"


def _probe_os_memory_bytes() -> tuple[int | None, int | None]:
    """Return ``(available_bytes, total_bytes)`` using pure Python stdlib."""
    if os.name == "nt":
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = (
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            )

        try:
            status = _MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                avail = int(status.ullAvailPhys)
                total = int(status.ullTotalPhys)
                if avail > 0 and total > 0:
                    return (avail, total)
        except (OSError, AttributeError, ValueError, TypeError):
            return (None, None)
        return (None, None)

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            avail_kb: int | None = None
            total_kb: int | None = None
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
                elif line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
            return (
                avail_kb * 1024 if avail_kb is not None else None,
                total_kb * 1024 if total_kb is not None else None,
            )
        except (OSError, ValueError, IndexError):
            return (None, None)

    if hasattr(os, "sysconf"):
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            total_pages = int(os.sysconf("SC_PHYS_PAGES"))
            avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            return (avail_pages * page_size, total_pages * page_size)
        except (OSError, ValueError):
            return (None, None)
    return (None, None)


def _normalize_headroom(existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize OS CPU/RAM headroom while preserving any existing byte/concurrency fields."""
    headroom = dict(existing) if isinstance(existing, dict) else {}
    headroom["cpu_count"] = max(1, int(headroom.get("cpu_count") or os.cpu_count() or 1))
    avail_bytes = headroom.get("ram_available_bytes")
    total_bytes = headroom.get("ram_total_bytes")
    if avail_bytes is None or total_bytes is None:
        probed_avail, probed_total = _probe_os_memory_bytes()
        if avail_bytes is None and probed_avail is not None:
            avail_bytes = probed_avail
            headroom["ram_available_bytes"] = int(avail_bytes)
        if total_bytes is None and probed_total is not None:
            total_bytes = probed_total
            headroom["ram_total_bytes"] = int(total_bytes)
    headroom["ram_available_mb"] = (
        int(avail_bytes) // (1024 * 1024)
        if isinstance(avail_bytes, (int, float))
        else headroom.get("ram_available_mb")
    )
    headroom["ram_total_mb"] = (
        int(total_bytes) // (1024 * 1024)
        if isinstance(total_bytes, (int, float))
        else headroom.get("ram_total_mb")
    )
    return headroom


def _check_claude_auth_ready() -> bool:
    """Strictly offline auth check via env var or local credential file existence."""
    for env_key in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(env_key, "").strip():
            return True
    candidates: list[Path] = []
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir:
        cfg_root = Path(config_dir)
        candidates.extend([cfg_root / ".credentials.json", cfg_root / "credentials.json"])
    home = Path.home()
    candidates.extend(
        [
            home / ".claude" / ".credentials.json",
            home / ".claude" / "credentials.json",
            home / ".claude.json",
            home / ".config" / "claude" / "credentials.json",
        ]
    )
    for path in candidates:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _claude_remediation_hint(*, cli_available: bool, auth_ready: bool) -> str:
    if not cli_available:
        return _INSTALL_LOGIN_HINT
    if not auth_ready:
        return _LOGIN_HINT
    return ""


def _resolve_cli_state(raw_cli_path: str | None = None) -> tuple[bool, str | None, bool, str]:
    cli_path = str(raw_cli_path) if raw_cli_path else shutil.which(_CLI_BINARY)
    cli_available = bool(cli_path)
    auth_ready = _check_claude_auth_ready()
    hint = _claude_remediation_hint(cli_available=cli_available, auth_ready=auth_ready)
    return cli_available, cli_path, auth_ready, hint


def _format_headroom_line(headroom: dict[str, Any]) -> str:
    cpu = headroom.get("cpu_count", 1)
    avail = headroom.get("ram_available_mb")
    total = headroom.get("ram_total_mb")
    if avail is not None and total is not None:
        return f"{cpu} CPUs | RAM {avail} / {total} MB"
    return f"{cpu} CPUs | RAM unavailable"


def _print_human_status(report: dict[str, Any]) -> None:
    pool_state = "ready" if report.get("ready") else "not ready"
    cli_binary = report.get("cli_binary", _CLI_BINARY)
    cli_path = report.get("cli_path")
    cli_state = f"available ({cli_path})" if report.get("cli_available") and cli_path else "not detected"
    auth_state = "ready" if report.get("auth_ready") else "missing"
    headroom = report.get("headroom") if isinstance(report.get("headroom"), dict) else {}
    print(f"POOL: {report.get('pool', COMMAND_NAME)} | STATUS: {pool_state}")
    print(f"CLI: {cli_binary} | {cli_state}")
    print(f"AUTH: {auth_state}")
    print(f"HEADROOM: {_format_headroom_line(headroom)}")
    hint = str(report.get("remediation_hint") or "").strip()
    if hint:
        print(f"REMEDIATION: {hint}")


def _print_human_explain(report: dict[str, Any]) -> None:
    cli_binary = report.get("cli_binary", _CLI_BINARY)
    cli_path = report.get("cli_path")
    if report.get("cli_available") and cli_path:
        cli_state = f"available ({cli_path})"
    elif report.get("cli_available"):
        cli_state = "available"
    else:
        cli_state = "not detected"
    auth_state = "ready" if report.get("auth_ready") else "missing"
    print(f"WHAT: {report.get('what', '')}")
    print(f"HOW: {report.get('how', '')}")
    print(f"WHY: {report.get('why', '')}")
    print(f"CLI: {cli_binary} ({cli_state}) | AUTH: {auth_state}")
    hint = str(report.get("remediation_hint") or "").strip()
    if hint:
        print(f"REMEDIATION: {hint}")
    print(f"USAGE: {report.get('usage', _USAGE_LINE)}")


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(COMMAND_NAME, help=HELP)
    actions = parser.add_subparsers(dest="action", required=True)
    status = actions.add_parser(
        "status", help="Report local Claude CLI availability and CPU/RAM headroom"
    )
    readiness = actions.add_parser(
        "readiness", help="Alias for status: report Claude pool readiness and CPU/RAM headroom"
    )
    explain = actions.add_parser(
        "explain", help="Explain claude-pool invariants, fencing, and Auto-Scar compilation"
    )
    run = actions.add_parser(
        "run",
        help="Dispatch a JSON manifest",
        description=(
            'Supply a JSON list or {"missions": [...]}. Each entry needs slot (or alias id / '
            'mission_id), mode, and prompt. cwd defaults to ".". Writable challenger missions also '
            "need owned_globs. Relative cwd and output_path use the current directory."
        ),
    )
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate without dispatching or writing receipts",
    )
    audit = actions.add_parser("audit-pr", help="Audit the branch diff in a read-only pass")
    audit.add_argument("--cwd", type=Path, required=True)
    audit.add_argument("--base", default="origin/main")
    audit.add_argument("--effort", default="medium")
    for action in (status, readiness, explain, run, audit):
        action.add_argument("--json", action="store_true")
        action.set_defaults(func=cmd_claude_pool)
    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    from fractalpus.claude_pool import (
        ClaudeMissionSpec,
        claude_pool_explain,
        claude_pool_status,
        run_claude_pool,
    )
    from fractalpus.claude_pool.dispatcher import parse_mission_spec

    if args.action in ("status", "readiness"):
        from fractalpus.smartscripts.s2_providers.claude_code import ClaudeCodeProvider

        provider = ClaudeCodeProvider()
        report = claude_pool_status()
        cli_available, cli_path, auth_ready, hint = _resolve_cli_state(report.get("claude_cli"))
        headroom = _normalize_headroom(report.get("headroom"))
        report["pool"] = COMMAND_NAME
        report["cli_binary"] = _CLI_BINARY
        report["cli_path"] = cli_path
        report["cli_available"] = cli_available
        report["auth_ready"] = auth_ready
        report["ready"] = bool(cli_available and auth_ready)
        report["headroom"] = headroom
        report["remediation_hint"] = hint
        report["s2_provider"] = {
            "provider_id": provider.provider_id,
            "available": provider.is_available(cwd=Path.cwd()),
        }
        return report

    if args.action == "explain":
        from fractalpus.smartscripts.s2_providers.claude_code import ClaudeCodeProvider

        provider = ClaudeCodeProvider()
        report = claude_pool_explain()
        status_snapshot = claude_pool_status()
        cli_available, cli_path, auth_ready, hint = _resolve_cli_state(
            status_snapshot.get("claude_cli")
        )
        report["pool"] = COMMAND_NAME
        report["cli_binary"] = _CLI_BINARY
        report["cli_available"] = cli_available
        report["cli_path"] = cli_path
        report["auth_ready"] = auth_ready
        report["remediation_hint"] = hint
        report["usage"] = _USAGE_LINE
        report["s2_provider"] = {
            "provider_id": provider.provider_id,
            "available": provider.is_available(cwd=Path.cwd()),
        }
        return report

    if args.action == "audit-pr":
        from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

        if not re.fullmatch(r"\w[\w./-]*", args.base) or ".." in args.base:
            raise ValueError("Invalid base ref")
        base = subprocess.run(
            ["git", "merge-base", args.base, "HEAD"],
            check=False,
            cwd=args.cwd,
            capture_output=True,
            **headless_subprocess_kwargs(),
        )
        if base.returncode:
            raise ValueError(f"No merge base for {args.base} and HEAD in {args.cwd}")
        audit = ClaudeMissionSpec(
            slot="audit-pr",
            mode="audit",
            cwd=".",
            effort=args.effort,
            prompt=(
                f"Run git diff {args.base}...HEAD -- and audit the PR for correctness, "
                "regressions and missing tests. Cite exact file:line evidence. "
                "Report a failed diff explicitly."
            ),
        )
        return run_claude_pool([audit], repo_root=args.cwd)

    data = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        data = {"missions": data}
    if not isinstance(data, dict) or not isinstance(data.get("missions"), list):
        raise TypeError("Expected a JSON array of missions or an object with a missions array")
    return run_claude_pool(
        [parse_mission_spec(m, index=i) for i, m in enumerate(data["missions"])],
        repo_root=Path.cwd(),
        dry_run=args.dry_run,
        requested_concurrency=data.get("max_concurrency"),
    )


def cmd_claude_pool(args: argparse.Namespace) -> int:
    try:
        report = _dispatch(args)
    except (OSError, ValueError, TypeError) as exc:
        report = {"ok": False, "error": str(exc)}
    if args.action in ("status", "readiness") and not args.json and report.get("ok"):
        _print_human_status(report)
    elif args.action == "explain" and not args.json and report.get("ok"):
        _print_human_explain(report)
    elif args.json or "missions" not in report:
        print(json.dumps(report, indent=None if args.json else 2))
    else:
        for item in report["missions"]:
            state = "planned" if report["dry_run"] else "completed"
            print(f"{item['slot']}  {item.get('error', state)}  {item.get('output_path', '')}")
    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="claude-pool",
    help="Run disjoint headless Claude missions",
    register_parser=register_parser,
    handler=cmd_claude_pool,
    group="orchestration",
)
