"""Contributor economy, ship, worktree gc, onboard, and benchmark CLI cell."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _import_fractalpus_module,
    _load_script_module,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_PROTECTED_MEGA_EPICS: frozenset[int] = frozenset(
    {313, 314, 316, 317, 318, 345, 346, 355, 356, 359, 360, 361, 365, 368, 617, 296}
)


def cmd_contribute(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "contribute_command", "") or "").strip()
    claim_shortcut = getattr(args, "claim_issue", None)
    if not subcmd and claim_shortcut:
        subcmd = "claim"

    if not subcmd:
        print(
            "usage: fractalpus contribute [--claim ISSUE_ID] {claim,status,verify-pr,reputation,gate} ...",
            file=sys.stderr,
        )
        return 2

    as_json = bool(getattr(args, "json", False))
    try:
        _ce = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("contributor_economy")
    except ImportError:
        msg = (
            "contributor_economy module is not available in this build; "
            "use `fractalpus ship` or `gh pr create` for contributions."
        )
        if as_json:
            print(json.dumps({"ok": False, "command": f"contribute {subcmd}", "error": msg}, indent=2))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    def _emit(payload: dict[str, Any], text_line: str) -> None:
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(text_line)

    try:
        if subcmd == "claim":
            issue_id = claim_shortcut or getattr(args, "issue_id", None) or getattr(args, "issue", None)
            if not issue_id:
                raise ValueError("Issue ID is required (positional <issue_id>, --issue, or --claim).")
            globs = [g.strip() for g in str(getattr(args, "globs", None) or "").split(",") if g.strip()]
            res = _ce.claim_issue(
                issue_id=str(issue_id),
                handle=getattr(args, "handle", None),
                allowed_globs=globs or None,
                ttl=getattr(args, "ttl", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute claim", **res},
                f"contribute claim issue={res.get('issue_id', issue_id)} handle={res.get('handle')}",
            )
            return 0

        if subcmd == "status":
            res = _ce.get_status(
                issue_id=getattr(args, "issue", None),
                handle=getattr(args, "handle", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute status", **res},
                f"contribute status claims={len(res.get('claims', []))}",
            )
            return 0

        if subcmd == "verify-pr":
            diff_files = [f.strip() for f in str(getattr(args, "diff_files", None) or "").split(",") if f.strip()]
            res = _ce.verify_pr(
                diff_files=diff_files or None,
                handle=getattr(args, "handle", None),
                diff_file=getattr(args, "diff_file", None),
                ledger_path=getattr(args, "ledger", None),
            )
            ok = bool(res.get("ok", True))
            _emit({"ok": ok, "command": "contribute verify-pr", **res}, f"contribute verify-pr ok={ok}")
            return 0 if ok else 1

        if subcmd == "reputation":
            res = _ce.get_reputation(
                handle=getattr(args, "handle", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute reputation", **res},
                f"contribute reputation handle={res.get('handle')} score={res.get('score')}",
            )
            return 0

        if subcmd == "gate":
            diff_files = [f.strip() for f in str(getattr(args, "diff_files", None) or "").split(",") if f.strip()]
            res = _ce.run_gate(
                diff_files=diff_files or None,
                handle=getattr(args, "handle", None),
                diff_file=getattr(args, "diff_file", None),
                ledger_path=getattr(args, "ledger", None),
                no_borax=bool(getattr(args, "no_borax", False)),
            )
            ok = bool(res.get("ok", True))
            _emit({"ok": ok, "command": "contribute gate", **res}, f"contribute gate ok={ok}")
            return 0 if ok else 1

        raise ValueError(f"Unknown contribute subcommand: {subcmd}")
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "command": f"contribute {subcmd}", "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_ship(args: argparse.Namespace) -> int:
    """Idempotent PR ship: conflict pre-check, check verification, squash merge, protected issue close, ff-only pull, worktree cleanup, and SHA receipt."""
    pr_ref = str(getattr(args, "pr", "")).lstrip("#").strip()
    base = str(getattr(args, "base", "main") or "main").strip()
    repo_slug = getattr(args, "repo", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    allow_offline = bool(getattr(args, "allow_offline_checks", False))
    check_receipt_path = getattr(args, "check_receipt", None)
    close_issues: list[int] = list(getattr(args, "close_issue", None) or [])
    worktree_path = getattr(args, "worktree", None)
    post_sha_issue = getattr(args, "post_sha_issue", None)

    receipt: dict[str, Any] = {
        "ok": False,
        "pr": pr_ref,
        "base": base,
        "dry_run": dry_run,
        "merge_sha": None,
        "closed_issues": [],
        "skipped_protected_issues": [],
        "warnings": [],
        "steps": {},
    }

    def _finish(code: int) -> int:
        receipt["ok"] = code == 0
        if as_json:
            print(json.dumps(receipt, indent=2))
        else:
            status = "OK" if code == 0 else "FAIL"
            print(f"ship #{pr_ref} ({status}) dry_run={dry_run} sha={receipt.get('merge_sha')}")
            for w in receipt["warnings"]:
                print(f"warn: {w}", file=sys.stderr)
        return code

    mt_proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "HEAD", f"origin/{base}"],
        capture_output=True,
        text=True,
        check=False,
        **headless_subprocess_kwargs(),
    )
    if mt_proc.returncode != 0:
        receipt["steps"]["merge_tree"] = {"ok": False, "stderr": mt_proc.stderr.strip(), "stdout": mt_proc.stdout.strip()}
        receipt["error"] = f"git merge-tree conflict pre-check failed against origin/{base}"
        return _finish(1)
    receipt["steps"]["merge_tree"] = {"ok": True}

    gh_repo_args = ["--repo", str(repo_slug)] if repo_slug else []
    pr_view_cmd = [
        "gh", "pr", "view", pr_ref,
        *gh_repo_args,
        "--json", "statusCheckRollup,state,mergeable,headRefName,headRefOid",
    ]
    pr_proc = subprocess.run(
        pr_view_cmd,
        capture_output=True,
        text=True,
        check=False,
        **headless_subprocess_kwargs(),
    )
    checks_ok = False
    if pr_proc.returncode == 0:
        try:
            pr_data = json.loads(pr_proc.stdout or "{}")
            receipt["merge_sha"] = pr_data.get("headRefOid")
            rollup = pr_data.get("statusCheckRollup") or []
            bad = [
                c for c in rollup
                if str(c.get("conclusion") or "").upper() not in ("", "SUCCESS", "NEUTRAL", "SKIPPED")
                or str(c.get("status") or "").upper() not in ("", "COMPLETED")
            ]
            if not bad and str(pr_data.get("mergeable") or "").upper() != "CONFLICTING":
                checks_ok = True
            receipt["steps"]["pr_view"] = {"ok": checks_ok, "state": pr_data.get("state"), "mergeable": pr_data.get("mergeable")}
        except Exception as exc:
            receipt["steps"]["pr_view"] = {"ok": False, "error": str(exc)}
    else:
        receipt["steps"]["pr_view"] = {"ok": False, "stderr": pr_proc.stderr.strip()}

    if not checks_ok:
        if allow_offline and check_receipt_path and Path(check_receipt_path).is_file():
            try:
                _ = json.loads(Path(check_receipt_path).read_text(encoding="utf-8"))
                checks_ok = True
                receipt["warnings"].append(f"offline check receipt accepted from {check_receipt_path}")
            except Exception as exc:
                receipt["error"] = f"invalid offline check receipt {check_receipt_path}: {exc}"
                return _finish(1)
        else:
            receipt["error"] = f"PR #{pr_ref} checks/mergeability verification failed"
            return _finish(1)

    if dry_run:
        receipt["steps"]["merge"] = {"ok": True, "skipped": "dry_run"}
    else:
        merge_cmd = ["gh", "pr", "merge", pr_ref, *gh_repo_args, "--squash", "--delete-branch"]
        m_proc = subprocess.run(
            merge_cmd,
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )
        if m_proc.returncode != 0:
            receipt["steps"]["merge"] = {"ok": False, "stderr": m_proc.stderr.strip()}
            receipt["error"] = f"gh pr merge #{pr_ref} failed"
            return _finish(1)
        receipt["steps"]["merge"] = {"ok": True}

    for issue_num in close_issues:
        is_protected = issue_num in _PROTECTED_MEGA_EPICS
        if not is_protected:
            iv_proc = subprocess.run(
                ["gh", "issue", "view", str(issue_num), *gh_repo_args, "--json", "labels"],
                capture_output=True,
                text=True,
                check=False,
                **headless_subprocess_kwargs(),
            )
            if iv_proc.returncode == 0:
                try:
                    labels = [str(lb.get("name") or "") for lb in (json.loads(iv_proc.stdout or "{}").get("labels") or [])]
                    if "type:mega-epic" in labels:
                        is_protected = True
                except Exception:
                    pass
        if is_protected:
            receipt["skipped_protected_issues"].append(issue_num)
            receipt["warnings"].append(f"refused to close protected Mega-Epic #{issue_num}")
            continue
        if not dry_run:
            c_proc = subprocess.run(
                ["gh", "issue", "close", str(issue_num), *gh_repo_args],
                capture_output=True,
                text=True,
                check=False,
                **headless_subprocess_kwargs(),
            )
            if c_proc.returncode == 0:
                receipt["closed_issues"].append(issue_num)
            else:
                receipt["warnings"].append(f"failed to close issue #{issue_num}: {c_proc.stderr.strip()}")
        else:
            receipt["closed_issues"].append(issue_num)

    if not dry_run:
        br_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )
        if br_proc.returncode == 0 and br_proc.stdout.strip() == base:
            pull_proc = subprocess.run(
                ["git", "pull", "--ff-only", "origin", base],
                capture_output=True,
                text=True,
                check=False,
                **headless_subprocess_kwargs(),
            )
            receipt["steps"]["pull"] = {"ok": pull_proc.returncode == 0, "stderr": pull_proc.stderr.strip()}

    if worktree_path:
        try:
            remove_fn = None
            try:
                from fractalpus.worktree_ops import remove_worktree_safe

                remove_fn = remove_worktree_safe
            except ImportError:
                wt_mod = _cli_attr("_load_script_module", _load_script_module)("worktree_gc")
                remove_fn = getattr(wt_mod, "remove_worktree_safe", None) if wt_mod is not None else None
            if not callable(remove_fn):
                raise ImportError("fractalpus.worktree_ops.remove_worktree_safe unavailable")
            wt_res = remove_fn(worktree_path, base_ref=f"origin/{base}", dry_run=dry_run)
            wt_ok = bool(wt_res.get("ok", True)) if isinstance(wt_res, dict) else bool(wt_res)
            if wt_ok:
                receipt["steps"]["worktree_cleanup"] = {"ok": True, "result": wt_res}
            else:
                wt_err = str(
                    (wt_res.get("error") or wt_res.get("reason_code") or "worktree removal failed")
                    if isinstance(wt_res, dict)
                    else "worktree removal failed"
                )
                receipt["warnings"].append(f"worktree cleanup failed: {wt_err}")
                receipt["steps"]["worktree_cleanup"] = {
                    "ok": False,
                    "error": wt_err,
                    "result": wt_res,
                }
        except Exception as exc:
            receipt["warnings"].append(f"worktree cleanup skipped/failed: {exc}")
            receipt["steps"]["worktree_cleanup"] = {"ok": False, "error": str(exc)}

    if post_sha_issue is not None:
        sha_str = receipt.get("merge_sha") or "unknown"
        body = f"Shipped PR #{pr_ref} -> `{base}` (SHA: `{sha_str}`)."
        if not dry_run:
            p_proc = subprocess.run(
                ["gh", "issue", "comment", str(post_sha_issue), *gh_repo_args, "--body", body],
                capture_output=True,
                text=True,
                check=False,
                **headless_subprocess_kwargs(),
            )
            receipt["steps"]["post_sha_issue"] = {"ok": p_proc.returncode == 0}
        else:
            receipt["steps"]["post_sha_issue"] = {"ok": True, "skipped": "dry_run"}

    return _finish(0)


def cmd_worktree_gc(args: argparse.Namespace) -> int:
    """Garbage-collect git worktrees safely via scripts/worktree_gc.py."""
    as_json = bool(getattr(args, "json", False))
    try:
        wt_mod = _cli_attr("_load_script_module", _load_script_module)("worktree_gc")
        gc_fn = getattr(wt_mod, "gc_worktrees", None) if wt_mod is not None else None
        if not callable(gc_fn):
            raise ImportError("scripts/worktree_gc.py (gc_worktrees) is unavailable")
        res = gc_fn(
            repo_root=getattr(args, "repo", ".") or ".",
            worktree_root=getattr(args, "worktree_root", None),
            merged_only=not bool(getattr(args, "all", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        print(json.dumps(res, indent=2, default=str) if as_json else f"worktree gc completed: {res}")
        return 0
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_onboard(args: argparse.Namespace) -> int:
    """Onboard a repository via scripts/quick_onboard.py."""
    as_json = bool(getattr(args, "json", False))
    try:
        mod = _cli_attr("_load_script_module", _load_script_module)("quick_onboard")
        fn = getattr(mod, "quick_onboard_repo", None) if mod is not None else None
        if not callable(fn):
            raise ImportError("scripts/quick_onboard.py (quick_onboard_repo) is unavailable")
        res = fn(
            getattr(args, "repo", ".") or ".",
            airgap=bool(getattr(args, "airgap", False)),
            target_schema=str(getattr(args, "target_schema", "2.0") or "2.0"),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print(f"onboard completed: {res.get('repo_root', getattr(args, 'repo', '.'))}")
        return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_benchmark(args: argparse.Namespace) -> int:
    """Run closed-loop org benchmark or fault-injection suite."""
    as_json = bool(getattr(args, "json", False))
    try:
        from fractalpus._paths import load_plugin_script

        _bench_mod = load_plugin_script("closed_loop_org_benchmark")
        run_closed_loop_org_benchmark = _bench_mod.run_closed_loop_org_benchmark
        run_fault_injection_suite = _bench_mod.run_fault_injection_suite

        if getattr(args, "fault_injection", False):
            res = run_fault_injection_suite()
        else:
            report = run_closed_loop_org_benchmark(waves=int(getattr(args, "waves", 3) or 3))
            if hasattr(report, "to_dict"):
                res = report.to_dict()
            else:
                import dataclasses
                res = dataclasses.asdict(report) if dataclasses.is_dataclass(report) else {"report": str(report)}
        print(json.dumps(res, indent=2, default=str))
        return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    registered: set[str] = set()

    if "contribute" not in skip:
        p_contribute = subparsers.add_parser(
            "contribute",
            help="Contributor economy: claim issues, check status, verify PRs, reputation, and gates.",
        )
        p_contribute.add_argument("--claim", dest="claim_issue", default=None, help="Shortcut to claim an issue ID.")
        p_contribute.add_argument("--handle", default=None, help="Contributor GitHub handle.")
        p_contribute.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
        p_contribute.add_argument("--ttl", default=None, help="Claim TTL (seconds or duration like 60m, 1h).")
        p_contribute.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contribute.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contribute.set_defaults(func=cmd_contribute, contribute_command=None)
        contribute_sub = p_contribute.add_subparsers(dest="contribute_command", required=False)

        p_contrib_claim = contribute_sub.add_parser("claim", help="Claim an issue for a contributor.")
        p_contrib_claim.add_argument("issue_id", nargs="?", default=None, help="Issue ID to claim.")
        p_contrib_claim.add_argument("--issue", default=None, help="Issue ID to claim.")
        p_contrib_claim.add_argument("--handle", default=None, help="Contributor GitHub handle.")
        p_contrib_claim.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
        p_contrib_claim.add_argument("--ttl", default=None, help="Claim TTL (seconds or duration like 60m, 1h).")
        p_contrib_claim.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contrib_claim.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contrib_claim.set_defaults(func=cmd_contribute)

        p_contrib_status = contribute_sub.add_parser("status", help="Show contributor economy claim status.")
        p_contrib_status.add_argument("--issue", default=None, help="Filter by issue ID.")
        p_contrib_status.add_argument("--handle", default=None, help="Filter by contributor GitHub handle.")
        p_contrib_status.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contrib_status.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contrib_status.set_defaults(func=cmd_contribute)

        p_contrib_verify = contribute_sub.add_parser("verify-pr", help="Verify PR diff files against active claims.")
        p_contrib_verify.add_argument("--diff-files", dest="diff_files", default=None, help="Comma-separated changed file paths.")
        p_contrib_verify.add_argument("--handle", default=None, help="Contributor GitHub handle.")
        p_contrib_verify.add_argument("--diff-file", dest="diff_file", default=None, help="Path to a unified diff file.")
        p_contrib_verify.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contrib_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contrib_verify.set_defaults(func=cmd_contribute)

        p_contrib_rep = contribute_sub.add_parser("reputation", help="Inspect contributor reputation.")
        p_contrib_rep.add_argument("--handle", default=None, help="Contributor GitHub handle.")
        p_contrib_rep.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contrib_rep.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contrib_rep.set_defaults(func=cmd_contribute)

        p_contrib_gate = contribute_sub.add_parser("gate", help="Run contributor economy & Borax gate checks.")
        p_contrib_gate.add_argument("--diff-files", dest="diff_files", default=None, help="Comma-separated changed file paths.")
        p_contrib_gate.add_argument("--contributor", "--handle", dest="handle", default=None, help="Contributor GitHub handle.")
        p_contrib_gate.add_argument("--diff-file", dest="diff_file", default=None, help="Path to a unified diff file.")
        p_contrib_gate.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
        p_contrib_gate.add_argument("--no-borax", dest="no_borax", action="store_true", help="Skip Borax anti-slop gate check.")
        p_contrib_gate.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_contrib_gate.set_defaults(func=cmd_contribute)
        registered.add("contribute")

    if "ship" not in skip:
        p_ship = subparsers.add_parser("ship", help="Idempotently ship a PR: pre-check, verify checks, squash merge, and clean up.")
        p_ship.add_argument("pr", help="PR number to ship.")
        p_ship.add_argument("--base", default="main", help="Base branch (default: main).")
        p_ship.add_argument("--repo", default=None, help="GitHub repository (owner/repo).")
        p_ship.add_argument("--dry-run", dest="dry_run", action="store_true", help="Run pre-checks without mutating.")
        p_ship.add_argument("--json", action="store_true", help="Emit JSON receipt.")
        p_ship.add_argument("--allow-offline-checks", dest="allow_offline_checks", action="store_true", help="Allow offline check receipt.")
        p_ship.add_argument("--check-receipt", dest="check_receipt", default=None, help="Path to offline check receipt JSON.")
        p_ship.add_argument("--close-issue", dest="close_issue", action="append", type=int, default=[], help="Issue number to close (repeatable; Mega-Epics protected).")
        p_ship.add_argument("--worktree", default=None, help="Optional worktree path for Windows-safe cleanup.")
        p_ship.add_argument("--post-sha-issue", dest="post_sha_issue", type=int, default=None, help="Optional issue number to post merge SHA receipt.")
        p_ship.set_defaults(func=cmd_ship)
        registered.add("ship")

    if "worktree" not in skip and "worktrees" not in skip:
        p_worktree = subparsers.add_parser("worktree", aliases=["worktrees"], help="Worktree management commands.")
        worktree_sub = p_worktree.add_subparsers(dest="worktree_command", required=True)
        p_wt_gc = worktree_sub.add_parser("gc", help="Garbage-collect git worktrees safely.")
        p_wt_gc.add_argument("--repo", default=".", help="Repository directory (default: .).")
        p_wt_gc.add_argument("--worktree-root", dest="worktree_root", default=None, help="Worktree root directory.")
        wt_mode = p_wt_gc.add_mutually_exclusive_group()
        wt_mode.add_argument("--merged-only", dest="merged_only", action="store_true", default=True, help="Only remove merged worktrees (default).")
        wt_mode.add_argument("--all", action="store_true", help="Remove all removable worktrees.")
        p_wt_gc.add_argument("--dry-run", dest="dry_run", action="store_true", help="Dry run without deleting.")
        p_wt_gc.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_wt_gc.set_defaults(func=cmd_worktree_gc)
        registered.update({"worktree", "worktrees"})

    if "onboard" not in skip:
        p_onboard = subparsers.add_parser("onboard", help="Onboard a repository to Fractalpus.")
        p_onboard.add_argument("--repo", default=".", help="Target repository directory (default: .).")
        p_onboard.add_argument("--airgap", action="store_true", help="Configure airgap privacy mode.")
        p_onboard.add_argument("--target-schema", dest="target_schema", default="2.0", help="Target schema version (default: 2.0).")
        p_onboard.add_argument("--dry-run", dest="dry_run", action="store_true", help="Dry run without writing files.")
        p_onboard.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_onboard.set_defaults(func=cmd_onboard)
        registered.add("onboard")

    if "benchmark" not in skip:
        p_benchmark = subparsers.add_parser("benchmark", help="Run closed-loop org benchmark or fault-injection suite.")
        p_benchmark.add_argument("--waves", type=int, default=3, help="Number of benchmark waves (default: 3).")
        p_benchmark.add_argument("--fault-injection", dest="fault_injection", action="store_true", help="Run adversarial fault-injection suite.")
        p_benchmark.add_argument("--json", action="store_true", help="Emit JSON output.")
        p_benchmark.set_defaults(func=cmd_benchmark)
        registered.add("benchmark")

    return registered


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_contribute",
    "_PROTECTED_MEGA_EPICS",
    "cmd_ship",
    "cmd_worktree_gc",
    "cmd_onboard",
    "cmd_benchmark",
)
