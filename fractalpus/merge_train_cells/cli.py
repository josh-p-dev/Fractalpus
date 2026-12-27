"""CLI parser and entrypoint for merge_train."""
from __future__ import annotations

import argparse
import inspect
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from ._common import _facade_attr, _resolve_scripts_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge_train.py",
        description="Optimistic Git worktree merge train, AST drift validator, and risk gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run speculative batch merge train against a base branch.")
    run_p.add_argument("--branches", nargs="+", required=True, help="Branch names/refs to merge speculatively.")
    run_p.add_argument("--base", default="main", help="Base branch/ref to merge against (default: main).")
    run_p.add_argument("--test-cmd", default=None, help="Test command executed inside the ephemeral worktree (omit to auto-select impacted pytest targets via ci_router or repo default_test_cmd; pass \"\" to skip).")
    run_p.add_argument("--dry-run", action="store_true", help="Check mergeability, AST drift, and risk without running tests/risk gate; exit 0.")
    run_p.add_argument("--json", action="store_true", help="Print structured graveyard-ready receipt JSON to stdout.")
    run_p.add_argument("--summary", action="store_true", help="Print compact single-line JSON summary of the merge train receipt (<2KB).")
    run_p.add_argument("--risk-gate", action="store_true", help="Invoke peer sniper gate when high-risk paths are touched.")
    run_p.add_argument("--astra-cmd", default="", help="Custom adversarial risk-gate command (overrides invoke_astra_portable.py).")
    run_p.add_argument("--risk-threshold", type=int, default=1, help="Minimum risk_score required to trigger --risk-gate (default: 1).")
    run_p.add_argument("--worktree-root", type=Path, default=None, help="Directory under which ephemeral worktrees are created.")
    run_p.add_argument("--repo-root", type=Path, default=None, help="Target git repository root (default: cwd).")
    run_p.add_argument("--receipt-out", type=Path, default=None, help="Optional file path to write JSON receipt atomically.")
    run_p.add_argument("--timeout", type=int, default=300, help="Per-command timeout in seconds (default: 300).")
    run_p.add_argument("--crosscheck", action="store_true", default=None, help="Run behavioral crosscheck between merged branches (default: enabled for 2+ branches).")
    run_p.add_argument("--no-crosscheck", dest="crosscheck", action="store_false", help="Disable behavioral crosscheck even for 2+ branches.")
    run_p.add_argument("--crosscheck-policy", choices=("advisory", "gate", "gate_p0"), default=None, help="Policy for behavioral crosscheck verdicts (default: gate_p0 for 2+ branches, advisory otherwise).")
    run_p.add_argument("--crosscheck-cmd", default=None, help="Optional probe command override for behavioral crosscheck.")
    run_p.add_argument("--astra-audit", action="store_true", default=False, help="Run post-test/crosscheck System-2 Astra audit pass.")
    run_p.add_argument("--astra-policy", choices=("gate", "warn", "off"), default=None, help="Policy for System-2 Astra audit (default: gear-dependent).")
    run_p.add_argument("--semantic-conflict-resolution", action="store_true", default=True, help="Enable Phase-4 AST semantic conflict resolution during speculative merges (enabled by default).")
    run_p.add_argument("--no-semantic-conflict-resolution", dest="semantic_conflict_resolution", action="store_false", help="Disable Phase-4 AST semantic conflict resolution during speculative merges.")
    run_p.add_argument("--ast-merge-driver", choices=("auto", "builtin_ast", "mergiraf", "weave"), default="auto", help="AST merge driver for semantic conflict resolution (default: auto).")
    run_p.add_argument("--jev-drift-policy", choices=("off", "advisory", "gate"), default="advisory", help="Policy for hosted Jev 1.16 semantic drift gate (default: advisory).")
    p_status = sub.add_parser("status", help="Inspect open PR merge-train queue status.")
    p_status.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_status.add_argument("--pr", type=int, action="append", dest="prs", help="Explicit PR number(s) to inspect.")
    p_status.add_argument("--branch-prefix", default=None, help="Filter open PRs by head branch prefix.")
    p_status.add_argument("--ready-only", action="store_true", help="Show only CI-green mergeable PRs.")
    p_status.add_argument("--friction-radar", action="store_true", help="Include friction radar signals for stalled/starved PRs.")
    p_status.add_argument("--ops-dir", default=None, help="Optional .ops directory for merge-starvation blocker detection.")
    p_status.add_argument("--json", action="store_true", help="Print JSON list of queue entries to stdout.")

    p_auto = sub.add_parser("autopilot", help="Run PR autopilot state machine.")
    p_auto.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_auto.add_argument("--pr", type=int, action="append", dest="prs", help="Explicit PR number(s) to evaluate.")
    p_auto.add_argument("--branch-prefix", default=None, help="Filter open PRs by head branch prefix.")
    p_auto.add_argument("--interval", type=float, default=15.0, help="Polling interval in seconds (default: 15.0).")
    p_auto.add_argument("--max-cycles", type=int, default=None, help="Maximum polling cycles before exiting.")
    p_auto.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit.")
    p_auto.add_argument("--execute", action="store_true", help="Execute live merges (default is dry-run).")
    p_auto.add_argument("--require-receipt", action="append", dest="receipts", help="Required receipt name(s) in PR body/metadata.")
    p_auto.add_argument("--friction-radar", action="store_true", help="Evaluate and emit PR friction radar signals each cycle.")
    p_auto.add_argument("--ops-dir", default=None, help="Optional .ops directory for merge-starvation blocker detection.")

    p_fr = sub.add_parser("friction-radar", help="Run friction radar over open PRs and ops state.")
    p_fr.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_fr.add_argument("--repo-root", default=".", help="Target git repository root (default: .).")
    p_fr.add_argument("--ops-dir", default=None, help="Optional .ops directory path.")
    p_fr.add_argument("--prs-json", default=None, help="Optional JSON file containing PR list or {\"prs\": [...]} dict.")
    p_fr.add_argument("--emit-alerts", action="store_true", help="Persist detected friction alerts to ops state.")
    p_fr.add_argument("--dry-run", action="store_true", help="Run without writing alerts and always exit 0.")
    p_fr.add_argument("--fail-on-friction", action="store_true", help="Exit 1 when friction alerts are detected (unless --dry-run).")
    p_fr.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_diag = sub.add_parser("diagnose-pr", help="Diagnose failed CI checks on a PR.")
    p_diag.add_argument("--pr", type=int, required=True, help="PR number to diagnose.")
    p_diag.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_diag.add_argument("--output-dir", default=None, help="Directory to write diagnosis.json and sniper_brief.md.")

    p_stack = sub.add_parser("speculative-stack", help="Build speculative integration ref.")
    p_stack.add_argument("--base-ref", required=True, help="Base git ref (e.g. origin/main).")
    p_stack.add_argument("--branch", action="append", required=True, dest="branches", help="Branch(es) to stack speculatively.")
    p_stack.add_argument("--target-ref", default="refs/heads/speculative/next", help="Target ref to update on success.")
    p_stack.add_argument("--repo-dir", default=".", help="Git repository directory (default: .).")

    p_rel = sub.add_parser("release", help="Run the full release train.")
    p_rel.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel.add_argument("--draft-notes", action="store_true", help="Create draft release notes.")
    p_rel.add_argument("--skip-canary", action="store_true", help="Skip cold-canary verification.")
    p_rel.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_cut = sub.add_parser("release-cut", help="Cut a release branch.")
    p_rel_cut.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_cut.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_cut.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_cut.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_cut.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_cut.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_ver = sub.add_parser("release-verify", help="Build, attest, and verify a release.")
    p_rel_ver.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_ver.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_ver.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_ver.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_ver.add_argument("--draft-notes", action="store_true", help="Create draft release notes.")
    p_rel_ver.add_argument("--skip-canary", action="store_true", help="Skip cold-canary verification.")
    p_rel_ver.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel_ver.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_ver.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_pub = sub.add_parser("release-publish", help="Publish a release tag.")
    p_rel_pub.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_pub.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_pub.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_pub.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_pub.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel_pub.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_pub.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_drain = sub.add_parser("drain", help="One-pass deterministic PR merge queue drain.")
    p_drain.add_argument("--prs", nargs="+", required=True, help="PR numbers (space- or comma-separated).")
    p_drain.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_drain.add_argument("--auto-merge", action="store_true", help="Enable auto-merge for IN_PROGRESS PRs.")
    p_drain.add_argument("--dry-run", action="store_true", help="Evaluate PRs without merging.")
    p_drain.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout.")

    sub.add_parser("stream", help="Run continuous PR merge train stream.")
    sub.add_parser("recover", help="Recover merge train state after crash or stale lock.")
    sub.add_parser("lock-status", help="Inspect merge train lock status.")
    sub.add_parser("release-status", help="Inspect release train status.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from ._common import (
        _emit_summary as _emit_summary_default,
        _load_fractalpus_submodule as _load_fractalpus_submodule_default,
        _load_sibling_module as _load_sibling_module_default,
        _load_train_autopilot as _load_train_autopilot_default,
        _write_receipt_atomic as _write_receipt_atomic_default,
    )

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv:
        sub_cmd = raw_argv[0]
        sub_argv = raw_argv[1:]
        load_submodule = _facade_attr("_load_fractalpus_submodule", _load_fractalpus_submodule_default)
        if sub_cmd == "drain":
            return int(load_submodule("train_autopilot").run_drain_cli(sub_argv))
        if sub_cmd == "stream":
            return int(load_submodule("train_autopilot").run_stream_cli(sub_argv))
        if sub_cmd == "recover":
            return int(load_submodule("train_state").run_recover_cli(sub_argv))
        if sub_cmd == "lock-status":
            return int(load_submodule("train_state").run_lock_status_cli(sub_argv))
        if sub_cmd == "release-status":
            return int(load_submodule("release_train").status_main(sub_argv))

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        from .formatting import (
            _format_compact_summary as _format_compact_summary_default,
            _format_human_summary as _format_human_summary_default,
        )
        from .train_runner import run_merge_train as _run_merge_train_default

        if args.risk_gate and args.dry_run:
            print("[merge_train] note: --dry-run skips executing --risk-gate command.", file=sys.stderr)
        run_train_fn = _facade_attr("run_merge_train", _run_merge_train_default)
        run_kwargs: dict[str, Any] = {
            "branches": args.branches,
            "base": args.base,
            "test_cmd": args.test_cmd,
            "dry_run": args.dry_run,
            "risk_gate": args.risk_gate,
            "astra_cmd": args.astra_cmd,
            "risk_threshold": args.risk_threshold,
            "worktree_root": args.worktree_root,
            "repo_root": args.repo_root,
            "timeout": args.timeout,
            "crosscheck": args.crosscheck,
            "crosscheck_policy": args.crosscheck_policy,
            "crosscheck_cmd": args.crosscheck_cmd,
            "astra_audit": args.astra_audit,
            "astra_policy": args.astra_policy,
            "semantic_conflict_resolution": args.semantic_conflict_resolution,
            "ast_merge_driver": args.ast_merge_driver,
            "jev_drift_policy": args.jev_drift_policy,
        }
        optional_keys = (
            "semantic_conflict_resolution",
            "ast_merge_driver",
            "jev_drift_policy",
        )
        sig = inspect.signature(run_train_fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not has_var_kw:
            for key in optional_keys:
                if key not in params or params[key].kind == inspect.Parameter.POSITIONAL_ONLY:
                    run_kwargs.pop(key, None)
        receipt = run_train_fn(**run_kwargs)
        if args.receipt_out is not None:
            write_receipt_fn = _facade_attr("_write_receipt_atomic", _write_receipt_atomic_default)
            write_receipt_fn(args.receipt_out, receipt)
        if args.json:
            print(json.dumps(receipt, indent=2), flush=True)
        elif args.summary:
            emit_summary_fn = _facade_attr("_emit_summary", _emit_summary_default)
            format_compact_fn = _facade_attr("_format_compact_summary", _format_compact_summary_default)
            emit_summary_fn(format_compact_fn(receipt))
        else:
            format_human_fn = _facade_attr("_format_human_summary", _format_human_summary_default)
            print(format_human_fn(receipt), flush=True)

        if receipt.get("failure_stage") == "immutable_rail":
            return 3
        if args.dry_run:
            return 0
        return 0 if receipt["status"] == "pass" else 1

    if args.command == "status":
        from .formatting import (
            _format_friction_summary_line as _format_friction_summary_line_default,
            _format_queue_status as _format_queue_status_default,
            filter_queue_entries as _filter_queue_entries_default,
        )

        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        ta = load_ta()
        if args.friction_radar:
            engine = ta.AutopilotEngine(
                repo=args.repo,
                pr_numbers=args.prs,
                branch_prefix=args.branch_prefix,
                dry_run=True,
                friction_radar=True,
                ops_dir=args.ops_dir,
            )
        else:
            engine = ta.AutopilotEngine(
                repo=args.repo,
                pr_numbers=args.prs,
                branch_prefix=args.branch_prefix,
                dry_run=True,
            )
        prs = engine.fetch_candidate_prs()
        overlaps = engine.compute_overlap_matrix(prs)
        entries = [
            engine.evaluate_pr(
                pr,
                overlapping_prs=overlaps.get(int(pr["number"])),
            ).to_dict()
            for pr in prs
        ]
        filter_fn = _facade_attr("filter_queue_entries", _filter_queue_entries_default)
        format_queue_fn = _facade_attr("_format_queue_status", _format_queue_status_default)
        filtered = filter_fn(entries, ready_only=args.ready_only)
        if args.friction_radar:
            signals = ta.evaluate_pr_friction_signals(prs, ops_dir=args.ops_dir)
            if args.json:
                print(
                    json.dumps({"entries": filtered, "friction_radar": signals}, indent=2),
                    flush=True,
                )
            else:
                format_friction_line_fn = _facade_attr(
                    "_format_friction_summary_line",
                    _format_friction_summary_line_default,
                )
                print(format_queue_fn(entries, ready_only=args.ready_only), flush=True)
                print(format_friction_line_fn(signals), flush=True)
        elif args.json:
            print(json.dumps(filtered, indent=2), flush=True)
        else:
            print(format_queue_fn(entries, ready_only=args.ready_only), flush=True)
        return 0

    if args.command == "autopilot":
        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        ta = load_ta()
        engine_kwargs: dict[str, Any] = {
            "repo": args.repo,
            "pr_numbers": args.prs,
            "branch_prefix": args.branch_prefix,
            "required_receipts": args.receipts,
            "dry_run": not args.execute,
            "interval": args.interval,
            "max_cycles": args.max_cycles,
        }
        if args.friction_radar:
            engine_kwargs["friction_radar"] = True
            if args.ops_dir is not None:
                engine_kwargs["ops_dir"] = args.ops_dir
        engine = ta.AutopilotEngine(**engine_kwargs)
        events = engine.run(once=args.once)
        print(json.dumps(events, indent=2), flush=True)
        return 0

    if args.command == "friction-radar":
        from .formatting import (
            _count_friction_alerts as _count_friction_alerts_default,
            _format_friction_radar_human as _format_friction_radar_human_default,
        )
        from .train_runner import _load_prs_json as _load_prs_json_default

        load_sibling_fn = _facade_attr("_load_sibling_module", _load_sibling_module_default)
        try:
            ov = load_sibling_fn("org_vitals", base_dir=_resolve_scripts_dir())
        except Exception:
            ov = None
        run_fn = getattr(ov, "run_friction_radar", None) if ov is not None else None
        if callable(run_fn):
            load_prs_fn = _facade_attr("_load_prs_json", _load_prs_json_default)
            prs_data = load_prs_fn(args.prs_json) if args.prs_json is not None else None
            candidate_kwargs: dict[str, Any] = {
                "repo": args.repo,
                "repo_root": args.repo_root,
                "ops_dir": args.ops_dir,
                "emit_alerts": bool(args.emit_alerts and not args.dry_run),
                "dry_run": args.dry_run,
                "fetch_live_prs": (prs_data is None),
            }
            if prs_data is not None:
                candidate_kwargs["prs"] = prs_data
            sig = inspect.signature(run_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            call_kwargs = {
                k: v
                for k, v in candidate_kwargs.items()
                if has_var_kw or (k in params and params[k].kind != inspect.Parameter.POSITIONAL_ONLY)
            }
            result = run_fn(**call_kwargs)
            count_alerts_fn = _facade_attr("_count_friction_alerts", _count_friction_alerts_default)
            total = count_alerts_fn(result)
            if args.json:
                print(json.dumps(result, indent=2), flush=True)
            else:
                format_radar_fn = _facade_attr(
                    "_format_friction_radar_human",
                    _format_friction_radar_human_default,
                )
                print(format_radar_fn(result, total), flush=True)
            if args.fail_on_friction and not args.dry_run and total > 0:
                return 1
            return 0
        fwd_argv: list[str] = []
        if args.repo is not None:
            fwd_argv.extend(["--repo", str(args.repo)])
        if args.repo_root is not None:
            fwd_argv.extend(["--repo-root", str(args.repo_root)])
        if args.ops_dir is not None:
            fwd_argv.extend(["--ops-dir", str(args.ops_dir)])
        if args.prs_json is not None:
            fwd_argv.extend(["--prs-json", str(args.prs_json)])
        if args.emit_alerts:
            fwd_argv.append("--emit-alerts")
        if args.dry_run:
            fwd_argv.append("--dry-run")
        if args.fail_on_friction:
            fwd_argv.append("--fail-on-friction")
        if args.json:
            fwd_argv.append("--json")
        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        return int(load_ta().run_friction_radar_cli(fwd_argv))

    if args.command == "diagnose-pr":
        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        ta = load_ta()
        diag = ta.diagnose_failed_pr(args.pr, repo=args.repo, output_dir=args.output_dir)
        print(json.dumps(diag, indent=2), flush=True)
        return 0

    if args.command == "speculative-stack":
        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        ta = load_ta()
        res = ta.build_speculative_stack(
            args.base_ref,
            args.branches,
            target_ref=args.target_ref,
            repo_dir=args.repo_dir,
        )
        print(json.dumps(res, indent=2), flush=True)
        return 0 if res.get("ok") else 1

    if args.command in ("release", "release-cut", "release-verify", "release-publish"):
        load_ta = _facade_attr("_load_train_autopilot", _load_train_autopilot_default)
        ta = load_ta()
        dry_run = True if args.dry_run else (not args.execute)
        if args.command == "release":
            res = ta.release_run(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
                draft_notes=args.draft_notes,
                skip_canary=args.skip_canary,
                json_output=args.json,
            )
        elif args.command == "release-cut":
            res = ta.release_cut(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dry_run=dry_run,
            )
        elif args.command == "release-verify":
            res = ta.release_verify(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
                draft_notes=args.draft_notes,
                skip_canary=args.skip_canary,
            )
        else:
            res = ta.release_publish(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
            )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2), flush=True)
        else:
            status = "OK" if res.ok else "FAILED"
            summary = f"[{args.command}] {status} version={res.version} tag={res.tag} state={res.state}"
            if res.error:
                summary += f" error={res.error}"
            print(summary, flush=True)
        return 0 if res.ok else 1

    return 2
