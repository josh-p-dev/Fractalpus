"""Self-registering CLI command cell: ``fractalpus recover-intent``.

Subcommands:
    fractalpus recover-intent harvest [--repo-root PATH] [--sources auto|antigravity,claude,codex] [--json]
    fractalpus recover-intent audit   [--repo-root PATH] [--mode auto|dyad|s2] [--json]   (alias: verify)
    fractalpus recover-intent plan    [--repo-root PATH] [--audit-json PATH] [--dry-run] [--json]
    fractalpus recover-intent run     [--repo-root PATH] [--execute] [--mint-issues] [--dry-run] [--json] (alias: execute)
    fractalpus recover-intent status  [--repo-root PATH] [--organs-dir PATH] [--json] (aliases: mcp-parity, parity)
    fractalpus recover-intent trigger [--repo-root PATH] [--mode sync_harvest|background] [--hook-mode] [--no-cache] [--budget-ms MS] [--debounce-seconds S] [--fail-open] [--json] (alias: session-trigger)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.intent_archaeology.airgap import (
    AirgapViolationError,
    assert_public_plan_airgap,
)
from fractalpus.intent_archaeology.audit_pipeline import (
    _atomic_write_json,
    chunk_prompts_lossless,
    load_prompts_corpus,
    run_audit_pipeline,
    write_prompts_corpus,
)
from fractalpus.intent_archaeology.harvesters import (
    detect_unmined_repo_intent,
    harvest_repo_prompts,
)
from fractalpus.intent_archaeology.plan_compiler import compile_intent_action_plan
from fractalpus.recover_intent.mcp_parity import verify_wave4_mcp_parity
from fractalpus.recover_intent.session_trigger import (
    AUTO_TRIGGER_LOCK_REL_PATH,
    DEFAULT_DEBOUNCE_SECONDS,
    evaluate_and_trigger_recover_intent,
    maybe_trigger_recover_intent_on_session_start,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    # Concise human-readable summary
    sub = payload.get("subcommand", "recover-intent")
    ok = payload.get("ok", False)
    print(f"[recover-intent:{sub}] ok={ok}")
    for key in (
        "corpus_path",
        "total_prompts",
        "total_redactions_applied",
        "mode_executed",
        "dyad_manifest_path",
        "report_md_path",
        "topology_mode",
        "lane_count",
        "action_plan_path",
        "manifest_path",
        "mcp_parity_ok",
        "auto_trigger_lock_path",
        "triggered",
        "reason",
        "mode",
        "unmined_sessions_detected",
        "debounced",
        "error",
    ):
        if key in payload and payload[key] is not None:
            print(f"  {key}: {payload[key]}")


def _build_extra_roots(args: argparse.Namespace) -> dict[str, str]:
    roots: dict[str, str] = {}
    if getattr(args, "antigravity_root", None):
        roots["antigravity"] = str(args.antigravity_root)
    if getattr(args, "claude_root", None):
        roots["claude_code"] = str(args.claude_root)
    if getattr(args, "codex_root", None):
        roots["codex_cli"] = str(args.codex_root)
    return roots


def _run_detect(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    extra_roots = _build_extra_roots(args)
    hook_mode = bool(getattr(args, "hook_mode", False))
    no_cache = bool(getattr(args, "no_cache", False))
    raw_budget = getattr(args, "budget_ms", None)
    if raw_budget is None:
        budget_ms = 20.0 if hook_mode else 500.0
    else:
        budget_ms = float(raw_budget)
    trigger = detect_unmined_repo_intent(
        repo_root,
        extra_roots=extra_roots or None,
        time_budget_ms=budget_ms,
        hook_mode=hook_mode,
        use_cache=not no_cache,
        write_cache=not hook_mode and not no_cache and not extra_roots,
    )
    payload: dict[str, Any] = {
        "ok": True,
        "subcommand": "detect",
        **trigger.to_dict(),
    }
    return 0, payload


def _run_harvest(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    sources = str(getattr(args, "sources", "auto") or "auto")
    extra_roots = _build_extra_roots(args)

    result = harvest_repo_prompts(
        repo_root,
        sources=sources,
        extra_roots=extra_roots or None,
        scrub=True,
    )
    corpus_path, lock_receipt = write_prompts_corpus(repo_root, result.prompts)
    payload: dict[str, Any] = {
        "ok": True,
        "subcommand": "harvest",
        "corpus_path": corpus_path.as_posix(),
        "airgap_lock": lock_receipt.to_dict(),
        **result.to_summary_dict(),
    }
    return 0, payload


def _run_audit(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    mode = str(getattr(args, "mode", "auto") or "auto")
    parent_cid = str(getattr(args, "parent_cid", "") or "")
    audit_json = getattr(args, "audit_json", None)

    result = run_audit_pipeline(
        repo_root,
        mode=mode,
        parent_cid=parent_cid,
        audit_json_path=audit_json,
    )
    payload = {"subcommand": "audit", **result}
    if (
        mode.strip().lower() == "auto"
        and audit_json is None
        and not payload.get("s2_executed")
    ):
        payload["ok"] = False
        payload.setdefault("error", "s2_not_executed_under_auto_mode")
    return (0 if payload.get("ok") else 1), payload


def _run_plan(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    audit_json = getattr(args, "audit_json", None)
    parent_cid = str(getattr(args, "parent_cid", "") or "")
    epic_issue = getattr(args, "epic_issue", None)
    dry_run = bool(getattr(args, "dry_run", False))

    result = compile_intent_action_plan(
        repo_root,
        audit_json_path=audit_json,
        parent_cid=parent_cid,
        epic_issue=epic_issue,
        dry_run=dry_run,
    )
    payload = {"subcommand": "plan", **result}
    return (0 if result.get("ok") else 1), payload


def _dispatch_bus_launch(manifest_path: str, *, repo_root: Path, parent_cid: str) -> dict[str, Any]:
    """Launch ONLY dependency-ready Stage-0 conversations (never racing dependent lanes)."""
    manifest_file = Path(manifest_path)
    launch_target = manifest_path
    deferred_slots: list[str] = []
    if manifest_file.is_file():
        loaded = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
        convs = loaded.get("conversations") if isinstance(loaded, dict) else None
        if isinstance(convs, list):
            ready = [c for c in convs if isinstance(c, dict) and not (c.get("depends_on") or ())]
            deferred_slots = [
                str(c.get("slot") or "")
                for c in convs
                if isinstance(c, dict) and bool(c.get("depends_on"))
            ]
            if deferred_slots and ready:
                stage0_path = manifest_file.with_name(manifest_file.stem + ".stage0.json")
                stage0_manifest = {**loaded, "conversations": ready}
                _atomic_write_json(stage0_path, stage0_manifest)
                launch_target = stage0_path.as_posix()

    cmd = [sys.executable, "-B", "-m", "fractalpus.cli", "bus", "launch", "--manifest", launch_target]
    if parent_cid:
        cmd.extend(["--parent-cid", parent_cid])
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return {
        "executed": True,
        "manifest_launched": launch_target,
        "deferred_dependent_slots": deferred_slots,
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _run_orchestrated(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    dry_run = bool(getattr(args, "dry_run", False))
    execute = bool(getattr(args, "execute", False))
    mint_issues = bool(getattr(args, "mint_issues", False))
    parent_cid = str(getattr(args, "parent_cid", "") or "")
    audit_json_arg = getattr(args, "audit_json", None)

    if dry_run:
        # Side-effect-free preview: harvest in memory without writing corpus/audit/plan files!
        sources = str(getattr(args, "sources", "auto") or "auto")
        extra_roots = _build_extra_roots(args)
        harvest_res = harvest_repo_prompts(
            repo_root,
            sources=sources,
            extra_roots=extra_roots or None,
            scrub=True,
        )
        _chunks, cov = chunk_prompts_lossless(harvest_res.prompts)
        harvest_payload: dict[str, Any] = {
            "ok": True,
            "subcommand": "harvest",
            "dry_run": True,
            **harvest_res.to_summary_dict(),
        }
        if audit_json_arg:
            audit_payload = json.loads(Path(audit_json_arg).read_text(encoding="utf-8-sig"))
        else:
            audit_payload = {
                "ok": True,
                "mode_executed": "dyad_manifest_ready",
                "s2_executed": False,
                "coverage": cov.to_dict(),
                "requirements": [],
                "rejected_paths": [],
            }
        raw_prompts_for_gate = list(harvest_res.prompts)
    else:
        rc_h, harvest_payload = _run_harvest(args)
        if rc_h != 0:
            return rc_h, {"ok": False, "subcommand": "run", "stage": "harvest", "harvest": harvest_payload}

        rc_a, audit_payload = _run_audit(args)
        if rc_a != 0:
            return rc_a, {
                "ok": False,
                "subcommand": "run",
                "stage": "audit",
                "harvest": harvest_payload,
                "audit": audit_payload,
            }
        raw_prompts_for_gate = load_prompts_corpus(repo_root)

    plan_result = compile_intent_action_plan(
        repo_root,
        audit_payload=audit_payload,
        raw_prompts=raw_prompts_for_gate,
        parent_cid=parent_cid,
        epic_issue=getattr(args, "epic_issue", None),
        dry_run=dry_run,
    )

    execution_receipt: dict[str, Any] = {"executed": False}
    mint_receipt: dict[str, Any] = {"minted": False}

    # Re-verify public airgap fail-closed before minting issues or launching execution wave!
    if mint_issues or execute:
        assert_public_plan_airgap(plan_result["action_plan"], raw_prompts_for_gate)
        assert_public_plan_airgap(plan_result["board_apply_plan"], raw_prompts_for_gate)

    if mint_issues:
        mint_cmd = [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "board",
            "apply-plan",
            "--file",
            plan_result["board_apply_plan_path"],
            "--json",
        ]
        if dry_run:
            mint_receipt = {"minted": False, "dry_run": True, "command": mint_cmd}
        else:
            proc = subprocess.run(
                mint_cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            mint_receipt = {
                "minted": proc.returncode == 0,
                "command": mint_cmd,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }

    if execute:
        if plan_result["lane_count"] > 0:
            manifest_target = plan_result["manifest_path"]
        elif audit_payload.get("mode_executed") == "dyad_manifest_ready":
            manifest_target = str(audit_payload.get("dyad_manifest_path") or "")
        else:
            # Completed audit with 0 actionable gaps: do NOT silently substitute the dyad!
            manifest_target = ""

        if dry_run:
            execution_receipt = {
                "executed": False,
                "dry_run": True,
                "manifest_path": manifest_target,
                "reason": "dry_run" if manifest_target else "no_actionable_gaps",
            }
        elif not manifest_target:
            execution_receipt = {
                "executed": False,
                "dry_run": False,
                "manifest_path": "",
                "reason": "no_actionable_gaps",
            }
        else:
            execution_receipt = _dispatch_bus_launch(
                manifest_target,
                repo_root=repo_root,
                parent_cid=parent_cid,
            )

    ok = bool(plan_result.get("ok"))
    if mint_issues and not dry_run:
        ok = ok and bool(mint_receipt.get("minted"))
    if execute and not dry_run and execution_receipt.get("executed"):
        ok = ok and execution_receipt.get("returncode") == 0

    payload: dict[str, Any] = {
        "ok": ok,
        "subcommand": "run",
        "dry_run": dry_run,
        "harvest": harvest_payload,
        "audit": audit_payload,
        "plan": {k: v for k, v in plan_result.items() if k not in ("action_plan", "board_apply_plan", "execution_manifest")},
        "topology_mode": plan_result["topology_mode"],
        "lane_count": plan_result["lane_count"],
        "action_plan_path": plan_result["action_plan_path"],
        "board_apply_plan_path": plan_result["board_apply_plan_path"],
        "manifest_path": plan_result["manifest_path"],
        "report_md_path": plan_result["report_md_path"],
        "mint_issues": mint_receipt,
        "execution": execution_receipt,
    }
    return (0 if ok else 1), payload


def _read_auto_trigger_lock(lock_path: Path) -> dict[str, Any] | None:
    if not lock_path.is_file():
        return None
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _run_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    raw_organs_dir = getattr(args, "organs_dir", None)
    organs_dir = Path(str(raw_organs_dir)).resolve() if raw_organs_dir else None

    parity = verify_wave4_mcp_parity(organs_dir=organs_dir)
    parity_ok = bool(parity.get("ok"))

    lock_path = repo_root / AUTO_TRIGGER_LOCK_REL_PATH
    lock_data = _read_auto_trigger_lock(lock_path)

    payload: dict[str, Any] = {
        "ok": parity_ok,
        "subcommand": "status",
        "mcp_parity_ok": parity_ok,
        "mcp_parity": parity,
        "auto_trigger_lock_path": lock_path.as_posix(),
        "auto_trigger_lock_exists": lock_data is not None,
        "auto_trigger_lock": lock_data,
    }
    return (0 if parity_ok else 1), payload


def _run_trigger(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    repo_root = Path(str(getattr(args, "repo_root", ".") or ".")).resolve()
    extra_roots = _build_extra_roots(args)
    mode = str(getattr(args, "mode", "sync_harvest") or "sync_harvest")
    hook_mode = bool(getattr(args, "hook_mode", False))
    no_cache = bool(getattr(args, "no_cache", False))
    raw_budget = getattr(args, "budget_ms", None)
    budget_ms = (20.0 if hook_mode else 500.0) if raw_budget is None else float(raw_budget)
    debounce_seconds = float(getattr(args, "debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))
    fail_open = bool(getattr(args, "fail_open", False))

    if fail_open:
        receipt = maybe_trigger_recover_intent_on_session_start(
            repo_root,
            hook_mode=hook_mode,
            spawn_background=(mode == "background"),
            debounce_seconds=debounce_seconds,
            time_budget_ms=budget_ms,
            use_cache=not no_cache,
            write_cache=False,
            extra_roots=extra_roots or None,
        )
    else:
        receipt = evaluate_and_trigger_recover_intent(
            repo_root,
            mode=mode,
            hook_mode=hook_mode,
            use_cache=not no_cache,
            write_cache=False,
            time_budget_ms=budget_ms,
            debounce_seconds=debounce_seconds,
            extra_roots=extra_roots or None,
        )

    receipt_dict = receipt.to_dict()
    payload: dict[str, Any] = {
        "subcommand": "trigger",
        **receipt_dict,
    }
    return (0 if receipt.ok else 1), payload


def cmd_recover_intent(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "recover_intent_cmd", "") or "").strip().lower()
    try:
        if subcmd == "detect":
            rc, payload = _run_detect(args)
        elif subcmd == "harvest":
            rc, payload = _run_harvest(args)
        elif subcmd in ("audit", "verify"):
            rc, payload = _run_audit(args)
        elif subcmd == "plan":
            rc, payload = _run_plan(args)
        elif subcmd in ("run", "execute"):
            rc, payload = _run_orchestrated(args)
        elif subcmd in ("status", "mcp-parity", "parity"):
            rc, payload = _run_status(args)
        elif subcmd in ("trigger", "session-trigger"):
            rc, payload = _run_trigger(args)
        else:
            payload = {
                "ok": False,
                "subcommand": subcmd or None,
                "error": "MISSING_SUBCOMMAND",
                "supported": ["detect", "harvest", "audit", "plan", "run", "status", "trigger"],
            }
            _emit(payload, as_json=as_json)
            return 2
    except AirgapViolationError as exc:
        payload = {
            "ok": False,
            "subcommand": subcmd,
            "error": "AIRGAP_VIOLATION",
            "message": str(exc),
            "violations": [v.to_dict() for v in exc.violations],
        }
        _emit(payload, as_json=as_json)
        return 2
    except (FileNotFoundError, ValueError) as exc:
        payload = {
            "ok": False,
            "subcommand": subcmd,
            "error": type(exc).__name__,
            "message": str(exc),
        }
        _emit(payload, as_json=as_json)
        return 1

    _emit(payload, as_json=as_json)
    return rc


def _add_common_repo_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", default=".", help="Target repository root (default: current directory).")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")


def _add_harvest_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sources",
        default="auto",
        help="Comma-separated harvester sources (default: auto -> all discovered cells).",
    )
    parser.add_argument("--antigravity-root", default=None, help="Override Antigravity brain root directory.")
    parser.add_argument("--claude-root", default=None, help="Override Claude Code projects root directory.")
    parser.add_argument("--codex-root", default=None, help="Override Codex CLI home directory.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_ri = subparsers.add_parser(
        "recover-intent",
        help="Brownfield prompt archaeology, truth audit & AST-disjoint execution wave compiler.",
    )
    ri_sub = p_ri.add_subparsers(dest="recover_intent_cmd")

    p_detect = ri_sub.add_parser(
        "detect",
        help="Fast read-only autonomic detector for unmined brownfield prompt history (CLI default: 500ms; --hook-mode: 20ms cached).",
    )
    _add_common_repo_flags(p_detect)
    _add_harvest_flags(p_detect)
    p_detect.add_argument(
        "--budget-ms",
        type=float,
        default=None,
        help="Maximum probe time budget in ms (default: 500.0 for CLI, 20.0 with --hook-mode).",
    )
    p_detect.add_argument(
        "--hook-mode",
        action="store_true",
        help="SessionStart hook mode: read .ops/intent_archaeology/detect_cache.json first and enforce 20ms default budget.",
    )
    p_detect.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass reading or writing .ops/intent_archaeology/detect_cache.json.",
    )
    p_detect.set_defaults(func=cmd_recover_intent)

    p_harvest = ri_sub.add_parser(
        "harvest",
        help="Harvest repo-scoped human prompts across Antigravity, Claude Code & Codex CLI with fail-closed airgap.",
    )
    _add_common_repo_flags(p_harvest)
    _add_harvest_flags(p_harvest)
    p_harvest.set_defaults(func=cmd_recover_intent)

    p_audit = ri_sub.add_parser(
        "audit",
        aliases=["verify"],
        help="Generate a_1 -> a_2 (E+ A- C+ N- O+) dyad manifest or run uncapped S2 :floor audit + INTENT_GAP_REPORT.md.",
    )
    _add_common_repo_flags(p_audit)
    p_audit.add_argument("--mode", choices=("auto", "dyad", "s2"), default="auto", help="Audit execution mode.")
    p_audit.add_argument("--parent-cid", default="", help="Optional parent conversation ID for bus dyad manifest.")
    p_audit.add_argument("--audit-json", default=None, help="Optional verified audit JSON to validate and render.")
    p_audit.set_defaults(func=cmd_recover_intent)

    p_plan = ri_sub.add_parser(
        "plan",
        help="Compile verified gaps into sanitized, AST-disjoint ACTION_PLAN.json & MANIFEST_EXECUTION_WAVE.json.",
    )
    _add_common_repo_flags(p_plan)
    p_plan.add_argument("--audit-json", default=None, help="Path to verified audit JSON (default: .ops/intent_archaeology/audit_report.json).")
    p_plan.add_argument("--parent-cid", default="", help="Optional parent conversation ID for wave manifest.")
    p_plan.add_argument("--epic-issue", default=None, help="Optional GitHub epic issue number.")
    p_plan.add_argument("--dry-run", action="store_true", help="Validate & preview plan without writing files.")
    p_plan.set_defaults(func=cmd_recover_intent)

    p_run = ri_sub.add_parser(
        "run",
        aliases=["execute"],
        help="Orchestrate harvest -> audit -> plan (and optionally --execute / --mint-issues).",
    )
    _add_common_repo_flags(p_run)
    _add_harvest_flags(p_run)
    p_run.add_argument("--mode", choices=("auto", "dyad", "s2"), default="auto", help="Audit execution mode.")
    p_run.add_argument("--audit-json", default=None, help="Optional pre-verified audit JSON.")
    p_run.add_argument("--parent-cid", default="", help="Optional parent conversation ID.")
    p_run.add_argument("--epic-issue", default=None, help="Optional GitHub epic issue number.")
    p_run.add_argument("--execute", action="store_true", help="Launch compiled manifest via fractalpus bus launch.")
    p_run.add_argument("--mint-issues", action="store_true", help="Mint sanitized public-safe GitHub issues via fractalpus board.")
    p_run.add_argument("--dry-run", action="store_true", help="Preview plan/launch commands without mutating or launching.")
    p_run.set_defaults(func=cmd_recover_intent)

    p_status = ri_sub.add_parser(
        "status",
        aliases=["mcp-parity", "parity"],
        help="Verify Wave-4C Gen-3 MCP organ parity and inspect autonomic trigger lock status.",
    )
    _add_common_repo_flags(p_status)
    p_status.add_argument("--organs-dir", default=None, help="Optional override directory for Gen-3 MCP organs.")
    p_status.set_defaults(func=cmd_recover_intent)

    p_trigger = ri_sub.add_parser(
        "trigger",
        aliases=["session-trigger"],
        help="Evaluate unmined repo intent and trigger read-only sync or background harvest.",
    )
    _add_common_repo_flags(p_trigger)
    _add_harvest_flags(p_trigger)
    p_trigger.add_argument(
        "--mode",
        choices=("sync_harvest", "background"),
        default="sync_harvest",
        help="Trigger execution mode (default: sync_harvest).",
    )
    p_trigger.add_argument(
        "--hook-mode",
        action="store_true",
        help="SessionStart hook mode (uses 20ms default budget).",
    )
    p_trigger.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass reading .ops/intent_archaeology/detect_cache.json.",
    )
    p_trigger.add_argument(
        "--budget-ms",
        type=float,
        default=None,
        help="Maximum probe time budget in ms (default: 500.0 for CLI, 20.0 with --hook-mode).",
    )
    p_trigger.add_argument(
        "--debounce-seconds",
        type=float,
        default=DEFAULT_DEBOUNCE_SECONDS,
        help="Cooldown window in seconds for auto_trigger_lock.json.",
    )
    p_trigger.add_argument(
        "--fail-open",
        action="store_true",
        help="Use fail-open SessionStart adapter (maybe_trigger_recover_intent_on_session_start).",
    )
    p_trigger.set_defaults(func=cmd_recover_intent)

    p_ri.set_defaults(func=cmd_recover_intent)
    return p_ri


def _dispatch_recover_intent(forwarded: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    try:
        args = parser.parse_args(["recover-intent", *forwarded])
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    return cmd_recover_intent(args)


COMMAND_SPEC = CommandSpec(
    name="recover-intent",
    help="Brownfield prompt archaeology, truth audit & AST-disjoint execution wave compiler.",
    register_parser=register_parser,
    handler=cmd_recover_intent,
    passthrough=True,
    dispatch=_dispatch_recover_intent,
    group="hygiene",
)
