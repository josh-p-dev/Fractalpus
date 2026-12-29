"""Cellular CLI command: ``fractalpus frontier-pcc``.

Provides lazy-loaded CLI access to the Frontier F3 Proof-Carrying SmartScript
compiler/verifier and Meta-ACH mutation-guided PBT synthesizer:
- ``fractalpus.neuro_pbt.ach_mutation_synthesizer``
- ``fractalpus.frontier.proof_carrying_smartscript``

CRITICAL: Both F3 organ modules are imported lazily inside handlers and helpers
so CLI startup stays fast and fail-clean when optional sibling modules are absent.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import importlib
import importlib.util
import io
import json
import math
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "frontier_pcc_cli"

_MOD_ACH = "fractalpus.neuro_pbt.ach_mutation_synthesizer"
_MOD_PCC = "fractalpus.frontier.proof_carrying_smartscript"
_CONSUMER_MODULES: tuple[str, ...] = (
    "fractalpus.neuro_pbt.runner",
    "fractalpus.neuro_pbt.theater_to_pbt_rewriter",
    "fractalpus.frontier.patch_tournament",
)

_SELF_VERIFY_SOURCE = """def validate_quota(value: int, low: int = 0, high: int = 100) -> int:
    if low > high:
        raise ValueError("low must not exceed high")
    if value < low:
        return low
    if value > high:
        return high
    return max(low, min(high, value))


def is_within_bounds(x: int, limit: int = 10) -> bool:
    if limit < 0:
        return False
    if x >= 0 and x <= limit:
        return True
    return False
"""

_EFFECT_ESCAPE_SOURCE = (
    "import subprocess\n\ndef run():\n    return subprocess.run(['echo', 'hi'])\n"
)


def _emit_cli_activation(
    *,
    subcommand: str,
    changed: bool,
    before: Any,
    after: Any,
    detail: dict[str, Any] | None = None,
) -> bool:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": f"fractalpus.commands.frontier_pcc_cmd.{subcommand}",
        "activation_mechanism": "cli_command",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "behavioral_delta": {
            "changed": bool(changed),
            "before": before,
            "after": after,
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        rec = record_organ_activation(
            organ_id=ORGAN_ID,
            phase=subcommand,
            invoked=True,
            effective=bool(changed),
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
        return rec is not None
    except Exception:
        return False


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _emit_error(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        _emit_json(payload)
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"frontier-pcc error ({err_type}): {err_msg}", file=sys.stderr)


def _write_json_file(path_raw: str, payload: dict[str, Any]) -> Path:
    out_path = Path(path_raw)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return out_path


def _split_csv(raw: str) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _read_python_source(path_raw: str, *, label: str = "target") -> tuple[Path, str]:
    path = Path(path_raw)
    if not path.is_file():
        raise ValueError(f"{label} file not found: {path}")
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{label} file is not readable UTF-8 ({path}): {exc}") from exc
    try:
        ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        raise ValueError(f"Syntax error in {label} file {path}: {exc}") from exc
    return path, source


def _read_text_file(path_raw: str, *, label: str) -> tuple[Path, str]:
    path = Path(path_raw)
    if not path.is_file():
        raise ValueError(f"{label} file not found: {path}")
    try:
        return path, path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{label} file is not readable UTF-8 ({path}): {exc}") from exc


def _read_json_dict_file(path_raw: str, *, label: str) -> tuple[Path, dict[str, Any]]:
    path, text = _read_text_file(path_raw, label=label)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {label} file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} file must contain a JSON object: {path}")
    return path, data


def _check_module_spec(module_path: str) -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        spec = None
    return {
        "module": module_path,
        "available": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
    }


def _lazy_import(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except (ModuleNotFoundError, ImportError):
        return None


def _handle_ach_synth(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        target_path, source = _read_python_source(args.target, label="target")
        trials = int(args.trials)
        seed = int(args.seed)
        holdout_fraction = float(args.holdout_fraction)
        min_kill_score = float(args.min_kill_score)
        if trials <= 0:
            raise ValueError("trials must be > 0")
        if not math.isfinite(holdout_fraction) or not (0.0 <= holdout_fraction < 1.0):
            raise ValueError("holdout-fraction must satisfy 0.0 <= holdout_fraction < 1.0")
        if not math.isfinite(min_kill_score) or not (0.0 <= min_kill_score <= 1.0):
            raise ValueError("min-kill-score must satisfy 0.0 <= min_kill_score <= 1.0")
    except (TypeError, ValueError) as exc:
        err = {
            "ok": False,
            "command": "ach-synth",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2

    ach_mod = _lazy_import(_MOD_ACH)
    if ach_mod is None:
        recorded = _emit_cli_activation(
            subcommand="ach-synth",
            changed=False,
            before=f"target={target_path.name}",
            after="module_unavailable",
            detail={"module": _MOD_ACH, "available": False},
        )
        err = {
            "ok": False,
            "command": "ach-synth",
            "error_type": "ModuleUnavailable",
            "error": f"Required module not available: {_MOD_ACH}",
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = ach_mod.synthesize_ach_mutation_pbt(
                source,
                module_name=target_path.stem,
                contract_description=str(args.contract),
                seed=seed,
                trials=trials,
                holdout_fraction=holdout_fraction,
                min_kill_score=min_kill_score,
            )
    except (ValueError, SyntaxError, TypeError) as exc:
        recorded = _emit_cli_activation(
            subcommand="ach-synth",
            changed=False,
            before=f"target={target_path.name},trials={trials}",
            after="ach_synth_failed",
            detail={"error_type": type(exc).__name__, "error": str(exc)},
        )
        err = {
            "ok": False,
            "command": "ach-synth",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1
    passed = bool(result.passed_all_gates)
    witness = result.witness
    recorded = _emit_cli_activation(
        subcommand="ach-synth",
        changed=passed,
        before=f"target={target_path.name},trials={trials}",
        after=(
            f"passed={passed},kill_score={witness.mutation_kill_score:.3f},"
            f"holdout_score={witness.holdout_kill_score:.3f}"
        ),
        detail={
            "module_name": target_path.stem,
            "passed_all_gates": passed,
            "mutation_kill_score": witness.mutation_kill_score,
            "holdout_kill_score": witness.holdout_kill_score,
        },
    )
    payload: dict[str, Any] = {
        "ok": passed,
        "command": "ach-synth",
        "result": result.to_dict(),
        "activation_recorded": recorded,
    }
    if args.out:
        _write_json_file(args.out, payload)

    if as_json:
        _emit_json(payload)
    else:
        status_label = "PASS" if passed else "FAIL"
        print(
            f"frontier-pcc ach-synth [{status_label}] module={target_path.stem} "
            f"killed={witness.killed}/{witness.non_equivalent_total} "
            f"kill_score={witness.mutation_kill_score:.3f} "
            f"holdout_score={witness.holdout_kill_score:.3f} "
            f"activation_recorded={recorded}"
        )
    return 0 if passed else 1


def _handle_compile_pcc(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        target_path, source = _read_python_source(args.target, label="target")
        script_id = str(args.script_id).strip() if args.script_id else target_path.stem
        if not script_id:
            raise ValueError("script-id must not be empty")
        trials = int(args.trials)
        seed = int(args.seed)
        if trials <= 0:
            raise ValueError("trials must be > 0")
        if args.spec_file:
            _, spec_dict = _read_json_dict_file(args.spec_file, label="spec")
        else:
            spec_dict = {
                "contract": str(args.contract),
                "target": target_path.name,
                "script_id": script_id,
            }
        effects = _split_csv(str(args.effects))
        assumptions = _split_csv(str(args.assumptions))
    except (TypeError, ValueError) as exc:
        err = {
            "ok": False,
            "command": "compile-pcc",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2

    ach_mod = _lazy_import(_MOD_ACH)
    pcc_mod = _lazy_import(_MOD_PCC)
    if ach_mod is None or pcc_mod is None:
        missing = _MOD_ACH if ach_mod is None else _MOD_PCC
        recorded = _emit_cli_activation(
            subcommand="compile-pcc",
            changed=False,
            before=f"script_id={script_id}",
            after="module_unavailable",
            detail={"module": missing, "available": False},
        )
        err = {
            "ok": False,
            "command": "compile-pcc",
            "error_type": "ModuleUnavailable",
            "error": f"Required module not available: {missing}",
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1

    effect_audit = pcc_mod.audit_effect_signature(source, declared_effects=effects)
    if not effect_audit.passed:
        err_msg = (
            f"Static S0 effect-escape audit failed for {script_id!r}: "
            f"detected={list(effect_audit.detected_effects)}, "
            f"declared={list(effect_audit.declared_effects)}, "
            f"undeclared_escapes={len(effect_audit.undeclared_escapes)}"
        )
        recorded = _emit_cli_activation(
            subcommand="compile-pcc",
            changed=False,
            before=f"script_id={script_id},effects={list(effects)}",
            after="effect_audit_failed",
            detail={
                "error_type": "EffectEscapeError",
                "error": err_msg,
                "effect_audit": effect_audit.to_dict(),
            },
        )
        err_payload = {
            "ok": False,
            "command": "compile-pcc",
            "error_type": "EffectEscapeError",
            "error": err_msg,
            "effect_audit": effect_audit.to_dict(),
            "activation_recorded": recorded,
        }
        _emit_error(err_payload, as_json=as_json)
        return 1

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ach_result = ach_mod.synthesize_ach_mutation_pbt(
                source,
                module_name=script_id,
                contract_description=str(args.contract),
                seed=seed,
                trials=trials,
            )
            envelope = pcc_mod.compile_proof_carrying_smartscript(
                script_id,
                source,
                spec=spec_dict,
                ach_witness=ach_result.witness,
                lineage=str(args.lineage),
                assumptions=assumptions,
                effect_signature=effects,
                mutation_parent=str(args.mutation_parent),
                seed=seed,
                trials=trials,
                shrink_receipt=ach_result.witness.shrink_receipt,
                include_blood_skeleton=not bool(args.no_blood_skeleton),
            )
    except (ValueError, SyntaxError, TypeError) as exc:
        recorded = _emit_cli_activation(
            subcommand="compile-pcc",
            changed=False,
            before=f"script_id={script_id},effects={list(effects)}",
            after="compile_pcc_failed",
            detail={"error_type": type(exc).__name__, "error": str(exc)},
        )
        err_payload = {
            "ok": False,
            "command": "compile-pcc",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "activation_recorded": recorded,
        }
        _emit_error(err_payload, as_json=as_json)
        return 1

    if not ach_result.passed_all_gates:
        recorded = _emit_cli_activation(
            subcommand="compile-pcc",
            changed=False,
            before=f"script_id={script_id}",
            after="ach_gates_failed",
            detail={
                "mutation_kill_score": ach_result.witness.mutation_kill_score,
                "holdout_kill_score": ach_result.witness.holdout_kill_score,
            },
        )
        diag_payload = {
            "ok": False,
            "command": "compile-pcc",
            "passed_all_gates": False,
            "ach_witness": ach_result.witness.to_dict(),
            "activation_recorded": recorded,
        }
        if as_json:
            _emit_json(diag_payload)
        else:
            print(
                f"frontier-pcc compile-pcc [FAIL] script_id={script_id} "
                f"kill_score={ach_result.witness.mutation_kill_score:.3f} "
                f"holdout_score={ach_result.witness.holdout_kill_score:.3f} "
                f"activation_recorded={recorded}"
            )
        return 1

    env_dict = envelope.to_dict()
    out_str: str | None = None
    if args.out:
        out_path = _write_json_file(args.out, env_dict)
        out_str = str(out_path)

    recorded = _emit_cli_activation(
        subcommand="compile-pcc",
        changed=True,
        before=f"script_id={script_id},trials={trials}",
        after=f"binding_hash={envelope.binding.binding_hash[:16]}",
        detail={
            "script_id": script_id,
            "binding_hash": envelope.binding.binding_hash,
            "canonical_ir_sha256": envelope.s0_contract_ir.canonical_ir_sha256,
            "out": out_str,
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "compile-pcc",
        "script_id": script_id,
        "binding_hash": envelope.binding.binding_hash,
        "canonical_ir_sha256": envelope.s0_contract_ir.canonical_ir_sha256,
        "out": out_str,
        "envelope": env_dict,
        "activation_recorded": recorded,
    }
    if as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-pcc compile-pcc [PASS] script_id={script_id} "
            f"binding_hash={envelope.binding.binding_hash[:16]}... "
            f"ir_sha256={envelope.s0_contract_ir.canonical_ir_sha256[:16]}... "
            f"out={out_str} activation_recorded={recorded}"
        )
    return 0


def _run_self_verify_crucible(args: argparse.Namespace, *, as_json: bool) -> int:
    ach_mod = _lazy_import(_MOD_ACH)
    pcc_mod = _lazy_import(_MOD_PCC)
    if ach_mod is None or pcc_mod is None:
        missing = _MOD_ACH if ach_mod is None else _MOD_PCC
        recorded = _emit_cli_activation(
            subcommand="verify",
            changed=False,
            before="mode=self_verify_crucible",
            after="module_unavailable",
            detail={"module": missing, "available": False},
        )
        err = {
            "ok": False,
            "command": "verify",
            "mode": "self_verify_crucible",
            "error_type": "ModuleUnavailable",
            "error": f"Required module not available: {missing}",
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1

    ach_result = ach_mod.synthesize_ach_mutation_pbt(
        _SELF_VERIFY_SOURCE,
        module_name="pcc_self_verify_validator",
        contract_description="pure boundary validator",
        seed=42,
        trials=25,
    )
    envelope = pcc_mod.compile_proof_carrying_smartscript(
        "pcc_self_verify_validator",
        _SELF_VERIFY_SOURCE,
        spec={"contract": "pure boundary validator", "script_id": "pcc_self_verify_validator"},
        ach_witness=ach_result.witness,
        effect_signature=(),
        seed=42,
        trials=25,
        shrink_receipt=ach_result.witness.shrink_receipt,
        include_blood_skeleton=True,
    )
    positive = pcc_mod.verify_proof_envelope(
        envelope,
        no_cache=True,
        strict_binding=bool(args.strict_binding),
        replay_pbt=bool(args.replay_pbt),
        replay_mutation_checks=bool(args.replay_mutations),
    )

    tampered_source = _SELF_VERIFY_SOURCE.replace("limit: int = 10", "limit: int = 11", 1)
    tampered = pcc_mod.verify_proof_envelope(
        envelope,
        target_source=tampered_source,
        no_cache=True,
        strict_binding=True,
    )

    escape_rejected = False
    escape_error = ""
    try:
        pcc_mod.compile_proof_carrying_smartscript(
            "bad_escape",
            _EFFECT_ESCAPE_SOURCE,
            spec={"contract": "pure"},
            effect_signature=(),
        )
    except ValueError as exc:
        escape_rejected = True
        escape_error = str(exc)

    ok = bool(
        ach_result.witness.compiles_cleanly
        and ach_result.witness.original_passed
        and ach_result.passed_all_gates
        and positive.valid
        and (not tampered.valid)
        and escape_rejected
    )
    recorded = _emit_cli_activation(
        subcommand="verify",
        changed=ok,
        before="mode=self_verify_crucible",
        after=f"ok={ok},positive={positive.valid},tamper_rejected={not tampered.valid},escape_rejected={escape_rejected}",
        detail={
            "mode": "self_verify_crucible",
            "binding_hash": envelope.binding.binding_hash,
            "canonical_ir_sha256": envelope.s0_contract_ir.canonical_ir_sha256,
        },
    )
    payload: dict[str, Any] = {
        "ok": ok,
        "command": "verify",
        "mode": "self_verify_crucible",
        "positive_probe": positive.to_dict(),
        "negative_probes": {
            "tamper_1byte": {
                "rejected": not tampered.valid,
                "violations": list(tampered.violations),
            },
            "effect_escape_subprocess": {
                "rejected": escape_rejected,
                "error": escape_error,
            },
        },
        "ach_witness": ach_result.witness.to_dict(),
        "binding_hash": envelope.binding.binding_hash,
        "canonical_ir_sha256": envelope.s0_contract_ir.canonical_ir_sha256,
        "activation_recorded": recorded,
    }
    if as_json:
        _emit_json(payload)
    else:
        status_label = "PASS" if ok else "FAIL"
        print(
            f"frontier-pcc verify [self_verify_crucible:{status_label}] "
            f"ach_gates={ach_result.passed_all_gates} "
            f"positive={positive.valid} "
            f"tamper_rejected={not tampered.valid} "
            f"escape_rejected={escape_rejected} "
            f"activation_recorded={recorded}"
        )
    return 0 if ok else 1


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    if not args.envelope:
        return _run_self_verify_crucible(args, as_json=as_json)

    try:
        _, envelope_dict = _read_json_dict_file(args.envelope, label="envelope")
        target_path: Path | None = None
        if args.target:
            target_path, _ = _read_text_file(args.target, label="target")
    except (TypeError, ValueError) as exc:
        err = {
            "ok": False,
            "command": "verify",
            "mode": "envelope_verify",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 2

    pcc_mod = _lazy_import(_MOD_PCC)
    if pcc_mod is None:
        recorded = _emit_cli_activation(
            subcommand="verify",
            changed=False,
            before=f"envelope={args.envelope}",
            after="module_unavailable",
            detail={"module": _MOD_PCC, "available": False},
        )
        err = {
            "ok": False,
            "command": "verify",
            "mode": "envelope_verify",
            "error_type": "ModuleUnavailable",
            "error": f"Required module not available: {_MOD_PCC}",
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = pcc_mod.verify_proof_envelope(
                envelope_dict,
                target_source=target_path,
                no_cache=bool(args.no_cache),
                strict_binding=bool(args.strict_binding),
                replay_pbt=bool(args.replay_pbt),
                replay_mutation_checks=bool(args.replay_mutations),
            )
    except (ValueError, SyntaxError, TypeError) as exc:
        recorded = _emit_cli_activation(
            subcommand="verify",
            changed=False,
            before=f"envelope={args.envelope}",
            after="verify_failed",
            detail={"error_type": type(exc).__name__, "error": str(exc)},
        )
        err = {
            "ok": False,
            "command": "verify",
            "mode": "envelope_verify",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "activation_recorded": recorded,
        }
        _emit_error(err, as_json=as_json)
        return 1
    recorded = _emit_cli_activation(
        subcommand="verify",
        changed=bool(result.valid),
        before=f"envelope={args.envelope}",
        after=f"valid={result.valid},violations={len(result.violations)}",
        detail={
            "mode": "envelope_verify",
            "script_id": result.script_id,
            "valid": result.valid,
            "violations": list(result.violations),
        },
    )
    payload: dict[str, Any] = {
        "ok": bool(result.valid),
        "command": "verify",
        "mode": "envelope_verify",
        "verification": result.to_dict(),
        "activation_recorded": recorded,
    }
    if as_json:
        _emit_json(payload)
    else:
        status_label = "PASS" if result.valid else "FAIL"
        print(
            f"frontier-pcc verify [envelope_verify:{status_label}] "
            f"script_id={result.script_id} "
            f"violations={len(result.violations)} "
            f"activation_recorded={recorded}"
        )
    return 0 if result.valid else 1


def _handle_status(*, as_json: bool) -> int:
    ach_info = _check_module_spec(_MOD_ACH)
    pcc_info = _check_module_spec(_MOD_PCC)

    pcc_metadata: dict[str, Any] = {}
    if pcc_info["available"]:
        pcc_mod = _lazy_import(_MOD_PCC)
        if pcc_mod is not None:
            pcc_metadata = {
                "CHECKER_VERSION": getattr(pcc_mod, "CHECKER_VERSION", None),
                "S0_CONTRACT_IR_SCHEMA": getattr(pcc_mod, "S0_CONTRACT_IR_SCHEMA", None),
                "SCHEMA_VERSION": getattr(pcc_mod, "SCHEMA_VERSION", None),
            }
    pcc_info["metadata"] = pcc_metadata

    ach_metadata: dict[str, Any] = {}
    if ach_info["available"]:
        ach_mod = _lazy_import(_MOD_ACH)
        if ach_mod is not None:
            ach_metadata = {
                "SCHEMA_VERSION": getattr(ach_mod, "SCHEMA_VERSION", None),
            }
    ach_info["metadata"] = ach_metadata

    consumers = {
        mod_path: _check_module_spec(mod_path)
        for mod_path in _CONSUMER_MODULES
    }
    available_organs = sum(1 for info in (ach_info, pcc_info) if info["available"])
    recorded = _emit_cli_activation(
        subcommand="status",
        changed=False,
        before="organs=2",
        after=f"available={available_organs}",
        detail={
            "available_organs": available_organs,
            "consumers_available": sum(1 for c in consumers.values() if c["available"]),
        },
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "organs": {
            "ach_mutation_synthesizer": ach_info,
            "proof_carrying_smartscript": pcc_info,
        },
        "consumers": consumers,
        "activation_recorded": recorded,
    }
    if as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-pcc status: organs={available_organs}/2 "
            f"ach={ach_info['available']} pcc={pcc_info['available']} "
            f"checker_version={pcc_metadata.get('CHECKER_VERSION')} "
            f"consumers={sum(1 for c in consumers.values() if c['available'])}/{len(consumers)} "
            f"activation_recorded={recorded}"
        )
    return 0


def cmd_frontier_pcc(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "pcc_cmd", "status") or "status")
    if subcmd == "ach-synth":
        return _handle_ach_synth(args, as_json=as_json)
    if subcmd == "compile-pcc":
        return _handle_compile_pcc(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-pcc subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-pcc",
        help="Frontier F3 Proof-Carrying SmartScript Compiler, Verifier & Meta-ACH PBT Synthesizer",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_pcc, pcc_cmd="status")
    sub = p_root.add_subparsers(dest="pcc_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_ach = sub.add_parser(
        "ach-synth",
        help="Run Meta-ACH mutation-guided PBT synthesis against a Python target file.",
    )
    p_ach.add_argument("--target", required=True, help="Path to Python target file.")
    p_ach.add_argument("--contract", default="", help="Optional contract description.")
    p_ach.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    p_ach.add_argument("--trials", type=int, default=25, help="PBT probe trials (default: 25).")
    p_ach.add_argument(
        "--holdout-fraction",
        type=float,
        default=0.3,
        help="Holdout mutant fraction in [0.0, 1.0) (default: 0.3).",
    )
    p_ach.add_argument(
        "--min-kill-score",
        type=float,
        default=0.80,
        help="Minimum mutation kill score in [0.0, 1.0] (default: 0.80).",
    )
    p_ach.add_argument("--out", default=None, help="Optional path to write JSON payload.")
    _add_json_flag(p_ach)
    p_ach.set_defaults(func=cmd_frontier_pcc, pcc_cmd="ach-synth")

    p_compile = sub.add_parser(
        "compile-pcc",
        help="Compile a Python target into a ProofCarryingSmartScriptV1 envelope.",
    )
    p_compile.add_argument("--target", required=True, help="Path to Python target file.")
    p_compile.add_argument(
        "--script-id",
        default=None,
        help="Script identifier (default: target filename stem).",
    )
    p_compile.add_argument("--contract", default="", help="Optional contract description.")
    p_compile.add_argument(
        "--spec-file",
        default=None,
        help="Optional path to JSON object describing the script spec.",
    )
    p_compile.add_argument("--effects", default="", help="Comma-separated declared effect signature.")
    p_compile.add_argument("--assumptions", default="", help="Comma-separated proof assumptions.")
    p_compile.add_argument("--lineage", default="root", help="Proof lineage identifier (default: root).")
    p_compile.add_argument(
        "--mutation-parent",
        default="none",
        help="Mutation parent identifier (default: none).",
    )
    p_compile.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    p_compile.add_argument("--trials", type=int, default=25, help="PBT probe trials (default: 25).")
    p_compile.add_argument(
        "--no-blood-skeleton",
        action="store_true",
        help="Omit Blood S0 invariant skeleton from the compiled envelope.",
    )
    p_compile.add_argument("--out", default=None, help="Optional path to write envelope JSON.")
    _add_json_flag(p_compile)
    p_compile.set_defaults(func=cmd_frontier_pcc, pcc_cmd="compile-pcc")

    p_verify = sub.add_parser(
        "verify",
        help="Verify a ProofCarryingSmartScriptV1 envelope or run the live self-verify crucible.",
    )
    p_verify.add_argument("--envelope", default=None, help="Path to compiled envelope JSON file.")
    p_verify.add_argument("--target", default=None, help="Optional path to target Python source file.")
    p_verify.add_argument(
        "--strict-binding",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Require strict source/AST/spec binding checks (default: true).",
    )
    p_verify.add_argument(
        "--no-cache",
        action="store_true",
        default=True,
        help="Verify fresh without cache (default: true).",
    )
    p_verify.add_argument(
        "--replay-pbt",
        action="store_true",
        default=False,
        help="Replay PBT witness verification.",
    )
    p_verify.add_argument(
        "--replay-mutations",
        action="store_true",
        default=False,
        help="Replay negative mutation checks.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit non-zero when verification violations are detected.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_pcc, pcc_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report live availability and metadata for Frontier F3 PCC organs.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_pcc, pcc_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-pcc",
    help="Frontier F3 Proof-Carrying SmartScript Compiler, Verifier & Meta-ACH PBT Synthesizer",
    register_parser=register_parser,
    handler=cmd_frontier_pcc,
    group="frontier",
)
