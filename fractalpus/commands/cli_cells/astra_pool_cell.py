"""Drop-in CLI cell for Cross-Harness Astra Peer Sniper Pool v2.

Exposes ``fractalpus astra-pool`` v2 subcommands (``audit``, ``classify``,
``verify-scars``, ``status``) via ``cli_cells`` auto-discovery and passthrough
dispatch without colliding with v1 ``run`` / ``audit-pr`` subcommands.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.astra_pool_v2 import (
    AstraPoolV2,
    classify_diff_risk,
    collect_git_diff,
    verify_astra_findings,
)

PRIORITY = 90
_POOL_NAME = "astra-pool"
_CLI_BINARY = "codex"
_INSTALL_LOGIN_HINT = "npm install -g @openai/codex && codex login"
_LOGIN_HINT = "codex login"
_USAGE_LINE = (
    "fractalpus astra-pool status | "
    "fractalpus astra-pool audit --pr <#N> --dry-run"
)
_V2_ACTIONS = frozenset({"audit", "classify", "verify-scars", "status", "readiness", "explain"})
_ALL_V2_ACTIONS = frozenset({"audit", "classify", "verify-scars", "status", "readiness", "explain"})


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


def _probe_os_memory_bytes() -> tuple[int | None, int | None]:
    """Return ``(available_bytes, total_bytes)`` using pure Python stdlib."""
    if os.name == "nt":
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


def _collect_os_headroom() -> dict[str, Any]:
    cpu_count = max(1, int(os.cpu_count() or 1))
    avail_bytes, total_bytes = _probe_os_memory_bytes()
    return {
        "cpu_count": cpu_count,
        "ram_available_mb": avail_bytes // (1024 * 1024) if avail_bytes is not None else None,
        "ram_total_mb": total_bytes // (1024 * 1024) if total_bytes is not None else None,
    }


def _check_codex_auth_ready() -> bool:
    """Strictly offline auth check via env var or local credential file existence."""
    for env_key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        if os.environ.get(env_key, "").strip():
            return True
    candidates: list[Path] = []
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    if codex_home:
        candidates.append(Path(codex_home) / "auth.json")
    home = Path.home()
    candidates.extend(
        [
            home / ".codex" / "auth.json",
            home / ".config" / "codex" / "auth.json",
        ]
    )
    for path in candidates:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _codex_remediation_hint(*, cli_available: bool, auth_ready: bool) -> str:
    if not cli_available:
        return _INSTALL_LOGIN_HINT
    if not auth_ready:
        return _LOGIN_HINT
    return ""


def _resolve_cli_state(raw_cli_path: str | None = None) -> tuple[bool, str | None, bool, str]:
    cli_path = str(raw_cli_path) if raw_cli_path else shutil.which(_CLI_BINARY)
    cli_available = bool(cli_path)
    auth_ready = _check_codex_auth_ready()
    hint = _codex_remediation_hint(cli_available=cli_available, auth_ready=auth_ready)
    return cli_available, cli_path, auth_ready, hint


def _format_human_status(payload: dict[str, Any]) -> str:
    pool_state = "ready" if payload.get("ready") else "not ready"
    cli_binary = payload.get("cli_binary", _CLI_BINARY)
    cli_path = payload.get("cli_path")
    cli_state = f"available ({cli_path})" if payload.get("cli_available") and cli_path else "not detected"
    auth_state = "ready" if payload.get("auth_ready") else "missing"
    headroom = payload.get("headroom") if isinstance(payload.get("headroom"), dict) else {}
    cpu = headroom.get("cpu_count", 1)
    avail = headroom.get("ram_available_mb")
    total = headroom.get("ram_total_mb")
    ram_text = f"RAM {avail} / {total} MB" if avail is not None and total is not None else "RAM unavailable"
    lines = [
        f"POOL: {payload.get('pool', _POOL_NAME)} | STATUS: {pool_state}",
        f"CLI: {cli_binary} | {cli_state}",
        f"AUTH: {auth_state}",
        f"HEADROOM: {cpu} CPUs | {ram_text}",
    ]
    hint = str(payload.get("remediation_hint") or "").strip()
    if hint:
        lines.append(f"REMEDIATION: {hint}")
    return "\n".join(lines)


def _format_human_explain(payload: dict[str, Any]) -> str:
    cli_binary = payload.get("cli_binary", _CLI_BINARY)
    cli_path = payload.get("cli_path")
    if payload.get("cli_available") and cli_path:
        cli_state = f"available ({cli_path})"
    elif payload.get("cli_available"):
        cli_state = "available"
    else:
        cli_state = "not detected"
    auth_state = "ready" if payload.get("auth_ready") else "missing"
    lines = [
        f"WHAT: {payload.get('what', '')}",
        f"HOW: {payload.get('how', '')}",
        f"WHY: {payload.get('why', '')}",
        f"CLI: {cli_binary} ({cli_state}) | AUTH: {auth_state}",
    ]
    hint = str(payload.get("remediation_hint") or "").strip()
    if hint:
        lines.append(f"REMEDIATION: {hint}")
    lines.append(f"USAGE: {payload.get('usage', _USAGE_LINE)}")
    return "\n".join(lines)


def _build_explain_payload(pool: AstraPoolV2) -> dict[str, Any]:
    raw_status = pool.status()
    cli_available, cli_path, auth_ready, hint = _resolve_cli_state(raw_status.get("codex_exe"))
    return {
        "ok": True,
        "pool": _POOL_NAME,
        "command": _POOL_NAME,
        "what": (
            "Runs risk-gated, 1-pass-capped cross-harness Codex (Astra) peer sniper "
            "audits on git diffs and verifies findings into witness scars."
        ),
        "how": (
            "Classifies diff semantic risk before invoking Codex, enforces a persisted "
            "1-pass-per-PR ledger to prevent churn, schedules parallel batches under OS "
            "headroom with zero invented caps, and degrades gracefully when Codex is absent."
        ),
        "why": (
            "Provides independent cross-family PR red-teaming with receipt-verified "
            "evidence while skipping low-risk/doc-only churn."
        ),
        "cli_binary": _CLI_BINARY,
        "cli_available": cli_available,
        "cli_path": cli_path,
        "auth_ready": auth_ready,
        "remediation_hint": hint,
        "usage": _USAGE_LINE,
    }


def _build_status_payload(pool: AstraPoolV2) -> dict[str, Any]:
    payload = pool.status()
    cli_available, cli_path, auth_ready, hint = _resolve_cli_state(payload.get("codex_exe"))
    payload["pool"] = _POOL_NAME
    payload["cli_binary"] = _CLI_BINARY
    payload["cli_path"] = cli_path
    payload["cli_available"] = cli_available
    payload["auth_ready"] = auth_ready
    payload["ready"] = bool(cli_available and auth_ready)
    payload["headroom"] = _collect_os_headroom()
    payload["remediation_hint"] = hint
    return payload


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def _add_v2_subcommands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="astra_pool_action", required=True)

    p_audit = sub.add_parser(
        "audit",
        help="Run a risk-gated, 1-pass-capped Astra peer sniper audit on a git diff.",
    )
    p_audit.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_audit.add_argument("--pr", dest="pr_id", default="#0", help="PR identifier for 1-pass ledger (e.g. #4483).")
    p_audit.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    p_audit.add_argument("--diff-ref", dest="diff_ref", default=None, help="Explicit git diff ref/range (e.g. HEAD~1..HEAD).")
    p_audit.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan and classify without invoking Codex.")
    p_audit.add_argument("--force", action="store_true", help="Bypass 1-pass-per-PR cap (testing/override).")
    p_audit.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_audit.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    p_audit.set_defaults(func=cmd_astra_pool_v2)

    p_classify = sub.add_parser(
        "classify",
        help="Classify a git diff's semantic risk without invoking Codex.",
    )
    p_classify.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_classify.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    p_classify.add_argument("--diff-ref", dest="diff_ref", default=None, help="Explicit git diff ref/range.")
    p_classify.add_argument("--json", action="store_true", help="Emit structured JSON assessment.")
    p_classify.set_defaults(func=cmd_astra_pool_v2)

    p_verify = sub.add_parser(
        "verify-scars",
        help="Verify candidate Astra findings JSON into receipt-verified witness scars.",
    )
    p_verify.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_verify.add_argument("--findings", required=True, help="Path to JSON file containing candidate findings list.")
    p_verify.add_argument("--json", action="store_true", help="Emit structured JSON verification result.")
    p_verify.set_defaults(func=cmd_astra_pool_v2)

    p_status = sub.add_parser(
        "status",
        help="Report Astra Peer Sniper Pool v2 status, Codex availability, and 1-pass ledger.",
    )
    p_status.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_status.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_status.add_argument("--json", action="store_true", help="Emit structured JSON status.")
    p_status.set_defaults(func=cmd_astra_pool_v2)

    p_readiness = sub.add_parser(
        "readiness",
        help="Alias for status: report Astra pool readiness, Codex auth, and OS headroom.",
    )
    p_readiness.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_readiness.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_readiness.add_argument("--json", action="store_true", help="Emit structured JSON readiness.")
    p_readiness.set_defaults(func=cmd_astra_pool_v2)

    p_explain = sub.add_parser(
        "explain",
        help="Explain astra-pool invariants, risk gating, 1-pass ledger, and witness scars.",
    )
    p_explain.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_explain.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_explain.add_argument("--json", action="store_true", help="Emit structured JSON explanation.")
    p_explain.set_defaults(func=cmd_astra_pool_v2)


def _build_standalone_parser(prog: str = "fractalpus astra-pool") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Cross-Harness Astra Peer Sniper Pool v2.",
    )
    _add_v2_subcommands(parser)
    return parser


def cmd_astra_pool_v2(args: argparse.Namespace) -> int:
    action = str(getattr(args, "astra_pool_action", "") or "").strip()
    repo_root = Path(getattr(args, "repo", ".") or ".").resolve()

    try:
        if action == "classify":
            files, diff_text, head_sha = collect_git_diff(
                repo_root,
                base=getattr(args, "base", "origin/main"),
                diff_ref=getattr(args, "diff_ref", None),
            )
            assessment = classify_diff_risk(files, diff_text, repo_root=repo_root)
            payload = {
                "ok": True,
                "head_sha": head_sha,
                **assessment.to_dict(),
            }
            _emit(
                args,
                payload,
                f"astra-pool classify band={assessment.band} score={assessment.score:.2f} "
                f"should_audit={assessment.should_audit} engine={assessment.engine}",
            )
            return 0

        if action == "audit":
            pool = AstraPoolV2(repo_root, ledger_path=getattr(args, "ledger", None))
            receipt = pool.audit_pr(
                pr_id=getattr(args, "pr_id", "#0"),
                base=getattr(args, "base", "origin/main"),
                diff_ref=getattr(args, "diff_ref", None),
                dry_run=bool(getattr(args, "dry_run", False)),
                force=bool(getattr(args, "force", False)),
            )
            payload = {"ok": True, **receipt.to_dict()}
            _emit(
                args,
                payload,
                f"astra-pool audit pr={receipt.pr_id} status={receipt.status} "
                f"band={receipt.diff_risk.band} verified_scars={len(receipt.verified_scars)} "
                f"unverified={len(receipt.unverified_findings)}",
            )
            return 0

        if action == "verify-scars":
            findings_path = Path(args.findings).resolve()
            raw = json.loads(findings_path.read_text(encoding="utf-8-sig"))
            findings_list = raw.get("findings", raw) if isinstance(raw, dict) else raw
            if not isinstance(findings_list, list):
                raise ValueError("Expected a JSON list of findings or {'findings': [...]}")
            result = verify_astra_findings(findings_list, repo_root=repo_root)
            payload = {"ok": True, **result.to_dict()}
            _emit(
                args,
                payload,
                f"astra-pool verify-scars verified={len(result.verified_scars)} "
                f"unverified={len(result.unverified_findings)}",
            )
            return 0

        if action in ("status", "readiness"):
            pool = AstraPoolV2(repo_root, ledger_path=getattr(args, "ledger", None))
            payload = _build_status_payload(pool)
            _emit(args, payload, _format_human_status(payload))
            return 0

        if action == "explain":
            pool = AstraPoolV2(repo_root, ledger_path=getattr(args, "ledger", None))
            payload = _build_explain_payload(pool)
            _emit(args, payload, _format_human_explain(payload))
            return 0

        raise ValueError(f"Unknown astra-pool action: {action!r}")
    except (OSError, ValueError, TypeError) as exc:
        err_payload = {"ok": False, "action": action, "error": str(exc)}
        _emit(args, err_payload, f"error: {exc}")
        return 1


def passthrough_dispatch(raw_argv: Sequence[str]) -> int | None:
    """Intercept ``fractalpus astra-pool <v2 action>`` and ``astra-pool-v2``."""
    if not raw_argv:
        return None
    lead = raw_argv[0]
    rest = list(raw_argv[1:])
    if lead == "astra-pool":
        if not rest or rest[0] not in _V2_ACTIONS:
            return None
        parser = _build_standalone_parser(prog="fractalpus astra-pool")
        args = parser.parse_args(rest)
        return int(cmd_astra_pool_v2(args))
    if lead == "astra-pool-v2":
        parser = _build_standalone_parser(prog="fractalpus astra-pool-v2")
        args = parser.parse_args(rest)
        return int(cmd_astra_pool_v2(args))
    return None


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    cmd_name = "astra-pool-v2" if "astra-pool" in skip else "astra-pool"
    if cmd_name in skip:
        return set()
    parser = subparsers.add_parser(
        cmd_name,
        help="Cross-Harness Astra Peer Sniper Pool v2 (risk-gated, 1-pass-capped, witness-verified).",
    )
    _add_v2_subcommands(parser)
    return {cmd_name}


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_astra_pool_v2",
    "passthrough_dispatch",
    "register_parser",
)
