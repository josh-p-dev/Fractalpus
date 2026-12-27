"""Cellular CLI command: ``fractalpus metabolic``.

Provides ledger operations (summary, list, register, transition, ratio,
consolidate) and dynamic sibling delegation for the Rev 71 Operation
Ouroboros pipeline (scout, hunt, audit, queue, dossier).
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import math
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.metabolic.ledger import (
    ALLOWED_TRANSITIONS,
    DEFAULT_DB_FILENAME,
    InvalidTransitionError,
    LifecycleState,
    MetabolicLedger,
    MetabolicLedgerError,
    OpportunityEV,
    OpportunityNotFoundError,
    compute_metabolic_autopoiesis_ratio,
    run_post_wave_consolidation,
    scrub_opportunity_payload,
)
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    record_organ_activation,
)

_SIBLING_MODULES: dict[str, str] = {
    "scout": "bounty_scout",
    "hunt": "sandbox_solver",
    "audit": "poc_security_sniper",
    "queue": "triple_lock_gate",
    "dossier": "r7_submission_dossier",
}

_LEDGER_ACTIONS: tuple[str, ...] = (
    "summary",
    "list",
    "register",
    "transition",
    "ratio",
    "consolidate",
)


def _provenance_for_args(args: argparse.Namespace) -> str:
    return PROVENANCE_DRY_RUN if bool(getattr(args, "dry_run", False)) else PROVENANCE_LIVE


def _parse_portals_composed(raw_values: list[str] | str | None) -> tuple[str, ...]:
    """Parse repeatable and/or comma-separated portal IDs into a deduplicated tuple."""
    if not raw_values:
        return ()
    items = [raw_values] if isinstance(raw_values, str) else list(raw_values)
    result: list[str] = []
    seen: set[str] = set()
    for entry in items:
        for part in str(entry).split(","):
            portal_id = part.strip()
            if portal_id and portal_id not in seen:
                seen.add(portal_id)
                result.append(portal_id)
    return tuple(result)


def _emit_cli_telemetry(
    *,
    subcommand: str,
    action: str | None = None,
    ops_dir: str | Path | None = None,
    provenance: str = PROVENANCE_LIVE,
    effective: bool = True,
    detail: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"subcommand": subcommand}
    if action is not None:
        payload["action"] = action
    if detail:
        payload.update(detail)
    scrubbed_detail = scrub_opportunity_payload(payload)
    record_organ_activation(
        "metabolic_cli",
        phase="cli",
        invoked=True,
        effective=effective,
        ops_dir=ops_dir,
        provenance=provenance,
        detail=scrubbed_detail if isinstance(scrubbed_detail, dict) else {"value": scrubbed_detail},
    )


def _emit_output(payload: dict[str, Any], *, as_json: bool) -> None:
    scrubbed = scrub_opportunity_payload(payload)
    if as_json:
        print(json.dumps(scrubbed, indent=2, sort_keys=True, default=str))
        return
    if isinstance(scrubbed, dict):
        lines: list[str] = []
        status = scrubbed.get("status")
        subcmd = scrubbed.get("subcommand")
        if subcmd or status:
            header = f"metabolic {subcmd}" if subcmd else "metabolic"
            if status:
                header = f"{header}: {status}"
            lines.append(header)
        for key, value in scrubbed.items():
            if key in {"status", "subcommand"}:
                continue
            if isinstance(value, (dict, list)):
                lines.append(f"  {key}: {json.dumps(value, default=str)}")
            else:
                lines.append(f"  {key}: {value}")
        print("\n".join(lines))
        return
    print(redact_egress_text(str(scrubbed)))


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Output structured JSON.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and emit dry_run provenance without mutating persistent ledger state.",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite metabolic ledger DB path.")
    parser.add_argument("--ops-dir", default=None, help="Override .ops directory for telemetry.")


def _resolve_db_path(db_path: str | None, ops_dir: str | None) -> Path:
    if db_path is not None:
        return Path(db_path)
    base_dir = Path(ops_dir) if ops_dir is not None else Path(".ops")
    return base_dir / DEFAULT_DB_FILENAME


def _empty_ratio_snapshot(*, window_days: float) -> dict[str, Any]:
    return {
        "window_days": float(window_days),
        "verified_revenue_usd": 0.0,
        "realized_payout_usd": 0.0,
        "total_compute_usd": 0.0,
        "autopoiesis_ratio": 0.0,
        "infinite_roi": False,
        "self_sustaining": False,
        "tools_forged_count": 0,
        "portals_composed_ids": [],
        "epistemic_yield_score": 0.0,
    }


def _empty_summary_snapshot(*, window_days: float) -> dict[str, Any]:
    return {
        "total_opportunities": 0,
        "state_counts": {},
        "channel_counts": {},
        "autopoiesis": _empty_ratio_snapshot(window_days=window_days),
    }


def _list_queued_opportunities(
    *,
    db_path: str | None,
    ops_dir: str | None,
    dry_run: bool,
    provenance: str,
) -> list[dict[str, Any]]:
    resolved_db = _resolve_db_path(db_path, ops_dir)
    if dry_run and not resolved_db.exists():
        return []
    read_provenance = PROVENANCE_LIVE if dry_run else provenance
    ledger = MetabolicLedger(db_path=resolved_db, ops_dir=ops_dir, provenance=read_provenance)
    try:
        return ledger.list_opportunities(state=LifecycleState.QUEUED_FOR_FOUNDER.value)
    finally:
        ledger.close()


def _invoke_ouro02_entrypoint(
    mod: Any,
    subcommand: str,
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    """Bind ``OURO-02`` real module entrypoints when generic ``run``/``main`` is absent."""
    dry_run = bool(getattr(args, "dry_run", False))
    provenance = _provenance_for_args(args)
    db_path = getattr(args, "db_path", None)
    ops_dir = getattr(args, "ops_dir", None)
    sibling = _SIBLING_MODULES[subcommand]

    if subcommand == "scout":
        rank_fn = getattr(mod, "rank_opportunities_ev_voi", None)
        if callable(rank_fn):
            report = rank_fn([])
            admitted = getattr(report, "admitted", ())
            filtered = getattr(report, "filtered", ())
            return {
                "status": "delegated",
                "subcommand": subcommand,
                "sibling": sibling,
                "entrypoint": "rank_opportunities_ev_voi",
                "dry_run": dry_run,
                "provenance": provenance,
                "admitted_count": len(admitted),
                "filtered_count": len(filtered),
            }
    elif subcommand == "hunt":
        scrub_fn = getattr(mod, "build_scrubbed_env", None)
        if callable(scrub_fn):
            _, stripped = scrub_fn({})
            return {
                "status": "delegated",
                "subcommand": subcommand,
                "sibling": sibling,
                "entrypoint": "build_scrubbed_env",
                "dry_run": dry_run,
                "provenance": provenance,
                "stripped_env_count": len(stripped),
            }
    elif subcommand == "audit":
        sweep_fn = getattr(mod, "run_invariant_sweep", None)
        if callable(sweep_fn):
            return {
                "status": "delegated",
                "subcommand": subcommand,
                "sibling": sibling,
                "entrypoint": "run_invariant_sweep",
                "dry_run": dry_run,
                "provenance": provenance,
                "findings_count": 0,
            }
    elif subcommand == "queue":
        gate_fn = getattr(mod, "evaluate_triple_lock", None)
        if callable(gate_fn):
            queued = _list_queued_opportunities(
                db_path=db_path,
                ops_dir=ops_dir,
                dry_run=dry_run,
                provenance=provenance,
            )
            return {
                "status": "delegated",
                "subcommand": subcommand,
                "sibling": sibling,
                "entrypoint": "evaluate_triple_lock",
                "dry_run": dry_run,
                "provenance": provenance,
                "queued_opportunities": queued,
                "queued_count": len(queued),
            }
    elif subcommand == "dossier":
        render_fn = getattr(mod, "render_r7_submission_queue_html", None)
        if callable(render_fn):
            html = render_fn([])
            return {
                "status": "delegated",
                "subcommand": subcommand,
                "sibling": sibling,
                "entrypoint": "render_r7_submission_queue_html",
                "dry_run": dry_run,
                "provenance": provenance,
                "html_bytes": len(html),
            }
    return None


def _invoke_sibling_entrypoint(
    mod: Any,
    subcommand: str,
    args: argparse.Namespace,
) -> Any:
    candidates = ("run", f"run_{subcommand}", "main", f"cmd_{subcommand}")
    entry = None
    for name in candidates:
        candidate = getattr(mod, name, None)
        if callable(candidate):
            entry = candidate
            break
    dry_run = bool(getattr(args, "dry_run", False))
    provenance = _provenance_for_args(args)
    if entry is None:
        ouro_result = _invoke_ouro02_entrypoint(mod, subcommand, args)
        if ouro_result is not None:
            return ouro_result
        return {
            "status": "sibling_no_entrypoint",
            "subcommand": subcommand,
            "sibling": _SIBLING_MODULES[subcommand],
            "dry_run": dry_run,
            "provenance": provenance,
        }

    db_path = getattr(args, "db_path", None)
    ops_dir = getattr(args, "ops_dir", None)
    as_json = bool(getattr(args, "json", False))

    sig = inspect.signature(entry)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    ledger_instance: MetabolicLedger | None = None
    needs_ledger = "ledger" in params
    if needs_ledger:
        resolved_db = _resolve_db_path(db_path, ops_dir)
        if not (dry_run and not resolved_db.exists()):
            ledger_instance = MetabolicLedger(
                db_path=resolved_db,
                ops_dir=ops_dir,
                provenance=provenance,
            )

    available: dict[str, Any] = {
        "args": args,
        "db_path": db_path,
        "ops_dir": ops_dir,
        "dry_run": dry_run,
        "as_json": as_json,
        "provenance": provenance,
        "ledger": ledger_instance,
    }

    pos_args: list[Any] = []
    kw_args: dict[str, Any] = {}
    non_var_params = [
        p
        for p in params.values()
        if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]

    for name, param in params.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.kind == inspect.Parameter.POSITIONAL_ONLY:
            if name in available:
                pos_args.append(available[name])
            elif len(non_var_params) == 1 and param.default is inspect.Parameter.empty:
                pos_args.append(args)
        elif param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
            if name in available:
                kw_args[name] = available[name]
            elif len(non_var_params) == 1 and not has_var_kw and param.default is inspect.Parameter.empty:
                pos_args.append(args)
        elif param.kind == inspect.Parameter.KEYWORD_ONLY:
            if name in available:
                kw_args[name] = available[name]

    if has_var_kw:
        for key in ("db_path", "ops_dir", "dry_run", "as_json", "provenance"):
            if key not in kw_args:
                kw_args[key] = available[key]

    received_dry_run = (
        "dry_run" in kw_args
        or "args" in kw_args
        or (len(pos_args) > 0 and pos_args[0] is args)
    )
    try:
        if dry_run and not received_dry_run:
            return {
                "status": "dry_run_not_supported",
                "subcommand": subcommand,
                "sibling": _SIBLING_MODULES[subcommand],
                "dry_run": True,
                "provenance": provenance,
                "reason": "Sibling entrypoint does not accept dry_run or args.",
            }
        return entry(*pos_args, **kw_args)
    finally:
        if ledger_instance is not None:
            ledger_instance.close()


def _handle_sibling_subcommand(subcommand: str, args: argparse.Namespace) -> int:
    sibling = _SIBLING_MODULES[subcommand]
    module_name = f"fractalpus.metabolic.{sibling}"
    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    db_path = getattr(args, "db_path", None)
    ops_dir = getattr(args, "ops_dir", None)
    provenance = _provenance_for_args(args)

    try:
        mod = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name not in (module_name,):
            raise
        receipt: dict[str, Any] = {
            "status": "sibling_not_installed",
            "subcommand": subcommand,
            "sibling": sibling,
            "module": module_name,
            "dry_run": dry_run,
            "provenance": provenance,
        }
        if subcommand == "queue":
            receipt["queued_opportunities"] = _list_queued_opportunities(
                db_path=db_path,
                ops_dir=ops_dir,
                dry_run=dry_run,
                provenance=provenance,
            )
        _emit_cli_telemetry(
            subcommand=subcommand,
            ops_dir=ops_dir,
            provenance=provenance,
            effective=False,
            detail={"status": "sibling_not_installed", "sibling": sibling},
        )
        _emit_output(receipt, as_json=as_json)
        return 0

    try:
        result = _invoke_sibling_entrypoint(mod, subcommand, args)
    except Exception as exc:
        _emit_cli_telemetry(
            subcommand=subcommand,
            ops_dir=ops_dir,
            provenance=provenance,
            effective=False,
            detail={
                "status": "delegate_error",
                "sibling": sibling,
                "error": redact_egress_text(str(exc)),
            },
        )
        raise

    if isinstance(result, int):
        exit_code = int(result)
        _emit_cli_telemetry(
            subcommand=subcommand,
            ops_dir=ops_dir,
            provenance=provenance,
            effective=(exit_code == 0),
            detail={"status": "delegated", "sibling": sibling, "exit_code": exit_code},
        )
        return exit_code
    if isinstance(result, dict):
        result_status = str(result.get("status", "delegated"))
        exit_code = int(result.get("exit_code", 0))
        is_effective = (
            exit_code == 0
            and result_status not in {"sibling_no_entrypoint", "dry_run_not_supported", "error"}
        )
        _emit_cli_telemetry(
            subcommand=subcommand,
            ops_dir=ops_dir,
            provenance=provenance,
            effective=is_effective,
            detail={"status": result_status, "sibling": sibling, "exit_code": exit_code},
        )
        if subcommand == "queue" and "queued_opportunities" not in result:
            result = dict(result)
            result["queued_opportunities"] = _list_queued_opportunities(
                db_path=db_path,
                ops_dir=ops_dir,
                dry_run=dry_run,
                provenance=provenance,
            )
        _emit_output(result, as_json=as_json)
        return exit_code
    _emit_cli_telemetry(
        subcommand=subcommand,
        ops_dir=ops_dir,
        provenance=provenance,
        effective=True,
        detail={"status": "delegated", "sibling": sibling},
    )
    _emit_output(
        {
            "status": "delegated",
            "subcommand": subcommand,
            "sibling": sibling,
            "result": result,
            "dry_run": dry_run,
            "provenance": provenance,
        },
        as_json=as_json,
    )
    return 0


def _handle_ledger_register(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    missing = [
        flag
        for flag, val in (
            ("--opportunity-id", args.opportunity_id),
            ("--channel", args.channel),
            ("--payout-usd", args.payout_usd),
            ("--p-win-jev", args.p_win_jev),
            ("--competition-penalty", args.competition_penalty),
            ("--est-compute-usd", args.est_compute_usd),
        )
        if val is None
    ]
    if missing:
        raise ValueError(f"Missing required flags for register: {', '.join(missing)}")

    portals = _parse_portals_composed(args.portals_composed)
    opp = OpportunityEV(
        opportunity_id=str(args.opportunity_id),
        channel=str(args.channel),
        payout_usd=float(args.payout_usd),
        p_win_jev=float(args.p_win_jev),
        competition_penalty=float(args.competition_penalty),
        est_compute_usd=float(args.est_compute_usd),
        title=str(args.title or ""),
        source_url=str(args.source_url or ""),
        tools_forged_count=int(args.tools_forged_count or 0),
        portals_composed_ids=portals,
        epistemic_yield_score=float(args.epistemic_yield_score or 0.0),
    )

    if args.dry_run:
        return {
            "status": "dry_run",
            "subcommand": "ledger",
            "action": "register",
            "dry_run": True,
            "provenance": provenance,
            "opportunity": opp.to_dict(),
        }

    ledger = MetabolicLedger(db_path=args.db_path, ops_dir=args.ops_dir, provenance=provenance)
    try:
        record = ledger.register_opportunity(
            opp,
            actor=str(args.actor or "metabolic_cli"),
            reason=str(args.reason or "discovered"),
        )
    finally:
        ledger.close()
    return {
        "status": "registered",
        "subcommand": "ledger",
        "action": "register",
        "dry_run": False,
        "provenance": provenance,
        "opportunity": record,
    }


def _handle_ledger_transition(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    missing = [
        flag
        for flag, val in (
            ("--opportunity-id", args.opportunity_id),
            ("--to-state", args.to_state),
        )
        if val is None
    ]
    if missing:
        raise ValueError(f"Missing required flags for transition: {', '.join(missing)}")

    target_state = str(args.to_state).strip().upper()
    if target_state not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Unknown target state: {target_state!r}")

    portals = _parse_portals_composed(args.portals_composed)
    tools_delta = int(args.tools_forged_count or 0)
    epistemic_delta = float(args.epistemic_yield_score or 0.0)
    if tools_delta < 0:
        raise ValueError("tools_forged_count must be non-negative")
    if not math.isfinite(epistemic_delta) or epistemic_delta < 0.0:
        raise ValueError("epistemic_yield_score must be a finite non-negative number")

    actual_payout = args.actual_payout_usd
    if actual_payout is not None:
        if isinstance(actual_payout, bool):
            raise ValueError("actual_payout_usd must be a finite non-negative number, not bool")
        actual_payout_val = float(actual_payout)
        if not math.isfinite(actual_payout_val) or actual_payout_val < 0.0:
            raise ValueError("actual_payout_usd must be a finite non-negative number")
    elif target_state == LifecycleState.PAID_OUT.value:
        raise ValueError("PAID_OUT transition requires an explicit non-negative finite actual_payout_usd")

    if args.dry_run:
        opp_id = str(args.opportunity_id)
        resolved_db = _resolve_db_path(args.db_path, args.ops_dir)
        if not resolved_db.exists():
            raise OpportunityNotFoundError(f"Opportunity not found: {opp_id}")
        ledger = MetabolicLedger(db_path=resolved_db, ops_dir=args.ops_dir, provenance=provenance)
        try:
            existing = ledger.get_opportunity(opp_id)
        finally:
            ledger.close()
        if existing is None:
            raise OpportunityNotFoundError(f"Opportunity not found: {opp_id}")
        current_state = str(existing["state"])
        allowed = ALLOWED_TRANSITIONS.get(current_state, frozenset())
        if target_state not in allowed:
            raise InvalidTransitionError(
                f"Invalid transition {current_state} -> {target_state} for {opp_id}"
            )
        return {
            "status": "dry_run",
            "subcommand": "ledger",
            "action": "transition",
            "dry_run": True,
            "provenance": provenance,
            "opportunity_id": opp_id,
            "from_state": current_state,
            "to_state": target_state,
            "reason": str(args.reason or ""),
            "actor": str(args.actor or "metabolic_cli"),
            "actual_payout_usd": actual_payout,
            "tools_forged_delta": tools_delta,
            "portals_composed_ids": list(portals),
            "epistemic_yield_delta": epistemic_delta,
        }

    ledger = MetabolicLedger(db_path=args.db_path, ops_dir=args.ops_dir, provenance=provenance)
    try:
        record = ledger.transition(
            str(args.opportunity_id),
            target_state,
            reason=str(args.reason or ""),
            actor=str(args.actor or "metabolic_cli"),
            actual_payout_usd=args.actual_payout_usd,
            tools_forged_delta=tools_delta,
            portals_composed_ids=portals,
            epistemic_yield_delta=epistemic_delta,
        )
    finally:
        ledger.close()
    return {
        "status": "transitioned",
        "subcommand": "ledger",
        "action": "transition",
        "dry_run": False,
        "provenance": provenance,
        "opportunity": record,
    }


def _handle_ledger_list(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    resolved_db = _resolve_db_path(args.db_path, args.ops_dir)
    if args.dry_run and not resolved_db.exists():
        return {
            "status": "ok",
            "subcommand": "ledger",
            "action": "list",
            "dry_run": True,
            "provenance": provenance,
            "count": 0,
            "opportunities": [],
        }
    read_provenance = PROVENANCE_LIVE if args.dry_run else provenance
    ledger = MetabolicLedger(db_path=resolved_db, ops_dir=args.ops_dir, provenance=read_provenance)
    try:
        items = ledger.list_opportunities(
            state=args.state,
            channel=args.channel,
            order_by_ev=True,
        )
    finally:
        ledger.close()

    if args.min_net_ev_usd is not None:
        threshold = float(args.min_net_ev_usd)
        items = [item for item in items if float(item.get("net_ev_usd", 0.0)) >= threshold]

    return {
        "status": "ok",
        "subcommand": "ledger",
        "action": "list",
        "dry_run": bool(args.dry_run),
        "provenance": provenance,
        "count": len(items),
        "opportunities": items,
    }


def _handle_ledger_summary(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    resolved_db = _resolve_db_path(args.db_path, args.ops_dir)
    if args.dry_run and not resolved_db.exists():
        return {
            "status": "ok",
            "subcommand": "ledger",
            "action": "summary",
            "dry_run": True,
            "provenance": provenance,
            "summary": _empty_summary_snapshot(window_days=float(args.window_days)),
        }
    read_provenance = PROVENANCE_LIVE if args.dry_run else provenance
    ledger = MetabolicLedger(db_path=resolved_db, ops_dir=args.ops_dir, provenance=read_provenance)
    try:
        summary = ledger.summary(window_days=float(args.window_days))
    finally:
        ledger.close()
    return {
        "status": "ok",
        "subcommand": "ledger",
        "action": "summary",
        "dry_run": bool(args.dry_run),
        "provenance": provenance,
        "summary": summary,
    }


def _handle_ledger_ratio(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    resolved_db = _resolve_db_path(args.db_path, args.ops_dir)
    if args.dry_run and not resolved_db.exists():
        return {
            "status": "ok",
            "subcommand": "ledger",
            "action": "ratio",
            "dry_run": True,
            "provenance": provenance,
            "ratio": _empty_ratio_snapshot(window_days=float(args.window_days)),
        }
    read_provenance = PROVENANCE_LIVE if args.dry_run else provenance
    ledger = MetabolicLedger(db_path=resolved_db, ops_dir=args.ops_dir, provenance=read_provenance)
    try:
        ratio = compute_metabolic_autopoiesis_ratio(
            ledger,
            window_days=float(args.window_days),
        )
    finally:
        ledger.close()
    return {
        "status": "ok",
        "subcommand": "ledger",
        "action": "ratio",
        "dry_run": bool(args.dry_run),
        "provenance": provenance,
        "ratio": ratio,
    }


def _handle_ledger_consolidate(args: argparse.Namespace, *, provenance: str) -> dict[str, Any]:
    if args.dry_run:
        return {
            "status": "dry_run",
            "subcommand": "ledger",
            "action": "consolidate",
            "dry_run": True,
            "provenance": provenance,
            "window_days": float(args.window_days),
        }
    result = run_post_wave_consolidation(
        window_days=float(args.window_days),
        db_path=args.db_path,
        ops_dir=args.ops_dir,
        provenance=provenance,
    )
    return {
        "status": "consolidated",
        "subcommand": "ledger",
        "action": "consolidate",
        "dry_run": False,
        "provenance": provenance,
        "consolidation": result,
    }


def _handle_ledger(args: argparse.Namespace) -> int:
    action = str(getattr(args, "action", "summary") or "summary")
    as_json = bool(getattr(args, "json", False))
    ops_dir = getattr(args, "ops_dir", None)
    provenance = _provenance_for_args(args)

    handlers = {
        "summary": _handle_ledger_summary,
        "list": _handle_ledger_list,
        "register": _handle_ledger_register,
        "transition": _handle_ledger_transition,
        "ratio": _handle_ledger_ratio,
        "consolidate": _handle_ledger_consolidate,
    }
    handler = handlers.get(action)
    if handler is None:
        _emit_output(
            {
                "status": "error",
                "subcommand": "ledger",
                "action": action,
                "error": f"Unsupported ledger action: {action!r}",
            },
            as_json=as_json,
        )
        return 2

    try:
        payload = handler(args, provenance=provenance)
    except (MetabolicLedgerError, ValueError) as exc:
        err_msg = redact_egress_text(str(exc))
        _emit_cli_telemetry(
            subcommand="ledger",
            action=action,
            ops_dir=ops_dir,
            provenance=provenance,
            effective=False,
            detail={"status": "error", "error": err_msg},
        )
        _emit_output(
            {
                "status": "error",
                "subcommand": "ledger",
                "action": action,
                "error": err_msg,
                "error_type": type(exc).__name__,
                "provenance": provenance,
            },
            as_json=as_json,
        )
        return 1

    _emit_cli_telemetry(
        subcommand="ledger",
        action=action,
        ops_dir=ops_dir,
        provenance=provenance,
        effective=True,
        detail={"status": payload.get("status", "ok")},
    )
    _emit_output(payload, as_json=as_json)
    return 0


def cmd_metabolic(args: argparse.Namespace) -> int:
    subcommand = getattr(args, "metabolic_subcommand", None)
    if subcommand is None:
        print(
            "usage: fractalpus metabolic {scout,hunt,audit,queue,dossier,ledger} ...",
            file=sys.stderr,
        )
        return 2
    if subcommand == "ledger":
        return _handle_ledger(args)
    if subcommand in _SIBLING_MODULES:
        return _handle_sibling_subcommand(subcommand, args)
    print(f"Unknown metabolic subcommand: {subcommand!r}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_meta = subparsers.add_parser(
        "metabolic",
        help="Metabolic autopoiesis ledger, VOI ranking, and bounty/audit pipeline.",
    )
    meta_sub = p_meta.add_subparsers(dest="metabolic_subcommand")

    for subcmd, desc in (
        ("scout", "Discover opportunities (delegates to fractalpus.metabolic.bounty_scout)."),
        ("hunt", "Solve admitted opportunities (delegates to fractalpus.metabolic.sandbox_solver)."),
        ("audit", "Run security PoC audit (delegates to fractalpus.metabolic.poc_security_sniper)."),
        ("queue", "Inspect founder queue (delegates to fractalpus.metabolic.triple_lock_gate)."),
        ("dossier", "Build submission dossier (delegates to fractalpus.metabolic.r7_submission_dossier)."),
    ):
        p_sub = meta_sub.add_parser(subcmd, help=desc)
        _add_common_flags(p_sub)
        p_sub.set_defaults(func=cmd_metabolic)

    p_ledger = meta_sub.add_parser(
        "ledger",
        help="Manage the metabolic SQLite/JSONL ledger and autopoiesis metrics.",
    )
    _add_common_flags(p_ledger)
    p_ledger.add_argument(
        "--action",
        choices=_LEDGER_ACTIONS,
        default="summary",
        help="Ledger action to execute.",
    )
    p_ledger.add_argument("--opportunity-id", default=None, help="Opportunity identifier.")
    p_ledger.add_argument("--channel", default=None, help="Channel (oss_bounty|security_contest|micro_saas).")
    p_ledger.add_argument("--payout-usd", type=float, default=None, help="Estimated payout in USD.")
    p_ledger.add_argument("--p-win-jev", type=float, default=None, help="Win probability in [0, 1].")
    p_ledger.add_argument(
        "--competition-penalty",
        type=float,
        default=None,
        help="Competition penalty in [0, 1].",
    )
    p_ledger.add_argument("--est-compute-usd", type=float, default=None, help="Estimated compute cost in USD.")
    p_ledger.add_argument("--title", default="", help="Opportunity title.")
    p_ledger.add_argument("--source-url", default="", help="Opportunity source URL.")
    p_ledger.add_argument("--to-state", default=None, help="Target lifecycle state for transition.")
    p_ledger.add_argument("--reason", default="", help="Reason for registration or transition.")
    p_ledger.add_argument("--actor", default="metabolic_cli", help="Actor identifier.")
    p_ledger.add_argument(
        "--actual-payout-usd",
        type=float,
        default=None,
        help="Realized payout USD recorded on PAID_OUT transition.",
    )
    p_ledger.add_argument("--state", default=None, help="Filter list by lifecycle state.")
    p_ledger.add_argument("--min-net-ev-usd", type=float, default=None, help="Minimum net EV USD filter.")
    p_ledger.add_argument("--window-days", type=float, default=30.0, help="Lookback window in days.")
    p_ledger.add_argument(
        "--tools-forged-count",
        type=int,
        default=0,
        help="Asymmetric Convexity: count of reusable tools forged.",
    )
    p_ledger.add_argument(
        "--portals-composed",
        action="append",
        default=None,
        help="Asymmetric Convexity: portal IDs composed (comma-separated or repeatable).",
    )
    p_ledger.add_argument(
        "--epistemic-yield-score",
        type=float,
        default=0.0,
        help="Asymmetric Convexity: epistemic yield score.",
    )
    p_ledger.set_defaults(func=cmd_metabolic)

    p_meta.set_defaults(func=cmd_metabolic)
    return p_meta


COMMAND_SPEC = CommandSpec(
    name="metabolic",
    help="Metabolic autopoiesis ledger, VOI ranking, and bounty/audit pipeline.",
    register_parser=register_parser,
    handler=cmd_metabolic,
    group="metabolic",
)
