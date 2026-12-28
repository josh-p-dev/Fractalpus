"""Cellular CLI command: ``fractalpus gravity-well`` (REV-82)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.metacognition.gravity_well import GravityWellEngine
from fractalpus.metacognition.impulse_sensor import ImpulseContext, ToolEvent
from fractalpus.metacognition.intervention_bridge import InterventionBridge


def _repo_root() -> Path:
    cwd = Path.cwd().resolve()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))


def _load_context(args: argparse.Namespace) -> ImpulseContext:
    event_raw = getattr(args, "event", None)
    if event_raw:
        candidate = Path(str(event_raw))
        text = candidate.read_text(encoding="utf-8") if candidate.is_file() else str(event_raw)
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("--event payload must be a JSON object")
        return ImpulseContext.from_mapping(data)

    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name=str(getattr(args, "tool_name", None) or "cli"),
            target=str(getattr(args, "target", None) or ""),
            action_kind=str(getattr(args, "action_kind", None) or "generic"),
            summary=str(getattr(args, "summary", None) or ""),
        )
    )


def cmd_gravity_well(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "gravity_well_cmd", None)
    as_json = bool(getattr(args, "json", False))
    root = _repo_root()
    bridge = InterventionBridge(repo_root=root, log_path=getattr(args, "log_path", None))

    if subcmd == "evaluate":
        try:
            context = _load_context(args)
        except Exception as exc:
            _emit({"ok": False, "error": f"INVALID_EVENT: {exc}"}, as_json=as_json)
            return 1
        engine = GravityWellEngine(repo_root=root, intervention_bridge=bridge)
        decision = engine.evaluate(context, log_intervention=not bool(getattr(args, "no_log", False)))
        payload = {"ok": True, **decision.to_dict()}
        _emit(payload, as_json=as_json)
        return 0 if decision.allowed else 2

    if subcmd == "history":
        rows = bridge.load_history(
            limit=getattr(args, "limit", None),
            impulse_kind=getattr(args, "impulse_kind", None),
        )
        _emit({"ok": True, "count": len(rows), "records": rows}, as_json=as_json)
        return 0

    if subcmd == "stats":
        stats = bridge.compute_stats()
        _emit({"ok": True, **stats}, as_json=as_json)
        return 0

    _emit(
        {"ok": False, "error": "MISSING_SUBCOMMAND", "supported": ["evaluate", "history", "stats"]},
        as_json=as_json,
    )
    return 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_gw = subparsers.add_parser(
        "gravity-well",
        help="Forced Metacognition Gravity-Well Engine (evaluate, history, stats).",
    )
    gw_sub = p_gw.add_subparsers(dest="gravity_well_cmd")

    p_eval = gw_sub.add_parser("evaluate", help="Evaluate an impulse event against S0+S1+S2 gravity wells.")
    p_eval.add_argument("--event", default=None, help="JSON string or path to ImpulseContext JSON file.")
    p_eval.add_argument("--tool-name", dest="tool_name", default="cli", help="Tool name when --event omitted.")
    p_eval.add_argument("--action-kind", dest="action_kind", default="generic", help="Action kind when --event omitted.")
    p_eval.add_argument("--target", default="", help="Action target when --event omitted.")
    p_eval.add_argument("--summary", default="", help="Action summary when --event omitted.")
    p_eval.add_argument("--log-path", dest="log_path", default=None, help="Override intervention JSONL path.")
    p_eval.add_argument("--no-log", dest="no_log", action="store_true", help="Skip appending to JSONL log.")
    p_eval.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_eval.set_defaults(func=cmd_gravity_well)

    p_hist = gw_sub.add_parser("history", help="Inspect Gravity-Well intervention history JSONL.")
    p_hist.add_argument("--limit", type=int, default=None, help="Return only the last N records.")
    p_hist.add_argument("--impulse-kind", dest="impulse_kind", default=None, help="Filter by impulse kind.")
    p_hist.add_argument("--log-path", dest="log_path", default=None, help="Override intervention JSONL path.")
    p_hist.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_hist.set_defaults(func=cmd_gravity_well)

    p_stats = gw_sub.add_parser("stats", help="Show SS-31 intervention credit statistics.")
    p_stats.add_argument("--log-path", dest="log_path", default=None, help="Override intervention JSONL path.")
    p_stats.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_stats.set_defaults(func=cmd_gravity_well)

    p_gw.set_defaults(func=cmd_gravity_well)
    return p_gw


COMMAND_SPEC = CommandSpec(
    name="gravity-well",
    help="Forced Metacognition Gravity-Well Engine (evaluate, history, stats).",
    register_parser=register_parser,
    handler=cmd_gravity_well,
    group="metacognition",
)
