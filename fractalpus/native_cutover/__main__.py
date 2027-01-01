"""CLI entrypoint for ``python -m fractalpus.native_cutover``."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.manager import NativeCutoverManager

DEFAULT_ACTIVATE_MODE = "native_shim"

_CLI_ORGAN_ID = "fractalpus.native_cutover.cli"
_CLI_CONSUMER_ID = "native_cutover.cli_entrypoint_consumer"
_CLI_ACTIVATION_MECHANISM = "python -m fractalpus.native_cutover"
_CLI_SURFACE = "session_start"
_CLI_EVENT = "native_cutover.cli.command_completed"


def _emit_cli_decision_effect(
    *,
    command: str,
    exit_code: int,
    effective: bool,
    crashed: bool = False,
    error_type: str = "",
    ops_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        eff_ops: Path | str | None = None
    elif ops_dir is not None:
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        detail: dict[str, Any] = {
            "surface": _CLI_SURFACE,
            "event": _CLI_EVENT,
            "command": str(command),
            "rc": int(exit_code),
            "crashed": bool(crashed),
        }
        if crashed and error_type:
            detail["error_type"] = error_type
        outcome = (
            "ok"
            if (effective and not crashed)
            else (f"crashed:{error_type or 'Exception'}" if crashed else f"rc={exit_code}")
        )
        return record_organ_activation(
            _CLI_ORGAN_ID,
            phase="session_start",
            invoked=True,
            effective=bool(effective and not crashed),
            detail=detail,
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": _CLI_ORGAN_ID,
                "identified_consumer": _CLI_CONSUMER_ID,
                "activation_mechanism": _CLI_ACTIVATION_MECHANISM,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": _CLI_ORGAN_ID,
                "claimed_state": "EFFECTIVE" if (effective and not crashed) else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 1 if crashed else 0,
                "behavioral_delta": {
                    "changed": bool(effective and not crashed),
                    "before": f"cli_command_pending:{command}",
                    "after": f"cli_command:{command}:{outcome}",
                    "receipt_id": f"cli:{command}:rc={exit_code}",
                },
            },
        )
    except Exception:
        return None


def _parse_binary_specs(items: Sequence[str] | None) -> dict[str, Path]:
    parsed: dict[str, Path] = {}
    if not items:
        return parsed
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --binary spec {item!r}; expected TARGET=PATH")
        target, raw_path = item.split("=", 1)
        target_clean = target.strip()
        path_clean = raw_path.strip()
        if not target_clean or not path_clean:
            raise ValueError(f"Invalid --binary spec {item!r}; expected TARGET=PATH")
        parsed[target_clean] = Path(path_clean)
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo-root", default=".", help="Repository root directory")
    common.add_argument("--hooks-json", default=None, help="Path to hooks.json")
    common.add_argument("--install-root", default=None, help="Override native bin install root")
    common.add_argument("--breaker-path", default=None, help="Override circuit breaker JSON path")
    common.add_argument("--verdict-path", default=None, help="Override verdict receipt JSON path")
    common.add_argument("--ledger-path", default=None, help="Override capability ledger JSONL path")
    common.add_argument("--json", action="store_true", help="Emit JSON output")

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.native_cutover",
        description="Manage Fractalpus Blood-native 3-OS default-on cutover.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", parents=[common], help="Inspect cutover status")
    p_status.add_argument("--version", default=None, help="Specific installed version to verify")

    p_install = sub.add_parser("install", parents=[common], help="Install and verify binaries from dist dir")
    p_install.add_argument("--dist-dir", required=True, help="Directory with release binaries and SHA256SUMS")
    p_install.add_argument("--version", required=True, help="Release version to install")
    p_install.add_argument("--targets", nargs="*", default=None, help="Subset of targets to install")
    p_install.add_argument("--no-smoke", action="store_true", help="Skip smoke tests during install")
    p_install.add_argument("--no-abi", action="store_true", help="Skip ABI preflight checks")

    p_eval = sub.add_parser("evaluate", parents=[common], help="Evaluate candidate binaries with OracleCutoverGate")
    p_eval.add_argument(
        "--binary",
        action="append",
        required=True,
        help="Target binary mapping TARGET=PATH (repeatable)",
    )
    p_eval.add_argument("--release-tag", default="unreleased", help="Release tag metadata")
    p_eval.add_argument("--commit-sha", default="unknown", help="Commit SHA metadata")
    p_eval.add_argument("--warmup-runs", type=int, default=None, help="Warmup runs per vector")
    p_eval.add_argument("--measured-runs", type=int, default=None, help="Measured runs per vector")
    p_eval.add_argument("--limit", type=int, default=None, help="Limit parity vectors per adapter")
    p_eval.add_argument(
        "--no-formal-proofs",
        action="store_true",
        help="Skip autopilot formal proof inspection",
    )

    p_activate = sub.add_parser("activate", parents=[common], help="Fail-closed activate native hooks")
    p_activate.add_argument(
        "--binary",
        action="append",
        default=None,
        help="Optional explicit TARGET=PATH binary mapping (repeatable)",
    )
    p_activate.add_argument("--version", default=None, help="Specific installed version to activate")
    p_activate.add_argument("--mode", default=DEFAULT_ACTIVATE_MODE, help="Target hook mode")
    p_activate.add_argument("--fallback-mode", default="python_fallback", help="Fail-closed fallback mode")

    p_rollback = sub.add_parser("rollback", parents=[common], help="Trip breaker OPEN and roll back hooks")
    p_rollback.add_argument("--reason", default="manual_rollback", help="Rollback reason")
    p_rollback.add_argument("--mode", default="python_fallback", help="Rollback target mode")

    p_heal = sub.add_parser(
        "heal-drift",
        parents=[common],
        help="Detect or non-destructively heal 5-harness Fractalpus config drift",
    )
    p_heal.add_argument("--check", action="store_true", help="Detect drift without modifying files")
    p_heal.add_argument("--targets", nargs="*", default=None, help="Subset of harnesses to inspect/heal")
    p_heal.add_argument("--mcp-server-name", default="fractalpus", help="Managed MCP server key")
    p_heal.add_argument("--no-create-missing", action="store_true", help="Do not create missing config files")

    p_parity = sub.add_parser(
        "parity-crucible",
        parents=[common],
        help="Run the 5-harness hook & MCP contract parity crucible",
    )
    p_parity.add_argument("--workspace-dir", default=None, help="Optional workspace directory for harness configs")
    p_parity.add_argument("--targets", nargs="*", default=None, help="Subset of harness targets to check")

    return parser


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo_ops_dir = Path(args.repo_root).expanduser().resolve() / ".ops"

    manager = NativeCutoverManager(
        args.repo_root,
        install_root=args.install_root,
        breaker_path=args.breaker_path,
        verdict_path=args.verdict_path,
        ledger_path=args.ledger_path,
    )

    exit_code = 1
    crashed = False
    error_type = ""
    try:
        if args.command == "status":
            payload = manager.status(
                hooks_json_path=args.hooks_json,
                version=args.version,
            )
            _emit(payload, as_json=args.json)
            exit_code = 0

        elif args.command == "install":
            res = manager.install_and_verify(
                dist_dir=args.dist_dir,
                version=args.version,
                targets=args.targets,
                smoke_test=not args.no_smoke,
                check_abi=not args.no_abi,
            )
            _emit(res.to_dict(), as_json=args.json)
            exit_code = 0 if res.ok else 1

        elif args.command == "evaluate":
            binaries = _parse_binary_specs(args.binary)
            summary = manager.evaluate_oracle(
                binaries=binaries,
                release_tag=args.release_tag,
                commit_sha=args.commit_sha,
                warmup_runs=args.warmup_runs,
                measured_runs=args.measured_runs,
                limit=args.limit,
                check_formal_proofs=not args.no_formal_proofs,
            )
            _emit(summary.to_dict(), as_json=args.json)
            exit_code = 0 if summary.promoted else 1

        elif args.command == "activate":
            if not args.hooks_json:
                raise ValueError("--hooks-json is required for activate")
            binaries = _parse_binary_specs(args.binary) if args.binary else None
            res = manager.activate_default_on(
                hooks_json_path=args.hooks_json,
                binaries=binaries,
                version=args.version,
                mode=args.mode,
                fallback_mode=args.fallback_mode,
            )
            _emit(res, as_json=args.json)
            exit_code = 0 if res.get("ok") else 1

        elif args.command == "rollback":
            if not args.hooks_json:
                raise ValueError("--hooks-json is required for rollback")
            res = manager.rollback_to_python(
                hooks_json_path=args.hooks_json,
                reason=args.reason,
                mode=args.mode,
            )
            _emit(res, as_json=args.json)
            exit_code = 0 if res.get("ok") else 1

        elif args.command == "heal-drift":
            from fractalpus.native_cutover.harness_drift_healer import (
                detect_harness_drift,
                heal_harness_drift,
            )

            if args.check:
                report = detect_harness_drift(
                    args.repo_root,
                    targets=args.targets,
                    mcp_server_name=args.mcp_server_name,
                )
            else:
                report = heal_harness_drift(
                    args.repo_root,
                    targets=args.targets,
                    mcp_server_name=args.mcp_server_name,
                    create_missing=not args.no_create_missing,
                )
            _emit(report.to_dict(), as_json=args.json)
            exit_code = report.exit_code

        elif args.command == "parity-crucible":
            from fractalpus.native_cutover.cross_harness_parity_crucible import (
                run_cross_harness_parity_crucible,
            )

            report = run_cross_harness_parity_crucible(
                workspace_dir=args.workspace_dir,
                targets=args.targets,
            )
            _emit(report.to_dict(), as_json=args.json)
            exit_code = 0 if report.all_passed else 1

        else:
            raise ValueError(f"Unsupported command: {args.command!r}")
    except Exception as exc:
        crashed = True
        error_type = type(exc).__name__
        _emit({"ok": False, "error": str(exc)}, as_json=args.json)
        exit_code = 1
    finally:
        eff_ops = (
            None
            if os.environ.get("FRACTALPUS_OPS_DIR")
            else (
                Path(args.ledger_path).expanduser().resolve().parent
                if args.ledger_path
                else repo_ops_dir
            )
        )
        _emit_cli_decision_effect(
            command=str(args.command),
            exit_code=exit_code,
            effective=bool(exit_code == 0 and not crashed),
            crashed=crashed,
            error_type=error_type,
            ops_dir=eff_ops,
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
