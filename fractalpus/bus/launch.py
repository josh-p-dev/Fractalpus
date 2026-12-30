"""Cellular facade and registration for launch, launch-one, and launch-sniper subcommands."""
from __future__ import annotations

from fractalpus.bus import (
    register_bus_command,
    resolve_org_bus as resolve_org_bus,
)
from fractalpus.bus.launch_cells import launch_facade as launch_facade
from fractalpus.bus.launch_cells.batch_dispatch import (
    execute_batch_rpcs as execute_batch_rpcs,
    run_batch_lane_rpc as run_batch_lane_rpc,
)
from fractalpus.bus.launch_cells.batch_finalize import (
    emit_batch_summary_and_raise as emit_batch_summary_and_raise,
    finalize_batch_launched_lanes as finalize_batch_launched_lanes,
)
from fractalpus.bus.launch_cells.batch_planning import (
    run_post_reserve_planning as run_post_reserve_planning,
)
from fractalpus.bus.launch_cells.batch_preflight import (
    prepare_manifest_lanes_outside_lock as prepare_manifest_lanes_outside_lock,
    run_batch_initial_checks as run_batch_initial_checks,
    validate_manifest_snapshot_candidates as validate_manifest_snapshot_candidates,
)
from fractalpus.bus.launch_cells.batch_reserve import (
    reserve_manifest_lanes_locked as reserve_manifest_lanes_locked,
)
from fractalpus.bus.launch_cells.batch_runner import cmd_launch as cmd_launch
from fractalpus.bus.launch_cells.cli import (
    _cmd_launch as _cmd_launch,
    _cmd_launch_one as _cmd_launch_one,
    register_launch_commands as _register_launch_commands_impl,
)
from fractalpus.bus.launch_cells.constants import (
    _COORDINATOR_LEVELS as _COORDINATOR_LEVELS,
    _COORDINATOR_ROLES as _COORDINATOR_ROLES,
    _DEFAULT_BATCH_LAUNCH_TIMEOUT_S as _DEFAULT_BATCH_LAUNCH_TIMEOUT_S,
    _DEFAULT_HANDOFF_TIMEOUT_S as _DEFAULT_HANDOFF_TIMEOUT_S,
    _DEFAULT_PRE_DISPATCH_TIMEOUT_S as _DEFAULT_PRE_DISPATCH_TIMEOUT_S,
    _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S as _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S,
    _L0_LEVEL_TOKENS as _L0_LEVEL_TOKENS,
    _PREFLIGHT_CONE_EXCLUDED_DIRS as _PREFLIGHT_CONE_EXCLUDED_DIRS,
    _PUSH_CLOSEOUT_MARKER as _PUSH_CLOSEOUT_MARKER,
    _READ_ONLY_SCOUT_ROLES as _READ_ONLY_SCOUT_ROLES,
    _ROUTE_LOCK as _ROUTE_LOCK,
    _WORKTREE_POOL_META_KEYS as _WORKTREE_POOL_META_KEYS,
    _append_push_closeout_mandate as _append_push_closeout_mandate,
    _default_l0_title as _default_l0_title,
    _discover_dynamic_roles as _discover_dynamic_roles,
    _emit_worktree_pool_spillover_notice as _emit_worktree_pool_spillover_notice,
    _extract_worktree_pool_metadata as _extract_worktree_pool_metadata,
    _filter_preflight_cone_globs as _filter_preflight_cone_globs,
    _get_pre_dispatch_timeout_s as _get_pre_dispatch_timeout_s,
    _is_coordinator_lane as _is_coordinator_lane,
    _is_l0_launch_args as _is_l0_launch_args,
    _is_worktree_pool_disabled as _is_worktree_pool_disabled,
    _resolve_batch_launch_timeout_s as _resolve_batch_launch_timeout_s,
    _resolve_handoff_timeout_s as _resolve_handoff_timeout_s,
    _resolve_preflight_cones_timeout_s as _resolve_preflight_cones_timeout_s,
    _synthesize_l0_bootstrap_brief as _synthesize_l0_bootstrap_brief,
)
from fractalpus.bus.launch_cells.context_binding import (
    _bind_pre_dispatch_context as _bind_pre_dispatch_context,
)
from fractalpus.bus.launch_cells.dispatch import (
    _dispatch_lane as _dispatch_lane,
    _launch_io_memo_scope as _launch_io_memo_scope,
    _route_launch_model as _route_launch_model,
    _run_pre_dispatch_stages_parallel as _run_pre_dispatch_stages_parallel,
)
from fractalpus.bus.launch_cells.gates import (
    _enforce_plan_contract_gate as _enforce_plan_contract_gate,
    _enforce_prelaunch_disk_guard as _enforce_prelaunch_disk_guard,
    _resolve_launch_wave_id as _resolve_launch_wave_id,
    _run_preflight_architect_cones as _run_preflight_architect_cones,
)
from fractalpus.bus.launch_cells.handoff import (
    _synthesize_handoff_from_cid_inner as _synthesize_handoff_from_cid_inner,
    synthesize_and_attach_handoff_from_cid as synthesize_and_attach_handoff_from_cid,
)
from fractalpus.bus.launch_cells.single_dispatch import (
    dispatch_launch_one_lane as dispatch_launch_one_lane,
)
from fractalpus.bus.launch_cells.single_finalize import (
    _cmd_launch_one_impl as _cmd_launch_one_impl,
    cmd_launch_one as cmd_launch_one,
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
    _emit_l0_startup_receipt as _emit_l0_startup_receipt,
    _extract_bridge_route_summary as _extract_bridge_route_summary,
    _record_launch_capability_events as _record_launch_capability_events,
    _register_launch_card_hint as _register_launch_card_hint,
)
from fractalpus.bus.launch_cells.worktree_and_gh import (
    _format_lane_pool_brief_section as _format_lane_pool_brief_section,
    _provision_sniper_worktree as _provision_sniper_worktree,
    _resolve_lane_worktree_pool as _resolve_lane_worktree_pool,
    _worker_setup as _worker_setup,
    _write_cold_start_shift_card as _write_cold_start_shift_card,
    allocate_ghost_hands_lane_lease as allocate_ghost_hands_lane_lease,
    enrich_lane_with_ghost_hands_context as enrich_lane_with_ghost_hands_context,
)
from fractalpus.bus_cells.conversation_create_cell import (
    apply_l0_goal_prompt as apply_l0_goal_prompt,
    prepend_preserving_leading_slash_command as prepend_preserving_leading_slash_command,
    preserve_leading_slash_command_across as preserve_leading_slash_command_across,
)


@register_bus_command(
    ("launch", "launch-one", "launch-sniper"),
    help="Launch multi-level conversations and sniper hotfixes",
)
def register_launch_commands(subparsers, org_bus_mod=None):
    return _register_launch_commands_impl(subparsers, org_bus_mod=org_bus_mod)


__all__ = [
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
