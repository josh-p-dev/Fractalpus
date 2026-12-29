"""Cellular CLI command: ``fractalpus replay``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_LEDGER_DB_PATH = ".ops/ledger/merkle_ledger.db"


def _format_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def _format_human_status(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    available = result.get("available")
    if available is not None:
        lines.append(f"available: {bool(available)}")
    capabilities = result.get("capabilities")
    if isinstance(capabilities, dict) and capabilities:
        enabled = [str(k) for k, v in sorted(capabilities.items()) if v]
        disabled = [str(k) for k, v in sorted(capabilities.items()) if not v]
        lines.append(f"capabilities (on): {', '.join(enabled) if enabled else 'none'}")
        if disabled:
            lines.append(f"capabilities (off): {', '.join(disabled)}")
    elif isinstance(capabilities, (list, tuple)) and capabilities:
        lines.append(f"capabilities: {', '.join(str(item) for item in capabilities)}")

    for key in ("version", "ssdepot_version", "module", "source", "backend"):
        value = result.get(key)
        if value:
            lines.append(f"{key}: {value}")
    return lines


def _format_human_generic(result: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    lines: list[str] = []
    for key in keys:
        value = result.get(key)
        if value is not None and value != "":
            lines.append(f"{key}: {_format_value(value)}")
    return lines


def _format_human(action: str, result: dict[str, Any]) -> str:
    ok = bool(result.get("ok", False))
    installed = bool(result.get("installed", ok))
    lines = [f"replay ({action}): ok={ok} installed={installed}"]

    if not installed and action != "status":
        hint = result.get("missing_hint")
        if hint:
            lines.append(f"hint: {hint}")
        error = result.get("error")
        if error:
            lines.append(f"error: {error}")
        return "\n".join(lines)

    if action == "status":
        lines.extend(_format_human_status(result))
    elif action == "optimize":
        lines.extend(
            _format_human_generic(
                result,
                ("dag", "cost_profile", "verified", "equivalence_verified", "summary", "plan", "cost"),
            )
        )
    elif action == "inspect":
        lines.extend(
            _format_human_generic(
                result,
                ("db_path", "run_id", "verify_proofs", "proofs_valid", "event_count", "root_hash", "summary", "runs"),
            )
        )
    elif action == "diff":
        lines.extend(
            _format_human_generic(
                result,
                ("db_path", "run_a", "run_b", "divergence", "identical", "summary", "deltas"),
            )
        )
    elif action == "counterfactual":
        lines.extend(
            _format_human_generic(
                result,
                ("db_path", "run_id", "observation_source", "exact_threshold", "blame", "summary", "candidates"),
            )
        )

    hint = result.get("missing_hint")
    if hint and not ok:
        lines.append(f"hint: {hint}")
    error = result.get("error")
    if error:
        lines.append(f"error: {error}")
    return "\n".join(lines)


def _missing_bridge_result(action: str, exc: Exception) -> dict[str, Any]:
    return {
        "ok": False,
        "installed": False,
        "available": False,
        "action": action,
        "error": f"{type(exc).__name__}: {exc}",
        "missing_hint": (
            "Install smartscript_depot frontier optimizer/replay modules and ensure "
            "fractalpus.bridges.ssdepot_v030_optimizer is available."
        ),
    }


def cmd_replay(args: argparse.Namespace) -> int:
    action = str(getattr(args, "replay_command", None) or "status")
    as_json = bool(getattr(args, "json", False))

    try:
        from fractalpus.bridges.ssdepot_v030_optimizer import (
            diff_ledger_runs,
            inspect_ledger,
            optimize_and_verify_dag,
            probe_optimizer_replay_capabilities,
            run_counterfactual_blame,
        )
    except Exception as exc:
        result = _missing_bridge_result(action, exc)
        if as_json:
            print(json.dumps(result, indent=2, sort_keys=True, default=str))
        else:
            print(_format_human(action, result))
        return 0 if action == "status" else 1

    try:
        if action == "status":
            result = probe_optimizer_replay_capabilities()
        elif action == "optimize":
            result = optimize_and_verify_dag(
                args.dag,
                cost_profile=getattr(args, "cost_profile", "balanced"),
            )
        elif action == "inspect":
            result = inspect_ledger(
                db_path=getattr(args, "db", DEFAULT_LEDGER_DB_PATH),
                run_id=getattr(args, "run_id", None),
                verify_proofs=not bool(getattr(args, "no_verify_proofs", False)),
            )
        elif action == "diff":
            result = diff_ledger_runs(
                db_path=getattr(args, "db", DEFAULT_LEDGER_DB_PATH),
                run_a=args.run_a,
                run_b=args.run_b,
            )
        elif action == "counterfactual":
            result = run_counterfactual_blame(
                db_path=getattr(args, "db", DEFAULT_LEDGER_DB_PATH),
                run_id=getattr(args, "run_id", None),
                observation_source=getattr(args, "observation", None),
                exact_threshold=getattr(args, "exact_threshold", None),
            )
        else:
            action = "status"
            result = probe_optimizer_replay_capabilities()
    except Exception as exc:
        result = _missing_bridge_result(action, exc)

    if not isinstance(result, dict):
        result = {"ok": bool(result), "action": action, "value": result}

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(action, result))

    if action == "status":
        return 0
    return 0 if result.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_replay = subparsers.add_parser(
        "replay",
        help="Optimize, verify, inspect, diff, and run counterfactual replay on DAG ledgers.",
    )
    p_replay.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    p_replay.set_defaults(func=cmd_replay, replay_command="status")

    replay_sub = p_replay.add_subparsers(dest="replay_command")

    p_status = replay_sub.add_parser(
        "status",
        help="Probe optimizer and replay ledger capabilities.",
    )
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_status.set_defaults(func=cmd_replay, replay_command="status")

    p_optimize = replay_sub.add_parser(
        "optimize",
        help="Optimize and equivalence-verify a DAG specification.",
    )
    p_optimize.add_argument("dag", help="Path or JSON string describing the DAG.")
    p_optimize.add_argument(
        "--cost-profile",
        default="balanced",
        help="Optimizer cost profile (default: balanced).",
    )
    p_optimize.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_optimize.set_defaults(func=cmd_replay, replay_command="optimize")

    p_inspect = replay_sub.add_parser(
        "inspect",
        help="Inspect a Merkle replay ledger and optionally verify proofs.",
    )
    p_inspect.add_argument(
        "--db",
        default=DEFAULT_LEDGER_DB_PATH,
        help=f"Path to ledger SQLite database (default: {DEFAULT_LEDGER_DB_PATH}).",
    )
    p_inspect.add_argument("--run-id", default=None, help="Optional run ID to inspect.")
    p_inspect.add_argument(
        "--no-verify-proofs",
        action="store_true",
        default=False,
        help="Skip Merkle proof verification.",
    )
    p_inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_inspect.set_defaults(func=cmd_replay, replay_command="inspect")

    p_diff = replay_sub.add_parser(
        "diff",
        help="Diff two runs inside a Merkle replay ledger.",
    )
    p_diff.add_argument("run_a", help="First run ID.")
    p_diff.add_argument("run_b", help="Second run ID.")
    p_diff.add_argument(
        "--db",
        default=DEFAULT_LEDGER_DB_PATH,
        help=f"Path to ledger SQLite database (default: {DEFAULT_LEDGER_DB_PATH}).",
    )
    p_diff.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_diff.set_defaults(func=cmd_replay, replay_command="diff")

    p_cf = replay_sub.add_parser(
        "counterfactual",
        help="Run counterfactual blame analysis against a replay ledger run.",
    )
    p_cf.add_argument(
        "--db",
        default=DEFAULT_LEDGER_DB_PATH,
        help=f"Path to ledger SQLite database (default: {DEFAULT_LEDGER_DB_PATH}).",
    )
    p_cf.add_argument("--run-id", default=None, help="Optional run ID to analyze.")
    p_cf.add_argument(
        "--observation",
        default=None,
        help="Path to observation file for counterfactual blame.",
    )
    p_cf.add_argument(
        "--exact-threshold",
        type=int,
        default=12,
        help="Optional exact solver threshold (default: 12).",
    )
    p_cf.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_cf.set_defaults(func=cmd_replay, replay_command="counterfactual")

    return p_replay


COMMAND_SPEC = CommandSpec(
    name="replay",
    help="Optimize, verify, inspect, diff, and run counterfactual replay on DAG ledgers.",
    register_parser=register_parser,
    handler=cmd_replay,
    group="lab",
)
