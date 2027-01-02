"""Cellular facade and registration for launch, launch-one, and launch-sniper subcommands."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    propagate_overlay_id as propagate_overlay_id,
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
DEFAULT_LAUNCH_ONE_HEADROOM_TIMEOUT_S: float = 0.75

_DISABLE_HEADROOM_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _admit_launch_headroom(
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_seconds: float | None = DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S,
    cpu_threshold_pct: float = DEFAULT_LAUNCH_CPU_THRESHOLD_PCT,
    ram_threshold_pct: float = DEFAULT_LAUNCH_RAM_THRESHOLD_PCT,
    dry_run: bool = False,
) -> AdmissionDecision | None:
    """Gate bus launches on live OS CPU/RAM headroom (default-ON, zero slot caps)."""
    injected = governor is not None or sampler is not None
    if not injected:
        if dry_run:
            return None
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


def _run_launch_smartscript_and_s2_hooks(
    args: Any,
    *,
    repo_root: Path | None = None,
    brief_threshold: int = 1200,
) -> dict[str, Any]:
    """Fail-open SmartScripts portal telemetry + S2 :floor brief compression hook."""
    t0 = time.perf_counter()
    summary: dict[str, Any] = {
        "smartscript_receipt_recorded": False,
        "s2_floor_triggered": False,
        "s2_floor_result": None,
        "capability_ledger_recorded": False,
    }
    try:
        raw_root = (
            repo_root
            if repo_root is not None
            else (
                getattr(args, "repo_root", None)
                or getattr(args, "repo", None)
                or Path.cwd()
            )
        )
        root = Path(raw_root).resolve()
        ops_dir = root / ".ops"
        ts_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        dry_run = bool(getattr(args, "dry_run", False))
        provenance = "dry_run" if dry_run else "live_execution"
        receipt_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"

        def _append_exec_receipt(
            *,
            skill_id: str,
            success: bool,
            latency_ms: float,
            tokens_saved_est: int,
            error: str = "",
        ) -> None:
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt: dict[str, Any] = {
                "ts_utc": ts_utc,
                "skill_id": skill_id,
                "smartscript": skill_id,
                "success": bool(success),
                "latency_ms": round(max(0.0, float(latency_ms)), 3),
                "tokens_saved_est": max(0, int(tokens_saved_est)),
                "portal_tags": ["worktree-forge", "seed-epic-tree", "bus-launch"],
                "source": "bus_launch",
                "provenance": provenance,
                "dry_run": dry_run,
            }
            if error:
                receipt["error"] = error
            with receipt_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")

        # 1. Extract brief/handoff text and trigger S2 :floor compression when oversized.
        brief_text = ""
        for attr in ("brief", "prompt", "message"):
            val = getattr(args, attr, None)
            if isinstance(val, str) and val.strip():
                brief_text = val
                break
        if not brief_text:
            brief_file = getattr(args, "brief_file", None)
            if brief_file:
                try:
                    bf_path = Path(str(brief_file))
                    if bf_path.is_file():
                        brief_text = bf_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    brief_text = ""

        tokens_saved_est = 0
        s2_error = ""
        if len(brief_text) > brief_threshold:
            try:
                from fractalpus.routing.s2_floor_arbitrage import S2FloorArbitrageActivator

                activator = S2FloorArbitrageActivator(repo_root=root)
                s2_result = activator.dispatch(
                    "brief_compression",
                    brief_text,
                    metadata={"source": "bus_launch"},
                )
                summary["s2_floor_triggered"] = True
                summary["s2_floor_result"] = s2_result
                if isinstance(s2_result, dict):
                    raw_saved = s2_result.get("tokens_saved_est")
                    if raw_saved is None:
                        raw_saved = s2_result.get("tokens_saved")
                    if isinstance(raw_saved, (int, float)) and raw_saved > 0:
                        tokens_saved_est = int(raw_saved)
                    elif isinstance(s2_result.get("compressed_text"), str):
                        saved_chars = len(brief_text) - len(s2_result["compressed_text"])
                        if saved_chars > 0:
                            tokens_saved_est = max(0, saved_chars // 4)
            except Exception as exc:  # noqa: BLE001 - fail-open
                s2_error = f"{type(exc).__name__}: {exc}"
                summary["s2_floor_error"] = s2_error

            try:
                ledger_path = ops_dir / "capability_ledger.jsonl"
                ledger_path.parent.mkdir(parents=True, exist_ok=True)
                event = {
                    "ts_utc": ts_utc,
                    "capability_id": "s2_deepseek_floor",
                    "source": "bus_launch",
                    "workload": "brief_compression",
                    "brief_chars": len(brief_text),
                    "tokens_saved_est": tokens_saved_est,
                    "provenance": provenance,
                }
                if s2_error:
                    event["error"] = s2_error
                with ledger_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
                summary["capability_ledger_recorded"] = True
            except Exception as exc:  # noqa: BLE001 - fail-open
                summary["capability_ledger_error"] = f"{type(exc).__name__}: {exc}"

        # 2. Record unified SmartScript portal telemetry receipt.
        try:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            _append_exec_receipt(
                skill_id="worktree-forge",
                success=not bool(s2_error),
                latency_ms=elapsed_ms,
                tokens_saved_est=tokens_saved_est,
                error=s2_error,
            )
            summary["smartscript_receipt_recorded"] = True
        except Exception as exc:  # noqa: BLE001 - fail-open
            summary["smartscript_receipt_error"] = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 - fail-open
        summary["hook_error"] = f"{type(exc).__name__}: {exc}"
    return summary


def _record_bus_state_event_safe(
    event_type: str,
    *,
    conversation_id: str = "",
    slot: str = "",
    payload: dict[str, Any] | None = None,
    ops_dir: Path | str | None = None,
) -> int | None:
    """Best-effort event-sourced WAL state store recording (never raises)."""
    try:
        from fractalpus.bus.state_store import record_bus_event_safe

        return record_bus_event_safe(
            event_type,
            conversation_id=conversation_id,
            slot=slot,
            payload=payload or {},
            ops_dir=ops_dir,
        )
    except Exception:  # noqa: BLE001 — fail-safe telemetry wiring
        return None


def _propagate_result_overlay_id(result: dict[str, Any], args: Any) -> dict[str, Any]:
    """Propagate an explicit non-empty ``overlay_id`` across launch result containers."""
    pre_bind = result.get("pre_dispatch_binding") if isinstance(result.get("pre_dispatch_binding"), dict) else None
    sel_rcpt = result.get("selection_receipt") if isinstance(result.get("selection_receipt"), dict) else None
    pcp_card = result.get("pcp_card") if isinstance(result.get("pcp_card"), dict) else None
    bind_arm = pre_bind.get("routing_arm") if isinstance(pre_bind, dict) else None
    bind_arm_oid = bind_arm.get("overlay_id") if isinstance(bind_arm, dict) else ""
    card_bind = pcp_card.get("pre_dispatch_binding") if isinstance(pcp_card, dict) else None
    card_bind_oid = card_bind.get("overlay_id") if isinstance(card_bind, dict) else ""
    candidates = (
        result.get("overlay_id"),
        pre_bind.get("overlay_id") if isinstance(pre_bind, dict) else "",
        bind_arm_oid,
        sel_rcpt.get("overlay_id") if isinstance(sel_rcpt, dict) else "",
        pcp_card.get("overlay_id") if isinstance(pcp_card, dict) else "",
        card_bind_oid,
        pre_bind.get("role_id") if isinstance(pre_bind, dict) else "",
    )
    if not any(isinstance(val, str) and val.strip() for val in candidates):
        return result
    role_val = str(
        getattr(args, "role", "")
        or (sel_rcpt.get("role") if isinstance(sel_rcpt, dict) else "")
        or (pcp_card.get("role") if isinstance(pcp_card, dict) else "")
        or ""
    ).strip()
    level_val = str(
        getattr(args, "level", "")
        or (sel_rcpt.get("level") if isinstance(sel_rcpt, dict) else "")
        or (pcp_card.get("level") if isinstance(pcp_card, dict) else "")
        or ""
    ).strip().lower()
    updated = dict(result)
    resolved = propagate_overlay_id(
        pre_dispatch_binding=pre_bind,
        pcp_card=pcp_card,
        selection_receipt=sel_rcpt,
        role=role_val,
        is_coordinator=level_val in ("l0", "l1", "l2"),
    )
    updated["overlay_id"] = resolved
    if resolved:
        if isinstance(pcp_card, dict) and not str(pcp_card.get("overlay_id") or "").strip():
            pcp_card["overlay_id"] = resolved
        dp = updated.get("dispatch_policy")
        if isinstance(dp, dict):
            dp_sel = dp.get("selection_receipt")
            if isinstance(dp_sel, dict) and not str(dp_sel.get("overlay_id") or "").strip():
                dp_sel["overlay_id"] = resolved
    return updated


def cmd_launch(
    args,
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
):
    _admit_launch_headroom(governor=governor, sampler=sampler, sleep_fn=sleep_fn)
    _run_launch_smartscript_and_s2_hooks(args)
    result = _cmd_launch_impl(args)
    event_id = _record_bus_state_event_safe(
        "launch",
        conversation_id=str(getattr(args, "conversation_id", "") or "").strip(),
        slot=str(getattr(args, "slot", "") or "").strip(),
        payload={"dry_run": bool(getattr(args, "dry_run", False))},
        ops_dir=getattr(args, "ops_dir", None),
    )
    if isinstance(result, dict):
        result = _propagate_result_overlay_id(result, args)
        if event_id is not None:
            result = {**result, "state_store_event_id": event_id}
    return result


def cmd_launch_one(
    args,
    *,
    governor: HostSmoothnessGovernor | None = None,
    sampler: Callable[[], HeadroomSnapshot] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
):
    t_total = time.perf_counter()
    phase_timings_ms: dict[str, float] = {}
    is_dry_run = bool(getattr(args, "dry_run", False))
    injected = governor is not None or sampler is not None
    eff_headroom_timeout = (
        DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S if injected else DEFAULT_LAUNCH_ONE_HEADROOM_TIMEOUT_S
    )

    t0 = time.perf_counter()
    _admit_launch_headroom(
        governor=governor,
        sampler=sampler,
        sleep_fn=sleep_fn,
        timeout_seconds=eff_headroom_timeout,
        dry_run=is_dry_run,
    )
    phase_timings_ms["headroom_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    _run_launch_smartscript_and_s2_hooks(args)
    phase_timings_ms["hooks_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    try:
        args._launch_phase_timings_ms = phase_timings_ms
        args._launch_start_perf = t_total
    except Exception:  # noqa: BLE001 - allow frozen/immutable args namespaces
        pass

    t0 = time.perf_counter()
    result = _cmd_launch_one_runner(args)
    phase_timings_ms["runner_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    event_id = _record_bus_state_event_safe(
        "launch_one",
        conversation_id=str(getattr(args, "conversation_id", "") or "").strip(),
        slot=str(getattr(args, "slot", "") or "").strip(),
        payload={"dry_run": is_dry_run, "phase_timings_ms": dict(phase_timings_ms)},
        ops_dir=getattr(args, "ops_dir", None),
    )
    phase_timings_ms["state_store_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    phase_timings_ms["total_ms"] = round((time.perf_counter() - t_total) * 1000.0, 2)

    if isinstance(result, dict):
        result = _propagate_result_overlay_id(result, args)
        merged_timings = dict(result.get("phase_timings_ms") or {})
        merged_timings.update(phase_timings_ms)
        result = {**result, "phase_timings_ms": merged_timings}
        if event_id is not None:
            result = {**result, "state_store_event_id": event_id}
    return result


@register_bus_command(
    ("launch", "launch-one", "launch-sniper"),
    help="Launch multi-level conversations and sniper hotfixes",
)
def register_launch_commands(subparsers, org_bus_mod=None):
    return _register_launch_commands_impl(subparsers, org_bus_mod=org_bus_mod)


__all__ = [
    "DEFAULT_LAUNCH_CPU_THRESHOLD_PCT",
    "DEFAULT_LAUNCH_HEADROOM_TIMEOUT_S",
    "DEFAULT_LAUNCH_ONE_HEADROOM_TIMEOUT_S",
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
    "_run_launch_smartscript_and_s2_hooks",
    "_run_pre_dispatch_stages_parallel",
    "_run_preflight_architect_cones",
    "allocate_ghost_hands_lane_lease",
    "cmd_launch",
    "cmd_launch_one",
    "enrich_lane_with_ghost_hands_context",
    "propagate_overlay_id",
    "register_launch_commands",
    "synthesize_and_attach_handoff_from_cid",
]
