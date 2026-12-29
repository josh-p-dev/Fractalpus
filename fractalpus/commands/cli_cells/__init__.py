"""Dynamic discovery and dispatch for cellular CLI modules under ``cli_cells``."""

from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import sys
import threading
import types
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_DEFAULT_PRIORITY = 100
_UNSET = object()


@dataclass(frozen=True)
class CellSpec:
    """Declarative lazy descriptor for a built-in CLI cell module."""

    stem: str
    priority: int = _DEFAULT_PRIORITY
    commands: tuple[str, ...] = ()
    passthrough_commands: tuple[str, ...] = ()
    exports: tuple[str, ...] = ()
    help_by_command: tuple[tuple[str, str], ...] = ()
    group: str = ""
    tier: str = ""


_BUILTIN_CELL_SPECS: tuple[CellSpec, ...] = (
    CellSpec(
        stem="init_cell",
        priority=20,
        commands=("init",),
        exports=("_run_init_contention_scan", "cmd_init"),
        help_by_command=(
            ("init", "Adapt a repository with .ops/, AGENTS.md, and optional .codex/ hooks."),
        ),
        group="core",
        tier="tier1",
    ),
    CellSpec(
        stem="install_status_cell",
        priority=25,
        commands=("install", "status", "fleet"),
        passthrough_commands=("status",),
        exports=(
            "cmd_install",
            "_collect_status",
            "cmd_status",
            "cmd_fleet_list",
            "cmd_fleet_add",
            "cmd_fleet_remove",
        ),
        help_by_command=(
            ("install", "Link (symlink/NTFS junction) or copy Fractalpus into the Antigravity plugins directory."),
            ("status", "Inspect plugin version, install mode/target, repo schema, and legacy conflicts."),
            ("fleet", "Manage the multi-repo fleet registry."),
        ),
        group="core",
        tier="tier1",
    ),
    CellSpec(
        stem="passthrough_cell",
        priority=50,
        commands=(
            "ci-local",
            "oss-shield",
            "bus",
            "board",
            "train",
            "watch",
            "crosscheck",
            "graveyard",
            "smartscripts",
            "race",
        ),
        passthrough_commands=(
            "bus",
            "board",
            "train",
            "watch",
            "crosscheck",
            "ci-local",
            "exorcise",
            "oss-shield",
            "shadow-rsi",
            "experiment-scientist",
            "topology",
            "causal-replay",
            "proof-verify",
            "autocurriculum",
            "graveyard",
            "smartscripts",
            "race",
        ),
        exports=(
            "_BUS_WATCH_PATH_FLAGS",
            "_dispatch_script_main",
            "_dispatch_module_main",
            "_invoke_module_main_with_prog",
            "_dispatch_board",
            "_normalize_bus_forwarded_args",
            "_dispatch_bus",
            "_dispatch_train",
            "_dispatch_graveyard",
            "_dispatch_smartscripts",
            "_dispatch_race",
            "_dispatch_watch",
            "_dispatch_crosscheck",
            "_dispatch_ci_local",
            "_dispatch_exorcise",
            "_dispatch_oss_shield",
            "_PASSTHROUGH_DISPATCH",
            "passthrough_dispatch",
            "cmd_bus",
            "cmd_board",
            "cmd_train",
            "cmd_watch",
            "cmd_ci_local",
            "cmd_oss_shield",
            "cmd_crosscheck",
            "cmd_graveyard",
            "cmd_smartscripts",
            "cmd_race",
        ),
        help_by_command=(
            ("ci-local", "Run local CI checks."),
            ("oss-shield", "Run OSS leakage shield check."),
            ("bus", "Forward commands verbatim to org_bus."),
            ("board", "Forward commands verbatim to gh_board."),
            ("train", "Forward commands verbatim to merge_train."),
            ("watch", "Forward commands verbatim to jev_watch."),
            ("crosscheck", "Forward commands verbatim to behavioral_crosscheck."),
            ("graveyard", "Forward commands to scripts/graveyard_graph.py."),
            ("smartscripts", "Forward commands to fractalpus.smartscripts.__main__."),
            ("race", "Forward commands to scripts/speculative_race.py."),
        ),
        group="ops",
    ),
    CellSpec(
        stem="contrib_ship_cell",
        priority=100,
        commands=("contribute", "ship", "worktree", "worktrees", "onboard", "benchmark"),
        exports=(
            "cmd_contribute",
            "_PROTECTED_MEGA_EPICS",
            "cmd_ship",
            "cmd_worktree_gc",
            "cmd_onboard",
            "cmd_benchmark",
        ),
        help_by_command=(
            ("contribute", "Contributor economy: claim issues, check status, verify PRs, reputation, and gates."),
            ("ship", "Idempotently ship a PR: pre-check, verify checks, squash merge, and clean up."),
            ("worktree", "Worktree management commands."),
            ("worktrees", "Worktree management commands."),
            ("onboard", "Onboard a repository to Fractalpus."),
            ("benchmark", "Run closed-loop org benchmark or fault-injection suite."),
        ),
        group="ship",
    ),
    CellSpec(
        stem="doctor_caps_cell",
        priority=100,
        commands=("capabilities", "discover"),
        passthrough_commands=("capabilities",),
        exports=("_check_unborn_head", "_collect_capabilities", "cmd_capabilities", "cmd_discover"),
        help_by_command=(
            ("capabilities", "Report installed/repo versions, stale-checkout status, subsystems, and Windows env."),
            ("discover", "Probe environment harnesses, analyze primitive gaps, or export cross-harness bridges."),
        ),
        group="diagnostics",
    ),
    CellSpec(
        stem="doctor_checks_cell",
        priority=100,
        commands=("doctor",),
        exports=("_run_tool_version", "_run_doctor_checks", "cmd_doctor"),
        help_by_command=(
            ("doctor", "Validate config, git, gh CLI, hooks, repo state, and advisory vitals."),
        ),
        group="diagnostics",
        tier="tier1",
    ),
    CellSpec(
        stem="jev_ci_peer_cell",
        priority=100,
        commands=(
            "peer-review",
            "jev",
            "eval",
            "specialization",
            "scar",
            "route",
            "capsule",
            "ci",
            "rsi",
            "v3-status",
            "v3-doctor",
            "live-probes",
        ),
        passthrough_commands=("jev", "scar", "ci", "specialization", "rsi"),
        exports=(
            "cmd_jev_calibrate",
            "cmd_jev_probe",
            "cmd_eval",
            "cmd_specialization",
            "cmd_rsi",
            "cmd_v3_status",
            "cmd_v3_doctor",
            "cmd_live_probes",
            "cmd_jev_receipts",
            "cmd_scar_triage",
            "cmd_scar_draft_repro",
            "cmd_route",
            "cmd_capsule",
            "cmd_ci_affected",
            "cmd_ci_local_sub",
            "cmd_ci_graph",
            "cmd_specialization_propose",
            "cmd_specialization_eval",
            "_load_peer_reviewer_module",
            "cmd_peer_review_enable",
            "cmd_peer_review_disable",
            "cmd_peer_review_status",
            "cmd_peer_review_run",
        ),
        help_by_command=(
            ("peer-review", "Configure and run external cross-family peer reviewers."),
            ("jev", "Jev calibration and conformal gate commands."),
            ("eval", "Run Frontier Arena v2 evaluation harness."),
            ("specialization", "Specialization selector and topology ledger."),
            ("scar", "CI failure triage and scar harvester commands."),
            ("route", "Adaptive routing economy, budget ledger, and feature extraction."),
            ("capsule", "Shift capsule build/verify APIs via fractalpus.shift_capsule."),
            ("ci", "Incremental CI, local CI runner, and repo dependency graph."),
            ("rsi", "Forward commands to fractalpus.rsi.cli."),
            ("v3-status", "Fast v3 status via fractalpus.status_reader."),
            ("v3-doctor", "v3 diagnostics via fractalpus.doctor."),
            ("live-probes", "Run live capability probes via fractalpus.live_probes."),
        ),
        group="eval",
    ),
    CellSpec(
        stem="ops_rsi_cell",
        priority=100,
        commands=(
            "dogfood",
            "script",
            "jit",
            "blackboard",
            "tablets",
            "wire",
            "quorum",
            "shadow-rsi",
            "experiment-scientist",
            "topology",
            "causal-replay",
            "proof-verify",
            "autocurriculum",
        ),
        passthrough_commands=("script",),
        exports=(
            "cmd_shadow_rsi",
            "cmd_experiment_scientist",
            "cmd_causal_replay",
            "cmd_proof_verify",
            "cmd_autocurriculum",
            "cmd_topology",
            "cmd_quorum",
            "cmd_dogfood_run",
            "cmd_script",
            "cmd_jit",
            "cmd_blackboard",
            "cmd_tablets",
            "cmd_wire",
            "passthrough_dispatch",
            "register_parser",
        ),
        help_by_command=(
            ("dogfood", "Self-host dogfood cycle runner."),
            ("script", "Deprecated alias for `fractalpus smartscripts`."),
            ("jit", "Run Trace JIT stack-descent ablation and guard checks."),
            ("blackboard", "Inspect StigmergicBlackboard and CausalGraveyard state."),
            ("tablets", "Inspect FederatedRegistry tablets and bundle hygiene."),
            ("wire", "Run wire protocol or shadow fleet bridge commands."),
            ("quorum", "Run quorum_policy freshness, ballot, policy, and integrity checks."),
            ("shadow-rsi", "Run offline Shadow RSI Daemon on telemetry runs."),
            ("experiment-scientist", "Forward commands to fractalpus.rsi.experiment."),
            ("topology", "Forward commands to fractalpus.topology_router."),
            ("causal-replay", "Forward commands to fractalpus.causal_replay."),
            ("proof-verify", "Forward commands to fractalpus.proof_verifier."),
            ("autocurriculum", "Forward commands to benchmarks.azr_autocurriculum_w21c."),
        ),
        group="ops",
    ),
    CellSpec(
        stem="team_cell",
        priority=100,
        commands=("team",),
        exports=(
            "_team_resolve_repo_root",
            "_team_resolve_handle",
            "_team_resolve_github_repo",
            "_team_emit",
            "cmd_team",
        ),
        help_by_command=(
            ("team", "Multi-human co-swarm join, lease, renew, release, status, and branch."),
        ),
        group="ops",
    ),
    CellSpec(
        stem="upgrade_cell",
        priority=100,
        commands=("upgrade",),
        exports=("cmd_upgrade",),
        help_by_command=(
            ("upgrade", "Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations."),
        ),
        group="ops",
    ),
    CellSpec(
        stem="upgrade_github_cell",
        priority=100,
        commands=(),
        exports=("_cmd_upgrade_from_github",),
        help_by_command=(),
        group="ops",
    ),
)

_BUILTIN_SPEC_BY_STEM: dict[str, CellSpec] = {s.stem: s for s in _BUILTIN_CELL_SPECS}
_SHIPPED_CLI_CELL_NAMES: frozenset[str] = frozenset(_BUILTIN_SPEC_BY_STEM.keys())

_REGISTRY_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()
_CELL_MODULES: list[types.ModuleType] | None = None
_HELPER_MODULES: list[types.ModuleType] | None = None
_BUILTIN_CLI_CELL_MODULES: dict[str, types.ModuleType] = {}
_DISCOVERY_ERRORS: list[dict[str, str]] = []


def get_builtin_cell_specs() -> tuple[CellSpec, ...]:
    """Return declarative lazy descriptors for all built-in CLI cell modules."""
    return _BUILTIN_CELL_SPECS


def get_builtin_cell_command_help() -> dict[str, str]:
    """Return command -> help summary mapping from lazy descriptors (ZERO imports)."""
    help_map: dict[str, str] = {}
    for spec in _BUILTIN_CELL_SPECS:
        for cmd_name, desc in spec.help_by_command:
            help_map.setdefault(cmd_name, desc)
    return help_map


def clear_cli_cell_cache() -> None:
    """Clear cached cell and helper discovery state."""
    global _CELL_MODULES, _HELPER_MODULES
    with _REGISTRY_LOCK:
        _CELL_MODULES = None
        _HELPER_MODULES = None
        _BUILTIN_CLI_CELL_MODULES.clear()
        _DISCOVERY_ERRORS.clear()


def _record_discovery_error(
    module_name: str,
    exc: BaseException,
    *,
    strict: bool,
    sink: list[dict[str, str]] | None = None,
) -> None:
    entry = {
        "module": module_name,
        "type": type(exc).__name__,
        "error": str(exc),
    }
    if sink is not None:
        sink.append(entry)
    else:
        with _REGISTRY_LOCK:
            _DISCOVERY_ERRORS.append(entry)
    warnings.warn(
        f"Failed to load CLI cell '{module_name}': {type(exc).__name__}: {exc}",
        RuntimeWarning,
        stacklevel=3,
    )
    if strict:
        if sink is not None:
            with _REGISTRY_LOCK:
                _DISCOVERY_ERRORS.append(entry)
        raise exc


def _cell_priority(mod: types.ModuleType) -> int:
    raw = getattr(mod, "PRIORITY", _DEFAULT_PRIORITY)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_PRIORITY


def _iter_submodule_names(*, include_private: bool) -> list[str]:
    pkg_dir = str(Path(__file__).resolve().parent)
    names: list[str] = []
    for info in pkgutil.iter_modules([pkg_dir]):
        if info.ispkg:
            continue
        name = info.name
        if name == "__init__":
            continue
        if include_private:
            if not name.startswith("_"):
                continue
        else:
            if name.startswith("_"):
                continue
        names.append(name)
    names.sort()
    return names


def _load_submodule(stem: str, *, reload: bool) -> types.ModuleType:
    full_name = f"{__name__}.{stem}"
    if reload:
        with _RELOAD_LOCK:
            mod = importlib.import_module(full_name)
            return importlib.reload(mod)
    return importlib.import_module(full_name)


def discover_cli_cells(reload: bool = False, strict: bool = False) -> list[types.ModuleType]:
    """Discover non-underscore CLI cell modules in deterministic priority order."""
    global _CELL_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _CELL_MODULES is not None:
                return list(_CELL_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=False):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=strict, sink=local_errors)

    loaded.sort(key=lambda m: (_cell_priority(m), m.__name__))
    with _REGISTRY_LOCK:
        _CELL_MODULES = loaded
        if reload:
            _DISCOVERY_ERRORS[:] = local_errors
        elif local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _discover_helper_modules(reload: bool = False) -> list[types.ModuleType]:
    """Discover private ``_*.py`` helper modules for backward-compatible attribute resolution."""
    global _HELPER_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _HELPER_MODULES is not None:
                return list(_HELPER_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=True):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=False, sink=local_errors)

    with _REGISTRY_LOCK:
        _HELPER_MODULES = loaded
        if local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _accepts_skip_cmds(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return True
    if any(p.name == "skip_cmds" and p.kind == inspect.Parameter.KEYWORD_ONLY for p in params):
        return True
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    return False


def _emit_cli_cell_receipt(
    organ_id: str,
    *,
    activation_mechanism: str,
    summary: str,
    detail_extra: dict[str, Any] | None = None,
    effective: bool = True,
    provenance: str = "live_execution",
    ops_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Fail-open capability ledger receipt emitter for CLI cell registration and dispatch."""
    try:
        if (
            ops_dir is None
            and not os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
            and not (Path.cwd() / ".ops").is_dir()
        ):
            return None
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        decision_contract: dict[str, Any] = {
            "producer_id": organ_id,
            "consumer_id": "fractalpus.cli",
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        if effective:
            decision_effect: dict[str, Any] | None = {
                "claimed_state": "EFFECTIVE",
                "behavioral_delta": {
                    "changed": True,
                    "certified_by": "fractalpus.cli",
                    "summary": summary,
                    **(detail_extra or {}),
                },
            }
            detail: dict[str, Any] | None = None
        else:
            decision_effect = None
            detail = {**(detail_extra or {}), "summary": summary}

        receipt = record_organ_activation(
            organ_id,
            phase="cli",
            invoked=True,
            effective=effective,
            detail=detail,
            ops_dir=ops_dir,
            provenance=provenance,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
        return receipt
    except Exception:
        return None


def register_all_cli_cells(subparsers: Any, *, skip_cmds: set[str] | frozenset[str] | None = None) -> list[str]:
    """Invoke ``register_parser`` on all discovered CLI cell modules."""
    registered: list[str] = []
    effective_count = 0
    builtin_count = 0
    dropin_count = 0
    skip_set = set(skip_cmds) if skip_cmds is not None else set()
    for mod in discover_cli_cells():
        fn = getattr(mod, "register_parser", None)
        if not callable(fn):
            continue
        choices_obj = getattr(subparsers, "choices", None)
        before_choices = set(choices_obj.keys()) if isinstance(choices_obj, dict) else None
        if _accepts_skip_cmds(fn):
            fn(subparsers, skip_set)
        else:
            fn(subparsers)
        after_choices = set(choices_obj.keys()) if isinstance(choices_obj, dict) else None
        registered.append(mod.__name__)
        if before_choices is not None and after_choices is not None:
            added_cmds: list[str] | None = sorted(after_choices - before_choices)
            if not added_cmds:
                continue
        else:
            added_cmds = None
        effective_count += 1
        stem = mod.__name__.rsplit(".", 1)[-1]
        is_builtin = stem in _SHIPPED_CLI_CELL_NAMES or stem in _BUILTIN_CLI_CELL_MODULES
        if is_builtin:
            builtin_count += 1
        else:
            dropin_count += 1
        detail_extra: dict[str, Any] = {
            "builtin": is_builtin,
            "registered_index": len(registered) - 1,
            "skipped_count": len(skip_set),
        }
        if added_cmds is not None:
            detail_extra["added_cmds"] = added_cmds
        _emit_cli_cell_receipt(
            mod.__name__,
            activation_mechanism="cli_cells.register_all_cli_cells",
            summary=f"Registered CLI parser for {stem}",
            detail_extra=detail_extra,
            effective=True,
        )
    if effective_count:
        _emit_cli_cell_receipt(
            "fractalpus.commands.cli_cells",
            activation_mechanism="cli_cells.register_all_cli_cells",
            summary=f"Registered {effective_count} CLI cell parsers",
            detail_extra={
                "registered_count": effective_count,
                "builtin_count": builtin_count,
                "dropin_count": dropin_count,
                "skipped_count": len(skip_set),
            },
            effective=True,
        )
    return registered


def _load_builtin_cell(stem: str, *, reload: bool = False) -> types.ModuleType | None:
    """Lazily load and cache a single built-in CLI cell module by stem."""
    if not reload:
        with _REGISTRY_LOCK:
            cached = _BUILTIN_CLI_CELL_MODULES.get(stem)
            if cached is not None:
                return cached
    full_name = f"{__name__}.{stem}"
    try:
        mod = _load_submodule(stem, reload=reload)
    except Exception as exc:
        _record_discovery_error(full_name, exc, strict=False)
        return None
    with _REGISTRY_LOCK:
        _BUILTIN_CLI_CELL_MODULES[stem] = mod
    return mod


def _iter_dropin_stems() -> list[str]:
    """Return sorted non-underscore submodule stems not in built-in lazy descriptors."""
    return [
        stem
        for stem in _iter_submodule_names(include_private=False)
        if stem not in _SHIPPED_CLI_CELL_NAMES
    ]


def _dispatch_one_cell(mod: types.ModuleType, raw_argv: list[str], *, is_builtin: bool) -> int | None:
    fn = getattr(mod, "passthrough_dispatch", None)
    if not callable(fn):
        return None
    result = fn(raw_argv)
    if result is None:
        return None
    exit_code = int(result)
    cmd = raw_argv[0] if raw_argv else ""
    is_dry_run = "--dry-run" in raw_argv
    is_help = "--help" in raw_argv or "-h" in raw_argv
    provenance = "dry_run" if is_dry_run else "live_execution"
    effective = exit_code == 0 and not is_dry_run and not is_help
    _emit_cli_cell_receipt(
        mod.__name__,
        activation_mechanism="cli_cells.dispatch_cli_cells_passthrough",
        summary=f"Dispatched passthrough command '{cmd}'",
        detail_extra={
            "builtin": is_builtin,
            "command": cmd,
            "exit_code": exit_code,
            "dry_run": is_dry_run,
            "help": is_help,
        },
        effective=effective,
        provenance=provenance,
    )
    return exit_code


def dispatch_cli_cells_passthrough(raw_argv: list[str]) -> int | None:
    """Dispatch ``raw_argv`` through cell ``passthrough_dispatch`` hooks in PRIORITY order.

    Loads ONLY matching built-in cell modules for ``raw_argv[0]`` instead of
    eagerly importing all 11 built-in cells.
    """
    if not raw_argv:
        return None

    with _REGISTRY_LOCK:
        cached_all = list(_CELL_MODULES) if _CELL_MODULES is not None else None
    if cached_all is not None:
        for mod in cached_all:
            stem = mod.__name__.rsplit(".", 1)[-1]
            is_builtin = stem in _SHIPPED_CLI_CELL_NAMES or stem in _BUILTIN_CLI_CELL_MODULES
            code = _dispatch_one_cell(mod, raw_argv, is_builtin=is_builtin)
            if code is not None:
                return code
        return None

    lead_cmd = raw_argv[0]
    matching_builtins = [
        spec for spec in _BUILTIN_CELL_SPECS if lead_cmd in spec.passthrough_commands
    ]
    dropin_stems = _iter_dropin_stems()

    if not matching_builtins and not dropin_stems:
        return None

    if not dropin_stems:
        for spec in sorted(matching_builtins, key=lambda s: (s.priority, s.stem)):
            mod = _load_builtin_cell(spec.stem)
            if mod is None:
                continue
            code = _dispatch_one_cell(mod, raw_argv, is_builtin=True)
            if code is not None:
                return code
        return None

    # Drop-in cells exist: load matching built-ins plus drop-in cells and preserve PRIORITY order.
    candidates: list[tuple[int, str, types.ModuleType, bool]] = []
    for spec in matching_builtins:
        mod = _load_builtin_cell(spec.stem)
        if mod is not None:
            candidates.append((_cell_priority(mod), mod.__name__, mod, True))
    for stem in dropin_stems:
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=False)
            candidates.append((_cell_priority(mod), mod.__name__, mod, False))
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=False)
    candidates.sort(key=lambda item: (item[0], item[1]))
    for _prio, _name, mod, is_builtin in candidates:
        code = _dispatch_one_cell(mod, raw_argv, is_builtin=is_builtin)
        if code is not None:
            return code
    return None


def resolve_cli_cell_attr(name: str) -> Any:
    """Resolve an exported attribute from discovered cells, then ``_*.py`` helper modules.

    Raises ``AttributeError`` if no module exports ``name`` via ``BACKWARD_COMPAT_EXPORTS``.
    """
    with _REGISTRY_LOCK:
        cached_all = list(_CELL_MODULES) if _CELL_MODULES is not None else None
    if cached_all is None:
        for spec in _BUILTIN_CELL_SPECS:
            if name in spec.exports:
                mod = _load_builtin_cell(spec.stem)
                if mod is not None:
                    exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
                    if name in exports and hasattr(mod, name):
                        return getattr(mod, name)
        for stem in _iter_dropin_stems():
            full_name = f"{__name__}.{stem}"
            try:
                mod = _load_submodule(stem, reload=False)
            except Exception as exc:
                _record_discovery_error(full_name, exc, strict=False)
                continue
            exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
            if name in exports and hasattr(mod, name):
                return getattr(mod, name)
    else:
        for mod in cached_all:
            exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
            if name in exports and hasattr(mod, name):
                return getattr(mod, name)
    for mod in _discover_helper_modules():
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
        if name in exports and hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"CLI cells do not export attribute {name!r}")


def get_cli_cell_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of recorded CLI cell discovery errors."""
    with _REGISTRY_LOCK:
        return [dict(entry) for entry in _DISCOVERY_ERRORS]


__all__ = [
    "CellSpec",
    "clear_cli_cell_cache",
    "discover_cli_cells",
    "dispatch_cli_cells_passthrough",
    "get_builtin_cell_command_help",
    "get_builtin_cell_specs",
    "get_cli_cell_discovery_errors",
    "register_all_cli_cells",
    "resolve_cli_cell_attr",
]
