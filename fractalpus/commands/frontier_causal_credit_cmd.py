"""Cellular CLI command: ``fractalpus frontier-causal-credit``.

Provides lazy-loaded CLI access to the Frontier F7 organs:
- ``fractalpus.belief_dag.causal_intervention_engine``
- ``fractalpus.consolidation.counterfactual_shapley_credit``

CRITICAL: Both F7 organ modules are imported lazily inside handlers and helpers
so CLI startup stays fast and unaffected when optional sibling modules are
absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_causal_credit_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_CAUSAL = "fractalpus.belief_dag.causal_intervention_engine"
_MOD_SHAPLEY = "fractalpus.consolidation.counterfactual_shapley_credit"

_ORGAN_MODULES: dict[str, str] = {
    "causal_intervention_engine": _MOD_CAUSAL,
    "counterfactual_shapley_credit": _MOD_SHAPLEY,
}

_REQUIRED_BELIEF_DAG_EXPORTS: tuple[str, ...] = (
    "ATEReceipt",
    "CausalDAGModel",
    "CausalEdge",
    "CausalNode",
    "CounterfactualReceipt",
    "EVOIReceipt",
    "InterventionReceipt",
    "build_canonical_counterfactual_scm",
    "build_simpsons_paradox_dag",
)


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
        "activation_mechanism": f"cli:fractalpus frontier-causal-credit {phase}",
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
    prefix: str = "frontier-causal-credit",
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
        "error": f"Optional F7 organ module not installed: {module_path}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={module_path}",
        after="available=false",
        receipt_id=f"fcc-{command}-unavailable",
        changed=False,
        detail={"module": module_path, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _validate_int_arg(value: Any, *, name: str, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}.")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}.")
    return value


def _validate_non_negative_finite_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number >= 0.0, got {value!r}.")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0.0, got {value!r}.")
    return result


def _parse_int_state_map(raw_json: str | None, *, label: str, required: bool) -> dict[str, int]:
    if raw_json is None:
        if required:
            raise ValueError(f"{label} is required.")
        return {}
    data = _load_json_source(raw_json, None, label=label, default=None)
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object mapping variable name to integer state.")
    out: dict[str, int] = {}
    for key, val in data.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{label} keys must be non-empty strings, got {key!r}.")
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"{label}[{key!r}] must be an integer state (not bool), got {val!r}.")
        out[key] = val
    return out


def _load_causal_model(
    mod: Any,
    args: argparse.Namespace,
    *,
    allowed_demos: tuple[str, ...],
) -> Any:
    model_json = getattr(args, "model_json", None)
    model_file = getattr(args, "model_file", None)
    demo = getattr(args, "demo", None)

    has_model = model_json is not None or model_file is not None
    if demo is not None and has_model:
        raise ValueError("Cannot combine --demo with --model-json or --model-file.")

    if has_model:
        model_data = _load_json_source(model_json, model_file, label="model", default=None)
        if not isinstance(model_data, dict):
            raise ValueError("model must be a JSON object matching CausalDAGModel schema.")
        return mod.CausalDAGModel.from_dict(model_data)

    if demo is not None:
        if demo not in allowed_demos:
            raise ValueError(
                f"Unsupported --demo value {demo!r}; allowed: {', '.join(allowed_demos)}."
            )
        if demo == "simpsons":
            model, _ = mod.build_simpsons_paradox_dag()
            return model
        if demo == "counterfactual":
            model, _ = mod.build_canonical_counterfactual_scm()
            return model

    raise ValueError(
        "Provide --model-json, --model-file, or --demo "
        f"({', '.join(allowed_demos)})."
    )


def _load_steps_and_oracle(
    mod: Any,
    args: argparse.Namespace,
) -> tuple[Any, Any]:
    steps_json = getattr(args, "steps_json", None)
    steps_file = getattr(args, "steps_file", None)
    oracle_json = getattr(args, "oracle_json", None)
    oracle_file = getattr(args, "oracle_file", None)

    if steps_json is None and steps_file is None:
        raise ValueError("Provide either --steps-json or --steps-file.")
    if oracle_json is None and oracle_file is None:
        raise ValueError("Provide either --oracle-json or --oracle-file.")

    steps_data = _load_json_source(steps_json, steps_file, label="steps", default=None)
    if isinstance(steps_data, dict):
        if "steps" not in steps_data or not isinstance(steps_data["steps"], list):
            raise ValueError("steps JSON object must contain a 'steps' array.")
        raw_steps = steps_data["steps"]
    elif isinstance(steps_data, list):
        raw_steps = steps_data
    else:
        raise ValueError("steps must be a JSON array or an object with a 'steps' array.")

    if not raw_steps:
        raise ValueError("steps must be non-empty.")

    parsed_steps = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ValueError(f"steps[{idx}] must be a JSON object.")
        if "step_id" not in item or "organ_id" not in item:
            raise ValueError(f"steps[{idx}] must include 'step_id' and 'organ_id'.")
        parsed_steps.append(mod.ExecutionStep.from_dict(item))
    dag = mod.WorkflowExecutionDAG(parsed_steps)

    oracle_data = _load_json_source(oracle_json, oracle_file, label="oracle", default=None)
    if not isinstance(oracle_data, dict):
        raise ValueError("oracle must be a JSON object mapping coalition keys to numbers.")

    cleaned_oracle: dict[str, float] = {}
    for k, v in oracle_data.items():
        if not isinstance(k, str):
            raise ValueError(f"oracle key must be a string, got {k!r}.")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"oracle[{k!r}] must be a finite number, got {v!r}.")
        fv = float(v)
        if not math.isfinite(fv):
            raise ValueError(f"oracle[{k!r}] must be finite, got {v!r}.")
        cleaned_oracle[k] = fv

    oracle = mod.value_oracle_from_table(cleaned_oracle)
    return dag, oracle


def _handle_do_intervene(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _unavailable_response(
            command="do-intervene", module_path=_MOD_CAUSAL, as_json=as_json
        )

    try:
        model = _load_causal_model(mod, args, allowed_demos=("simpsons",))
        target = str(getattr(args, "target", "")).strip()
        if not target:
            raise ValueError("--target must be a non-empty variable name.")
        do_map = _parse_int_state_map(getattr(args, "do_json", None), label="do", required=True)
        ev_map = _parse_int_state_map(
            getattr(args, "evidence_json", None), label="evidence", required=False
        )
        receipt = model.interventional_distribution(
            target,
            do=do_map,
            evidence=ev_map if ev_map else None,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "do-intervene",
            "result": receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="do-intervene",
            before=f"target={target},do={do_map}",
            after=f"ev={receipt.expected_value:.6f}",
            receipt_id=f"fcc-do:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"target": target, "method": receipt.inference_method},
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "do-intervene",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "do-intervene",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_ate(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _unavailable_response(
            command="ate", module_path=_MOD_CAUSAL, as_json=as_json
        )

    try:
        model = _load_causal_model(mod, args, allowed_demos=("simpsons",))
        treatment = str(getattr(args, "treatment", "")).strip()
        outcome = str(getattr(args, "outcome", "")).strip()
        if not treatment or not outcome:
            raise ValueError("--treatment and --outcome must be non-empty variable names.")
        treat_state = _validate_int_arg(
            getattr(args, "treat_state", 1), name="treat_state", min_value=0
        )
        control_state = _validate_int_arg(
            getattr(args, "control_state", 0), name="control_state", min_value=0
        )
        receipt = model.average_treatment_effect(
            treatment,
            outcome,
            treat_state=treat_state,
            control_state=control_state,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "ate",
            "result": receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="ate",
            before=f"{treatment}->{outcome}",
            after=f"ate={receipt.ate:.6f}",
            receipt_id=f"fcc-ate:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"treatment": treatment, "outcome": outcome, "ate": receipt.ate},
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "ate",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "ate",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_counterfactual(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _unavailable_response(
            command="counterfactual", module_path=_MOD_CAUSAL, as_json=as_json
        )

    try:
        model = _load_causal_model(
            mod, args, allowed_demos=("simpsons", "counterfactual")
        )
        outcome = str(getattr(args, "outcome", "")).strip()
        if not outcome:
            raise ValueError("--outcome must be a non-empty variable name.")
        do_map = _parse_int_state_map(getattr(args, "do_json", None), label="do", required=True)
        ev_map = _parse_int_state_map(
            getattr(args, "evidence_json", None), label="evidence", required=True
        )
        receipt = model.counterfactual_query(outcome, do=do_map, evidence=ev_map)
        payload: dict[str, Any] = {
            "ok": True,
            "command": "counterfactual",
            "result": receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="counterfactual",
            before=f"outcome={outcome},do={do_map},ev={ev_map}",
            after=f"method={receipt.method}",
            receipt_id=f"fcc-cf:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={"outcome": outcome, "method": receipt.method},
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "counterfactual",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "counterfactual",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_shapley_credit(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_SHAPLEY)
    if mod is None:
        return _unavailable_response(
            command="shapley-credit", module_path=_MOD_SHAPLEY, as_json=as_json
        )

    try:
        seed = _validate_int_arg(getattr(args, "seed", 42), name="seed", min_value=0)
        num_pairs = _validate_int_arg(
            getattr(args, "num_pairs", 256), name="num_pairs", min_value=1
        )
        cost_weight_ms = _validate_non_negative_finite_float(
            getattr(args, "cost_weight_ms", 0.0), name="cost_weight_ms"
        )
        cost_weight_usd = _validate_non_negative_finite_float(
            getattr(args, "cost_weight_usd", 0.0), name="cost_weight_usd"
        )
        cascade_dependencies = bool(getattr(args, "cascade_dependencies", False))

        dag, oracle = _load_steps_and_oracle(mod, args)
        receipt = mod.compute_interventional_shapley(
            dag,
            oracle,
            num_pairs=num_pairs,
            seed=seed,
            cost_weight_ms=cost_weight_ms,
            cost_weight_usd=cost_weight_usd,
            cascade_dependencies=cascade_dependencies,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "shapley-credit",
            "result": receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="shapley-credit",
            before=f"steps={receipt.num_steps},seed={seed}",
            after=f"method={receipt.method},gap={receipt.efficiency_gap:.3e}",
            receipt_id=f"fcc-shapley:{_sha256_hex(payload)[:16]}",
            changed=True,
            detail={
                "num_steps": receipt.num_steps,
                "method": receipt.method,
                "seed": seed,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "shapley-credit",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "shapley-credit",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_skip_candidates(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_SHAPLEY)
    if mod is None:
        return _unavailable_response(
            command="skip-candidates", module_path=_MOD_SHAPLEY, as_json=as_json
        )

    try:
        seed = _validate_int_arg(getattr(args, "seed", 42), name="seed", min_value=0)
        num_pairs = _validate_int_arg(
            getattr(args, "num_pairs", 256), name="num_pairs", min_value=1
        )
        cost_weight_ms = _validate_non_negative_finite_float(
            getattr(args, "cost_weight_ms", 0.0), name="cost_weight_ms"
        )
        cost_weight_usd = _validate_non_negative_finite_float(
            getattr(args, "cost_weight_usd", 0.0), name="cost_weight_usd"
        )
        inflation_threshold = _validate_non_negative_finite_float(
            getattr(args, "inflation_threshold", 0.15), name="inflation_threshold"
        )

        dag, oracle = _load_steps_and_oracle(mod, args)

        obs_json = getattr(args, "observations_json", None)
        obs_file = getattr(args, "observations_file", None)
        observations: list[dict[str, Any]] | None = None
        if obs_json is not None or obs_file is not None:
            obs_data = _load_json_source(
                obs_json, obs_file, label="observations", default=None
            )
            if not isinstance(obs_data, list):
                raise ValueError("observations must be a JSON array of objects.")
            for idx, item in enumerate(obs_data):
                if not isinstance(item, dict) or "outcome" not in item:
                    raise ValueError(
                        f"observations[{idx}] must be a JSON object with an 'outcome' field."
                    )
            observations = obs_data

        shapley_receipt = mod.compute_interventional_shapley(
            dag,
            oracle,
            num_pairs=num_pairs,
            seed=seed,
            cost_weight_ms=cost_weight_ms,
            cost_weight_usd=cost_weight_usd,
        )
        skip_report = mod.recommend_skip_candidates(
            shapley_receipt,
            dag,
            emit_receipt=False,
        )
        themis_receipt = (
            mod.audit_themis_consistency(
                shapley_receipt,
                observations,
                inflation_threshold=inflation_threshold,
            )
            if observations is not None
            else None
        )

        payload: dict[str, Any] = {
            "ok": True,
            "command": "skip-candidates",
            "shapley": shapley_receipt.to_dict(),
            "skip_report": skip_report.to_dict(),
            "themis_audit": None if themis_receipt is None else themis_receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="skip-candidates",
            before=f"steps={shapley_receipt.num_steps},seed={seed}",
            after=f"skip_count={len(skip_report.skip_candidates)}",
            receipt_id=f"fcc-skip:{_sha256_hex(payload)[:16]}",
            changed=bool(skip_report.skip_candidates),
            detail={
                "skip_count": len(skip_report.skip_candidates),
                "themis_ran": themis_receipt is not None,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        err = {
            "ok": False,
            "command": "skip-candidates",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "skip-candidates",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_status(*, as_json: bool) -> int:
    organs = {key: _check_organ_spec(mod_path) for key, mod_path in _ORGAN_MODULES.items()}
    available_count = sum(1 for info in organs.values() if info["available"])

    missing_exports: list[str] = []
    try:
        belief_dag_pkg = importlib.import_module("fractalpus.belief_dag")
        exported = set(getattr(belief_dag_pkg, "__all__", ()))
        for name in _REQUIRED_BELIEF_DAG_EXPORTS:
            if name not in exported or not hasattr(belief_dag_pkg, name):
                missing_exports.append(name)
    except Exception:
        missing_exports = list(_REQUIRED_BELIEF_DAG_EXPORTS)

    exports_present = len(missing_exports) == 0
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organs": organs,
        "belief_dag_exports_present": exports_present,
        "missing_exports": missing_exports,
        "available_count": available_count,
        "total_organs": len(organs),
    }
    _emit_cli_activation(
        phase="status",
        before=f"total={len(organs)}",
        after=f"available={available_count},exports_ok={exports_present}",
        receipt_id=f"fcc-status:{available_count}/{len(organs)}",
        changed=False,
        detail={
            "available_count": available_count,
            "total_organs": len(organs),
            "belief_dag_exports_present": exports_present,
        },
    )
    _emit(payload, as_json=as_json)
    return 0


def _make_invariant_result(
    *,
    name: str,
    available: bool,
    passed: bool,
    observed: dict[str, Any] | str,
    threshold: str,
    seed: int,
) -> dict[str, Any]:
    status = "passed" if passed else "violated"
    return {
        "name": name,
        "available": available,
        "status": status,
        "passed": passed,
        "observed": observed,
        "threshold": threshold,
        "seed": seed,
        "evidence_hash": _sha256_hex(
            {
                "name": name,
                "status": status,
                "observed": observed,
                "seed": seed,
            }
        ),
    }


def _verify_simpsons_paradox_confounder_defeat(*, seed: int) -> dict[str, Any]:
    name = "simpsons_paradox_confounder_defeat"
    threshold = "|do_err|<=1e-6,|do-obs|>1e-3,ate>0,obs_diff<0"
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _make_invariant_result(
            name=name,
            available=False,
            passed=False,
            observed="module_not_installed",
            threshold=threshold,
            seed=seed,
        )
    try:
        dag, truth = mod.build_simpsons_paradox_dag()
        do_receipt = dag.interventional_distribution("Y", do={"X": 1})
        obs_dist = dag.observational_distribution("Y", evidence={"X": 1})
        ate_receipt = dag.average_treatment_effect("X", "Y")

        p_do = float(do_receipt.distribution[1])
        p_obs = float(obs_dist[1])
        do_err = abs(p_do - float(truth["p_y1_do_x1"]))
        do_obs_gap = abs(p_do - p_obs)
        ate_val = float(ate_receipt.ate)
        obs_diff = (
            float(ate_receipt.observational_diff)
            if ate_receipt.observational_diff is not None
            else 0.0
        )

        passed = (
            do_err <= 1e-6
            and do_obs_gap > 1e-3
            and ate_val > 0.0
            and obs_diff < 0.0
        )
        return _make_invariant_result(
            name=name,
            available=True,
            passed=passed,
            observed={
                "p_y1_do_x1": p_do,
                "p_y1_given_x1": p_obs,
                "truth_p_y1_do_x1": truth["p_y1_do_x1"],
                "do_err": do_err,
                "do_obs_gap": do_obs_gap,
                "ate": ate_val,
                "obs_diff": obs_diff,
            },
            threshold=threshold,
            seed=seed,
        )
    except Exception as exc:
        return _make_invariant_result(
            name=name,
            available=True,
            passed=False,
            observed=f"error:{type(exc).__name__}:{exc}",
            threshold=threshold,
            seed=seed,
        )


def _verify_exact_pearl_counterfactual_abduction(*, seed: int) -> dict[str, Any]:
    name = "exact_pearl_counterfactual_abduction"
    threshold = "|cf_err|<=1e-6,|u_y_err|<=1e-6"
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _make_invariant_result(
            name=name,
            available=False,
            passed=False,
            observed="module_not_installed",
            threshold=threshold,
            seed=seed,
        )
    try:
        scm, truth = mod.build_canonical_counterfactual_scm()
        cf_receipt = scm.counterfactual_query(
            "Y",
            do={"X": 0},
            evidence={"X": 1, "Y": 1},
        )
        p_cf = float(cf_receipt.distribution[1])
        cf_err = abs(p_cf - float(truth["p_cf_y1_do_x0_given_x1_y1"]))

        u_y = cf_receipt.abduced_exogenous_posteriors.get("U_Y", [])
        u_y_expected = [
            float(truth["p_u_y_0_abduced"]),
            float(truth["p_u_y_1_abduced"]),
            float(truth["p_u_y_2_abduced"]),
        ]
        u_y_err = (
            max(abs(float(a) - b) for a, b in zip(u_y, u_y_expected))
            if len(u_y) == len(u_y_expected)
            else math.inf
        )
        passed = cf_err <= 1e-6 and u_y_err <= 1e-6
        return _make_invariant_result(
            name=name,
            available=True,
            passed=passed,
            observed={
                "p_cf_y1_do_x0_given_x1_y1": p_cf,
                "truth_p_cf": truth["p_cf_y1_do_x0_given_x1_y1"],
                "cf_err": cf_err,
                "abduced_U_Y": u_y,
                "u_y_err": u_y_err,
            },
            threshold=threshold,
            seed=seed,
        )
    except Exception as exc:
        return _make_invariant_result(
            name=name,
            available=True,
            passed=False,
            observed=f"error:{type(exc).__name__}:{exc}",
            threshold=threshold,
            seed=seed,
        )


def _verify_evoi_causal_decision_selection(*, seed: int) -> dict[str, Any]:
    name = "evoi_causal_decision_selection"
    threshold = "best_state==1,|best_eu-truth|<=1e-6,voi>0"
    mod = _lazy_import_module(_MOD_CAUSAL)
    if mod is None:
        return _make_invariant_result(
            name=name,
            available=False,
            passed=False,
            observed="module_not_installed",
            threshold=threshold,
            seed=seed,
        )
    try:
        dag, truth = mod.build_simpsons_paradox_dag()
        evoi_receipt = dag.expected_value_of_intervention(
            "X",
            utility_fn=[0.0, 1.0],
            target_var="Y",
        )
        eu_err = abs(
            float(evoi_receipt.best_expected_utility) - float(truth["p_y1_do_x1"])
        )
        voi = float(evoi_receipt.value_of_intervention)
        passed = (
            evoi_receipt.best_state == 1
            and eu_err <= 1e-6
            and voi > 0.0
        )
        return _make_invariant_result(
            name=name,
            available=True,
            passed=passed,
            observed={
                "best_state": evoi_receipt.best_state,
                "best_expected_utility": evoi_receipt.best_expected_utility,
                "baseline_expected_utility": evoi_receipt.baseline_expected_utility,
                "value_of_intervention": voi,
                "eu_err": eu_err,
            },
            threshold=threshold,
            seed=seed,
        )
    except Exception as exc:
        return _make_invariant_result(
            name=name,
            available=True,
            passed=False,
            observed=f"error:{type(exc).__name__}:{exc}",
            threshold=threshold,
            seed=seed,
        )


def _verify_shapley_axioms_mc_and_themis(*, seed: int) -> dict[str, Any]:
    name = "shapley_axioms_mc_and_themis"
    threshold = "null<=1e-9,eff<=1e-9,sym<=1e-9,mc_within_ci_or_0.1,bystander_flagged"
    mod = _lazy_import_module(_MOD_SHAPLEY)
    if mod is None:
        return _make_invariant_result(
            name=name,
            available=False,
            passed=False,
            observed="module_not_installed",
            threshold=threshold,
            seed=seed,
        )
    try:
        dag, oracle, observations = mod.build_canonical_skip_workflow()
        exact = mod.exact_interventional_shapley(dag, oracle)
        null_err = abs(exact.attributions["redundant_bystander"].shapley_value)
        eff_err = float(exact.efficiency_gap)
        sym_err = abs(
            exact.attributions["helper_a"].shapley_value
            - exact.attributions["helper_b"].shapley_value
        )

        mc = mod.amortized_antithetic_shapley(dag, oracle, num_pairs=512, seed=seed)
        mc_diffs: dict[str, float] = {}
        mc_all_ok = True
        for sid, ex_attr in exact.attributions.items():
            mc_attr = mc.attributions[sid]
            diff = abs(mc_attr.shapley_value - ex_attr.shapley_value)
            mc_diffs[sid] = diff
            in_ci = mc_attr.ci_low - 1e-9 <= ex_attr.shapley_value <= mc_attr.ci_high + 1e-9
            if not (in_ci or diff <= 0.1):
                mc_all_ok = False

        themis = mod.audit_themis_consistency(exact, observations)
        bystander_flagged = "redundant_bystander" in themis.flagged_bystanders

        passed = (
            null_err <= 1e-9
            and eff_err <= 1e-9
            and sym_err <= 1e-9
            and mc_all_ok
            and bystander_flagged
        )
        return _make_invariant_result(
            name=name,
            available=True,
            passed=passed,
            observed={
                "null_player_err": null_err,
                "efficiency_gap": eff_err,
                "symmetry_err": sym_err,
                "mc_max_diff": max(mc_diffs.values()) if mc_diffs else 0.0,
                "mc_all_ok": mc_all_ok,
                "flagged_bystanders": list(themis.flagged_bystanders),
            },
            threshold=threshold,
            seed=seed,
        )
    except Exception as exc:
        return _make_invariant_result(
            name=name,
            available=True,
            passed=False,
            observed=f"error:{type(exc).__name__}:{exc}",
            threshold=threshold,
            seed=seed,
        )


def _verify_learning_what_to_skip_safety(*, seed: int) -> dict[str, Any]:
    name = "learning_what_to_skip_safety"
    threshold = "skip_contains_bystander_and_harmful,bottleneck_protected,no_pos_phi_skipped"
    mod = _lazy_import_module(_MOD_SHAPLEY)
    if mod is None:
        return _make_invariant_result(
            name=name,
            available=False,
            passed=False,
            observed="module_not_installed",
            threshold=threshold,
            seed=seed,
        )
    try:
        dag, oracle, _ = mod.build_canonical_skip_workflow()
        exact = mod.exact_interventional_shapley(dag, oracle)
        report = mod.recommend_skip_candidates(exact, dag, emit_receipt=False)

        skip_ids = {cand.step_id for cand in report.skip_candidates}
        protected = set(report.protected_bottlenecks)
        pos_skipped = sorted(
            sid for sid in skip_ids if exact.attributions[sid].shapley_value > 1e-9
        )
        passed = (
            "redundant_bystander" in skip_ids
            and "harmful_step" in skip_ids
            and "causal_bottleneck" in protected
            and len(pos_skipped) == 0
        )
        return _make_invariant_result(
            name=name,
            available=True,
            passed=passed,
            observed={
                "skip_ids": sorted(skip_ids),
                "protected_bottlenecks": sorted(protected),
                "positive_phi_skipped": pos_skipped,
            },
            threshold=threshold,
            seed=seed,
        )
    except Exception as exc:
        return _make_invariant_result(
            name=name,
            available=True,
            passed=False,
            observed=f"error:{type(exc).__name__}:{exc}",
            threshold=threshold,
            seed=seed,
        )


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    raw_seed = getattr(args, "seed", 42)
    try:
        seed = _validate_int_arg(raw_seed, name="seed", min_value=0)
    except ValueError as exc:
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
        _verify_simpsons_paradox_confounder_defeat(seed=seed),
        _verify_exact_pearl_counterfactual_abduction(seed=seed),
        _verify_evoi_causal_decision_selection(seed=seed),
        _verify_shapley_axioms_mc_and_themis(seed=seed),
        _verify_learning_what_to_skip_safety(seed=seed),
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
        receipt_id=f"fcc-verify:{_sha256_hex(payload)[:16]}",
        changed=False,
        detail={"seed": seed, "all_passed": all_passed, "violated_count": violated_count},
    )
    _emit(payload, as_json=as_json)
    if not all_passed and fail_on_violation:
        return 1
    return 0


def cmd_frontier_causal_credit(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fcc_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "do-intervene":
        return _handle_do_intervene(args, as_json=as_json)
    if subcmd == "ate":
        return _handle_ate(args, as_json=as_json)
    if subcmd == "counterfactual":
        return _handle_counterfactual(args, as_json=as_json)
    if subcmd == "shapley-credit":
        return _handle_shapley_credit(args, as_json=as_json)
    if subcmd == "skip-candidates":
        return _handle_skip_candidates(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-causal-credit subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-causal-credit",
        help="Frontier F7 Pearl do-calculus causal intervention engine, counterfactual Shapley credit & THEMIS auditing",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="status")
    sub = p_root.add_subparsers(dest="fcc_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_do = sub.add_parser(
        "do-intervene",
        help="Compute interventional distribution P(target | do(X=x), evidence).",
    )
    p_do.add_argument("--model-json", default=None, help="Inline JSON CausalDAGModel payload.")
    p_do.add_argument("--model-file", default=None, help="Path to JSON CausalDAGModel file.")
    p_do.add_argument(
        "--demo",
        choices=("simpsons",),
        default=None,
        help="Use built-in demo causal model instead of --model-json/--model-file.",
    )
    p_do.add_argument("--target", required=True, help="Target variable name.")
    p_do.add_argument(
        "--do-json",
        required=True,
        help="JSON object mapping intervened variable names to integer states.",
    )
    p_do.add_argument(
        "--evidence-json",
        default=None,
        help="Optional JSON object mapping observed variable names to integer states.",
    )
    _add_json_flag(p_do)
    p_do.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="do-intervene")

    p_ate = sub.add_parser(
        "ate",
        help="Compute Average Treatment Effect E[Y | do(T=treat)] - E[Y | do(T=control)].",
    )
    p_ate.add_argument("--model-json", default=None, help="Inline JSON CausalDAGModel payload.")
    p_ate.add_argument("--model-file", default=None, help="Path to JSON CausalDAGModel file.")
    p_ate.add_argument(
        "--demo",
        choices=("simpsons",),
        default=None,
        help="Use built-in demo causal model instead of --model-json/--model-file.",
    )
    p_ate.add_argument("--treatment", required=True, help="Treatment variable name.")
    p_ate.add_argument("--outcome", required=True, help="Outcome variable name.")
    p_ate.add_argument("--treat-state", type=int, default=1, help="Treatment state (default: 1).")
    p_ate.add_argument("--control-state", type=int, default=0, help="Control state (default: 0).")
    _add_json_flag(p_ate)
    p_ate.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="ate")

    p_cf = sub.add_parser(
        "counterfactual",
        help="Compute exact Pearl 3-step counterfactual query P(Y_{do} | evidence).",
    )
    p_cf.add_argument("--model-json", default=None, help="Inline JSON CausalDAGModel payload.")
    p_cf.add_argument("--model-file", default=None, help="Path to JSON CausalDAGModel file.")
    p_cf.add_argument(
        "--demo",
        choices=("simpsons", "counterfactual"),
        default=None,
        help="Use built-in demo causal model instead of --model-json/--model-file.",
    )
    p_cf.add_argument("--outcome", required=True, help="Outcome variable name.")
    p_cf.add_argument(
        "--do-json",
        required=True,
        help="JSON object mapping intervened variable names to integer states.",
    )
    p_cf.add_argument(
        "--evidence-json",
        required=True,
        help="JSON object mapping observed variable names to integer states.",
    )
    _add_json_flag(p_cf)
    p_cf.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="counterfactual")

    p_shapley = sub.add_parser(
        "shapley-credit",
        help="Compute exact or stratified-antithetic MC interventional Shapley credit.",
    )
    p_shapley.add_argument("--steps-json", default=None, help="Inline JSON workflow steps payload.")
    p_shapley.add_argument("--steps-file", default=None, help="Path to JSON workflow steps file.")
    p_shapley.add_argument("--oracle-json", default=None, help="Inline JSON coalition value table.")
    p_shapley.add_argument("--oracle-file", default=None, help="Path to JSON coalition value table.")
    p_shapley.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    p_shapley.add_argument(
        "--num-pairs",
        type=int,
        default=256,
        help="Number of antithetic permutation pairs for MC mode (default: 256).",
    )
    p_shapley.add_argument(
        "--cost-weight-ms",
        type=float,
        default=0.0,
        help="Penalty weight per millisecond of step cost (default: 0.0).",
    )
    p_shapley.add_argument(
        "--cost-weight-usd",
        type=float,
        default=0.0,
        help="Penalty weight per USD of step cost (default: 0.0).",
    )
    p_shapley.add_argument(
        "--cascade-dependencies",
        action="store_true",
        help="Deactivate steps whose transitive dependencies are absent from a coalition.",
    )
    _add_json_flag(p_shapley)
    p_shapley.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="shapley-credit")

    p_skip = sub.add_parser(
        "skip-candidates",
        help="Recommend safe-to-skip steps with optional THEMIS consistency auditing.",
    )
    p_skip.add_argument("--steps-json", default=None, help="Inline JSON workflow steps payload.")
    p_skip.add_argument("--steps-file", default=None, help="Path to JSON workflow steps file.")
    p_skip.add_argument("--oracle-json", default=None, help="Inline JSON coalition value table.")
    p_skip.add_argument("--oracle-file", default=None, help="Path to JSON coalition value table.")
    p_skip.add_argument(
        "--observations-json",
        default=None,
        help="Optional inline JSON array of observational outcomes for THEMIS audit.",
    )
    p_skip.add_argument(
        "--observations-file",
        default=None,
        help="Optional path to JSON array of observational outcomes for THEMIS audit.",
    )
    p_skip.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    p_skip.add_argument(
        "--num-pairs",
        type=int,
        default=256,
        help="Number of antithetic permutation pairs for MC mode (default: 256).",
    )
    p_skip.add_argument(
        "--cost-weight-ms",
        type=float,
        default=0.0,
        help="Penalty weight per millisecond of step cost (default: 0.0).",
    )
    p_skip.add_argument(
        "--cost-weight-usd",
        type=float,
        default=0.0,
        help="Penalty weight per USD of step cost (default: 0.0).",
    )
    p_skip.add_argument(
        "--inflation-threshold",
        type=float,
        default=0.15,
        help="Confounding gap threshold for THEMIS bystander inflation flag (default: 0.15).",
    )
    _add_json_flag(p_skip)
    p_skip.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="skip-candidates")

    p_status = sub.add_parser(
        "status",
        help="Report availability of all Frontier F7 organs and belief_dag exports.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="status")

    p_verify = sub.add_parser(
        "verify",
        help="Run Frontier F7 live numerical invariant verification checks.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant check is violated.",
    )
    p_verify.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed >= 0 (default: 42).")
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_causal_credit, fcc_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-causal-credit",
    help="Frontier F7 Pearl do-calculus causal intervention engine, counterfactual Shapley credit & THEMIS auditing",
    register_parser=register_parser,
    handler=cmd_frontier_causal_credit,
    group="frontier",
)
