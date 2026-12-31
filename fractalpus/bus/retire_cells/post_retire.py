"""Post-retire hook orchestrator cell."""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from typing import Any

from fractalpus.bus.retire_cells.common import (
    _finalize_budget_reservation_on_retire,
    _log_degraded_hook,
)
from fractalpus.bus.retire_cells.post_retire_stages import (
    _load_prior_costs,
    _run_amortized_rsi_closeout,
    _run_post_retire_tail_hooks,
    _settle_and_record_single_cid,
)


def run_post_retire_hooks(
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
    """Shared Trigger B post-retire hook called across ALL cmd_retire execution paths.

    Fail-open: never breaks retirement if .ops/ is absent or a hook fails.
    Owns BudgetLedger settlement (Fix D3), TierOutcomeLedgerEntryV1 emission,
    and RoleOutcomeEventV1 recording across single, --manifest, and --all-completed modes.
    """
    if resolve_org_bus_fn is None:
        from fractalpus.bus import resolve_org_bus as _default

        resolve_org_bus_fn = _default
    ob = resolve_org_bus_fn()
    if dry_run:
        return {"ok": True, "skipped": "dry_run"}
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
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
    if target_ops.exists():
        try:
            budget_ledger = ob.get_budget_ledger(target_ops)
        except Exception as exc:
            budget_ledger = None
            _log_degraded_hook("budget_ledger_init", exc, ops_dir=target_ops)
    settled_ids: list[str] = []
    seen_res_ids: set[str] = set()
    shift_records: list[dict[str, Any]] = []
    cards_by_cid: dict[str, dict[str, Any]] = {}
    prior_costs = _load_prior_costs(target_ops) if (cids and (actual_usd_arg is None or len(cids) > 1)) else {}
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
                prior_costs=prior_costs,
                wave_id=wave_id,
                slot=slot,
                ctx=ctx,
                result=result,
            )
            cards_by_cid[cid] = card_dict
            shift_records.append(shift_record)
        if budget_ledger is not None:
            if explicit_res_id and explicit_res_id not in seen_res_ids and not cids:
                if _finalize_budget_reservation_on_retire(
                    ob,
                    budget_ledger,
                    explicit_res_id,
                    passed_flag=passed_flag,
                    actual_usd=actual_usd_arg,
                    rollback_flag=rollback_flag,
                    target_ops=target_ops,
                ):
                    settled_ids.append(explicit_res_id)
            try:
                budget_ledger.reap_expired()
            except Exception as exc:
                _log_degraded_hook("budget_reap_expired", exc, ops_dir=target_ops)
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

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

    result["budget_settled"] = settled_ids
    return result
