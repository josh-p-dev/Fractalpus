"""Cellular CLI command: ``fractalpus doctor-fastpath``."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.doctor_cells.fast_doctor_noprofile import (
    DEFAULT_PROBE_TIMEOUT_S,
    DEFAULT_PROBE_TTL_S,
    ProbeTTLCache,
    audit_powershell_commands,
    probe_astra_coverage,
    probe_compiled_code_guards,
    run_probes_parallel,
)

_PROCESS_CACHE = ProbeTTLCache()


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "doctor-fastpath",
        help="Run bounded fast-path doctor probes and optional PowerShell flag audit.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root path (default: current directory).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_PROBE_TIMEOUT_S,
        help=f"Per-probe timeout in seconds (default: {DEFAULT_PROBE_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--ttl",
        type=float,
        default=DEFAULT_PROBE_TTL_S,
        help=f"Probe cache TTL in seconds (default: {DEFAULT_PROBE_TTL_S}).",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass the TTL cache and re-run probes.",
    )
    parser.add_argument(
        "--audit-cmd",
        action="append",
        default=[],
        help="Command line to audit for PowerShell -NoProfile/-NonInteractive flags (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _parse_audit_commands(raw_cmds: list[str]) -> list[list[str]]:
    parsed: list[list[str]] = []
    for raw in raw_cmds:
        try:
            tokens = shlex.split(str(raw), posix=False)
        except ValueError:
            tokens = str(raw).split()
        if tokens:
            parsed.append(tokens)
    return parsed


def cmd_doctor_fastpath(args: argparse.Namespace) -> int:
    repo_root = Path(getattr(args, "repo", ".")).resolve()
    timeout_s = float(getattr(args, "timeout", DEFAULT_PROBE_TIMEOUT_S))
    ttl_s = float(getattr(args, "ttl", DEFAULT_PROBE_TTL_S))
    force_refresh = bool(getattr(args, "force_refresh", False))
    raw_audit_cmds = list(getattr(args, "audit_cmd", []) or [])
    as_json = bool(getattr(args, "json", False))

    report = run_probes_parallel(
        [
            (
                "compiled_code_guards",
                lambda: probe_compiled_code_guards(
                    repo_root,
                    timeout_s=timeout_s,
                    cache=_PROCESS_CACHE,
                    ttl_s=ttl_s,
                    force_refresh=force_refresh,
                ),
            ),
            (
                "astra_coverage",
                lambda: probe_astra_coverage(
                    repo_root,
                    timeout_s=timeout_s,
                    cache=_PROCESS_CACHE,
                    ttl_s=ttl_s,
                    force_refresh=force_refresh,
                ),
            ),
        ],
        timeout_s=timeout_s,
        ttl_s=ttl_s,
        force_refresh=force_refresh,
    )

    ok = bool(report["ok"])
    if raw_audit_cmds:
        audit_result = audit_powershell_commands(_parse_audit_commands(raw_audit_cmds))
        report["powershell_audit"] = audit_result
        ok = ok and bool(audit_result["ok"])
    report["ok"] = ok

    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        status_label = "OK" if ok else "FAIL"
        print(
            f"doctor-fastpath: {status_label} "
            f"(workers={report['worker_count']}, elapsed_ms={report['elapsed_ms']})"
        )
        for probe in report["probes"]:
            print(
                f"  - {probe['name']}: {probe['status']} "
                f"(cached={probe['cached']}, timed_out={probe['timed_out']}, "
                f"duration_ms={probe['duration_ms']})"
            )
        if "powershell_audit" in report:
            audit = report["powershell_audit"]
            print(
                f"  - powershell_audit: ok={audit['ok']} "
                f"(ps={audit['powershell_commands']}, "
                f"compliant={audit['compliant']}, "
                f"violations={len(audit['violations'])})"
            )

    return 0 if ok else 1


COMMAND_SPEC = CommandSpec(
    name="doctor-fastpath",
    help="Run bounded fast-path doctor probes and optional PowerShell flag audit.",
    register_parser=register_parser,
    handler=cmd_doctor_fastpath,
    group="core",
)
