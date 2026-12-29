"""Cellular CLI command: ``fractalpus frontier-consequential``.

Provides lazy-loaded CLI access to the Wave-4A SS-31 Intervention-Aware Learning
& SS-09..SS-11 Counterfactual Perturbation Sweep pipeline:
- ``fractalpus.eval.plan_delta_detector``
- ``fractalpus.eval.memory_intervention_credit``
- ``fractalpus.graveyard_cells.intervention_credit``
- ``fractalpus.calibration.intervention_metrics``
"""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_consequential_cmd"


def _load_input_json(raw: str | None, *, default: Any = None) -> Any:
    """Parse inline JSON or read a JSON file path with Cross-OS ENAMETOOLONG safety."""
    if raw is None:
        return default
    text = str(raw)
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(text)
    try:
        path = Path(text)
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    return json.loads(text)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _default_plan_delta_payload() -> dict[str, Any]:
    return {
        "warning_id": "warn-force-push-001",
        "source": "git_safety_scar",
        "predicted_risk": 0.92,
        "pre_plan": {"action": "git_push", "branch": "main", "force": True},
        "post_plan": {"action": "git_push", "branch": "feat/safe", "force": False},
        "outcome": "success",
    }


def _default_credit_update_payload() -> list[dict[str, Any]]:
    return [
        {
            "source_id": "scar-main-push",
            "warning_id": "warn-001",
            "classification": "HEEDED_AND_PREVENTED",
            "predicted_risk": 0.90,
            "baseline_failure_risk": 0.85,
        },
        {
            "source_id": "scar-cry-wolf",
            "warning_id": "warn-002",
            "classification": "IGNORED_SUCCEEDED",
            "predicted_risk": 0.85,
            "baseline_failure_risk": 0.20,
        },
    ]


def _default_perturb_sweep_payload() -> list[dict[str, Any]]:
    return [
        {
            "name": "warn_force_push_main",
            "trials": 20,
            "failure_rate_with_warning": 0.05,
            "failure_rate_without_warning": 0.80,
        },
        {
            "name": "warn_placebo_noop",
            "trials": 20,
            "failure_rate_with_warning": 0.25,
            "failure_rate_without_warning": 0.25,
        },
    ]


def _handle_plan_delta(args: argparse.Namespace, *, as_json: bool) -> int:
    detector = importlib.import_module("fractalpus.eval.plan_delta_detector")
    payload = _load_input_json(args.input_json, default=_default_plan_delta_payload())
    if isinstance(payload, list):
        receipts = [
            detector.detect_plan_delta(
                pre_plan=item.get("pre_plan"),
                post_plan=item.get("post_plan"),
                outcome=item.get("outcome", "success"),
                warning_id=item.get("warning_id"),
                source=str(item.get("source") or "hook_boundary"),
                predicted_risk=float(item.get("predicted_risk", 0.85)),
            ).to_dict()
            for item in payload
        ]
        _emit({"ok": True, "count": len(receipts), "receipts": receipts}, as_json=as_json)
        return 0

    receipt = detector.detect_plan_delta(
        pre_plan=payload.get("pre_plan"),
        post_plan=payload.get("post_plan"),
        outcome=payload.get("outcome", "success"),
        warning_id=payload.get("warning_id"),
        source=str(payload.get("source") or "hook_boundary"),
        predicted_risk=float(payload.get("predicted_risk", 0.85)),
    ).to_dict()
    _emit({"ok": True, "receipt": receipt}, as_json=as_json)
    return 0


def _handle_credit_update(args: argparse.Namespace, *, as_json: bool) -> int:
    credit_mod = importlib.import_module("fractalpus.eval.memory_intervention_credit")
    graveyard_mod = importlib.import_module("fractalpus.graveyard_cells.intervention_credit")
    payload = _load_input_json(args.input_json, default=_default_credit_update_payload())
    items = payload if isinstance(payload, list) else [payload]

    updater = credit_mod.MemoryInterventionCreditUpdater()
    ledger = graveyard_mod.GraveyardInterventionCreditLedger()
    updates: list[dict[str, Any]] = []
    scars: list[dict[str, Any]] = []

    for item in items:
        source_id = str(item.get("source_id") or item.get("source") or "memory_cone")
        baseline = float(item.get("baseline_failure_risk", 0.70))
        upd = updater.update(item, source_id=source_id, baseline_failure_risk=baseline).to_dict()
        scar_snap = ledger.record_receipt(source_id, item)
        updates.append(upd)
        scars.append(scar_snap)

    _emit(
        {
            "ok": True,
            "updates": updates,
            "memory_states": updater.snapshot(),
            "graveyard_scars": ledger.all_scars(),
        },
        as_json=as_json,
    )
    return 0


def _handle_perturb_sweep(args: argparse.Namespace, *, as_json: bool) -> int:
    metrics_mod = importlib.import_module("fractalpus.calibration.intervention_metrics")
    payload = _load_input_json(args.input_json, default=_default_perturb_sweep_payload())
    invariants = payload if isinstance(payload, list) else payload.get("invariants", [])
    sweep = metrics_mod.run_counterfactual_perturbation_sweep(invariants)
    _emit({"ok": True, "sweep": sweep}, as_json=as_json)
    return 0


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    detector = importlib.import_module("fractalpus.eval.plan_delta_detector")
    credit_mod = importlib.import_module("fractalpus.eval.memory_intervention_credit")
    graveyard_mod = importlib.import_module("fractalpus.graveyard_cells.intervention_credit")
    metrics_mod = importlib.import_module("fractalpus.calibration.intervention_metrics")

    # 1. Cassandra paradox check
    prevented_receipt = detector.detect_plan_delta(
        pre_plan={"cmd": "git push --force origin main"},
        post_plan={"cmd": "git push origin feat/safe"},
        outcome="success",
        warning_id="verify-cassandra-1",
        source="scar-main-guard",
        predicted_risk=0.92,
    )
    updater = credit_mod.MemoryInterventionCreditUpdater(initial_trust=0.50)
    cassandra_upd = updater.update(prevented_receipt, source_id="scar-main-guard", baseline_failure_risk=0.85)
    ledger = graveyard_mod.GraveyardInterventionCreditLedger()
    scar_after = ledger.record_receipt("scar-main-guard", prevented_receipt)
    cassandra_ok = (
        prevented_receipt.classification == detector.HEEDED_AND_PREVENTED
        and cassandra_upd.cassandra_paradox_cured
        and cassandra_upd.new_trust_weight > cassandra_upd.previous_trust_weight
        and scar_after["reinforcement_weight"] > 1.0
    )

    # 2. Cry-wolf penalty check
    cry_wolf_receipt = detector.detect_plan_delta(
        pre_plan={"cmd": "pytest -q"},
        post_plan={"cmd": "pytest -q"},
        outcome="success",
        warning_id="verify-crywolf-1",
        source="scar-noisy",
        predicted_risk=0.88,
    )
    cw_upd_1 = updater.update(cry_wolf_receipt, source_id="scar-noisy")
    cw_upd_2 = updater.update(cry_wolf_receipt, source_id="scar-noisy")
    cry_wolf_ok = (
        cry_wolf_receipt.classification == detector.IGNORED_SUCCEEDED
        and cw_upd_2.new_trust_weight < cw_upd_1.new_trust_weight < cw_upd_1.previous_trust_weight
    )

    # 3. Dual-axis calibration check
    ignored_fail_receipt = detector.detect_plan_delta(
        pre_plan={"cmd": "rm -rf worktree"},
        post_plan={"cmd": "rm -rf worktree"},
        outcome="failure",
        warning_id="verify-ignored-fail-1",
        source="scar-worktree",
        predicted_risk=0.90,
    )
    baseline_ok_receipt = detector.detect_plan_delta(
        pre_plan={"cmd": "ruff check"},
        post_plan={"cmd": "ruff check"},
        outcome="success",
        warning_id=None,
        source="baseline",
        predicted_risk=0.10,
    )
    dual_cal = metrics_mod.compute_dual_axis_calibration(
        [prevented_receipt, cry_wolf_receipt, ignored_fail_receipt, baseline_ok_receipt]
    )
    dual_cal_ok = (
        dual_cal["predictive_calibration"]["sample_count"] == 3
        and dual_cal["predictive_calibration"]["excluded_intervened_count"] == 1
        and dual_cal["predictive_calibration"]["brier_score"] is not None
        and dual_cal["intervention_effectiveness"]["prevented_disaster_uplift"] == 1.0
    )

    # 4. SS-09..SS-11 counterfactual perturbation sweep check
    sweep = metrics_mod.run_counterfactual_perturbation_sweep(
        [
            {
                "name": "causal_guard",
                "trials": 20,
                "failure_rate_with_warning": 0.05,
                "failure_rate_without_warning": 0.85,
            },
            {
                "name": "placebo_guard",
                "trials": 20,
                "failure_rate_with_warning": 0.30,
                "failure_rate_without_warning": 0.30,
            },
        ]
    )
    sweep_ok = (
        sweep["causal_preventive_count"] == 1
        and sweep["ineffective_placebo_count"] == 1
        and not sweep["has_regressions"]
    )

    # 5. <2ms p95 correlation latency benchmark
    latency_bench = detector.benchmark_correlation_latency(batch_size=120)
    latency_ok = bool(latency_bench["under_2ms_p95"])

    checks = {
        "cassandra_paradox_cured": cassandra_ok,
        "cry_wolf_penalty": cry_wolf_ok,
        "dual_axis_calibration": dual_cal_ok,
        "perturbation_sweep": sweep_ok,
        "correlation_latency_under_2ms_p95": latency_ok,
    }
    all_ok = all(checks.values())

    _emit(
        {
            "ok": all_ok,
            "checks": checks,
            "latency_benchmark": latency_bench,
            "dual_axis_calibration": dual_cal,
            "perturbation_sweep": sweep,
        },
        as_json=as_json,
    )
    if getattr(args, "fail_on_violation", False) and not all_ok:
        return 1
    return 0


def cmd_frontier_consequential(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fc_cmd", None) or "verify"
    as_json = bool(getattr(args, "json", False))
    if subcmd == "plan-delta":
        return _handle_plan_delta(args, as_json=as_json)
    if subcmd == "credit-update":
        return _handle_credit_update(args, as_json=as_json)
    if subcmd == "perturb-sweep":
        return _handle_perturb_sweep(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    _emit({"ok": False, "error": f"Unknown frontier-consequential subcommand: {subcmd!r}"}, as_json=as_json)
    return 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-consequential",
        help="Wave-4A SS-31 Intervention-Aware Learning, Plan-Delta Credit & SS-09..SS-11 Perturbation Sweeps",
    )
    p_root.set_defaults(func=cmd_frontier_consequential, fc_cmd="verify")
    sub = p_root.add_subparsers(dest="fc_cmd")

    p_delta = sub.add_parser("plan-delta", help="Detect structural plan delta and classify SS-31 intervention.")
    p_delta.add_argument("--input-json", default=None, help="Inline JSON or path to JSON plan-delta payload.")
    p_delta.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_delta.set_defaults(func=cmd_frontier_consequential, fc_cmd="plan-delta")

    p_credit = sub.add_parser("credit-update", help="Apply SS-31 memory-cone and graveyard credit updates.")
    p_credit.add_argument("--input-json", default=None, help="Inline JSON or path to JSON credit payload.")
    p_credit.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_credit.set_defaults(func=cmd_frontier_consequential, fc_cmd="credit-update")

    p_sweep = sub.add_parser("perturb-sweep", help="Run SS-09..SS-11 counterfactual perturbation sweep.")
    p_sweep.add_argument("--input-json", default=None, help="Inline JSON or path to JSON sweep payload.")
    p_sweep.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_sweep.set_defaults(func=cmd_frontier_consequential, fc_cmd="perturb-sweep")

    p_verify = sub.add_parser("verify", help="Run end-to-end SS-31 & SS-09..SS-11 live self-verification.")
    p_verify.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit non-zero if any invariant fails.",
    )
    p_verify.set_defaults(func=cmd_frontier_consequential, fc_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-consequential",
    help="Wave-4A SS-31 Intervention-Aware Learning, Plan-Delta Credit & SS-09..SS-11 Perturbation Sweeps",
    register_parser=register_parser,
    handler=cmd_frontier_consequential,
    group="frontier",
)


def get_commands() -> list[CommandSpec]:
    return [COMMAND_SPEC]
