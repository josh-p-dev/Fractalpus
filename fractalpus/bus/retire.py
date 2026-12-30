"""Cellular Strangler-Fig facade for retire, rotate, and wave-close commands.

All domain logic lives in cohesive, single-responsibility cells under
``fractalpus.bus.retire_cells``. This facade preserves 100% symbol parity and
routes ``resolve_org_bus`` dynamically at call time so test monkeypatches on
``fractalpus.bus.retire.resolve_org_bus`` intercept every code path.
"""
from __future__ import annotations

import argparse
import os
import pathlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus.retire_cells.attribution import (
    _attribute_and_record_causal_blame_on_retire,
    _classify_five_state_outcome,
    _has_utilization_veto,
    _resolve_role_outcome_attribution,
    _resolve_semantic_task_family,
)
from fractalpus.bus.retire_cells.bandits import (
    _update_pareto_bandit_on_retire,
    _update_thompson_bandit_on_retire,
)
from fractalpus.bus.retire_cells.batch import execute_batch_retire
from fractalpus.bus.retire_cells.cards import (
    _archive_retired_card_files,
    _cleanup_retired_worktree_pool,
    _merge_active_shift_cards_map,
    _prune_retired_card_hints,
    _read_shift_card_active_or_legacy,
)
from fractalpus.bus.retire_cells.cli_register import (
    register_retire_commands as _register_retire_commands_impl,
)
from fractalpus.bus.retire_cells.cmd_retire_modes import run_cmd_retire
from fractalpus.bus.retire_cells.commands import (
    _cmd_prune_cards as _cmd_prune_cards_impl,
)
from fractalpus.bus.retire_cells.commands import (
    _cmd_retire as _cmd_retire_impl,
)
from fractalpus.bus.retire_cells.commands import (
    cmd_close_wave as _cmd_close_wave_impl,
)
from fractalpus.bus.retire_cells.commands import (
    cmd_rotate as _cmd_rotate_impl,
)
from fractalpus.bus.retire_cells.commands import (
    cmd_rotate_shift as _cmd_rotate_shift_impl,
)
from fractalpus.bus.retire_cells.common import (
    _RSI_AMORTIZE_EVERY_N,
    _RSI_AMORTIZE_INTERVAL_S,
    _SPECIATION_AMORTIZE_EVERY_N,
    _SPECIATION_AMORTIZE_INTERVAL_S,
    _atomic_write_json_local,
    _extract_latency_s,
    _finalize_budget_reservation_on_retire,
    _get_reservation_state_safe,
    _is_expired_reservation_error,
    _log_degraded_hook,
    _parse_iso_utc,
    _read_json_dict_safe,
    _should_skip_auto_reap,
    _utc_now_iso,
)
from fractalpus.bus.retire_cells.custody import (
    _transfer_integration_backlog_custody_on_retire,
)
from fractalpus.bus.retire_cells.decision_effect import (
    _DECISION_EFFECT_KEYS,
    _emit_bus_decision_effect,
    _evaluate_retire_decision_effect,
    _extract_predicted_defect_prob,
    _has_nested_unconsumed_veto,
    _resolve_active_gear,
    _resolve_retire_wave_id,
)
from fractalpus.bus.retire_cells.evidence import _extract_verified_outcome_evidence
from fractalpus.bus.retire_cells.outcome_hooks import (
    _emit_critical_resynthesis_envelope_if_needed,
    _emit_retire_ss31_reopen_witness_hooks,
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.bus.retire_cells.post_retire import run_post_retire_hooks
from fractalpus.bus.retire_cells.targets import (
    _extract_confirmed_retired_cids,
    _is_root_retired,
    _order_batch_cids_bottom_up,
    parse_batch_cids,
    resolve_retire_targets,
)
from fractalpus.bus.retire_cells.telemetry import (
    _emit_cage_cal_telemetry_on_retire,
    _run_amortized_speciation_and_evolve,
)
from fractalpus.bus.retire_cells.transport import (
    _KEEPALIVE_RECONNECT_ERRORS,
    _KEEPALIVE_TLS,
    _KeepAliveCSClient,
    _parse_cs_endpoint,
    _slim_retire_output,
    get_keepalive_cs_client,
    normalize_loopback_address,
)
from fractalpus.bus.retire_cells.transport import (
    fast_retire_conversation as _fast_retire_conversation_impl,
)
from fractalpus.reopen_radar.auto_ingest import auto_ingest_closeout_memory


def _record_closed_loop_retire_outcomes(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path | None,
    retired_cids: Sequence[str],
    slot: str = "",
    wave_id: str = "",
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-safe recording of retire outcomes to routing ledger, economy, and squads."""
    ctx: dict[str, Any] = dict(context) if isinstance(context, Mapping) else {}
    rollback_flag = bool(ctx.get("rollback_budget", ctx.get("rollback", False)))
    passed = bool(ctx["passed"]) if isinstance(ctx.get("passed"), bool) else (not rollback_flag)
    role = str(ctx.get("role") or "builder")
    tier = str(ctx.get("model_tier") or ctx.get("tier") or "worker")
    model = str(ctx.get("model") or "")
    arm_id = str(ctx.get("arm_id") or "")
    task_family = str(ctx.get("task_family") or "*")
    try:
        cost_usd = float(ctx.get("actual_usd", ctx.get("token_cost_usd", 0.0)) or 0.0)
    except (TypeError, ValueError):
        cost_usd = 0.0
    raw_globs = ctx.get("owned_globs")
    owned_globs: tuple[str, ...] = (
        tuple(str(g) for g in raw_globs if g)
        if isinstance(raw_globs, Sequence) and not isinstance(raw_globs, (str, bytes))
        else ()
    )
    cid = str(retired_cids[0]) if retired_cids else str(ctx.get("conversation_id") or "")

    summary: dict[str, Any] = {}

    try:
        from fractalpus.routing.decision_ledger import record_routing_ledger_outcome

        summary["routing_ledger"] = record_routing_ledger_outcome(
            source="retire",
            passed=passed,
            role=role,
            model_tier=tier,
            model=model,
            task_family=task_family,
            token_cost_usd=cost_usd,
            conversation_id=cid,
            wave_id=wave_id or "",
            ops_dir=target_ops,
        )
    except Exception as exc:  # noqa: BLE001
        summary["routing_ledger"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from fractalpus.routing_economy import record_routing_economy_outcome

        summary["routing_economy"] = record_routing_economy_outcome(
            ops_dir=target_ops,
            arm_id=arm_id,
            model=model,
            tier=tier,
            quality=1.0 if passed else 0.0,
            actual_usd=cost_usd,
            context={"source": "retire", "slot": slot},
        )
    except Exception as exc:  # noqa: BLE001
        summary["routing_economy"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from fractalpus.specialization.squads import record_squad_outcome

        summary["squad_outcome"] = record_squad_outcome(
            ops_dir=target_ops,
            task_title=slot or wave_id or "retire-outcome",
            brief_text=f"Retire outcome for {cid or slot}",
            owned_globs=owned_globs,
            passed=passed,
            role=role,
            source="retire",
            repo_root=repo_root,
        )
    except Exception as exc:  # noqa: BLE001
        summary["squad_outcome"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    return summary


def fast_retire_conversation(
    cid: str,
    *,
    archive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    title: str | None = None,
    tags: Sequence[str] | None = None,
    shifts_dir: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    repo_root: pathlib.Path | str | None = None,
    budget_reservation_id: str = "",
    actual_usd: float | None = None,
    rollback_budget: bool = False,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Forward to transport cell with dynamic ``resolve_org_bus`` lookup."""
    result = _fast_retire_conversation_impl(
        cid,
        archive=archive,
        prefix=prefix,
        title=title,
        tags=tags,
        shifts_dir=shifts_dir,
        ops_dir=ops_dir,
        repo_root=repo_root,
        budget_reservation_id=budget_reservation_id,
        actual_usd=actual_usd,
        rollback_budget=rollback_budget,
        call_cs_fn=call_cs_fn,
        resolve_org_bus_fn=resolve_org_bus,
    )
    if ops_dir is not None or repo_root is not None:
        resolved_repo = pathlib.Path(repo_root) if repo_root is not None else None
        target_ops = (
            pathlib.Path(ops_dir)
            if ops_dir is not None
            else (resolved_repo / ".ops" if resolved_repo is not None else pathlib.Path.cwd() / ".ops")
        )
        outcomes = _record_closed_loop_retire_outcomes(
            target_ops=target_ops,
            repo_root=resolved_repo,
            retired_cids=[cid],
            context={
                "actual_usd": actual_usd if actual_usd is not None else 0.0,
                "rollback_budget": rollback_budget,
            },
        )
        if isinstance(result, dict):
            result["closed_loop_outcomes"] = outcomes
    return result


def _run_post_retire_hooks(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: list[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Forward to post-retire orchestrator with dynamic ``resolve_org_bus`` lookup."""
    result = run_post_retire_hooks(
        repo_root=repo_root,
        ops_dir=ops_dir,
        wave_id=wave_id,
        retired_cids=retired_cids,
        slot=slot,
        dry_run=dry_run,
        context=context,
        resolve_org_bus_fn=resolve_org_bus,
    )
    if not dry_run:
        target_ops = (
            pathlib.Path(ops_dir)
            if ops_dir is not None
            else (
                pathlib.Path(os.environ["FRACTALPUS_OPS_DIR"])
                if os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
                else pathlib.Path(repo_root) / ".ops"
            )
        )
        outcomes = _record_closed_loop_retire_outcomes(
            target_ops=target_ops,
            repo_root=pathlib.Path(repo_root),
            retired_cids=list(retired_cids or ()),
            slot=slot,
            wave_id=wave_id or "",
            context=context,
        )
        if isinstance(result, dict):
            result["closed_loop_outcomes"] = outcomes
    return result


def cmd_retire(args: argparse.Namespace) -> int:
    """Forward to CLI retire modes with dynamic ``resolve_org_bus`` lookup."""
    return run_cmd_retire(
        args,
        resolve_org_bus_fn=resolve_org_bus,
        run_post_retire_hooks_fn=_run_post_retire_hooks,
    )


def cmd_rotate(args: argparse.Namespace) -> int:
    """Forward to commands cell with dynamic ``resolve_org_bus`` lookup."""
    return _cmd_rotate_impl(args, resolve_org_bus_fn=resolve_org_bus)


def cmd_close_wave(args: argparse.Namespace) -> int:
    """Forward to commands cell with dynamic ``resolve_org_bus`` lookup."""
    return _cmd_close_wave_impl(args, resolve_org_bus_fn=resolve_org_bus)


def cmd_rotate_shift(args: argparse.Namespace) -> int:
    """Forward to commands cell with dynamic ``resolve_org_bus`` lookup."""
    return _cmd_rotate_shift_impl(args, resolve_org_bus_fn=resolve_org_bus)


def _cmd_retire(args: argparse.Namespace) -> int:
    """Forward to commands cell with dynamic ``cmd_retire``/``resolve_org_bus`` lookup."""
    return _cmd_retire_impl(
        args,
        cmd_retire_fn=cmd_retire,
        resolve_org_bus_fn=resolve_org_bus,
    )


def _cmd_prune_cards(args: argparse.Namespace) -> int:
    """Forward to commands cell with dynamic ``resolve_org_bus`` lookup."""
    return _cmd_prune_cards_impl(args, resolve_org_bus_fn=resolve_org_bus)


@register_bus_command(
    ("retire", "prune-cards"),
    help="Retire completed conversations and prune shift cards",
)
def register_retire_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    """Register retire CLI commands via dynamic facade callbacks."""
    _register_retire_commands_impl(
        subparsers,
        org_bus_mod=org_bus_mod,
        cmd_retire_fn=_cmd_retire,
        cmd_prune_cards_fn=_cmd_prune_cards,
    )

__all__ = [
    "_DECISION_EFFECT_KEYS",
    "_KEEPALIVE_RECONNECT_ERRORS",
    "_KEEPALIVE_TLS",
    "_RSI_AMORTIZE_EVERY_N",
    "_RSI_AMORTIZE_INTERVAL_S",
    "_SPECIATION_AMORTIZE_EVERY_N",
    "_SPECIATION_AMORTIZE_INTERVAL_S",
    "_KeepAliveCSClient",
    "_archive_retired_card_files",
    "_atomic_write_json_local",
    "_attribute_and_record_causal_blame_on_retire",
    "_classify_five_state_outcome",
    "_cleanup_retired_worktree_pool",
    "_cmd_prune_cards",
    "_cmd_retire",
    "_emit_bus_decision_effect",
    "_emit_cage_cal_telemetry_on_retire",
    "_emit_critical_resynthesis_envelope_if_needed",
    "_emit_retire_ss31_reopen_witness_hooks",
    "_evaluate_retire_decision_effect",
    "_extract_confirmed_retired_cids",
    "_extract_latency_s",
    "_extract_predicted_defect_prob",
    "_extract_verified_outcome_evidence",
    "_finalize_budget_reservation_on_retire",
    "_get_reservation_state_safe",
    "_has_nested_unconsumed_veto",
    "_has_utilization_veto",
    "_is_expired_reservation_error",
    "_is_root_retired",
    "_log_degraded_hook",
    "_merge_active_shift_cards_map",
    "_order_batch_cids_bottom_up",
    "_parse_cs_endpoint",
    "_parse_iso_utc",
    "_prune_retired_card_hints",
    "_read_json_dict_safe",
    "_read_shift_card_active_or_legacy",
    "_record_active_bai_and_specialist_memory_on_retire",
    "_record_closed_loop_retire_outcomes",
    "_resolve_active_gear",
    "_resolve_retire_wave_id",
    "_resolve_role_outcome_attribution",
    "_resolve_semantic_task_family",
    "_run_amortized_speciation_and_evolve",
    "_run_post_retire_hooks",
    "_should_skip_auto_reap",
    "_slim_retire_output",
    "_transfer_integration_backlog_custody_on_retire",
    "_update_pareto_bandit_on_retire",
    "_update_thompson_bandit_on_retire",
    "_utc_now_iso",
    "auto_ingest_closeout_memory",
    "cmd_close_wave",
    "cmd_retire",
    "cmd_rotate",
    "cmd_rotate_shift",
    "execute_batch_retire",
    "fast_retire_conversation",
    "get_keepalive_cs_client",
    "normalize_loopback_address",
    "parse_batch_cids",
    "register_bus_command",
    "register_retire_commands",
    "resolve_org_bus",
    "resolve_retire_targets",
]
