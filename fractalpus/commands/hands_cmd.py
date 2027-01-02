"""Cellular CLI command: ``fractalpus hands`` (alias: ``fractalpus ghost-hands``).

Thin backward-compatible facade over :mod:`fractalpus.commands.hands_cells`.
Shared infrastructure helpers remain accessed through
:func:`fractalpus.commands._shared.get_cli_module` so monkeypatching on
``scripts.fractalpus_cli`` continues to work seamlessly.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec, register_command
from fractalpus.commands.hands_cells.native_runner import (
    GH_BUILD_HINT as _GH_BUILD_HINT,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_DAEMON_ADDR_ENV_VAR as _GH_DAEMON_ADDR_ENV_VAR,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_KILL_SWITCH_ENV_VAR as _GH_KILL_SWITCH_ENV_VAR,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_KILL_SWITCH_GATED_COMMANDS as _GH_KILL_SWITCH_GATED_COMMANDS,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_KILL_SWITCH_TRUE_VALUES as _GH_KILL_SWITCH_TRUE_VALUES,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_LIVE_COMMANDS as _GH_LIVE_COMMANDS,
)
from fractalpus.commands.hands_cells.native_runner import (
    GH_TELEMETRY_COMMANDS as _GH_TELEMETRY_COMMANDS,
)
from fractalpus.commands.hands_cells.native_runner import (
    assert_kill_switch_clear as _assert_kill_switch_clear,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_append_outcome as _gh_append_outcome,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_check_authorization as _gh_check_authorization,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_discover_repo_root as _gh_discover_repo_root,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_is_kill_switch_engaged as _gh_is_kill_switch_engaged,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_load_context as _gh_load_context,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_probe_daemon as _gh_probe_daemon,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_run_native as _cell_gh_run_native,
)
from fractalpus.commands.hands_cells.native_runner import (
    gh_status_is_unhealthy as _gh_status_is_unhealthy,
)
from fractalpus.commands.hands_cells.native_runner import (
    ghost_hands_organ_catalog as _ghost_hands_organ_catalog,  # noqa: F401
)
from fractalpus.commands.hands_cells.parsers import (
    HANDS_MODE_CHOICES as _HANDS_MODE_CHOICES,
)
from fractalpus.commands.hands_cells.parsers import (
    HANDS_TIER_CHOICES as _HANDS_TIER_CHOICES,
)
from fractalpus.commands.hands_cells.parsers import (
    register_extended_hands_parser as _cell_register_extended_hands_parser,
)
from fractalpus.commands.hands_cells.parsers import (
    register_hands_subparser as _cell_register_hands_subparser,
)
from fractalpus.commands.hands_cells.preflight_errors import (
    classify_preflight_error,
    emit_preflight_error,
    enrich_receipt_with_remediation,
    format_preflight_error_human,
    format_preflight_error_payload,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    DEFAULT_ARM_FOREGROUND_TTL_SECONDS as _DEFAULT_ARM_FOREGROUND_TTL_SECONDS,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    HANDS_PATH_FIELDS as _HANDS_PATH_FIELDS,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    default_mask_home_path as _default_mask_home_path,  # noqa: F401
)
from fractalpus.commands.hands_cells.status_sanitize import (
    discover_real_browser_binary as _discover_real_browser_binary,  # noqa: F401
)
from fractalpus.commands.hands_cells.status_sanitize import (
    enrich_foreground_copilot_payload as _enrich_foreground_copilot_payload,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    enrich_hands_status_payload as _cell_enrich_hands_status_payload,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    hands_exit_code as _hands_exit_code,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    hands_is_policy_paused_or_blocked as _hands_is_policy_paused_or_blocked,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    normalize_hands_status_keys as _normalize_hands_status_keys,  # noqa: F401
)
from fractalpus.commands.hands_cells.status_sanitize import (
    sanitize_hands_mapping as _sanitize_hands_mapping,
)
from fractalpus.commands.hands_cells.status_sanitize import (
    sanitize_hands_payload as _sanitize_hands_payload,
)
from fractalpus.commands.hands_cells.subcommands import (
    MULTI_PLATFORMS as _MULTI_PLATFORMS,  # noqa: F401
)
from fractalpus.commands.hands_cells.subcommands import (
    SINGLE_PLATFORMS as _SINGLE_PLATFORMS,  # noqa: F401
)
from fractalpus.commands.hands_cells.subcommands import (
    backends_add_common_args as _backends_add_common_args,  # noqa: F401
)
from fractalpus.commands.hands_cells.subcommands import (
    backends_format_report_line as _backends_format_report_line,  # noqa: F401
)
from fractalpus.commands.hands_cells.subcommands import (
    backends_resolve_platform as _backends_resolve_platform,  # noqa: F401
)
from fractalpus.commands.hands_cells.subcommands import (
    cmd_gh_ab_diff,
    cmd_gh_auth,
    cmd_gh_cdp,
    cmd_gh_check_frames,
    cmd_gh_compare,
    cmd_gh_counterfactual,
    cmd_gh_defect,
    cmd_gh_digest,
    cmd_gh_dispatch,
    cmd_gh_find,
    cmd_gh_hunt,
    cmd_gh_index,
    cmd_gh_modality,
    cmd_gh_pool,
    cmd_gh_replay,
    cmd_gh_review_ux,
    cmd_gh_scout,
    cmd_gh_validate_trace,
    cmd_gh_visual_gate,
    cmd_gh_visual_qa,
    cmd_ghost_hands_kill_switch,
    cmd_hands_backends,
    cmd_hands_seats,
)
from fractalpus.commands.hands_cells.subcommands import (
    cmd_hands_spine as _cell_cmd_hands_spine,
)
from fractalpus.commands.hands_cells.subcommands import (
    emit_gh_frame_io_error as _emit_gh_frame_io_error,
)
from fractalpus.commands.hands_cells.subcommands import (
    gh_emit_error as _gh_emit_error,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    format_hands_human as _format_hands_human,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_binary_names as _gh_binary_names,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_build_outcome_record as _gh_build_outcome_record,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_get_caller_tier as _gh_get_caller_tier,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_hwnd_is_allowlisted as _gh_hwnd_is_allowlisted,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import gh_median as _gh_median
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_parse_daemon_addr as _gh_parse_daemon_addr,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_parse_hwnd_int as _gh_parse_hwnd_int,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_parse_json_stdout as _gh_parse_json_stdout,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_resolve_path as _gh_resolve_path,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    gh_utc_now_iso as _gh_utc_now_iso,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    positive_int as _positive_int,
)

_BACKENDS_ORGAN_ID = "fractalpus.commands.hands_cmd"


def _gh_resolve_binary(repo_root: Path) -> Path | None:
    """Discover ``ghost-hands-cli(.exe)`` in cross-OS priority order."""
    for env_key in ("FRACTALPUS_GHOST_HANDS_CLI_BIN", "FRACTALPUS_GHOST_HANDS_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    names = _gh_binary_names()
    search_dirs: list[Path] = [
        Path(repo_root) / "crates" / "fractalpus-ghost-hands" / "target" / "release",
        Path(repo_root) / "crates" / "fractalpus-ghost-hands" / "target" / "debug",
        Path.home() / ".local" / "bin",
        Path.home() / ".config" / "fractalpus" / "bin",
    ]
    for directory in search_dirs:
        for name in names:
            cand = directory / name
            if cand.is_file():
                return cand

    for name in names:
        found = shutil.which(name)
        if found:
            cand = Path(found)
            if cand.is_file():
                return cand
    return None


def _gh_run_native(args: argparse.Namespace, command: str) -> int:
    return _cell_gh_run_native(
        args,
        command,
        load_context_fn=_gh_load_context,
        resolve_binary_fn=_gh_resolve_binary,
        is_kill_switch_engaged_fn=_gh_is_kill_switch_engaged,
        check_authorization_fn=_gh_check_authorization,
        probe_daemon_fn=_gh_probe_daemon,
    )


def cmd_gh_status(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "status")


def cmd_gh_topology(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "topology")


def cmd_gh_capture(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "capture")


def cmd_gh_probe(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "probe")


def cmd_gh_operator(args: argparse.Namespace) -> int:
    return _gh_run_native(args, "operator")


_GH_PASSTHROUGH_DISPATCH = {"scout": cmd_gh_scout}


def dispatch_gh_passthrough(argv: list[str]) -> int | None:
    """Dispatch Ghost Hands passthrough subcommands (``scout``)."""
    if len(argv) >= 2 and argv[0] in ("hands", "ghost-hands") and argv[1] in _GH_PASSTHROUGH_DISPATCH:
        return int(_GH_PASSTHROUGH_DISPATCH[argv[1]](argparse.Namespace(gh_extra_args=list(argv[2:]))))
    if len(argv) >= 1 and argv[0] in _GH_PASSTHROUGH_DISPATCH:
        return int(_GH_PASSTHROUGH_DISPATCH[argv[0]](argparse.Namespace(gh_extra_args=list(argv[1:]))))
    return None


def _load_autonomic_bootstrap() -> Any:
    return None


def load_autonomic_bootstrap() -> Any:
    return _load_autonomic_bootstrap()


def _enrich_hands_status_payload(
    payload: dict[str, Any],
    repo_root: Path,
    elapsed_ms: float,
) -> dict[str, Any]:
    return _cell_enrich_hands_status_payload(
        payload,
        repo_root,
        elapsed_ms,
        resolve_binary_fn=_gh_resolve_binary,
    )


def cmd_hands(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "hands_command", "") or "")
    as_json = bool(getattr(args, "json", False))
    if subcmd in ("chaos-probes", "facade"):
        if subcmd == "chaos-probes":
            payload: dict[str, Any] = {
                "ok": False,
                "error": "legacy dogfood_chaos_probes retired in ghost_hands 8-module core reset",
            }
            payload = enrich_receipt_with_remediation(payload, command=subcmd)
            exit_code = 1
        else:
            from fractalpus.ghost_hands import orchestrator

            raw_status = orchestrator.status()
            payload = raw_status if isinstance(raw_status, dict) else {"ok": True, "result": raw_status}
            exit_code = 0 if payload.get("ok", True) else 1
        if as_json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(_format_hands_human(subcmd, payload))
        return exit_code

    ab = load_autonomic_bootstrap()
    if ab is None:
        return emit_preflight_error(
            subcmd or "hands",
            "Use fractalpus.ghost_hands.orchestrator for the 8-module Ghost Hands core.",
            as_json=as_json,
            code="core_reset_compat",
            exit_code=1,
        )

    try:
        if subcmd == "status":
            t0 = time.perf_counter()
            payload = ab.probe_ghost_hands_readiness(
                repo_root=args.repo,
                use_cache=not args.no_cache,
                cdp_host=args.host,
                cdp_port=args.port,
                probe_cdp_socket=not args.no_cdp_probe,
            )
            t1 = time.perf_counter()
            if isinstance(payload, dict):
                payload = _enrich_hands_status_payload(payload, Path(args.repo), (t1 - t0) * 1000.0)
        elif subcmd == "desktop":
            arm_fg = bool(getattr(args, "arm_foreground", False) or getattr(args, "copilot_armed", False))
            arm_fg_ttl = getattr(args, "arm_foreground_ttl", None)
            payload = ab.dispatch_hands_desktop(
                app=args.app,
                actions=args.action or None,
                desktop_tier=args.tier,
                repo_root=args.repo,
                dry_run=args.dry_run,
                copilot_armed=arm_fg,
            )
            payload = _enrich_foreground_copilot_payload(payload, arm_fg=arm_fg, arm_fg_ttl=arm_fg_ttl)
        elif subcmd == "act":
            arm_fg = bool(getattr(args, "arm_foreground", False) or getattr(args, "copilot_armed", False))
            arm_fg_ttl = getattr(args, "arm_foreground_ttl", None)
            payload = ab.dispatch_hands_act(
                goal=args.goal,
                surface=args.surface,
                app=args.app,
                urls=args.urls,
                desktop_tier=args.tier,
                mode=args.mode,
                max_tabs=args.max_tabs,
                repo_root=args.repo,
                dry_run=args.dry_run,
                copilot_armed=arm_fg,
            )
            payload = _enrich_foreground_copilot_payload(payload, arm_fg=arm_fg, arm_fg_ttl=arm_fg_ttl)
        elif subcmd == "windows":
            payload = ab.discover_desktop_windows(
                repo_root=args.repo,
                desktop_tier=args.tier,
                query=args.query,
            )
        elif subcmd == "capture":
            payload = ab.capture_desktop_surface(
                repo_root=args.repo,
                app=args.app,
                hwnd=args.hwnd,
                desktop_tier=args.tier,
                out_path=args.out,
            )
        elif subcmd == "browse":
            payload = ab.dispatch_hands_browse(
                urls=args.urls,
                query=args.query,
                max_tabs=args.max_tabs,
                mode=args.mode,
                repo_root=args.repo,
                dry_run=args.dry_run,
            )
        elif subcmd == "attach":
            payload = ab.dispatch_hands_attach(
                port=args.port,
                host=args.host,
                repo_root=args.repo,
            )
        elif subcmd == "policy":
            arm_fg = bool(getattr(args, "arm_foreground", False) or getattr(args, "copilot_armed", False))
            arm_fg_ttl = getattr(args, "arm_foreground_ttl", None)
            policy_ctx: dict[str, Any] = {
                "copilot_armed": arm_fg,
                "arm_foreground": arm_fg,
            }
            if arm_fg:
                policy_ctx["arm_foreground_ttl"] = (
                    float(arm_fg_ttl) if arm_fg_ttl is not None else float(_DEFAULT_ARM_FOREGROUND_TTL_SECONDS)
                )
            payload = ab.evaluate_hands_policy(
                action=args.action,
                target=args.target,
                surface=args.surface,
                desktop_tier=args.tier,
                repo_root=args.repo,
                context=policy_ctx,
            )
            payload = _enrich_foreground_copilot_payload(payload, arm_fg=arm_fg, arm_fg_ttl=arm_fg_ttl)
        else:
            payload = {"ok": False, "error": f"unknown_hands_command: {subcmd}"}
    except Exception as exc:  # noqa: BLE001 — surface structured pre-flight error without raw traceback
        return emit_preflight_error(subcmd or "hands", exc, as_json=as_json)

    if not isinstance(payload, dict):
        payload = {"ok": False, "result": payload}
    else:
        payload = _sanitize_hands_payload(payload, ab)
        payload = enrich_receipt_with_remediation(payload, command=subcmd)

    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        rc_preview = _hands_exit_code(subcmd, payload)
        if rc_preview != 0 and payload.get("remediation_hint") and (payload.get("error") or payload.get("ok") is False):
            err_msg = str(payload.get("error") or payload.get("reason") or f"{subcmd} failed")
            sys.stderr.write(format_preflight_error_human(subcmd, err_msg) + "\n")
        else:
            print(_format_hands_human(subcmd, payload))
    return _hands_exit_code(subcmd, payload)


def _handler_map() -> dict[str, Any]:
    return {
        "cmd_hands": cmd_hands,
        "cmd_gh_status": cmd_gh_status,
        "cmd_gh_topology": cmd_gh_topology,
        "cmd_gh_capture": cmd_gh_capture,
        "cmd_gh_probe": cmd_gh_probe,
        "cmd_gh_operator": cmd_gh_operator,
        "cmd_gh_replay": cmd_gh_replay,
        "cmd_gh_auth": cmd_gh_auth,
        "cmd_ghost_hands_kill_switch": cmd_ghost_hands_kill_switch,
        "cmd_gh_visual_qa": cmd_gh_visual_qa,
        "cmd_gh_find": cmd_gh_find,
        "cmd_gh_index": cmd_gh_index,
        "cmd_gh_pool": cmd_gh_pool,
        "cmd_gh_dispatch": cmd_gh_dispatch,
        "cmd_gh_hunt": cmd_gh_hunt,
        "cmd_gh_counterfactual": cmd_gh_counterfactual,
        "cmd_gh_ab_diff": cmd_gh_ab_diff,
        "cmd_gh_validate_trace": cmd_gh_validate_trace,
        "cmd_gh_scout": cmd_gh_scout,
        "cmd_gh_defect": cmd_gh_defect,
        "cmd_gh_visual_gate": cmd_gh_visual_gate,
        "cmd_gh_cdp": cmd_gh_cdp,
        "cmd_gh_modality": cmd_gh_modality,
        "cmd_gh_review_ux": cmd_gh_review_ux,
        "cmd_gh_check_frames": cmd_gh_check_frames,
        "cmd_gh_compare": cmd_gh_compare,
        "cmd_gh_digest": cmd_gh_digest,
        "cmd_hands_backends": cmd_hands_backends,
        "cmd_hands_seats": cmd_hands_seats,
        "cmd_hands_spine": cmd_hands_spine,
    }


def register_extended_hands_parser(
    sub: argparse._SubParsersAction[Any],
    *,
    command_name: str = "hands",
) -> argparse.ArgumentParser:
    return _cell_register_extended_hands_parser(
        sub,
        handlers=_handler_map(),
        command_name=command_name,
    )


def _register_hands_subparser(
    subparsers: argparse._SubParsersAction[Any],
    *,
    command_name: str = "hands",
) -> None:
    _cell_register_hands_subparser(
        subparsers,
        handlers=_handler_map(),
        command_name=command_name,
    )


def _register_ghost_hands_alias_subparser(subparsers: argparse._SubParsersAction[Any]) -> None:
    _register_hands_subparser(subparsers, command_name="ghost-hands")


def cmd_hands_spine(args: argparse.Namespace) -> int:
    """Inspect unified multi-seat spine health and latency telemetry."""
    from fractalpus.ghost_hands.multi_seat_spine import MultiSeatSpine

    return _cell_cmd_hands_spine(args, spine_cls=MultiSeatSpine)


COMMAND_SPEC = CommandSpec(
    name="hands",
    help=(
        "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
        "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
        "+ parallel real browsers."
    ),
    register_parser=_register_hands_subparser,
    handler=cmd_hands,
    group="ghost-hands",
)

register_command(
    CommandSpec(
        name="ghost-hands",
        help=(
            "Alias for 'hands' — universal Ghost Hands actuation across native OS "
            "desktop apps/GUIs and parallel real browsers."
        ),
        register_parser=_register_ghost_hands_alias_subparser,
        handler=cmd_hands,
        group="ghost-hands",
    )
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    # Ghost Hands constants
    "_GH_BUILD_HINT",
    "_GH_TELEMETRY_COMMANDS",
    "_GH_KILL_SWITCH_GATED_COMMANDS",
    "_GH_LIVE_COMMANDS",
    "_GH_KILL_SWITCH_ENV_VAR",
    "_GH_KILL_SWITCH_TRUE_VALUES",
    "_GH_DAEMON_ADDR_ENV_VAR",
    # Ghost Hands helpers & handlers
    "_gh_discover_repo_root",
    "_gh_is_kill_switch_engaged",
    "_gh_parse_hwnd_int",
    "_gh_hwnd_is_allowlisted",
    "_gh_get_caller_tier",
    "_gh_check_authorization",
    "_gh_utc_now_iso",
    "_gh_resolve_path",
    "_gh_load_context",
    "_gh_resolve_binary",
    "_gh_parse_daemon_addr",
    "_gh_probe_daemon",
    "_gh_append_outcome",
    "_gh_build_outcome_record",
    "_gh_parse_json_stdout",
    "_gh_median",
    "cmd_ghost_hands_kill_switch",
    "cmd_gh_auth",
    "cmd_gh_replay",
    "_gh_status_is_unhealthy",
    "_gh_run_native",
    "cmd_gh_status",
    "cmd_gh_topology",
    "cmd_gh_capture",
    "cmd_gh_probe",
    "cmd_gh_operator",
    "_gh_emit_error",
    "_assert_kill_switch_clear",
    "cmd_gh_visual_qa",
    "cmd_gh_find",
    "cmd_gh_index",
    "cmd_gh_pool",
    "cmd_gh_dispatch",
    "cmd_gh_hunt",
    "cmd_gh_counterfactual",
    "cmd_gh_ab_diff",
    "cmd_gh_validate_trace",
    "cmd_gh_scout",
    "cmd_gh_defect",
    "cmd_gh_visual_gate",
    "cmd_gh_cdp",
    "cmd_gh_modality",
    "cmd_gh_review_ux",
    "_emit_gh_frame_io_error",
    "cmd_gh_check_frames",
    "cmd_gh_compare",
    "cmd_gh_digest",
    # Ghost Hands constants, helpers, handler & subparser
    "_load_autonomic_bootstrap",
    "_hands_is_policy_paused_or_blocked",
    "_HANDS_PATH_FIELDS",
    "_sanitize_hands_mapping",
    "_sanitize_hands_payload",
    "_positive_int",
    "_hands_exit_code",
    "_format_hands_human",
    "cmd_hands",
    "_HANDS_TIER_CHOICES",
    "_HANDS_MODE_CHOICES",
    "_register_hands_subparser",
)

__all__ = [
    "COMMAND_SPEC",
    "_GH_BUILD_HINT",
    "_GH_DAEMON_ADDR_ENV_VAR",
    "_GH_KILL_SWITCH_ENV_VAR",
    "_GH_KILL_SWITCH_GATED_COMMANDS",
    "_GH_KILL_SWITCH_TRUE_VALUES",
    "_GH_LIVE_COMMANDS",
    "_GH_TELEMETRY_COMMANDS",
    "_HANDS_MODE_CHOICES",
    "_HANDS_PATH_FIELDS",
    "_HANDS_TIER_CHOICES",
    "_assert_kill_switch_clear",
    "_emit_gh_frame_io_error",
    "_format_hands_human",
    "_gh_append_outcome",
    "_gh_build_outcome_record",
    "_gh_check_authorization",
    "_gh_discover_repo_root",
    "_gh_emit_error",
    "_gh_get_caller_tier",
    "_gh_hwnd_is_allowlisted",
    "_gh_is_kill_switch_engaged",
    "_gh_load_context",
    "_gh_median",
    "_gh_parse_daemon_addr",
    "_gh_parse_hwnd_int",
    "_gh_parse_json_stdout",
    "_gh_probe_daemon",
    "_gh_resolve_binary",
    "_gh_resolve_path",
    "_gh_run_native",
    "_gh_status_is_unhealthy",
    "_gh_utc_now_iso",
    "_hands_exit_code",
    "_hands_is_policy_paused_or_blocked",
    "_load_autonomic_bootstrap",
    "_positive_int",
    "_register_hands_subparser",
    "_sanitize_hands_mapping",
    "_sanitize_hands_payload",
    "classify_preflight_error",
    "cmd_gh_ab_diff",
    "cmd_gh_auth",
    "cmd_gh_capture",
    "cmd_gh_cdp",
    "cmd_gh_check_frames",
    "cmd_gh_compare",
    "cmd_gh_counterfactual",
    "cmd_gh_defect",
    "cmd_gh_digest",
    "cmd_gh_dispatch",
    "cmd_gh_find",
    "cmd_gh_hunt",
    "cmd_gh_index",
    "cmd_gh_modality",
    "cmd_gh_operator",
    "cmd_gh_pool",
    "cmd_gh_probe",
    "cmd_gh_replay",
    "cmd_gh_review_ux",
    "cmd_gh_scout",
    "cmd_gh_status",
    "cmd_gh_topology",
    "cmd_gh_validate_trace",
    "cmd_gh_visual_gate",
    "cmd_gh_visual_qa",
    "cmd_ghost_hands_kill_switch",
    "cmd_hands",
    "dispatch_gh_passthrough",
    "emit_preflight_error",
    "enrich_receipt_with_remediation",
    "format_preflight_error_human",
    "format_preflight_error_payload",
    "load_autonomic_bootstrap",
    "register_extended_hands_parser",
]
