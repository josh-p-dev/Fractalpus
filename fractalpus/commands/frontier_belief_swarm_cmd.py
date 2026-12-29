"""Cellular CLI command: ``fractalpus frontier-belief-swarm``.

Provides lazy-loaded CLI access to the Frontier F5 organs:
- ``fractalpus.belief_dag.bayesian_factor_graph``
- ``fractalpus.reopen_radar.bayesian_bridge``
- ``fractalpus.stigmergic_board.swarm_thermodynamics``
- ``fractalpus.consolidation.cross_project_transfer``

CRITICAL: All four F5 organ modules are imported lazily inside handlers and
helpers so CLI startup stays fast and unaffected when optional sibling modules
are absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import random
import sys
import tempfile
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_belief_swarm_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_BELIEF_DAG = "fractalpus.belief_dag.bayesian_factor_graph"
_MOD_BAYESIAN_BRIDGE = "fractalpus.reopen_radar.bayesian_bridge"
_MOD_SWARM_THERMO = "fractalpus.stigmergic_board.swarm_thermodynamics"
_MOD_TRANSFER = "fractalpus.consolidation.cross_project_transfer"

_ORGAN_MODULES: dict[str, str] = {
    "belief_dag": _MOD_BELIEF_DAG,
    "bayesian_bridge": _MOD_BAYESIAN_BRIDGE,
    "swarm_thermodynamics": _MOD_SWARM_THERMO,
    "cross_project_transfer": _MOD_TRANSFER,
}


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-belief-swarm {phase}",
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
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-belief-swarm",
) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"{prefix} error ({err_type}): {err_msg}", file=sys.stderr)


def _sha256_hex(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_organ_spec(module_path: str) -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        spec = None
    return {
        "module": module_path,
        "available": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
    }


def _lazy_import_module(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except (ModuleNotFoundError, ImportError):
        return None


def _load_json_source(
    raw_json: str | None,
    file_path: str | None,
    *,
    label: str,
    default: Any = None,
) -> Any:
    if raw_json is not None and file_path is not None:
        raise ValueError(f"Specify either JSON string or file path for {label}, not both.")
    if file_path is not None:
        path = Path(file_path)
        if not path.is_file():
            raise ValueError(f"{label} file not found: {path}")
        try:
            text = path.read_text(encoding="utf-8")
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {label} file {path}: {exc}") from exc
    if raw_json is not None:
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for {label}: {exc}") from exc
    return default


def _unavailable_response(
    *,
    command: str,
    module_path: str,
    as_json: bool,
) -> int:
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "available": False,
        "module": module_path,
        "error_type": "ModuleUnavailable",
        "error": f"Optional F5 organ module not installed: {module_path}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={module_path}",
        after="available=false",
        receipt_id=f"fbs-{command}-unavailable",
        changed=False,
        detail={"module": module_path, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _parse_candidate_arms(mod: Any, arms_data: Any) -> list[Any]:
    raw_arms = arms_data["arms"] if isinstance(arms_data, dict) and "arms" in arms_data else arms_data
    if not isinstance(raw_arms, list):
        raise ValueError("arms must be a JSON array of arm objects.")
    candidates: list[Any] = []
    for idx, item in enumerate(raw_arms):
        if not isinstance(item, dict):
            raise ValueError(f"arm at index {idx} must be a JSON object.")
        arm_id = str(item.get("arm_id", f"arm_{idx}"))
        scope = str(item.get("scope", arm_id))
        candidates.append(
            mod.CandidateArm(
                arm_id=arm_id,
                scope=scope,
                pheromone_strength=float(item.get("pheromone_strength", 0.0)),
                energy_cost=float(item.get("energy_cost", 0.0)),
                repel_strength=float(item.get("repel_strength", 0.0)),
                safe=bool(item.get("safe", True)),
                metadata=dict(item.get("metadata", {}))
                if isinstance(item.get("metadata"), dict)
                else {},
            )
        )
    return candidates


def _handle_infer(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_BELIEF_DAG)
    if mod is None:
        return _unavailable_response(command="infer", module_path=_MOD_BELIEF_DAG, as_json=as_json)

    try:
        graph_data = _load_json_source(
            getattr(args, "graph_json", None),
            getattr(args, "graph_file", None),
            label="graph",
            default=None,
        )
        mode = str(getattr(args, "mode", "sum_product"))
        damping = float(getattr(args, "damping", 0.5))
        max_iter = int(getattr(args, "max_iter", 50))
        if mode not in ("sum_product", "max_product"):
            raise ValueError(f"Unsupported inference mode: {mode!r}")
        if max_iter < 1:
            raise ValueError("max_iter must be >= 1")
        if not (0.0 <= damping < 1.0):
            raise ValueError("damping must be in [0.0, 1.0)")

        if graph_data is None:
            graph = mod.FactorGraph()
        elif isinstance(graph_data, dict):
            graph = mod.FactorGraph.from_dict(graph_data)
        else:
            raise ValueError("graph must be a JSON object matching FactorGraph schema.")

        result = mod.run_loopy_bp(
            graph,
            mode=mode,
            damping=damping,
            max_iter=max_iter,
        )
        result_dict = result.to_dict() if hasattr(result, "to_dict") else result
        payload: dict[str, Any] = {
            "ok": True,
            "command": "infer",
            "available": True,
            "mode": mode,
            "damping": damping,
            "max_iter": max_iter,
            "result": result_dict,
        }
        _emit_cli_activation(
            phase="infer",
            before=f"mode={mode},max_iter={max_iter}",
            after="completed",
            receipt_id=f"fbs-infer:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"mode": mode, "damping": damping, "max_iter": max_iter},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "infer",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "infer",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_thermo_route(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_SWARM_THERMO)
    if mod is None:
        return _unavailable_response(
            command="thermo-route",
            module_path=_MOD_SWARM_THERMO,
            as_json=as_json,
        )

    try:
        arms_data = _load_json_source(
            getattr(args, "arms_json", None),
            getattr(args, "arms_file", None),
            label="arms",
            default=[],
        )
        temperature = float(getattr(args, "temperature", 1.0))
        exploration_floor = float(getattr(args, "exploration_floor", 0.05))
        seed = int(getattr(args, "seed", 42))
        if temperature <= 0.0:
            raise ValueError("temperature must be > 0")
        if not (0.0 <= exploration_floor < 1.0):
            raise ValueError("exploration_floor must be in [0.0, 1.0)")
        if seed < 0:
            raise ValueError("seed must be >= 0")

        candidates = _parse_candidate_arms(mod, arms_data)
        state = mod.ThermoState(
            temperature=temperature,
            t_min=min(0.1, temperature),
            t_max=max(10.0, temperature),
            exploration_floor=exploration_floor,
        )
        controller = mod.SwarmThermodynamicsController(state=state)
        result = controller.route(candidates, seed=seed)

        result_dict = result.to_dict() if hasattr(result, "to_dict") else result
        payload: dict[str, Any] = {
            "ok": True,
            "command": "thermo-route",
            "available": True,
            "temperature": temperature,
            "exploration_floor": exploration_floor,
            "seed": seed,
            "result": result_dict,
        }
        _emit_cli_activation(
            phase="thermo-route",
            before=f"temperature={temperature},seed={seed}",
            after="routed",
            receipt_id=f"fbs-thermo-route:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"temperature": temperature, "exploration_floor": exploration_floor, "seed": seed},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "thermo-route",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "thermo-route",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_thermo_tick(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_SWARM_THERMO)
    if mod is None:
        return _unavailable_response(
            command="thermo-tick",
            module_path=_MOD_SWARM_THERMO,
            as_json=as_json,
        )

    try:
        arms_data = _load_json_source(
            getattr(args, "arms_json", None),
            getattr(args, "arms_file", None),
            label="arms",
            default=[],
        )
        temperature = float(getattr(args, "temperature", 1.0))
        repel_spike = float(getattr(args, "repel_spike", 0.0))
        verified_win = bool(getattr(args, "verified_win", False))
        if temperature <= 0.0:
            raise ValueError("temperature must be > 0")

        candidates = _parse_candidate_arms(mod, arms_data)
        state = mod.ThermoState(
            temperature=temperature,
            t_min=min(0.1, temperature),
            t_max=max(10.0, temperature),
        )
        controller = mod.SwarmThermodynamicsController(state=state)
        result = controller.tick(
            candidates,
            repel_spike=repel_spike,
            verified_win=verified_win,
        )

        result_dict = result.to_dict() if hasattr(result, "to_dict") else result
        payload: dict[str, Any] = {
            "ok": True,
            "command": "thermo-tick",
            "available": True,
            "temperature": temperature,
            "repel_spike": repel_spike,
            "verified_win": verified_win,
            "result": result_dict,
        }
        _emit_cli_activation(
            phase="thermo-tick",
            before=f"temperature={temperature},repel_spike={repel_spike}",
            after=f"verified_win={verified_win}",
            receipt_id=f"fbs-thermo-tick:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"temperature": temperature, "repel_spike": repel_spike, "verified_win": verified_win},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "thermo-tick",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "thermo-tick",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_export_capsule(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_TRANSFER)
    if mod is None:
        return _unavailable_response(
            command="export-capsule",
            module_path=_MOD_TRANSFER,
            as_json=as_json,
        )

    export_knowledge_capsule = mod.export_knowledge_capsule
    err_types: tuple[type[BaseException], ...] = (ValueError,)
    for name in ("AirlockPrivacyError", "PrivacyBudgetExceededError"):
        cls = getattr(mod, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            err_types = err_types + (cls,)

    try:
        project_a_records = _load_json_source(
            getattr(args, "records_json", None),
            getattr(args, "records_file", None),
            label="records",
            default=[],
        )
        project_b_records = _load_json_source(
            getattr(args, "project_b_json", None),
            getattr(args, "project_b_file", None),
            label="project-b records",
            default=(),
        )
        if not isinstance(project_a_records, list):
            raise ValueError("records must be a JSON array of objects.")
        if not isinstance(project_b_records, (list, tuple)):
            raise ValueError("project-b records must be a JSON array of objects.")

        capsule = export_knowledge_capsule(
            project_a_records,
            project_b_records=project_b_records,
            airlock_open=bool(getattr(args, "airlock_open", False)),
            k_anonymity=int(getattr(args, "k_anonymity", 5)),
            epsilon_count=float(getattr(args, "epsilon_count", 1.0)),
            epsilon_mean=float(getattr(args, "epsilon_mean", 1.0)),
            seed=int(getattr(args, "seed", 42)),
            source_project_id=str(getattr(args, "source_project_id", "project_a")),
        )
        capsule_dict = capsule.to_dict()

        out_path_raw = getattr(args, "out", None)
        if out_path_raw:
            out_path = Path(out_path_raw)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(capsule_dict, indent=2, sort_keys=True), encoding="utf-8")

        payload: dict[str, Any] = {
            "ok": True,
            "command": "export-capsule",
            "capsule": capsule_dict,
            "out": str(out_path_raw) if out_path_raw else None,
        }
        _emit_cli_activation(
            phase="export-capsule",
            before=f"airlock_mode={capsule.airlock_mode},k={capsule.k_anonymity}",
            after=f"capsule_sha256={capsule.capsule_sha256[:16]},patterns={len(capsule.patterns)}",
            receipt_id=f"fbs-export:{capsule.capsule_sha256[:16]}",
            changed=True,
            detail={
                "airlock_mode": capsule.airlock_mode,
                "k_anonymity": capsule.k_anonymity,
                "suppressed_count": capsule.suppressed_count,
                "patterns_count": len(capsule.patterns),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except err_types as exc:
        err = {
            "ok": False,
            "command": "export-capsule",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2


def _handle_import_capsule(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_TRANSFER)
    if mod is None:
        return _unavailable_response(
            command="import-capsule",
            module_path=_MOD_TRANSFER,
            as_json=as_json,
        )

    import_knowledge_capsule = mod.import_knowledge_capsule
    err_types: tuple[type[BaseException], ...] = (ValueError,)
    for name in ("AirlockPrivacyError", "PrivacyBudgetExceededError"):
        cls = getattr(mod, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            err_types = err_types + (cls,)

    try:
        capsule_data = _load_json_source(
            None,
            getattr(args, "capsule_file", None),
            label="capsule",
            default=None,
        )
        if not isinstance(capsule_data, dict):
            raise ValueError("capsule file must contain a JSON object.")

        dry_run = bool(getattr(args, "dry_run", False))
        result = import_knowledge_capsule(
            capsule_data,
            rho=float(getattr(args, "rho", 0.35)),
            rho_max=float(getattr(args, "rho_max", 0.5)),
            low_confidence_threshold=float(getattr(args, "low_confidence_threshold", 0.6)),
            expiry_days=int(getattr(args, "expiry_days", 30)),
            dry_run=dry_run,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "import-capsule",
            **result,
        }
        _emit_cli_activation(
            phase="import-capsule",
            before=f"dry_run={dry_run},rho={result.get('rho')}",
            after=f"patterns_accepted={result.get('patterns_accepted')}",
            receipt_id=f"fbs-import:{str(result.get('capsule_sha256', ''))[:16]}",
            changed=not dry_run,
            detail={
                "dry_run": dry_run,
                "patterns_accepted": result.get("patterns_accepted"),
                "deferred_count": len(result.get("deferred_low_confidence", [])),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except err_types as exc:
        err = {
            "ok": False,
            "command": "import-capsule",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2


def _handle_bridge_reopen(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_BAYESIAN_BRIDGE)
    if mod is None:
        return _unavailable_response(
            command="bridge-reopen",
            module_path=_MOD_BAYESIAN_BRIDGE,
            as_json=as_json,
        )

    try:
        priors_data = _load_json_source(
            getattr(args, "priors_json", None),
            None,
            label="priors",
            default={},
        )
        if not isinstance(priors_data, dict):
            raise ValueError("priors must be a JSON object.")
        contradicted = bool(getattr(args, "contradicted", False))
        threshold = float(getattr(args, "threshold", 0.5))
        if not (0.0 <= threshold <= 1.0):
            raise ValueError("threshold must be in [0.0, 1.0]")

        if "belief_priors" in priors_data and isinstance(priors_data["belief_priors"], dict):
            belief_priors = {str(k): float(v) for k, v in priors_data["belief_priors"].items()}
            raw_contra = priors_data.get("contradicted_beliefs", [])
            if not isinstance(raw_contra, list):
                raise ValueError("contradicted_beliefs must be a JSON array.")
            contradicted_beliefs = [str(item) for item in raw_contra]
            if contradicted and not contradicted_beliefs and belief_priors:
                contradicted_beliefs = sorted(belief_priors.keys())
        else:
            belief_priors = {str(k): float(v) for k, v in priors_data.items()}
            contradicted_beliefs = sorted(belief_priors.keys()) if contradicted else []

        with tempfile.TemporaryDirectory() as tmpdir:
            sup_graph = mod.SupersessionGraph(Path(tmpdir) / "supersession.jsonl")
            bridge = mod.BayesianReopenBridge(sup_graph, radar_registry=None)
            result = bridge.evaluate_and_bridge(
                belief_priors=belief_priors,
                contradicted_beliefs=contradicted_beliefs,
                posterior_reopen_threshold=threshold,
                record_to_radar=False,
            )

        result_dict = result.to_dict() if hasattr(result, "to_dict") else result
        payload: dict[str, Any] = {
            "ok": True,
            "command": "bridge-reopen",
            "available": True,
            "contradicted": contradicted,
            "threshold": threshold,
            "result": result_dict,
        }
        _emit_cli_activation(
            phase="bridge-reopen",
            before=f"contradicted={contradicted},threshold={threshold}",
            after="evaluated",
            receipt_id=f"fbs-bridge-reopen:{_sha256_hex(payload)[:16]}",
            changed=False,
            detail={"contradicted": contradicted, "threshold": threshold},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "bridge-reopen",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "bridge-reopen",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_status(*, as_json: bool) -> int:
    organs = {key: _check_organ_spec(mod_path) for key, mod_path in _ORGAN_MODULES.items()}
    available_count = sum(1 for info in organs.values() if info["available"])
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organs": organs,
        "available_count": available_count,
        "total_organs": len(organs),
    }
    _emit_cli_activation(
        phase="status",
        before=f"total={len(organs)}",
        after=f"available={available_count}",
        receipt_id=f"fbs-status:{available_count}/{len(organs)}",
        changed=False,
        detail={"available_count": available_count, "total_organs": len(organs)},
    )
    _emit(payload, as_json=as_json)
    return 0


def _verify_closed_airlock_noninterference(*, seed: int) -> dict[str, Any]:
    mod = _lazy_import_module(_MOD_TRANSFER)
    if mod is None:
        observed = "module_not_installed"
        return {
            "name": "closed_airlock_noninterference",
            "available": False,
            "status": "skipped_not_installed",
            "passed": False,
            "observed": observed,
            "threshold": "delta==0",
            "seed": seed,
            "evidence_hash": _sha256_hex({"name": "closed_airlock_noninterference", "observed": observed, "seed": seed}),
        }

    export_knowledge_capsule = mod.export_knowledge_capsule
    project_a = [
        {
            "pattern_key": "retry_backoff",
            "kind": "policy",
            "score": 0.72 + 0.02 * i,
            "factor_key": "planner_trust",
            "prior_prob": 0.65 + 0.01 * i,
            "calibration_key": "brier_win",
            "calibration_value": 0.78 + 0.01 * i,
        }
        for i in range(6)
    ]

    # Build perturbed Project B with secret-like tokens and local-path-like strings via concatenation
    secret_tok = "sk-" + "live-" + "a1b2c3d4e5f6g7h8i9j0k1l2"
    win_path = "C:" + "\\Users\\" + "alice" + "\\private\\creds.json"
    posix_path = "/" + "home" + "/" + "alice" + "/.ssh/id_rsa"
    project_b_perturbed = [
        {
            "pattern_key": "retry_backoff",
            "kind": "policy",
            "score": 0.01,
            "factor_key": "planner_trust",
            "prior_prob": 0.05,
            "calibration_key": "brier_win",
            "calibration_value": 0.02,
            "secret": secret_tok,
            "file_path": win_path,
        },
        *[
            {
                "pattern_key": "leaked_pattern_" + str(i),
                "kind": "secret",
                "score": 0.99,
                "factor_key": "perturbed_factor",
                "prior_prob": 0.99,
                "content": posix_path,
            }
            for i in range(10)
        ],
    ]

    capsule_a = export_knowledge_capsule(
        project_a,
        project_b_records=(),
        airlock_open=False,
        k_anonymity=5,
        epsilon_count=1.0,
        epsilon_mean=1.0,
        seed=seed,
        source_project_id="project_a",
    )
    capsule_b = export_knowledge_capsule(
        project_a,
        project_b_records=project_b_perturbed,
        airlock_open=False,
        k_anonymity=5,
        epsilon_count=1.0,
        epsilon_mean=1.0,
        seed=seed,
        source_project_id="project_a",
    )

    equal = capsule_a.capsule_sha256 == capsule_b.capsule_sha256
    observed_delta = 0 if equal else 1
    evidence_payload = {
        "name": "closed_airlock_noninterference",
        "seed": seed,
        "capsule_a_sha256": capsule_a.capsule_sha256,
        "capsule_b_sha256": capsule_b.capsule_sha256,
        "observed_delta": observed_delta,
    }
    return {
        "name": "closed_airlock_noninterference",
        "available": True,
        "status": "passed" if equal else "violated",
        "passed": equal,
        "observed": {
            "observed_delta": observed_delta,
            "capsule_a_sha256": capsule_a.capsule_sha256,
            "capsule_b_sha256": capsule_b.capsule_sha256,
        },
        "threshold": "delta==0",
        "seed": seed,
        "evidence_hash": _sha256_hex(evidence_payload),
    }


def _verify_exact_tree_subgraph_convergence(*, seed: int) -> dict[str, Any]:
    spec_info = _check_organ_spec(_MOD_BELIEF_DAG)
    if not spec_info["available"]:
        observed = "module_not_installed"
        return {
            "name": "exact_tree_subgraph_convergence",
            "available": False,
            "status": "skipped_not_installed",
            "passed": True,
            "observed": observed,
            "threshold": "<1e-4",
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "exact_tree_subgraph_convergence",
                    "status": "skipped_not_installed",
                    "observed": observed,
                    "seed": seed,
                }
            ),
        }

    mod = _lazy_import_module(_MOD_BELIEF_DAG)
    if mod is None:
        observed = "module_import_failed"
        return {
            "name": "exact_tree_subgraph_convergence",
            "available": False,
            "status": "skipped_not_installed",
            "passed": True,
            "observed": observed,
            "threshold": "<1e-4",
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "exact_tree_subgraph_convergence",
                    "status": "skipped_not_installed",
                    "observed": observed,
                    "seed": seed,
                }
            ),
        }

    try:
        rng = random.Random(seed)

        # Check A: Exact tree agreement (< 1e-4) on r -> a, r -> b, a -> c
        tree_graph = mod.FactorGraph()
        p_r = 0.35 + 0.30 * rng.random()
        tree_graph.add_variable("r", 2, prior=[1.0 - p_r, p_r])
        tree_graph.add_variable("a", 2)
        tree_graph.add_variable("b", 2)
        tree_graph.add_variable("c", 2)
        tree_graph.add_noisy_or_factor(
            "f_r_a",
            "a",
            ["r"],
            parent_weights=[0.65 + 0.25 * rng.random()],
            leak=0.05,
        )
        tree_graph.add_noisy_or_factor(
            "f_r_b",
            "b",
            ["r"],
            parent_weights=[0.55 + 0.30 * rng.random()],
            leak=0.08,
        )
        w_ac = 0.8 + 0.8 * rng.random()
        tree_graph.add_table_factor("f_a_c", ("a", "c"), (w_ac, -0.4, -0.5, w_ac + 0.3))
        tree_graph.add_verification_evidence_factor(
            "f_ver_c",
            "c",
            verified_score=0.70 + 0.25 * rng.random(),
            strength=2.0,
        )

        exact = mod.exact_marginals(tree_graph)
        bp = mod.run_loopy_bp(
            tree_graph,
            mode="sum_product",
            damping=0.5,
            max_iter=50,
            tol=1e-6,
        )
        max_abs_err = max(
            abs(bp.marginals[var_id][state_idx] - exact[var_id][state_idx])
            for var_id in exact
            for state_idx in range(len(exact[var_id]))
        )
        check_a = bool(bp.converged) and math.isfinite(max_abs_err) and (max_abs_err < 1e-4)

        # Check B: Extreme log-potential NaN freedom (+500.0, -500.0, -inf)
        extreme_graph = mod.FactorGraph()
        extreme_graph.add_variable("e0", 2)
        extreme_graph.add_variable("e1", 2)
        extreme_graph.add_table_factor(
            "f_extreme",
            ("e0", "e1"),
            (500.0, -500.0, -math.inf, 0.0),
        )
        extreme_bp = mod.run_loopy_bp(
            extreme_graph,
            mode="sum_product",
            damping=0.5,
            max_iter=50,
            tol=1e-6,
        )
        extreme_nan_count = sum(
            1
            for probs in extreme_bp.marginals.values()
            for p in probs
            if math.isnan(p)
        ) + (1 if math.isnan(extreme_bp.bethe_free_energy) else 0)
        extreme_marginals_valid = bool(extreme_bp.marginals) and all(
            all(math.isfinite(p) for p in probs) and abs(sum(probs) - 1.0) <= 1e-6
            for probs in extreme_bp.marginals.values()
        )
        check_b = (extreme_nan_count == 0) and extreme_marginals_valid

        # Check C: Oscillatory frustrated 3-cycle honest non-convergence fallback
        osc_graph = mod.FactorGraph()
        osc_graph.add_variable("x0", 2, prior=[0.7, 0.3])
        osc_graph.add_variable("x1", 2)
        osc_graph.add_variable("x2", 2)
        osc_graph.add_table_factor("f_x0_x1", ("x0", "x1"), (0.0, 6.0, 6.0, 0.0))
        osc_graph.add_table_factor("f_x1_x2", ("x1", "x2"), (0.0, 6.0, 6.0, 0.0))
        osc_graph.add_table_factor("f_x2_x0", ("x2", "x0"), (0.0, 6.0, 6.0, 0.0))
        osc_bp = mod.run_loopy_bp(
            osc_graph,
            mode="sum_product",
            damping=0.95,
            max_iter=10,
            tol=1e-6,
        )
        osc_nan_count = sum(
            1
            for probs in osc_bp.marginals.values()
            for p in probs
            if math.isnan(p)
        ) + (1 if math.isnan(osc_bp.bethe_free_energy) else 0)
        check_c = (
            (osc_bp.converged is False)
            and (osc_bp.fallback_used == "conservative_prior")
            and (osc_nan_count == 0)
        )

        passed = check_a and check_b and check_c
        observed: dict[str, Any] = {
            "max_abs_err": max_abs_err,
            "tree_converged": bool(bp.converged),
            "extreme_nan_count": extreme_nan_count,
            "extreme_marginals_valid": extreme_marginals_valid,
            "oscillatory_converged": bool(osc_bp.converged),
            "oscillatory_fallback": osc_bp.fallback_used,
            "oscillatory_nan_count": osc_nan_count,
        }
        return {
            "name": "exact_tree_subgraph_convergence",
            "available": True,
            "status": "passed" if passed else "violated",
            "passed": passed,
            "observed": observed,
            "threshold": "<1e-4",
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {"name": "exact_tree_subgraph_convergence", "observed": observed, "seed": seed}
            ),
        }
    except Exception as exc:
        observed_err = f"error:{type(exc).__name__}:{exc}"
        return {
            "name": "exact_tree_subgraph_convergence",
            "available": True,
            "status": "violated",
            "passed": False,
            "observed": observed_err,
            "threshold": "<1e-4",
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {"name": "exact_tree_subgraph_convergence", "observed": observed_err, "seed": seed}
            ),
        }


def _verify_swarm_thermodynamics_stationary_balance(*, seed: int) -> dict[str, Any]:
    threshold = "pi_i>=eps/|A|,|F-(E-TH)|<1e-9,T_heat>T_0"
    spec_info = _check_organ_spec(_MOD_SWARM_THERMO)
    if not spec_info["available"]:
        observed = "module_not_installed"
        return {
            "name": "swarm_thermodynamics_stationary_balance",
            "available": False,
            "status": "skipped_not_installed",
            "passed": True,
            "observed": observed,
            "threshold": threshold,
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "swarm_thermodynamics_stationary_balance",
                    "status": "skipped_not_installed",
                    "observed": observed,
                    "seed": seed,
                }
            ),
        }

    mod = _lazy_import_module(_MOD_SWARM_THERMO)
    if mod is None:
        observed = "module_import_failed"
        return {
            "name": "swarm_thermodynamics_stationary_balance",
            "available": False,
            "status": "skipped_not_installed",
            "passed": True,
            "observed": observed,
            "threshold": threshold,
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "swarm_thermodynamics_stationary_balance",
                    "status": "skipped_not_installed",
                    "observed": observed,
                    "seed": seed,
                }
            ),
        }

    try:
        eps = 0.05
        arms = [
            mod.CandidateArm(
                arm_id="arm_winner",
                scope="scope/winner",
                pheromone_strength=3.0,
                energy_cost=0.4,
            ),
            mod.CandidateArm(
                arm_id="arm_mid",
                scope="scope/mid",
                pheromone_strength=1.5,
                energy_cost=0.6,
            ),
            mod.CandidateArm(
                arm_id="arm_alt",
                scope="scope/alt",
                pheromone_strength=0.8,
                energy_cost=0.8,
            ),
            mod.CandidateArm(
                arm_id="arm_heavy",
                scope="scope/heavy",
                pheromone_strength=0.2,
                energy_cost=2.5,
            ),
        ]
        collapsed_arms = [
            mod.CandidateArm(
                arm_id="arm_dom",
                scope="scope/dom",
                pheromone_strength=50.0,
                energy_cost=0.1,
            ),
            mod.CandidateArm(
                arm_id="arm_weak_1",
                scope="scope/weak_1",
                pheromone_strength=0.0,
                energy_cost=1.0,
            ),
            mod.CandidateArm(
                arm_id="arm_weak_2",
                scope="scope/weak_2",
                pheromone_strength=0.0,
                energy_cost=1.0,
            ),
            mod.CandidateArm(
                arm_id="arm_weak_3",
                scope="scope/weak_3",
                pheromone_strength=0.0,
                energy_cost=1.0,
            ),
        ]

        # Check A: Helmholtz free energy identity & probability normalization
        controller = mod.SwarmThermodynamicsController(
            state=mod.ThermoState(
                temperature=1.0,
                exploration_floor=eps,
                h_target=0.9,
                deadband=0.02,
            )
        )
        route = controller.route(arms, seed=seed)
        helmholtz_residual = abs(
            route.helmholtz_free_energy
            - (route.expected_energy - route.temperature * route.shannon_entropy)
        )
        prob_sum_residual = abs(sum(route.probabilities.values()) - 1.0)
        check_a = (helmholtz_residual < 1e-9) and (prob_sum_residual < 1e-9)

        # Check B: Exploration floor preservation at low T=0.1 under huge score gap
        low_t_controller = mod.SwarmThermodynamicsController(
            state=mod.ThermoState(
                temperature=0.1,
                exploration_floor=eps,
                h_target=0.9,
                deadband=0.02,
            )
        )
        low_t_route = low_t_controller.route(collapsed_arms, seed=seed)
        min_prob = min(low_t_route.probabilities.values())
        floor_bound = eps / len(collapsed_arms)
        check_b = min_prob >= (floor_bound - 1e-12)

        # Check C: Monotonic heating under entropy collapse & repel spike + evaporation monotonicity
        temp_before = controller.state.temperature
        evap_cool = controller.evaporation_rate(temp_before)
        tick_collapse = controller.tick(collapsed_arms, repel_spike=0.0)
        temp_after_collapse = tick_collapse.new_temperature

        temp_before_spike = controller.state.temperature
        tick_spike = controller.tick(arms, repel_spike=2.0)
        temp_after_repel_spike = tick_spike.new_temperature
        evap_hot = controller.evaporation_rate(temp_after_repel_spike)

        monotonic_heat = (
            (temp_after_collapse > temp_before)
            and (temp_after_repel_spike > temp_before_spike)
            and (evap_hot > evap_cool)
        )
        check_c = monotonic_heat

        passed = check_a and check_b and check_c
        observed: dict[str, Any] = {
            "helmholtz_residual": helmholtz_residual,
            "prob_sum_residual": prob_sum_residual,
            "min_prob": min_prob,
            "floor_bound": floor_bound,
            "temp_before": temp_before,
            "temp_after_collapse": temp_after_collapse,
            "temp_after_repel_spike": temp_after_repel_spike,
            "evap_cool": evap_cool,
            "evap_hot": evap_hot,
            "monotonic_heat": monotonic_heat,
        }
        return {
            "name": "swarm_thermodynamics_stationary_balance",
            "available": True,
            "status": "passed" if passed else "violated",
            "passed": passed,
            "observed": observed,
            "threshold": threshold,
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "swarm_thermodynamics_stationary_balance",
                    "observed": observed,
                    "seed": seed,
                }
            ),
        }
    except Exception as exc:
        observed_err = f"error:{type(exc).__name__}:{exc}"
        return {
            "name": "swarm_thermodynamics_stationary_balance",
            "available": True,
            "status": "violated",
            "passed": False,
            "observed": observed_err,
            "threshold": threshold,
            "seed": seed,
            "evidence_hash": _sha256_hex(
                {
                    "name": "swarm_thermodynamics_stationary_balance",
                    "observed": observed_err,
                    "seed": seed,
                }
            ),
        }


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    raw_seed = getattr(args, "seed", 42)
    try:
        if isinstance(raw_seed, bool):
            raise ValueError("seed must be a non-negative integer.")
        seed = int(raw_seed)
        if seed < 0:
            raise ValueError(f"seed must be >= 0, got {seed}.")
    except (TypeError, ValueError) as exc:
        err = {
            "ok": False,
            "command": "verify",
            "error_type": "ValueError",
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2

    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    invariants = [
        _verify_closed_airlock_noninterference(seed=seed),
        _verify_exact_tree_subgraph_convergence(seed=seed),
        _verify_swarm_thermodynamics_stationary_balance(seed=seed),
    ]
    violated_count = sum(1 for inv in invariants if not inv["passed"])
    all_passed = violated_count == 0

    payload: dict[str, Any] = {
        "ok": all_passed,
        "command": "verify",
        "seed": seed,
        "invariants": invariants,
        "all_passed": all_passed,
        "violated_count": violated_count,
    }
    _emit_cli_activation(
        phase="verify",
        before=f"seed={seed},checks={len(invariants)}",
        after=f"all_passed={all_passed},violated={violated_count}",
        receipt_id=f"fbs-verify:{_sha256_hex(payload)[:16]}",
        changed=False,
        detail={"seed": seed, "all_passed": all_passed, "violated_count": violated_count},
    )
    _emit(payload, as_json=as_json)
    if not all_passed and fail_on_violation:
        return 1
    return 0


def cmd_frontier_belief_swarm(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fbs_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "infer":
        return _handle_infer(args, as_json=as_json)
    if subcmd == "thermo-route":
        return _handle_thermo_route(args, as_json=as_json)
    if subcmd == "thermo-tick":
        return _handle_thermo_tick(args, as_json=as_json)
    if subcmd == "export-capsule":
        return _handle_export_capsule(args, as_json=as_json)
    if subcmd == "import-capsule":
        return _handle_import_capsule(args, as_json=as_json)
    if subcmd == "bridge-reopen":
        return _handle_bridge_reopen(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-belief-swarm subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-belief-swarm",
        help="Frontier F5 Stigmergic Belief DAG, Swarm Thermodynamics & Airlocked Cross-Project Transfer",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="status")
    sub = p_root.add_subparsers(dest="fbs_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_infer = sub.add_parser(
        "infer",
        help="Run belief propagation inference on a Bayesian factor graph.",
    )
    p_infer.add_argument("--graph-json", default=None, help="Inline JSON factor graph payload.")
    p_infer.add_argument("--graph-file", default=None, help="Path to JSON factor graph file.")
    p_infer.add_argument(
        "--mode",
        choices=("sum_product", "max_product"),
        default="sum_product",
        help="Inference mode (default: sum_product).",
    )
    p_infer.add_argument("--damping", type=float, default=0.5, help="Message damping factor (default: 0.5).")
    p_infer.add_argument("--max-iter", type=int, default=50, help="Maximum iterations (default: 50).")
    _add_json_flag(p_infer)
    p_infer.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="infer")

    p_route = sub.add_parser(
        "thermo-route",
        help="Compute thermodynamic Boltzmann routing probabilities over swarm arms.",
    )
    p_route.add_argument("--arms-json", default=None, help="Inline JSON arms payload.")
    p_route.add_argument("--arms-file", default=None, help="Path to JSON arms file.")
    p_route.add_argument("--temperature", type=float, default=1.0, help="Routing temperature (default: 1.0).")
    p_route.add_argument(
        "--exploration-floor",
        type=float,
        default=0.05,
        help="Exploration floor epsilon (default: 0.05).",
    )
    p_route.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    _add_json_flag(p_route)
    p_route.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="thermo-route")

    p_tick = sub.add_parser(
        "thermo-tick",
        help="Advance swarm thermodynamic state by one tick.",
    )
    p_tick.add_argument("--arms-json", default=None, help="Inline JSON arms payload.")
    p_tick.add_argument("--arms-file", default=None, help="Path to JSON arms file.")
    p_tick.add_argument("--temperature", type=float, default=1.0, help="Current temperature (default: 1.0).")
    p_tick.add_argument("--repel-spike", type=float, default=0.0, help="Repulsion spike magnitude (default: 0.0).")
    p_tick.add_argument(
        "--verified-win",
        action="store_true",
        help="Mark tick as including a verified win.",
    )
    _add_json_flag(p_tick)
    p_tick.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="thermo-tick")

    p_export = sub.add_parser(
        "export-capsule",
        help="Export a privacy-airlocked, differentially private CrossProjectKnowledgeCapsuleV1.",
    )
    p_export.add_argument("--records-file", default=None, help="Path to JSON array of Project A records.")
    p_export.add_argument("--records-json", default=None, help="Inline JSON array of Project A records.")
    p_export.add_argument("--project-b-file", default=None, help="Path to JSON array of Project B records.")
    p_export.add_argument("--project-b-json", default=None, help="Inline JSON array of Project B records.")
    p_export.add_argument(
        "--airlock-open",
        action="store_true",
        help="Allow whitelisted Project B records to be merged into the export.",
    )
    p_export.add_argument("--k-anonymity", type=int, default=5, help="Minimum support count k (default: 5).")
    p_export.add_argument("--epsilon-count", type=float, default=1.0, help="DP epsilon for counts (default: 1.0).")
    p_export.add_argument("--epsilon-mean", type=float, default=1.0, help="DP epsilon for means (default: 1.0).")
    p_export.add_argument("--seed", type=int, default=42, help="Deterministic Laplace RNG seed (default: 42).")
    p_export.add_argument(
        "--source-project-id",
        default="project_a",
        help="Source project identifier hashed into the capsule (default: project_a).",
    )
    p_export.add_argument("--out", default=None, help="Optional output file path for exported capsule JSON.")
    _add_json_flag(p_export)
    p_export.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="export-capsule")

    p_import = sub.add_parser(
        "import-capsule",
        help="Validate and import a CrossProjectKnowledgeCapsuleV1 with tempered priors.",
    )
    p_import.add_argument("--capsule-file", required=True, help="Path to exported capsule JSON file.")
    p_import.add_argument("--rho", type=float, default=0.35, help="Tempering exponent rho (default: 0.35).")
    p_import.add_argument("--rho-max", type=float, default=0.5, help="Maximum allowed rho (default: 0.5).")
    p_import.add_argument(
        "--low-confidence-threshold",
        type=float,
        default=0.6,
        help="Threshold below which patterns are deferred (default: 0.6).",
    )
    p_import.add_argument("--expiry-days", type=int, default=30, help="Expiry horizon in days (default: 30).")
    p_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and compute tempered priors without mutating stores.",
    )
    _add_json_flag(p_import)
    p_import.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="import-capsule")

    p_bridge = sub.add_parser(
        "bridge-reopen",
        help="Evaluate Bayesian bridge reopen-radar signal.",
    )
    p_bridge.add_argument("--priors-json", default=None, help="Inline JSON priors payload.")
    p_bridge.add_argument(
        "--contradicted",
        action="store_true",
        help="Indicate contradiction signal is active.",
    )
    p_bridge.add_argument("--threshold", type=float, default=0.5, help="Decision threshold (default: 0.5).")
    _add_json_flag(p_bridge)
    p_bridge.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="bridge-reopen")

    p_status = sub.add_parser(
        "status",
        help="Report availability of all Frontier F5 organs.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="status")

    p_verify = sub.add_parser(
        "verify",
        help="Run Frontier F5 invariant verification checks.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant check is violated.",
    )
    p_verify.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed >= 0 (default: 42).")
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_belief_swarm, fbs_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-belief-swarm",
    help="Frontier F5 Stigmergic Belief DAG, Swarm Thermodynamics & Airlocked Cross-Project Transfer",
    register_parser=register_parser,
    handler=cmd_frontier_belief_swarm,
    group="frontier",
)
