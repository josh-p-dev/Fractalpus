"""Drop-in CLI command cell: ``fractalpus gh-orchestrate``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.multiseat_orchestrator import (
    DEFAULT_RECEIPT_DIR,
    DesktopIsolationError,
    MultiSeatWorkflowOrchestrator,
    PurityReceiptChain,
    WorkflowDAG,
    default_multiseat_workflow,
)

DEFAULT_CHAIN_PATH = DEFAULT_RECEIPT_DIR / "multiseat_chain.json"


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-orchestrate",
        help="Orchestrate parallel isolated multi-seat Ghost Hands workflow DAGs.",
    )
    parser.add_argument(
        "--mode",
        choices=("plan", "run", "dry-run", "status"),
        default="dry-run",
        help="Execution mode: plan, run, dry-run, or status (default: dry-run).",
    )
    parser.add_argument(
        "--workflow",
        default=None,
        help="Optional path to a JSON workflow DAG spec (defaults to built-in 3-seat DAG).",
    )
    parser.add_argument(
        "--receipt-out",
        default=None,
        help=f"Optional output path for SHA-256 PurityReceiptChain JSON (default when running: {DEFAULT_CHAIN_PATH}).",
    )
    parser.add_argument(
        "--verify-chain",
        default=None,
        help="Verify an existing PurityReceiptChain JSON file fail-closed (exit 0 if valid, else 1).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_orchestrate)
    return parser


def _emit_error(message: str, *, as_json: bool, exit_code: int = 1) -> int:
    payload = {"ok": False, "error": message}
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"error: {message}", file=sys.stderr)
    return exit_code


def _handle_verify_chain(chain_path_str: str, *, as_json: bool) -> int:
    chain_path = Path(chain_path_str).expanduser()
    if not chain_path.is_file():
        return _emit_error(f"Receipt chain file not found: {chain_path}", as_json=as_json)
    try:
        chain = PurityReceiptChain.load_json(chain_path)
    except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
        return _emit_error(f"Failed to load receipt chain '{chain_path}': {exc}", as_json=as_json)

    valid = chain.verify_chain()
    payload = {
        "ok": valid,
        "chain_path": str(chain_path),
        "length": len(chain.links),
        "head_hash": chain.head_hash,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"chain_valid={valid} length={len(chain.links)} "
            f"head_hash={chain.head_hash} chain_path={chain_path}"
        )
    return 0 if valid else 1


def _load_workflow(workflow_path_str: str | None) -> WorkflowDAG:
    if not workflow_path_str:
        return default_multiseat_workflow()
    wf_path = Path(workflow_path_str).expanduser()
    if not wf_path.is_file():
        raise ValueError(f"Workflow file not found: {wf_path}")
    try:
        raw = json.loads(wf_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to parse workflow JSON '{wf_path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise TypeError(f"Workflow JSON must be an object: {wf_path}")
    return WorkflowDAG.from_dict(raw)


def _handle_status(receipt_path: Path, *, as_json: bool) -> int:
    if not receipt_path.is_file():
        return _emit_error(f"Receipt chain file not found: {receipt_path}", as_json=as_json)
    try:
        chain = PurityReceiptChain.load_json(receipt_path)
    except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
        return _emit_error(f"Failed to load receipt chain '{receipt_path}': {exc}", as_json=as_json)

    valid = chain.verify_chain()
    payload = {
        "ok": valid,
        "mode": "status",
        "receipt_path": str(receipt_path),
        "length": len(chain.links),
        "head_hash": chain.head_hash,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"status chain_valid={valid} length={len(chain.links)} "
            f"head_hash={chain.head_hash} receipt_path={receipt_path}"
        )
    return 0 if valid else 1


def cmd_gh_orchestrate(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    if args.verify_chain:
        return _handle_verify_chain(args.verify_chain, as_json=as_json)

    mode = str(args.mode)
    if mode == "status":
        receipt_path = Path(args.receipt_out).expanduser() if args.receipt_out else DEFAULT_CHAIN_PATH
        return _handle_status(receipt_path, as_json=as_json)

    try:
        dag = _load_workflow(args.workflow)
        orchestrator = MultiSeatWorkflowOrchestrator()
        if mode == "plan":
            plan = orchestrator.plan(dag)
            if as_json:
                print(json.dumps(plan, indent=2))
            else:
                print(
                    f"workflow={plan['workflow_id']} nodes={plan['node_count']} "
                    f"waves={plan['wave_count']} "
                    f"parallelism={plan['headroom']['recommended_parallelism']}"
                )
            return 0

        is_dry_run = mode == "dry-run"
        if args.receipt_out:
            receipt_out: Path | None = Path(args.receipt_out).expanduser()
        elif not is_dry_run:
            receipt_out = DEFAULT_CHAIN_PATH
        else:
            receipt_out = None

        result = orchestrator.run(dag, dry_run=is_dry_run, receipt_out=receipt_out)
    except InputPurityViolation as exc:
        payload = {
            "ok": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "error": str(exc),
            "verdict": exc.verdict.to_dict(),
        }
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except (DesktopIsolationError, ValueError, KeyError, TypeError) as exc:
        return _emit_error(str(exc), as_json=as_json, exit_code=1)

    payload = result.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"workflow={result.workflow_id} ok={result.ok} dry_run={result.dry_run} "
            f"nodes={len(result.node_results)} head_hash={result.receipt_chain.head_hash}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="gh-orchestrate",
    help="Orchestrate parallel isolated multi-seat Ghost Hands workflow DAGs.",
    register_parser=register_parser,
    handler=cmd_gh_orchestrate,
    group="ghost-hands",
)
