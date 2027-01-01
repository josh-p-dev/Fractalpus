# cli-only-intentional: reason=GA-2 CLI command reachability and parity auditor expiry=2027-06-30
"""Live Zero-Dead-Switch CLI Command Reachability & Parity Auditor."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_switch_name(raw: str) -> str:
    return " ".join(raw.strip().split())


@dataclass(frozen=True)
class CLICommandSpec:
    """Specification describing a CLI command or nested subcommand switch."""

    name: str
    handler: Callable[..., Any] | None = None
    aliases: tuple[str, ...] = ()
    help_text: str = ""
    documented: bool | None = None
    subcommands: tuple[CLICommandSpec, ...] = ()

    @property
    def is_documented(self) -> bool:
        if self.documented is not None:
            return bool(self.documented)
        return bool(self.help_text.strip())


@dataclass(frozen=True)
class CLIReachabilityReport:
    """Structured fail-closed report produced by CLI reachability auditing."""

    reachable: bool
    dead_switches: list[str] = field(default_factory=list)
    shadowed_aliases: list[str] = field(default_factory=list)
    orphan_switches: list[str] = field(default_factory=list)
    undocumented_switches: list[str] = field(default_factory=list)
    checked_count: int = 0
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reachable": self.reachable,
            "dead_switches": list(self.dead_switches),
            "shadowed_aliases": list(self.shadowed_aliases),
            "orphan_switches": list(self.orphan_switches),
            "undocumented_switches": list(self.undocumented_switches),
            "checked_count": self.checked_count,
            "timestamp_utc": self.timestamp_utc,
        }


def _coerce_command_specs(
    commands: Sequence[CLICommandSpec] | Mapping[str, CLICommandSpec | Callable[..., Any] | None],
) -> list[CLICommandSpec]:
    if isinstance(commands, Mapping):
        specs: list[CLICommandSpec] = []
        for name, value in commands.items():
            if isinstance(value, CLICommandSpec):
                specs.append(value)
            else:
                specs.append(CLICommandSpec(name=str(name), handler=value))
        return specs
    return list(commands)


def _normalize_help_entries(
    help_entries: Sequence[str] | Mapping[str, str] | None,
) -> set[str] | None:
    if help_entries is None:
        return None
    normalized: set[str] = set()
    if isinstance(help_entries, Mapping):
        for key in help_entries:
            cleaned = _normalize_switch_name(str(key))
            if cleaned:
                normalized.add(cleaned)
    else:
        for entry in help_entries:
            cleaned = _normalize_switch_name(str(entry))
            if cleaned:
                normalized.add(cleaned)
    return normalized


def _audit_scope(
    specs: Sequence[CLICommandSpec],
    prefix: str,
    *,
    dead_switches: set[str],
    shadowed_aliases: set[str],
    undocumented_switches: set[str],
    registered_paths: set[str],
    help_set: set[str] | None,
    require_documentation: bool,
) -> int:
    checked = 0
    seen_primary: set[str] = set()
    seen_aliases: set[str] = set()

    # First pass: collect primary command names in this scope for collision checks.
    for spec in specs:
        norm_name = _normalize_switch_name(spec.name)
        full_path = f"{prefix} {norm_name}".strip() if prefix else norm_name
        if norm_name in seen_primary:
            shadowed_aliases.add(full_path)
        else:
            seen_primary.add(norm_name)

    for spec in specs:
        checked += 1
        norm_name = _normalize_switch_name(spec.name)
        full_path = f"{prefix} {norm_name}".strip() if prefix else norm_name
        registered_paths.add(full_path)

        if spec.handler is None or not callable(spec.handler):
            dead_switches.add(full_path)

        local_aliases_seen: set[str] = set()
        for raw_alias in spec.aliases:
            alias = _normalize_switch_name(raw_alias)
            if not alias:
                continue
            alias_path = f"{prefix} {alias}".strip() if prefix else alias
            registered_paths.add(alias_path)
            if alias in seen_primary or alias in seen_aliases or alias in local_aliases_seen:
                shadowed_aliases.add(alias_path)
            seen_aliases.add(alias)
            local_aliases_seen.add(alias)

        if require_documentation and not spec.is_documented:
            undocumented_switches.add(full_path)
        elif help_set is not None:
            alias_paths = {
                f"{prefix} {_normalize_switch_name(a)}".strip()
                if prefix
                else _normalize_switch_name(a)
                for a in spec.aliases
                if _normalize_switch_name(a)
            }
            if full_path not in help_set and not (alias_paths & help_set) and not spec.is_documented:
                undocumented_switches.add(full_path)

        if spec.subcommands:
            checked += _audit_scope(
                spec.subcommands,
                full_path,
                dead_switches=dead_switches,
                shadowed_aliases=shadowed_aliases,
                undocumented_switches=undocumented_switches,
                registered_paths=registered_paths,
                help_set=help_set,
                require_documentation=require_documentation,
            )

    return checked


def audit_cli_command_reachability(
    commands: Sequence[CLICommandSpec] | Mapping[str, CLICommandSpec | Callable[..., Any] | None],
    *,
    help_entries: Sequence[str] | Mapping[str, str] | None = None,
    require_documentation: bool = False,
) -> CLIReachabilityReport:
    """Audit CLI command definitions for dead switches, shadowed aliases, and parity."""
    specs = _coerce_command_specs(commands)
    help_set = _normalize_help_entries(help_entries)

    dead_switches: set[str] = set()
    shadowed_aliases: set[str] = set()
    undocumented_switches: set[str] = set()
    registered_paths: set[str] = set()

    checked_count = _audit_scope(
        specs,
        "",
        dead_switches=dead_switches,
        shadowed_aliases=shadowed_aliases,
        undocumented_switches=undocumented_switches,
        registered_paths=registered_paths,
        help_set=help_set,
        require_documentation=require_documentation,
    )

    orphan_switches: set[str] = set()
    if help_set is not None:
        orphan_switches = help_set - registered_paths

    sorted_dead = sorted(dead_switches)
    sorted_shadowed = sorted(shadowed_aliases)
    sorted_orphans = sorted(orphan_switches)
    sorted_undocumented = sorted(undocumented_switches)

    reachable = (
        not sorted_dead
        and not sorted_shadowed
        and not sorted_orphans
        and (not sorted_undocumented if require_documentation else True)
    )

    return CLIReachabilityReport(
        reachable=reachable,
        dead_switches=sorted_dead,
        shadowed_aliases=sorted_shadowed,
        orphan_switches=sorted_orphans,
        undocumented_switches=sorted_undocumented,
        checked_count=checked_count,
        timestamp_utc=_utc_now_iso(),
    )


def write_reachability_report(
    report: CLIReachabilityReport,
    output_path: Path | str,
) -> Path:
    """Write a ``CLIReachabilityReport`` as UTF-8 JSON without BOM."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path
