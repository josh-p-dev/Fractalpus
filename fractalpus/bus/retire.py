"""Cellular Strangler-Fig facade for retire, rotate, and wave-close commands.

All domain logic lives in cohesive, single-responsibility cells under
``fractalpus.bus.retire_cells``. This facade preserves 100% symbol parity and
routes ``resolve_org_bus`` dynamically at call time so test monkeypatches on
``fractalpus.bus.retire.resolve_org_bus`` intercept every code path.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus.directory import list_bus_directory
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
from fractalpus.bus.retire_cells.post_retire_stages import (
    _load_prior_costs,
    _run_amortized_rsi_closeout,
    _run_post_retire_tail_hooks,
    _settle_and_record_single_cid,
)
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
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _normalize_retire_tier(raw_tier: str) -> str:
    """Normalize a raw level/tier string into canonical routing tier."""
    val = str(raw_tier or "").strip().lower()
    if val in {"l0", "l1", "l2", "l3", "worker"}:
        return val
    if val in {"l3_subagent", "subagent"}:
        return "l3"
    return "worker"


def _load_retire_card(
    cid: str,
    *,
    target_ops: pathlib.Path,
    shifts_dir: pathlib.Path | str | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load shift card metadata safely from context, active dir, or archive dirs."""
    if isinstance(context, Mapping):
        raw_card = context.get("retired_card")
        if isinstance(raw_card, Mapping) and raw_card:
            return dict(raw_card)
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return {}
    candidate_dirs: list[pathlib.Path] = []
    if shifts_dir:
        candidate_dirs.append(pathlib.Path(shifts_dir))
    if isinstance(context, Mapping) and context.get("shifts_dir"):
        candidate_dirs.append(pathlib.Path(str(context["shifts_dir"])))
    candidate_dirs.append(target_ops / "shifts")

    seen: set[str] = set()
    for sdir in candidate_dirs:
        key = str(sdir)
        if key in seen:
            continue
        seen.add(key)
        card = _read_shift_card_active_or_legacy(sdir, clean_cid)
        if card:
            return card
        for rel in (
            sdir / f"{clean_cid}.json",
            sdir / "archived" / f"{clean_cid}.json",
            sdir / "archive" / f"{clean_cid}.json",
        ):
            if rel.is_file():
                data = _read_json_dict_safe(rel)
                if data:
                    return data
    return {}


def _record_closed_loop_retire_outcomes(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path | None,
    retired_cids: Sequence[str],
    slot: str = "",
    wave_id: str = "",
    shifts_dir: pathlib.Path | str | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-safe recording of retire outcomes to routing ledger, economy, and squads."""
    ctx: dict[str, Any] = dict(context) if isinstance(context, Mapping) else {}
    rollback_flag = bool(ctx.get("rollback_budget", ctx.get("rollback", False)))
    passed = bool(ctx["passed"]) if isinstance(ctx.get("passed"), bool) else (not rollback_flag)
    cid = str(retired_cids[0]) if retired_cids else str(ctx.get("conversation_id") or "")

    card = _load_retire_card(
        cid,
        target_ops=target_ops,
        shifts_dir=shifts_dir,
        context=ctx,
    )
    selection_receipt = (
        card.get("selection_receipt")
        if isinstance(card.get("selection_receipt"), Mapping)
        else (
            ctx.get("selection_receipt")
            if isinstance(ctx.get("selection_receipt"), Mapping)
            else {}
        )
    )
    pre_dispatch_binding = (
        card.get("pre_dispatch_binding")
        if isinstance(card.get("pre_dispatch_binding"), Mapping)
        else (
            ctx.get("pre_dispatch_binding")
            if isinstance(ctx.get("pre_dispatch_binding"), Mapping)
            else {}
        )
    )
    dispatch_policy = (
        card.get("dispatch_policy")
        if isinstance(card.get("dispatch_policy"), Mapping)
        else (
            ctx.get("dispatch_policy")
            if isinstance(ctx.get("dispatch_policy"), Mapping)
            else {}
        )
    )
    routing_econ_tel = (
        card.get("routing_economy_telemetry")
        if isinstance(card.get("routing_economy_telemetry"), Mapping)
        else (
            dispatch_policy.get("routing_economy")
            if isinstance(dispatch_policy.get("routing_economy"), Mapping)
            else (
                selection_receipt.get("routing_economy")
                if isinstance(selection_receipt.get("routing_economy"), Mapping)
                else {}
            )
        )
    )
    squad_overlay = (
        card.get("squad_overlay")
        if isinstance(card.get("squad_overlay"), Mapping)
        else (
            ctx.get("squad_overlay")
            if isinstance(ctx.get("squad_overlay"), Mapping)
            else {}
        )
    )

    done_data: dict[str, Any] = {}
    if isinstance(ctx.get("done_data"), Mapping):
        done_data = dict(ctx["done_data"])
    else:
        raw_done_path = ctx.get("done_path") or card.get("done_path")
        if raw_done_path:
            dp = pathlib.Path(str(raw_done_path))
            if dp.is_file():
                done_data = _read_json_dict_safe(dp)
        if not done_data:
            raw_run_dir = ctx.get("run_dir") or card.get("run_dir")
            if raw_run_dir:
                dp = pathlib.Path(str(raw_run_dir)) / "DONE.json"
                if dp.is_file():
                    done_data = _read_json_dict_safe(dp)

    eff_slot = str(slot or ctx.get("slot") or card.get("slot") or "").strip()
    eff_wave_id = str(wave_id or ctx.get("wave_id") or card.get("wave_id") or "").strip()

    model = ""
    for cand in (
        ctx.get("model"),
        card.get("model"),
        card.get("effective_model_arg"),
        card.get("requested_model"),
        selection_receipt.get("model"),
        dispatch_policy.get("selected_model"),
        routing_econ_tel.get("model"),
        routing_econ_tel.get("selected_model"),
        done_data.get("model"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s:
            model = cand_s
            break

    role = ""
    for cand in (
        ctx.get("role"),
        card.get("role"),
        selection_receipt.get("role"),
        done_data.get("role"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s and cand_s.lower() != "unknown":
            role = cand_s
            break
    if not role:
        role = "builder"

    raw_tier = ""
    for cand in (
        ctx.get("model_tier"),
        ctx.get("tier"),
        card.get("level"),
        selection_receipt.get("level"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s:
            raw_tier = cand_s
            break
    tier = _normalize_retire_tier(raw_tier)

    arm_id = ""
    for cand in (
        ctx.get("arm_id"),
        card.get("selection_arm"),
        routing_econ_tel.get("selected_arm"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s:
            arm_id = cand_s
            break

    try:
        cost_usd = float(ctx.get("actual_usd", ctx.get("token_cost_usd", 0.0)) or 0.0)
    except (TypeError, ValueError):
        cost_usd = 0.0

    raw_globs = (
        ctx.get("owned_globs")
        or card.get("owned_globs")
        or pre_dispatch_binding.get("owned_globs")
        or done_data.get("owned_globs")
    )
    owned_globs: tuple[str, ...] = (
        tuple(str(g) for g in raw_globs if g)
        if isinstance(raw_globs, Sequence) and not isinstance(raw_globs, (str, bytes))
        else ()
    )

    task_family = _resolve_semantic_task_family(
        card=card,
        pre_dispatch_binding=pre_dispatch_binding,
        squad_overlay=squad_overlay,
        ctx=ctx,
        done_data=done_data,
        owned_globs=owned_globs,
        role_val=role,
        resolved_wave_id=eff_wave_id or eff_slot,
    )

    pr_number: int | str | None = None
    for cand in (
        ctx.get("pr_number"),
        done_data.get("pr_number"),
        card.get("pr_number"),
        selection_receipt.get("pr_number"),
    ):
        if cand is not None and str(cand).strip():
            pr_number = cand
            break

    candidate_sha = ""
    for cand in (
        ctx.get("candidate_sha"),
        ctx.get("head_sha"),
        done_data.get("candidate_sha"),
        done_data.get("head_sha"),
        card.get("candidate_sha"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s:
            candidate_sha = cand_s
            break

    verifier_verdict = ""
    for cand in (
        ctx.get("verifier_verdict"),
        done_data.get("verifier_verdict"),
        card.get("verifier_verdict"),
    ):
        cand_s = str(cand or "").strip()
        if cand_s:
            verifier_verdict = cand_s
            break

    verified_non_pr_outcome = bool(
        ctx.get("verified_non_pr_outcome") or done_data.get("verified_non_pr_outcome")
    )
    has_pr_receipt = bool(pr_number is not None and str(pr_number).strip() and candidate_sha)
    outcome_verified = bool(has_pr_receipt or (verified_non_pr_outcome and verifier_verdict))

    summary: dict[str, Any] = {}

    try:
        from fractalpus.routing.decision_ledger import record_routing_ledger_outcome

        overlay_id = str(
            card.get("overlay_id")
            or (card.get("pre_dispatch_binding") or {}).get("overlay_id")
            or ((card.get("dispatch_policy") or {}).get("selection_receipt") or {}).get("overlay_id")
            or ""
        ).strip()
        summary["routing_ledger"] = record_routing_ledger_outcome(
            source="retire",
            passed=passed,
            role=role,
            model_tier=tier,
            model=model,
            task_family=task_family,
            token_cost_usd=cost_usd,
            conversation_id=cid,
            wave_id=eff_wave_id,
            overlay_id=overlay_id,
            ops_dir=target_ops,
            pr_number=pr_number,
            candidate_sha=candidate_sha,
            outcome_verified=outcome_verified,
            verified_non_pr_outcome=verified_non_pr_outcome,
            verifier_verdict=verifier_verdict,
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
            context={
                "source": "retire",
                "slot": eff_slot,
                "role": role,
                "task_family": task_family,
            },
        )
    except Exception as exc:  # noqa: BLE001
        summary["routing_economy"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from fractalpus.specialization.squads import record_squad_outcome

        summary["squad_outcome"] = record_squad_outcome(
            ops_dir=target_ops,
            task_title=eff_slot or eff_wave_id or "retire-outcome",
            brief_text=f"Retire outcome for {cid or eff_slot}",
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
    resolved_repo: pathlib.Path | None = pathlib.Path(repo_root) if repo_root is not None else None
    target_ops: pathlib.Path | None = None
    eff_shifts_dir: pathlib.Path | str | None = shifts_dir
    pre_retire_card: dict[str, Any] = {}
    if ops_dir is not None or repo_root is not None:
        target_ops = (
            pathlib.Path(ops_dir)
            if ops_dir is not None
            else (resolved_repo / ".ops" if resolved_repo is not None else pathlib.Path.cwd() / ".ops")
        )
        if eff_shifts_dir is None:
            eff_shifts_dir = target_ops / "shifts"
        pre_retire_card = _load_retire_card(
            cid,
            target_ops=target_ops,
            shifts_dir=eff_shifts_dir,
        )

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
    if target_ops is not None:
        outcome_ctx: dict[str, Any] = {
            "actual_usd": actual_usd if actual_usd is not None else 0.0,
            "rollback_budget": rollback_budget,
        }
        if pre_retire_card:
            outcome_ctx["retired_card"] = pre_retire_card
        if eff_shifts_dir is not None:
            outcome_ctx["shifts_dir"] = str(eff_shifts_dir)
        outcomes = _record_closed_loop_retire_outcomes(
            target_ops=target_ops,
            repo_root=resolved_repo,
            retired_cids=[cid],
            shifts_dir=eff_shifts_dir,
            context=outcome_ctx,
        )
        if isinstance(result, dict):
            result["closed_loop_outcomes"] = outcomes
    return result


def _run_retire_smartscript_and_s2_hooks(
    *,
    repo_root: pathlib.Path | None,
    ops_dir: pathlib.Path | None = None,
    retired_cids: Sequence[str] = (),
    handoff_text: str = "",
    handoff_threshold: int = 1200,
    dry_run: bool = False,
    emit_receipt: bool = True,
    failed: bool = False,
) -> dict[str, Any]:
    """Fail-open SmartScripts portal telemetry + S2 :floor handoff compression hook."""
    summary: dict[str, Any] = {
        "smartscript_receipt_recorded": False,
        "s2_floor_triggered": False,
        "s2_floor_result": None,
        "capability_ledger_recorded": False,
    }
    try:
        root = pathlib.Path(repo_root).resolve() if repo_root is not None else pathlib.Path.cwd()
        target_ops = (
            pathlib.Path(ops_dir)
            if ops_dir is not None
            else (
                pathlib.Path(os.environ["FRACTALPUS_OPS_DIR"])
                if os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
                else root / ".ops"
            )
        )
        ts_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        provenance = "dry_run" if dry_run else "live_execution"

        # 1. Record SmartScript portal telemetry receipt.
        if emit_receipt:
            try:
                receipt_path = target_ops / "smartscripts" / "exec_receipts.jsonl"
                receipt_path.parent.mkdir(parents=True, exist_ok=True)
                retired_list = [str(c) for c in retired_cids if str(c or "").strip()]
                is_live_success = (not dry_run) and bool(retired_list) and (not failed)
                execution_id = f"rp-{uuid.uuid4().hex[:12]}"
                receipt: dict[str, Any] = {
                    "ts_utc": ts_utc,
                    "skill_id": "retire-and-prune",
                    "execution_id": execution_id,
                    "success": is_live_success,
                    "execution_mode": "dry_run" if dry_run else "live",
                    "provenance": provenance,
                    "tokens_saved_est": 120 if is_live_success else 0,
                    "source": "bus_retire",
                    "retired_cids": retired_list,
                    "dry_run": dry_run,
                }
                if is_live_success:
                    receipt["verified"] = True
                    receipt["effective"] = True
                if failed:
                    receipt["outcome"] = "failed"
                elif (not dry_run) and (not retired_list):
                    receipt["outcome"] = "noop"
                with receipt_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")
                summary["smartscript_receipt_recorded"] = True
                summary["execution_id"] = execution_id
            except Exception as exc:  # noqa: BLE001 - fail-open
                summary["smartscript_receipt_error"] = f"{type(exc).__name__}: {exc}"

        # 2. Trigger S2 :floor handoff compression when oversized.
        if len(handoff_text) > handoff_threshold:
            from fractalpus.routing.s2_floor_arbitrage import S2FloorArbitrageActivator

            activator = S2FloorArbitrageActivator(repo_root=root)
            s2_result = activator.dispatch(
                "handoff_compression",
                handoff_text,
                metadata={"source": "bus_retire", "retired_cids": list(retired_cids)},
            )
            summary["s2_floor_triggered"] = True
            summary["s2_floor_result"] = s2_result

            try:
                ledger_path = target_ops / "capability_ledger.jsonl"
                ledger_path.parent.mkdir(parents=True, exist_ok=True)
                event = {
                    "ts_utc": ts_utc,
                    "capability_id": "s2_deepseek_floor",
                    "source": "bus_retire",
                    "workload": "handoff_compression",
                    "handoff_chars": len(handoff_text),
                    "retired_cids": list(retired_cids),
                    "provenance": provenance,
                }
                with ledger_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
                summary["capability_ledger_recorded"] = True
            except Exception as exc:  # noqa: BLE001 - fail-open
                summary["capability_ledger_error"] = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 - fail-open
        summary["hook_error"] = f"{type(exc).__name__}: {exc}"
    return summary


_DEFERRED_SWEEP_LOCK = threading.Lock()
_DEFERRED_SWEEP_THREADS: list[threading.Thread] = []
_DEFERRED_SWEEP_SCHEDULED = 0
_DEFERRED_SWEEP_COMPLETED = 0


def _should_run_sync_retire_sweeps(context: Mapping[str, Any] | None) -> bool:
    """Return True when caller explicitly opts in to synchronous retire cost/orphan sweeps."""
    if not isinstance(context, Mapping):
        return False
    return any(
        bool(context.get(key, False))
        for key in ("sync_sweeps", "reap_orphans", "sync_telemetry", "kill_owned_pids")
    )


def deferred_retire_sweep_stats() -> dict[str, int]:
    """Return current counts for background deferred retire sweeps."""
    with _DEFERRED_SWEEP_LOCK:
        scheduled = _DEFERRED_SWEEP_SCHEDULED
        completed = _DEFERRED_SWEEP_COMPLETED
        pending = len(_DEFERRED_SWEEP_THREADS)
    return {
        "scheduled": scheduled,
        "completed": completed,
        "pending": pending,
    }


def run_deferred_retire_sweeps(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: Sequence[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: Mapping[str, Any] | None = None,
    resolve_org_bus_fn: Callable[[], Any] | None = None,
    load_prior_costs_fn: Callable[[pathlib.Path], dict[str, float]] | None = None,
    defer_prior_costs: bool = True,
    defer_reap_expired: bool = True,
) -> dict[str, Any]:
    """Execute deferred cost history and expired-reservation sweeps off the retire critical path."""
    if dry_run:
        return {"ok": True, "skipped": "dry_run", "prior_costs_count": 0, "reaped_expired": False}
    target_ops = (
        pathlib.Path(ops_dir)
        if ops_dir is not None
        else (
            pathlib.Path(os.environ["FRACTALPUS_OPS_DIR"])
            if os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
            else pathlib.Path(repo_root) / ".ops"
        )
    )
    summary: dict[str, Any] = {
        "ok": True,
        "ops_dir": str(target_ops),
        "wave_id": wave_id,
        "slot": slot,
        "retired_count": len(list(retired_cids or ())),
        "prior_costs_count": 0,
        "reaped_expired": False,
        "errors": [],
    }
    if not target_ops.exists():
        return summary

    if defer_prior_costs:
        loader = load_prior_costs_fn if load_prior_costs_fn is not None else _load_prior_costs
        try:
            prior_costs = loader(target_ops)
            summary["prior_costs_count"] = len(prior_costs) if isinstance(prior_costs, Mapping) else 0
        except ImportError as exc:
            summary["ok"] = False
            summary["errors"].append(f"prior_costs:ImportError: {exc}")
        except Exception as exc:  # noqa: BLE001 — fail-open background sweep
            summary["ok"] = False
            summary["errors"].append(f"prior_costs:{type(exc).__name__}: {exc}")
            _log_degraded_hook("deferred_retire_prior_costs", exc, ops_dir=target_ops)

    if defer_reap_expired:
        ob = (resolve_org_bus_fn or resolve_org_bus)()
        budget_ledger = None
        try:
            budget_ledger = _open_budget_ledger_fast(ob, target_ops)
            if budget_ledger is not None:
                budget_ledger.reap_expired()
                summary["reaped_expired"] = True
        except Exception as exc:  # noqa: BLE001 — fail-open background sweep
            summary["ok"] = False
            summary["errors"].append(f"reap_expired:{type(exc).__name__}: {exc}")
            _log_degraded_hook("deferred_budget_reap_expired", exc, ops_dir=target_ops)
        finally:
            if budget_ledger is not None:
                try:
                    budget_ledger.close()
                except Exception as exc:  # noqa: BLE001
                    _log_degraded_hook("deferred_budget_ledger_close", exc, ops_dir=target_ops)

    del context
    return summary


def schedule_deferred_retire_sweeps(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: Sequence[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: Mapping[str, Any] | None = None,
    resolve_org_bus_fn: Callable[[], Any] | None = None,
    load_prior_costs_fn: Callable[[pathlib.Path], dict[str, float]] | None = None,
    defer_prior_costs: bool = True,
    defer_reap_expired: bool = True,
) -> threading.Thread:
    """Spawn a daemon thread to run deferred cost/orphan sweeps without blocking retire."""
    global _DEFERRED_SWEEP_SCHEDULED
    cids_snapshot = [str(c).strip() for c in (retired_cids or ()) if str(c).strip()]
    ctx_snapshot = dict(context) if isinstance(context, Mapping) else None
    ob_fn = resolve_org_bus_fn or resolve_org_bus

    def _runner() -> None:
        global _DEFERRED_SWEEP_COMPLETED
        try:
            run_deferred_retire_sweeps(
                repo_root=repo_root,
                ops_dir=ops_dir,
                wave_id=wave_id,
                retired_cids=cids_snapshot,
                slot=slot,
                dry_run=dry_run,
                context=ctx_snapshot,
                resolve_org_bus_fn=ob_fn,
                load_prior_costs_fn=load_prior_costs_fn,
                defer_prior_costs=defer_prior_costs,
                defer_reap_expired=defer_reap_expired,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open background thread
            _log_degraded_hook(
                "deferred_retire_sweep_thread",
                exc,
                ops_dir=pathlib.Path(ops_dir) if ops_dir is not None else None,
            )
        finally:
            cur = threading.current_thread()
            with _DEFERRED_SWEEP_LOCK:
                _DEFERRED_SWEEP_COMPLETED += 1
                if cur in _DEFERRED_SWEEP_THREADS:
                    _DEFERRED_SWEEP_THREADS.remove(cur)

    thread = threading.Thread(target=_runner, name="bus-retire-deferred-sweeps", daemon=True)
    with _DEFERRED_SWEEP_LOCK:
        _DEFERRED_SWEEP_SCHEDULED += 1
        _DEFERRED_SWEEP_THREADS.append(thread)
    thread.start()
    return thread


def _schedule_closed_loop_retire_outcomes(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path | None,
    retired_cids: Sequence[str],
    slot: str = "",
    wave_id: str = "",
    shifts_dir: pathlib.Path | str | None = None,
    context: Mapping[str, Any] | None = None,
) -> threading.Thread:
    """Schedule closed-loop retire outcome recording on a tracked daemon thread."""
    global _DEFERRED_SWEEP_SCHEDULED
    cids_snapshot = [str(c).strip() for c in retired_cids if str(c).strip()]
    ctx_snapshot = dict(context) if isinstance(context, Mapping) else None

    def _runner() -> None:
        global _DEFERRED_SWEEP_COMPLETED
        try:
            _record_closed_loop_retire_outcomes(
                target_ops=target_ops,
                repo_root=repo_root,
                retired_cids=cids_snapshot,
                slot=slot,
                wave_id=wave_id,
                shifts_dir=shifts_dir,
                context=ctx_snapshot,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open background thread
            _log_degraded_hook(
                "deferred_closed_loop_retire_outcomes",
                exc,
                ops_dir=target_ops,
            )
        finally:
            cur = threading.current_thread()
            with _DEFERRED_SWEEP_LOCK:
                _DEFERRED_SWEEP_COMPLETED += 1
                if cur in _DEFERRED_SWEEP_THREADS:
                    _DEFERRED_SWEEP_THREADS.remove(cur)

    thread = threading.Thread(
        target=_runner,
        name="bus-retire-closed-loop-outcomes",
        daemon=True,
    )
    with _DEFERRED_SWEEP_LOCK:
        _DEFERRED_SWEEP_SCHEDULED += 1
        _DEFERRED_SWEEP_THREADS.append(thread)
    thread.start()
    return thread


def drain_deferred_retire_sweeps(timeout: float = 10.0) -> int:
    """Join currently tracked deferred retire sweep threads up to ``timeout`` seconds."""
    with _DEFERRED_SWEEP_LOCK:
        threads = list(_DEFERRED_SWEEP_THREADS)
    deadline = time.monotonic() + max(0.0, float(timeout))
    joined = 0
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
        if not thread.is_alive():
            joined += 1
    return joined


def _has_direct_attr(obj: Any, name: str) -> bool:
    """Return True if *name* is defined directly on *obj* or its MRO (bypassing lazy __getattr__)."""
    if name in getattr(obj, "__dict__", {}):
        return True
    return any(name in getattr(cls, "__dict__", {}) for cls in type(obj).__mro__)


def _open_budget_ledger_fast(
    ob: Any,
    target_ops: pathlib.Path,
    *,
    force_open: bool = False,
) -> Any | None:
    """Open BudgetLedger directly without triggering heavy ``budget_circuit_cell`` imports."""
    if _has_direct_attr(ob, "get_budget_ledger"):
        return ob.get_budget_ledger(target_ops)
    db_path = target_ops / "budget.sqlite"
    if not force_open and not db_path.is_file():
        return None
    from fractalpus.budget.ledger import BudgetLedger

    return BudgetLedger(db_path)


def _run_post_retire_hooks_deferred_sweeps(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: list[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: dict[str, Any] | None = None,
    resolve_org_bus_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run critical-path post-retire hooks while deferring cost/orphan scans."""
    ob = (resolve_org_bus_fn or resolve_org_bus)()
    target_ops = pathlib.Path(ops_dir) if ops_dir is not None else (pathlib.Path(repo_root) / ".ops")
    ctx = dict(context or {})
    cids = [str(c).strip() for c in (retired_cids or ()) if str(c).strip()]
    rollback_flag = bool(ctx.get("rollback_budget", False))
    actual_usd_arg = ctx.get("actual_usd")
    if actual_usd_arg is None:
        actual_usd_arg = ctx.get("cost_usd")
    passed_flag = not rollback_flag
    explicit_res_id = str(ctx.get("reservation_id") or "").strip()
    shifts_dir_hint: pathlib.Path | None = None
    raw_sdir = str(ctx.get("shifts_dir") or "").strip()
    if raw_sdir:
        shifts_dir_hint = pathlib.Path(raw_sdir)

    needs_prior_costs = bool(cids and (actual_usd_arg is None or len(cids) > 1))
    result: dict[str, Any] = {
        "ok": True,
        "ops_dir": str(target_ops),
        "wave_id": wave_id,
        "retired_count": len(cids),
        "slot": slot,
        "budget_settled": [],
        "tier_outcomes_emitted": 0,
        "role_outcomes_emitted": 0,
        "thompson_updates": 0,
        "pareto_bandit_updates": 0,
        "causal_blame_records_emitted": 0,
        "brier_outcomes_emitted": 0,
        "backlog_transferred_count": 0,
        "cage_cal_entries": 0,
        "auto_evolve_ran": False,
        "speciation_ran": False,
        "deferred_telemetry": not bool(ctx.get("sync_telemetry", False)),
        "deferred_sweeps": True,
        "prior_costs_deferred": needs_prior_costs,
        "reap_expired_deferred": False,
    }

    _run_amortized_rsi_closeout(
        ob=ob,
        repo_root=repo_root,
        target_ops=target_ops,
        wave_id=wave_id,
        cids=cids,
        ctx=ctx,
        result=result,
    )

    budget_ledger = None
    preloaded_card_hint = ctx.get("retired_card") if isinstance(ctx.get("retired_card"), dict) else {}
    has_res_hint = bool(explicit_res_id or str(preloaded_card_hint.get("budget_reservation_id") or "").strip())
    if target_ops.exists():
        try:
            budget_ledger = _open_budget_ledger_fast(ob, target_ops, force_open=has_res_hint)
        except Exception as exc:  # noqa: BLE001
            budget_ledger = None
            _log_degraded_hook("budget_ledger_init", exc, ops_dir=target_ops)
    settled_ids: list[str] = []
    seen_res_ids: set[str] = set()
    shift_records: list[dict[str, Any]] = []
    cards_by_cid: dict[str, dict[str, Any]] = {}
    defer_reap_expired = budget_ledger is not None
    result["reap_expired_deferred"] = defer_reap_expired
    try:
        preloaded_card = ctx.get("retired_card") if isinstance(ctx.get("retired_card"), dict) else None
        for cid in cids:
            card_dict, shift_record, _tier_written = _settle_and_record_single_cid(
                ob=ob,
                cid=cid,
                cids_count=len(cids),
                preloaded_card=preloaded_card,
                shifts_dir_hint=shifts_dir_hint,
                repo_root=repo_root,
                target_ops=target_ops,
                budget_ledger=budget_ledger,
                seen_res_ids=seen_res_ids,
                settled_ids=settled_ids,
                explicit_res_id=explicit_res_id,
                passed_flag=passed_flag,
                actual_usd_arg=actual_usd_arg,
                rollback_flag=rollback_flag,
                prior_costs={},
                wave_id=wave_id,
                slot=slot,
                ctx=ctx,
                result=result,
            )
            cards_by_cid[cid] = card_dict
            shift_records.append(shift_record)
        if (
            budget_ledger is not None
            and explicit_res_id
            and explicit_res_id not in seen_res_ids
            and not cids
            and _finalize_budget_reservation_on_retire(
                ob,
                budget_ledger,
                explicit_res_id,
                passed_flag=passed_flag,
                actual_usd=actual_usd_arg,
                rollback_flag=rollback_flag,
                target_ops=target_ops,
            )
        ):
            settled_ids.append(explicit_res_id)
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception as exc:  # noqa: BLE001
                _log_degraded_hook("budget_ledger_close", exc, ops_dir=target_ops)

    _run_post_retire_tail_hooks(
        repo_root=repo_root,
        target_ops=target_ops,
        cids=cids,
        cards_by_cid=cards_by_cid,
        shift_records=shift_records,
        ctx=ctx,
        dry_run=dry_run,
        result=result,
    )

    if target_ops.exists() and (needs_prior_costs or defer_reap_expired):
        schedule_deferred_retire_sweeps(
            repo_root=repo_root,
            ops_dir=target_ops,
            wave_id=wave_id,
            retired_cids=cids,
            slot=slot,
            dry_run=dry_run,
            context=ctx,
            resolve_org_bus_fn=resolve_org_bus_fn or resolve_org_bus,
            defer_prior_costs=needs_prior_costs,
            defer_reap_expired=defer_reap_expired,
        )

    result["budget_settled"] = settled_ids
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
    """Forward to post-retire orchestrator with dynamic ``resolve_org_bus`` lookup.

    By default, defers synchronous cost-history scans (``_load_prior_costs``) and
    expired-reservation reaps (``budget_ledger.reap_expired``) off the critical
    retire path while preserving atomic budget lease release. Callers may opt in
    to synchronous sweeps via ``context={"sync_sweeps": True}`` (or
    ``reap_orphans=True`` / ``sync_telemetry=True`` / ``kill_owned_pids=True``).
    """
    if dry_run or _should_run_sync_retire_sweeps(context):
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
        if isinstance(result, dict) and not dry_run:
            result["deferred_sweeps"] = False
    else:
        result = _run_post_retire_hooks_deferred_sweeps(
            repo_root=repo_root,
            ops_dir=ops_dir,
            wave_id=wave_id,
            retired_cids=retired_cids,
            slot=slot,
            dry_run=dry_run,
            context=context,
            resolve_org_bus_fn=resolve_org_bus,
        )
    target_ops = (
        pathlib.Path(ops_dir)
        if ops_dir is not None
        else (
            pathlib.Path(os.environ["FRACTALPUS_OPS_DIR"])
            if os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
            else pathlib.Path(repo_root) / ".ops"
        )
    )
    handoff_text = ""
    if isinstance(context, Mapping):
        raw_handoff = context.get("handoff_text") or context.get("handoff") or ""
        if isinstance(raw_handoff, str):
            handoff_text = raw_handoff
    had_failure = False
    if isinstance(result, Mapping):
        if result.get("errors") or result.get("descendant_errors"):
            had_failure = True
        custody = result.get("backlog_custody_transfer")
        if isinstance(custody, Mapping) and custody.get("ok") is False:
            had_failure = True
    retired_list = [str(c) for c in (retired_cids or ()) if str(c or "").strip()]
    ss_s2_hooks = _run_retire_smartscript_and_s2_hooks(
        repo_root=pathlib.Path(repo_root),
        ops_dir=target_ops,
        retired_cids=retired_list,
        handoff_text=handoff_text,
        dry_run=dry_run,
        emit_receipt=bool(dry_run or retired_list or had_failure),
        failed=had_failure,
    )
    if isinstance(result, dict):
        result["smartscript_s2_hooks"] = ss_s2_hooks
    if not dry_run:
        outcome_ctx: dict[str, Any] = dict(context) if isinstance(context, Mapping) else {}
        eff_shifts_dir: pathlib.Path | str | None = outcome_ctx.get("shifts_dir") or (target_ops / "shifts")
        if not outcome_ctx.get("retired_card") and retired_cids:
            pre_card = _load_retire_card(
                str(retired_cids[0]),
                target_ops=target_ops,
                shifts_dir=eff_shifts_dir,
                context=outcome_ctx,
            )
            if pre_card:
                outcome_ctx["retired_card"] = pre_card
        if _should_run_sync_retire_sweeps(context):
            outcomes = _record_closed_loop_retire_outcomes(
                target_ops=target_ops,
                repo_root=pathlib.Path(repo_root),
                retired_cids=list(retired_cids or ()),
                slot=slot,
                wave_id=wave_id or "",
                shifts_dir=eff_shifts_dir,
                context=outcome_ctx,
            )
            if isinstance(result, dict):
                result["closed_loop_outcomes"] = outcomes
        else:
            _schedule_closed_loop_retire_outcomes(
                target_ops=target_ops,
                repo_root=pathlib.Path(repo_root),
                retired_cids=list(retired_cids or ()),
                slot=slot,
                wave_id=wave_id or "",
                shifts_dir=eff_shifts_dir,
                context=outcome_ctx,
            )
            if isinstance(result, dict):
                result["closed_loop_outcomes"] = {"deferred": True, "scheduled": True}
    return result


def _resolve_retire_target_level(args: argparse.Namespace) -> str:
    """Best-effort lowercase level ('l0', 'l1', 'l2', 'l3', or '') for a single retire target."""
    cid = str(getattr(args, "conversation_id", "") or "").strip()
    if not cid:
        pos = getattr(args, "positional_cids", None)
        if isinstance(pos, Sequence) and not isinstance(pos, (str, bytes)) and len(pos) == 1:
            cid = str(pos[0] or "").strip()
    if not cid:
        return ""
    raw_root = getattr(args, "repo_root", None) or getattr(args, "repo", None)
    raw_ops = getattr(args, "ops_dir", None)
    raw_shifts = getattr(args, "shifts_dir", None)
    repo_root = pathlib.Path(raw_root) if raw_root else pathlib.Path.cwd()
    target_ops = pathlib.Path(raw_ops) if raw_ops else (repo_root / ".ops")
    card = _load_retire_card(
        cid,
        target_ops=target_ops,
        shifts_dir=pathlib.Path(raw_shifts) if raw_shifts else None,
    )
    return str(card.get("level") or "").strip().lower()


def resolve_daemon_preservation_policy(args: argparse.Namespace | Any) -> dict[str, Any]:
    """Resolve daemon-preservation policy for ``bus retire``.

    Defaults to ``preserve_daemons=True`` and ``kill_owned_pids=False``, which
    suppresses orphan/daemon reaping so retiring a shift never kills detached
    background daemons unless callers explicitly opt in with ``--kill-owned-pids``
    or ``--no-preserve-daemons``.
    """
    raw_preserve = getattr(args, "preserve_daemons", True)
    preserve_daemons = True if raw_preserve is None else bool(raw_preserve)
    kill_owned_pids = bool(getattr(args, "kill_owned_pids", False))
    no_reap = bool(getattr(args, "no_reap_orphans", False))
    raw_reap = getattr(args, "reap_orphans", None)

    if preserve_daemons and not kill_owned_pids:
        reap_effective = False
        reason = "preserved_default"
    elif no_reap or raw_reap is False:
        reap_effective = False
        reason = "explicitly_disabled"
    elif kill_owned_pids:
        reap_effective = True
        reason = "kill_owned_pids_opt_in"
    else:
        reap_effective = True if raw_reap is None else bool(raw_reap)
        reason = "no_preserve_daemons_opt_in" if reap_effective else "explicitly_disabled"

    return {
        "preserve_daemons": preserve_daemons,
        "kill_owned_pids": kill_owned_pids,
        "reap_orphans_effective": reap_effective,
        "reason": reason,
    }


def apply_daemon_preservation_policy(args: argparse.Namespace | Any) -> dict[str, Any]:
    """Apply ``resolve_daemon_preservation_policy`` onto ``args`` in-place."""
    policy = resolve_daemon_preservation_policy(args)
    args.preserve_daemons = policy["preserve_daemons"]
    args.kill_owned_pids = policy["kill_owned_pids"]
    args.reap_orphans = policy["reap_orphans_effective"]
    args.daemon_preservation = policy
    return policy


def _record_bus_state_event_safe(
    event_type: str,
    *,
    conversation_id: str = "",
    slot: str = "",
    payload: dict[str, Any] | None = None,
    ops_dir: pathlib.Path | str | None = None,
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


class _NoRecursiveFastPathBusProxy:
    """Proxy wrapping org_bus so ``retire_conversation_tree(..., recursive=False)`` fast-paths."""

    def __init__(self, ob: Any) -> None:
        self._ob = ob

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ob, name)

    def retire_conversation_tree(
        self,
        cid: str,
        *,
        archive: bool = True,
        recursive: bool = True,
        prefix: str = "[SHIFT-ENDED]",
        shifts_dir: str | pathlib.Path | None = None,
        repo_root: str | pathlib.Path | None = None,
        manifest_path: str = "",
        cascade_active: bool = False,
        exclude_cids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if not recursive:
            return _fast_retire_conversation_impl(
                cid,
                archive=archive,
                prefix=prefix,
                shifts_dir=shifts_dir or None,
                repo_root=repo_root or None,
                call_cs_fn=getattr(self._ob, "call_cs", None),
                resolve_org_bus_fn=lambda: self._ob,
            )
        try:
            return self._ob.retire_conversation_tree(
                cid,
                archive=archive,
                recursive=recursive,
                prefix=prefix,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                manifest_path=manifest_path,
                cascade_active=cascade_active,
                exclude_cids=exclude_cids,
            )
        except TypeError:
            return self._ob.retire_conversation_tree(
                cid,
                archive=archive,
                recursive=recursive,
                prefix=prefix,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                manifest_path=manifest_path,
            )


def cmd_retire(args: argparse.Namespace) -> int:
    """Forward to CLI retire modes with dynamic ``resolve_org_bus`` lookup."""
    t_total_start = time.perf_counter()
    phase_timings_ms: dict[str, float] = {}
    t0 = time.perf_counter()
    policy = apply_daemon_preservation_policy(args)
    raw_root = getattr(args, "repo_root", None) or getattr(args, "repo", None)
    raw_ops = getattr(args, "ops_dir", None)
    handoff_text = str(getattr(args, "handoff", None) or getattr(args, "message", None) or "")
    if len(handoff_text) > 1200:
        _run_retire_smartscript_and_s2_hooks(
            repo_root=pathlib.Path(raw_root) if raw_root else None,
            ops_dir=pathlib.Path(raw_ops) if raw_ops else None,
            handoff_text=handoff_text,
            dry_run=bool(getattr(args, "dry_run", False)),
            emit_receipt=False,
        )
    phase_timings_ms["policy_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    explicit_no_recursive = getattr(args, "recursive", None) is False
    if explicit_no_recursive:
        # Explicit --no-recursive MUST stay strictly non-recursive without scanning shift cards.
        args.recursive = False
    else:
        target_level = _resolve_retire_target_level(args)
        if target_level == "l0":
            # L0 -> L0 shift rotations MUST stay strictly non-recursive so active L1/L2/L3 trees survive.
            args.recursive = False
        elif target_level in {"l1", "l2"} and bool(getattr(args, "archive", True)):
            # Retiring a completed L2 (or L1 Epic) sweeps IDLE/completed descendants cleanly.
            args.recursive = True
    phase_timings_ms["resolve_level_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    sync_sweeps_flag = bool(getattr(args, "sync_sweeps", False)) or bool(
        policy.get("kill_owned_pids", False)
    )

    def _bound_post_retire_hooks(**kwargs: Any) -> dict[str, Any]:
        if sync_sweeps_flag:
            merged_ctx = dict(kwargs.get("context") or {})
            merged_ctx.setdefault("sync_sweeps", True)
            kwargs["context"] = merged_ctx
        return _run_post_retire_hooks(**kwargs)

    def _resolve_bus_for_retire() -> Any:
        ob = resolve_org_bus()
        if getattr(args, "recursive", None) is False:
            return _NoRecursiveFastPathBusProxy(ob)
        return ob

    try:
        t0 = time.perf_counter()
        rc = run_cmd_retire(
            args,
            resolve_org_bus_fn=_resolve_bus_for_retire,
            run_post_retire_hooks_fn=_bound_post_retire_hooks,
        )
        phase_timings_ms["run_cmd_retire_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        t0 = time.perf_counter()
        event_id = _record_bus_state_event_safe(
            "retire",
            conversation_id=str(getattr(args, "conversation_id", "") or "").strip(),
            slot=str(getattr(args, "slot", "") or "").strip(),
            payload={
                "rc": int(rc),
                "dry_run": bool(getattr(args, "dry_run", False)),
                "archive": bool(getattr(args, "archive", True)),
            },
            ops_dir=raw_ops,
        )
        phase_timings_ms["state_store_event_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        phase_timings_ms["total_ms"] = round((time.perf_counter() - t_total_start) * 1000.0, 2)
        if getattr(args, "json", False):
            meta: dict[str, Any] = {
                "daemon_preservation": policy,
                "phase_timings_ms": phase_timings_ms,
            }
            if event_id is not None:
                meta["state_store_event_id"] = event_id
            print(
                json.dumps(meta, sort_keys=True),
                file=sys.stderr,
                flush=True,
            )
        return rc
    except Exception as exc:
        phase_timings_ms["total_ms"] = round((time.perf_counter() - t_total_start) * 1000.0, 2)
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "action": "retire",
                        "daemon_preservation": policy,
                        "phase_timings_ms": phase_timings_ms,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                ),
                file=sys.stderr,
                flush=True,
            )
            return 1
        raise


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


def _silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def find_bus_status_fast_binary(
    repo_root: pathlib.Path | str | None = None,
) -> pathlib.Path | None:
    """Locate the native ``bus_status_fast`` Blood S0 binary if built."""
    root = (
        pathlib.Path(repo_root).resolve()
        if repo_root is not None
        else pathlib.Path(__file__).resolve().parents[2]
    )
    target_dir = root / "fractalpus-native" / "bus_status_fast" / "target"
    for name in ("bus_status_fast.exe", "bus_status_fast"):
        candidate = target_dir / name
        if candidate.is_file():
            return candidate
    return None


def parse_batch_cids_fast(
    raw_values: Sequence[str] | None,
    *,
    binary_path: pathlib.Path | str | None = None,
) -> tuple[list[str], bool]:
    """Parse and deduplicate batch CIDs via Blood S0 binary with Python fallback."""
    if not raw_values:
        return ([], False)
    joined = ",".join(str(v) for v in raw_values if v is not None)
    if not joined.strip():
        return ([], False)

    bin_path: pathlib.Path | None = (
        pathlib.Path(binary_path)
        if binary_path is not None
        else find_bus_status_fast_binary()
    )
    if bin_path is not None and bin_path.is_file():
        try:
            proc = subprocess.run(
                [str(bin_path), "parse-cids", joined],
                check=False,
                capture_output=True,
                text=True,
                timeout=5.0,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if (
                    isinstance(data, dict)
                    and data.get("ok") is True
                    and isinstance(data.get("cids"), list)
                ):
                    return ([str(cid) for cid in data["cids"]], True)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    return (parse_batch_cids(raw_values), False)


def resolve_retire_targets_fast(
    args: argparse.Namespace,
    *,
    binary_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Resolve retire targets, normalizing batch CIDs via Blood S0 when available."""
    result = resolve_retire_targets(args)
    if (
        isinstance(result, dict)
        and result.get("ok")
        and result.get("mode") == "batch"
        and result.get("cids")
    ):
        normalized, used_native = parse_batch_cids_fast(
            result["cids"],
            binary_path=binary_path,
        )
        result["cids"] = normalized
        result["used_native"] = used_native
        result["engine"] = "blood_s0" if used_native else "python_fallback"
        return result
    if isinstance(result, dict):
        result["used_native"] = False
        result["engine"] = "python_fallback"
    return result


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
    choices = getattr(subparsers, "choices", None)
    p_retire = choices.get("retire") if isinstance(choices, dict) else None
    if p_retire is not None:
        existing_opts = getattr(p_retire, "_option_string_actions", {})
        if "--json" not in existing_opts:
            p_retire.add_argument(
                "--json",
                action="store_true",
                help="Emit structured JSON output on both success and error paths",
            )
        if "--preserve-daemons" not in existing_opts:
            p_retire.add_argument(
                "--preserve-daemons",
                action=argparse.BooleanOptionalAction,
                default=True,
                help="Preserve detached background daemons during retire (default: True)",
            )
        if "--kill-owned-pids" not in existing_opts:
            p_retire.add_argument(
                "--kill-owned-pids",
                action="store_true",
                default=False,
                help="Explicit opt-in to reap owned daemon PIDs during retire",
            )
        if "--sync-sweeps" not in existing_opts:
            p_retire.add_argument(
                "--sync-sweeps",
                action="store_true",
                default=False,
                help="Run cost-history and expired-reservation sweeps synchronously during retire",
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
    "_run_retire_smartscript_and_s2_hooks",
    "_should_skip_auto_reap",
    "_slim_retire_output",
    "_transfer_integration_backlog_custody_on_retire",
    "_update_pareto_bandit_on_retire",
    "_update_thompson_bandit_on_retire",
    "_utc_now_iso",
    "apply_daemon_preservation_policy",
    "auto_ingest_closeout_memory",
    "cmd_close_wave",
    "cmd_retire",
    "cmd_rotate",
    "cmd_rotate_shift",
    "deferred_retire_sweep_stats",
    "drain_deferred_retire_sweeps",
    "execute_batch_retire",
    "fast_retire_conversation",
    "find_bus_status_fast_binary",
    "get_keepalive_cs_client",
    "list_bus_directory",
    "normalize_loopback_address",
    "parse_batch_cids",
    "parse_batch_cids_fast",
    "register_bus_command",
    "register_retire_commands",
    "resolve_daemon_preservation_policy",
    "resolve_org_bus",
    "resolve_retire_targets",
    "resolve_retire_targets_fast",
    "run_deferred_retire_sweeps",
    "schedule_deferred_retire_sweeps",
]
