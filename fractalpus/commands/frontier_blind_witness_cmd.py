"""Cellular CLI command: ``fractalpus frontier-blind-witness``.

Provides lazy-loaded CLI access to the Frontier R3 organs:
- ``fractalpus.frontier.blind_witness_quarantine``
- ``fractalpus.neuro_pbt.expectation_coverage_diff``

CRITICAL: Both R3 organ modules are imported lazily inside handlers and
helpers so CLI startup stays fast and unaffected when optional sibling modules
are absent.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import inspect
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_blind_witness_cmd"
CONSUMER_ID = "fractalpus.cli"

_MOD_QUARANTINE = "fractalpus.frontier.blind_witness_quarantine"
_MOD_EXPECTATION_DIFF = "fractalpus.neuro_pbt.expectation_coverage_diff"

_ORGAN_MODULES: dict[str, str] = {
    "blind_witness_quarantine": _MOD_QUARANTINE,
    "expectation_coverage_diff": _MOD_EXPECTATION_DIFF,
}

_SCHEMA_VERSIONS: tuple[str, ...] = (
    "GraderEnvelopeV1",
    "QuarantineReceiptV1",
    "ExpectationDiffReportV1",
)


def _build_decision_contract_and_effect(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build DecisionContractV1 and DecisionEffectV1 payloads for ledger emission."""
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-blind-witness {phase}",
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
    return decision_contract, decision_effect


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
    decision_contract, decision_effect = _build_decision_contract_and_effect(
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
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        return decision_contract, decision_effect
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
    prefix: str = "frontier-blind-witness",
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


def _to_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return dict(obj)
    to_dict_fn = getattr(obj, "to_dict", None)
    if callable(to_dict_fn):
        result = to_dict_fn()
        if isinstance(result, dict):
            return result
    return {"value": obj}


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


def _invoke_with_signature(
    fn: Any,
    /,
    *args: Any,
    candidate_kwargs: dict[str, Any],
) -> Any:
    """Invoke ``fn`` passing only keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        filtered = {k: v for k, v in candidate_kwargs.items() if v is not None}
        return fn(*args, **filtered)

    has_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )
    accepted_kw: dict[str, Any] = {}
    for key, value in candidate_kwargs.items():
        if value is None:
            continue
        if has_var_kw:
            accepted_kw[key] = value
            continue
        param = sig.parameters.get(key)
        if param is not None and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            accepted_kw[key] = value
    return fn(*args, **accepted_kw)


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
        "error": f"Optional R3 organ module not installed: {module_path}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={module_path}",
        after="available=false",
        receipt_id=f"fbw-{command}-unavailable",
        changed=False,
        detail={"module": module_path, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _handle_seal_grader(args: argparse.Namespace, *, as_json: bool) -> int:
    rubric_json = getattr(args, "rubric_json", None)
    rubric_file = getattr(args, "rubric_file", None)
    if rubric_json is not None and rubric_file is not None:
        err = {
            "ok": False,
            "command": "seal-grader",
            "error_type": "ValueError",
            "error": "Specify either --rubric-json or --rubric-file, not both.",
        }
        _emit_error(err, as_json=as_json)
        return 1

    mod = _lazy_import_module(_MOD_QUARANTINE)
    if mod is None:
        return _unavailable_response(
            command="seal-grader",
            module_path=_MOD_QUARANTINE,
            as_json=as_json,
        )

    try:
        rubric = _load_json_source(rubric_json, rubric_file, label="rubric", default=None)
        env = _load_json_source(
            getattr(args, "env_json", None),
            None,
            label="env",
            default=None,
        )
        bundle_id = str(getattr(args, "bundle_id", "default-bundle"))
        if rubric is None:
            rubric = {
                "rubric_id": f"{bundle_id}-default",
                "thresholds": {},
                "required_checks": [],
                "environment_policy": {},
            }
        grader_dir = Path(str(getattr(args, "grader_dir")))
        solver_workspace_raw = getattr(args, "solver_workspace", None)
        solver_workspace = Path(str(solver_workspace_raw)) if solver_workspace_raw else None

        envelope = _invoke_with_signature(
            mod.seal_grader_bundle,
            grader_dir,
            candidate_kwargs={
                "bundle_id": bundle_id,
                "rubric": rubric,
                "environment_policy": env,
                "solver_workspace": solver_workspace,
            },
        )
        envelope_dict = _to_dict(envelope)

        output_raw = getattr(args, "output", None)
        if output_raw:
            out_path = Path(str(output_raw))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            to_json_fn = getattr(envelope, "to_json", None)
            if callable(to_json_fn):
                serialized = to_json_fn()
            else:
                serialized = json.dumps(envelope_dict, indent=2, sort_keys=True)
            out_path.write_text(str(serialized), encoding="utf-8")

        payload: dict[str, Any] = {
            **envelope_dict,
            "ok": True,
            "command": "seal-grader",
            "envelope": envelope_dict,
        }
        if output_raw:
            payload["output"] = str(output_raw)

        _emit_cli_activation(
            phase="seal-grader",
            before=f"bundle_id={bundle_id},grader_dir={grader_dir}",
            after="sealed",
            receipt_id=f"fbw-seal:{_sha256_hex(envelope_dict)[:16]}",
            changed=True,
            detail={
                "bundle_id": bundle_id,
                "output": str(output_raw) if output_raw else None,
            },
        )
        _emit(payload, as_json=as_json)
        return 0
    except Exception as exc:
        err = {
            "ok": False,
            "command": "seal-grader",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _load_grader_envelope(mod: Any, envelope_path: Path) -> Any:
    if not envelope_path.is_file():
        raise ValueError(f"Envelope file not found: {envelope_path}")
    text = envelope_path.read_text(encoding="utf-8")
    env_cls = getattr(mod, "GraderEnvelopeV1", None)
    if env_cls is not None:
        from_json_fn = getattr(env_cls, "from_json", None)
        if callable(from_json_fn):
            return from_json_fn(text)
        from_dict_fn = getattr(env_cls, "from_dict", None)
        if callable(from_dict_fn):
            return from_dict_fn(json.loads(text))
    return json.loads(text)


def _handle_verify_grader(args: argparse.Namespace, *, as_json: bool) -> int:
    rubric_json = getattr(args, "rubric_json", None)
    rubric_file = getattr(args, "rubric_file", None)
    if rubric_json is not None and rubric_file is not None:
        err = {
            "ok": False,
            "command": "verify-grader",
            "error_type": "ValueError",
            "error": "Specify either --rubric-json or --rubric-file, not both.",
        }
        _emit_error(err, as_json=as_json)
        return 1

    mod = _lazy_import_module(_MOD_QUARANTINE)
    if mod is None:
        return _unavailable_response(
            command="verify-grader",
            module_path=_MOD_QUARANTINE,
            as_json=as_json,
        )

    try:
        envelope_path = Path(str(getattr(args, "envelope")))
        grader_dir = Path(str(getattr(args, "grader_dir")))
        envelope = _load_grader_envelope(mod, envelope_path)
        rubric = _load_json_source(rubric_json, rubric_file, label="rubric", default=None)
        env = _load_json_source(
            getattr(args, "env_json", None),
            None,
            label="env",
            default=None,
        )
        solver_workspace_raw = getattr(args, "solver_workspace", None)
        solver_workspace = Path(str(solver_workspace_raw)) if solver_workspace_raw else None
        solver_touched = list(getattr(args, "solver_touched", []) or [])
        rerun_digests = list(getattr(args, "rerun_digest", []) or [])
        fail_on_quarantine = bool(getattr(args, "fail_on_quarantine", False))

        receipt = _invoke_with_signature(
            mod.verify_grader_bundle,
            envelope,
            grader_dir,
            candidate_kwargs={
                "current_rubric": rubric,
                "current_env_policy": env,
                "solver_workspace": solver_workspace,
                "solver_touched_paths": solver_touched if solver_touched else None,
                "rerun_digests": rerun_digests if rerun_digests else None,
            },
        )
        receipt_dict = _to_dict(receipt)
        quarantined = bool(getattr(receipt, "quarantined", receipt_dict.get("quarantined", False)))

        payload: dict[str, Any] = {
            **receipt_dict,
            "ok": True,
            "command": "verify-grader",
            "receipt": receipt_dict,
        }
        _emit_cli_activation(
            phase="verify-grader",
            before=f"envelope={envelope_path},grader_dir={grader_dir}",
            after=f"quarantined={quarantined}",
            receipt_id=f"fbw-verify-grader:{_sha256_hex(receipt_dict)[:16]}",
            changed=quarantined,
            detail={"quarantined": quarantined, "fail_on_quarantine": fail_on_quarantine},
        )
        _emit(payload, as_json=as_json)
        if fail_on_quarantine and quarantined:
            return 1
        return 0
    except Exception as exc:
        err = {
            "ok": False,
            "command": "verify-grader",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _handle_diff_expectations(args: argparse.Namespace, *, as_json: bool) -> int:
    before = getattr(args, "before", None)
    after = getattr(args, "after", None)
    file_label = getattr(args, "file_label", None)
    audit_paths = list(getattr(args, "audit_path", []) or [])
    git_range = getattr(args, "git_range", None)
    repo_root_raw = getattr(args, "repo_root", None)
    fail_on_block = bool(getattr(args, "fail_on_block", False))

    has_before = before is not None
    has_after = after is not None
    has_source_mode = has_before or has_after
    has_audit_mode = len(audit_paths) > 0
    has_git_mode = git_range is not None

    active_modes = sum((has_source_mode, has_audit_mode, has_git_mode))
    if active_modes == 0:
        err = {
            "ok": False,
            "command": "diff-expectations",
            "error_type": "ValueError",
            "error": "Specify one mode: (--before and --after), --audit-path, or --git-range.",
        }
        _emit_error(err, as_json=as_json)
        return 1
    if active_modes > 1:
        err = {
            "ok": False,
            "command": "diff-expectations",
            "error_type": "ValueError",
            "error": "Modes (--before/--after, --audit-path, --git-range) are mutually exclusive.",
        }
        _emit_error(err, as_json=as_json)
        return 1
    if has_source_mode and not (has_before and has_after):
        err = {
            "ok": False,
            "command": "diff-expectations",
            "error_type": "ValueError",
            "error": "Both --before and --after are required for source diff mode.",
        }
        _emit_error(err, as_json=as_json)
        return 1

    mod = _lazy_import_module(_MOD_EXPECTATION_DIFF)
    if mod is None:
        return _unavailable_response(
            command="diff-expectations",
            module_path=_MOD_EXPECTATION_DIFF,
            as_json=as_json,
        )

    try:
        if has_source_mode:
            mode = "source"
            before_path = Path(str(before))
            after_path = Path(str(after))
            if not before_path.is_file():
                raise ValueError(f"--before file not found: {before_path}")
            if not after_path.is_file():
                raise ValueError(f"--after file not found: {after_path}")
            before_src = before_path.read_text(encoding="utf-8")
            after_src = after_path.read_text(encoding="utf-8")
            report = _invoke_with_signature(
                mod.diff_test_source,
                before_src,
                after_src,
                candidate_kwargs={"file_path": file_label},
            )
        elif has_audit_mode:
            mode = "audit"
            report = mod.audit_test_suite_for_mock_tautologies(audit_paths)
        else:
            mode = "git"
            repo_root = Path(str(repo_root_raw)) if repo_root_raw else None
            git_range_str = str(git_range)
            if ".." in git_range_str:
                base_part, head_part = git_range_str.split("..", 1)
                base_ref = base_part.strip() or "HEAD~1"
                head_ref = head_part.strip() or "HEAD"
            else:
                base_ref, head_ref = "HEAD~1", "HEAD"
            report = _invoke_with_signature(
                mod.diff_git_range,
                repo_root or Path.cwd(),
                candidate_kwargs={"base_ref": base_ref, "head_ref": head_ref},
            )

        report_dict = _to_dict(report)
        blocked = bool(getattr(report, "blocked", report_dict.get("blocked", False)))

        payload: dict[str, Any] = {
            **report_dict,
            "ok": True,
            "command": "diff-expectations",
            "mode": mode,
            "blocked": blocked,
        }
        _emit_cli_activation(
            phase="diff-expectations",
            before=f"mode={mode}",
            after=f"blocked={blocked}",
            receipt_id=f"fbw-diff:{_sha256_hex(report_dict)[:16]}",
            changed=blocked,
            detail={"mode": mode, "blocked": blocked, "fail_on_block": fail_on_block},
        )
        _emit(payload, as_json=as_json)
        if fail_on_block and blocked:
            return 1
        return 0
    except Exception as exc:
        err = {
            "ok": False,
            "command": "diff-expectations",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit_error(err, as_json=as_json)
        return 1


def _run_organ_self_verify(module_path: str) -> tuple[bool, bool, dict[str, Any]]:
    """Run ``run_self_verification()`` for an organ module.

    Returns ``(available, passed, result_dict)``.
    """
    mod = _lazy_import_module(module_path)
    if mod is None:
        return (
            False,
            False,
            {
                "available": False,
                "ok": False,
                "module": module_path,
                "error_type": "ModuleUnavailable",
                "error": f"Optional R3 organ module not installed: {module_path}",
            },
        )
    try:
        raw = mod.run_self_verification()
        result_dict = _to_dict(raw)
        if "ok" in result_dict:
            passed = bool(result_dict["ok"])
        elif "passed" in result_dict:
            passed = bool(result_dict["passed"])
        else:
            passed = bool(getattr(raw, "ok", getattr(raw, "passed", True)))
        result_dict.setdefault("available", True)
        result_dict.setdefault("ok", passed)
        return (True, passed, result_dict)
    except Exception as exc:
        return (
            True,
            False,
            {
                "available": True,
                "ok": False,
                "module": module_path,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))

    q_avail, q_ok, q_res = _run_organ_self_verify(_MOD_QUARANTINE)
    e_avail, e_ok, e_res = _run_organ_self_verify(_MOD_EXPECTATION_DIFF)

    both_available = q_avail and e_avail
    overall_ok = both_available and q_ok and e_ok

    decision_contract, decision_effect = _emit_cli_activation(
        phase="verify",
        before=f"organs={len(_ORGAN_MODULES)}",
        after=f"ok={overall_ok},available={int(q_avail) + int(e_avail)}",
        receipt_id=f"fbw-verify:{_sha256_hex({'q': q_res, 'e': e_res})[:16]}",
        changed=False,
        detail={
            "ok": overall_ok,
            "blind_witness_quarantine_available": q_avail,
            "expectation_coverage_diff_available": e_avail,
        },
    )

    payload: dict[str, Any] = {
        "schema_version": "FrontierR3VerifyReportV1",
        "ok": overall_ok,
        "command": "verify",
        "organs": {
            "blind_witness_quarantine": q_res,
            "expectation_coverage_diff": e_res,
        },
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    _emit(payload, as_json=as_json)

    if not both_available:
        return 1
    if fail_on_violation and not overall_ok:
        return 1
    return 0


def _handle_status(*, as_json: bool) -> int:
    organs = {key: _check_organ_spec(mod_path) for key, mod_path in _ORGAN_MODULES.items()}
    available_count = sum(1 for info in organs.values() if info["available"])
    total_organs = len(organs)
    all_available = available_count == total_organs

    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "cli_discovery_healthy": True,
        "organs": organs,
        "schema_versions": list(_SCHEMA_VERSIONS),
        "all_organs_available": all_available,
        "available_count": available_count,
        "total_organs": total_organs,
    }
    _emit_cli_activation(
        phase="status",
        before=f"total={total_organs}",
        after=f"available={available_count}",
        receipt_id=f"fbw-status:{available_count}/{total_organs}",
        changed=False,
        detail={"available_count": available_count, "total_organs": total_organs},
    )
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_blind_witness(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fbw_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "seal-grader":
        return _handle_seal_grader(args, as_json=as_json)
    if subcmd == "verify-grader":
        return _handle_verify_grader(args, as_json=as_json)
    if subcmd == "diff-expectations":
        return _handle_diff_expectations(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(as_json=as_json)

    err = {
        "ok": False,
        "command": subcmd,
        "error_type": "ValueError",
        "error": f"Unknown frontier-blind-witness subcommand: {subcmd!r}",
    }
    _emit_error(err, as_json=as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-blind-witness",
        help="Frontier R3 Blind-Witness Grader Quarantine & AST Expectation Coverage Diff",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="status")
    sub = p_root.add_subparsers(dest="fbw_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_seal = sub.add_parser(
        "seal-grader",
        help="Seal a grader bundle into a GraderEnvelopeV1 manifest.",
    )
    p_seal.add_argument("--grader-dir", required=True, help="Path to grader bundle directory.")
    p_seal.add_argument(
        "--bundle-id",
        default="default-bundle",
        help="Bundle identifier (default: default-bundle).",
    )
    p_seal.add_argument("--rubric-json", default=None, help="Inline JSON rubric payload.")
    p_seal.add_argument("--rubric-file", default=None, help="Path to JSON rubric file.")
    p_seal.add_argument("--env-json", default=None, help="Inline JSON environment constraints.")
    p_seal.add_argument("--solver-workspace", default=None, help="Path to solver workspace directory.")
    p_seal.add_argument("--output", default=None, help="Optional output path for serialized envelope JSON.")
    _add_json_flag(p_seal)
    p_seal.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="seal-grader")

    p_verify_grader = sub.add_parser(
        "verify-grader",
        help="Verify a grader bundle against a sealed GraderEnvelopeV1.",
    )
    p_verify_grader.add_argument("--envelope", required=True, help="Path to sealed GraderEnvelopeV1 JSON file.")
    p_verify_grader.add_argument("--grader-dir", required=True, help="Path to grader bundle directory.")
    p_verify_grader.add_argument("--rubric-json", default=None, help="Inline JSON rubric payload.")
    p_verify_grader.add_argument("--rubric-file", default=None, help="Path to JSON rubric file.")
    p_verify_grader.add_argument("--env-json", default=None, help="Inline JSON environment constraints.")
    p_verify_grader.add_argument(
        "--solver-workspace",
        default=None,
        help="Path to solver workspace directory.",
    )
    p_verify_grader.add_argument(
        "--solver-touched",
        action="append",
        default=[],
        help="Path touched by the solver (repeatable).",
    )
    p_verify_grader.add_argument(
        "--rerun-digest",
        action="append",
        default=[],
        help="Deterministic rerun digest to cross-check (repeatable).",
    )
    p_verify_grader.add_argument(
        "--fail-on-quarantine",
        action="store_true",
        help="Exit with code 1 if the receipt indicates quarantine.",
    )
    _add_json_flag(p_verify_grader)
    p_verify_grader.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="verify-grader")

    p_diff = sub.add_parser(
        "diff-expectations",
        help="Run AST expectation coverage diff or mock-tautology audit.",
    )
    p_diff.add_argument("--before", default=None, help="Path to baseline test source file.")
    p_diff.add_argument("--after", default=None, help="Path to modified test source file.")
    p_diff.add_argument("--file-label", default=None, help="Optional file label for source diff mode.")
    p_diff.add_argument(
        "--audit-path",
        action="append",
        default=[],
        help="Test file or directory to audit for mock tautologies (repeatable).",
    )
    p_diff.add_argument("--git-range", default=None, help="Git revision range to diff.")
    p_diff.add_argument("--repo-root", default=None, help="Optional repository root for --git-range.")
    p_diff.add_argument(
        "--fail-on-block",
        action="store_true",
        help="Exit with code 1 if the report is blocked.",
    )
    _add_json_flag(p_diff)
    p_diff.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="diff-expectations")

    p_verify = sub.add_parser(
        "verify",
        help="Run Frontier R3 self-verification checks across both organs.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if self-verification reports a violation.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report availability of all Frontier R3 organs.",
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_blind_witness, fbw_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-blind-witness",
    help="Frontier R3 Blind-Witness Grader Quarantine & AST Expectation Coverage Diff",
    register_parser=register_parser,
    handler=cmd_frontier_blind_witness,
    group="frontier",
)
