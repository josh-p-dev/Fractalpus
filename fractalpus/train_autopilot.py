# ruff: noqa: F401
"""Zero-token PR autopilot, CI failure diagnosis, speculative stacking, drain, and stall monitor."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.autopilot.os_backpressure_wave_governor import (
    _utc_now_iso,
)
from fractalpus.autopilot.phase4_semantic_gate import (
    AST_MERGE_DRIVERS,
    normalize_ast_merge_driver,
    run_phase4_semantic_gate,
    run_semistructured_ast_merge,
)
from fractalpus.autopilot.train_dispatch_cell import (
    _DEPENDS_ON_LINE_RE,
    _FAILING_STATES,
    _PASSING_STATES,
    _PENDING_STATES,
    _PR_REF_RE,
    DEFAULT_MAX_BATCH_SIZE,
    DEFAULT_MAX_BISECT_DEPTH,
    DEFAULT_MAX_REBASE_ATTEMPTS,
    SHARED_CONFIG_BARRIERS,
    SUCCESS_CONCLUSIONS,
    ZERO_SHA,
    AutopilotEngine,
    PREvaluation,
    TrainGraph,
    _check_rollup_entry,
    _classify_rollup,
    _extract_depends_on_edges,
    _extract_merge_sha,
    _has_complete_file_evidence,
    _has_receipt,
    _is_config_barrier,
    _is_valid_head_sha,
    _normalize_path_ntfs,
    _normalize_speculative_ref,
    _parse_pr_files,
    _repo_args,
    _split_repo_owner_name,
    _validate_git_ref,
    bisect_coupled_batch,
    build_speculative_stack,
    drain_prs,
    parse_pr_list,
    update_branch_cas,
)
from fractalpus.autopilot.train_recovery_cell import (
    _NON_FRICTION_COUNT_KEYS,
    _RATE_LIMIT_PATTERNS,
    _SECRET_PATTERNS,
    DEFAULT_GH_TIMEOUT,
    DEFAULT_SUBPROCESS_TIMEOUT,
    DONE_STATES,
    FAILURE_CONCLUSIONS,
    GH_RATE_LIMIT_EXIT_CODE,
    RATE_LIMIT_BACKOFF_SCHEDULE,
    RATE_LIMIT_MAX_BACKOFF_SECONDS,
    RATE_LIMIT_MAX_RETRIES,
    CommandResult,
    CommandRunner,
    HeartbeatStallMonitor,
    RateLimitExceededError,
    _atomic_write_text,
    _compute_backoff_delay,
    _count_friction_alerts,
    _default_drain_runner,
    _default_runner,
    _extract_pr_latest_timestamp,
    _extract_run_id,
    _invoke_drain_runner_with_backoff,
    _invoke_gh_cmd_with_backoff,
    _is_rate_limit_response,
    _load_org_vitals,
    _load_prs_json,
    _parse_failed_log,
    _parse_friction_timestamp,
    _sanitize_diagnostic_text,
    diagnose_failed_pr,
    evaluate_pr_friction_signals,
)


def _run_self_test() -> int:
    merged_cmds: list[list[str]] = []

    def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "list"]:
            prs = [
                {
                    "number": 102,
                    "headRefOid": "102deadbeef",
                    "headRefName": "feat/b",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                    "files": [{"path": "b.py"}],
                    "body": "borax: PASS sha=102deadbeef",
                },
                {
                    "number": 101,
                    "headRefOid": "101deadbeef",
                    "headRefName": "feat/a",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                    "files": [{"path": "a.py"}],
                    "body": "borax: PASS sha=101deadbeef",
                },
            ]
            return CommandResult(0, json.dumps(prs), "")
        if cmd[:3] == ["gh", "pr", "merge"]:
            merged_cmds.append(cmd)
            return CommandResult(0, "merged", "")
        if cmd[:3] == ["gh", "pr", "view"]:
            pr_obj = {
                "number": 201,
                "headRefOid": "201deadbeef",
                "headRefName": "feat/fail",
                "statusCheckRollup": [
                    {
                        "name": "pytest",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://example.invalid/org/repo/actions/runs/998877/job/1",
                    }
                ],
            }
            return CommandResult(0, json.dumps(pr_obj), "")
        if cmd[:3] == ["gh", "run", "view"]:
            return CommandResult(
                0,
                "FAILED tests/test_mod.py::test_x - AssertionError: boom\n",
                "",
            )
        return CommandResult(1, "", f"unexpected cmd: {cmd}")

    engine = AutopilotEngine(
        expected_shas={101: "101deadbeef", 102: "WRONG_SHA"},
        required_receipts=["borax"],
        dry_run=False,
        gh_runner=mock_gh,
    )
    events = engine.run(once=True)
    assert len(events) == 2
    assert events[0]["event"] == "PR_BLOCKED" and events[0]["pr"] == 102
    assert events[1]["event"] == "PR_MERGED" and events[1]["pr"] == 101
    assert len(merged_cmds) == 1

    with tempfile.TemporaryDirectory() as tmp:
        diag = diagnose_failed_pr(201, output_dir=tmp, gh_runner=mock_gh)
        assert diag["failed_nodeids"] == ["tests/test_mod.py::test_x"]
        assert diag["affected_files"] == ["tests/test_mod.py"]
        assert (Path(tmp) / "diagnosis.json").exists()
        assert (Path(tmp) / "sniper_brief.md").exists()

    git_calls: list[list[str]] = []

    def mock_git(cmd: list[str], _cwd: str | None) -> CommandResult:
        git_calls.append(cmd)
        if cmd[:3] == ["git", "merge", "--no-ff"] and cmd[-1] == "feat/conflict":
            return CommandResult(1, "", "CONFLICT")
        return CommandResult(0, "deadbeef\n", "")

    stack_fail = build_speculative_stack("origin/main", ["feat/ok", "feat/conflict"], runner=mock_git)
    assert stack_fail["ok"] is False
    assert stack_fail["failed_branch"] == "feat/conflict"
    assert any(c[:3] == ["git", "merge", "--abort"] for c in git_calls)
    assert any(c[:3] == ["git", "worktree", "remove"] for c in git_calls)

    mon = HeartbeatStallMonitor(stall_seconds=90.0, now_fn=lambda: 1000.0)
    alerts = mon.check_stalls(
        [
            {"name": "child-stalled", "status": "ACTIVE", "last_activity_ts": 850.0},
            {"name": "child-done", "status": "DONE", "last_activity_ts": 100.0},
            {"name": "child-active-sub", "status": "ACTIVE", "last_activity_ts": 100.0, "active_descendants": 1},
        ]
    )
    assert len(alerts) == 1
    assert alerts[0]["type"] == "STALL_HEARTBEAT"
    assert alerts[0]["child"] == "child-stalled"

    # Exercise Phase-4 fail-closed rejection on AutopilotEngine
    p4_engine = AutopilotEngine(
        expected_shas={101: "101deadbeef"},
        required_receipts=["borax"],
        dry_run=False,
        ast_merge_driver="auto",
        phase4_gate_runner=lambda _root, _files: {
            "passed": False,
            "verdict": "REJECT_ROUTE_TO_REPAIR",
            "repair_packet": {"verdict": "REJECT_ROUTE_TO_REPAIR", "violation_count": 1},
        },
        gh_runner=mock_gh,
    )
    p4_events = p4_engine.run(once=True)
    assert any(e["event"] == "PR_PHASE4_SEMANTIC_GATE_FAILED" for e in p4_events)
    assert any(e["event"] == "PR_ROUTED_TO_REPAIR" for e in p4_events)

    print(json.dumps({"self_test": "PASS"}))
    return 0


def _release_result_from_ctrl(ctrl: Any, *, ok: bool, error: str | None = None) -> Any:
    from fractalpus.release_train import ReleaseTrainResult

    return ReleaseTrainResult(
        ok=ok,
        state=ctrl.state.value,
        version=ctrl.config.version,
        tag=ctrl.tag,
        release_branch=ctrl.release_branch,
        commit_sha=ctrl.commit_sha,
        artifacts=ctrl.artifacts,
        sha256sums_path=ctrl.sha256sums_path,
        provenance_path=ctrl.provenance_path,
        rollback_receipt_path=ctrl.rollback_receipt_path,
        canary_receipt=ctrl.canary_receipt,
        timings_ms=ctrl.timings_ms,
        events=ctrl.events,
        error=error,
    )


def release_cut(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dry_run: bool = True,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Cut a release branch for the given version."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dry_run=dry_run,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.cut_branch()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_verify(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    draft_notes: bool = False,
    skip_canary: bool = False,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Build, attest, and run cold-canary verification for a release."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.build_and_attest()
        ctrl.run_cold_canary()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_publish(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Publish the release tag and GitHub release."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.publish_tag()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_run(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    draft_notes: bool = False,
    skip_canary: bool = False,
    json_output: bool = False,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Run the full release train FSM."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
        json_output=json_output,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    return ctrl.run()


def build_drain_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot drain",
        description="One-pass deterministic GitHub PR merge queue drain.",
    )
    parser.add_argument(
        "--prs",
        nargs="+",
        required=True,
        help="PR numbers (space- or comma-separated).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repository (owner/name).",
    )
    parser.add_argument(
        "--auto-merge",
        action="store_true",
        help="Enable GitHub auto-merge (--auto --squash) for IN_PROGRESS PRs.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate PRs without executing gh pr merge.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout (always emitted for machine readability).",
    )
    return parser


def run_drain_cli(argv: list[str] | None = None) -> int:
    """Frozen cross-L3 CLI entrypoint for deterministic merge queue draining."""
    parser = build_drain_parser()
    args = parser.parse_args(argv)
    prs = parse_pr_list(args.prs)
    try:
        receipt = drain_prs(
            prs=prs,
            repo=args.repo,
            auto_merge=args.auto_merge,
            dry_run=args.dry_run,
        )
    except RateLimitExceededError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "exit_code": GH_RATE_LIMIT_EXIT_CODE,
                    "attempts": exc.attempts,
                },
                indent=2,
            ),
            flush=True,
        )
        return GH_RATE_LIMIT_EXIT_CODE
    print(json.dumps(receipt, indent=2), flush=True)
    if args.dry_run:
        return 0
    counts = receipt["counts"]
    return 0 if (counts["FAILED"] == 0 and counts["BLOCKED"] == 0) else 1


def build_stream_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot stream",
        description="Streaming PR autopilot with TrainGraph and CAS auto-rebase.",
    )
    parser.add_argument("--repo", default=None)
    parser.add_argument("--pr", type=int, action="append", dest="prs")
    parser.add_argument("--prs", nargs="+", default=None, dest="prs_raw")
    parser.add_argument("--branch-prefix", default=None)
    parser.add_argument("--require-receipt", action="append", dest="receipts")
    parser.add_argument("--interval", type=float, default=0.0)
    parser.add_argument("--max-cycles", type=int, default=1)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-batch-size", type=int, default=DEFAULT_MAX_BATCH_SIZE)
    parser.add_argument("--max-bisect-depth", type=int, default=DEFAULT_MAX_BISECT_DEPTH)
    parser.add_argument("--max-rebase-attempts", type=int, default=DEFAULT_MAX_REBASE_ATTEMPTS)
    parser.add_argument("--auto-rebase", action="store_true")
    parser.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
        help="Semistructured AST merge driver with fail-closed Phase-4 semantic gate.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Opt-in to live merging (defaults to dry-run).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON result payload to stdout.",
    )
    return parser


def run_stream_cli(argv: list[str] | None = None) -> int:
    """Frozen cross-L3 CLI entrypoint for streaming PR autopilot (dry-run by default)."""
    parser = build_stream_parser()
    args = parser.parse_args(argv)
    pr_nums: list[int] = []
    if args.prs:
        pr_nums.extend(int(p) for p in args.prs)
    if args.prs_raw:
        for p in parse_pr_list(args.prs_raw):
            if p not in pr_nums:
                pr_nums.append(p)

    engine = AutopilotEngine(
        repo=args.repo,
        pr_numbers=pr_nums or None,
        branch_prefix=args.branch_prefix,
        required_receipts=args.receipts,
        dry_run=not args.execute,
        interval=args.interval,
        max_cycles=args.max_cycles,
        max_batch_size=args.max_batch_size,
        max_bisect_depth=args.max_bisect_depth,
        max_rebase_attempts=args.max_rebase_attempts,
        auto_rebase=args.auto_rebase,
        ast_merge_driver=args.ast_merge_driver,
    )
    try:
        events = engine.run(once=args.once or (args.max_cycles == 1))
    except RateLimitExceededError as exc:
        err_payload = {
            "error": str(exc),
            "exit_code": GH_RATE_LIMIT_EXIT_CODE,
            "attempts": exc.attempts,
        }
        print(json.dumps(err_payload, indent=2), flush=True)
        return GH_RATE_LIMIT_EXIT_CODE

    payload = {
        "dry_run": not args.execute,
        "execute": bool(args.execute),
        "events": events,
    }
    if args.json:
        print(json.dumps(payload, indent=2), flush=True)
    else:
        print(json.dumps(events, indent=2), flush=True)
    if not args.execute:
        return 0
    has_failure = any(e.get("event") in {"PR_MERGE_FAILED", "PR_REBASE_FAILED"} for e in events)
    return 1 if has_failure else 0


def build_friction_radar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot friction-radar",
        description="Evaluate open PRs and ops state for friction radar alerts.",
    )
    parser.add_argument("--repo", default=None)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--ops-dir", default=None)
    parser.add_argument("--prs-json", default=None)
    parser.add_argument("--red-pr-threshold", type=float, default=120.0)
    parser.add_argument("--green-pr-threshold", type=float, default=300.0)
    parser.add_argument("--emit-alerts", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fail-on-friction", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def run_friction_radar_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint for PR and org friction radar evaluation."""
    parser = build_friction_radar_parser()
    args = parser.parse_args(argv)
    ops_dir = (
        Path(args.ops_dir)
        if args.ops_dir
        else (Path(args.repo_root).resolve() / ".ops")
    )
    loaded_prs = _load_prs_json(args.prs_json) if args.prs_json else None

    ov = _load_org_vitals(args.repo_root)
    run_fn = getattr(ov, "run_friction_radar", None) if ov is not None else None
    try:
        if callable(run_fn):
            sig = inspect.signature(run_fn)
            candidate_kwargs: dict[str, Any] = {
                "repo": args.repo,
                "repo_root": args.repo_root,
                "ops_dir": ops_dir,
                "emit_alerts": bool(args.emit_alerts and not args.dry_run),
                "dry_run": args.dry_run,
                "fetch_live_prs": (loaded_prs is None),
                "red_pr_threshold_s": args.red_pr_threshold,
                "green_pr_threshold_s": args.green_pr_threshold,
            }
            if loaded_prs is not None:
                candidate_kwargs["prs"] = loaded_prs
            params = sig.parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            call_kwargs = {
                k: v
                for k, v in candidate_kwargs.items()
                if accepts_var_kw or k in params
            }
            result = run_fn(**call_kwargs)
        else:
            prs = (
                loaded_prs
                if loaded_prs is not None
                else AutopilotEngine(
                    repo=args.repo, friction_radar=True
                ).fetch_candidate_prs()
            )
            result = evaluate_pr_friction_signals(
                prs,
                red_pr_threshold_s=args.red_pr_threshold,
                green_pr_threshold_s=args.green_pr_threshold,
                ops_dir=ops_dir,
            )
            if args.emit_alerts and not args.dry_run:
                from fractalpus import train_state

                emitted: list[dict[str, Any]] = []
                for item in (*result["red_pr_stalled"], *result["green_pr_starved"]):
                    dedup_key = (
                        f"{item['friction_class']}:{item['pr_number']}"
                        f":{item.get('head_sha', '')}"
                    )
                    emitted.append(
                        train_state.append_friction_alert(
                            ops_dir,
                            item,
                            dedup_key=dedup_key,
                        )
                    )
                result["emitted_alerts"] = emitted
    except RateLimitExceededError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "exit_code": GH_RATE_LIMIT_EXIT_CODE,
                    "attempts": exc.attempts,
                },
                indent=2,
            ),
            flush=True,
        )
        return GH_RATE_LIMIT_EXIT_CODE

    total = _count_friction_alerts(result)
    if args.json:
        print(json.dumps(result, indent=2), flush=True)
    else:
        if isinstance(result.get("alerts"), list):
            print(f"friction-radar: {total} alert(s)")
            for alert in result["alerts"]:
                if isinstance(alert, dict):
                    fc = alert.get("friction_class") or alert.get("type") or "ALERT"
                    pr_num = alert.get("pr_number")
                    if pr_num is None:
                        pr_num = alert.get("pr")
                    suffix = f" PR #{pr_num}" if pr_num is not None else ""
                    print(f"- {fc}{suffix}")
        else:
            red_items = result.get("red_pr_stalled") or []
            green_items = result.get("green_pr_starved") or []
            red_prs = [
                f"#{i.get('pr_number', i.get('pr'))}"
                for i in red_items
                if isinstance(i, dict)
            ]
            green_prs = [
                f"#{i.get('pr_number', i.get('pr'))}"
                for i in green_items
                if isinstance(i, dict)
            ]
            print(
                f"friction-radar: {total} alert(s) "
                f"(red_pr_stalled={len(red_items)}"
                f"{' [' + ', '.join(red_prs) + ']' if red_prs else ''}, "
                f"green_pr_starved={len(green_items)}"
                f"{' [' + ', '.join(green_prs) + ']' if green_prs else ''})"
            )

    if args.dry_run:
        return 0
    if args.fail_on_friction and total > 0:
        return 1
    return 0


def build_convergence_proof_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot convergence-proof",
        description="Run the 6-stage autonomous release-train convergence proof verifier.",
    )
    parser.add_argument("--spec", default=None, help="Path to convergence proof spec JSON file.")
    parser.add_argument("--spec-json", default=None, help="Inline JSON string for convergence proof spec.")
    parser.add_argument("--output", default=None, help="Optional path to write the sealed JSON proof bundle.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    return parser


def run_convergence_proof_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the autonomous release-train convergence proof verifier."""
    from fractalpus.release_train.autonomous_convergence_proof import (
        EXIT_AIRLOCK_VIOLATION,
        EXIT_FAIL,
        EXIT_PASS,
        verify_autonomous_convergence,
    )

    parser = build_convergence_proof_parser()
    args = parser.parse_args(argv)
    if args.spec_json is not None:
        spec = json.loads(args.spec_json)
    elif args.spec is not None:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    else:
        parser.error("one of --spec or --spec-json is required")
        return EXIT_FAIL

    report = verify_autonomous_convergence(spec)
    bundle = report.to_dict()
    rendered = json.dumps(bundle, indent=2 if args.pretty else None)
    if args.output is not None:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered, flush=True)
    if report.airlock_violated:
        return EXIT_AIRLOCK_VIOLATION
    return EXIT_PASS if report.passed else EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.train_autopilot")
    parser.add_argument("--self-test", action="store_true", help="Run offline self-tests")
    sub = parser.add_subparsers(dest="command")

    p_auto = sub.add_parser("autopilot", help="Run PR autopilot state machine")
    p_auto.add_argument("--repo", default=None)
    p_auto.add_argument("--pr", type=int, action="append", dest="prs")
    p_auto.add_argument("--branch-prefix", default=None)
    p_auto.add_argument("--interval", type=float, default=15.0)
    p_auto.add_argument("--max-cycles", type=int, default=None)
    p_auto.add_argument("--once", action="store_true")
    p_auto.add_argument("--execute", action="store_true")
    p_auto.add_argument("--require-receipt", action="append", dest="receipts")
    p_auto.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )

    p_diag = sub.add_parser("diagnose-pr", help="Diagnose failed CI checks on a PR")
    p_diag.add_argument("--pr", type=int, required=True)
    p_diag.add_argument("--repo", default=None)
    p_diag.add_argument("--output-dir", default=None)

    p_stack = sub.add_parser("speculative-stack", help="Build speculative integration ref")
    p_stack.add_argument("--base-ref", required=True)
    p_stack.add_argument("--branch", action="append", required=True, dest="branches")
    p_stack.add_argument("--target-ref", default="refs/heads/speculative/next")
    p_stack.add_argument("--repo-dir", default=".")
    p_stack.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )

    p_drain = sub.add_parser("drain", help="One-pass deterministic merge queue drain")
    p_drain.add_argument("--prs", nargs="+", required=True)
    p_drain.add_argument("--repo", default=None)
    p_drain.add_argument("--auto-merge", action="store_true")
    p_drain.add_argument("--dry-run", action="store_true")
    p_drain.add_argument("--json", action="store_true")

    p_stream = sub.add_parser("stream", help="Streaming PR autopilot (dry-run default)")
    p_stream.add_argument("--repo", default=None)
    p_stream.add_argument("--pr", type=int, action="append", dest="prs")
    p_stream.add_argument("--prs", nargs="+", default=None, dest="prs_raw")
    p_stream.add_argument("--branch-prefix", default=None)
    p_stream.add_argument("--require-receipt", action="append", dest="receipts")
    p_stream.add_argument("--interval", type=float, default=0.0)
    p_stream.add_argument("--max-cycles", type=int, default=1)
    p_stream.add_argument("--once", action="store_true")
    p_stream.add_argument("--max-batch-size", type=int, default=DEFAULT_MAX_BATCH_SIZE)
    p_stream.add_argument("--max-bisect-depth", type=int, default=DEFAULT_MAX_BISECT_DEPTH)
    p_stream.add_argument("--max-rebase-attempts", type=int, default=DEFAULT_MAX_REBASE_ATTEMPTS)
    p_stream.add_argument("--auto-rebase", action="store_true")
    p_stream.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )
    p_stream.add_argument("--execute", action="store_true")
    p_stream.add_argument("--json", action="store_true")

    p_fr = sub.add_parser(
        "friction-radar",
        help="Evaluate open PRs and ops state for friction radar alerts",
    )
    p_fr.add_argument("--repo", default=None)
    p_fr.add_argument("--repo-root", default=".")
    p_fr.add_argument("--ops-dir", default=None)
    p_fr.add_argument("--prs-json", default=None)
    p_fr.add_argument("--red-pr-threshold", type=float, default=120.0)
    p_fr.add_argument("--green-pr-threshold", type=float, default=300.0)
    p_fr.add_argument("--emit-alerts", action="store_true")
    p_fr.add_argument("--dry-run", action="store_true")
    p_fr.add_argument("--fail-on-friction", action="store_true")
    p_fr.add_argument("--json", action="store_true")

    p_cp = sub.add_parser(
        "convergence-proof",
        help="Run the 6-stage autonomous release-train convergence proof verifier",
    )
    p_cp.add_argument("--spec", default=None)
    p_cp.add_argument("--spec-json", default=None)
    p_cp.add_argument("--output", default=None)
    p_cp.add_argument("--pretty", action="store_true")

    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()

    if args.command == "autopilot":
        engine = AutopilotEngine(
            repo=args.repo,
            pr_numbers=args.prs,
            branch_prefix=args.branch_prefix,
            required_receipts=args.receipts,
            dry_run=not args.execute,
            interval=args.interval,
            max_cycles=args.max_cycles,
            ast_merge_driver=args.ast_merge_driver,
        )
        try:
            events = engine.run(once=args.once)
        except RateLimitExceededError as exc:
            print(json.dumps({"error": str(exc), "exit_code": GH_RATE_LIMIT_EXIT_CODE}, indent=2))
            return GH_RATE_LIMIT_EXIT_CODE
        print(json.dumps(events, indent=2))
        return 0

    if args.command == "diagnose-pr":
        try:
            diag = diagnose_failed_pr(args.pr, repo=args.repo, output_dir=args.output_dir)
        except RateLimitExceededError as exc:
            print(json.dumps({"error": str(exc), "exit_code": GH_RATE_LIMIT_EXIT_CODE}, indent=2))
            return GH_RATE_LIMIT_EXIT_CODE
        print(json.dumps(diag, indent=2))
        return 0

    if args.command == "speculative-stack":
        res = build_speculative_stack(
            args.base_ref,
            args.branches,
            target_ref=args.target_ref,
            repo_dir=args.repo_dir,
            ast_merge_driver=args.ast_merge_driver,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "drain":
        fwd: list[str] = ["--prs", *args.prs]
        if args.repo is not None:
            fwd.extend(["--repo", args.repo])
        if args.auto_merge:
            fwd.append("--auto-merge")
        if args.dry_run:
            fwd.append("--dry-run")
        if args.json:
            fwd.append("--json")
        return run_drain_cli(fwd)

    if args.command == "stream":
        fwd_stream: list[str] = []
        if args.repo is not None:
            fwd_stream.extend(["--repo", args.repo])
        for p in args.prs or []:
            fwd_stream.extend(["--pr", str(p)])
        if args.prs_raw:
            fwd_stream.extend(["--prs", *args.prs_raw])
        if args.branch_prefix is not None:
            fwd_stream.extend(["--branch-prefix", args.branch_prefix])
        for r in args.receipts or []:
            fwd_stream.extend(["--require-receipt", r])
        fwd_stream.extend(["--interval", str(args.interval)])
        fwd_stream.extend(["--max-cycles", str(args.max_cycles)])
        if args.once:
            fwd_stream.append("--once")
        fwd_stream.extend(["--max-batch-size", str(args.max_batch_size)])
        fwd_stream.extend(["--max-bisect-depth", str(args.max_bisect_depth)])
        fwd_stream.extend(["--max-rebase-attempts", str(args.max_rebase_attempts)])
        if args.auto_rebase:
            fwd_stream.append("--auto-rebase")
        fwd_stream.extend(["--ast-merge-driver", args.ast_merge_driver])
        if args.execute:
            fwd_stream.append("--execute")
        if args.json:
            fwd_stream.append("--json")
        return run_stream_cli(fwd_stream)

    if args.command == "friction-radar":
        fwd_fr: list[str] = []
        if args.repo is not None:
            fwd_fr.extend(["--repo", args.repo])
        if args.repo_root is not None:
            fwd_fr.extend(["--repo-root", args.repo_root])
        if args.ops_dir is not None:
            fwd_fr.extend(["--ops-dir", args.ops_dir])
        if args.prs_json is not None:
            fwd_fr.extend(["--prs-json", args.prs_json])
        fwd_fr.extend(["--red-pr-threshold", str(args.red_pr_threshold)])
        fwd_fr.extend(["--green-pr-threshold", str(args.green_pr_threshold)])
        if args.emit_alerts:
            fwd_fr.append("--emit-alerts")
        if args.dry_run:
            fwd_fr.append("--dry-run")
        if args.fail_on_friction:
            fwd_fr.append("--fail-on-friction")
        if args.json:
            fwd_fr.append("--json")
        return run_friction_radar_cli(fwd_fr)

    if args.command == "convergence-proof":
        fwd_cp: list[str] = []
        if args.spec is not None:
            fwd_cp.extend(["--spec", args.spec])
        if args.spec_json is not None:
            fwd_cp.extend(["--spec-json", args.spec_json])
        if args.output is not None:
            fwd_cp.extend(["--output", args.output])
        if args.pretty:
            fwd_cp.append("--pretty")
        return run_convergence_proof_cli(fwd_cp)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
