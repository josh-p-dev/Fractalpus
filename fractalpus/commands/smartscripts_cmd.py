"""Cellular CLI command: ``fractalpus smartscripts``.

Provides ``gc`` store hygiene/integrity repair via ``fractalpus.smartscripts.store_gc``,
wires live SmartScripts & Depot subcommands (``create``, ``form``, ``suggest``,
``exec-composition``, ``creative``, ``depot``, ``agentic``, ``constitution``,
``ablation``, ``fsm``, ``skill-compile``), forwards runtime subcommands
(``list``, ``inspect``, ``run``, ``rollback``, ``doctor``, ``record-start``,
``record-step``, ``record-finish``, ``compile``, ``shadow-verify``, ``graduate``,
...) to ``fractalpus.smartscripts.__main__``, and emits guidance for archived
Gen-3 subcommands (``hunt``, ``consent``, ``compose``, ``promote``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module
from fractalpus.smartscripts.text_error_formatter import format_smartscript_failure_text

_DEFAULT_STORE_DIR = ".ops/smartscripts"

_HELP_TEXT = """\
usage: fractalpus smartscripts <command> [options]

Store hygiene & integrity commands:
  gc [--store-dir PATH] [--sandbox PATH] [--ttl-days 14] [--dry-run] [--no-repair-hashes] [--no-remove-noise] [--no-rebuild-index] [--json]
      Remove noise/stale SmartScript dirs, repair missing manifest hashes, and rebuild capability_index.json.

Authoring, composition, creative packs, depot & diagnostics:
  create "<description>" [--name SLUG] [--preview-diff] [--save] [--repo-root PATH] [--offline] [--json]
      Compile plain English into a validated smartscript.v2 Hybrid DAG (nl_creator).
  form <pack_id_or_path> [--repo-root PATH] [--skill NAME] [--all-rounds] [--include-empty-confirm] [--json]
      Generate a validated Antigravity ask_question input form for a SmartScript pack.
  suggest "<intent>" [--min-steps 2] [--repo-root PATH] [--json]
      Suggest a $0 S0-composed multi-step SmartScript plan for an intent.
  exec-composition --spec <json-or-path> [--input K=V] [--repo-root PATH] [--dry-run] [--json]
      Execute or dry-run a declarative SmartScript composition plan.
  creative {list,graph,run} [...]
      Discover, inspect port compatibility, and run creative SmartScript packs.
  depot {list,verify,pin,remove,install} [...]
      Inspect, verify, pin, install, or remove locally cached SmartScript Depot packs.
  agentic "<goal>" [--repo-root PATH] [--model MODEL] [--file PATH] [--jev-pre-gate] [--jev-final-check] [--doctrine-gate] [--no-cache] [--max-turns N] [--json]
      Execute a harness-agnostic multi-turn SmartScriptAgenticEngine run.
  constitution {review,evolve} [...]
      Run HMAC-signed constitutional review or substrate evolution checks.
  ablation [--seed 42] [--id-count 40] [--ood-count 20] [--t4-tokens 1000] [--ledger-path PATH] [--json]
      Run the deterministic stack-descent ablation benchmark.
  fsm compile --traces PATH [--workflow-name NAME] [--max-freedom 0.35] [--min-support 1] [--json]
      Compile repeated trajectories into a SHA-256-sealed deterministic FSM.
  skill-compile --wal PATH [--version 1.0.0] [--min-runs 2] [--allow-synthetic] [--json]
      Compile verified WAL trajectories into System-1 SkillManifests.

Runtime commands (forwarded to fractalpus.smartscripts.__main__):
  doctor [--store-dir PATH] [--sandbox PATH] [--fix] [--dry-run] [--json]
      Run health and integrity diagnostics on the SmartScript store (and safely auto-migrate legacy manifests with --fix).
  list [--state STATE] [--store-dir PATH] [--sandbox PATH] [--json]
      List compiled SmartScripts in the store.
  inspect <skill_id> [--version N] [--store-dir PATH] [--sandbox PATH] [--json]
      Inspect a SmartScript manifest and verify integrity.
  run <skill_id> [--input K=V] [--dry-run] [--auto-heal] [--json]
      Execute a compiled SmartScript (supports scalar and JSON list/dict --input values, e.g. --input 'sub_issues=[1,2,3]').
  rollback <skill_id> --to-version <N> [--reason TEXT] [--store-dir PATH] [--sandbox PATH] [--json]
      Roll back a SmartScript to a previous version.
  record --workflow <name> [--wal PATH] [--input K=V] [--argv-base64 <b64> | --argv-json '[...]' | --cmd "<command>"] -- <command>
      Record a single shell command execution into the WAL (use --argv-base64 on PowerShell 5.1 for quote-safe argv).
  record-start --workflow <name> [--wal PATH] [--session-dir PATH] [--input K=V] [--json]
      Start a multi-step recording session.
  record-step --session <id> [--session-dir PATH] [--argv-base64 <b64> | --argv-json '[...]' | --cmd "<command>"] -- <command>
      Append and execute a shell step in an active session (use --argv-base64 on PowerShell 5.1 for quote-safe argv).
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


def _parse_kv_inputs(pairs: list[str] | None) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    for item in pairs or ():
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, raw_val = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        low = raw_val.strip().lower()
        if low == "true":
            val: Any = True
        elif low == "false":
            val = False
        else:
            try:
                val = int(raw_val)
            except ValueError:
                try:
                    val = float(raw_val)
                except ValueError:
                    val = raw_val
        inputs[key.strip()] = val
    return inputs


def _load_json_arg(raw_value: str) -> Any:
    stripped = raw_value.strip()
    if stripped.startswith(("{", "[")):
        return json.loads(stripped)
    candidate = Path(stripped)
    if not candidate.is_file():
        raise FileNotFoundError(f"JSON file not found: {stripped}")
    return json.loads(candidate.read_text(encoding="utf-8"))


def _cmd_create(argv: list[str]) -> int:
    from fractalpus.smartscripts.nl_creator import main as nl_creator_main

    return int(nl_creator_main(argv))


def _cmd_form(argv: list[str]) -> int:
    from fractalpus.smartscripts.input_forms import main as input_forms_main

    return int(input_forms_main(argv))


def _cmd_constitution(argv: list[str]) -> int:
    from fractalpus.smartscripts.constitution_kernel import main as constitution_main

    return int(constitution_main(argv))


def _cmd_suggest(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts suggest")
    parser.add_argument("intent", help="Plain-English intent to match against composable SmartScripts.")
    parser.add_argument("--min-steps", type=int, default=2, help="Minimum number of steps in suggestion.")
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition

    suggestion = suggest_composition(
        str(args.intent),
        min_steps=int(args.min_steps),
        repo_root=_resolve_repo_root(args.repo_root),
    )
    if suggestion is None:
        payload: dict[str, Any] = {"ok": True, "matched": False, "suggestion": None}
        summary = "smartscripts suggest: no multi-step composition matched"
    else:
        payload = {"ok": True, "matched": True, "suggestion": suggestion}
        summary = str(suggestion.get("summary") or "smartscripts suggest: matched")
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0


def _cmd_exec_composition(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts exec-composition")
    parser.add_argument("--spec", required=True, help="Inline JSON object or path to a composition JSON file.")
    parser.add_argument("--input", action="append", default=[], metavar="K=V", help="Initial input key=value pair.")
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--dry-run", action="store_true", help="Preview composition without executing side effects.")
    parser.add_argument("--explain", action="store_true", help="Show a human-readable step preview without executing.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    try:
        spec = _load_json_arg(str(args.spec))
        init_inputs = _parse_kv_inputs(args.input)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=bool(args.json), summary=f"error: {exc}")
        return 1

    if bool(args.explain) and not bool(args.json):
        nodes = spec.get("nodes", []) if isinstance(spec, dict) else []
        node_count = len(nodes) if isinstance(nodes, list) else 0
        plan_id = str(spec.get("plan_id") or spec.get("id") or "inline") if isinstance(spec, dict) else "inline"
        print(
            "\n".join(
                [
                    f"Explain: smartscripts exec-composition (plan={plan_id})",
                    f"  1. Load composition spec with {node_count} node(s)",
                    f"  2. Initial inputs: {json.dumps(init_inputs, sort_keys=True, default=str)}",
                    f"  3. Execution mode: {'dry-run (no side effects)' if args.dry_run else 'live'}",
                    f"  4. Execute DAG under repo root {_resolve_repo_root(args.repo_root)!s}",
                ]
            )
        )
        return 0

    from fractalpus.smartscripts.composer_runtime import execute_composition

    receipt = execute_composition(
        spec,
        initial_inputs=init_inputs,
        dry_run=bool(args.dry_run),
        repo_root=_resolve_repo_root(args.repo_root),
    )
    payload = receipt.to_dict()
    summary = (
        f"smartscripts exec-composition: plan={receipt.plan_id} "
        f"ok={receipt.ok} nodes={len(receipt.node_receipts)} dry_run={receipt.dry_run}"
    )
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0 if receipt.ok else 1


def _cmd_creative(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts creative")
    sub = parser.add_subparsers(dest="creative_action", required=True)

    p_list = sub.add_parser("list", help="List discovered creative SmartScript packs.")
    p_list.add_argument("--packs-root", default=None, help="Optional custom packs directory.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_graph = sub.add_parser("graph", help="Build creative pack port compatibility graph.")
    p_graph.add_argument("--packs-root", default=None, help="Optional custom packs directory.")
    p_graph.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_run = sub.add_parser("run", help="Run a single creative SmartScript pack.")
    p_run.add_argument("pack_id", help="Domain-qualified creative pack ID.")
    p_run.add_argument("--repo-root", default=None, help="Target repository root.")
    p_run.add_argument("--input", action="append", default=[], metavar="K=V", help="Pack keyword argument key=value.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)
    from fractalpus.smartscripts.creative_packs import (
        build_port_compatibility_graph,
        discover_creative_packs,
        run_creative_pack,
    )

    if args.creative_action == "list":
        packs = discover_creative_packs(packs_root=args.packs_root)
        payload = {"ok": True, "count": len(packs), "pack_ids": sorted(packs.keys()), "packs": packs}
        summary = f"smartscripts creative list: count={len(packs)}"
        _emit(payload, as_json=bool(args.json), summary=summary)
        return 0
    if args.creative_action == "graph":
        graph = build_port_compatibility_graph(packs_root=args.packs_root)
        payload = {
            "ok": True,
            "pack_count": len(graph["packs"]),
            "edge_count": len(graph["port_edges"]),
            "port_edges": graph["port_edges"],
            "by_port": graph["by_port"],
        }
        summary = (
            f"smartscripts creative graph: packs={len(graph['packs'])} "
            f"edges={len(graph['port_edges'])}"
        )
        _emit(payload, as_json=bool(args.json), summary=summary)
        return 0

    try:
        kwargs = _parse_kv_inputs(args.input)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=bool(args.json), summary=f"error: {exc}")
        return 1
    result = run_creative_pack(
        str(args.pack_id),
        repo_root=_resolve_repo_root(args.repo_root),
        **kwargs,
    )
    ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
    summary = str(result.get("summary") or f"smartscripts creative run {args.pack_id}: ok={ok}")
    _emit(result, as_json=bool(args.json), summary=summary)
    return 0 if ok else 1


def _cmd_depot(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts depot")
    sub = parser.add_subparsers(dest="depot_action", required=True)

    def _add_root(p: argparse.ArgumentParser) -> None:
        p.add_argument("--depot-root", default=None, help="Local Depot cache root (default: ~/.fractalpus/depot).")
        p.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_list = sub.add_parser("list", help="List locally installed pinned Depot packs.")
    _add_root(p_list)

    p_verify = sub.add_parser("verify", help="Verify cached integrity and pin for an installed Depot pack.")
    p_verify.add_argument("pack_id", help="Installed Depot pack ID.")
    _add_root(p_verify)

    p_pin = sub.add_parser("pin", help="Record or update expected SHA-256 pin for a Depot pack.")
    p_pin.add_argument("pack_id", help="Depot pack ID.")
    p_pin.add_argument("sha256", help="Expected 64-char SHA-256 digest.")
    _add_root(p_pin)

    p_remove = sub.add_parser("remove", help="Remove a cached Depot pack and its pin.")
    p_remove.add_argument("pack_id", help="Depot pack ID.")
    _add_root(p_remove)

    p_install = sub.add_parser("install", help="Resolve, verify, cache, and pin a Depot pack from a registry.")
    p_install.add_argument("ref", help="Depot pack ref (<ns>/<name>@sha256:<hex>).")
    p_install.add_argument("--registry", required=True, help="Path to local Depot registry JSON/directory.")
    _add_root(p_install)

    args = parser.parse_args(argv)
    from fractalpus.depot.depot_store import DepotStore

    root = Path(args.depot_root) if args.depot_root else None
    store = DepotStore(root=root)

    if args.depot_action == "list":
        records = store.list_installed()
        payload = {
            "ok": True,
            "root": str(store.root),
            "count": len(records),
            "packs": [r.to_dict() for r in records],
        }
        _emit(payload, as_json=bool(args.json), summary=f"smartscripts depot list: count={len(records)}")
        return 0
    if args.depot_action == "verify":
        result = store.verify_installed(str(args.pack_id))
        payload = {
            "ok": bool(result.ok),
            "pack_id": str(args.pack_id),
            "verdict": result.verdict,
            "reason": result.reason,
            "sha256": result.sha256,
            "expected_sha256": result.expected_sha256,
            "findings": list(result.findings),
        }
        summary = f"smartscripts depot verify {args.pack_id}: ok={result.ok} verdict={result.verdict}"
        _emit(payload, as_json=bool(args.json), summary=summary)
        return 0 if result.ok else 1
    if args.depot_action == "pin":
        store.pin(str(args.pack_id), str(args.sha256))
        pinned = store.get_pin(str(args.pack_id))
        payload = {"ok": bool(pinned), "pack_id": str(args.pack_id), "sha256": pinned}
        _emit(payload, as_json=bool(args.json), summary=f"smartscripts depot pin {args.pack_id}: sha256={pinned}")
        return 0 if pinned else 1
    if args.depot_action == "remove":
        removed = store.remove(str(args.pack_id))
        payload = {"ok": True, "pack_id": str(args.pack_id), "removed": removed}
        _emit(payload, as_json=bool(args.json), summary=f"smartscripts depot remove {args.pack_id}: removed={removed}")
        return 0

    from fractalpus.depot.depot_registry import DepotRegistry

    reg_path = Path(args.registry)
    registry = (
        DepotRegistry.from_directory(reg_path)
        if reg_path.is_dir()
        else DepotRegistry.from_json_file(reg_path)
    )
    record = store.install(str(args.ref), registry)
    payload = {"ok": True, "record": record.to_dict()}
    _emit(payload, as_json=bool(args.json), summary=f"smartscripts depot install {record.pack_id}: sha256={record.sha256}")
    return 0


def _cmd_agentic(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts agentic")
    parser.add_argument("goal", help="Goal for SmartScriptAgenticEngine.")
    parser.add_argument("--repo-root", default=None, help="Target repository root.")
    parser.add_argument("--model", default=None, help="Optional model override.")
    parser.add_argument("--file", action="append", default=[], help="Initial file path relative to repo root.")
    parser.add_argument("--jev-pre-gate", action="store_true", help="Enable Jev S1 pre-gate.")
    parser.add_argument("--jev-final-check", action="store_true", help="Enable Jev S1 final check.")
    parser.add_argument("--doctrine-gate", action="store_true", help="Enable doctrine wisdom gate.")
    parser.add_argument("--no-cache", action="store_true", help="Disable OpenRouter response cache.")
    parser.add_argument("--max-turns", type=int, default=None, help="Optional turn limit.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.smartscripts.agentic.engine import SmartScriptAgenticEngine

    engine = SmartScriptAgenticEngine(
        repo_root=_resolve_repo_root(args.repo_root),
        model=args.model,
        jev_pre_gate=bool(args.jev_pre_gate),
        jev_final_check=bool(args.jev_final_check),
        doctrine_gate=bool(args.doctrine_gate),
        use_cache=not bool(args.no_cache),
        max_turns=args.max_turns,
    )
    receipt = engine.run(str(args.goal), initial_files=args.file or None)
    payload = receipt.to_dict()
    ok = receipt.status == "ok"
    payload.setdefault("ok", ok)
    summary = f"smartscripts agentic: status={receipt.status} turns={receipt.turns}"
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0 if ok else 1


def _cmd_ablation(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts ablation")
    parser.add_argument("--seed", type=int, default=42, help="PRNG seed.")
    parser.add_argument("--id-count", type=int, default=40, help="In-distribution case count.")
    parser.add_argument("--ood-count", type=int, default=20, help="Out-of-distribution case count.")
    parser.add_argument("--t4-tokens", type=int, default=1000, help="Baseline T4 tokens per call.")
    parser.add_argument("--ledger-path", default=None, help="Optional ledger JSONL output path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.smartscripts.primitive_cells.ablation import (
        run_stack_descent_ablation,
    )

    report = run_stack_descent_ablation(
        ledger_path=args.ledger_path,
        seed=int(args.seed),
        id_count=int(args.id_count),
        ood_count=int(args.ood_count),
        t4_tokens_per_call=int(args.t4_tokens),
    )
    payload = report.to_dict()
    payload["ok"] = bool(report.passed)
    summary = (
        f"smartscripts ablation: passed={report.passed} "
        f"token_reduction={report.c2_id_token_reduction_pct:.1f}% "
        f"ood_delta={report.c2_vs_c3_ood_accuracy_delta:.2f}"
    )
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0 if report.passed else 1


def _cmd_fsm(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts fsm")
    sub = parser.add_subparsers(dest="fsm_action", required=True)
    p_compile = sub.add_parser("compile", help="Compile trajectories JSON/JSONL into a deterministic FSM.")
    p_compile.add_argument("--traces", required=True, help="Path to JSON array or JSONL trajectories file.")
    p_compile.add_argument("--workflow-name", default="compiled_fsm", help="Workflow name.")
    p_compile.add_argument("--max-freedom", type=float, default=0.35, help="Maximum allowed behavior freedom.")
    p_compile.add_argument("--min-support", type=int, default=1, help="Minimum canonical path support.")
    p_compile.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    traces_path = Path(args.traces)
    if not traces_path.is_file():
        _emit({"ok": False, "error": f"Traces file not found: {traces_path}"}, as_json=bool(args.json))
        return 1
    raw_text = traces_path.read_text(encoding="utf-8").strip()
    if raw_text.startswith("["):
        traces = json.loads(raw_text)
    else:
        traces = [json.loads(line) for line in raw_text.splitlines() if line.strip()]

    from fractalpus.smartscripts.primitive_cells.fsm_compiler import (
        try_compile_fsm_smartscript,
    )

    workflow, rejection = try_compile_fsm_smartscript(
        traces,
        max_freedom=float(args.max_freedom),
        min_support=int(args.min_support),
        workflow_name=str(args.workflow_name),
    )
    if workflow is None:
        reason = rejection.reason if rejection is not None else "unknown"
        payload = {
            "ok": False,
            "rejected": True,
            "reason": reason,
            "behavior_freedom": rejection.behavior_freedom if rejection is not None else None,
            "max_freedom": rejection.max_freedom if rejection is not None else float(args.max_freedom),
        }
        _emit(payload, as_json=bool(args.json), summary=f"smartscripts fsm compile: rejected ({reason})")
        return 1
    if hasattr(workflow, "to_dict"):
        wf_dict = workflow.to_dict()
    else:
        wf_dict = {
            "skill_id": workflow.skill_id,
            "workflow_name": workflow.workflow_name,
            "version": workflow.version,
            "behavior_freedom": workflow.behavior_freedom,
            "max_freedom": workflow.max_freedom,
            "initial_state": workflow.initial_state,
            "terminal_states": list(workflow.terminal_states),
            "fsm_sha256": workflow.fsm_sha256,
            "states": {
                sid: state.to_dict() if hasattr(state, "to_dict") else str(state)
                for sid, state in workflow.states.items()
            },
        }
    payload = {"ok": True, "workflow": wf_dict}
    _emit(
        payload,
        as_json=bool(args.json),
        summary=f"smartscripts fsm compile: skill_id={workflow.skill_id} freedom={workflow.behavior_freedom:.3f}",
    )
    return 0


def _cmd_skill_compile(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus smartscripts skill-compile")
    parser.add_argument("--wal", required=True, help="Path to WAL JSONL trajectory file.")
    parser.add_argument("--version", default="1.0.0", help="Compiled skill version string.")
    parser.add_argument("--min-runs", type=int, default=2, help="Minimum verified runs (>= 2).")
    parser.add_argument("--allow-synthetic", action="store_true", help="Allow synthetic_test provenance.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.smartscripts.primitive_cells.skill_compiler import SkillCompiler

    compiler = SkillCompiler(
        min_verified_runs=int(args.min_runs),
        require_live_provenance=not bool(args.allow_synthetic),
    )
    manifests = compiler.compile_from_wal(args.wal, version=str(args.version))
    serialized = [m.to_dict() for m in manifests]
    payload = {"ok": True, "count": len(serialized), "manifests": serialized}
    _emit(payload, as_json=bool(args.json), summary=f"smartscripts skill-compile: count={len(serialized)}")
    return 0


def _bundled_pack_search_roots(*, sandbox: str | Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    if sandbox is not None:
        candidates.append(Path(sandbox).resolve() / "smartscripts" / "packs")
    candidates.append(Path.cwd().resolve() / "smartscripts" / "packs")
    cmd_file = Path(__file__).resolve()
    candidates.append(cmd_file.parents[2] / "smartscripts" / "packs")
    candidates.append(cmd_file.parents[1] / "_plugin_root" / "smartscripts" / "packs")
    candidates.append(Path(sys.prefix) / "share" / "fractalpus" / "smartscripts" / "packs")
    candidates.append(Path(sys.base_prefix) / "share" / "fractalpus" / "smartscripts" / "packs")
    try:
        plugin_root = get_cli_module().find_plugin_root()
    except Exception:  # noqa: BLE001
        plugin_root = None
    if plugin_root:
        candidates.append(Path(plugin_root) / "smartscripts" / "packs")

    roots: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        roots.append(resolved)
    return roots


def _pack_stem(pack_path: Path) -> str:
    name = pack_path.name
    suffix = ".smartscript.json"
    if name.endswith(suffix):
        return name[: -len(suffix)]
    return pack_path.stem


_BUNDLED_CACHE_SCHEMA_VERSION = "1.0"


def _bundled_packs_digest(roots: list[Path]) -> str:
    entries: list[list[Any]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for pack_path in sorted(root.rglob("*.smartscript.json")):
            if not pack_path.is_file():
                continue
            try:
                st = pack_path.stat()
            except OSError:
                continue
            entries.append([str(pack_path), st.st_size, st.st_mtime_ns])
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def discover_bundled_smartscript_packs(
    *,
    sandbox: str | Path | None = None,
    search_roots: list[Path] | None = None,
    cache_path: Path | str | None = None,
) -> dict[str, Path]:
    roots = (
        search_roots
        if search_roots is not None
        else _bundled_pack_search_roots(sandbox=sandbox)
    )
    digest = _bundled_packs_digest(roots)
    if cache_path is not None:
        cpath = Path(cache_path)
        try:
            cached_data = json.loads(cpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            cached_data = None
        if (
            isinstance(cached_data, dict)
            and cached_data.get("schema_version") == _BUNDLED_CACHE_SCHEMA_VERSION
            and cached_data.get("digest") == digest
            and isinstance(cached_data.get("packs"), dict)
        ):
            return {str(k): Path(v) for k, v in cached_data["packs"].items()}

    packs: dict[str, Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for pack_path in sorted(root.rglob("*.smartscript.json")):
            if not pack_path.is_file():
                continue
            try:
                data = json.loads(pack_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            canonical_id = str(data.get("id") or data.get("skill_id") or "").strip()
            stem = _pack_stem(pack_path).strip()
            if canonical_id and canonical_id not in packs:
                packs[canonical_id] = pack_path
            if stem and stem != canonical_id and stem not in packs:
                packs[stem] = pack_path

    if cache_path is not None:
        cpath = Path(cache_path)
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(
                json.dumps(
                    {
                        "schema_version": _BUNDLED_CACHE_SCHEMA_VERSION,
                        "digest": digest,
                        "packs": {k: str(v) for k, v in packs.items()},
                    },
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
    return packs


def find_bundled_smartscript_pack(
    skill_id: str,
    *,
    sandbox: str | Path | None = None,
    search_roots: list[Path] | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    target = str(skill_id or "").strip()
    if not target:
        return None
    packs = discover_bundled_smartscript_packs(
        sandbox=sandbox,
        search_roots=search_roots,
    )
    pack_path = packs.get(target)
    if pack_path is None:
        return None
    try:
        data = json.loads(pack_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return (pack_path, data)


def _cmd_inspect_with_bundled_fallback(argv: list[str]) -> int:
    if "-h" in argv or "--help" in argv:
        return _dispatch_smartscripts(["inspect", *argv])

    parser = argparse.ArgumentParser(prog="fractalpus smartscripts inspect", add_help=False)
    parser.add_argument("skill_id", nargs="?")
    parser.add_argument("--store-dir", default=None)
    parser.add_argument("--sandbox", default=None)
    parser.add_argument("--version", type=int, default=None)
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--json", action="store_true")
    try:
        args, unknown = parser.parse_known_args(argv)
    except SystemExit:
        return _dispatch_smartscripts(["inspect", *argv])

    if unknown or not args.skill_id or args.version is not None:
        return _dispatch_smartscripts(["inspect", *argv])

    skill_id = str(args.skill_id)
    if args.store_dir is not None:
        resolved_store_dir = str(args.store_dir)
    elif args.sandbox is not None:
        resolved_store_dir = str(Path(args.sandbox) / ".ops" / "smartscripts")
    else:
        resolved_store_dir = _DEFAULT_STORE_DIR

    if bool(args.explain) and not bool(args.json):
        print(
            "\n".join(
                [
                    f"Explain: smartscripts inspect {skill_id}",
                    f"  1. Check SmartScript store at {resolved_store_dir}",
                    "  2. If missing, fall back to bundled *.smartscript.json packs (sha384-keyed discovery)",
                    "  3. Emit manifest metadata and integrity verification status",
                ]
            )
        )
        return 0

    from fractalpus.smartscripts.runtime import SmartScriptStore

    store = SmartScriptStore(resolved_store_dir)
    try:
        store.load_manifest(skill_id, version=args.version)
        return _dispatch_smartscripts(["inspect", *argv])
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        return _dispatch_smartscripts(["inspect", *argv])

    found = find_bundled_smartscript_pack(skill_id, sandbox=args.sandbox)
    if found is None:
        return _dispatch_smartscripts(["inspect", *argv])

    pack_path, pack_data = found
    resolved_skill_id = str(pack_data.get("id") or pack_data.get("skill_id") or skill_id)
    resolved_name = str(pack_data.get("name") or skill_id)
    stages = pack_data.get("stages", [])
    payload: dict[str, Any] = {
        "manifest": pack_data,
        "manifest_path": str(pack_path),
        "script_path": str(pack_path),
        "pack_path": str(pack_path),
        "skill_id": resolved_skill_id,
        "name": resolved_name,
        "source": "bundled_pack",
        "stages": stages,
        "integrity_ok": True,
        "integrity_message": "bundled_pack",
    }
    if args.json:
        envelope: dict[str, Any] = {
            "schema": "fractalpus.ss.v1",
            "verb": "inspect",
            "ok": True,
            "data": payload,
            **payload,
        }
        print(json.dumps(envelope, indent=2, sort_keys=True, default=str))
    else:
        stage_count = len(stages) if isinstance(stages, list) else 0
        print(
            f"skill_id={resolved_skill_id} name={resolved_name} "
            f"source=bundled_pack stages={stage_count} pack_path={pack_path}"
        )
    return 0


_GEAR_LABELS: dict[str, str] = {
    "S0": "native Blood / deterministic",
    "S1": "Jev (System-1)",
    "S2": "LLM / model (System-2)",
}


def _classify_step_gear(step: Any) -> str:
    """Classify a SmartScript step/node/receipt dict into gear S0, S1, or S2."""
    if isinstance(step, str):
        low = step.lower()
        if "s2" in low or "llm" in low or "deepseek" in low or "openrouter" in low:
            return "S2"
        if "s1" in low or "jev" in low:
            return "S1"
        return "S0"
    if not isinstance(step, dict):
        return "S0"
    for key in ("gear", "cost_tier", "tier"):
        raw = str(step.get(key) or "").strip().lower()
        if not raw:
            continue
        if raw.startswith("s2") or "llm" in raw or "model" in raw or "deepseek" in raw or "openrouter" in raw:
            return "S2"
        if raw.startswith("s1") or "jev" in raw or "system-1" in raw or "system1" in raw:
            return "S1"
        if raw.startswith("s0") or "blood" in raw or "deterministic" in raw or "local" in raw:
            return "S0"
    for key in ("kind", "type", "runtime", "engine", "provider", "executor"):
        raw = str(step.get(key) or "").strip().lower()
        if not raw:
            continue
        if any(tok in raw for tok in ("llm", "model", "agent", "s2", "prompt", "deepseek", "openrouter", "planner")):
            return "S2"
        if any(tok in raw for tok in ("jev", "system1", "system-1", "s1", "classifier", "noul", "rubric")):
            return "S1"
        if any(tok in raw for tok in ("blood", "shell", "command", "python", "deterministic", "script", "s0", "validator", "scrubber")):
            return "S0"
    if step.get("model") or step.get("prompt"):
        return "S2"
    return "S0"


def _extract_step_list(manifest: dict[str, Any] | None) -> list[Any]:
    if not isinstance(manifest, dict):
        return []
    for key in ("stages", "steps", "nodes", "plan", "workflow"):
        val = manifest.get(key)
        if isinstance(val, list) and val:
            return val
    return []


def _build_explain_plan(
    skill_id: str,
    manifest: dict[str, Any] | None,
    *,
    source: str,
    store_dir: str,
    dry_run: bool,
    auto_heal: bool,
) -> dict[str, Any]:
    """Build an offline, plain-English --explain plan with zero ETA strings."""
    raw_steps = _extract_step_list(manifest)
    gear_counts: dict[str, int] = {"S0": 0, "S1": 0, "S2": 0}
    steps: list[dict[str, Any]] = []
    for idx, raw_step in enumerate(raw_steps, start=1):
        gear = _classify_step_gear(raw_step)
        gear_counts[gear] += 1
        if isinstance(raw_step, dict):
            step_id = str(raw_step.get("id") or raw_step.get("step_id") or f"step-{idx}")
            step_name = str(raw_step.get("name") or raw_step.get("description") or raw_step.get("kind") or step_id)
        else:
            step_id = f"step-{idx}"
            step_name = str(raw_step)
        steps.append(
            {
                "index": idx,
                "id": step_id,
                "name": step_name,
                "gear": gear,
                "gear_label": _GEAR_LABELS[gear],
                "summary": f"{gear} ({_GEAR_LABELS[gear]}): {step_name}",
            }
        )

    if not steps:
        fallback_gear = _classify_step_gear(manifest) if isinstance(manifest, dict) else "S0"
        gear_counts[fallback_gear] += 1

    active_gears = [g for g in ("S0", "S1", "S2") if gear_counts[g] > 0]
    mode_label = "dry-run (no side effects)" if dry_run else "live"
    lines = [
        f"Explain: smartscripts run {skill_id}",
        f"  1. Check SmartScript store at {store_dir} (source={source}, offline preview)",
        f"  2. Execution mode: {mode_label} (auto_heal={auto_heal})",
        f"  3. Gears: S0={gear_counts['S0']} (native Blood) | S1={gear_counts['S1']} (Jev) | S2={gear_counts['S2']} (LLM)",
    ]
    if steps:
        lines.append("  4. Ordered step plan:")
        for st in steps:
            lines.append(f"     {st['index']}. [{st['gear']}] {st['name']} ({st['gear_label']})")
    else:
        lines.append("  4. Execute resolved SmartScript without executing during --explain preview")

    return {
        "ok": True,
        "explain": True,
        "offline": True,
        "skill_id": skill_id,
        "source": source,
        "store_dir": store_dir,
        "dry_run": dry_run,
        "auto_heal": auto_heal,
        "gears": active_gears,
        "gear_summary": gear_counts,
        "gear_labels": dict(_GEAR_LABELS),
        "steps": steps,
        "summary_lines": lines,
    }


def _compute_gear_timing_ms(payload: dict[str, Any], wall_elapsed_ms: float) -> dict[str, float]:
    """Compute real per-gear S0/S1/S2 elapsed ms from trace timings or wall-clock fallback."""
    existing = payload.get("timing_ms")
    if isinstance(existing, dict) and all(k in existing for k in ("s0_ms", "s1_ms", "s2_ms")):
        try:
            s0 = max(0.0, float(existing["s0_ms"]))
            s1 = max(0.0, float(existing["s1_ms"]))
            s2 = max(0.0, float(existing["s2_ms"]))
            total = max(0.0, float(existing.get("total_ms", s0 + s1 + s2)))
            return {
                "s0_ms": round(s0, 3),
                "s1_ms": round(s1, 3),
                "s2_ms": round(s2, 3),
                "total_ms": round(total, 3),
            }
        except (TypeError, ValueError):
            pass

    buckets: dict[str, float] = {"S0": 0.0, "S1": 0.0, "S2": 0.0}
    found_step_timing = False
    for list_key in ("steps", "step_receipts", "node_receipts", "stages", "trace", "execution_trace"):
        entries = payload.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_ms: Any = None
            for ms_key in ("elapsed_ms", "latency_ms", "duration_ms", "ms"):
                if ms_key in entry and entry[ms_key] is not None:
                    raw_ms = entry[ms_key]
                    break
            if raw_ms is None:
                continue
            try:
                val = max(0.0, float(raw_ms))
            except (TypeError, ValueError):
                continue
            gear = _classify_step_gear(entry)
            buckets[gear] += val
            found_step_timing = True

    if not found_step_timing:
        fallback_ms = max(0.0, float(wall_elapsed_ms))
        raw_lat = payload.get("latency_ms")
        if raw_lat is not None:
            try:
                lat_val = float(raw_lat)
                if lat_val > 0.0:
                    fallback_ms = lat_val
            except (TypeError, ValueError):
                pass
        gear = _classify_step_gear(payload)
        buckets[gear] = fallback_ms

    total_ms = buckets["S0"] + buckets["S1"] + buckets["S2"]
    return {
        "s0_ms": round(buckets["S0"], 3),
        "s1_ms": round(buckets["S1"], 3),
        "s2_ms": round(buckets["S2"], 3),
        "total_ms": round(total_ms, 3),
    }


def _format_timing_ms(timing: dict[str, float]) -> str:
    return (
        f"timing_ms: S0={timing.get('s0_ms', 0.0):.1f}ms (native Blood) | "
        f"S1={timing.get('s1_ms', 0.0):.1f}ms (Jev) | "
        f"S2={timing.get('s2_ms', 0.0):.1f}ms (LLM) | "
        f"total={timing.get('total_ms', 0.0):.1f}ms"
    )


def _format_run_error_suffix(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    err_details = payload.get("error_details")
    msg = ""
    if isinstance(err_details, dict) and err_details.get("message"):
        msg = str(err_details["message"]).strip()
    elif payload.get("error"):
        msg = str(payload["error"]).strip()
    if msg:
        parts.append(f"error={msg}")
    fallback_reason = str(payload.get("fallback_reason") or "").strip()
    if fallback_reason:
        parts.append(f"fallback_reason={fallback_reason}")
    return (" " + " ".join(parts)) if parts else ""


def _cmd_run_with_bundled_fallback(argv: list[str]) -> int:
    if "-h" in argv or "--help" in argv:
        return _dispatch_smartscripts(["run", *argv])

    parser = argparse.ArgumentParser(prog="fractalpus smartscripts run", add_help=False)
    parser.add_argument("skill_id", nargs="?")
    parser.add_argument("--store-dir", default=None)
    parser.add_argument("--sandbox", default=None)
    parser.add_argument("--version", type=int, default=None)
    parser.add_argument("--input", action="append", default=[], metavar="K=V")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--auto-heal", action="store_true")
    parser.add_argument("--allow-synthetic", action="store_true")
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--json", action="store_true")
    try:
        args, unknown = parser.parse_known_args(argv)
    except SystemExit:
        return _dispatch_smartscripts(["run", *argv])

    if unknown or not args.skill_id or args.version is not None:
        return _dispatch_smartscripts(["run", *argv])

    skill_id = str(args.skill_id)
    if args.store_dir is not None:
        resolved_store_dir = str(args.store_dir)
    elif args.sandbox is not None:
        resolved_store_dir = str(Path(args.sandbox) / ".ops" / "smartscripts")
    else:
        resolved_store_dir = _DEFAULT_STORE_DIR

    if bool(args.explain):
        manifest_data: dict[str, Any] | None = None
        explain_source = "not_found"
        try:
            from fractalpus.smartscripts.runtime import SmartScriptStore

            store = SmartScriptStore(resolved_store_dir)
            loaded = store.load_manifest(skill_id, version=args.version)
            if isinstance(loaded, dict):
                manifest_data = loaded
            elif hasattr(loaded, "to_dict"):
                manifest_data = loaded.to_dict()
            explain_source = "store"
        except FileNotFoundError:
            manifest_data = None
        except Exception:  # noqa: BLE001
            manifest_data = None

        if manifest_data is None:
            try:
                from fractalpus.smartscripts.ops_pack import OPS_SMARTSCRIPT_IDS

                if skill_id in OPS_SMARTSCRIPT_IDS:
                    explain_source = "ops_pack"
            except Exception:  # noqa: BLE001
                explain_source = "not_found"

        if manifest_data is None and explain_source == "not_found":
            found_explain = find_bundled_smartscript_pack(skill_id, sandbox=args.sandbox)
            if found_explain is not None:
                _, manifest_data = found_explain
                explain_source = "bundled_pack"

        plan = _build_explain_plan(
            skill_id,
            manifest_data,
            source=explain_source,
            store_dir=resolved_store_dir,
            dry_run=bool(args.dry_run),
            auto_heal=bool(args.auto_heal),
        )
        if args.json:
            print(
                json.dumps(
                    {"schema": "fractalpus.ss.v1", "verb": "run", "ok": True, "data": plan, **plan},
                    indent=2,
                    sort_keys=True,
                    default=str,
                )
            )
        else:
            print("\n".join(plan["summary_lines"]))
        return 0

    from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore

    store = SmartScriptStore(resolved_store_dir)
    try:
        store.load_manifest(skill_id, version=args.version)
        return _dispatch_smartscripts(["run", *argv])
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        return _dispatch_smartscripts(["run", *argv])

    try:
        run_inputs = _parse_kv_inputs(args.input)
    except ValueError as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "success": False,
            "skill_id": skill_id,
            "version": 0,
            "error": str(exc),
            "fallback_reason": "invalid_input",
            "error_details": {"error_type": "ValueError", "message": str(exc)},
        }
        if args.json:
            print(json.dumps({"schema": "fractalpus.ss.v1", "verb": "run", "ok": False, "data": payload, **payload}, indent=2, sort_keys=True, default=str))
        else:
            print(f"run skill_id={skill_id} version=0 success=False{_format_run_error_suffix(payload)}")
            print(format_smartscript_failure_text(payload), file=sys.stderr)
        return 1

    if args.sandbox is not None and "repo_root" not in run_inputs:
        run_inputs["repo_root"] = str(Path(args.sandbox).resolve())
    dry_run = bool(args.dry_run) or (run_inputs.get("dry_run") is True)
    if dry_run:
        run_inputs["dry_run"] = True

    from fractalpus.smartscripts.ops_pack import OPS_SMARTSCRIPT_IDS, run_ops_pack_skill

    if skill_id in OPS_SMARTSCRIPT_IDS:
        if dry_run:
            payload = {
                "ok": True,
                "success": True,
                "skill_id": skill_id,
                "version": 0,
                "source": "ops_pack",
                "dry_run": True,
                "healed": False,
                "tokens_used": 0,
                "latency_ms": 0.0,
                "fallback_reason": "",
                "error_details": {},
            }
            payload["timing_ms"] = _compute_gear_timing_ms(payload, 0.0)
        else:
            t0 = time.perf_counter()
            try:
                ops_result = run_ops_pack_skill(skill_id, **run_inputs)
                wall_ms = (time.perf_counter() - t0) * 1000.0
                ok = bool(ops_result.get("ok", True)) if isinstance(ops_result, dict) else True
                payload = {
                    "ok": ok,
                    "success": ok,
                    "skill_id": skill_id,
                    "version": 0,
                    "source": "ops_pack",
                    "dry_run": False,
                    "healed": False,
                    "tokens_used": 0,
                    "latency_ms": round(wall_ms, 3),
                    "result": ops_result,
                    "fallback_reason": str(ops_result.get("fallback_reason") or "") if isinstance(ops_result, dict) else "",
                    "error_details": ops_result.get("error_details", {}) if isinstance(ops_result, dict) and isinstance(ops_result.get("error_details"), dict) else {},
                }
                payload["timing_ms"] = _compute_gear_timing_ms(payload, wall_ms)
            except Exception as exc:  # noqa: BLE001
                wall_ms = (time.perf_counter() - t0) * 1000.0
                payload = {
                    "ok": False,
                    "success": False,
                    "skill_id": skill_id,
                    "version": 0,
                    "source": "ops_pack",
                    "dry_run": False,
                    "healed": False,
                    "tokens_used": 0,
                    "latency_ms": round(wall_ms, 3),
                    "error": str(exc),
                    "fallback_reason": "ops_pack_execution_failed",
                    "error_details": {"error_type": type(exc).__name__, "message": str(exc)},
                }
                payload["timing_ms"] = _compute_gear_timing_ms(payload, wall_ms)
        ok = bool(payload.get("ok"))
        if args.json:
            print(json.dumps({"schema": "fractalpus.ss.v1", "verb": "run", "ok": ok, "data": payload, **payload}, indent=2, sort_keys=True, default=str))
        else:
            print(
                f"run skill_id={skill_id} version=0 source=ops_pack success={ok} "
                f"dry_run={dry_run}{_format_run_error_suffix(payload)}"
            )
            print(_format_timing_ms(payload["timing_ms"]))
            if not ok:
                print(format_smartscript_failure_text(payload), file=sys.stderr)
        return 0 if ok else 1

    found = find_bundled_smartscript_pack(skill_id, sandbox=args.sandbox)
    if found is not None:
        pack_path, pack_data = found
        from fractalpus.smartscripts.pack_loader import execute_bundled_pack

        t0 = time.perf_counter()
        payload = execute_bundled_pack(pack_path, pack_data, inputs=run_inputs, dry_run=dry_run)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        payload["timing_ms"] = _compute_gear_timing_ms(payload, wall_ms)
        ok = bool(payload.get("ok"))
        if args.json:
            print(json.dumps({"schema": "fractalpus.ss.v1", "verb": "run", "ok": ok, "data": payload, **payload}, indent=2, sort_keys=True, default=str))
        else:
            print(
                f"run skill_id={payload.get('skill_id', skill_id)} version=0 source=bundled_pack "
                f"success={ok} dry_run={dry_run} latency_ms={float(payload.get('latency_ms', 0.0)):.1f}"
                f"{_format_run_error_suffix(payload)}"
            )
            print(_format_timing_ms(payload["timing_ms"]))
            if not ok:
                print(format_smartscript_failure_text(payload), file=sys.stderr)
        return 0 if ok else 1

    runtime = SmartScriptRuntime(store_dir=resolved_store_dir)
    t0 = time.perf_counter()
    receipt = runtime.run(
        skill_id,
        run_inputs,
        version=args.version,
        auto_heal=bool(args.auto_heal),
        dry_run=dry_run,
        require_live_provenance=not bool(args.allow_synthetic),
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    payload = receipt.to_dict()
    payload["timing_ms"] = _compute_gear_timing_ms(payload, wall_ms)
    ok = bool(receipt.success)
    if args.json:
        print(json.dumps({"schema": "fractalpus.ss.v1", "verb": "run", "ok": ok, "data": payload, **payload}, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"run skill_id={receipt.skill_id} version={receipt.version} "
            f"success={receipt.success} healed={receipt.healed} "
            f"latency_ms={receipt.latency_ms:.1f} tokens_used={receipt.tokens_used}"
            f"{_format_run_error_suffix(payload)}"
        )
        print(_format_timing_ms(payload["timing_ms"]))
        if not ok:
            print(format_smartscript_failure_text(payload), file=sys.stderr)
    return 0 if ok else 1


def _dispatch_smartscripts_cli(forwarded: list[str]) -> int:
    args = list(forwarded or [])
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(_HELP_TEXT)
        return 0

    subcmd = args[0]
    rest = args[1:]
    if subcmd in {"inspect", "info"}:
        return _cmd_inspect_with_bundled_fallback(rest)
    if subcmd == "run":
        return _cmd_run_with_bundled_fallback(rest)
    if subcmd == "gc":
        return _cmd_gc(rest)
    if subcmd == "create":
        return _cmd_create(rest)
    if subcmd == "form":
        return _cmd_form(rest)
    if subcmd == "suggest":
        return _cmd_suggest(rest)
    if subcmd == "exec-composition":
        return _cmd_exec_composition(rest)
    if subcmd == "creative":
        return _cmd_creative(rest)
    if subcmd == "depot":
        return _cmd_depot(rest)
    if subcmd == "agentic":
        return _cmd_agentic(rest)
    if subcmd == "constitution":
        return _cmd_constitution(rest)
    if subcmd == "ablation":
        return _cmd_ablation(rest)
    if subcmd == "fsm":
        return _cmd_fsm(rest)
    if subcmd == "skill-compile":
        return _cmd_skill_compile(rest)
    if subcmd == "hunt":
        return _cmd_hunt(rest)
    if subcmd == "consent":
        return _cmd_consent(rest)
    if subcmd == "promote":
        return _cmd_promote(rest)
    if subcmd == "compose":
        return _cmd_compose(rest)
    if subcmd == "organs":
        from fractalpus.smartscripts.cross_app_composer import (
            CrossAppSmartScriptComposer,
        )
        from fractalpus.smartscripts.ghost_hands_motor_nodes import HardwareMotorNode
        from fractalpus.smartscripts.hybrid_workflows import HybridWorkflowReceipt
        from fractalpus.smartscripts.s2_providers.antigravity_headless import (
            AntigravityHeadlessProvider,
        )
        from fractalpus.smartscripts.s2_providers.codex_astra import CodexAstraProvider
        from fractalpus.smartscripts.s2_providers.openrouter_floor import (
            OpenRouterFloorProvider,
        )

        print(
            json.dumps(
                {
                    "cross_app_composer": CrossAppSmartScriptComposer.__name__,
                    "ghost_hands_motor_nodes": HardwareMotorNode.__name__,
                    "hybrid_workflows": HybridWorkflowReceipt.__name__,
                    "s2_antigravity_headless": AntigravityHeadlessProvider.__name__,
                    "s2_codex_astra": CodexAstraProvider.__name__,
                    "s2_openrouter_floor": OpenRouterFloorProvider.__name__,
                },
                indent=2,
            )
        )
        return 0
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
