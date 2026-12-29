"""Cellular CLI command: ``fractalpus frontier-bai``.

Provides lazy-loaded CLI access to the Frontier F8 Anytime-Valid E-Value
Best-Arm Identification router:
- ``fractalpus.arena_v2.evalue_bai_router``

CRITICAL: The F8 engine module is imported lazily inside handlers and helpers
so CLI startup stays fast and unaffected when the module is absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_bai_router_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_BAI_ROUTER = "fractalpus.arena_v2.evalue_bai_router"
_DEFAULT_STATE_FILE = ".ops/runtime/frontier_bai_state.json"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-bai {phase}",
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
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
    return decision_contract, decision_effect


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-bai",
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


def _check_engine_spec() -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(_MOD_BAI_ROUTER)
    except (ModuleNotFoundError, ValueError):
        spec = None
    return {
        "module": _MOD_BAI_ROUTER,
        "available": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
    }


def _lazy_import_engine() -> Any | None:
    try:
        return importlib.import_module(_MOD_BAI_ROUTER)
    except (ModuleNotFoundError, ImportError):
        return None


def _unavailable_response(*, command: str, as_json: bool) -> int:
    decision_contract, decision_effect = _emit_cli_activation(
        phase=command,
        before=f"module={_MOD_BAI_ROUTER}",
        after="available=false",
        receipt_id=f"fbai-{command}-unavailable",
        changed=False,
        detail={"module": _MOD_BAI_ROUTER, "available": False},
    )
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "available": False,
        "module": _MOD_BAI_ROUTER,
        "error_type": "ModuleUnavailable",
        "error": f"Frontier F8 engine module not installed: {_MOD_BAI_ROUTER}",
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    _emit_error(payload, as_json=as_json)
    return 1


def _error_response(
    *,
    command: str,
    exc: BaseException,
    as_json: bool,
    exit_code: int = 2,
    before: str = "input",
) -> int:
    decision_contract, decision_effect = _emit_cli_activation(
        phase=command,
        before=before,
        after=f"error={type(exc).__name__}",
        receipt_id=f"fbai-{command}-error",
        changed=False,
        detail={"error_type": type(exc).__name__, "error": str(exc)},
    )
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "error_type": type(exc).__name__,
        "error": str(exc),
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    _emit_error(payload, as_json=as_json)
    return exit_code


def _to_dict(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    return obj


def _parse_arms_json(mod: Any, raw_json: str | None) -> list[Any]:
    if raw_json is None:
        return []
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for --arms-json: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("--arms-json must be a JSON array of arm objects.")
    specs: list[Any] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"arm at index {idx} must be a JSON object.")
        arm_id = item.get("arm_id")
        if not isinstance(arm_id, str) or not arm_id.strip():
            raise ValueError(f"arm at index {idx} must have a non-empty string 'arm_id'.")
        metadata = item.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError(f"arm '{arm_id}' metadata must be a JSON object.")
        specs.append(
            mod.ArmSpec(
                arm_id=arm_id.strip(),
                kind=str(item.get("kind", "generic")),
                unit_cost=float(item.get("unit_cost", 1.0)),
                expected_latency_ms=float(item.get("expected_latency_ms", 100.0)),
                metadata=dict(metadata),
            )
        )
    return specs


def _registered_arm_ids(router: Any) -> set[str]:
    status = router.status() if hasattr(router, "status") else {}
    if not isinstance(status, dict):
        return set()
    arms = status.get("arms")
    if isinstance(arms, dict):
        return {str(k) for k in arms.keys()}
    if isinstance(arms, list):
        ids: set[str] = set()
        for entry in arms:
            if isinstance(entry, dict) and "arm_id" in entry:
                ids.add(str(entry["arm_id"]))
            elif isinstance(entry, str):
                ids.add(entry)
        return ids
    arm_ids = status.get("arm_ids")
    if isinstance(arm_ids, list):
        return {str(k) for k in arm_ids}
    return set()


def _register_new_arms(router: Any, arm_specs: list[Any]) -> int:
    existing = _registered_arm_ids(router)
    added = 0
    for spec in arm_specs:
        arm_id = str(getattr(spec, "arm_id", ""))
        if arm_id in existing:
            continue
        try:
            router.register_arm(spec)
            existing.add(arm_id)
            added += 1
        except ValueError as exc:
            msg = str(exc).lower()
            if "already" in msg or "duplicate" in msg or "exists" in msg:
                existing.add(arm_id)
                continue
            raise
    return added


def _load_or_init_router(
    mod: Any,
    state_file: Path,
    *,
    delta: float,
) -> tuple[Any, bool]:
    if state_file.is_file():
        return mod.EValueBAIRouter.load_state(state_file), False
    return mod.EValueBAIRouter(delta=delta), True


def _validate_delta(delta: float) -> None:
    if not (0.0 < delta < 1.0):
        raise ValueError("delta must be strictly between 0.0 and 1.0.")


def _receipt_changed(receipt_dict: Any) -> bool:
    if not isinstance(receipt_dict, dict):
        return False
    for key in (
        "eliminated_arms",
        "newly_eliminated",
        "shift_reopen",
        "shift_reopen_receipt",
    ):
        val = receipt_dict.get(key)
        if val:
            return True
    for key in ("winner", "winner_identified", "reopened", "arm_eliminated"):
        val = receipt_dict.get(key)
        if val is not None and val is not False and val != "":
            return True
    return False


def _handle_select(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_engine()
    if mod is None:
        return _unavailable_response(command="select", as_json=as_json)

    state_file = Path(getattr(args, "state_file", _DEFAULT_STATE_FILE))
    try:
        delta = float(getattr(args, "delta", 0.05))
        _validate_delta(delta)
        arm_specs = _parse_arms_json(mod, getattr(args, "arms_json", None))
        router, is_new = _load_or_init_router(mod, state_file, delta=delta)
        added = _register_new_arms(router, arm_specs)
        if is_new or added > 0:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            router.save_state(state_file)
        decision = router.select()
        decision_dict = _to_dict(decision)
        receipt_id = f"fbai-select:{_sha256_hex(decision_dict)[:16]}"
        changed = bool(is_new or added > 0)
        selected_arm = (
            decision_dict.get("arm_id")
            if isinstance(decision_dict, dict)
            else getattr(decision, "arm_id", None)
        )
        decision_contract, decision_effect = _emit_cli_activation(
            phase="select",
            before=f"state={state_file},added={added}",
            after=f"selected={selected_arm}",
            receipt_id=receipt_id,
            changed=changed,
            detail={
                "state_file": str(state_file),
                "added_arms": added,
                "selected_arm": selected_arm,
            },
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "select",
            "state_file": str(state_file),
            "decision": decision_dict,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        return _error_response(command="select", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="select", exc=exc, as_json=as_json, exit_code=1)


def _handle_observe(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_engine()
    if mod is None:
        return _unavailable_response(command="observe", as_json=as_json)

    state_file = Path(getattr(args, "state_file", _DEFAULT_STATE_FILE))
    try:
        delta = float(getattr(args, "delta", 0.05))
        _validate_delta(delta)
        arm_id = str(getattr(args, "arm", "")).strip()
        if not arm_id:
            raise ValueError("--arm must be a non-empty string.")
        reward = float(getattr(args, "reward", 0.0))
        if not (0.0 <= reward <= 1.0):
            raise ValueError("--reward must be in [0.0, 1.0].")
        cost = getattr(args, "cost", None)
        if cost is not None:
            cost = float(cost)
        latency_ms = getattr(args, "latency_ms", None)
        if latency_ms is not None:
            latency_ms = float(latency_ms)

        arm_specs = _parse_arms_json(mod, getattr(args, "arms_json", None))
        router, _is_new = _load_or_init_router(mod, state_file, delta=delta)
        _register_new_arms(router, arm_specs)

        receipt = router.observe(arm_id, reward, cost=cost, latency_ms=latency_ms)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        router.save_state(state_file)
        receipt_dict = _to_dict(receipt)
        changed = _receipt_changed(receipt_dict)
        receipt_id = f"fbai-observe:{_sha256_hex(receipt_dict)[:16]}"
        decision_contract, decision_effect = _emit_cli_activation(
            phase="observe",
            before=f"arm={arm_id},reward={reward}",
            after=f"changed={changed}",
            receipt_id=receipt_id,
            changed=changed,
            detail={
                "state_file": str(state_file),
                "arm_id": arm_id,
                "reward": reward,
                "changed": changed,
            },
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "observe",
            "state_file": str(state_file),
            "receipt": receipt_dict,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError) as exc:
        return _error_response(command="observe", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="observe", exc=exc, as_json=as_json, exit_code=1)


def _handle_benchmark(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_engine()
    if mod is None:
        return _unavailable_response(command="benchmark", as_json=as_json)

    try:
        runs = int(getattr(args, "runs", 150))
        delta = float(getattr(args, "delta", 0.05))
        seed = int(getattr(args, "seed", 42))
        if runs < 1:
            raise ValueError("--runs must be >= 1.")
        _validate_delta(delta)
        if seed < 0:
            raise ValueError("--seed must be >= 0.")

        result = mod.run_bai_benchmark(num_runs=runs, delta=delta, seed=seed)
        result_dict = _to_dict(result)
        receipt_id = f"fbai-benchmark:{_sha256_hex(result_dict)[:16]}"
        decision_contract, decision_effect = _emit_cli_activation(
            phase="benchmark",
            before=f"runs={runs},delta={delta},seed={seed}",
            after="completed",
            receipt_id=receipt_id,
            changed=False,
            detail={"runs": runs, "delta": delta, "seed": seed},
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "benchmark",
            "runs": runs,
            "delta": delta,
            "seed": seed,
            "result": result_dict,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        return _error_response(command="benchmark", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="benchmark", exc=exc, as_json=as_json, exit_code=1)


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_engine()
    if mod is None:
        return _unavailable_response(command="verify", as_json=as_json)

    try:
        runs = int(getattr(args, "runs", 150))
        delta = float(getattr(args, "delta", 0.05))
        seed = int(getattr(args, "seed", 42))
        fail_on_violation = bool(getattr(args, "fail_on_violation", False))
        if runs < 1:
            raise ValueError("--runs must be >= 1.")
        _validate_delta(delta)
        if seed < 0:
            raise ValueError("--seed must be >= 0.")

        result = mod.verify_f8_invariants(seed=seed, num_runs=runs, delta=delta)
        ok = bool(result.get("ok", False)) if isinstance(result, dict) else False
        digest = (
            result.get("digest_sha256", "")
            if isinstance(result, dict)
            else _sha256_hex(result)
        )
        decision_contract, decision_effect = _emit_cli_activation(
            phase="verify",
            before=f"runs={runs},delta={delta},seed={seed}",
            after=f"ok={ok}",
            receipt_id=f"fbai-verify:{str(digest)[:16]}",
            changed=False,
            detail={"ok": ok, "runs": runs, "delta": delta, "seed": seed},
        )
        payload: dict[str, Any] = {
            "ok": ok,
            "command": "verify",
            "runs": runs,
            "delta": delta,
            "seed": seed,
            "digest_sha256": str(digest),
            "verification": result,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        if not ok and fail_on_violation:
            return 1
        return 0
    except ValueError as exc:
        return _error_response(command="verify", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="verify", exc=exc, as_json=as_json, exit_code=1)


def _handle_status(args: argparse.Namespace, *, as_json: bool) -> int:
    state_file = Path(getattr(args, "state_file", _DEFAULT_STATE_FILE))
    spec_info = _check_engine_spec()
    engine_available = bool(spec_info["available"])
    state_file_exists = state_file.is_file()
    router_status: dict[str, Any] | None = None

    if engine_available and state_file_exists:
        mod = _lazy_import_engine()
        if mod is not None:
            try:
                router = mod.EValueBAIRouter.load_state(state_file)
                router_status = router.status()
            except Exception as exc:
                router_status = {"error_type": type(exc).__name__, "error": str(exc)}

    decision_contract, decision_effect = _emit_cli_activation(
        phase="status",
        before=f"state_exists={state_file_exists}",
        after=f"engine_available={engine_available}",
        receipt_id=f"fbai-status:{int(engine_available)}:{int(state_file_exists)}",
        changed=False,
        detail={
            "engine_available": engine_available,
            "state_file": str(state_file),
            "state_file_exists": state_file_exists,
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organ_id": ORGAN_ID,
        "engine_available": engine_available,
        "state_file": str(state_file),
        "state_file_exists": state_file_exists,
        "router_status": router_status,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_bai(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fbai_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "select":
        return _handle_select(args, as_json=as_json)
    if subcmd == "observe":
        return _handle_observe(args, as_json=as_json)
    if subcmd == "benchmark":
        return _handle_benchmark(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(args, as_json=as_json)

    return _error_response(
        command=str(subcmd),
        exc=ValueError(f"Unknown frontier-bai subcommand: {subcmd!r}"),
        as_json=as_json,
        exit_code=2,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-bai",
        help="Frontier F8 Anytime-Valid E-Value Best-Arm Identification (TRIPLE + Non-Stationary Shifting-Means Router)",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_bai, fbai_cmd="status")
    sub = p_root.add_subparsers(dest="fbai_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_select = sub.add_parser(
        "select",
        help="Select the next arm to pull using the E-Value BAI router.",
    )
    p_select.add_argument(
        "--state-file",
        default=_DEFAULT_STATE_FILE,
        help=f"Path to persisted router state JSON (default: {_DEFAULT_STATE_FILE}).",
    )
    p_select.add_argument(
        "--arms-json",
        default=None,
        help="Optional inline JSON list of arm specification dicts.",
    )
    p_select.add_argument(
        "--delta",
        type=float,
        default=0.05,
        help="Anytime-valid error probability delta in (0, 1) (default: 0.05).",
    )
    _add_json_flag(p_select)
    p_select.set_defaults(func=cmd_frontier_bai, fbai_cmd="select")

    p_observe = sub.add_parser(
        "observe",
        help="Record an observed reward for an arm and persist updated state.",
    )
    p_observe.add_argument(
        "--state-file",
        default=_DEFAULT_STATE_FILE,
        help=f"Path to persisted router state JSON (default: {_DEFAULT_STATE_FILE}).",
    )
    p_observe.add_argument("--arm", required=True, help="Arm identifier.")
    p_observe.add_argument(
        "--reward",
        type=float,
        required=True,
        help="Observed reward in [0.0, 1.0].",
    )
    p_observe.add_argument("--cost", type=float, default=None, help="Optional observation cost.")
    p_observe.add_argument(
        "--latency-ms",
        type=float,
        default=None,
        help="Optional observation latency in milliseconds.",
    )
    p_observe.add_argument(
        "--arms-json",
        default=None,
        help="Optional inline JSON list of arm specification dicts.",
    )
    p_observe.add_argument(
        "--delta",
        type=float,
        default=0.05,
        help="Anytime-valid error probability delta in (0, 1) (default: 0.05).",
    )
    _add_json_flag(p_observe)
    p_observe.set_defaults(func=cmd_frontier_bai, fbai_cmd="observe")

    p_bench = sub.add_parser(
        "benchmark",
        help="Run the F8 E-Value BAI benchmark.",
    )
    p_bench.add_argument("--runs", type=int, default=150, help="Number of benchmark runs (default: 150).")
    p_bench.add_argument(
        "--delta",
        type=float,
        default=0.05,
        help="Anytime-valid error probability delta in (0, 1) (default: 0.05).",
    )
    p_bench.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    _add_json_flag(p_bench)
    p_bench.set_defaults(func=cmd_frontier_bai, fbai_cmd="benchmark")

    p_verify = sub.add_parser(
        "verify",
        help="Verify Frontier F8 anytime-valid invariants.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if verification fails.",
    )
    p_verify.add_argument("--runs", type=int, default=150, help="Number of benchmark runs (default: 150).")
    p_verify.add_argument(
        "--delta",
        type=float,
        default=0.05,
        help="Anytime-valid error probability delta in (0, 1) (default: 0.05).",
    )
    p_verify.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_bai, fbai_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report Frontier F8 engine availability and persisted router status.",
    )
    p_status.add_argument(
        "--state-file",
        default=_DEFAULT_STATE_FILE,
        help=f"Path to persisted router state JSON (default: {_DEFAULT_STATE_FILE}).",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_bai, fbai_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-bai",
    help="Frontier F8 Anytime-Valid E-Value Best-Arm Identification (TRIPLE + Non-Stationary Shifting-Means Router)",
    register_parser=register_parser,
    handler=cmd_frontier_bai,
    group="frontier",
)
