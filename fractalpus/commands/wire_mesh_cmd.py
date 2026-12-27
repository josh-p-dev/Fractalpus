"""Cellular CLI command: ``fractalpus wire-mesh`` (native Blood wire_mesh portal)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.wire_mesh_portal import (
    WireMeshPortalError,
    emit_wire_mesh_telemetry,
    route_market_tasks,
    route_task,
    run_bench,
    run_parity_check,
)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _resolve_ops_dir(ops_dir_arg: str | None) -> Path | None:
    if ops_dir_arg:
        return Path(ops_dir_arg)
    return None


def _load_market_tasks(raw: str) -> list[dict[str, Any]]:
    text = str(raw).strip()
    if not text:
        raise WireMeshPortalError(
            "--market-tasks-json must not be empty.",
            reason_code="INVALID_REQUEST",
        )
    if text.startswith("@"):
        path_text = text[1:].strip()
        if not path_text:
            raise WireMeshPortalError(
                "Missing file path after '@' in --market-tasks-json.",
                reason_code="INVALID_REQUEST",
            )
        task_path = Path(path_text)
        try:
            payload_text = task_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WireMeshPortalError(
                f"Failed to read market tasks JSON file {task_path}: {exc}",
                reason_code="INVALID_REQUEST",
                detail={"path": str(task_path)},
            ) from exc
    else:
        payload_text = text

    try:
        parsed = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise WireMeshPortalError(
            f"Malformed JSON in --market-tasks-json: {exc.msg}",
            reason_code="INVALID_REQUEST",
            detail={"line": exc.lineno, "column": exc.colno},
        ) from exc
    except (ValueError, OverflowError) as exc:
        raise WireMeshPortalError(
            f"Invalid value in --market-tasks-json: {exc}",
            reason_code="INVALID_REQUEST",
        ) from exc

    if not isinstance(parsed, list):
        raise WireMeshPortalError(
            "--market-tasks-json must decode to a JSON list of task objects.",
            reason_code="INVALID_REQUEST",
            detail={"actual_type": type(parsed).__name__},
        )
    return parsed


def _with_telemetry(
    payload: dict[str, Any],
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    ops_dir: Path | None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    telemetry = emit_wire_mesh_telemetry(
        action=action,
        consumer_id="fractalpus.commands.wire_mesh_cmd.caller",
        activation_mechanism="fractalpus/commands/wire_mesh_cmd.py:cmd_wire_mesh",
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        ops_dir=ops_dir,
        detail=detail,
    )
    out = dict(payload)
    out["decision_contract"] = telemetry["decision_contract"]
    out["decision_effect"] = telemetry["decision_effect"]
    return out


def cmd_wire_mesh(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "wire_mesh_cmd", None) or ""
    as_json = bool(getattr(args, "json", False))
    repo_root = getattr(args, "repo_root", None)
    ops_dir = _resolve_ops_dir(getattr(args, "ops_dir", None))

    try:
        if subcmd == "route":
            route_result = route_task(
                tier=args.tier,
                gear=args.gear,
                files=args.files,
                subsystems=args.subsystems,
                model=getattr(args, "model", None),
                allow_system2_fallback=bool(getattr(args, "allow_system2_fallback", False)),
                shared_contracts=bool(getattr(args, "shared_contracts", False)),
                risk_high=bool(getattr(args, "risk_high", False)),
                sniper_max_files=getattr(args, "sniper_max_files", 0),
                repo_root=repo_root,
            )
            body: dict[str, Any] = {
                "ok": True,
                "command": "route",
                **route_result,
            }
            detail: dict[str, Any] = {
                "tier": route_result["tier"],
                "gear": route_result["gear"],
                "topology": route_result["topology"],
                "engine": route_result["engine"],
            }
            market_raw = getattr(args, "market_tasks_json", None)
            after_state = (
                f"topology={route_result['topology']},model={route_result['selected_model']},"
                f"engine={route_result['engine']}"
            )
            if market_raw is not None:
                market_tasks = _load_market_tasks(market_raw)
                market_result = route_market_tasks(
                    market_tasks,
                    max_total_usd=getattr(args, "max_usd", None),
                    max_total_latency_ms=getattr(args, "max_latency_ms", None),
                    bucket_a_strict=bool(getattr(args, "bucket_a_strict", True)),
                    default_tier=route_result["tier"],
                    default_gear=route_result["gear"],
                    caller_tier=route_result["tier"],
                )
                body["market_route"] = market_result
                detail["market_task_count"] = len(market_tasks)
                after_state += f",market_tasks={len(market_tasks)}"

            payload = _with_telemetry(
                body,
                action="route",
                before=(
                    f"tier={args.tier},gear={args.gear},files={args.files},"
                    f"subsystems={args.subsystems}"
                ),
                after=after_state,
                receipt_id=(
                    f"wire_mesh:route:{route_result['tier']}:{route_result['gear']}:"
                    f"{route_result['topology']}:{route_result['engine']}"
                ),
                effective=True,
                ops_dir=ops_dir,
                detail=detail,
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "parity-check":
            res = run_parity_check(repo_root=repo_root)
            parity_ok = bool(res["parity_ok"])
            payload = _with_telemetry(
                {
                    "ok": parity_ok,
                    "command": "parity-check",
                    **res,
                },
                action="parity-check",
                before=f"repo_root={repo_root or '.'}",
                after=(
                    f"parity_ok={parity_ok},cases_checked={res['cases_checked']},"
                    f"native_available={res['native_available']}"
                ),
                receipt_id=(
                    f"wire_mesh:parity_check:{res['cases_checked']}:"
                    f"{'ok' if parity_ok else 'mismatch'}"
                ),
                effective=parity_ok,
                ops_dir=ops_dir,
                detail={
                    "parity_ok": parity_ok,
                    "cases_checked": res["cases_checked"],
                    "native_available": res["native_available"],
                    "mismatch_count": len(res.get("mismatches", ())),
                },
            )
            _emit(payload, as_json=as_json)
            return 0 if parity_ok else 1

        if subcmd == "bench":
            res = run_bench(iterations=args.iterations, repo_root=repo_root)
            payload = _with_telemetry(
                {
                    "ok": True,
                    "command": "bench",
                    **res,
                },
                action="bench",
                before=f"iterations={args.iterations}",
                after=(
                    f"engine={res['engine']},elapsed_ms={res['elapsed_ms']},"
                    f"ops_per_sec={res['ops_per_sec']}"
                ),
                receipt_id=f"wire_mesh:bench:{res['iterations']}:{res['engine']}",
                effective=True,
                ops_dir=ops_dir,
                detail={
                    "iterations": res["iterations"],
                    "engine": res["engine"],
                    "elapsed_ms": res["elapsed_ms"],
                },
            )
            _emit(payload, as_json=as_json)
            return 0

        raise WireMeshPortalError(
            f"Unknown wire-mesh subcommand: {subcmd!r}",
            reason_code="UNKNOWN_SUBCOMMAND",
        )

    except WireMeshPortalError as exc:
        err_action = subcmd or "wire-mesh"
        err_payload = _with_telemetry(
            {
                **exc.to_dict(),
                "command": err_action,
            },
            action=err_action,
            before=f"command={err_action}",
            after=f"error={exc.reason_code}",
            receipt_id=f"wire_mesh:err:{err_action}:{exc.reason_code}",
            effective=False,
            ops_dir=ops_dir,
            detail={"reason_code": exc.reason_code},
        )
        _emit(err_payload, as_json=as_json)
        return 1


def _add_common_args(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    default_val: Any = argparse.SUPPRESS if suppress_default else None
    parser.add_argument(
        "--repo-root",
        default=default_val,
        help="Optional repository root override for native binary resolution.",
    )
    parser.add_argument(
        "--ops-dir",
        default=default_val,
        help="Optional .ops directory override for DecisionContract/DecisionEffect telemetry.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress_default else False,
        help="Pretty-print deterministic JSON output.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_wm = subparsers.add_parser(
        "wire-mesh",
        help="Native Blood wire_mesh route, #1396 market router, parity-check, and bench portal.",
    )
    _add_common_args(p_wm, suppress_default=True)
    p_wm.set_defaults(func=cmd_wire_mesh, wire_mesh_cmd="")
    sub = p_wm.add_subparsers(dest="wire_mesh_cmd")

    p_route = sub.add_parser(
        "route",
        help="Route a task through wire_mesh topology/modality and optional #1396 market router.",
    )
    p_route.add_argument(
        "--tier",
        required=True,
        help="Hierarchy tier (L0, L1, L2, L3, or L4; case-insensitive).",
    )
    p_route.add_argument(
        "--gear",
        required=True,
        help="Execution gear (eco, cruise, high, or overdrive; case-insensitive).",
    )
    p_route.add_argument("--files", type=int, required=True, help="Number of files touched.")
    p_route.add_argument(
        "--subsystems",
        type=int,
        required=True,
        help="Number of subsystems touched.",
    )
    p_route.add_argument("--model", default=None, help="Optional explicit model to validate.")
    p_route.add_argument(
        "--allow-system2-fallback",
        action="store_true",
        help="Allow System2Llm as final escalation tier.",
    )
    p_route.add_argument(
        "--shared-contracts",
        action="store_true",
        help="Flag tasks modifying shared cross-subsystem contracts.",
    )
    p_route.add_argument(
        "--risk-high",
        action="store_true",
        help="Flag high-risk tasks requiring 4-tier governance.",
    )
    p_route.add_argument(
        "--sniper-max-files",
        type=int,
        default=0,
        help="Custom sniper max-file threshold (0 uses default 20).",
    )
    p_route.add_argument(
        "--market-tasks-json",
        default=None,
        help="Inline JSON list of #1396 market tasks or '@path/to/file.json'.",
    )
    p_route.add_argument(
        "--max-usd",
        type=float,
        default=None,
        help="Optional maximum total USD budget for market task routing.",
    )
    p_route.add_argument(
        "--max-latency-ms",
        type=float,
        default=None,
        help="Optional maximum total latency (ms) budget for market task routing.",
    )
    p_route.add_argument(
        "--bucket-a-strict",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fail closed on Bucket-A unsafe actions (--no-bucket-a-strict marks tier_b_required).",
    )
    _add_common_args(p_route, suppress_default=True)
    p_route.set_defaults(func=cmd_wire_mesh, wire_mesh_cmd="route")

    p_parity = sub.add_parser(
        "parity-check",
        help="Verify native Blood wire_mesh parity against Python fallback across canonical vectors.",
    )
    _add_common_args(p_parity, suppress_default=True)
    p_parity.set_defaults(func=cmd_wire_mesh, wire_mesh_cmd="parity-check")

    p_bench = sub.add_parser(
        "bench",
        help="Benchmark wire_mesh route evaluations.",
    )
    p_bench.add_argument(
        "--iterations",
        type=int,
        default=100,
        help="Number of deterministic route evaluations to run.",
    )
    _add_common_args(p_bench, suppress_default=True)
    p_bench.set_defaults(func=cmd_wire_mesh, wire_mesh_cmd="bench")

    return p_wm


COMMAND_SPEC = CommandSpec(
    name="wire-mesh",
    help="Native Blood wire_mesh route, #1396 market router, parity-check, and bench portal.",
    register_parser=register_parser,
    handler=cmd_wire_mesh,
    group="wire_mesh",
)
