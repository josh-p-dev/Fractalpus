"""Cellular CLI command: ``fractalpus frontier-egraph``.

Provides lazy-loaded CLI access to the Frontier F6 organ:
- ``fractalpus.frontier.egraph_dag_optimizer``

All engine imports are performed lazily inside helpers so CLI startup remains
fast and isolated when the optional engine module is absent.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_egraph_cmd"
CONSUMER_ID = "fractalpus.cli"
EGRAPH_MOD_PATH = "fractalpus.frontier.egraph_dag_optimizer"
SCHEMA_VERSION = "1.0"
SUPPORTED_SUBCOMMANDS = ("saturate", "optimize", "verify", "status")
_SCENARIO_CHOICES = ("redundant_workflow", "effect_barrier", "speculative_pipeline")


def _load_egraph_optimizer() -> Any | None:
    try:
        from fractalpus.frontier import egraph_dag_optimizer as mod

        return mod
    except ImportError:
        return None


def _build_and_emit_telemetry(
    *,
    phase: str,
    changed: bool,
    before: str = "",
    after: str = "",
    receipt_id: str = "",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build DecisionContractV1/DecisionEffectV1 and emit fail-open ledger event."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-egraph {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(changed),
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass
    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-egraph",
) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"{prefix} error ({err_type}): {err_msg}", file=sys.stderr)


def _error_response(
    *,
    command: str,
    error_type: str,
    error: str,
    as_json: bool,
    exit_code: int = 2,
    available: bool | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    telemetry = _build_and_emit_telemetry(
        phase=command,
        changed=False,
        before=f"command={command}",
        after=f"error={error_type}",
        receipt_id=f"f6-{command}-error",
        detail=detail if detail is not None else {"error_type": error_type},
    )
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "error_type": error_type,
        "error": error,
        "telemetry_contract": telemetry,
    }
    if available is not None:
        payload["available"] = available
    _emit_error(payload, as_json=as_json)
    return exit_code


def _resolve_dag(
    mod: Any,
    *,
    dag_json: str | None,
    dag_file: str | None,
    scenario: str,
) -> Any:
    if dag_json is not None and dag_file is not None:
        raise ValueError("Specify either --dag-json or --dag-file, not both.")
    if dag_file is not None:
        if dag_file.lstrip().startswith(("{", "[")):
            raise ValueError("Inline JSON was passed to --dag-file; use --dag-json instead.")
        path = Path(dag_file)
        try:
            is_file = path.is_file()
        except OSError as exc:
            raise ValueError(f"Invalid DAG file path: {exc}") from exc
        if not is_file:
            raise ValueError(f"DAG file not found: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in DAG file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("DAG JSON payload must be a JSON object.")
        return mod.dag_from_dict(data)
    if dag_json is not None:
        try:
            data = json.loads(dag_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for --dag-json: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("DAG JSON payload must be a JSON object.")
        return mod.dag_from_dict(data)
    return mod.build_benchmark_dag(scenario)


def _handle_saturate(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _load_egraph_optimizer()
    if mod is None:
        return _error_response(
            command="saturate",
            error_type="ModuleUnavailable",
            error=f"Engine module not available: {EGRAPH_MOD_PATH}",
            as_json=as_json,
            exit_code=2,
            available=False,
            detail={"module": EGRAPH_MOD_PATH, "available": False},
        )

    try:
        max_iterations = int(getattr(args, "max_iterations", 12))
        max_nodes = int(getattr(args, "max_nodes", 4096))
        if max_iterations < 1:
            raise ValueError("--max-iterations must be >= 1.")
        if max_nodes < 1:
            raise ValueError("--max-nodes must be >= 1.")
        scenario = str(getattr(args, "scenario", "redundant_workflow"))
        dag = _resolve_dag(
            mod,
            dag_json=getattr(args, "dag_json", None),
            dag_file=getattr(args, "dag_file", None),
            scenario=scenario,
        )
        res = mod.saturate_dag(
            dag,
            max_iterations=max_iterations,
            max_nodes=max_nodes,
        )
        changed = bool(res.get("rewrites_applied", 0) > 0)
        telemetry = _build_and_emit_telemetry(
            phase="saturate",
            changed=changed,
            before=str(res.get("input_hash", "")),
            after=str(res.get("receipt_hash", "")),
            receipt_id=str(res.get("receipt_hash", "")),
            detail={
                "scenario": scenario,
                "max_iterations": max_iterations,
                "max_nodes": max_nodes,
                "rewrites_applied": int(res.get("rewrites_applied", 0)),
            },
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "saturate",
            "schema_version": SCHEMA_VERSION,
            "organ_id": ORGAN_ID,
            **res,
            "telemetry_contract": telemetry,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        return _error_response(
            command="saturate",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=2,
        )
    except Exception as exc:
        return _error_response(
            command="saturate",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=1,
            available=True,
        )


def _handle_optimize(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _load_egraph_optimizer()
    if mod is None:
        return _error_response(
            command="optimize",
            error_type="ModuleUnavailable",
            error=f"Engine module not available: {EGRAPH_MOD_PATH}",
            as_json=as_json,
            exit_code=2,
            available=False,
            detail={"module": EGRAPH_MOD_PATH, "available": False},
        )

    try:
        max_iterations = int(getattr(args, "max_iterations", 12))
        max_nodes = int(getattr(args, "max_nodes", 4096))
        cost_weight = float(getattr(args, "cost_weight", 1.0))
        latency_weight = float(getattr(args, "latency_weight", 0.001))
        vectors = int(getattr(args, "vectors", 64))
        seed = int(getattr(args, "seed", 42))
        if max_iterations < 1:
            raise ValueError("--max-iterations must be >= 1.")
        if max_nodes < 1:
            raise ValueError("--max-nodes must be >= 1.")
        if not math.isfinite(cost_weight) or cost_weight < 0.0:
            raise ValueError("--cost-weight must be finite and >= 0.0.")
        if not math.isfinite(latency_weight) or latency_weight < 0.0:
            raise ValueError("--latency-weight must be finite and >= 0.0.")
        if vectors < 1:
            raise ValueError("--vectors must be >= 1.")
        if seed < 0:
            raise ValueError("--seed must be >= 0.")

        scenario = str(getattr(args, "scenario", "redundant_workflow"))
        dag = _resolve_dag(
            mod,
            dag_json=getattr(args, "dag_json", None),
            dag_file=getattr(args, "dag_file", None),
            scenario=scenario,
        )
        result = mod.optimize_dag(
            dag,
            max_iterations=max_iterations,
            max_nodes=max_nodes,
            cost_weight=cost_weight,
            latency_weight=latency_weight,
            verify_vectors=vectors,
            seed=seed,
        )
        result_dict = result.to_dict()
        telemetry = _build_and_emit_telemetry(
            phase="optimize",
            changed=bool(result.improved),
            before=str(result.input_hash),
            after=str(result.extracted_hash),
            receipt_id=str(result.receipt_hash),
            detail={
                "scenario": scenario,
                "improved": bool(result.improved),
                "max_iterations": max_iterations,
                "max_nodes": max_nodes,
                "cost_weight": cost_weight,
                "latency_weight": latency_weight,
                "vectors": vectors,
                "seed": seed,
            },
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "optimize",
            "schema_version": SCHEMA_VERSION,
            "organ_id": ORGAN_ID,
            **result_dict,
            "telemetry_contract": telemetry,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        return _error_response(
            command="optimize",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=2,
        )
    except Exception as exc:
        return _error_response(
            command="optimize",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=1,
            available=True,
        )


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _load_egraph_optimizer()
    if mod is None:
        return _error_response(
            command="verify",
            error_type="ModuleUnavailable",
            error=f"Engine module not available: {EGRAPH_MOD_PATH}",
            as_json=as_json,
            exit_code=2,
            available=False,
            detail={"module": EGRAPH_MOD_PATH, "available": False},
        )

    try:
        seed = int(getattr(args, "seed", 42))
        vectors = int(getattr(args, "vectors", 64))
        fail_on_violation = bool(getattr(args, "fail_on_violation", False))
        if vectors < 1:
            raise ValueError("--vectors must be >= 1.")
        if seed < 0:
            raise ValueError("--seed must be >= 0.")

        report = mod.run_self_verification(seed=seed, num_vectors=vectors)
        report_ok = bool(report.get("ok"))
        telemetry = _build_and_emit_telemetry(
            phase="verify",
            changed=report_ok,
            before=f"seed={seed},vectors={vectors}",
            after=f"ok={report_ok}",
            receipt_id=str(report.get("receipt_hash", "")),
            detail={
                "seed": seed,
                "vectors": vectors,
                "ok": report_ok,
                "checks_count": len(report.get("checks", [])),
            },
        )
        payload: dict[str, Any] = {
            "command": "verify",
            "schema_version": SCHEMA_VERSION,
            "organ_id": ORGAN_ID,
            **report,
            "telemetry_contract": telemetry,
        }
        _emit(payload, as_json=as_json)
        if not report_ok and fail_on_violation:
            return 1
        return 0
    except ValueError as exc:
        return _error_response(
            command="verify",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=2,
        )
    except Exception as exc:
        return _error_response(
            command="verify",
            error_type=type(exc).__name__,
            error=str(exc),
            as_json=as_json,
            exit_code=1,
            available=True,
        )


def _handle_status(*, as_json: bool) -> int:
    try:
        spec = importlib.util.find_spec(EGRAPH_MOD_PATH)
    except (ModuleNotFoundError, ValueError):
        spec = None
    available = spec is not None
    origin = getattr(spec, "origin", None) if spec is not None else None
    telemetry = _build_and_emit_telemetry(
        phase="status",
        changed=False,
        before=f"module={EGRAPH_MOD_PATH}",
        after=f"available={available}",
        receipt_id=f"f6-status:{available}",
        detail={"module": EGRAPH_MOD_PATH, "available": available},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "engine_organ_id": EGRAPH_MOD_PATH,
        "available": available,
        "origin": origin,
        "supported_subcommands": list(SUPPORTED_SUBCOMMANDS),
        "telemetry_contract": telemetry,
    }
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_egraph(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "egraph_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "saturate":
        return _handle_saturate(args, as_json=as_json)
    if subcmd == "optimize":
        return _handle_optimize(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    return _error_response(
        command=str(subcmd),
        error_type="ValueError",
        error=f"Unknown frontier-egraph subcommand: {subcmd!r}",
        as_json=as_json,
        exit_code=2,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-egraph",
        help="Frontier F6 Effect-Aware E-Graph Equality Saturation & DAG Superoptimizer",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_egraph, egraph_cmd="status")
    sub = p_root.add_subparsers(dest="egraph_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_sat = sub.add_parser(
        "saturate",
        help="Run effect-aware e-graph equality saturation on a DAG.",
    )
    p_sat.add_argument("--dag-json", default=None, help="Inline JSON DAG payload.")
    p_sat.add_argument("--dag-file", default=None, help="Path to JSON DAG file.")
    p_sat.add_argument(
        "--scenario",
        choices=_SCENARIO_CHOICES,
        default="redundant_workflow",
        help="Built-in benchmark DAG scenario (default: redundant_workflow).",
    )
    p_sat.add_argument(
        "--max-iterations",
        type=int,
        default=12,
        help="Maximum equality saturation iterations (default: 12).",
    )
    p_sat.add_argument(
        "--max-nodes",
        type=int,
        default=4096,
        help="Maximum e-graph nodes allowed (default: 4096).",
    )
    _add_json_flag(p_sat)
    p_sat.set_defaults(func=cmd_frontier_egraph, egraph_cmd="saturate")

    p_opt = sub.add_parser(
        "optimize",
        help="Saturate, extract Pareto-optimal DAG, and differentially verify.",
    )
    p_opt.add_argument("--dag-json", default=None, help="Inline JSON DAG payload.")
    p_opt.add_argument("--dag-file", default=None, help="Path to JSON DAG file.")
    p_opt.add_argument(
        "--scenario",
        choices=_SCENARIO_CHOICES,
        default="redundant_workflow",
        help="Built-in benchmark DAG scenario (default: redundant_workflow).",
    )
    p_opt.add_argument(
        "--max-iterations",
        type=int,
        default=12,
        help="Maximum equality saturation iterations (default: 12).",
    )
    p_opt.add_argument(
        "--max-nodes",
        type=int,
        default=4096,
        help="Maximum e-graph nodes allowed (default: 4096).",
    )
    p_opt.add_argument(
        "--cost-weight",
        type=float,
        default=1.0,
        help="Scalar weight for USD cost objective (default: 1.0).",
    )
    p_opt.add_argument(
        "--latency-weight",
        type=float,
        default=0.001,
        help="Scalar weight for latency ms objective (default: 0.001).",
    )
    p_opt.add_argument(
        "--vectors",
        type=int,
        default=64,
        help="Number of differential verification vectors (default: 64).",
    )
    p_opt.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic verification RNG seed (default: 42).",
    )
    _add_json_flag(p_opt)
    p_opt.set_defaults(func=cmd_frontier_egraph, egraph_cmd="optimize")

    p_verify = sub.add_parser(
        "verify",
        help="Run deterministic Frontier F6 self-verification checks.",
    )
    p_verify.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic verification RNG seed (default: 42).",
    )
    p_verify.add_argument(
        "--vectors",
        type=int,
        default=64,
        help="Number of differential verification vectors (default: 64).",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any verification check fails.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_egraph, egraph_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report Frontier F6 engine availability and supported subcommands.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_egraph, egraph_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-egraph",
    help="Frontier F6 Effect-Aware E-Graph Equality Saturation & DAG Superoptimizer",
    register_parser=register_parser,
    handler=cmd_frontier_egraph,
    group="frontier",
)
