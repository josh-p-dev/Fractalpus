"""Self-registering CLI cell for ``fractalpus ci`` ($0 local runner & billing shield).

Wires ``setup-local-runner`` and ``billing-check`` under the existing ``ci``
command namespace referenced by ``domain_router`` (zero new top-level vanity verbs).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.doctor_cells.private_ci_shield import (
    scan_private_cloud_ci_billing_risk,
    setup_local_runner,
)


def _resolve_visibility_arg(raw: str) -> str | None:
    norm = (raw or "auto").strip().lower()
    return None if norm == "auto" else norm


def _handle_setup_local_runner(args: argparse.Namespace) -> int:
    repo_root = Path(getattr(args, "repo", ".") or ".").resolve()
    mode = str(getattr(args, "mode", "workflow-dispatch") or "workflow-dispatch")
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    visibility = _resolve_visibility_arg(str(getattr(args, "visibility", "auto")))
    as_json = bool(getattr(args, "json", False))

    result = setup_local_runner(
        repo_root,
        mode=mode,
        dry_run=dry_run,
        force=force,
        visibility=visibility,
    )
    if as_json:
        print(json.dumps(result, indent=2))
    elif result.get("skipped"):
        print(
            f"[ci setup-local-runner] skipped ({result.get('reason')}); "
            "pass --force to modify a public repo."
        )
    else:
        print(
            f"[ci setup-local-runner] mode={result['mode']} "
            f"dry_run={result['dry_run']} "
            f"modified={len(result['modified_workflows'])} "
            f"unchanged={len(result['unchanged_workflows'])}"
        )
        for rel in result["modified_workflows"]:
            print(f"  - workflow: {rel}")
        for rel in result["generated_files"]:
            print(f"  - generated: {rel}")
    return 0 if result.get("ok") else 1


def _handle_billing_check(args: argparse.Namespace) -> int:
    repo_root = Path(getattr(args, "repo", ".") or ".").resolve()
    visibility = _resolve_visibility_arg(str(getattr(args, "visibility", "auto")))
    strict = bool(getattr(args, "strict", False))
    as_json = bool(getattr(args, "json", False))

    result = scan_private_cloud_ci_billing_risk(repo_root, visibility=visibility)
    if as_json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(
            f"[ci billing-check] OK (visibility={result['visibility']}, "
            f"workflows_scanned={result['workflows_scanned']})"
        )
    else:
        print(
            f"[ci billing-check] {result['code']}: "
            f"{len(result['findings'])} billable job(s) found."
        )
        for item in result["findings"]:
            print(f"  - {item['workflow']}::{item['job']} ({item['reason']})")
        if result.get("remediation"):
            print(f"  remediation: {result['remediation']}")

    if strict and not result["ok"]:
        return 1
    return 0


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    from fractalpus.commands.cli_cells import jev_ci_peer_cell

    parser = subparsers.add_parser(
        "ci",
        help="Incremental CI, local CI runner, $0 self-hosted runner setup, and repo dependency graph.",
    )
    parser.set_defaults(
        func=cmd_ci,
        ci_action="",
        _ci_parser=parser,
    )

    actions = parser.add_subparsers(dest="ci_action")

    p_ci_aff = actions.add_parser(
        "affected",
        help="Inspect incremental CI affected test selection APIs.",
    )
    p_ci_aff.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ci_aff.set_defaults(func=jev_ci_peer_cell.cmd_ci_affected)

    p_ci_loc = actions.add_parser(
        "local",
        add_help=False,
        help="Forward commands to fractalpus.ci_local.",
    )
    p_ci_loc.add_argument("ci_args", nargs=argparse.REMAINDER)
    p_ci_loc.set_defaults(func=jev_ci_peer_cell.cmd_ci_local_sub)

    p_ci_gr = actions.add_parser(
        "graph",
        add_help=False,
        help="Forward commands to scripts/repo_graph.py.",
    )
    p_ci_gr.add_argument("ci_args", nargs=argparse.REMAINDER)
    p_ci_gr.set_defaults(func=jev_ci_peer_cell.cmd_ci_graph)

    setup_p = actions.add_parser(
        "setup-local-runner",
        help="Generate $0 self-hosted runner / workflow_dispatch CI config and pre-push hook.",
    )
    setup_p.add_argument(
        "--mode",
        choices=("workflow-dispatch", "self-hosted"),
        default="workflow-dispatch",
        help="Remediation mode (default: workflow-dispatch).",
    )
    setup_p.add_argument("--repo", type=str, default=".", help="Target repository root.")
    setup_p.add_argument(
        "--visibility",
        choices=("auto", "private", "public"),
        default="auto",
        help="Override repository visibility detection.",
    )
    setup_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned changes without writing files.",
    )
    setup_p.add_argument(
        "--force",
        action="store_true",
        help="Allow modifying a public OSS repository.",
    )
    setup_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    setup_p.set_defaults(func=cmd_ci)

    check_p = actions.add_parser(
        "billing-check",
        help="Check workflows for PRIVATE_CLOUD_CI_BILLING_RISK in private repos.",
    )
    check_p.add_argument("--repo", type=str, default=".", help="Target repository root.")
    check_p.add_argument(
        "--visibility",
        choices=("auto", "private", "public"),
        default="auto",
        help="Override repository visibility detection.",
    )
    check_p.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when PRIVATE_CLOUD_CI_BILLING_RISK is detected.",
    )
    check_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    check_p.set_defaults(func=cmd_ci)

    return parser


def cmd_ci(args: argparse.Namespace) -> int:
    action = getattr(args, "ci_action", "") or ""
    if action == "setup-local-runner":
        return _handle_setup_local_runner(args)
    if action == "billing-check":
        return _handle_billing_check(args)

    parser = getattr(args, "_ci_parser", None)
    if parser is not None:
        parser.print_help()
    return 0


COMMAND_SPEC = CommandSpec(
    name="ci",
    help="Local CI, $0 self-hosted runner setup, and private-repo cloud billing shield.",
    register_parser=register_parser,
    handler=cmd_ci,
    group="ship",
)
