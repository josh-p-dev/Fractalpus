"""CLI command cell for ``fractalpus do`` and ``fractalpus do stage``."""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_STAGE_FILE_REL = Path("smartscripts") / "capability_stages.json"
_MIN_STAGE = 0
_MAX_STAGE = 3
_DEFAULT_STAGE = 1


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _load_stage_state(stage_path: Path) -> dict[str, Any]:
    if stage_path.is_file():
        try:
            raw = json.loads(stage_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "stage" in raw:
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "stage": _DEFAULT_STAGE,
        "reason": "default",
        "history": [],
        "updated_utc": _utc_now(),
    }


def _try_stage_controller(ops_dir: Path) -> Any | None:
    try:
        from fractalpus.do_cells.stage_controller import StageController  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        return StageController(
            state_path=ops_dir / _STAGE_FILE_REL,
            rsi_events_path=ops_dir / "rsi_events.jsonl",
        )
    except TypeError:
        try:
            return StageController(ops_dir / _STAGE_FILE_REL)
        except Exception:
            return None
    except Exception:
        return None


def _handle_stage(args: Any) -> int:
    started = time.perf_counter()
    ops_dir = Path(args.ops_dir) if args.ops_dir else Path(".ops")
    stage_path = ops_dir / _STAGE_FILE_REL
    ctrl = _try_stage_controller(ops_dir)

    if args.promote:
        target = args.to
        metrics: Any = None
        if args.metrics_json:
            m_path = Path(args.metrics_json)
            if m_path.is_file():
                metrics = json.loads(m_path.read_text(encoding="utf-8"))
            else:
                metrics = json.loads(args.metrics_json)

        if ctrl is not None and hasattr(ctrl, "promote"):
            try:
                result = dict(ctrl.promote(target_stage=target, metrics=metrics))
                result.setdefault("status", "ok")
                result.setdefault("action", "promote")
            except Exception as exc:
                err = {"status": "error", "action": "promote", "error": str(exc)}
                _print_output(err, as_json=args.json)
                return 3
        else:
            state = _load_stage_state(stage_path)
            prev = int(state.get("stage", _DEFAULT_STAGE))
            new_stage = prev + 1 if target is None else int(target)
            if new_stage < _MIN_STAGE or new_stage > _MAX_STAGE:
                err = {"status": "error", "error": f"Invalid stage {new_stage} (must be {_MIN_STAGE}..{_MAX_STAGE})"}
                _print_output(err, as_json=args.json)
                return 3
            now = _utc_now()
            history = list(state.get("history") or [])
            history.append({"event": "promote", "from": prev, "to": new_stage, "metrics": metrics, "timestamp_utc": now})
            state = {"stage": new_stage, "reason": "promoted", "history": history, "updated_utc": now}
            _atomic_write_json(stage_path, state)
            result = {"status": "ok", "action": "promote", "previous_stage": prev, "stage": new_stage, "path": str(stage_path)}
    elif args.demote:
        target = args.to
        reason = args.reason or "manual_demote"
        if ctrl is not None and hasattr(ctrl, "demote"):
            try:
                result = dict(ctrl.demote(reason=reason, target_stage=target))
                result.setdefault("status", "ok")
                result.setdefault("action", "demote")
                result.setdefault("reason", reason)
            except Exception as exc:
                err = {"status": "error", "action": "demote", "error": str(exc)}
                _print_output(err, as_json=args.json)
                return 3
        else:
            state = _load_stage_state(stage_path)
            prev = int(state.get("stage", _DEFAULT_STAGE))
            new_stage = max(_MIN_STAGE, prev - 1) if target is None else int(target)
            if new_stage < _MIN_STAGE or new_stage > _MAX_STAGE:
                err = {"status": "error", "error": f"Invalid stage {new_stage} (must be {_MIN_STAGE}..{_MAX_STAGE})"}
                _print_output(err, as_json=args.json)
                return 3
            now = _utc_now()
            history = list(state.get("history") or [])
            history.append({"event": "demote", "from": prev, "to": new_stage, "reason": reason, "timestamp_utc": now})
            state = {"stage": new_stage, "reason": reason, "history": history, "updated_utc": now}
            _atomic_write_json(stage_path, state)
            result = {"status": "ok", "action": "demote", "previous_stage": prev, "stage": new_stage, "reason": reason, "path": str(stage_path)}
    else:
        if ctrl is not None and hasattr(ctrl, "get_status"):
            result = dict(ctrl.get_status())
            result.setdefault("status", "ok")
            result.setdefault("action", "status")
        elif ctrl is not None and hasattr(ctrl, "status"):
            result = dict(ctrl.status())
            result.setdefault("status", "ok")
            result.setdefault("action", "status")
        else:
            state = _load_stage_state(stage_path)
            result = {"status": "ok", "action": "status", "stage": int(state.get("stage", _DEFAULT_STAGE)), "reason": state.get("reason", "default"), "updated_utc": state.get("updated_utc"), "path": str(stage_path)}

    result["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"[stage:{result.get('stage')}] {result.get('status', 'ok')} ({result['latency_ms']} ms)")
    return 0 if result.get("status", "ok") == "ok" else 3


def _print_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        route = payload.get("route", "UNKNOWN")
        status = payload.get("status", "error")
        latency = payload.get("latency_ms", 0.0)
        print(f"[{route}] {status} ({latency} ms)")


def register_parser(subparsers: Any) -> Any:
    """Register the ``fractalpus do`` CLI subparser."""
    p = subparsers.add_parser(
        "do",
        help="Route an intent through S0/S1/pin-rollback cells or manage capability stages",
    )
    p.add_argument("intent", nargs="?", default=None, help="Natural language or command intent, or 'stage'")
    p.add_argument("--path", action="append", default=None, help="Target path(s) for intent scope")
    p.add_argument("--dry-run", action="store_true", help="Do not mutate state")
    p.add_argument("--no-auto-compose", action="store_true", help="Suppress AUTO_COMPOSE_NOW routing")
    p.add_argument("--escape-reason", default=None, help="Optional escape valve reason")
    p.add_argument("--ops-dir", default=None, help="Override .ops directory path")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    # Stage flags (used when intent == "stage" or directly)
    p.add_argument("--status", action="store_true", help="Show current capability stage")
    p.add_argument("--promote", action="store_true", help="Promote capability stage")
    p.add_argument("--demote", action="store_true", help="Atomically demote capability stage")
    p.add_argument("--to", type=int, default=None, help="Target stage (0..3)")
    p.add_argument("--reason", default=None, help="Reason for stage demotion")
    p.add_argument("--metrics-json", default=None, help="Path to JSON file or inline JSON metrics for promotion")
    p.set_defaults(func=cmd_do)
    return p


def cmd_do(args: Any) -> int:
    """Execute ``fractalpus do`` or ``fractalpus do stage``."""
    intent = args.intent
    if intent == "stage" or args.status or args.promote or args.demote:
        return _handle_stage(args)

    if not intent:
        _print_output({"status": "error", "route": "INVALID_ARGS", "error": "Missing intent argument", "latency_ms": 0.0}, as_json=args.json)
        return 3

    from fractalpus.do_router import dispatch_do

    ops_dir = Path(args.ops_dir) if args.ops_dir else None
    receipt = dispatch_do(
        intent,
        target_paths=args.path or None,
        dry_run=bool(args.dry_run),
        allow_auto_compose=not bool(args.no_auto_compose),
        escape_valve_reason=args.escape_reason,
        ops_dir=ops_dir,
    )
    _print_output(receipt, as_json=args.json)

    status = str(receipt.get("status", "error"))
    if status in {"ok", "s0_fast_path"}:
        return 0
    if status == "INTELLIGENCE_UNAVAILABLE":
        return 2
    return 3


COMMAND_SPEC = CommandSpec(
    name="do",
    help="Route an intent through S0/S1/pin-rollback cells or manage capability stages",
    register_parser=register_parser,
    handler=cmd_do,
    group="automation",
)

__all__ = ["COMMAND_SPEC", "cmd_do", "register_parser"]
