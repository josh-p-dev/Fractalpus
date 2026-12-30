"""CLI cell for ops, RSI, quorum, dogfood, smartscript alias, and wire commands."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _atomic_write_text,
    _cli_attr,
    _import_fractalpus_module,
    _normalize_exit_code,
)


def _lazy_passthrough_attr(name: str) -> Any:
    override = _cli_attr(name, None)
    if callable(override):
        return override
    from fractalpus.commands.cli_cells import passthrough_cell

    return getattr(passthrough_cell, name)


def _dispatch_module_main(module_main: Any, forwarded: list[str]) -> int:
    return int(_lazy_passthrough_attr("_dispatch_module_main")(module_main, forwarded))


def _invoke_module_main_with_prog(
    module_obj: Any,
    main_fn: Any,
    forwarded: list[str],
    *,
    prog_label: str,
) -> int:
    return int(
        _lazy_passthrough_attr("_invoke_module_main_with_prog")(
            module_obj,
            main_fn,
            forwarded,
            prog_label=prog_label,
        )
    )


def _dispatch_script_main(
    module_name: str,
    forwarded: list[str],
    *,
    prog_label: str,
    pass_argv: bool = True,
) -> int:
    return int(
        _lazy_passthrough_attr("_dispatch_script_main")(
            module_name,
            forwarded,
            prog_label=prog_label,
            pass_argv=pass_argv,
        )
    )


def _imp(module_name: str) -> Any:
    return _cli_attr("_import_fractalpus_module", _import_fractalpus_module)(module_name)


def cmd_shadow_rsi(args: argparse.Namespace) -> int:
    shadow_rsi_main = _imp("rsi.daemon").main
    return int(shadow_rsi_main(list(getattr(args, "shadow_rsi_args", []) or [])))


def cmd_experiment_scientist(args: argparse.Namespace) -> int:
    forwarded = list(getattr(args, "experiment_scientist_args", []) or [])
    experiment_scientist_main = _imp("rsi.experiment").main

    if "--self-test" in forwarded:
        print(json.dumps({"ok": True, "module": "fractalpus.rsi.experiment", "callable": callable(experiment_scientist_main)}))
        return 0
    try:
        return _normalize_exit_code(experiment_scientist_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def cmd_causal_replay(args: argparse.Namespace) -> int:
    causal_replay_main = _imp("causal_replay").main
    return _dispatch_module_main(causal_replay_main, list(getattr(args, "causal_replay_args", []) or []))


def cmd_proof_verify(args: argparse.Namespace) -> int:
    proof_verifier_main = _imp("proof_verifier").main
    return _dispatch_module_main(proof_verifier_main, list(getattr(args, "proof_verify_args", []) or []))


def cmd_autocurriculum(args: argparse.Namespace) -> int:
    autocurriculum_mod = importlib.import_module("benchmarks.azr_autocurriculum_w21c")
    autocurriculum_main = getattr(autocurriculum_mod, "main", None)
    if not callable(autocurriculum_main):
        print(json.dumps({"ok": False, "error": "benchmarks.azr_autocurriculum_w21c.main not available"}))
        return 1
    return _dispatch_module_main(autocurriculum_main, list(getattr(args, "autocurriculum_args", []) or []))


def cmd_topology(args: argparse.Namespace) -> int:
    forwarded = list(getattr(args, "topology_args", []) or [])
    topology_main = _imp("topology_router").main
    try:
        return _normalize_exit_code(topology_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def cmd_quorum(args: argparse.Namespace) -> int:
    from fractalpus.quorum_policy import FreshnessGate, IntegrityCheck, PolicyGate, QuorumBallot

    subcmd = str(getattr(args, "quorum_command", ""))
    if subcmd == "freshness":
        if args.expected_hash:
            res = FreshnessGate.check(args.path, args.expected_hash)
            print(json.dumps({"status": res.status.value, "path": str(res.path), "expected_hash": res.expected_hash, "actual_hash": res.actual_hash, "detail": res.detail}))
            return 0 if res.status.value == "fresh" else 1
        digest = FreshnessGate.compute_hash(args.path)
        print(json.dumps({"path": args.path, "sha256": digest}))
        return 0
    if subcmd == "ballot":
        raw_votes = str(args.votes)
        vp = Path(raw_votes)
        votes_data = json.loads(vp.read_text(encoding="utf-8")) if vp.exists() and vp.is_file() else json.loads(raw_votes)
        ballot = QuorumBallot(
            min_voters=int(args.min_voters),
            require_diverse_models=not bool(args.no_diverse_models),
            quorum_ratio=float(args.quorum_ratio),
        )
        for item in votes_data:
            ballot.cast_vote(
                voter_id=str(item["voter_id"]),
                model=str(item.get("model", "unknown")),
                approve=bool(item.get("approve", False)),
                reason=str(item.get("reason", "")),
            )
        tally = ballot.tally()
        print(json.dumps({"outcome": tally.outcome.value, "approve_count": tally.approve_count, "reject_count": tally.reject_count, "total_voters": tally.total_voters, "distinct_models": tally.distinct_models, "reason": tally.reason}))
        return 0 if tally.outcome.value == "passed" else 1
    if subcmd == "policy-path":
        roots = list(args.roots) if args.roots else [Path.cwd().resolve()]
        gate = PolicyGate(allowed_roots=roots, allowed_commands=())
        dec = gate.check_path(args.path, context=str(args.context or ""))
        print(json.dumps({"allowed": dec.allowed, "reason": dec.reason, "target": dec.target}))
        return 0 if dec.allowed else 1
    if subcmd == "policy-cmd":
        allow_cmds = list(args.allow_cmds) if args.allow_cmds else []
        gate = PolicyGate(allowed_roots=[Path.cwd().resolve()], allowed_commands=allow_cmds)
        dec = gate.check_command(list(args.cmd_argv or []), context=str(args.context or ""))
        print(json.dumps({"allowed": dec.allowed, "reason": dec.reason, "target": dec.target}))
        return 0 if dec.allowed else 1
    if subcmd == "integrity":
        p = Path(args.path)
        rep = IntegrityCheck.check_python_source(p.read_text(encoding="utf-8"), filename=str(p))
        issues = [{"line": i.line, "kind": i.kind, "symbol": i.symbol, "detail": i.detail} for i in rep.issues]
        print(json.dumps({"passed": rep.passed, "issue_count": len(issues), "issues": issues}))
        return 0 if rep.passed else 1
    return 2


def _inspect_octopus_ledger_status(repo_root: Path) -> dict[str, Any]:
    try:
        from fractalpus.mcp_server.octopus_ledger_tools import (
            call_octopus_ledger_tool,
            list_octopus_ledger_tools,
        )

        tools = list_octopus_ledger_tools()
        tool_names = [t.get("name") for t in tools if isinstance(t, dict) and t.get("name")]
        backlog = call_octopus_ledger_tool(
            "octopus_integration_backlog", {}, repo_root=repo_root
        )
        effects = call_octopus_ledger_tool(
            "octopus_verify_decision_effects", {}, repo_root=repo_root
        )
        return {
            "ok": True,
            "tool_names": tool_names,
            "integration_backlog": backlog,
            "decision_effects": effects,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def cmd_dogfood_run(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_root = (
        Path(args.repo_root).expanduser().resolve()
        if args.repo_root
        else __import__("fractalpus.commands.hands_cmd", fromlist=["_gh_discover_repo_root"])._gh_discover_repo_root(Path.cwd().resolve())
    )
    ops_dir = Path(args.ops_dir).expanduser().resolve() if args.ops_dir else (repo_root / ".ops" / "dogfood")
    unit_only = bool(getattr(args, "unit_only", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        from fractalpus.self_host_dogfood import run_self_host_dogfood_cycle

        report = run_self_host_dogfood_cycle(
            repo_root=repo_root,
            ops_dir=ops_dir,
            live_mode=not unit_only,
        )
        payload = report.to_dict()
        if not unit_only and not dry_run:
            payload["octopus_ledger_mcp"] = _inspect_octopus_ledger_status(repo_root)
        else:
            payload["octopus_ledger_mcp"] = {
                "ok": True,
                "skipped": True,
                "reason": "unit_only" if unit_only else "dry_run",
            }
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                out_path,
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            )
    except Exception as exc:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "command": "dogfood run",
                        "error_type": exc.__class__.__name__,
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            sys.stderr.write(f"error (dogfood run): {exc.__class__.__name__}: {exc}\n")
        return 1

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        mb = payload.get("measured_benefit") if isinstance(payload.get("measured_benefit"), dict) else {}
        print(
            f"dogfood overall_status={payload.get('overall_status', '?')} "
            f"stages={mb.get('stages_ok', '?')}/{mb.get('stages_total', '?')} "
            f"unit_verified={payload.get('unit_verified', '?')} "
            f"live_verified={payload.get('live_verified', '?')} "
            f"ops_dir={ops_dir}"
        )
    return 0 if payload.get("overall_status") != "error" else 1


def cmd_script(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "script_command", "")
    rest = list(getattr(args, "script_args", []) or [])
    if subcmd == "heal":
        from fractalpus.smartscripts import healer as _healer

        if hasattr(_healer, "main"):
            return int(_healer.main(rest))
        print(f"smartscripts.healer loaded (symbols: {len(dir(_healer))})")
        return 0
    if "--skill-compiler" in rest:
        from fractalpus.smartscripts._primitives import SkillCompiler, SkillExecutor

        compiler = SkillCompiler()
        executor = SkillExecutor()
        print(f"smartscripts ready compiler={type(compiler).__name__} executor={type(executor).__name__}")
        return 0
    from fractalpus.smartscripts import __main__ as _smartscripts_mod

    return _invoke_module_main_with_prog(_smartscripts_mod, _smartscripts_mod.main, [subcmd, *rest], prog_label="fractalpus script")


def cmd_jit(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts._primitives import run_stack_descent_ablation

    trials = max(1, int(getattr(args, "trials", 5)))
    report = run_stack_descent_ablation(trials=trials)
    payload = report.to_dict() if hasattr(report, "to_dict") else vars(report)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(f"jit ablation trials={trials} ok={payload.get('ok', True)}")
    return 0


def cmd_blackboard(args: argparse.Namespace) -> int:
    from fractalpus.blackboard_g1 import CausalGraveyard, StigmergicBlackboard

    state_dir = Path(getattr(args, "state_dir", None) or ".ops/blackboard")
    board = StigmergicBlackboard(state_dir / "board.json")
    graveyard = CausalGraveyard(state_dir / "graveyard.json")
    payload = {
        "state_dir": str(state_dir),
        "board_entries": len(board.entries()) if hasattr(board, "entries") else 0,
        "graveyard_scars": len(graveyard.scars()) if hasattr(graveyard, "scars") else 0,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"blackboard state_dir={state_dir} "
            f"entries={payload['board_entries']} scars={payload['graveyard_scars']}"
        )
    return 0


def cmd_tablets(args: argparse.Namespace) -> int:
    from fractalpus.federated_tablets import FederatedRegistry, IntegrityError

    reg_dir = Path(getattr(args, "registry_dir", None) or ".ops/tablets")
    registry = FederatedRegistry()
    exists = reg_dir.exists() and reg_dir.is_dir()
    sync_summary: dict[str, Any] = {
        "admitted": 0,
        "duplicates": 0,
        "expired": 0,
        "superseded": 0,
        "rejected_hygiene": 0,
        "rejected_integrity": 0,
        "rejected_local_check": 0,
    }
    warning: str | None = None
    if exists:
        try:
            report = registry.sync_from_directory(reg_dir)
            sync_summary = {
                "admitted": len(report.admitted),
                "duplicates": len(report.duplicates),
                "expired": len(report.expired),
                "superseded": len(report.superseded),
                "rejected_hygiene": len(report.rejected_hygiene),
                "rejected_integrity": len(report.rejected_integrity),
                "rejected_local_check": len(report.rejected_local_check),
            }
        except IntegrityError as exc:
            warning = str(exc)

    if hasattr(registry, "active_bundles"):
        bundles = registry.active_bundles()
    elif hasattr(registry, "list_bundles"):
        bundles = registry.list_bundles()
    else:
        bundles = []

    bundle_items = [
        {
            "bundle_id": rec.bundle.bundle_id,
            "artifact_type": rec.bundle.artifact_type,
            "publisher_id": rec.bundle.publisher_id,
            "trust_tier": rec.trust_tier,
            "expiry_utc": rec.bundle.expiry_utc,
        }
        for rec in bundles
        if hasattr(rec, "bundle")
    ]
    payload: dict[str, Any] = {
        "ok": True,
        "registry_dir": str(reg_dir),
        "registry_exists": exists,
        "bundle_count": len(bundles),
        "total_records": len(getattr(registry, "_records", {})),
        "bundles": bundle_items,
        "sync": sync_summary,
    }
    if warning:
        payload["warning"] = warning
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status_note = "" if exists else " (empty/uninitialized)"
        print(f"tablets registry_dir={reg_dir} bundles={len(bundles)}{status_note}")
    return 0


def cmd_wire(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "wire_command", "protocol")
    rest = list(getattr(args, "wire_args", []) or [])
    if subcmd == "bridge":
        from fractalpus.wire_fleet_bridge import main as _bridge_main

        return int(_bridge_main(rest))
    from fractalpus.wire_protocol import main as _proto_main

    return int(_proto_main(rest))


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Fast-path passthrough for ``fractalpus script <subcmd> ...``."""
    if len(raw_argv) >= 2 and raw_argv[0] == "script" and not raw_argv[1].startswith("-"):
        return cmd_script(argparse.Namespace(script_command=raw_argv[1], script_args=raw_argv[2:]))
    return None


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ops, RSI, quorum, dogfood, script, jit, blackboard, tablets, and wire subparsers."""
    skip = set(skip_cmds or ())

    if "dogfood" not in skip:
        p_dogfood = subparsers.add_parser("dogfood", help="Self-host dogfood cycle runner.")
        dogfood_sub = p_dogfood.add_subparsers(dest="dogfood_command", required=True)
        p_dogfood_run = dogfood_sub.add_parser("run", help="Run the self-host dogfood cycle.")
        p_dogfood_run.add_argument("--ops-dir", dest="ops_dir", default=None, help="Override dogfood ops directory (default: <repo_root>/.ops/dogfood).")
        p_dogfood_run.add_argument("--repo-root", dest="repo_root", default=None, help="Override repository root directory.")
        p_dogfood_run.add_argument("--unit-only", dest="unit_only", action="store_true", help="Run unit-mode checks only (disable live mode).")
        p_dogfood_run.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_dogfood_run.add_argument("--json-out", dest="json_out", default=None, help="Optional path to write JSON report atomically.")
        p_dogfood_run.set_defaults(func=cmd_dogfood_run)

    if "script" not in skip:
        p_script = subparsers.add_parser(
            "script",
            help="Deprecated alias for `fractalpus smartscripts`: record, compile, run, list, inspect, heal, rollback, and stat SmartScripts.",
            description="Deprecated alias for `fractalpus smartscripts`. Prefer `fractalpus smartscripts` for new callers.",
        )
        script_sub = p_script.add_subparsers(dest="script_command", required=True)
        for _sc_name, _sc_help in (
            ("record", "Record a SmartScript workflow."),
            ("compile", "Compile a recorded SmartScript or skill trajectory."),
            ("run", "Run a compiled SmartScript."),
            ("list", "List available SmartScripts."),
            ("inspect", "Inspect a SmartScript manifest or steps."),
            ("heal", "Heal a broken SmartScript selector/step."),
            ("rollback", "Rollback a SmartScript to a prior version."),
            ("stats", "Show SmartScript execution statistics."),
        ):
            _p_sc = script_sub.add_parser(_sc_name, add_help=False, help=_sc_help)
            _p_sc.add_argument("script_args", nargs=argparse.REMAINDER)
            _p_sc.set_defaults(func=cmd_script)

    if "jit" not in skip:
        p_jit = subparsers.add_parser("jit", help="Run Trace JIT stack-descent ablation and guard checks.")
        p_jit.add_argument("--trials", type=int, default=5, help="Number of ablation trials (default: 5).")
        p_jit.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_jit.set_defaults(func=cmd_jit)

    if "blackboard" not in skip:
        p_blackboard = subparsers.add_parser("blackboard", help="Inspect StigmergicBlackboard and CausalGraveyard state.")
        p_blackboard.add_argument("--state-dir", dest="state_dir", default=None, help="Optional blackboard state directory.")
        p_blackboard.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_blackboard.set_defaults(func=cmd_blackboard)

    if "tablets" not in skip:
        p_tablets = subparsers.add_parser("tablets", help="Inspect FederatedRegistry tablets and bundle hygiene.")
        p_tablets.add_argument("--registry-dir", dest="registry_dir", default=None, help="Optional federated tablets registry directory.")
        p_tablets.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_tablets.set_defaults(func=cmd_tablets)

    if "wire" not in skip:
        p_wire = subparsers.add_parser("wire", help="Run wire protocol or shadow fleet bridge commands.")
        wire_sub = p_wire.add_subparsers(dest="wire_command", required=True)
        p_wire_proto = wire_sub.add_parser("protocol", add_help=False, help="Forward commands to wire_protocol.")
        p_wire_proto.add_argument("wire_args", nargs=argparse.REMAINDER)
        p_wire_proto.set_defaults(func=cmd_wire)
        p_wire_bridge = wire_sub.add_parser("bridge", add_help=False, help="Forward commands to wire_fleet_bridge.")
        p_wire_bridge.add_argument("wire_args", nargs=argparse.REMAINDER)
        p_wire_bridge.set_defaults(func=cmd_wire)

    if "quorum" not in skip:
        p_quorum = subparsers.add_parser("quorum", help="Run quorum_policy freshness, ballot, policy, and integrity checks.")
        quorum_sub = p_quorum.add_subparsers(dest="quorum_command", required=True)
        p_q_fresh = quorum_sub.add_parser("freshness", help="Compute or verify SHA-256 freshness hash of a file.")
        p_q_fresh.add_argument("path", help="File path to hash or verify.")
        p_q_fresh.add_argument("--expected-hash", default=None, help="Expected SHA-256 hex digest.")
        p_q_fresh.set_defaults(func=cmd_quorum)

        p_q_ballot = quorum_sub.add_parser("ballot", help="Tally a JSON list of votes via QuorumBallot.")
        p_q_ballot.add_argument("--votes", required=True, help="JSON array string or path to JSON file of vote objects.")
        p_q_ballot.add_argument("--min-voters", type=int, default=2, help="Minimum voters required (default: 2).")
        p_q_ballot.add_argument("--quorum-ratio", type=float, default=0.5, help="Approval ratio threshold (default: 0.5).")
        p_q_ballot.add_argument("--no-diverse-models", action="store_true", help="Disable diverse-model requirement.")
        p_q_ballot.set_defaults(func=cmd_quorum)

        p_q_pol_path = quorum_sub.add_parser("policy-path", help="Check a filesystem path against PolicyGate.")
        p_q_pol_path.add_argument("path", help="Path to check.")
        p_q_pol_path.add_argument("--root", action="append", dest="roots", default=None, help="Allowed root (repeatable; default: cwd).")
        p_q_pol_path.add_argument("--context", default="", help="Optional context label.")
        p_q_pol_path.set_defaults(func=cmd_quorum)

        p_q_pol_cmd = quorum_sub.add_parser("policy-cmd", help="Check a command argv against PolicyGate.")
        p_q_pol_cmd.add_argument("--allow-cmd", action="append", dest="allow_cmds", default=None, help="Allowed command name (repeatable).")
        p_q_pol_cmd.add_argument("--context", default="", help="Optional context label.")
        p_q_pol_cmd.add_argument("cmd_argv", nargs=argparse.REMAINDER, help="Command argv to check.")
        p_q_pol_cmd.set_defaults(func=cmd_quorum)

        p_q_integ = quorum_sub.add_parser("integrity", help="Check a Python file for stub/integrity issues via IntegrityCheck.")
        p_q_integ.add_argument("path", help="Python file path to inspect.")
        p_q_integ.set_defaults(func=cmd_quorum)

    for _cmd, _dest, _help, _fn in (
        ("shadow-rsi", "shadow_rsi_args", "Run offline Shadow RSI Daemon on telemetry runs.", cmd_shadow_rsi),
        ("experiment-scientist", "experiment_scientist_args", "Forward commands to fractalpus.rsi.experiment.", cmd_experiment_scientist),
        ("topology", "topology_args", "Forward commands to fractalpus.topology_router.", cmd_topology),
        ("causal-replay", "causal_replay_args", "Forward commands to fractalpus.causal_replay.", cmd_causal_replay),
        ("proof-verify", "proof_verify_args", "Forward commands to fractalpus.proof_verifier.", cmd_proof_verify),
        ("autocurriculum", "autocurriculum_args", "Forward commands to benchmarks.azr_autocurriculum_w21c.", cmd_autocurriculum),
    ):
        if _cmd not in skip:
            _p = subparsers.add_parser(_cmd, add_help=False, help=_help)
            _p.add_argument(_dest, nargs=argparse.REMAINDER)
            _p.set_defaults(func=_fn)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_shadow_rsi",
    "cmd_experiment_scientist",
    "cmd_causal_replay",
    "cmd_proof_verify",
    "cmd_autocurriculum",
    "cmd_topology",
    "cmd_quorum",
    "cmd_dogfood_run",
    "cmd_script",
    "cmd_jit",
    "cmd_blackboard",
    "cmd_tablets",
    "cmd_wire",
    "passthrough_dispatch",
    "register_parser",
)
