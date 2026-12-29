"""Cellular CLI command: ``fractalpus frontier-persona-chemistry``.

Provides lazy-loaded CLI access to the Frontier R4 psychometric persona space
engine: ``fractalpus.map_elites.psychometric_persona_space``.

Pure Python 3.10+ stdlib only. Engine imports are performed lazily inside
``_load_engine`` so CLI startup remains fast and resilient when the engine
module is absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_persona_chemistry_cmd"
CONSUMER_ID = "fractalpus.cli"
_ENGINE_MODULE = "fractalpus.map_elites.psychometric_persona_space"

_SUBCOMMANDS: list[str] = ["list-32", "score-dyad", "race", "verify", "status"]


def _load_engine() -> Any | None:
    try:
        from fractalpus.map_elites import psychometric_persona_space as mod
        return mod
    except ImportError:
        return None


def _build_telemetry_contract(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
) -> dict[str, Any]:
    """Build DecisionContractV1 and DecisionEffectV1 telemetry envelopes."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-persona-chemistry {phase}",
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
    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    telemetry_contract = _build_telemetry_contract(
        phase=phase,
        before=before,
        after=after,
        receipt_id=receipt_id,
        changed=changed,
    )
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(changed),
            provenance="live_execution",
            decision_contract=telemetry_contract["decision_contract"],
            decision_effect=telemetry_contract["decision_effect"],
            detail=detail,
        )
    except Exception:
        pass
    return telemetry_contract


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    payload: dict[str, Any],
    *,
    as_json: bool,
    prefix: str = "frontier-persona-chemistry",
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


def _validation_error(
    *,
    command: str,
    message: str,
    as_json: bool,
) -> int:
    telemetry_contract = _emit_cli_activation(
        phase=command,
        before="validation=pending",
        after="validation=failed",
        receipt_id=f"fpc-{command}-invalid:{_sha256_hex(message)[:16]}",
        changed=False,
        detail={"error_type": "ValueError", "error": message},
    )
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "error_type": "ValueError",
        "error": message,
        "telemetry_contract": telemetry_contract,
    }
    _emit_error(payload, as_json=as_json)
    return 2


def _unavailable_response(
    *,
    command: str,
    as_json: bool,
) -> int:
    telemetry_contract = _emit_cli_activation(
        phase=command,
        before=f"module={_ENGINE_MODULE}",
        after="available=false",
        receipt_id=f"fpc-{command}-unavailable",
        changed=False,
        detail={"module": _ENGINE_MODULE, "available": False},
    )
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "available": False,
        "module": _ENGINE_MODULE,
        "error_type": "ModuleUnavailable",
        "error": f"Frontier R4 engine module not installed: {_ENGINE_MODULE}",
        "telemetry_contract": telemetry_contract,
    }
    _emit_error(payload, as_json=as_json)
    return 2


def _validate_nonempty_str(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string.")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must be a non-empty string.")
    return stripped


def _validate_int_min(value: Any, *, field_name: str, minimum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer >= {minimum}, not bool.")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{field_name} must be an integer >= {minimum}.")
        value = int(value)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer >= {minimum}.") from exc
    if parsed < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {parsed}.")
    return parsed


def _validate_float_bounds(
    value: Any,
    *,
    field_name: str,
    low: float,
    high: float,
    high_inclusive: bool,
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite float, not bool.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite float.") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite, got {parsed!r}.")
    if high_inclusive:
        if not (low < parsed <= high):
            raise ValueError(
                f"{field_name} must be in ({low}, {high}], got {parsed}."
            )
    else:
        if not (low < parsed < high):
            raise ValueError(
                f"{field_name} must be in ({low}, {high}), got {parsed}."
            )
    return parsed


def _validate_dyads(raw_dyads: Any) -> list[tuple[str, str]] | None:
    if raw_dyads is None:
        return None
    if not isinstance(raw_dyads, (list, tuple)):
        raise ValueError("dyad must be a list of '<BUILDER->VERIFIER>' entries.")
    parsed: list[tuple[str, str]] = []
    for item in raw_dyads:
        if not isinstance(item, str):
            raise ValueError(
                f"Invalid dyad {item!r}: expected '<BUILDER->VERIFIER>'."
            )
        parts = item.split("->")
        if len(parts) != 2:
            raise ValueError(
                f"Invalid dyad {item!r}: must contain exactly one '->' separator."
            )
        builder_id = parts[0].strip()
        verifier_id = parts[1].strip()
        if not builder_id or not verifier_id:
            raise ValueError(
                f"Invalid dyad {item!r}: both builder and verifier must be non-empty."
            )
        parsed.append((builder_id, verifier_id))
    return parsed


def _check_engine_available() -> bool:
    try:
        return importlib.util.find_spec(_ENGINE_MODULE) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _handle_list_32(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _load_engine()
    if mod is None:
        return _unavailable_response(command="list-32", as_json=as_json)

    filter_builder_only = bool(getattr(args, "filter_builder_only", False))
    personas = list(mod.all_32_personas())
    if filter_builder_only:
        personas = [p for p in personas if getattr(p, "builder_eligible", False)]
    persona_dicts = [p.to_dict() for p in personas]
    bijection = mod.verify_32_persona_bijection()
    canonical_skeptic_id = getattr(mod, "CANONICAL_SKEPTIC_ID", "O+C+E+A-N-")

    telemetry_contract = _emit_cli_activation(
        phase="list-32",
        before=f"filter_builder_only={filter_builder_only}",
        after=f"count={len(persona_dicts)}",
        receipt_id=f"fpc-list-32:{_sha256_hex(persona_dicts)[:16]}",
        changed=False,
        detail={
            "count": len(persona_dicts),
            "filtered_builder_only": filter_builder_only,
            "canonical_skeptic_id": canonical_skeptic_id,
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "list-32",
        "personas": persona_dicts,
        "count": len(persona_dicts),
        "filtered_builder_only": filter_builder_only,
        "canonical_skeptic_id": canonical_skeptic_id,
        "bijection": bijection,
        "telemetry_contract": telemetry_contract,
    }
    _emit(payload, as_json=as_json)
    return 0


def _handle_score_dyad(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        builder = _validate_nonempty_str(
            getattr(args, "builder", "O+C+E-A-N-"),
            field_name="builder",
        )
        verifier = _validate_nonempty_str(
            getattr(args, "verifier", "O+C+E+A-N-"),
            field_name="verifier",
        )
        task_family = _validate_nonempty_str(
            getattr(args, "task_family", "general"),
            field_name="task_family",
        )
    except ValueError as exc:
        return _validation_error(
            command="score-dyad",
            message=str(exc),
            as_json=as_json,
        )

    mod = _load_engine()
    if mod is None:
        return _unavailable_response(command="score-dyad", as_json=as_json)

    try:
        score_obj = mod.score_persona_dyad(
            builder,
            verifier,
            task_family=task_family,
        )
        score_dict = score_obj.to_dict()
    except ValueError as exc:
        return _validation_error(
            command="score-dyad",
            message=str(exc),
            as_json=as_json,
        )

    telemetry_contract = _emit_cli_activation(
        phase="score-dyad",
        before=f"builder={builder},verifier={verifier},task_family={task_family}",
        after="scored",
        receipt_id=f"fpc-score-dyad:{_sha256_hex(score_dict)[:16]}",
        changed=False,
        detail={
            "builder": builder,
            "verifier": verifier,
            "task_family": task_family,
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "score-dyad",
        "builder": builder,
        "verifier": verifier,
        "task_family": task_family,
        "score": score_dict,
        "telemetry_contract": telemetry_contract,
    }
    _emit(payload, as_json=as_json)
    return 0


def _handle_race(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        task_family = _validate_nonempty_str(
            getattr(args, "task_family", "adversarial_defect_review"),
            field_name="task_family",
        )
        parsed_dyads = _validate_dyads(getattr(args, "dyad", None))
        max_rounds = _validate_int_min(
            getattr(args, "max_rounds", 80),
            field_name="max_rounds",
            minimum=1,
        )
        delta = _validate_float_bounds(
            getattr(args, "delta", 0.05),
            field_name="delta",
            low=0.0,
            high=1.0,
            high_inclusive=False,
        )
        max_false_accept_rate = _validate_float_bounds(
            getattr(args, "max_false_accept_rate", 0.25),
            field_name="max_false_accept_rate",
            low=0.0,
            high=1.0,
            high_inclusive=True,
        )
        seed = _validate_int_min(
            getattr(args, "seed", 42),
            field_name="seed",
            minimum=0,
        )
    except ValueError as exc:
        return _validation_error(
            command="race",
            message=str(exc),
            as_json=as_json,
        )

    mod = _load_engine()
    if mod is None:
        return _unavailable_response(command="race", as_json=as_json)

    try:
        receipt = mod.run_persona_bai_race(
            dyads=parsed_dyads,
            task_family=task_family,
            max_rounds=max_rounds,
            delta=delta,
            max_false_accept_rate=max_false_accept_rate,
            seed=seed,
        )
        receipt_dict = receipt.to_dict()
        promoted = bool(getattr(receipt, "promoted", False))
        receipt_hash = str(getattr(receipt, "receipt_hash", ""))
    except ValueError as exc:
        return _validation_error(
            command="race",
            message=str(exc),
            as_json=as_json,
        )

    telemetry_contract = _emit_cli_activation(
        phase="race",
        before=f"task_family={task_family},max_rounds={max_rounds},seed={seed}",
        after=f"promoted={promoted}",
        receipt_id=receipt_hash,
        changed=promoted,
        detail={
            "task_family": task_family,
            "max_rounds": max_rounds,
            "delta": delta,
            "max_false_accept_rate": max_false_accept_rate,
            "seed": seed,
            "promoted": promoted,
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "race",
        "receipt": receipt_dict,
        "telemetry_contract": telemetry_contract,
    }
    _emit(payload, as_json=as_json)
    return 0


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        seed = _validate_int_min(
            getattr(args, "seed", 42),
            field_name="seed",
            minimum=0,
        )
        max_rounds = _validate_int_min(
            getattr(args, "max_rounds", 80),
            field_name="max_rounds",
            minimum=1,
        )
    except ValueError as exc:
        return _validation_error(
            command="verify",
            message=str(exc),
            as_json=as_json,
        )

    mod = _load_engine()
    if mod is None:
        return _unavailable_response(command="verify", as_json=as_json)

    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    report = mod.run_self_verification(seed=seed, max_rounds=max_rounds)
    report_ok = bool(report.get("ok"))
    receipt_hash = str(report.get("receipt_hash", ""))

    telemetry_contract = _emit_cli_activation(
        phase="verify",
        before=f"seed={seed},max_rounds={max_rounds}",
        after=f"ok={report_ok}",
        receipt_id=receipt_hash,
        changed=report_ok,
        detail={
            "seed": seed,
            "max_rounds": max_rounds,
            "ok": report_ok,
        },
    )
    payload: dict[str, Any] = {
        "ok": report_ok,
        "command": "verify",
        "report": report,
        "telemetry_contract": telemetry_contract,
    }
    _emit(payload, as_json=as_json)
    if not report_ok and fail_on_violation:
        return 1
    return 0


def _handle_status(*, as_json: bool) -> int:
    available = _check_engine_available()
    telemetry_contract = _emit_cli_activation(
        phase="status",
        before=f"engine_module={_ENGINE_MODULE}",
        after=f"available={available}",
        receipt_id=f"fpc-status:{'available' if available else 'unavailable'}",
        changed=False,
        detail={"engine_module": _ENGINE_MODULE, "available": available},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organ_id": ORGAN_ID,
        "engine_module": _ENGINE_MODULE,
        "available": available,
        "subcommands": list(_SUBCOMMANDS),
        "schema_version": "1.0",
        "telemetry_contract": telemetry_contract,
    }
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_persona_chemistry(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fpc_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "list-32":
        return _handle_list_32(args, as_json=as_json)
    if subcmd == "score-dyad":
        return _handle_score_dyad(args, as_json=as_json)
    if subcmd == "race":
        return _handle_race(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    return _validation_error(
        command=str(subcmd),
        message=f"Unknown frontier-persona-chemistry subcommand: {subcmd!r}",
        as_json=as_json,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-persona-chemistry",
        help="Frontier R4 32-Persona Psychometric Space (E+A-C+N-O+ Dyads), Dynamic Chemistry Scorer & Live Persona BAI Racing",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="status")
    sub = p_root.add_subparsers(dest="fpc_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_list = sub.add_parser(
        "list-32",
        help="List the 32 psychometric persona archetypes and bijection check.",
    )
    p_list.add_argument(
        "--filter-builder-only",
        action="store_true",
        help="Only return builder-eligible personas.",
    )
    _add_json_flag(p_list)
    p_list.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="list-32")

    p_score = sub.add_parser(
        "score-dyad",
        help="Score dynamic chemistry for a builder/verifier persona dyad.",
    )
    p_score.add_argument(
        "--builder",
        default="O+C+E-A-N-",
        help="Builder persona identifier (default: O+C+E-A-N-).",
    )
    p_score.add_argument(
        "--verifier",
        default="O+C+E+A-N-",
        help="Verifier persona identifier (default: O+C+E+A-N-).",
    )
    p_score.add_argument(
        "--task-family",
        default="general",
        help="Extensible task family label (default: general).",
    )
    _add_json_flag(p_score)
    p_score.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="score-dyad")

    p_race = sub.add_parser(
        "race",
        help="Run a live persona dyad best-arm identification race.",
    )
    p_race.add_argument(
        "--task-family",
        default="adversarial_defect_review",
        help="Extensible task family label (default: adversarial_defect_review).",
    )
    p_race.add_argument(
        "--dyad",
        action="append",
        default=None,
        help="Repeatable dyad spec '<BUILDER->VERIFIER>'.",
    )
    p_race.add_argument(
        "--max-rounds",
        type=int,
        default=80,
        help="Maximum racing rounds >= 1 (default: 80).",
    )
    p_race.add_argument(
        "--delta",
        type=float,
        default=0.05,
        help="Failure probability delta in (0, 1) (default: 0.05).",
    )
    p_race.add_argument(
        "--max-false-accept-rate",
        type=float,
        default=0.25,
        help="Maximum acceptable false-accept rate in (0, 1] (default: 0.25).",
    )
    p_race.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic RNG seed >= 0 (default: 42).",
    )
    _add_json_flag(p_race)
    p_race.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="race")

    p_verify = sub.add_parser(
        "verify",
        help="Run Frontier R4 self-verification suite.",
    )
    p_verify.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic RNG seed >= 0 (default: 42).",
    )
    p_verify.add_argument(
        "--max-rounds",
        type=int,
        default=80,
        help="Maximum racing rounds >= 1 (default: 80).",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if self-verification reports ok=False.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report Frontier R4 engine availability and subcommand metadata.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_persona_chemistry, fpc_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-persona-chemistry",
    help="Frontier R4 32-Persona Psychometric Space (E+A-C+N-O+ Dyads), Dynamic Chemistry Scorer & Live Persona BAI Racing",
    register_parser=register_parser,
    handler=cmd_frontier_persona_chemistry,
    group="frontier",
)
