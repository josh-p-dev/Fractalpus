"""Cellular CLI command: ``fractalpus depot-parity``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.bridges.ssdepot_v021_bridge import probe_depot_capabilities
from fractalpus.bridges.ssdepot_v030_optimizer import (
    probe_optimizer_replay_capabilities,
)
from fractalpus.bridges.ssdepot_v030_studio import probe_studio_capability
from fractalpus.bridges.ssdepot_v040_adapter import probe_v040_capabilities
from fractalpus.commands import CommandSpec


def collect_depot_parity_report() -> dict[str, Any]:
    """Collect unified ``smartscript-depot`` v0.4.0 parity and bridge status."""
    v040 = probe_v040_capabilities()
    v021 = probe_depot_capabilities()
    v030_opt = probe_optimizer_replay_capabilities()
    v030_studio = probe_studio_capability()

    calls_ssdepot = bool(v040.get("calls_ssdepot", False))
    symbols = dict(v040.get("symbols") or {})
    subpackages = dict(v040.get("subpackages") or {})
    symbols_present = sum(1 for v in symbols.values() if v)
    subpackages_present = sum(1 for v in subpackages.values() if v)

    return {
        "installed": bool(v040.get("installed", False)),
        "version": v040.get("version"),
        "calls_ssdepot": calls_ssdepot,
        "CALLS_SSDEPOT": calls_ssdepot,
        "symbol_parity": {
            "present": symbols_present,
            "total": len(symbols),
            "all_present": bool(symbols) and symbols_present == len(symbols),
            "symbols": symbols,
        },
        "subpackage_parity": {
            "present": subpackages_present,
            "total": len(subpackages),
            "all_present": bool(subpackages) and subpackages_present == len(subpackages),
            "subpackages": subpackages,
        },
        "bridges": {
            "v021": {
                "installed": bool(v021.get("installed", False)),
                "ok": bool(v021.get("ok", False)),
                "v020_unlocked": bool(v021.get("v020_unlocked", False)),
                "v021_unlocked": bool(v021.get("v021_unlocked", False)),
            },
            "v030_optimizer": {
                "installed": bool(v030_opt.get("installed", False)),
                "available": bool(v030_opt.get("available", False)),
                "ok": bool(v030_opt.get("ok", False)),
            },
            "v030_studio": {
                "installed": bool(v030_studio.get("installed", False)),
                "available": bool(v030_studio.get("available", False)),
                "ok": bool(v030_studio.get("ok", False)),
            },
        },
        "missing_hint": v040.get("missing_hint", ""),
    }


def _format_human(report: dict[str, Any]) -> str:
    lines = [
        (
            f"depot-parity: installed={report['installed']} version={report['version'] or 'unknown'} "
            f"CALLS_SSDEPOT={report['CALLS_SSDEPOT']}"
        ),
        (
            f"symbols: {report['symbol_parity']['present']}/{report['symbol_parity']['total']} "
            f"(all_present={report['symbol_parity']['all_present']})"
        ),
        (
            f"subpackages: {report['subpackage_parity']['present']}/{report['subpackage_parity']['total']} "
            f"(all_present={report['subpackage_parity']['all_present']})"
        ),
    ]
    for name, info in sorted(report.get("bridges", {}).items()):
        lines.append(f"bridge[{name}]: {json.dumps(info, sort_keys=True)}")
    if report.get("missing_hint"):
        lines.append(f"hint: {report['missing_hint']}")
    return "\n".join(lines)


def cmd_depot_parity(args: argparse.Namespace) -> int:
    report = collect_depot_parity_report()
    if bool(getattr(args, "json", False)):
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(report))
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_parity = subparsers.add_parser(
        "depot-parity",
        help="Report smartscript-depot v0.4.0 availability, symbol parity, and bridge status.",
    )
    p_parity.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    p_parity.set_defaults(func=cmd_depot_parity)
    return p_parity


COMMAND_SPEC = CommandSpec(
    name="depot-parity",
    help="Report smartscript-depot v0.4.0 availability, symbol parity, and bridge status.",
    register_parser=register_parser,
    handler=cmd_depot_parity,
    group="lab",
)
