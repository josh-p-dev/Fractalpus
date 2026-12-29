"""Cellular CLI command: ``fractalpus frontier-cognition``.

Provides lazy-loaded CLI access to the Rev66 Frontier Cognition Mesh engines:
- SS-01: ``fractalpus.cognition.authority_ladder``
- SS-02: ``fractalpus.cognition.owner_cognition_mesh``
- SS-08: ``fractalpus.cognition.sde_cascade_router``

Engine modules are imported lazily inside handlers so CLI startup remains fast.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_cognition_cmd"
CONSUMER_ID = "fractalpus.cli"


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
        "activation_mechanism": f"cli:fractalpus frontier-cognition {phase}",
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


def _sha256_hex(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"frontier-cognition error ({err_type}): {err_msg}", file=sys.stderr)


def _error_response(
    *,
    command: str,
    exc: BaseException,
    as_json: bool,
    exit_code: int = 2,
) -> int:
    decision_contract, decision_effect = _emit_cli_activation(
        phase=command,
        before="input",
        after=f"error={type(exc).__name__}",
        receipt_id=f"fcog-{command}-error",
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


def _load_input_json(raw: str | None) -> Any:
    """Cross-OS safe JSON loader: inline JSON checked BEFORE Path.is_file()."""
    if raw is None or not str(raw).strip():
        raise ValueError("--input-json is required and must be inline JSON or a JSON file path.")
    text = str(raw)
    if text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid inline JSON for --input-json: {exc}") from exc
    try:
        candidate = Path(text)
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    except OSError:
        pass
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in file '{text}': {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid --input-json value (neither valid JSON nor readable file): {exc}") from exc


def _handle_ladder_check(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        from fractalpus.cognition import authority_ladder as mod

        data = _load_input_json(getattr(args, "input_json", None))
        if isinstance(data, list):
            raw_directives = data
            deliverable = None
        elif isinstance(data, dict):
            raw_directives = data.get("directives", [])
            deliverable = data.get("deliverable")
        else:
            raise ValueError("--input-json must be a JSON object or array of directives.")

        directives = [mod.Directive.from_dict(item) for item in raw_directives]
        resolution = mod.resolve_precedence(directives)
        coverage = (
            mod.verify_obligation_coverage(directives, deliverable).to_dict()
            if isinstance(deliverable, dict)
            else None
        )
        ok = resolution.non_dilution_verified and (coverage is None or not coverage["violation"])
        receipt_id = f"fcog-ladder:{resolution.receipt_sha256[:16]}"
        decision_contract, decision_effect = _emit_cli_activation(
            phase="ladder-check",
            before=f"directives={len(directives)}",
            after=f"conflicts={len(resolution.conflicts)},ok={ok}",
            receipt_id=receipt_id,
            changed=len(resolution.conflicts) > 0,
            detail={"directives": len(directives), "conflicts": len(resolution.conflicts)},
        )
        payload: dict[str, Any] = {
            "ok": ok,
            "command": "ladder-check",
            "resolution": resolution.to_dict(),
            "obligation_coverage": coverage,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        return _error_response(command="ladder-check", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="ladder-check", exc=exc, as_json=as_json, exit_code=1)


def _handle_mesh_fuse(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        from fractalpus.cognition import owner_cognition_mesh as mod

        data = _load_input_json(getattr(args, "input_json", None))
        if isinstance(data, list):
            raw_artifacts = data
            raw_claims = None
            policy_from_input = None
        elif isinstance(data, dict):
            raw_artifacts = data.get("artifacts", [])
            raw_claims = data.get("claims")
            policy_from_input = data.get("partial_policy")
        else:
            raise ValueError("--input-json must be a JSON object or array of realm artifacts.")

        partial_policy = getattr(args, "partial_policy", None) or policy_from_input or "quorum"
        artifacts = [mod.RealmArtifact.from_dict(item) for item in raw_artifacts]
        claims = (
            [mod.SituationClaim.from_dict(c) for c in raw_claims]
            if isinstance(raw_claims, list)
            else None
        )
        mesh = mod.OwnerCognitionMesh(partial_policy=partial_policy)
        model = mesh.fuse(artifacts, claims=claims)
        ok = model.validate_schema() and model.status != "failed_closed" and model.citation_report.ok
        receipt_id = f"fcog-mesh:{model.receipt_sha256[:16]}"
        decision_contract, decision_effect = _emit_cli_activation(
            phase="mesh-fuse",
            before=f"realms={len(artifacts)},policy={partial_policy}",
            after=f"status={model.status},disagreements={len(model.disagreements)}",
            receipt_id=receipt_id,
            changed=len(model.disagreements) > 0,
            detail={
                "partial_policy": partial_policy,
                "status": model.status,
                "disagreements": len(model.disagreements),
            },
        )
        payload: dict[str, Any] = {
            "ok": ok,
            "command": "mesh-fuse",
            "situation_model": model.to_dict(),
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        return _error_response(command="mesh-fuse", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="mesh-fuse", exc=exc, as_json=as_json, exit_code=1)


def _handle_cascade_route(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        from fractalpus.cognition import sde_cascade_router as mod

        data = _load_input_json(getattr(args, "input_json", None))
        if isinstance(data, list):
            tasks = [mod.TaskProfile.from_dict(item) for item in data]
            sim = mod.simulate_cascade(tasks)
            result_dict = sim.to_dict()
            receipt_id = f"fcog-cascade:{sim.receipt_sha256[:16]}"
            after = f"tasks={sim.total_tasks},savings={sim.overall_cost_savings_ratio:.3f}"
        elif isinstance(data, dict) and "tasks" in data:
            tasks = [mod.TaskProfile.from_dict(item) for item in data["tasks"]]
            sim = mod.simulate_cascade(tasks)
            result_dict = sim.to_dict()
            receipt_id = f"fcog-cascade:{sim.receipt_sha256[:16]}"
            after = f"tasks={sim.total_tasks},savings={sim.overall_cost_savings_ratio:.3f}"
        elif isinstance(data, dict):
            profile = mod.TaskProfile.from_dict(data)
            decision = mod.SDECascadeRouter().route(profile)
            result_dict = decision.to_dict()
            receipt_id = f"fcog-cascade:{decision.receipt_sha256[:16]}"
            after = f"seat={decision.final_seat},escalated={decision.escalated_to_s2b}"
        else:
            raise ValueError("--input-json must be a task object, {tasks: [...]}, or array of tasks.")

        decision_contract, decision_effect = _emit_cli_activation(
            phase="cascade-route",
            before="size_first_scoring",
            after=after,
            receipt_id=receipt_id,
            changed=True,
            detail={"after": after},
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "cascade-route",
            "result": result_dict,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        return 0
    except (ValueError, KeyError, TypeError) as exc:
        return _error_response(command="cascade-route", exc=exc, as_json=as_json, exit_code=2)
    except Exception as exc:
        return _error_response(command="cascade-route", exc=exc, as_json=as_json, exit_code=1)


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    try:
        from fractalpus.cognition import authority_ladder as mod_ladder
        from fractalpus.cognition import owner_cognition_mesh as mod_mesh
        from fractalpus.cognition import sde_cascade_router as mod_cascade

        fail_on_violation = bool(getattr(args, "fail_on_violation", False))

        ss01 = mod_ladder.verify_ss01_invariants()
        ss02 = mod_mesh.verify_ss02_invariants()
        ss08 = mod_cascade.verify_ss08_invariants()

        ok = bool(ss01.get("ok") and ss02.get("ok") and ss08.get("ok"))
        behavioral_deltas = {
            "ss01_diluted_vs_full_coverage_delta": round(
                float(ss01["full_coverage_verified"]) - float(ss01["diluted_coverage_detected"]),
                6,
            ),
            "ss02_disagreements_preserved": int(ss02["disagreements_preserved"]),
            "ss02_hallucinations_rejected": len(ss02["hallucinated_claims_flagged"]),
            "ss08_checkable_cost_savings_ratio": float(ss08["checkable_cost_savings_ratio"]),
            "ss08_irreversible_escalation_rate": float(ss08["irreversible_escalation_rate"]),
        }
        digest = _sha256_hex({"ss01": ss01, "ss02": ss02, "ss08": ss08, "deltas": behavioral_deltas})
        decision_contract, decision_effect = _emit_cli_activation(
            phase="verify",
            before="invariants=SS-01,SS-02,SS-08",
            after=f"ok={ok}",
            receipt_id=f"fcog-verify:{digest[:16]}",
            changed=False,
            detail={"ok": ok, "behavioral_deltas": behavioral_deltas},
        )
        payload: dict[str, Any] = {
            "ok": ok,
            "command": "verify",
            "ss01": ss01,
            "ss02": ss02,
            "ss08": ss08,
            "behavioral_deltas": behavioral_deltas,
            "digest_sha256": digest,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        _emit(payload, as_json=as_json)
        if not ok and fail_on_violation:
            return 1
        return 0
    except Exception as exc:
        return _error_response(command="verify", exc=exc, as_json=as_json, exit_code=1)


def cmd_frontier_cognition(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fcog_cmd", None) or "verify"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "ladder-check":
        return _handle_ladder_check(args, as_json=as_json)
    if subcmd == "mesh-fuse":
        return _handle_mesh_fuse(args, as_json=as_json)
    if subcmd == "cascade-route":
        return _handle_cascade_route(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)

    return _error_response(
        command=str(subcmd),
        exc=ValueError(f"Unknown frontier-cognition subcommand: {subcmd!r}"),
        as_json=as_json,
        exit_code=2,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-cognition",
        help="Rev66 Frontier Cognition Mesh (SS-01 Standing-Orders Physics, SS-02 Owner Cognition Mesh, SS-08 Size-First SDE Cascade)",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_cognition, fcog_cmd="verify")
    sub = p_root.add_subparsers(dest="fcog_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_ladder = sub.add_parser(
        "ladder-check",
        help="Resolve Tier-1..5 directive precedence and verify obligation coverage (SS-01).",
    )
    p_ladder.add_argument(
        "--input-json",
        required=True,
        help="Inline JSON or path to JSON file with directives (and optional deliverable).",
    )
    _add_json_flag(p_ladder)
    p_ladder.set_defaults(func=cmd_frontier_cognition, fcog_cmd="ladder-check")

    p_mesh = sub.add_parser(
        "mesh-fuse",
        help="Fuse heterogeneous realm artifacts under explicit partial_policy and citation_check (SS-02).",
    )
    p_mesh.add_argument(
        "--input-json",
        required=True,
        help="Inline JSON or path to JSON file with realm artifacts (and optional claims).",
    )
    p_mesh.add_argument(
        "--partial-policy",
        choices=["require_all", "quorum", "best_effort_weighted"],
        default=None,
        help="Override partial_policy mode.",
    )
    _add_json_flag(p_mesh)
    p_mesh.set_defaults(func=cmd_frontier_cognition, fcog_cmd="mesh-fuse")

    p_cascade = sub.add_parser(
        "cascade-route",
        help="Score (irreversibility, checkability, reasoning_depth) and route via Size-First SDE Cascade (SS-08).",
    )
    p_cascade.add_argument(
        "--input-json",
        required=True,
        help="Inline JSON or path to JSON file with a task profile or task list.",
    )
    _add_json_flag(p_cascade)
    p_cascade.set_defaults(func=cmd_frontier_cognition, fcog_cmd="cascade-route")

    p_verify = sub.add_parser(
        "verify",
        help="Run live end-to-end verification of SS-01, SS-02, and SS-08 invariants.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant fails.",
    )
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_cognition, fcog_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-cognition",
    help="Rev66 Frontier Cognition Mesh (SS-01 Standing-Orders Physics, SS-02 Owner Cognition Mesh, SS-08 Size-First SDE Cascade)",
    register_parser=register_parser,
    handler=cmd_frontier_cognition,
    group="frontier",
)
