"""Cellular CLI command: ``fractalpus belief-dag`` (Reason+Expiry supersession DAG)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.consolidation.supersession_graph import (
    DEFAULT_DAG_RELPATH,
    BeliefSupersessionGraph,
    SupersessionValidationError,
)

ORGAN_ID = "fractalpus.commands.belief_dag_cmd"
CONSUMER_ID = "fractalpus.cli"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus belief-dag {phase}",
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


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _graph_from_args(args: argparse.Namespace) -> BeliefSupersessionGraph:
    raw_path = getattr(args, "path", None)
    path = Path(raw_path) if raw_path else DEFAULT_DAG_RELPATH
    return BeliefSupersessionGraph(path)


def cmd_belief_dag(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "belief_dag_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    graph = _graph_from_args(args)

    try:
        if subcmd == "supersede":
            edge = graph.add_edge(
                args.belief_id,
                args.superseded_by,
                reason=args.reason,
                expiry_utc=args.expiry_utc,
                evidence_digest=getattr(args, "evidence_digest", "") or "",
            )
            payload: dict[str, Any] = {
                "ok": True,
                "command": "supersede",
                "path": str(graph.path),
                "edge": edge.to_dict(),
            }
            _emit_cli_activation(
                phase="supersede",
                before=f"belief={edge.belief_id}",
                after=f"superseded_by={edge.superseded_by},expiry={edge.expiry_utc}",
                receipt_id=f"belief-dag-supersede:{edge.belief_id}->{edge.superseded_by}",
                changed=True,
                detail={"belief_id": edge.belief_id, "superseded_by": edge.superseded_by},
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "resolve":
            result = graph.resolve_detail(
                args.belief_id,
                now_utc=getattr(args, "now_utc", None),
            )
            payload = {
                "ok": True,
                "command": "resolve",
                "path": str(graph.path),
                **result.to_dict(),
            }
            _emit_cli_activation(
                phase="resolve",
                before=f"belief={result.query_belief_id}",
                after=f"active={result.active_belief_id}",
                receipt_id=f"belief-dag-resolve:{result.query_belief_id}->{result.active_belief_id}",
                changed=result.superseded,
                detail={
                    "query_belief_id": result.query_belief_id,
                    "active_belief_id": result.active_belief_id,
                },
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "lineage":
            lineage = graph.get_lineage(
                args.belief_id,
                now_utc=getattr(args, "now_utc", None),
            )
            payload = {
                "ok": True,
                "command": "lineage",
                "path": str(graph.path),
                **lineage,
            }
            _emit_cli_activation(
                phase="lineage",
                before=f"belief={lineage['belief_id']}",
                after=f"ancestors={len(lineage['ancestors'])},descendants={len(lineage['descendants'])}",
                receipt_id=f"belief-dag-lineage:{lineage['belief_id']}",
                changed=False,
                detail={"belief_id": lineage["belief_id"]},
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "status":
            if bool(getattr(args, "quarantine", False)):
                graph.quarantine_corrupt()
            status = graph.status(now_utc=getattr(args, "now_utc", None))
            payload = {
                "ok": True,
                "command": "status",
                **status,
            }
            _emit_cli_activation(
                phase="status",
                before=f"path={graph.path}",
                after=f"edges={status['total_valid_edges']},quarantined={status['quarantined_count']}",
                receipt_id=f"belief-dag-status:{status['total_valid_edges']}:{status['quarantined_count']}",
                changed=False,
                detail={
                    "total_valid_edges": status["total_valid_edges"],
                    "quarantined_count": status["quarantined_count"],
                },
            )
            _emit(payload, as_json=as_json)
            return 0

        raise ValueError(f"Unknown belief-dag subcommand: {subcmd!r}")
    except SupersessionValidationError as exc:
        err_payload = {
            "ok": False,
            "command": subcmd,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            print(f"belief-dag error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "belief-dag",
        help="Append-only Reason+Expiry belief supersession DAG & lineage store.",
    )
    p_root.add_argument(
        "--path",
        default=str(DEFAULT_DAG_RELPATH),
        help=f"Path to append-only belief supersession JSONL store (default: {DEFAULT_DAG_RELPATH}).",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_belief_dag, belief_dag_cmd="status")
    sub = p_root.add_subparsers(dest="belief_dag_cmd")

    p_sup = sub.add_parser(
        "supersede",
        help="Append a validated Reason+Expiry supersession edge.",
    )
    p_sup.add_argument("--belief-id", required=True, help="Belief ID being superseded.")
    p_sup.add_argument("--superseded-by", required=True, help="Replacement belief ID.")
    p_sup.add_argument("--reason", required=True, help="Explicit non-empty reason for supersession.")
    p_sup.add_argument(
        "--expiry-utc",
        required=True,
        help="Timezone-aware ISO-8601 expiry timestamp (e.g. 2027-01-01T00:00:00Z).",
    )
    p_sup.add_argument("--evidence-digest", default="", help="Optional evidence digest.")
    p_sup.add_argument("--path", default=str(DEFAULT_DAG_RELPATH), help="Path to JSONL store.")
    p_sup.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_sup.set_defaults(func=cmd_belief_dag, belief_dag_cmd="supersede")

    p_res = sub.add_parser(
        "resolve",
        help="Resolve a belief ID transitively through active (non-expired) edges.",
    )
    p_res.add_argument("--belief-id", required=True, help="Belief ID to resolve.")
    p_res.add_argument("--now-utc", default=None, help="Optional ISO-8601 evaluation timestamp.")
    p_res.add_argument("--path", default=str(DEFAULT_DAG_RELPATH), help="Path to JSONL store.")
    p_res.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_res.set_defaults(func=cmd_belief_dag, belief_dag_cmd="resolve")

    p_lin = sub.add_parser(
        "lineage",
        help="Show ancestors, descendants, and active resolution for a belief ID.",
    )
    p_lin.add_argument("--belief-id", required=True, help="Belief ID to inspect.")
    p_lin.add_argument("--now-utc", default=None, help="Optional ISO-8601 evaluation timestamp.")
    p_lin.add_argument("--path", default=str(DEFAULT_DAG_RELPATH), help="Path to JSONL store.")
    p_lin.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_lin.set_defaults(func=cmd_belief_dag, belief_dag_cmd="lineage")

    p_status = sub.add_parser(
        "status",
        help="Report DAG edge counts, active/expired breakdown, and quarantined lines.",
    )
    p_status.add_argument("--now-utc", default=None, help="Optional ISO-8601 evaluation timestamp.")
    p_status.add_argument(
        "--quarantine",
        action="store_true",
        help="Persist any detected corrupt JSONL lines to the quarantine sidecar file.",
    )
    p_status.add_argument("--path", default=str(DEFAULT_DAG_RELPATH), help="Path to JSONL store.")
    p_status.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_status.set_defaults(func=cmd_belief_dag, belief_dag_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="belief-dag",
    help="Append-only Reason+Expiry belief supersession DAG & lineage store.",
    register_parser=register_parser,
    handler=cmd_belief_dag,
    group="consolidation",
)
