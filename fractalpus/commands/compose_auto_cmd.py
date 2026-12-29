"""CLI command cell for ``fractalpus compose`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "compose",
        help="Autonomically compose multi-pack SmartScript pipelines from a natural language goal",
    )
    parser.add_argument(
        "goal",
        help="Natural language goal for composing a multi-pack SmartScript pipeline",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview the composed pipeline without executing (default)",
    )
    parser.add_argument(
        "--execute",
        dest="execute",
        action="store_true",
        help="Execute the composed SmartScript pipeline",
    )
    parser.add_argument(
        "--save-as",
        dest="save_as",
        default=None,
        metavar="ID",
        help="Save the composed pipeline manifest under this SmartScript ID",
    )
    parser.add_argument(
        "--overwrite",
        dest="overwrite",
        action="store_true",
        help="Allow overwriting an existing saved SmartScript manifest",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--store-dir",
        dest="store_dir",
        default=None,
        metavar="DIR",
        help="Directory storing SmartScript packs and saved manifests",
    )
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        default=".",
        metavar="DIR",
        help="Repository root directory (default: current directory)",
    )
    parser.add_argument(
        "--no-jev",
        dest="no_jev",
        action="store_true",
        help="Disable System-1 (Jev) routing and planning",
    )
    parser.add_argument(
        "--no-s2",
        dest="no_s2",
        action="store_true",
        help="Disable System-2 LLM planning",
    )
    parser.set_defaults(func=cmd_compose)
    return parser


def _emit_error(
    message: str,
    *,
    as_json: bool,
    error_type: str = "compose_error",
    details: dict[str, Any] | None = None,
) -> int:
    if as_json:
        payload: dict[str, Any] = {
            "ok": False,
            "error": message,
            "error_type": error_type,
        }
        if details:
            payload.update(details)
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"error: {message}", file=sys.stderr)
    return 1


def _validate_save_as(raw: str | None) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    cleaned = raw.strip()
    if not cleaned:
        return None, "--save-as must not be empty."
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return None, f"Invalid --save-as identifier '{raw}': must not contain path separators or '..'."
    if not cleaned[0].isalnum() or not all(ch.isalnum() or ch in "-_" for ch in cleaned):
        return (
            None,
            f"Invalid --save-as identifier '{raw}': must start with a letter/digit and use only letters, digits, '-', or '_'.",
        )
    if len(cleaned) > 128:
        return None, f"Invalid --save-as identifier '{raw}': must be at most 128 characters."
    return cleaned, None


def _coerce_result_dict(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return dict(result)
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        if isinstance(converted, dict):
            return dict(converted)
    return {
        "ok": getattr(result, "ok", True),
        "goal": getattr(result, "goal", ""),
        "tier_used": getattr(result, "tier_used", None),
        "dry_run": getattr(result, "dry_run", None),
        "executed": getattr(result, "executed", None),
        "nodes": getattr(result, "nodes", None),
        "layers": getattr(result, "layers", None),
        "edges": getattr(result, "edges", None),
        "port_edges": getattr(result, "port_edges", None),
        "estimated_cost_usd": getattr(result, "estimated_cost_usd", None),
        "estimated_latency_ms": getattr(result, "estimated_latency_ms", None),
        "cli_command": getattr(result, "cli_command", None),
        "saved_manifest_path": getattr(result, "saved_manifest_path", None),
        "error": getattr(result, "error", None),
    }


def _classify_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "port" in msg and ("mismatch" in msg or "type" in msg):
        return "port_type_mismatch"
    if "save-as" in msg or "save_as" in msg or "manifest id" in msg:
        return "invalid_save_as"
    if "goal" in msg and "empty" in msg:
        return "empty_goal"
    return "compose_error"


def format_compose_result(payload: dict[str, Any]) -> str:
    """Format a composed SmartScript pipeline result for human-readable output."""
    goal = payload.get("goal", "")
    tier_used = payload.get("tier_used") or payload.get("tier") or "unknown"
    executed = bool(payload.get("executed", False))
    dry_run = bool(payload.get("dry_run", not executed))
    status = "Executed" if executed else ("Dry-Run Preview" if dry_run else "Planned")

    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    nodes = payload.get("nodes") if payload.get("nodes") is not None else plan.get("nodes")
    layers = payload.get("layers") if payload.get("layers") is not None else plan.get("layers")
    node_count = len(nodes) if isinstance(nodes, list) else (nodes if isinstance(nodes, int) else 0)
    layer_count = len(layers) if isinstance(layers, list) else (layers if isinstance(layers, int) else 0)

    raw_edges = payload.get("port_edges")
    if raw_edges is None:
        raw_edges = payload.get("edges") if payload.get("edges") is not None else plan.get("edges")
    edges = raw_edges if isinstance(raw_edges, list) else []

    cost_usd = payload.get("estimated_cost_usd")
    if cost_usd is None:
        cost_usd = payload.get("cost_estimate_usd")
    latency_ms = payload.get("estimated_latency_ms")
    if latency_ms is None:
        latency_ms = payload.get("latency_estimate_ms")

    cost_text = f"${float(cost_usd):.4f}" if isinstance(cost_usd, (int, float)) else "n/a"
    latency_text = f"{float(latency_ms):.0f} ms" if isinstance(latency_ms, (int, float)) else "n/a"

    cli_command = payload.get("cli_command")
    saved_manifest = (
        payload.get("saved_manifest_path")
        or payload.get("manifest_path")
        or payload.get("saved_path")
    )

    lines = [
        f"Goal: {goal}",
        f"Tier Used: {tier_used}",
        f"Status: {status}",
        f"Nodes / Layers: {node_count} nodes / {layer_count} layers",
        f"Port Edges: {len(edges)}",
        f"Estimates: cost={cost_text}, latency={latency_text}",
    ]

    if isinstance(nodes, list) and nodes:
        node_labels: list[str] = []
        for node in nodes:
            if isinstance(node, dict):
                node_id = node.get("id") or node.get("node_id") or "?"
                pack_id = node.get("pack_id") or node.get("pack") or ""
                node_labels.append(f"{node_id}({pack_id})" if pack_id else str(node_id))
            else:
                node_labels.append(str(node))
        lines.append(f"  Nodes: {', '.join(node_labels)}")

    if edges:
        edge_labels: list[str] = []
        for edge in edges:
            if isinstance(edge, dict):
                src = edge.get("from_node") or edge.get("source") or edge.get("from") or "?"
                src_port = edge.get("from_port") or edge.get("source_port") or ""
                dst = edge.get("to_node") or edge.get("target") or edge.get("to") or "?"
                dst_port = edge.get("to_port") or edge.get("target_port") or ""
                lhs = f"{src}.{src_port}" if src_port else str(src)
                rhs = f"{dst}.{dst_port}" if dst_port else str(dst)
                edge_labels.append(f"{lhs} -> {rhs}")
            else:
                edge_labels.append(str(edge))
        lines.append(f"  Edges: {'; '.join(edge_labels)}")

    if cli_command:
        lines.append(f"CLI Command: {cli_command}")
    if saved_manifest:
        lines.append(f"Saved Manifest: {saved_manifest}")

    error_msg = payload.get("error")
    if error_msg:
        lines.append(f"Error: {error_msg}")

    return "\n".join(lines)


def cmd_compose(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))

    raw_goal = getattr(args, "goal", "")
    goal = raw_goal.strip() if isinstance(raw_goal, str) else ""
    if not goal:
        return _emit_error("Goal must not be empty.", as_json=as_json, error_type="empty_goal")

    save_as, save_err = _validate_save_as(getattr(args, "save_as", None))
    if save_err is not None:
        return _emit_error(save_err, as_json=as_json, error_type="invalid_save_as")

    if bool(getattr(args, "execute", False)):
        execute = True
        dry_run = False
    else:
        execute = False
        dry_run = True

    overwrite = bool(getattr(args, "overwrite", False))
    store_dir = getattr(args, "store_dir", None)
    repo_root = getattr(args, "repo_root", ".") or "."
    use_jev = not bool(getattr(args, "no_jev", False))
    use_s2 = not bool(getattr(args, "no_s2", False))

    try:
        from fractalpus.smartscripts.auto_composer import compose_goal

        raw_result = compose_goal(
            goal=goal,
            dry_run=dry_run,
            execute=execute,
            save_as=save_as,
            overwrite=overwrite,
            store_dir=store_dir or ".ops/smartscripts",
            repo_root=repo_root,
            use_jev=use_jev,
            use_s2=use_s2,
        )
    except Exception as exc:
        return _emit_error(
            str(exc),
            as_json=as_json,
            error_type=_classify_error(exc),
        )

    payload = _coerce_result_dict(raw_result)
    payload.setdefault("goal", goal)
    payload.setdefault("dry_run", dry_run)
    payload.setdefault("executed", execute if payload.get("ok", True) else False)

    if payload.get("ok") is False:
        err_msg = str(payload.get("error") or "Composition or execution failed.")
        if as_json:
            payload.setdefault("error", err_msg)
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(format_compose_result(payload))
            print(f"error: {err_msg}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(format_compose_result(payload))
    return 0


COMMAND_SPEC = CommandSpec(
    name="compose",
    help="Autonomically compose multi-pack SmartScript pipelines from a natural language goal",
    register_parser=register_parser,
    handler=cmd_compose,
    group="smartscripts",
)
