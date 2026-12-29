"""Cellular CLI command: ``fractalpus smartscripts``.

Provides ``gc`` store hygiene/integrity repair via ``fractalpus.smartscripts.store_gc``,
forwards live runtime subcommands (``list``, ``inspect``, ``run``, ``rollback``,
``doctor``, ``record-start``, ``record-step``, ``record-finish``, ``compile``,
``shadow-verify``, ``graduate``, ...) to ``fractalpus.smartscripts.__main__``,
and emits guidance for archived Gen-3 subcommands (``hunt``, ``consent``,
``compose``, ``promote``).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_DEFAULT_STORE_DIR = ".ops/smartscripts"

_HELP_TEXT = """\
usage: fractalpus smartscripts <command> [options]

Store hygiene & integrity commands:
  gc [--store-dir PATH] [--sandbox PATH] [--ttl-days 14] [--dry-run] [--no-repair-hashes] [--no-remove-noise] [--no-rebuild-index] [--json]
      Remove noise/stale SmartScript dirs, repair missing manifest hashes, and rebuild capability_index.json.

Runtime commands (forwarded to fractalpus.smartscripts.__main__):
  doctor [--store-dir PATH] [--sandbox PATH] [--json]
      Run health and integrity diagnostics on the SmartScript store.
  list [--state STATE] [--store-dir PATH] [--sandbox PATH] [--json]
      List compiled SmartScripts in the store.
  inspect <skill_id> [--version N] [--store-dir PATH] [--sandbox PATH] [--json]
      Inspect a SmartScript manifest and verify integrity.
  run <skill_id> [--input K=V] [--dry-run] [--auto-heal] [--json]
      Execute a compiled SmartScript.
  rollback <skill_id> --to-version <N> [--reason TEXT] [--store-dir PATH] [--sandbox PATH] [--json]
      Roll back a SmartScript to a previous version.
  record-start --workflow <name> [--wal PATH] [--session-dir PATH] [--input K=V] [--json]
      Start a multi-step recording session.
  record-step --session <id> [--session-dir PATH] -- <command>
      Append and execute a shell step in an active session.
  record-finish --session <id> [--session-dir PATH] [--json]
      Finish a recording session and commit to the WAL.
  compile [--workflow <name> | --motif-id <id>] [--require-live] [--json]
      Compile recorded trajectories or a motif into a SmartScript.
  shadow-verify <skill_id> [--auto-activate] [--json]
      Shadow-verify a compiled SmartScript before activation.
  graduate <skill_id> [--dry-run] [--open-pr] [--json]
      Graduate a verified SmartScript.
"""


_ARCHIVED_HUNTER_GUIDANCE = (
    "Gen-3 'smartscripts {subcmd}' (smartscripts_hunter) was archived in v5.5.0. "
    "Use the live SmartScripts recording & compilation pipeline instead:\n"
    "  fractalpus smartscripts record-start --workflow <name>\n"
    "  fractalpus smartscripts record-step --session <id> -- <command>\n"
    "  fractalpus smartscripts record-finish --session <id>\n"
    "  fractalpus smartscripts compile --workflow <name> --require-live\n"
    "  fractalpus smartscripts shadow-verify <skill_id> --auto-activate"
)


def _emit_archived_hunter_guidance(subcmd: str, *, as_json: bool) -> int:
    msg = _ARCHIVED_HUNTER_GUIDANCE.format(subcmd=subcmd)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "archived": True,
                    "subcommand": subcmd,
                    "error": msg,
                    "recommended_commands": [
                        "fractalpus smartscripts record-start --workflow <name>",
                        "fractalpus smartscripts record-step --session <id> -- <command>",
                        "fractalpus smartscripts record-finish --session <id>",
                        "fractalpus smartscripts compile --workflow <name> --require-live",
                        "fractalpus smartscripts shadow-verify <skill_id> --auto-activate",
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"error: {msg}", file=sys.stderr)
    return 2


def _load_hunter() -> Any:
    raise RuntimeError(
        "fractalpus.smartscripts_hunter was archived in v5.5.0 (archive/frontier-2026-12-28)."
    )


def _emit(payload: Any, *, as_json: bool, summary: str = "") -> None:
    if as_json or not summary:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(summary)


def _exit_code_for(result: Any) -> int:
    if isinstance(result, dict) and result.get("ok") is False:
        return 1
    return 0


def _resolve_repo_root(raw: str | None) -> Path:
    return Path(raw).resolve() if raw else Path.cwd().resolve()


def _parse_steps_json(raw_steps: str) -> tuple[list[Any] | None, str | None]:
    stripped = raw_steps.strip()
    if not stripped:
        return None, "Empty --steps-json value."

    source_text = stripped
    if not stripped.startswith(("[", "{")):
        try:
            candidate = Path(stripped)
            is_file = candidate.is_file()
        except OSError as exc:
            return None, f"Invalid --steps-json path or JSON: {exc}"
        if not is_file:
            return None, f"Invalid --steps-json: file not found ({stripped})."
        try:
            source_text = candidate.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"Failed to read --steps-json file ({stripped}): {exc}"

    try:
        parsed = json.loads(source_text)
    except json.JSONDecodeError as exc:
        return None, f"Invalid --steps-json JSON: {exc}"

    if not isinstance(parsed, list):
        return None, "--steps-json must decode to a JSON array of steps."
    return parsed, None


def _cmd_hunt(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts hunt")
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--scope", default=None, help="Optional consent scope override.")
    parser.add_argument("--budget-ms", type=int, default=3000, help="Wall-clock scan budget in ms.")
    parser.add_argument("--dry-run", action="store_true", help="Analyze without graduating packs.")
    parser.add_argument("--no-graduate", action="store_true", help="Disable auto-graduation.")
    parser.add_argument("--promote-tier2", action="store_true", help="Auto-promote eligible packs to Tier 2.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    try:
        hunter = _load_hunter()
    except RuntimeError:
        return _emit_archived_hunter_guidance("hunt", as_json=bool(args.json))
    result = hunter.run_hunt_cycle(
        _resolve_repo_root(args.repo_root),
        scope=args.scope,
        dry_run=bool(args.dry_run),
        budget_ms=int(args.budget_ms),
        auto_graduate=not bool(args.no_graduate),
        auto_promote_tier2=bool(args.promote_tier2),
        interactive=False,
    )
    ok = result.get("ok") if isinstance(result, dict) else True
    _emit(result, as_json=bool(args.json), summary=f"smartscripts hunt: ok={ok}")
    return _exit_code_for(result)


def _cmd_consent(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts consent")
    sub = parser.add_subparsers(dest="consent_action", required=True)

    p_show = sub.add_parser("show", help="Show active consent status.")
    p_show.add_argument("--repo-root", default=None, help="Target repository root.")
    p_show.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_set = sub.add_parser("set", help="Set consent scope and mode.")
    p_set.add_argument("--scope", required=True, help="Consent scope identifier.")
    p_set.add_argument("--mode", choices=("standing", "once"), default="standing", help="Consent mode.")
    p_set.add_argument("--global", dest="global_scope", action="store_true", help="Apply globally.")
    p_set.add_argument("--repo-root", default=None, help="Target repository root.")
    p_set.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_revoke = sub.add_parser("revoke", help="Revoke active consent.")
    p_revoke.add_argument("--global", dest="global_scope", action="store_true", help="Revoke global consent.")
    p_revoke.add_argument("--repo-root", default=None, help="Target repository root.")
    p_revoke.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve() if args.repo_root else None
    try:
        hunter = _load_hunter()
    except RuntimeError:
        return _emit_archived_hunter_guidance("consent", as_json=bool(args.json))

    if args.consent_action == "show":
        result = hunter.get_consent_status(repo_root=repo_root)
        summary = f"smartscripts consent show: ok={result.get('ok') if isinstance(result, dict) else True}"
    elif args.consent_action == "set":
        result = hunter.set_consent(
            str(args.scope),
            mode=str(args.mode),
            repo_root=repo_root,
            global_scope=bool(args.global_scope),
        )
        summary = f"smartscripts consent set: scope={args.scope} mode={args.mode}"
    else:
        result = hunter.revoke_consent(repo_root=repo_root, global_scope=bool(args.global_scope))
        summary = f"smartscripts consent revoke: global={bool(args.global_scope)}"

    _emit(result, as_json=bool(args.json), summary=summary)
    return _exit_code_for(result)


def _cmd_gc(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts gc")
    parser.add_argument(
        "--store-dir",
        default=None,
        help="SmartScript store directory (default: .ops/smartscripts).",
    )
    parser.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root (uses <sandbox>/.ops/smartscripts when --store-dir is omitted).",
    )
    parser.add_argument(
        "--ttl-days",
        type=int,
        default=14,
        help="TTL in days for stale jit-*/ephemeral unverified directories (default: 14, must be >= 0).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned removals/repairs without modifying disk.",
    )
    parser.add_argument(
        "--no-repair-hashes",
        action="store_true",
        help="Skip repairing missing/stale manifest_sha256 seals.",
    )
    parser.add_argument(
        "--no-remove-noise",
        action="store_true",
        help="Skip removing noise shell-fragment directories.",
    )
    parser.add_argument(
        "--no-rebuild-index",
        action="store_true",
        help="Skip rebuilding capability_index.json.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    ttl_days = int(args.ttl_days)
    if ttl_days < 0:
        err_msg = f"--ttl-days must be >= 0, got {ttl_days}"
        if args.json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2, sort_keys=True))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 2

    if args.store_dir is not None:
        store_dir = str(args.store_dir)
    elif args.sandbox is not None:
        store_dir = str(Path(args.sandbox) / ".ops" / "smartscripts")
    else:
        store_dir = _DEFAULT_STORE_DIR

    from fractalpus.smartscripts.store_gc import run_store_gc

    result = run_store_gc(
        store_dir,
        ttl_days=ttl_days,
        dry_run=bool(args.dry_run),
        repair_hashes=not bool(args.no_repair_hashes),
        remove_noise=not bool(args.no_remove_noise),
        rebuild_index=not bool(args.no_rebuild_index),
    )
    summary = (
        f"smartscripts gc: ok={result.get('ok')} dry_run={result.get('dry_run')} "
        f"scanned={result.get('scanned_count')} "
        f"noise_removed={len(result.get('noise_removed') or [])} "
        f"ttl_removed={len(result.get('ttl_removed') or [])} "
        f"hashes_repaired={len(result.get('hashes_repaired') or [])} "
        f"tampered={len(result.get('tampered') or [])} "
        f"index_rebuilt={result.get('index_rebuilt')}"
    )
    _emit(result, as_json=bool(args.json), summary=summary)
    return _exit_code_for(result)


def _cmd_promote(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts promote")
    parser.add_argument("pack_id", help="SmartScript pack ID to promote.")
    parser.add_argument("--tier", type=int, choices=(1, 2, 3), required=True, help="Target airlock tier.")
    parser.add_argument(
        "--confirm-public-pr",
        action="store_true",
        help="Explicitly confirm Tier 3 promotion to public upstream.",
    )
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    target_tier = int(args.tier)
    confirm_public = bool(args.confirm_public_pr)
    if target_tier == 3 and not confirm_public:
        payload = {
            "ok": False,
            "error": "Tier 3 promotion to public upstream requires explicit --confirm-public-pr.",
            "pack_id": str(args.pack_id),
            "target_tier": 3,
        }
        _emit(
            payload,
            as_json=bool(args.json),
            summary=f"smartscripts promote: refused — {payload['error']}",
        )
        return 1

    try:
        hunter = _load_hunter()
    except RuntimeError:
        return _emit_archived_hunter_guidance("promote", as_json=bool(args.json))
    result = hunter.promote_smartscript(
        str(args.pack_id),
        target_tier=target_tier,
        repo_root=_resolve_repo_root(args.repo_root),
        confirm_public_pr=confirm_public,
    )
    ok = result.get("ok") if isinstance(result, dict) else True
    _emit(
        result,
        as_json=bool(args.json),
        summary=f"smartscripts promote: pack={args.pack_id} tier={target_tier} ok={ok}",
    )
    return _exit_code_for(result)


def _cmd_compose(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts compose")
    parser.add_argument("--name", required=True, help="Name of the composed workflow DAG.")
    parser.add_argument("--steps-json", required=True, help="Inline JSON array or path to a JSON file.")
    parser.add_argument("--no-graduate", action="store_true", help="Disable auto-graduation.")
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    steps, err = _parse_steps_json(str(args.steps_json))
    if err is not None or steps is None:
        payload = {"ok": False, "error": err or "Invalid --steps-json."}
        _emit(payload, as_json=bool(args.json), summary=f"smartscripts compose: error — {payload['error']}")
        return 1

    try:
        hunter = _load_hunter()
    except RuntimeError:
        return _emit_archived_hunter_guidance("compose", as_json=bool(args.json))
    result = hunter.compose_workflow_dag(
        str(args.name),
        steps,
        repo_root=_resolve_repo_root(args.repo_root),
        graduate=not bool(args.no_graduate),
    )
    ok = result.get("ok") if isinstance(result, dict) else True
    _emit(result, as_json=bool(args.json), summary=f"smartscripts compose: name={args.name} ok={ok}")
    return _exit_code_for(result)


def _dispatch_smartscripts(forwarded: list[str]) -> int:
    cli = get_cli_module()
    ss_mod = cli._import_fractalpus_module("smartscripts.__main__")
    return cli._invoke_module_main_with_prog(
        ss_mod,
        ss_mod.main,
        forwarded,
        prog_label="fractalpus smartscripts",
    )


def _dispatch_smartscripts_cli(forwarded: list[str]) -> int:
    args = list(forwarded or [])
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(_HELP_TEXT)
        return 0

    subcmd = args[0]
    rest = args[1:]
    if subcmd == "gc":
        return _cmd_gc(rest)
    if subcmd == "hunt":
        return _cmd_hunt(rest)
    if subcmd == "consent":
        return _cmd_consent(rest)
    if subcmd == "promote":
        return _cmd_promote(rest)
    if subcmd == "compose":
        return _cmd_compose(rest)
    return _dispatch_smartscripts(args)


def cmd_smartscripts(args: argparse.Namespace) -> int:
    return _dispatch_smartscripts_cli(list(getattr(args, "smartscripts_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_smartscripts = subparsers.add_parser(
        "smartscripts",
        add_help=False,
        help="SmartScripts store GC, diagnostics, recording, compilation, and runtime CLI.",
    )
    p_smartscripts.add_argument("smartscripts_args", nargs=argparse.REMAINDER)
    p_smartscripts.set_defaults(func=cmd_smartscripts)
    return p_smartscripts


COMMAND_SPEC = CommandSpec(
    name="smartscripts",
    help="SmartScripts store GC, diagnostics, recording, compilation, and runtime CLI.",
    register_parser=register_parser,
    handler=cmd_smartscripts,
    passthrough=True,
    dispatch=_dispatch_smartscripts_cli,
    group="automation",
)
