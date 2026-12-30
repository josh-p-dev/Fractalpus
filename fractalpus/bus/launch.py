"""Cellular facade and registration for launch, launch-one, and launch-sniper subcommands."""
from __future__ import annotations

import os
import time
from collections.abc import Callable

from fractalpus.bus import register_bus_command
from fractalpus.bus import resolve_org_bus as resolve_org_bus
from fractalpus.bus.launch_cells import launch_facade as launch_facade
from fractalpus.bus.launch_cells.batch_dispatch import (
    execute_batch_rpcs as execute_batch_rpcs,
)
from fractalpus.bus.launch_cells.batch_dispatch import (
    run_batch_lane_rpc as run_batch_lane_rpc,
)
from fractalpus.bus.launch_cells.batch_finalize import (
    emit_batch_summary_and_raise as emit_batch_summary_and_raise,
)
from fractalpus.bus.launch_cells.batch_finalize import (
    finalize_batch_launched_lanes as finalize_batch_launched_lanes,
)
from fractalpus.bus.launch_cells.batch_planning import (
    run_post_reserve_planning as run_post_reserve_planning,
)
from fractalpus.bus.launch_cells.batch_preflight import (
    prepare_manifest_lanes_outside_lock as prepare_manifest_lanes_outside_lock,
)
from fractalpus.bus.launch_cells.batch_preflight import (
    run_batch_initial_checks as run_batch_initial_checks,
)
from fractalpus.bus.launch_cells.batch_preflight import (
    validate_manifest_snapshot_candidates as validate_manifest_snapshot_candidates,
)
from fractalpus.bus.launch_cells.batch_reserve import (
    reserve_manifest_lanes_locked as reserve_manifest_lanes_locked,
)
from fractalpus.bus.launch_cells.batch_runner import cmd_launch as _cmd_launch_impl
from fractalpus.bus.launch_cells.cli import _cmd_launch as _cmd_launch
from fractalpus.bus.launch_cells.cli import _cmd_launch_one as _cmd_launch_one
from fractalpus.bus.launch_cells.cli import (
    register_launch_commands as _register_launch_commands_impl,
)
from fractalpus.bus.launch_cells.constants import (
    _COORDINATOR_LEVELS as _COORDINATOR_LEVELS,
)
from fractalpus.bus.launch_cells.constants import (
    _COORDINATOR_ROLES as _COORDINATOR_ROLES,
)
from fractalpus.bus.launch_cells.constants import (
    _DEFAULT_BATCH_LAUNCH_TIMEOUT_S as _DEFAULT_BATCH_LAUNCH_TIMEOUT_S,
)
from fractalpus.bus.launch_cells.constants import (
    _DEFAULT_HANDOFF_TIMEOUT_S as _DEFAULT_HANDOFF_TIMEOUT_S,
)
from fractalpus.bus.launch_cells.constants import (
    _DEFAULT_PRE_DISPATCH_TIMEOUT_S as _DEFAULT_PRE_DISPATCH_TIMEOUT_S,
)
from fractalpus.bus.launch_cells.constants import (
    _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S as _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S,
)
from fractalpus.bus.launch_cells.constants import _L0_LEVEL_TOKENS as _L0_LEVEL_TOKENS
from fractalpus.bus.launch_cells.constants import (
    _PREFLIGHT_CONE_EXCLUDED_DIRS as _PREFLIGHT_CONE_EXCLUDED_DIRS,
)
from fractalpus.bus.launch_cells.constants import (
    _PUSH_CLOSEOUT_MARKER as _PUSH_CLOSEOUT_MARKER,
)
from fractalpus.bus.launch_cells.constants import (
    _READ_ONLY_SCOUT_ROLES as _READ_ONLY_SCOUT_ROLES,
)
from fractalpus.bus.launch_cells.constants import _ROUTE_LOCK as _ROUTE_LOCK
from fractalpus.bus.launch_cells.constants import (
    _WORKTREE_POOL_META_KEYS as _WORKTREE_POOL_META_KEYS,
)
from fractalpus.bus.launch_cells.constants import (
    _append_push_closeout_mandate as _append_push_closeout_mandate,
)
from fractalpus.bus.launch_cells.constants import _default_l0_title as _default_l0_title
from fractalpus.bus.launch_cells.constants import (
    _discover_dynamic_roles as _discover_dynamic_roles,
)
from fractalpus.bus.launch_cells.constants import (
    _emit_worktree_pool_spillover_notice as _emit_worktree_pool_spillover_notice,
)
from fractalpus.bus.launch_cells.constants import (
    _extract_worktree_pool_metadata as _extract_worktree_pool_metadata,
)
from fractalpus.bus.launch_cells.constants import (
    _filter_preflight_cone_globs as _filter_preflight_cone_globs,
)
from fractalpus.bus.launch_cells.constants import (
    _get_pre_dispatch_timeout_s as _get_pre_dispatch_timeout_s,
)
from fractalpus.bus.launch_cells.constants import (
    _is_coordinator_lane as _is_coordinator_lane,
)
from fractalpus.bus.launch_cells.constants import (
    _is_l0_launch_args as _is_l0_launch_args,
)
from fractalpus.bus.launch_cells.constants import (
    _is_worktree_pool_disabled as _is_worktree_pool_disabled,
)
from fractalpus.bus.launch_cells.constants import (
    _resolve_batch_launch_timeout_s as _resolve_batch_launch_timeout_s,
)
from fractalpus.bus.launch_cells.constants import (
    _resolve_handoff_timeout_s as _resolve_handoff_timeout_s,
)
from fractalpus.bus.launch_cells.constants import (
    _resolve_preflight_cones_timeout_s as _resolve_preflight_cones_timeout_s,
)
from fractalpus.bus.launch_cells.constants import (
    _synthesize_l0_bootstrap_brief as _synthesize_l0_bootstrap_brief,
)
from fractalpus.bus.launch_cells.context_binding import (
    _bind_pre_dispatch_context as _bind_pre_dispatch_context,
)
from fractalpus.bus.launch_cells.dispatch import _dispatch_lane as _dispatch_lane
from fractalpus.bus.launch_cells.dispatch import (
    _launch_io_memo_scope as _launch_io_memo_scope,
)
from fractalpus.bus.launch_cells.dispatch import (
    _route_launch_model as _route_launch_model,
)
from fractalpus.bus.launch_cells.dispatch import (
    _run_pre_dispatch_stages_parallel as _run_pre_dispatch_stages_parallel,
)
from fractalpus.bus.launch_cells.gates import (
    _enforce_plan_contract_gate as _enforce_plan_contract_gate,
)
from fractalpus.bus.launch_cells.gates import (
    _enforce_prelaunch_disk_guard as _enforce_prelaunch_disk_guard,
)
from fractalpus.bus.launch_cells.gates import (
    _resolve_launch_wave_id as _resolve_launch_wave_id,
)
from fractalpus.bus.launch_cells.gates import (
    _run_preflight_architect_cones as _run_preflight_architect_cones,
)
from fractalpus.bus.launch_cells.handoff import (
    _synthesize_handoff_from_cid_inner as _synthesize_handoff_from_cid_inner,
)
from fractalpus.bus.launch_cells.handoff import (
    synthesize_and_attach_handoff_from_cid as synthesize_and_attach_handoff_from_cid,
)
from fractalpus.bus.launch_cells.single_dispatch import (
    dispatch_launch_one_lane as dispatch_launch_one_lane,
)
from fractalpus.bus.launch_cells.single_finalize import (
    _cmd_launch_one_impl as _cmd_launch_one_impl,
)
from fractalpus.bus.launch_cells.single_finalize import (
    cmd_launch_one as _cmd_launch_one_runner,
)
from fractalpus.bus.launch_cells.single_finalize import (
    finalize_launch_one_lane as finalize_launch_one_lane,
)
from fractalpus.bus.launch_cells.single_prepare import (
    prepare_launch_one_context as prepare_launch_one_context,
)
from fractalpus.bus.launch_cells.single_reserve import (
    reserve_launch_one_registry as reserve_launch_one_registry,
)
from fractalpus.bus.launch_cells.telemetry import (
    _emit_bus_decision_effect as _emit_bus_decision_effect,
)
from fractalpus.bus.launch_cells.telemetry import (
    _emit_l0_startup_receipt as _emit_l0_startup_receipt,
)
from fractalpus.bus.launch_cells.telemetry import (
    _extract_bridge_route_summary as _extract_bridge_route_summary,
)
from fractalpus.bus.launch_cells.telemetry import (
    _record_launch_capability_events as _record_launch_capability_events,
)
from fractalpus.bus.launch_cells.telemetry import (
    _register_launch_card_hint as _register_launch_card_hint,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    _format_lane_pool_brief_section as _format_lane_pool_brief_section,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    _provision_sniper_worktree as _provision_sniper_worktree,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    _resolve_lane_worktree_pool as _resolve_lane_worktree_pool,
)
from fractalpus.bus.launch_cells.worktree_and_gh import _worker_setup as _worker_setup
from fractalpus.bus.launch_cells.worktree_and_gh import (
    _write_cold_start_shift_card as _write_cold_start_shift_card,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    allocate_ghost_hands_lane_lease as allocate_ghost_hands_lane_lease,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    enrich_lane_with_ghost_hands_context as enrich_lane_with_ghost_hands_context,
)
from fractalpus.bus_cells.conversation_create_cell import (
    apply_l0_goal_prompt as apply_l0_goal_prompt,
)
from fractalpus.bus_cells.conversation_create_cell import (
    prepend_preserving_leading_slash_command as prepend_preserving_leading_slash_command,
)
from fractalpus.bus_cells.conversation_create_cell import (
    preserve_leading_slash_command_across as preserve_leading_slash_command_across,
)
from fractalpus.runtime.host_smoothness_governor import (
    AdmissionDecision,
    HeadroomSnapshot,
    HostSmoothnessGovernor,
)

DEFAULT_LAUNCH_CPU_THRESHOLD_PCT: float = 80.0
DEFAULT_LAUNCH_RAM_THRESHOLD_PCT: float = 82.0
DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S: float = 30.0

_DISABLE_HEADROOM_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _admit_launch_headroom(
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_seconds: float | None = DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S,
    cpu_threshold_pct: float = DEFAULT_LAUNCH_CPU_THRESHOLD_PCT,
    ram_threshold_pct: float = DEFAULT_LAUNCH_RAM_THRESHOLD_PCT,
) -> AdmissionDecision | None:
    """Gate bus launches on live OS CPU/RAM headroom (default-ON, zero slot caps)."""
    injected = governor is not None or sampler is not None
    if not injected:
        raw_disable = os.environ.get("FRACTALPUS_DISABLE_HEADROOM_ADMISSION", "").strip().lower()
        if raw_disable in _DISABLE_HEADROOM_TRUTHY:
            return None

    active_governor = (
        governor
        if governor is not None
        else HostSmoothnessGovernor(
            cpu_threshold_pct=cpu_threshold_pct,
            ram_threshold_pct=ram_threshold_pct,
            headroom_reader=sampler,
        )
    )
    if injected:
        return active_governor.wait_for_admission(
            timeout_seconds=timeout_seconds,
            sleep_fn=sleep_fn,
        )
    try:
        return active_governor.wait_for_admission(
            timeout_seconds=timeout_seconds,
            sleep_fn=sleep_fn,
        )
    except Exception:  # noqa: BLE001 - fail-open on unsupported platforms/containers
        return None


def cmd_launch(
    args,
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
):
    _admit_launch_headroom(governor=governor, sampler=sampler, sleep_fn=sleep_fn)
    return _cmd_launch_impl(args)


def cmd_launch_one(
    args,
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
):
    _admit_launch_headroom(governor=governor, sampler=sampler, sleep_fn=sleep_fn)
    return _cmd_launch_one_runner(args)


@register_bus_command(
    ("launch", "launch-one", "launch-sniper"),
    help="Launch multi-level conversations and sniper hotfixes",
)
def register_launch_commands(subparsers, org_bus_mod=None):
    return _register_launch_commands_impl(subparsers, org_bus_mod=org_bus_mod)


__all__ = [
    "DEFAULT_LAUNCH_CPU_THRESHOLD_PCT",
    "DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S",
    "DEFAULT_LAUNCH_RAM_THRESHOLD_PCT",
    "_admit_launch_headroom",
    "_append_push_closeout_mandate",
    "_enforce_prelaunch_disk_guard",
    "_extract_worktree_pool_metadata",
    "_format_lane_pool_brief_section",
    "_is_worktree_pool_disabled",
    "_launch_io_memo_scope",
    "_provision_sniper_worktree",
    "_record_launch_capability_events",
    "_register_launch_card_hint",
    "_resolve_lane_worktree_pool",
    "_run_pre_dispatch_stages_parallel",
    "_run_preflight_architect_cones",
    "allocate_ghost_hands_lane_lease",
    "cmd_launch",
    "cmd_launch_one",
    "enrich_lane_with_ghost_hands_context",
    "register_launch_commands",
    "synthesize_and_attach_handoff_from_cid",
]
