"""Cellular CLI command: ``fractalpus frontier-quorum``.

Provides lazy-loaded CLI access to the Frontier F10 organs:
- ``fractalpus.epistemic_calibration.conformal_quorum_fusion``
- ``fractalpus.voi_planner.budgeted_multi_horizon_voi``

All F10 organ modules are imported lazily inside handlers and helpers so CLI
startup stays fast and unaffected when optional sibling modules are absent.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib
import importlib.util
import inspect
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_quorum_fusion_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_QUORUM_FUSION = "fractalpus.epistemic_calibration.conformal_quorum_fusion"
_MOD_MULTI_HORIZON_VOI = "fractalpus.voi_planner.budgeted_multi_horizon_voi"

_ORGAN_MODULES: dict[str, str] = {
    "conformal_quorum_fusion": _MOD_QUORUM_FUSION,
    "budgeted_multi_horizon_voi": _MOD_MULTI_HORIZON_VOI,
}

_SUBCOMMANDS: list[str] = ["fuse", "plan-horizon", "verify", "status"]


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
        "activation_mechanism": f"cli:fractalpus frontier-quorum {phase}",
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
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(json.dumps(payload, sort_keys=True, default=str))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-quorum",
) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"{prefix} error ({err_type}): {err_msg}", file=sys.stderr)


def _sha256_hex(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _to_serializable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_serializable(obj.to_dict())
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _to_serializable(dataclasses.asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _to_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_serializable(item) for item in obj]
    return obj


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


def _load_json_or_path(raw: str | None, *, label: str) -> Any:
    if raw is None:
        return None
    candidate = Path(raw)
    try:
        is_file = candidate.is_file()
    except OSError:
        is_file = False
    if is_file:
        try:
            return json.loads(candidate.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {label} file {candidate}: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {label}: {exc}") from exc


def _call_with_supported_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
    sig = inspect.signature(fn)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_var_kw:
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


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
        "error": f"Optional F10 organ module not installed: {module_path}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={module_path}",
        after="available=false",
        receipt_id=f"fq-{command}-unavailable",
        changed=False,
        detail={"module": module_path, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _build_demo_fusion_inputs(mod: Any, *, stratum: str) -> tuple[list[Any], list[Any]]:
    calibration_cls = mod.CalibrationSample
    observation_cls = mod.VerifierObservation

    raw_samples = [
        {
            "verifier_probs": {
                "clone_01": 0.92,
                "clone_02": 0.91,
                "clone_03": 0.93,
                "independent_adv": 0.86,
            },
            "outcome": 1,
            "stratum": stratum,
        },
        {
            "verifier_probs": {
                "clone_01": 0.84,
                "clone_02": 0.83,
                "clone_03": 0.85,
                "independent_adv": 0.22,
            },
            "outcome": 0,
            "stratum": stratum,
        },
        {
            "verifier_probs": {
                "clone_01": 0.14,
                "clone_02": 0.15,
                "clone_03": 0.13,
                "independent_adv": 0.18,
            },
            "outcome": 0,
            "stratum": stratum,
        },
        {
            "verifier_probs": {
                "clone_01": 0.20,
                "clone_02": 0.19,
                "clone_03": 0.21,
                "independent_adv": 0.82,
            },
            "outcome": 1,
            "stratum": stratum,
        },
        {
            "verifier_probs": {
                "clone_01": 0.88,
                "clone_02": 0.87,
                "clone_03": 0.89,
                "independent_adv": 0.90,
            },
            "outcome": 1,
            "stratum": stratum,
        },
        {
            "verifier_probs": {
                "clone_01": 0.18,
                "clone_02": 0.17,
                "clone_03": 0.19,
                "independent_adv": 0.12,
            },
            "outcome": 0,
            "stratum": stratum,
        },
    ]
    raw_observations = [
        {"verifier_id": "clone_01", "probability": 0.92, "stratum": stratum},
        {"verifier_id": "clone_02", "probability": 0.91, "stratum": stratum},
        {"verifier_id": "clone_03", "probability": 0.93, "stratum": stratum},
        {"verifier_id": "independent_adv", "probability": 0.15, "stratum": stratum},
    ]

    cal_samples = [calibration_cls(**item) for item in raw_samples]
    observations = [observation_cls(**item) for item in raw_observations]
    return cal_samples, observations


def _unpack_scenario(scenario: Any) -> tuple[Any, list[Any], list[Any], float]:
    if isinstance(scenario, dict):
        prior = scenario.get("prior")
        actions = list(scenario.get("actions", []))
        probes = list(scenario.get("probes", []))
        budget = float(scenario.get("budget", 0.0))
        return prior, actions, probes, budget
    if isinstance(scenario, tuple) and len(scenario) == 4:
        return scenario[0], list(scenario[1]), list(scenario[2]), float(scenario[3])
    if all(hasattr(scenario, attr) for attr in ("prior", "actions", "probes", "budget")):
        return (
            getattr(scenario, "prior"),
            list(getattr(scenario, "actions")),
            list(getattr(scenario, "probes")),
            float(getattr(scenario, "budget")),
        )
    raise ValueError("Unsupported canonical scenario structure returned by budget planner.")


def _extract_receipt_metric(receipt_dict: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = receipt_dict.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _handle_fuse(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_QUORUM_FUSION)
    if mod is None:
        return _unavailable_response(
            command="fuse",
            module_path=_MOD_QUORUM_FUSION,
            as_json=as_json,
        )

    try:
        alpha = float(getattr(args, "alpha", 0.1))
        stratum = str(getattr(args, "stratum", "default"))
        use_demo = bool(getattr(args, "demo", False))
        raw_input = getattr(args, "input_json", None)

        if not (0.0 < alpha < 1.0):
            raise ValueError("alpha must be strictly between 0.0 and 1.0.")

        if use_demo:
            cal_samples, observations = _build_demo_fusion_inputs(mod, stratum=stratum)
        elif raw_input is not None:
            data = _load_json_or_path(raw_input, label="input-json")
            if not isinstance(data, dict):
                raise ValueError("input-json must be a JSON object with calibration_samples and observations.")
            raw_cal = data.get("calibration_samples", [])
            raw_obs = data.get("observations", [])
            if not isinstance(raw_cal, list) or not isinstance(raw_obs, list):
                raise ValueError("calibration_samples and observations must be JSON arrays.")
            cal_samples = [
                mod.CalibrationSample(**item) if isinstance(item, dict) else item
                for item in raw_cal
            ]
            observations = [
                mod.VerifierObservation(**item) if isinstance(item, dict) else item
                for item in raw_obs
            ]
        else:
            raise ValueError("Specify either --demo or --input-json.")

        fusion_cls = mod.CorrelatedConformalQuorumFusion
        fusion = _call_with_supported_kwargs(fusion_cls, alpha=alpha)

        if cal_samples:
            if hasattr(fusion, "fit_calibration"):
                fusion.fit_calibration(cal_samples)
            elif hasattr(fusion, "calibrate"):
                _call_with_supported_kwargs(fusion.calibrate, cal_samples, stratum=stratum)
            elif hasattr(fusion, "fit"):
                _call_with_supported_kwargs(fusion.fit, cal_samples, stratum=stratum)

        receipt = fusion.fuse(observations, stratum=stratum, alpha=alpha)
        receipt_data = _to_serializable(receipt)
        if isinstance(receipt_data, dict):
            payload: dict[str, Any] = dict(receipt_data)
            payload.setdefault("schema_version", "QuorumFusionReceiptV1")
            payload.setdefault("receipt_id", f"fq-fuse:{_sha256_hex(payload)[:16]}")
        else:
            payload = {
                "schema_version": "QuorumFusionReceiptV1",
                "receipt_id": f"fq-fuse:{_sha256_hex(receipt_data)[:16]}",
                "result": receipt_data,
            }

        _emit_cli_activation(
            phase="fuse",
            before=f"alpha={alpha},stratum={stratum},obs={len(observations)}",
            after=f"receipt_id={payload['receipt_id']}",
            receipt_id=str(payload["receipt_id"]),
            changed=True,
            detail={
                "alpha": alpha,
                "stratum": stratum,
                "demo": use_demo,
                "observations": len(observations),
                "calibration_samples": len(cal_samples),
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "fuse",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_cli_activation(
            phase="fuse",
            before="validation",
            after=f"error={type(exc).__name__}",
            receipt_id="fq-fuse-invalid",
            changed=False,
        )
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "fuse",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_cli_activation(
            phase="fuse",
            before="execution",
            after=f"error={type(exc).__name__}",
            receipt_id="fq-fuse-error",
            changed=False,
        )
        _emit_error(err, as_json=as_json)
        return 1


def _handle_plan_horizon(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_module(_MOD_MULTI_HORIZON_VOI)
    if mod is None:
        return _unavailable_response(
            command="plan-horizon",
            module_path=_MOD_MULTI_HORIZON_VOI,
            as_json=as_json,
        )

    try:
        horizon = int(getattr(args, "horizon", 2))
        budget_override = getattr(args, "budget", None)
        risk_aversion = float(getattr(args, "risk_aversion", 0.0))
        compare_horizons = bool(getattr(args, "compare_horizons", False))
        use_demo = bool(getattr(args, "demo", False))
        raw_input = getattr(args, "input_json", None)

        if horizon < 0:
            raise ValueError("horizon must be >= 0.")
        if budget_override is not None and float(budget_override) < 0.0:
            raise ValueError("budget must be >= 0.0.")

        if use_demo:
            prior, actions, probes, budget = _unpack_scenario(
                mod.canonical_two_stage_diagnostic_scenario()
            )
        elif raw_input is not None:
            data = _load_json_or_path(raw_input, label="input-json")
            if not isinstance(data, dict):
                raise ValueError("input-json must be a JSON object with prior, actions, probes, and budget.")
            prior = data.get("prior")
            raw_actions = data.get("actions", [])
            raw_probes = data.get("probes", [])
            if not isinstance(raw_actions, list) or not isinstance(raw_probes, list):
                raise ValueError("actions and probes must be JSON arrays.")
            actions = [
                mod.TerminalAction(**item) if isinstance(item, dict) else item
                for item in raw_actions
            ]
            probes = [
                mod.ProbeSpec(**item) if isinstance(item, dict) else item
                for item in raw_probes
            ]
            budget = float(data.get("budget", 0.0))
        else:
            raise ValueError("Specify either --demo or --input-json.")

        if budget_override is not None:
            budget = float(budget_override)

        planner = _call_with_supported_kwargs(
            mod.BudgetedMultiHorizonVOI,
            risk_aversion=risk_aversion,
        )

        if compare_horizons:
            receipts: dict[str, Any] = {}
            for h in (1, 2, 3):
                rec = _call_with_supported_kwargs(
                    planner.plan,
                    prior=prior,
                    actions=actions,
                    probes=probes,
                    budget=budget,
                    horizon=h,
                    risk_aversion=risk_aversion,
                )
                receipts[str(h)] = _to_serializable(rec)
            payload: dict[str, Any] = {
                "schema_version": "MultiHorizonVOIPlanReceiptV1",
                "receipt_id": f"fq-voi-cmp:{_sha256_hex(receipts)[:16]}",
                "mode": "compare_horizons",
                "horizons": [1, 2, 3],
                "budget": budget,
                "risk_aversion": risk_aversion,
                "receipts": receipts,
            }
        else:
            rec = _call_with_supported_kwargs(
                planner.plan,
                prior=prior,
                actions=actions,
                probes=probes,
                budget=budget,
                horizon=horizon,
                risk_aversion=risk_aversion,
            )
            rec_data = _to_serializable(rec)
            if isinstance(rec_data, dict):
                payload = dict(rec_data)
                payload.setdefault("schema_version", "MultiHorizonVOIPlanReceiptV1")
                payload.setdefault("receipt_id", f"fq-voi:{_sha256_hex(payload)[:16]}")
            else:
                payload = {
                    "schema_version": "MultiHorizonVOIPlanReceiptV1",
                    "receipt_id": f"fq-voi:{_sha256_hex(rec_data)[:16]}",
                    "result": rec_data,
                }

        _emit_cli_activation(
            phase="plan-horizon",
            before=f"horizon={horizon},budget={budget},compare={compare_horizons}",
            after=f"receipt_id={payload['receipt_id']}",
            receipt_id=str(payload["receipt_id"]),
            changed=True,
            detail={
                "horizon": horizon,
                "budget": budget,
                "risk_aversion": risk_aversion,
                "compare_horizons": compare_horizons,
                "demo": use_demo,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        err = {
            "ok": False,
            "command": "plan-horizon",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_cli_activation(
            phase="plan-horizon",
            before="validation",
            after=f"error={type(exc).__name__}",
            receipt_id="fq-voi-invalid",
            changed=False,
        )
        _emit_error(err, as_json=as_json)
        return 2
    except Exception as exc:
        err = {
            "ok": False,
            "command": "plan-horizon",
            "available": True,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_cli_activation(
            phase="plan-horizon",
            before="execution",
            after=f"error={type(exc).__name__}",
            receipt_id="fq-voi-error",
            changed=False,
        )
        _emit_error(err, as_json=as_json)
        return 1


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    checks: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    organ_status: dict[str, dict[str, Any]] = {
        name: _check_organ_spec(path) for name, path in _ORGAN_MODULES.items()
    }

    mod_fusion = _lazy_import_module(_MOD_QUORUM_FUSION)
    mod_voi = _lazy_import_module(_MOD_MULTI_HORIZON_VOI)
    missing_or_errored = False

    if mod_fusion is None:
        missing_or_errored = True
        msg = f"Missing organ module: {_MOD_QUORUM_FUSION}"
        checks.append({"name": "canonical_clone_invariance", "passed": False, "error": msg})
        violations.append({"check": "canonical_clone_invariance", "reason": msg})
    else:
        try:
            clone_res = _to_serializable(mod_fusion.run_canonical_clone_invariance_check())
            clone_passed = (
                bool(clone_res.get("passed", clone_res.get("ok", False)))
                if isinstance(clone_res, dict)
                else bool(clone_res)
            )
            checks.append(
                {
                    "name": "canonical_clone_invariance",
                    "passed": clone_passed,
                    "result": clone_res,
                }
            )
            if not clone_passed:
                violations.append(
                    {"check": "canonical_clone_invariance", "reason": "Clone invariance check failed."}
                )
        except Exception as exc:
            missing_or_errored = True
            msg = f"{type(exc).__name__}: {exc}"
            checks.append({"name": "canonical_clone_invariance", "passed": False, "error": msg})
            violations.append({"check": "canonical_clone_invariance", "reason": msg})

    if mod_voi is None:
        missing_or_errored = True
        msg = f"Missing organ module: {_MOD_MULTI_HORIZON_VOI}"
        checks.append({"name": "canonical_multi_horizon_voi", "passed": False, "error": msg})
        violations.append({"check": "canonical_multi_horizon_voi", "reason": msg})
    else:
        try:
            voi_res = _to_serializable(mod_voi.run_canonical_multi_horizon_check())
            voi_passed = (
                bool(voi_res.get("passed", voi_res.get("ok", False)))
                if isinstance(voi_res, dict)
                else bool(voi_res)
            )
            checks.append(
                {
                    "name": "canonical_multi_horizon_voi",
                    "passed": voi_passed,
                    "result": voi_res,
                }
            )
            if not voi_passed:
                violations.append(
                    {"check": "canonical_multi_horizon_voi", "reason": "Multi-horizon check failed."}
                )
        except Exception as exc:
            missing_or_errored = True
            msg = f"{type(exc).__name__}: {exc}"
            checks.append({"name": "canonical_multi_horizon_voi", "passed": False, "error": msg})
            violations.append({"check": "canonical_multi_horizon_voi", "reason": msg})

        # End-to-end budget & horizon monotonicity checks.
        try:
            prior, actions, probes, budget = _unpack_scenario(
                mod_voi.canonical_two_stage_diagnostic_scenario()
            )
            planner = _call_with_supported_kwargs(mod_voi.BudgetedMultiHorizonVOI, risk_aversion=0.0)
            r1 = _to_serializable(
                _call_with_supported_kwargs(
                    planner.plan,
                    prior=prior,
                    actions=actions,
                    probes=probes,
                    budget=budget,
                    horizon=1,
                )
            )
            r2 = _to_serializable(
                _call_with_supported_kwargs(
                    planner.plan,
                    prior=prior,
                    actions=actions,
                    probes=probes,
                    budget=budget,
                    horizon=2,
                )
            )
            ev1 = _extract_receipt_metric(
                r1 if isinstance(r1, dict) else {},
                "expected_net_value",
                "expected_value",
                "expected_utility",
                "root_expected_value",
                "net_expected_value",
            )
            ev2 = _extract_receipt_metric(
                r2 if isinstance(r2, dict) else {},
                "expected_net_value",
                "expected_value",
                "expected_utility",
                "root_expected_value",
                "net_expected_value",
            )
            cost2 = _extract_receipt_metric(
                r2 if isinstance(r2, dict) else {},
                "max_plan_cost",
                "expected_plan_cost",
                "total_cost",
                "planned_cost",
                "expected_cost",
                "cost_spent",
            )
            mono_ok = True if (ev1 is None or ev2 is None) else (ev2 + 1e-9 >= ev1)
            budget_ok = True if cost2 is None else (cost2 <= budget + 1e-9)
            checks.append(
                {
                    "name": "horizon_monotonicity",
                    "passed": mono_ok,
                    "ev_h1": ev1,
                    "ev_h2": ev2,
                }
            )
            if not mono_ok:
                violations.append(
                    {
                        "check": "horizon_monotonicity",
                        "reason": f"Expected non-decreasing EV: h1={ev1}, h2={ev2}",
                    }
                )
            checks.append(
                {
                    "name": "budget_feasibility",
                    "passed": budget_ok,
                    "cost_h2": cost2,
                    "budget": budget,
                }
            )
            if not budget_ok:
                violations.append(
                    {
                        "check": "budget_feasibility",
                        "reason": f"Planned cost exceeded budget: cost={cost2}, budget={budget}",
                    }
                )
        except Exception as exc:
            missing_or_errored = True
            msg = f"{type(exc).__name__}: {exc}"
            checks.append({"name": "budget_and_monotonicity", "passed": False, "error": msg})
            violations.append({"check": "budget_and_monotonicity", "reason": msg})

    passed = (len(violations) == 0) and (not missing_or_errored)
    report_body = {
        "schema_version": "FrontierQuorumVerifyReceiptV1",
        "passed": passed,
        "checks": checks,
        "violations": violations,
        "organs": organ_status,
    }
    receipt_id = f"fq-verify:{_sha256_hex(report_body)[:16]}"
    payload: dict[str, Any] = {
        "schema_version": "FrontierQuorumVerifyReceiptV1",
        "receipt_id": receipt_id,
        "passed": passed,
        "checks": checks,
        "violations": violations,
        "organs": organ_status,
    }
    _emit_cli_activation(
        phase="verify",
        before=f"checks={len(checks)}",
        after=f"passed={passed},violations={len(violations)}",
        receipt_id=receipt_id,
        changed=bool(passed),
        detail={"passed": passed, "violations": len(violations), "checks": len(checks)},
    )
    _emit(payload, as_json=as_json)
    if missing_or_errored:
        return 1
    if not passed and fail_on_violation:
        return 1
    return 0


def _handle_status(*, as_json: bool) -> int:
    organs = {key: _check_organ_spec(mod_path) for key, mod_path in _ORGAN_MODULES.items()}
    available_count = sum(1 for info in organs.values() if info["available"])
    payload: dict[str, Any] = {
        "ok": True,
        "command": "frontier-quorum",
        "organ_id": ORGAN_ID,
        "subcommands": list(_SUBCOMMANDS),
        "organs": organs,
        "available_count": available_count,
        "total_organs": len(organs),
    }
    _emit_cli_activation(
        phase="status",
        before=f"total={len(organs)}",
        after=f"available={available_count}",
        receipt_id=f"fq-status:{available_count}/{len(organs)}",
        changed=False,
        detail={"available_count": available_count, "total_organs": len(organs)},
    )
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_quorum(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fq_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "fuse":
        return _handle_fuse(args, as_json=as_json)
    if subcmd == "plan-horizon":
        return _handle_plan_horizon(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-quorum subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-quorum",
        help="Correlated multi-verifier conformal quorum fusion & multi-horizon lookahead VOI planner (Frontier F10)",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_quorum, fq_cmd="status")
    sub = p_root.add_subparsers(dest="fq_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_fuse = sub.add_parser(
        "fuse",
        help="Fuse correlated verifier observations with conformal quorum calibration.",
    )
    p_fuse.add_argument(
        "--input-json",
        default=None,
        help="Path to JSON file or inline JSON string with calibration_samples and observations.",
    )
    p_fuse.add_argument(
        "--demo",
        action="store_true",
        help="Run built-in canonical correlated clone + independent verifier demo.",
    )
    p_fuse.add_argument(
        "--alpha",
        type=float,
        default=0.1,
        help="Conformal miscoverage rate alpha (default: 0.1).",
    )
    p_fuse.add_argument(
        "--stratum",
        default="default",
        help="Calibration stratum label (default: default).",
    )
    _add_json_flag(p_fuse)
    p_fuse.set_defaults(func=cmd_frontier_quorum, fq_cmd="fuse")

    p_plan = sub.add_parser(
        "plan-horizon",
        help="Plan budgeted multi-horizon lookahead probes with VOI optimization.",
    )
    p_plan.add_argument(
        "--input-json",
        default=None,
        help="Path to JSON file or inline JSON string with prior, actions, probes, and budget.",
    )
    p_plan.add_argument(
        "--demo",
        action="store_true",
        help="Run canonical_two_stage_diagnostic_scenario().",
    )
    p_plan.add_argument(
        "--horizon",
        type=int,
        default=2,
        help="Lookahead horizon depth (default: 2).",
    )
    p_plan.add_argument(
        "--budget",
        type=float,
        default=None,
        help="Optional probe budget override.",
    )
    p_plan.add_argument(
        "--risk-aversion",
        type=float,
        default=0.0,
        help="Risk aversion coefficient (default: 0.0).",
    )
    p_plan.add_argument(
        "--compare-horizons",
        action="store_true",
        help="Compare horizons 1, 2, and 3 side-by-side.",
    )
    _add_json_flag(p_plan)
    p_plan.set_defaults(func=cmd_frontier_quorum, fq_cmd="plan-horizon")

    p_verify = sub.add_parser(
        "verify",
        help="Run live falsification checks for Frontier F10 quorum fusion and multi-horizon VOI.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any verification check fails.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_quorum, fq_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report discovery and import readiness of Frontier F10 organs.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_quorum, fq_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-quorum",
    help="Correlated multi-verifier conformal quorum fusion & multi-horizon lookahead VOI planner (Frontier F10)",
    register_parser=register_parser,
    handler=cmd_frontier_quorum,
    group="frontier",
)
