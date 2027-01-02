"""Stage helpers for post-retire hook execution."""

from __future__ import annotations

import logging
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any

from fractalpus.bus.retire_cells.attribution import (
    _attribute_and_record_causal_blame_on_retire,
    _classify_five_state_outcome,
    _has_utilization_veto,
    _resolve_role_outcome_attribution,
)
from fractalpus.bus.retire_cells.bandits import (
    _update_pareto_bandit_on_retire,
    _update_thompson_bandit_on_retire,
)
from fractalpus.bus.retire_cells.cards import (
    _cleanup_retired_worktree_pool,
    _prune_retired_card_hints,
    _read_shift_card_active_or_legacy,
)
from fractalpus.bus.retire_cells.common import (
    _RSI_AMORTIZE_EVERY_N,
    _RSI_AMORTIZE_INTERVAL_S,
    _atomic_write_json_local,
    _extract_latency_s,
    _finalize_budget_reservation_on_retire,
    _log_degraded_hook,
    _read_json_dict_safe,
    _utc_now_iso,
)
from fractalpus.bus.retire_cells.custody import (
    _transfer_integration_backlog_custody_on_retire,
)
from fractalpus.bus.retire_cells.decision_effect import (
    _resolve_active_gear,
    _resolve_retire_wave_id,
)
from fractalpus.bus.retire_cells.evidence import _extract_verified_outcome_evidence
from fractalpus.bus.retire_cells.outcome_hooks import (
    _emit_critical_resynthesis_envelope_if_needed,
    _emit_retire_ss31_reopen_witness_hooks,
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.bus.retire_cells.telemetry import (
    _emit_cage_cal_telemetry_on_retire,
    _run_amortized_speciation_and_evolve,
)

_DEFERRED_LOCK = threading.Lock()
_DEFERRED_THREADS: list[threading.Thread] = []
_logger = logging.getLogger(__name__)


def _defer_post_retire_task(fn: Callable[[], Any], *, name: str) -> threading.Thread:
    """Run a non-critical post-retire task in a daemon thread without blocking retire."""

    def _runner() -> None:
        try:
            fn()
        except Exception as exc:
            _log_degraded_hook(f"deferred_task:{name}", exc)
        finally:
            cur = threading.current_thread()
            with _DEFERRED_LOCK:
                if cur in _DEFERRED_THREADS:
                    _DEFERRED_THREADS.remove(cur)

    t = threading.Thread(target=_runner, name=name, daemon=True)
    with _DEFERRED_LOCK:
        _DEFERRED_THREADS.append(t)
    t.start()
    return t


def flush_deferred_post_retire_tasks(timeout_s: float = 10.0) -> int:
    """Join currently tracked deferred post-retire threads (for tests/shutdown)."""
    with _DEFERRED_LOCK:
        threads = list(_DEFERRED_THREADS)
    deadline = time.monotonic() + max(0.0, timeout_s)
    joined = 0
    for t in threads:
        remaining = max(0.0, deadline - time.monotonic())
        t.join(timeout=remaining)
        if not t.is_alive():
            joined += 1
    return joined


def _run_amortized_rsi_closeout(
    *, ob: Any, repo_root: pathlib.Path, target_ops: pathlib.Path,
    wave_id: str | None, cids: list[str], ctx: dict[str, Any], result: dict[str, Any],
) -> None:
    if not (target_ops.exists() and ob._rsi_on_retire_closeout is not None):
        return
    rsi_stamp_path = target_ops / ".rsi_retire_amortize.json"
    rsi_stamp = _read_json_dict_safe(rsi_stamp_path)
    rsi_now = time.time()
    rsi_last = float(rsi_stamp.get("last_run_epoch") or 0.0)
    rsi_pending = int(rsi_stamp.get("retires_since_run") or 0) + max(1, len(cids))
    should_run_rsi = (
        bool(ctx.get("force_rsi", False))
        or rsi_last <= 0.0
        or (rsi_now - rsi_last) >= _RSI_AMORTIZE_INTERVAL_S
        or rsi_pending >= _RSI_AMORTIZE_EVERY_N
    )
    if should_run_rsi:
        def _exec_rsi() -> None:
            try:
                rsi_res = ob._rsi_on_retire_closeout(repo_root=repo_root, ops_dir=target_ops, wave_id=wave_id)
                result["rsi"] = rsi_res
                try:
                    _atomic_write_json_local(
                        rsi_stamp_path,
                        {"last_run_epoch": rsi_now, "last_run_utc": _utc_now_iso(), "retires_since_run": 0},
                    )
                except (OSError, TypeError, ValueError) as stamp_exc:
                    _logger.debug("Failed to persist RSI retire amortize stamp %s: %s", rsi_stamp_path, stamp_exc)
            except Exception as exc:
                result["ok"] = False
                result["rsi_error"] = f"{type(exc).__name__}: {exc}"
                _log_degraded_hook("rsi_closeout", exc, ops_dir=target_ops)

        if bool(ctx.get("sync_telemetry", False)):
            _exec_rsi()
        else:
            result["rsi_deferred"] = True
            _defer_post_retire_task(_exec_rsi, name="bus-retire-rsi-closeout")
    else:
        result["rsi_amortized_skip"] = True
        try:
            _atomic_write_json_local(
                rsi_stamp_path,
                {
                    "last_run_epoch": rsi_last,
                    "last_run_utc": str(rsi_stamp.get("last_run_utc") or ""),
                    "retires_since_run": rsi_pending,
                },
            )
        except (OSError, TypeError, ValueError) as stamp_exc:
            _logger.debug("Failed to update RSI retire amortize skip stamp %s: %s", rsi_stamp_path, stamp_exc)


def _load_prior_costs(target_ops: pathlib.Path) -> dict[str, float]:
    prior_costs: dict[str, float] = {}
    try:
        from fractalpus.routing.thompson_bandit import measured_cost, tier_outcome_rows

        history, _ = tier_outcome_rows(target_ops)
        for row in history:
            if row.get("outcome_verified") is True and row.get("retirement_only") is not True:
                cost = measured_cost(row)
                if cost is not None:
                    prior_costs[str(row.get("conversation_id") or "").strip()] = cost
    except (OSError, UnicodeError) as exc:
        _log_degraded_hook("retire_cost_history", exc, ops_dir=target_ops)
    return prior_costs


def _resolve_stack_and_complexity(
    card: dict[str, Any], ctx: dict[str, Any], owned_globs_val: Any, gear_val: str, repo_root: pathlib.Path,
) -> tuple[str, str]:
    try:
        from fractalpus.routing.thompson_bandit import (
            infer_repo_stack,
            normalize_complexity_bucket,
        )

        repo_stack_val = str(
            card.get("repo_stack") or ctx.get("repo_stack")
            or infer_repo_stack(owned_globs=owned_globs_val, cwd=repo_root)
        )
        complexity_bucket_val = normalize_complexity_bucket(
            card.get("complexity_bucket") or ctx.get("complexity_bucket")
            or card.get("risk_tier") or ctx.get("risk_tier") or gear_val
        )
    except Exception:
        repo_stack_val = str(card.get("repo_stack") or ctx.get("repo_stack") or "unknown")
        complexity_bucket_val = str(
            card.get("complexity_bucket") or ctx.get("complexity_bucket") or gear_val or "unknown"
        )
    return repo_stack_val, complexity_bucket_val


def _has_direct_attr(obj: Any, name: str) -> bool:
    """Return True if *name* is defined directly on *obj* or its MRO (bypassing lazy __getattr__)."""
    if name in getattr(obj, "__dict__", {}):
        return True
    return any(name in getattr(cls, "__dict__", {}) for cls in type(obj).__mro__)


def _read_archived_card_fast(sdir: pathlib.Path, cid: str) -> dict[str, Any]:
    """Read an archived shift card without triggering heavy bus_cells imports."""
    clean_cid = str(cid or "").strip()
    if not clean_cid or not sdir.is_dir():
        return {}
    for rel in (sdir / "archive" / f"{clean_cid}.json", sdir / "archived" / f"{clean_cid}.json"):
        if rel.is_file():
            data = _read_json_dict_safe(rel)
            if data:
                return data
    return {}


def _settle_and_record_single_cid(
    *, ob: Any, cid: str, cids_count: int, preloaded_card: dict[str, Any] | None,
    shifts_dir_hint: pathlib.Path | None, repo_root: pathlib.Path, target_ops: pathlib.Path,
    budget_ledger: Any, seen_res_ids: set[str], settled_ids: list[str],
    explicit_res_id: str, passed_flag: bool, actual_usd_arg: Any, rollback_flag: bool,
    prior_costs: dict[str, float], wave_id: str | None, slot: str,
    ctx: dict[str, Any], result: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    sync_telemetry = bool(ctx.get("sync_telemetry", False))
    eff_shifts_dir = shifts_dir_hint or (target_ops / "shifts")
    if cids_count == 1 and preloaded_card:
        card = preloaded_card
    else:
        card = _read_shift_card_active_or_legacy(eff_shifts_dir, cid)
        if not card:
            card = _read_archived_card_fast(eff_shifts_dir, cid)
        if not card and _has_direct_attr(ob, "_resolve_retire_card_metadata"):
            card = ob._resolve_retire_card_metadata(cid, shifts_dir=shifts_dir_hint, repo_root=repo_root)
    card_dict = card if isinstance(card, dict) else {}
    res_id = str(card.get("budget_reservation_id") or "").strip()
    if not res_id and cids_count == 1 and explicit_res_id:
        res_id = explicit_res_id
    if budget_ledger is not None and res_id and res_id not in seen_res_ids:
        seen_res_ids.add(res_id)
        if _finalize_budget_reservation_on_retire(
            ob, budget_ledger, res_id, passed_flag=passed_flag,
            actual_usd=actual_usd_arg, rollback_flag=rollback_flag, target_ops=target_ops,
        ):
            settled_ids.append(res_id)
    role_val = str(card.get("composable_role") or card.get("role") or ctx.get("role") or "coordinator").strip()
    level_val = str(card.get("level") or ctx.get("level") or "L2").strip()
    model_val = str(card.get("model") or card.get("effective_model_arg") or ctx.get("model") or "").strip()
    gear_val = _resolve_active_gear(cid, card, ctx, target_ops)
    resolved_wave_id = _resolve_retire_wave_id(wave_id, ctx, card, repo_root)
    evidence = _extract_verified_outcome_evidence(
        card, ctx, rollback_flag, conversation_id=cid, slot=str(slot or card.get("slot") or "")
    )
    usd_val = (
        float(actual_usd_arg) if actual_usd_arg is not None and cids_count == 1
        else prior_costs.get(cid, 0.0)
    )
    latency_s = _extract_latency_s(card, ctx)
    wall_s = float(latency_s) if latency_s is not None else 0.0
    owned_globs_val = card.get("owned_globs") or ctx.get("owned_globs")
    if sync_telemetry:
        repo_stack_val, complexity_bucket_val = _resolve_stack_and_complexity(
            card, ctx, owned_globs_val, gear_val, repo_root
        )
    else:
        repo_stack_val = str(card.get("repo_stack") or ctx.get("repo_stack") or "unknown")
        complexity_bucket_val = str(
            card.get("complexity_bucket") or ctx.get("complexity_bucket") or gear_val or "unknown"
        )
    toe_kwargs: dict[str, Any] = {
        "ops_dir": target_ops, "conversation_id": cid, "budget_reservation_id": res_id,
        "receipt_id": str(card.get("routing_receipt_id") or ""), "model": model_val,
        "level": level_val, "role": role_val, "active_gear": gear_val,
        "passed": evidence["verified_pass"], "actual_usd": usd_val, "wall_seconds": wall_s,
        "first_pass_ci": evidence["first_pass_ci"], "merged": evidence["merged"],
        "rolled_back": evidence["rolled_back"], "pr_number": evidence["pr_number"],
        "commit_sha": evidence["candidate_sha"], "candidate_sha": evidence["candidate_sha"],
        "verifier_verdict": evidence["verifier_verdict"],
        "independent_verifier_passed": evidence["independent_verifier_passed"],
        "outcome_verified": evidence["outcome_verified"], "retirement_only": evidence["retirement_only"],
        "wave_id": resolved_wave_id, "reward_scalar": evidence["reward_scalar"],
        "verified_non_pr_outcome": evidence["verified_non_pr_outcome"],
        "complexity_bucket": complexity_bucket_val, "repo_stack": repo_stack_val,
    }
    tier_written = False
    if sync_telemetry or _has_direct_attr(ob, "_emit_retire_tier_outcome"):
        toe = ob._emit_retire_tier_outcome(**toe_kwargs)
        tier_written = isinstance(toe, dict)
        if tier_written:
            result["tier_outcomes_emitted"] += 1
    else:
        _defer_post_retire_task(
            lambda _kw=toe_kwargs: ob._emit_retire_tier_outcome(**_kw),
            name=f"bus-retire-tier-outcome-{cid[:8]}",
        )
        result["tier_outcome_deferred"] = True
    _card_sq_ov = card.get("squad_overlay") if isinstance(card.get("squad_overlay"), dict) else {}
    _ctx_sq_ov = ctx.get("squad_overlay") if isinstance(ctx.get("squad_overlay"), dict) else {}
    _merged_sq_ov = {**_ctx_sq_ov, **_card_sq_ov}
    _card_pre_bind = card.get("pre_dispatch_binding") if isinstance(card.get("pre_dispatch_binding"), dict) else {}
    _ctx_pre_bind = ctx.get("pre_dispatch_binding") if isinstance(ctx.get("pre_dispatch_binding"), dict) else {}
    _merged_pre_bind = {**_ctx_pre_bind, **_card_pre_bind}
    _done_data = evidence.get("done_sentinel_data") if isinstance(evidence.get("done_sentinel_data"), dict) else None
    attribution = _resolve_role_outcome_attribution(
        card=card, pre_dispatch_binding=_merged_pre_bind, squad_overlay=_merged_sq_ov,
        ctx=ctx, done_data=_done_data, owned_globs=owned_globs_val,
        role_val=role_val, level_val=level_val,
        slot=str(slot or card.get("slot") or ""), resolved_wave_id=resolved_wave_id,
    )
    eff_task_family = attribution["semantic_task_family"]
    eff_overlay_ids = list(attribution["overlay_ids"])
    eff_squad_id = attribution["squad_id"]
    utilized_behavior_verified = not _has_utilization_veto(
        ctx, evidence, _done_data, card, _merged_pre_bind, _merged_sq_ov
    )
    attribution_rejected = False
    # SpecializationStore outcome persistence removed in v5.5.0 shelfware prune.
    five_state = _classify_five_state_outcome(evidence, rolled_back=rollback_flag)
    eff_hat_ids = [str(x).strip() for x in (card.get("hat_ids") or ctx.get("hat_ids") or ()) if str(x).strip()]
    eff_specialist_id = str(card.get("specialist_id") or ctx.get("specialist_id") or "").strip() or (
        f"{role_val}:{'+'.join(eff_overlay_ids)}" if eff_overlay_ids else role_val
    )
    def _exec_primary_outcome_recording() -> None:
        bai_mem_res = _record_active_bai_and_specialist_memory_on_retire(
            target_ops=target_ops, cid=cid, role_val=role_val, gear_val=gear_val,
            task_family=eff_task_family, overlay_ids=eff_overlay_ids, squad_id=eff_squad_id,
            hat_ids=eff_hat_ids, specialist_id=eff_specialist_id, evidence=evidence,
            five_state=five_state, persona_pair_id=attribution["persona_pair_id"],
            position_slot=attribution["position_slot"], is_placebo=bool(attribution.get("is_placebo", False)),
            utilized_behavior_verified=utilized_behavior_verified,
            attribution_rejected=attribution_rejected,
            observation_id=f"retire:{cid}:{resolved_wave_id}",
        )
        result.setdefault("bai_racer_updates", []).append(bai_mem_res)

    def _exec_secondary_outcome_hooks() -> None:
        hooks_res = _emit_retire_ss31_reopen_witness_hooks(
            target_ops=target_ops, repo_root=repo_root, cid=cid, five_state=five_state,
            task_family=eff_task_family, card=card, ctx=ctx, evidence=evidence,
        )
        result.setdefault("outcome_hooks", []).append(hooks_res)
        crit_env = _emit_critical_resynthesis_envelope_if_needed(
            target_ops=target_ops, cid=cid, level_val=level_val, card=card, ctx=ctx, done_data=_done_data,
        )
        if crit_env is not None:
            result.setdefault("critical_resynthesis_envelopes", []).append(crit_env)

    # Critical outcome attribution (role_outcomes.jsonl, .auto_evolve_state.json,
    # routing_ledger.jsonl, bandit_state.json) MUST run synchronously so short-lived
    # CLI retire exits never kill daemon threads before outcomes hit disk.
    _exec_primary_outcome_recording()
    if sync_telemetry or _has_direct_attr(ob, "_emit_retire_tier_outcome"):
        _exec_secondary_outcome_hooks()
    else:
        _defer_post_retire_task(_exec_secondary_outcome_hooks, name=f"bus-retire-outcome-hooks-{cid[:8]}")
        result["outcome_hooks_deferred"] = True
    shift_record: dict[str, Any] = {
        "conversation_id": cid, "budget_reservation_id": res_id, "level": level_val,
        "role": role_val, "model": model_val, "active_gear": gear_val,
        "passed": evidence["verified_pass"], "outcome_state_5": five_state,
        "task_family": eff_task_family, "overlay_ids": eff_overlay_ids,
        "squad_id": eff_squad_id, "hat_ids": eff_hat_ids, "specialist_id": eff_specialist_id,
        "tier_written": tier_written, "pr_number": evidence["pr_number"],
        "candidate_sha": evidence["candidate_sha"],
        "verified_non_pr_outcome": evidence["verified_non_pr_outcome"],
        "verifier_verdict": evidence["verifier_verdict"], "rolled_back": evidence["rolled_back"],
        "outcome_verified": evidence["outcome_verified"], "reward_scalar": evidence["reward_scalar"],
        "operational_credit": evidence["operational_credit"],
        "decision_effect_state": evidence["decision_effect_state"],
        "decision_effect_enforced": evidence["decision_effect_enforced"],
        "ci_passed": evidence["ci_passed"], "first_pass_ci": evidence["first_pass_ci"],
        "ci_evaluated": evidence.get("ci_evaluated", False), "merged": evidence["merged"],
        "independent_verifier_passed": evidence["independent_verifier_passed"],
        "verifier_evaluated": evidence.get("verifier_evaluated", False),
        "predicted_prob": evidence.get("predicted_prob"), "wave_id": resolved_wave_id,
        "actual_usd": usd_val, "latency_s": latency_s,
        "owned_globs": card.get("owned_globs") or ctx.get("owned_globs"),
        "complexity_bucket": complexity_bucket_val, "repo_stack": repo_stack_val,
        "risk_tier": card.get("risk_tier") or ctx.get("risk_tier"),
    }
    if target_ops.exists():
        _cage_passed = evidence["verified_pass"] if evidence["outcome_verified"] else passed_flag

        def _exec_cage_cal() -> None:
            try:
                if _emit_cage_cal_telemetry_on_retire(
                    target_ops=target_ops, cid=cid, card=card, ctx=ctx,
                    passed_flag=_cage_passed,
                ):
                    result["cage_cal_entries"] += 1
            except Exception as exc:
                _log_degraded_hook("cage_cal", exc, ops_dir=target_ops)

        if bool(ctx.get("sync_telemetry", False)):
            _exec_cage_cal()
        else:
            _defer_post_retire_task(_exec_cage_cal, name=f"bus-retire-cage-cal-{cid[:8]}")
    return card_dict, shift_record, tier_written


def _run_post_retire_tail_hooks(
    *, repo_root: pathlib.Path, target_ops: pathlib.Path, cids: list[str],
    cards_by_cid: dict[str, dict[str, Any]], shift_records: list[dict[str, Any]],
    ctx: dict[str, Any], dry_run: bool, result: dict[str, Any],
) -> None:
    sync_telemetry = bool(ctx.get("sync_telemetry", False))

    # Critical custody receipt transfer MUST remain synchronous.
    if target_ops.exists() and cids:
        try:
            custody_res = _transfer_integration_backlog_custody_on_retire(
                target_ops=target_ops, retired_cids=cids, cards_by_cid=cards_by_cid, ctx=ctx,
            )
            result["backlog_custody_transfer"] = custody_res
            result["backlog_transferred_count"] = int(custody_res.get("transferred_count") or 0)
        except Exception as exc:
            result["ok"] = False
            result["backlog_custody_transfer"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            _log_degraded_hook("integration_backlog_custody", exc, ops_dir=target_ops)

    # Critical causal blame + Brier/Thompson feedback MUST run synchronously so
    # retire receipts and defect signals are never dropped in a daemon thread.
    if target_ops.exists() and shift_records:
        try:
            blame_report = _attribute_and_record_causal_blame_on_retire(
                target_ops=target_ops, shift_records=shift_records,
            )
            result["causal_blame"] = blame_report
            result["causal_blame_records_emitted"] = blame_report["blame_records_emitted"]
            result["brier_outcomes_emitted"] = blame_report["brier_outcomes_emitted"]
        except Exception as exc:
            _log_degraded_hook("causal_blame", exc, ops_dir=target_ops)
        if any(r.get("outcome_verified") for r in shift_records):
            try:
                result["thompson_updates"] = _update_thompson_bandit_on_retire(
                    target_ops=target_ops, repo_root=repo_root, shift_records=shift_records,
                )
            except Exception as exc:
                _log_degraded_hook("thompson_bandit", exc, ops_dir=target_ops)

    def _run_deferred_telemetry() -> None:
        if target_ops.exists() and shift_records:
            if any(r.get("outcome_verified") for r in shift_records):
                try:
                    result["pareto_bandit_updates"] = _update_pareto_bandit_on_retire(
                        target_ops=target_ops, shift_records=shift_records,
                    )
                except Exception as exc:
                    _log_degraded_hook("pareto_bandit", exc, ops_dir=target_ops)
            try:
                auto_evolve_ran, speciation_ran = _run_amortized_speciation_and_evolve(
                    repo_root=repo_root, target_ops=target_ops, retired_count=len(shift_records), ctx=ctx,
                )
                result["auto_evolve_ran"] = auto_evolve_ran
                result["speciation_ran"] = speciation_ran
            except Exception as exc:
                _log_degraded_hook("speciation_and_evolve", exc, ops_dir=target_ops)
        if not dry_run and not bool(ctx.get("skip_worktree_cleanup", False)) and cids:
            try:
                cleanup_report = _cleanup_retired_worktree_pool(
                    repo_root=repo_root, retired_cids=cids, ops_dir=target_ops, dry_run=dry_run,
                )
                if cleanup_report is not None:
                    result["worktree_pool_cleanup"] = cleanup_report
            except Exception as exc:
                result["worktree_pool_cleanup"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                _log_degraded_hook("worktree_pool_cleanup", exc, ops_dir=target_ops)
        if not dry_run and cids:
            try:
                pruned_count = _prune_retired_card_hints(cids)
                if pruned_count is not None:
                    result["card_hints_pruned"] = pruned_count
            except Exception as exc:
                _log_degraded_hook("card_hints_prune", exc, ops_dir=target_ops)

    if sync_telemetry:
        _run_deferred_telemetry()
    else:
        _defer_post_retire_task(_run_deferred_telemetry, name="bus-retire-tail-telemetry")
