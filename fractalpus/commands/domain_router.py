"""Cellular domain-verb router for the unified 10-verb living Fractalpus CLI.

Consolidates ~85+ flat top-level commands behind 10 clean, grouped primary
domain verbs while preserving 100% backward compatibility via hidden legacy
aliases and zero-import lazy command/cell metadata discovery.

Public Metadata API (consumed by ``scripts/sync_living_docs.py`` & tests):
    - ``get_primary_cli_domains() -> list[dict[str, Any]]``
    - ``get_all_cli_commands() -> list[dict[str, Any]]``
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import sys
from typing import Any

from fractalpus.commands import CommandSpec

DEPRECATION_HINTS_ENV = "FRACTALPUS_CLI_DEPRECATION_HINTS"

_GROUP_ORDER: tuple[str, ...] = (
    "Core Workflow",
    "Actuation, Memory & Autonomy",
    "Operations & Lab",
)

LAB_GROUP_ORDER: tuple[str, ...] = (
    "Benchmarks & Evaluation",
    "Memory & Epistemic Reasoning",
    "Ghost Hands & Media",
    "Governance & Audit",
    "Evolution & SmartScripts",
    "Operations & Tooling",
    "Extensions",
)

_LAB_GROUP_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Benchmarks & Evaluation",
        (
            "bench",
            "eval",
            "leaderboard",
            "crucible",
            "bon-mav",
            "autocurriculum",
            "perturbation",
            "experiment",
        ),
    ),
    (
        "Memory & Epistemic Reasoning",
        (
            "memory",
            "epistemic",
            "belief",
            "contradiction",
            "truth",
            "proof",
            "merkle",
            "causal",
            "graveyard",
            "scar",
            "blackboard",
            "stigmerg",
            "pheromone",
            "tablet",
            "capsule",
            "handoff",
            "distill",
            "mind",
            "wal",
            "motif",
            "prior-art",
        ),
    ),
    (
        "Ghost Hands & Media",
        (
            "ghost-hands",
            "gh-",
            "hands",
            "screenspot",
            "som-zoom",
            "browser",
            "cerebellum",
            "gauntlet",
            "humanizer",
            "arch-svg",
            "svg",
            "media",
            "voice",
            "audio",
        ),
    ),
    (
        "Governance & Audit",
        (
            "audit",
            "witness",
            "rubric",
            "antibod",
            "fault",
            "verify",
            "falsify",
            "qa",
            "deliverable",
            "prompt-audit",
            "oss-shield",
            "consent",
            "hemorrhage",
            "lifecycle",
            "governor",
            "security",
            "truth-check",
            "policy",
            "recover-intent",
        ),
    ),
    (
        "Evolution & SmartScripts",
        (
            "evolve",
            "evo",
            "rsi",
            "smartscript",
            "ss-",
            "compose",
            "autophagy",
            "cartridge",
            "neuro-pbt",
            "elegance",
            "portal",
            "jit",
            "specializ",
            "hunt-smartscripts",
            "playbook",
        ),
    ),
    (
        "Operations & Tooling",
        (
            "ops",
            "daemon",
            "supervisor",
            "watchdog",
            "ci",
            "train",
            "release",
            "ship",
            "worktree",
            "work-market",
            "auction",
            "bus",
            "board",
            "team",
            "contribute",
            "wire",
            "mesh",
            "quorum",
            "race",
            "astra",
            "headless",
            "spawn",
            "hardware",
            "probe",
            "profile",
            "stack",
            "meld",
            "sync",
            "keys",
            "upgrade",
            "install",
            "fleet",
            "onboard",
            "native",
            "cutover",
            "reopen",
            "idea",
            "radar",
            "intervention",
            "credit",
            "gravity",
            "plan",
            "voi",
            "shatter",
            "skills",
            "intel",
            "jev",
            "sale",
            "dala",
        ),
    ),
)

# Native flags on ``autopilot merge-train`` that belong to MergeTrainDaemonV2
# (``fractalpus/commands/autopilot_cmd.py``) rather than ``scripts/merge_train.py``.
_AUTOPILOT_NATIVE_MERGE_TRAIN_FLAGS: frozenset[str] = frozenset(
    {"--once", "--daemon", "--interval", "--max-cycles"}
)


@dataclass(frozen=True)
class DomainSpec:
    """Declarative specification for one primary top-level CLI domain verb."""

    name: str
    group: str
    summary: str
    # Canonical nested subcommand name -> target underlying command name
    nested_routes: tuple[tuple[str, str], ...] = ()
    # Additional legacy top-level aliases (if different from nested targets)
    extra_legacy_aliases: tuple[str, ...] = ()
    # Native subcommands owned directly by the primary verb's own parser
    native_subcommands: tuple[str, ...] = ()


PRIMARY_DOMAINS: tuple[DomainSpec, ...] = (
    # --- Core Workflow ---
    DomainSpec(
        name="init",
        group="Core Workflow",
        summary="Stack-aware onboarding, install & fleet setup",
        nested_routes=(
            ("onboard", "onboard"),
            ("stack-profile", "stack-profile"),
            ("install", "install"),
            ("fleet", "fleet"),
            ("init-org", "init"),
        ),
        extra_legacy_aliases=("init-org",),
    ),
    DomainSpec(
        name="status",
        group="Core Workflow",
        summary="Live organism status, agent tree, metrics & spend profile",
        nested_routes=(
            ("v3-status", "v3-status"),
            ("top", "top"),
            ("metrics", "metrics"),
            ("profile", "profile"),
        ),
    ),
    DomainSpec(
        name="doctor",
        group="Core Workflow",
        summary="Health diagnostics, vitals, capabilities & security shield",
        nested_routes=(
            ("v3-doctor", "v3-doctor"),
            ("vitals", "vitals"),
            ("capabilities", "capabilities"),
            ("live-probes", "live-probes"),
            ("discover", "discover"),
            ("oss-shield", "oss-shield"),
            ("dogfood", "dogfood"),
        ),
    ),
    DomainSpec(
        name="ship",
        group="Core Workflow",
        summary="Ship PRs, merge train, CI, crosscheck, peer-review & worktrees",
        nested_routes=(
            ("train", "train"),
            ("ci", "ci"),
            ("ci-local", "ci-local"),
            ("ci-triage", "ci-triage"),
            ("crosscheck", "crosscheck"),
            ("peer-review", "peer-review"),
            ("worktree", "worktree"),
            ("worktrees", "worktrees"),
        ),
    ),
    # --- Actuation, Memory & Autonomy ---
    DomainSpec(
        name="hands",
        group="Actuation, Memory & Autonomy",
        summary="Ghost Hands desktop & parallel browser actuation",
        native_subcommands=(
            "status",
            "desktop",
            "act",
            "windows",
            "capture",
            "browse",
            "attach",
            "policy",
        ),
        nested_routes=(
            ("browser-farm", "gh-browser-farm"),
            ("gh-browser-farm", "gh-browser-farm"),
            ("cerebellum", "gh-cerebellum"),
            ("gh-cerebellum", "gh-cerebellum"),
            ("gauntlet", "gh-gauntlet"),
            ("gh-gauntlet", "gh-gauntlet"),
            ("screenspot", "gh-screenspot"),
            ("gh-screenspot", "gh-screenspot"),
            ("som-zoom", "gh-som-zoom"),
            ("gh-som-zoom", "gh-som-zoom"),
            ("research-swarm", "research-swarm"),
        ),
    ),
    DomainSpec(
        name="memory",
        group="Actuation, Memory & Autonomy",
        summary="Provenance memory, graveyard, scars, blackboard & capsules",
        native_subcommands=("query",),
        nested_routes=(
            ("graveyard", "graveyard"),
            ("scar", "scar"),
            ("blackboard", "blackboard"),
            ("stigmergy", "stigmergy"),
            ("stigmergic-board", "stigmergic-board"),
            ("tablets", "tablets"),
            ("capsule", "capsule"),
            ("capsules", "capsules"),
            ("merkle", "merkle"),
            ("causal-replay", "causal-replay"),
            ("proof-verify", "proof-verify"),
        ),
    ),
    DomainSpec(
        name="evolve",
        group="Actuation, Memory & Autonomy",
        summary="Self-evolution, RSI, SmartScripts, cartridges & portals",
        native_subcommands=("propose", "shadow-run", "prune", "status"),
        nested_routes=(
            ("rsi", "rsi"),
            ("shadow-rsi", "shadow-rsi"),
            ("autophagy-bot", "autophagy-bot"),
            ("smartscripts", "smartscripts"),
            ("script", "script"),
            ("jit", "jit"),
            ("specialization", "specialization"),
            ("cartridge", "cartridge"),
            ("cartridges", "cartridges"),
            ("neuro-pbt", "neuro-pbt"),
            ("elegance", "elegance"),
            ("portals", "portals"),
        ),
    ),
    DomainSpec(
        name="config",
        group="Actuation, Memory & Autonomy",
        summary="Model tiers, gears, presets, routing & topology",
        nested_routes=(
            ("models", "models"),
            ("gear", "gear"),
            ("preset", "preset"),
            ("route", "route"),
            ("topology", "topology"),
            ("jev", "jev"),
        ),
    ),
    # --- Operations & Lab ---
    DomainSpec(
        name="ops",
        group="Operations & Lab",
        summary="Agent bus, GitHub board, autopilot, architect, exorcise & upgrade",
        nested_routes=(
            ("bus", "bus"),
            ("board", "board"),
            ("autopilot", "autopilot"),
            ("architect", "architect"),
            ("exorcise", "exorcise"),
            ("upgrade", "upgrade"),
            ("team", "team"),
            ("contribute", "contribute"),
            ("auction", "auction"),
            ("voi-plan", "voi-plan"),
            ("race", "race"),
            ("wire", "wire"),
            ("quorum", "quorum"),
            ("supervisor-daemon", "supervisor-daemon"),
            ("merge-train", "train"),
            ("watch", "watch"),
            ("mcp", "mcp"),
        ),
    ),
    DomainSpec(
        name="lab",
        group="Operations & Lab",
        summary="Benchmarks, evals, diagnostics & experimental commands",
        nested_routes=(
            ("eval", "eval"),
            ("benchmark", "benchmark"),
            ("experiment-scientist", "experiment-scientist"),
            ("leaderboard", "leaderboard"),
            ("bon-mav", "bon-mav"),
            ("autocurriculum", "autocurriculum"),
        ),
    ),
)

# Epilog routes preserved for legacy top-level domain parsers when invoked directly
_LEGACY_DOMAIN_EPILOGS: dict[str, tuple[tuple[str, str], ...]] = {
    "bus": (
        ("auction", "auction"),
        ("voi-plan", "voi-plan"),
        ("race", "race"),
        ("wire", "wire"),
        ("quorum", "quorum"),
    ),
    "board": (
        ("team", "team"),
        ("contribute", "contribute"),
    ),
    "autopilot": (
        ("supervisor-daemon", "supervisor-daemon"),
        ("merge-train", "train"),
        ("watch", "watch"),
        ("mcp", "mcp"),
    ),
}

PRIMARY_DOMAIN_MAP: dict[str, DomainSpec] = {d.name: d for d in PRIMARY_DOMAINS}
PRIMARY_DOMAIN_NAMES: frozenset[str] = frozenset(PRIMARY_DOMAIN_MAP.keys())

# Descriptions for ``fractalpus config`` subcommands (shown in ``config --help``)
_CONFIG_SUBCOMMAND_HELP: dict[str, str] = {
    "models": "Inspect or update configured model tiers and banned models.",
    "gear": "Inspect or set automatic transmission gears (eco/cruise/high/overdrive).",
    "preset": "List or apply built-in Fractalpus configuration presets.",
    "route": "Adaptive routing economy, budget ledger, and feature extraction.",
    "topology": "Inspect or route multi-level topology settings.",
    "jev": "Jev calibration, probes, receipts, and conformal gate commands.",
}


def _build_lookup_tables() -> tuple[
    dict[tuple[str, str], str],
    dict[str, tuple[str, str]],
]:
    """Derive nested-route and legacy-to-canonical lookup tables dynamically."""
    nested_map: dict[tuple[str, str], str] = {}
    legacy_map: dict[str, tuple[str, str]] = {}

    for domain in PRIMARY_DOMAINS:
        for nested_name, target_cmd in domain.nested_routes:
            nested_map[(domain.name, nested_name)] = target_cmd
            if target_cmd not in PRIMARY_DOMAIN_NAMES and target_cmd not in legacy_map:
                # Prefer the shortest/cleanest nested name (e.g. ``gauntlet`` over ``gh-gauntlet``)
                legacy_map[target_cmd] = (domain.name, nested_name)
        for extra in domain.extra_legacy_aliases:
            if extra not in PRIMARY_DOMAIN_NAMES and extra not in legacy_map:
                legacy_map[extra] = (domain.name, "")

    return nested_map, legacy_map


_NESTED_ROUTE_MAP, _LEGACY_TO_CANONICAL = _build_lookup_tables()


def is_root_help_request(argv: list[str]) -> tuple[bool, bool]:
    """Return ``(is_root_help, show_all)`` for top-level help invocations.

    Recognizes ``-h`` / ``--help`` and ``--help --all`` / ``--all --help``
    (and ``-h --all`` / ``--all -h``) at the root level only.
    """
    if not argv:
        return (False, False)
    tokens = set(argv)
    if not tokens.issubset({"-h", "--help", "--all"}):
        return (False, False)
    if "-h" in tokens or "--help" in tokens:
        return (True, "--all" in tokens)
    return (False, False)


def resolve_domain_argv(raw_argv: list[str]) -> tuple[list[str], str | None]:
    """Resolve nested domain invocations and identify legacy top-level aliases.

    Returns ``(resolved_argv, legacy_hint)`` where:
    - ``resolved_argv`` is the argv to execute (rewritten when a nested domain
      subcommand like ``fractalpus hands gauntlet ...`` was used).
    - ``legacy_hint`` is a formatted deprecation hint string ONLY when a legacy
      top-level alias was invoked directly (e.g. ``fractalpus v3-status``),
      otherwise ``None``.
    """
    if not raw_argv:
        return ([], None)

    head = raw_argv[0]

    # 1. Lab namespace gateway: ``fractalpus lab [<verb> [args...]]``
    if head == "lab":
        if len(raw_argv) == 1 or raw_argv[1] in ("-h", "--help", "--json"):
            return (list(raw_argv), None)
        if _is_known_lab_command(raw_argv[1]):
            return ([raw_argv[1], *raw_argv[2:]], None)
        return (list(raw_argv), None)

    # 2. Nested domain invocation: ``fractalpus <domain> <nested_subcmd> ...``
    if head in PRIMARY_DOMAIN_NAMES and len(raw_argv) >= 2:
        subcmd = raw_argv[1]
        if not subcmd.startswith("-"):
            # Special preservation for native ``autopilot merge-train`` flags
            if head == "autopilot" and subcmd == "merge-train":
                rest_flags = {tok.split("=", 1)[0] for tok in raw_argv[2:]}
                if rest_flags & _AUTOPILOT_NATIVE_MERGE_TRAIN_FLAGS:
                    return (list(raw_argv), None)

            target = _NESTED_ROUTE_MAP.get((head, subcmd))
            if target is not None:
                return ([target, *raw_argv[2:]], None)

    # 2. Legacy top-level alias invocation: ``fractalpus <legacy_cmd> ...``
    if head in _LEGACY_TO_CANONICAL:
        domain_name, nested_name = _LEGACY_TO_CANONICAL[head]
        preferred = f"fractalpus {domain_name} {nested_name}".strip() if nested_name else f"fractalpus {domain_name}"
        hint = f"[fractalpus] deprecated alias: 'fractalpus {head}' -> use '{preferred}'"
        return (list(raw_argv), hint)

    return (list(raw_argv), None)


def maybe_emit_deprecation_hint(hint: str | None) -> None:
    """Emit a single stderr-only deprecation hint when explicitly opted in."""
    if not hint:
        return
    if os.environ.get(DEPRECATION_HINTS_ENV, "").strip() == "1":
        print(hint, file=sys.stderr)


def dispatch_stack_profile(forwarded: list[str]) -> int:
    """Dispatch ``fractalpus init stack-profile`` / ``stack-profile`` to ``scripts/repo_profiler.py``."""
    from fractalpus.commands.cli_cells._shared import _load_script_module, _normalize_exit_code

    mod = _load_script_module("repo_profiler")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print("error: scripts/repo_profiler.py is unavailable", file=sys.stderr)
        return 1
    prev_argv = sys.argv
    sys.argv = ["fractalpus init stack-profile", *forwarded]
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


def format_config_help() -> str:
    """Render clean help output for ``fractalpus config``."""
    lines = [
        "usage: fractalpus config <subcommand> [options]",
        "",
        "Model tiers, transmission gears, presets, routing, topology & Jev calibration.",
        "",
        "subcommands:",
    ]
    for sub_name, desc in _CONFIG_SUBCOMMAND_HELP.items():
        lines.append(f"  {sub_name:14s}{desc}")
    lines.append("")
    lines.append("Run 'fractalpus config <subcommand> --help' for subcommand options.")
    return "\n".join(lines)


def cmd_config(args: argparse.Namespace) -> int:
    """Handler for ``fractalpus config`` when invoked without a subcommand."""
    print(format_config_help())
    return 0


def register_config_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the primary ``config`` domain verb."""
    p_cfg = subparsers.add_parser(
        "config",
        help="Model tiers, transmission gears, presets, routing, topology & Jev calibration.",
        description="Model tiers, transmission gears, presets, routing, topology & Jev calibration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n".join(
            [
                "subcommands:",
                *(f"  {name:14s}{desc}" for name, desc in _CONFIG_SUBCOMMAND_HELP.items()),
                "",
                "Run 'fractalpus config <subcommand> --help' for subcommand options.",
            ]
        ),
    )
    p_cfg.set_defaults(func=cmd_config)
    return p_cfg


COMMAND_SPEC = CommandSpec(
    name="config",
    help="Model tiers, transmission gears, presets, routing, topology & Jev calibration.",
    register_parser=register_config_parser,
    handler=cmd_config,
    group="config",
    priority=15,
)


def _discover_live_command_specs() -> dict[str, CommandSpec]:
    """Safely return command metadata via zero-import AST scan indexed by name and alias."""
    by_name: dict[str, CommandSpec] = {}
    try:
        from fractalpus.commands import scan_command_metadata

        for name, spec in scan_command_metadata().items():
            by_name[name] = spec
            for alias in spec.aliases:
                by_name.setdefault(alias, spec)
    except Exception:
        pass
    return by_name


def _infer_lab_group(cmd_name: str, spec_group: str = "", help_text: str = "") -> str:
    """Dynamically classify a lab command into a clean domain group."""
    haystack_group = spec_group.strip().lower()
    haystack_name = cmd_name.strip().lower()
    for group_label, keywords in _LAB_GROUP_KEYWORDS:
        if haystack_group and any(kw in haystack_group for kw in keywords):
            return group_label
        if any(kw in haystack_name for kw in keywords):
            return group_label
    haystack_help = help_text.strip().lower()
    if haystack_help:
        for group_label, keywords in _LAB_GROUP_KEYWORDS:
            if any(kw in haystack_help for kw in keywords):
                return group_label
    return "Extensions"


def _is_known_lab_command(name: str) -> bool:
    """Return True when ``name`` is a known non-primary command routable via ``fractalpus lab``."""
    clean = name.strip()
    if not clean or clean == "lab" or clean.startswith("-") or clean in PRIMARY_DOMAIN_NAMES:
        return False
    if clean in _LEGACY_TO_CANONICAL:
        return True
    specs = _discover_live_command_specs()
    if clean in specs and specs[clean].tier != "tier1" and specs[clean].tier != "gateway":
        return True
    live_help = _discover_live_parser_help()
    return clean in live_help


def _discover_live_parser_help() -> dict[str, str]:
    """Collect command help strings via zero-import metadata (never calls build_parser())."""
    help_by_cmd: dict[str, str] = {}

    # 1. Zero-import AST scan of fractalpus/commands/*.py
    try:
        from fractalpus.commands import scan_command_metadata

        for name, spec in scan_command_metadata().items():
            if spec.help:
                help_by_cmd[name] = spec.help
            for alias in spec.aliases:
                help_by_cmd.setdefault(alias, spec.help)
    except Exception:
        pass

    # 2. Declarative lazy descriptors for fractalpus/commands/cli_cells/*.py (ZERO imports)
    try:
        from fractalpus.commands.cli_cells import get_builtin_cell_command_help

        for cmd_name, desc in get_builtin_cell_command_help().items():
            if desc:
                help_by_cmd.setdefault(cmd_name, desc)
    except Exception:
        pass

    # 3. Built-in fast-path & config subcommand summaries
    for cmd_name, desc in _CONFIG_SUBCOMMAND_HELP.items():
        help_by_cmd.setdefault(cmd_name, desc)
    help_by_cmd.setdefault("evolve", PRIMARY_DOMAIN_MAP["evolve"].summary)
    help_by_cmd.setdefault("hands", PRIMARY_DOMAIN_MAP["hands"].summary)
    help_by_cmd.setdefault("ops", PRIMARY_DOMAIN_MAP["ops"].summary)
    help_by_cmd.setdefault("lab", PRIMARY_DOMAIN_MAP["lab"].summary)
    help_by_cmd.setdefault("portals", "Think With Portals: live organ graph, dormancy detector & combo synthesizer.")
    help_by_cmd.setdefault("research-swarm", "Run a parallel Ghost Hands browser research swarm.")
    help_by_cmd.setdefault("elegance", "Run AST elegance gate checks.")
    help_by_cmd.setdefault("capsules", "List shift capsules in the local capsule archive.")
    help_by_cmd.setdefault("stack-profile", "Profile repository languages, frameworks, and test/build commands.")
    help_by_cmd.setdefault("init-org", "Legacy alias for 'fractalpus init'.")
    help_by_cmd.setdefault("architect", "Polyglot contention radar, AST conflict cones & strangler refactoring.")
    help_by_cmd.setdefault("exorcise", "AI-native brownfield repo exorcism engine.")
    help_by_cmd.setdefault("autopilot", "Background merge-train, heartbeat supervisor, watch & MCP server.")
    help_by_cmd.setdefault("upgrade", "Upgrade installed wheel/plugin & migrate .ops/ + AGENTS.md.")

    return help_by_cmd


def get_primary_cli_domains() -> list[dict[str, Any]]:
    """Return structured metadata for the primary top-level CLI domain verbs."""
    result: list[dict[str, Any]] = []
    for domain in PRIMARY_DOMAINS:
        canonical_subs: list[str] = []
        seen_subs: set[str] = set()
        for native in domain.native_subcommands:
            if native not in seen_subs:
                canonical_subs.append(native)
                seen_subs.add(native)
        for nested_name, _target in domain.nested_routes:
            if nested_name not in seen_subs:
                canonical_subs.append(nested_name)
                seen_subs.add(nested_name)

        legacy_aliases: list[str] = []
        seen_legacy: set[str] = set()
        for _nested_name, target_cmd in domain.nested_routes:
            if target_cmd not in PRIMARY_DOMAIN_NAMES and target_cmd not in seen_legacy:
                legacy_aliases.append(target_cmd)
                seen_legacy.add(target_cmd)
        for extra in domain.extra_legacy_aliases:
            if extra not in PRIMARY_DOMAIN_NAMES and extra not in seen_legacy:
                legacy_aliases.append(extra)
                seen_legacy.add(extra)

        result.append(
            {
                "name": domain.name,
                "group": domain.group,
                "summary": domain.summary,
                "subcommands": canonical_subs,
                "legacy_aliases": legacy_aliases,
            }
        )
    return result


def get_all_cli_commands() -> list[dict[str, Any]]:
    """Return full CLI command catalog, dynamically merged with live discovered cells."""
    live_help = _discover_live_parser_help()
    live_specs = _discover_live_command_specs()
    entries: dict[str, dict[str, Any]] = {}

    # 1. Primary domains
    for domain in PRIMARY_DOMAINS:
        entries[domain.name] = {
            "name": domain.name,
            "domain": domain.name,
            "primary": True,
            "hidden": False,
            "tier": "tier1",
            "lab_group": "",
            "help": domain.summary,
            "preferred": f"fractalpus {domain.name}",
            "aliases": [],
        }

    # 2. Mapped legacy/nested commands
    for domain in PRIMARY_DOMAINS:
        target_to_nested: dict[str, list[str]] = {}
        for nested_name, target_cmd in domain.nested_routes:
            if target_cmd in PRIMARY_DOMAIN_NAMES:
                continue
            target_to_nested.setdefault(target_cmd, []).append(nested_name)

        for target_cmd, nested_names in target_to_nested.items():
            if target_cmd in entries:
                continue
            primary_nested = nested_names[0]
            extra_aliases = [n for n in nested_names[1:] if n != target_cmd]
            spec = live_specs.get(target_cmd)
            spec_group = spec.group if spec is not None else ""
            spec_tier = spec.tier.strip() if (spec is not None and spec.tier) else ""
            help_text = live_help.get(target_cmd, f"Nested under 'fractalpus {domain.name}'.")
            tier = spec_tier or "lab"
            entries[target_cmd] = {
                "name": target_cmd,
                "domain": domain.name,
                "primary": False,
                "hidden": True,
                "tier": tier,
                "lab_group": _infer_lab_group(target_cmd, spec_group, help_text) if tier == "lab" else "",
                "help": help_text,
                "preferred": f"fractalpus {domain.name} {primary_nested}",
                "aliases": extra_aliases,
            }

        for extra in domain.extra_legacy_aliases:
            if extra in entries:
                continue
            spec = live_specs.get(extra)
            spec_group = spec.group if spec is not None else ""
            spec_tier = spec.tier.strip() if (spec is not None and spec.tier) else ""
            help_text = live_help.get(extra, f"Legacy alias for 'fractalpus {domain.name}'.")
            tier = spec_tier or "lab"
            entries[extra] = {
                "name": extra,
                "domain": domain.name,
                "primary": False,
                "hidden": True,
                "tier": tier,
                "lab_group": _infer_lab_group(extra, spec_group, help_text) if tier == "lab" else "",
                "help": help_text,
                "preferred": f"fractalpus {domain.name}",
                "aliases": [],
            }

    # 3. Dynamically discovered future drop-in commands/cells (never orphaned!)
    for cmd_name, help_text in sorted(live_help.items()):
        if cmd_name in entries:
            continue
        spec = live_specs.get(cmd_name)
        spec_group = spec.group if spec is not None else ""
        spec_tier = spec.tier.strip() if (spec is not None and spec.tier) else ""
        resolved_help = help_text or "Dynamically discovered CLI command cell."
        if spec_tier == "gateway":
            entries[cmd_name] = {
                "name": cmd_name,
                "domain": "lab",
                "primary": False,
                "hidden": True,
                "tier": "gateway",
                "lab_group": "",
                "help": resolved_help,
                "preferred": f"fractalpus {cmd_name}",
                "aliases": [],
            }
        elif spec_tier == "tier1":
            entries[cmd_name] = {
                "name": cmd_name,
                "domain": cmd_name,
                "primary": True,
                "hidden": False,
                "tier": "tier1",
                "lab_group": "",
                "help": resolved_help,
                "preferred": f"fractalpus {cmd_name}",
                "aliases": [],
            }
        else:
            entries[cmd_name] = {
                "name": cmd_name,
                "domain": "lab",
                "primary": False,
                "hidden": True,
                "tier": "lab",
                "lab_group": _infer_lab_group(cmd_name, spec_group, resolved_help),
                "help": resolved_help,
                "preferred": f"fractalpus lab {cmd_name}",
                "aliases": [],
            }

    # Stable ordering: primary domains in canonical order first, then hidden sorted by (domain, name)
    ordered: list[dict[str, Any]] = []
    for domain in PRIMARY_DOMAINS:
        ordered.append(entries[domain.name])
    hidden_entries = [e for e in entries.values() if not e["primary"]]
    hidden_entries.sort(key=lambda e: (e["domain"], e["name"]))
    ordered.extend(hidden_entries)
    return ordered


def get_lab_cli_commands() -> list[dict[str, Any]]:
    """Return all lab-tier CLI commands sorted cleanly by domain group and name."""
    rank = {group: idx for idx, group in enumerate(LAB_GROUP_ORDER)}
    lab_cmds = [c for c in get_all_cli_commands() if c.get("tier") == "lab"]
    lab_cmds.sort(key=lambda c: (rank.get(str(c.get("lab_group", "Extensions")), len(LAB_GROUP_ORDER)), str(c.get("lab_group", "")), str(c.get("name", ""))))
    return lab_cmds


def format_lab_help() -> str:
    """Render grouped help for ``fractalpus lab`` dynamically from ``get_lab_cli_commands()``."""
    lab_cmds = get_lab_cli_commands()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in lab_cmds:
        group_name = str(entry.get("lab_group") or "Extensions")
        grouped.setdefault(group_name, []).append(entry)

    lines: list[str] = [
        "usage: fractalpus lab <command> [options]",
        "",
        f"Experimental, internal, diagnostic & legacy research commands ({len(lab_cmds)} discovered).",
        "",
    ]
    ordered_groups = [g for g in LAB_GROUP_ORDER if g in grouped]
    ordered_groups.extend(sorted(g for g in grouped if g not in LAB_GROUP_ORDER))
    for group_name in ordered_groups:
        lines.append(f"{group_name}:")
        for entry in grouped[group_name]:
            cmd_name = str(entry["name"])
            summary = str(entry.get("help") or "").strip()
            lines.append(f"  {cmd_name:28s}{summary}")
        lines.append("")

    lines.extend(
        [
            "options:",
            "  -h, --help    show this lab command catalog and exit",
            "  --json        emit structured JSON catalog of lab commands",
            "",
            "Run 'fractalpus lab <command> --help' for command-specific options.",
            "Top-level backward-compatible aliases remain 100% silent by default.",
        ]
    )
    return "\n".join(lines) + "\n"


def format_root_help(*, show_all: bool = False) -> str:
    """Render the unified living CLI root help (default <=15 verbs, or full catalog with ``--all``)."""
    lines: list[str] = [
        "usage: fractalpus [-h] [-V] <command> ...",
        "",
        "Fractalpus — Universal multi-level agent org OS & living CLI.",
        "",
    ]

    for group_name in _GROUP_ORDER:
        group_domains = [d for d in PRIMARY_DOMAINS if d.group == group_name]
        if not group_domains:
            continue
        lines.append(f"{group_name}:")
        for domain in group_domains:
            lines.append(f"  {domain.name:14s}{domain.summary}")
        lines.append("")

    lines.extend(
        [
            "options:",
            "  -h, --help    show this help message and exit",
            "  -V, --version show program's version number and exit",
            "  --all         with --help, list all nested and backward-compatible legacy commands",
            "",
        ]
    )

    if not show_all:
        lines.append("Run 'fractalpus lab --help' to explore experimental, diagnostic & legacy commands.")
        lines.append("Run 'fractalpus --help --all' to inspect all legacy and nested commands.")
        return "\n".join(lines) + "\n"

    all_cmds = get_all_cli_commands()
    hidden = [c for c in all_cmds if c["hidden"]]
    lines.append("All Nested & Backward-Compatible Legacy Commands:")
    for item in hidden:
        lines.append(f"  {item['name']:24s}-> {item['preferred']}")
    lines.append("")
    lines.append(
        "Tip: Set FRACTALPUS_CLI_DEPRECATION_HINTS=1 to print stderr migration hints when invoking legacy aliases."
    )
    return "\n".join(lines) + "\n"


def _build_domain_epilog(domain: DomainSpec) -> str:
    """Build a concise epilog listing nested subcommands for ``fractalpus <domain> --help``."""
    if not domain.nested_routes:
        return ""
    seen: set[str] = set()
    items: list[str] = []
    for nested_name, target_cmd in domain.nested_routes:
        if target_cmd in seen:
            continue
        seen.add(target_cmd)
        if nested_name == target_cmd:
            items.append(nested_name)
        else:
            items.append(f"{nested_name} ({target_cmd})")
    if not items:
        return ""
    return (
        f"nested '{domain.name}' subcommands:\n"
        f"  {', '.join(items)}\n"
        f"Run 'fractalpus {domain.name} <subcommand> --help' for details."
    )


def enrich_domain_subparsers(parser: argparse.ArgumentParser) -> None:
    """Attach domain epilogs and ``doctor --all`` flag without breaking existing parsers."""
    subparsers_action: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers_action = action
            break
    if subparsers_action is None:
        return

    choices = subparsers_action.choices or {}

    # Ensure ``fractalpus doctor --all`` is accepted gracefully
    doctor_parser = choices.get("doctor")
    if isinstance(doctor_parser, argparse.ArgumentParser):
        existing_opts = {
            opt
            for act in doctor_parser._actions
            for opt in getattr(act, "option_strings", ())
        }
        if "--all" not in existing_opts:
            doctor_parser.add_argument(
                "--all",
                action="store_true",
                help="Run all diagnostic checks including extended health probes.",
            )

    # Add discoverable nested-subcommand epilogs to primary & legacy domain parsers
    for domain in PRIMARY_DOMAINS:
        if domain.name == "config":
            continue
        sub_p = choices.get(domain.name)
        if not isinstance(sub_p, argparse.ArgumentParser):
            continue
        epilog = _build_domain_epilog(domain)
        if not epilog:
            continue
        if not sub_p.epilog:
            sub_p.epilog = epilog
            sub_p.formatter_class = argparse.RawDescriptionHelpFormatter
        elif f"nested '{domain.name}' subcommands:" not in sub_p.epilog:
            sub_p.epilog = f"{sub_p.epilog}\n\n{epilog}"
            sub_p.formatter_class = argparse.RawDescriptionHelpFormatter

    for legacy_name, legacy_routes in _LEGACY_DOMAIN_EPILOGS.items():
        sub_p = choices.get(legacy_name)
        if not isinstance(sub_p, argparse.ArgumentParser):
            continue
        stub = DomainSpec(name=legacy_name, group="", summary="", nested_routes=legacy_routes)
        epilog = _build_domain_epilog(stub)
        if not epilog:
            continue
        if not sub_p.epilog:
            sub_p.epilog = epilog
            sub_p.formatter_class = argparse.RawDescriptionHelpFormatter
        elif f"nested '{legacy_name}' subcommands:" not in sub_p.epilog:
            sub_p.epilog = f"{sub_p.epilog}\n\n{epilog}"
            sub_p.formatter_class = argparse.RawDescriptionHelpFormatter


class UnifiedHelpArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass whose root ``format_help()`` renders the unified ~15-verb CLI.

    Subparsers created via ``add_subparsers()`` inherit this class by default,
    so only the root parser instance (marked with ``_is_root_parser = True``)
    renders the unified root help; subparsers delegate to ``super().format_help()``.
    """

    _is_root_parser: bool = False

    def format_help(self) -> str:
        if self._is_root_parser:
            return format_root_help(show_all=False)
        return super().format_help()


def try_front_door_native_dispatch(
    raw_argv: list[str],
    *,
    repo_root: str | os.PathLike[str] | None = None,
    install_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    """Resolve nested domain routes and attempt native-first front-door CLI dispatch."""
    resolved_argv, _hint = resolve_domain_argv(raw_argv)
    from fractalpus.native_cutover.dispatcher import (
        dispatch_front_door_cli,
        resolve_front_door_native_command,
    )

    if resolve_front_door_native_command(resolved_argv) is None:
        return None
    return dispatch_front_door_cli(
        resolved_argv,
        repo_root=repo_root,
        install_root=install_root,
        ledger_path=ledger_path,
        timeout_s=timeout_s,
    )


__all__ = [
    "COMMAND_SPEC",
    "DEPRECATION_HINTS_ENV",
    "DomainSpec",
    "LAB_GROUP_ORDER",
    "PRIMARY_DOMAINS",
    "PRIMARY_DOMAIN_MAP",
    "PRIMARY_DOMAIN_NAMES",
    "UnifiedHelpArgumentParser",
    "cmd_config",
    "dispatch_stack_profile",
    "enrich_domain_subparsers",
    "format_config_help",
    "format_lab_help",
    "format_root_help",
    "get_all_cli_commands",
    "get_lab_cli_commands",
    "get_primary_cli_domains",
    "is_root_help_request",
    "maybe_emit_deprecation_hint",
    "register_config_parser",
    "resolve_domain_argv",
    "try_front_door_native_dispatch",
]
