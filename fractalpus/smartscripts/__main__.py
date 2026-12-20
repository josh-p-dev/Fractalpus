"""Command-line interface for Fractalpus SmartScripts Engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .compiler import SmartScriptCompiler
from .healer import SelfHealingEngine, _parse_flag_hints, main as healer_main
from .recorder import (
    TrajectoryRecorder,
    append_session_step,
    finish_session,
    start_session,
)
from .runtime import SmartScriptRuntime, SmartScriptStore

DEFAULT_STORE_DIR = ".ops/smartscripts"
DEFAULT_WAL_PATH = ".ops/smartscripts/trajectories.wal.jsonl"
DEFAULT_SESSION_DIR = ".ops/smartscripts/sessions"


def _parse_typed_value(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _parse_inputs(pairs: Sequence[str] | None) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    if not pairs:
        return inputs
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        inputs[key] = _parse_typed_value(value)
    return inputs


def _strip_leading_dashdash(argv: Sequence[str] | None) -> list[str]:
    items = list(argv or [])
    if items and items[0] == "--":
        items = items[1:]
    return items


def _emit_output(payload: Any, *, as_json: bool, summary: str | None = None) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    elif summary is not None:
        print(summary)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _emit_error(message: str, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"error": message}, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)


def _cmd_record(args: argparse.Namespace) -> int:
    cmd = _strip_leading_dashdash(args.cmd)
    if not cmd:
        _emit_error("record requires a command after --", as_json=args.json)
        return 2
    inputs = _parse_inputs(args.input)
    with TrajectoryRecorder(
        args.workflow,
        wal_path=args.wal,
        inputs=inputs,
    ) as recorder:
        step = recorder.run_shell(cmd)
        trajectory = recorder.finish(verified=step.succeeded)
    payload = trajectory.to_dict()
    summary = (
        f"recorded workflow={trajectory.workflow_name} "
        f"trajectory_id={trajectory.trajectory_id} "
        f"exit_code={step.exit_code} succeeded={step.succeeded}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if step.succeeded else 1


def _cmd_record_start(args: argparse.Namespace) -> int:
    inputs = _parse_inputs(args.input)
    result = start_session(
        args.workflow,
        session_dir=args.session_dir,
        wal_path=args.wal,
        inputs=inputs,
    )
    session_id = result.get("session_id", "") if isinstance(result, dict) else str(result)
    summary = f"started session={session_id} workflow={args.workflow}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def _cmd_record_step(args: argparse.Namespace) -> int:
    cmd = _strip_leading_dashdash(args.cmd)
    if not cmd:
        _emit_error("record-step requires a command after --", as_json=args.json)
        return 2
    step = append_session_step(
        args.session,
        session_dir=args.session_dir,
        argv=cmd,
    )
    payload = step.to_dict()
    summary = (
        f"session={args.session} step={step.step_index} "
        f"exit_code={step.exit_code} succeeded={step.succeeded}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if step.succeeded else 1


def _cmd_record_finish(args: argparse.Namespace) -> int:
    trajectory = finish_session(args.session, session_dir=args.session_dir)
    payload = trajectory.to_dict()
    summary = (
        f"finished session={args.session} "
        f"trajectory_id={trajectory.trajectory_id} "
        f"steps={len(trajectory.steps)}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0


def _cmd_compile(args: argparse.Namespace) -> int:
    require_live = True
    if args.allow_synthetic:
        require_live = False
    elif args.require_live:
        require_live = True

    compiler = SmartScriptCompiler(
        min_verified_runs=args.min_runs,
        require_live_provenance=require_live,
    )
    manifest, script_path = compiler.compile_from_wal(
        args.wal,
        args.workflow,
        out_dir=args.out_dir,
    )
    payload = {
        "manifest": manifest.to_dict(),
        "script_path": str(script_path),
    }
    summary = (
        f"compiled skill_id={manifest.skill_id} version={manifest.version} "
        f"steps={len(manifest.steps)} script={script_path}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0


def _resolve_store_dir(store_dir: str | None, sandbox: str | None) -> str:
    if store_dir is not None and store_dir != DEFAULT_STORE_DIR:
        return store_dir
    if sandbox is not None:
        return str(Path(sandbox) / ".ops" / "smartscripts")
    return DEFAULT_STORE_DIR


def _cmd_list(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    skills = store.list_skills()
    if not skills:
        summary = "no smartscripts found"
    else:
        lines = []
        for skill in skills:
            sid = skill.get("skill_id", "?")
            ver = skill.get("active_version", "?")
            wf = skill.get("workflow_name", "")
            lines.append(f"{sid} (v{ver}) {wf}".strip())
        summary = "\n".join(lines)
    _emit_output(skills, as_json=args.json, summary=summary)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    manifest, manifest_path, script_path = store.load_manifest(
        args.skill_id,
        version=args.version,
    )
    integrity_ok, integrity_msg = manifest.verify_integrity(script_path)
    payload = {
        "manifest": manifest.to_dict(),
        "manifest_path": str(manifest_path),
        "script_path": str(script_path),
        "integrity_ok": integrity_ok,
        "integrity_message": integrity_msg,
    }
    summary = (
        f"skill_id={manifest.skill_id} version={manifest.version} "
        f"workflow={manifest.workflow_name} steps={len(manifest.steps)} "
        f"integrity_ok={integrity_ok} ({integrity_msg})"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if integrity_ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    inputs = _parse_inputs(args.input)
    sandbox = getattr(args, "sandbox", None)
    if sandbox is not None:
        inputs.setdefault("repo_root", str(Path(sandbox).resolve()))
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        inputs.setdefault("dry_run", True)

    store_dir = _resolve_store_dir(args.store_dir, sandbox)
    healer: SelfHealingEngine | None = None
    if args.auto_heal:
        flag_hints = _parse_flag_hints(getattr(args, "flag_hint", []))
        repair_callback = None
        try:
            from .fleet_ops import (  # type: ignore[import-not-found]
                build_fleet_repair_callback,
                default_flag_hints,
            )

            merged: dict[str, str] = {}
            if callable(default_flag_hints):
                base = default_flag_hints(args.skill_id)
                if isinstance(base, dict):
                    merged.update(base)
            elif isinstance(default_flag_hints, dict):
                merged.update(default_flag_hints)
            merged.update(flag_hints)
            flag_hints = merged
            repair_callback = build_fleet_repair_callback(flag_hints)
        except ImportError:
            pass
        healer = SelfHealingEngine(flag_hints=flag_hints, repair_callback=repair_callback)

    runtime = SmartScriptRuntime(store_dir=store_dir, healer=healer)
    receipt = runtime.run(
        args.skill_id,
        inputs,
        version=args.version,
        auto_heal=args.auto_heal,
        dry_run=dry_run,
    )
    payload = receipt.to_dict()
    summary = (
        f"run skill_id={receipt.skill_id} version={receipt.version} "
        f"success={receipt.success} healed={receipt.healed} "
        f"latency_ms={receipt.latency_ms:.1f} tokens_used={receipt.tokens_used}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if receipt.success else 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    result = store.rollback(
        args.skill_id,
        args.to_version,
        reason=args.reason,
    )
    summary = (
        f"rolled back skill_id={args.skill_id} to_version={args.to_version} "
        f"reason={args.reason}"
    )
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    runtime = SmartScriptRuntime(store_dir=_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    stats = runtime.get_stats()
    _emit_output(stats, as_json=args.json)
    return 0


def _cmd_heal(args: argparse.Namespace) -> int:
    rest = list(args.rest)
    if getattr(args, "json", False) and "--json" not in rest:
        rest.append("--json")
    return healer_main(rest)


def _cmd_fleet_list(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from .fleet_ops import list_fleet_skills  # type: ignore[import-not-found]

        skills = list_fleet_skills(store_dir=store_dir)
    except ImportError:
        skills = SmartScriptStore(store_dir).list_skills()

    if not skills:
        summary = "no fleet smartscripts found"
    else:
        lines = []
        for skill in skills:
            sid = skill.get("skill_id", "?")
            ver = skill.get("active_version", "?")
            wf = skill.get("workflow_name", "")
            lines.append(f"{sid} (v{ver}) {wf}".strip())
        summary = "\n".join(lines)
    _emit_output(skills, as_json=args.json, summary=summary)
    return 0


def _cmd_fleet_materialize(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from .fleet_ops import materialize_fleet_scripts  # type: ignore[import-not-found]
    except ImportError as exc:
        _emit_error(f"fleet_ops unavailable: {exc}", as_json=args.json)
        return 1

    result = materialize_fleet_scripts(
        store_dir=store_dir,
        skill_id=args.skill_id,
        overwrite=args.overwrite,
    )
    summary = f"materialized fleet smartscripts into {store_dir}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def build_parser() -> argparse.ArgumentParser:
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts",
        description="Fractalpus SmartScripts Engine CLI.",
        parents=[json_parent],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # record
    p_record = subparsers.add_parser(
        "record",
        help="Record a single shell command execution into the WAL.",
        parents=[json_parent],
    )
    p_record.add_argument("--workflow", required=True, help="Workflow name.")
    p_record.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_record.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Workflow input key=value pair (repeatable).",
    )
    p_record.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after --.")
    p_record.set_defaults(func=_cmd_record)

    # record-start
    p_start = subparsers.add_parser(
        "record-start",
        help="Start a multi-step recording session.",
        parents=[json_parent],
    )
    p_start.add_argument("--workflow", required=True, help="Workflow name.")
    p_start.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_start.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_start.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Workflow input key=value pair (repeatable).",
    )
    p_start.set_defaults(func=_cmd_record_start)

    # record-step
    p_step = subparsers.add_parser(
        "record-step",
        help="Append and execute a shell step in an active session.",
        parents=[json_parent],
    )
    p_step.add_argument("--session", required=True, help="Session identifier.")
    p_step.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_step.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after --.")
    p_step.set_defaults(func=_cmd_record_step)

    # record-finish
    p_finish = subparsers.add_parser(
        "record-finish",
        help="Finish a recording session and commit to the WAL.",
        parents=[json_parent],
    )
    p_finish.add_argument("--session", required=True, help="Session identifier.")
    p_finish.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_finish.set_defaults(func=_cmd_record_finish)

    # compile
    p_compile = subparsers.add_parser(
        "compile",
        help="Compile recorded trajectories for a workflow into a SmartScript.",
        parents=[json_parent],
    )
    p_compile.add_argument("--workflow", required=True, help="Workflow name.")
    p_compile.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_compile.add_argument(
        "--out-dir",
        default=None,
        help="Output store directory (defaults to compiler default).",
    )
    prov_group = p_compile.add_mutually_exclusive_group()
    prov_group.add_argument(
        "--require-live",
        action="store_true",
        default=False,
        help="Require live execution provenance (default).",
    )
    prov_group.add_argument(
        "--allow-synthetic",
        action="store_true",
        default=False,
        help="Allow synthetic test provenance.",
    )
    p_compile.add_argument(
        "--min-runs",
        type=int,
        default=2,
        help="Minimum verified runs required to compile.",
    )
    p_compile.set_defaults(func=_cmd_compile)

    # list
    p_list = subparsers.add_parser(
        "list",
        help="List compiled SmartScripts in the store.",
        parents=[json_parent],
    )
    p_list.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_list.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_list.set_defaults(func=_cmd_list)

    # inspect
    p_inspect = subparsers.add_parser(
        "inspect",
        help="Inspect a SmartScript manifest and verify integrity.",
        parents=[json_parent],
    )
    p_inspect.add_argument("skill_id", help="Skill ID to inspect.")
    p_inspect.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_inspect.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_inspect.add_argument(
        "--version",
        type=int,
        default=None,
        help="Specific version number (defaults to active version).",
    )
    p_inspect.set_defaults(func=_cmd_inspect)

    # run
    p_run = subparsers.add_parser(
        "run",
        help="Execute a compiled SmartScript.",
        parents=[json_parent],
    )
    p_run.add_argument("skill_id", help="Skill ID to run.")
    p_run.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_run.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run in dry-run mode.",
    )
    p_run.add_argument(
        "--flag-hint",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="Flag replacement hint OLD=NEW (repeatable).",
    )
    p_run.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Input key=value pair (repeatable).",
    )
    p_run.add_argument(
        "--auto-heal",
        action="store_true",
        default=False,
        help="Enable SelfHealingEngine on step failure.",
    )
    p_run.add_argument(
        "--version",
        type=int,
        default=None,
        help="Specific version number (defaults to active version).",
    )
    p_run.set_defaults(func=_cmd_run)

    # rollback
    p_rollback = subparsers.add_parser(
        "rollback",
        help="Rollback a SmartScript to a previous version.",
        parents=[json_parent],
    )
    p_rollback.add_argument("skill_id", help="Skill ID to rollback.")
    p_rollback.add_argument(
        "--to-version",
        type=int,
        required=True,
        help="Target version number.",
    )
    p_rollback.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_rollback.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_rollback.add_argument(
        "--reason",
        default="operator_rollback",
        help="Rollback reason string.",
    )
    p_rollback.set_defaults(func=_cmd_rollback)

    # stats
    p_stats = subparsers.add_parser(
        "stats",
        help="Show SmartScript runtime statistics.",
        parents=[json_parent],
    )
    p_stats.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_stats.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_stats.set_defaults(func=_cmd_stats)

    # heal
    p_heal = subparsers.add_parser(
        "heal",
        help="Run a SmartScript with SelfHealingEngine enabled.",
        add_help=False,
    )
    p_heal.add_argument("rest", nargs=argparse.REMAINDER)
    p_heal.set_defaults(func=_cmd_heal)

    # fleet
    p_fleet = subparsers.add_parser(
        "fleet",
        help="Fleet SmartScripts operations.",
        parents=[json_parent],
    )
    fleet_subparsers = p_fleet.add_subparsers(dest="fleet_command", required=True)

    p_fleet_list = fleet_subparsers.add_parser(
        "list",
        help="List fleet SmartScripts.",
        parents=[json_parent],
    )
    p_fleet_list.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_list.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_list.set_defaults(func=_cmd_fleet_list)

    p_fleet_inspect = fleet_subparsers.add_parser(
        "inspect",
        help="Inspect a fleet SmartScript manifest.",
        parents=[json_parent],
    )
    p_fleet_inspect.add_argument("skill_id", help="Skill ID to inspect.")
    p_fleet_inspect.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_inspect.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_inspect.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_fleet_inspect.set_defaults(func=_cmd_inspect)

    p_fleet_run = fleet_subparsers.add_parser(
        "run",
        help="Execute a fleet SmartScript.",
        parents=[json_parent],
    )
    p_fleet_run.add_argument("skill_id", help="Skill ID to run.")
    p_fleet_run.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_run.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_run.add_argument("--dry-run", action="store_true", default=False, help="Run in dry-run mode.")
    p_fleet_run.add_argument("--auto-heal", action="store_true", default=False, help="Enable SelfHealingEngine.")
    p_fleet_run.add_argument("--flag-hint", action="append", default=[], metavar="OLD=NEW", help="Flag replacement hint.")
    p_fleet_run.add_argument("--input", action="append", default=[], metavar="K=V", help="Input key=value pair.")
    p_fleet_run.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_fleet_run.set_defaults(func=_cmd_run)

    p_fleet_mat = fleet_subparsers.add_parser(
        "materialize",
        help="Materialize fleet SmartScripts into a store.",
        parents=[json_parent],
    )
    p_fleet_mat.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_mat.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_mat.add_argument("--skill-id", default=None, help="Optional specific skill ID to materialize.")
    p_fleet_mat.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing scripts.")
    p_fleet_mat.set_defaults(func=_cmd_fleet_materialize)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    # Preserve top-level --json even when a subparser also defines --json.
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    top_level_json = False
    if "--json" in raw_argv:
        # Only peek before positional args break expectations; argparse still parses it.
        top_level_json = True

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    if top_level_json and not getattr(args, "json", False):
        args.json = True

    try:
        return int(args.func(args))
    except ValueError as exc:
        if "Invalid --input" in str(exc):
            _emit_error(str(exc), as_json=args.json)
            return 2
        _emit_error(str(exc), as_json=args.json)
        return 1
    except Exception as exc:
        _emit_error(str(exc), as_json=args.json)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
