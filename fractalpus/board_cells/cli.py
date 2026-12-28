"""CLI parser and entrypoint for Fractalpus GitHub board management."""
from __future__ import annotations

import argparse
import sys

from . import _common
from ._common import _facade_attr
from .audit_and_pr import VALID_CLOSING_KEYWORDS, cmd_audit, cmd_pr_closes
from .drift_helpers import cmd_board
from .lifecycle import (
    cmd_bootstrap,
    cmd_close,
    cmd_comment,
    cmd_create,
    cmd_transition,
)
from .project_roadmap import cmd_milestone, cmd_project_sync, cmd_roadmap_export
from .relations_and_leases import VALID_RELATION_KINDS, cmd_relate
from .subissues import cmd_link
from .wave_plan import cmd_apply_plan

__all__ = ["_build_parser", "cmd_plan_epic", "main"]


def cmd_plan_epic(args: argparse.Namespace) -> int:
    """Delegate ``plan-epic`` to the ``scripts.gh_board`` facade (import-order independent)."""
    handler = _facade_attr("cmd_plan_epic", None)
    if handler is not None and handler is not cmd_plan_epic:
        return handler(args)
    import importlib

    try:
        mod = importlib.import_module("scripts.gh_board")
    except ModuleNotFoundError:
        import importlib.util
        import pathlib

        script_path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "gh_board.py"
        spec = importlib.util.spec_from_file_location("scripts.gh_board", str(script_path))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load scripts/gh_board.py from {script_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("scripts.gh_board", mod)
        spec.loader.exec_module(mod)
    return mod.cmd_plan_epic(args)


def _build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    if prog is not None:
        resolved_prog: str | None = prog
    else:
        raw_argv0 = (sys.argv[0] or "") if sys.argv else ""
        base_name = raw_argv0.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
        base_lower = base_name.lower()
        if (
            base_lower in ("fractalpus", "fractalpus.exe", "fractalpus_cli.py")
            or base_lower.startswith("fractalpus board")
        ):
            resolved_prog = "fractalpus board"
        else:
            resolved_prog = None
    ap = argparse.ArgumentParser(
        prog=resolved_prog,
        description="Fractalpus Jira-Grade GitHub Epic & Ticket CLI",
    )
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_boot = sub.add_parser(
        "bootstrap",
        aliases=["bootstrap-labels"],
        help="Idempotently stamp Jira-style labels on GitHub repo",
    )
    p_boot.add_argument("-R", "--repo", default="")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_create = sub.add_parser(
        "create",
        aliases=["create-issue"],
        help="Create Epic or Ticket and optionally link as native sub-issue",
    )
    p_create.add_argument("-R", "--repo", default="")
    p_create.add_argument("--title", default="")
    p_create.add_argument("--title-file", default="")
    p_create.add_argument("--body", default="")
    p_create.add_argument("--body-file", default="")
    p_create.add_argument("--milestone", default="")
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument("--epic", type=int, default=0, help="Parent Epic issue number to link via addSubIssue")
    p_create.add_argument("--dry-run", action="store_true", default=False, help="Preview planned create as single-line JSON without mutating GitHub")
    p_create.add_argument("--no-dedup", action="store_true", default=False, help="Skip Gear-0/Gear-1 semantic deduplication")
    p_create.add_argument("--force", action="store_true", default=False, help="Bypass duplicate-issue block")
    p_create.add_argument("--allow-duplicate", action="store_true", default=False, help="Alias for --force to bypass duplicate-issue block")
    p_create.set_defaults(func=cmd_create)

    p_link = sub.add_parser("link", help="Link existing issue as native sub-issue of an Epic")
    p_link.add_argument("-R", "--repo", default="")
    p_link.add_argument("--epic", type=int, required=True)
    p_link.add_argument("--issue", type=int, required=True)
    p_link.add_argument(
        "--replace-parent",
        action="store_true",
        default=False,
        help="Re-parent the child issue if it already belongs to another parent issue",
    )
    p_link.set_defaults(func=cmd_link)

    p_tr = sub.add_parser("transition", help="Atomically transition status:* label and optional shift comment")
    p_tr.add_argument("-R", "--repo", default="")
    p_tr.add_argument("--issue", type=int, required=True)
    p_tr.add_argument("--status", required=True)
    p_tr.add_argument("--comment", default="")
    p_tr.add_argument("--dry-run", action="store_true", default=False, help="Preview planned transition as single-line JSON without mutating GitHub")
    p_tr.set_defaults(func=cmd_transition)

    p_cm = sub.add_parser("comment", help="Post a receipt or status comment on a GitHub issue")
    p_cm.add_argument("-R", "--repo", default="")
    p_cm.add_argument("--issue", type=int, required=True)
    p_cm.add_argument("--body", default="")
    p_cm.add_argument("--body-file", default="")
    p_cm.set_defaults(func=cmd_comment)

    p_cl = sub.add_parser("close", help="Strip status:* labels, post merged SHA receipt comment, and close issue")
    p_cl.add_argument("-R", "--repo", default="")
    p_cl.add_argument("--issue", type=int, required=True)
    p_cl.add_argument("--comment", required=True)
    p_cl.add_argument(
        "--allow-no-evidence",
        action="store_true",
        default=False,
        help="Allow closing without an evidence receipt (for meta or duplicate closes)",
    )
    p_cl.add_argument(
        "--approve-mega-epic-close",
        action="store_true",
        default=False,
        help="Explicitly approve closing a type:mega-epic even without strategic-outcome keywords",
    )
    p_cl.set_defaults(func=cmd_close)

    p_rel = sub.add_parser("relate", help="Record a cross-issue relation comment and optional native sub-issue link")
    p_rel.add_argument("-R", "--repo", default="")
    p_rel.add_argument("--from", dest="from_issue", type=int, required=True)
    p_rel.add_argument("--to", dest="to_issue", type=int, required=True)
    p_rel.add_argument("--kind", choices=sorted(VALID_RELATION_KINDS), required=True)
    p_rel.add_argument("--note", default="")
    p_rel.add_argument("--link", action="store_true", default=False, help="Also link native sub-issue when kind is portfolio_child")
    p_rel.set_defaults(func=cmd_relate)

    p_bd = sub.add_parser("board", help="Render high-SNR Epic/Decision/Queue summary")
    p_bd.add_argument("-R", "--repo", default="")
    p_bd.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_bd.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_bd.set_defaults(func=cmd_board)

    p_au = sub.add_parser("audit", help="Audit board drift & orphans with actionable remediation")
    p_au.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_au.add_argument("--ops-dir", default="", help="Optional ops directory containing pcp_card.json shift cards")
    p_au.add_argument("--stale-hours", type=int, default=24, help="Age threshold in hours for stale status:in-progress issues")
    p_au.add_argument("--json", action="store_true", help="Emit structured JSON report instead of Markdown")
    p_au.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_au.add_argument("--strict", action="store_true", help="Exit 1 when any P0/critical drift finding exists")
    p_au.set_defaults(func=cmd_audit)

    p_ap = sub.add_parser("apply-plan", help="Declaratively batch-create Epics, native Sub-Issues, labels, and status transitions")
    p_ap.add_argument("--file", required=True, help="Path to wave plan JSON file, or '-' for stdin (UTF-8-sig / BOM safe)")
    p_ap.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_ap.add_argument("--dry-run", action="store_true", help="Validate plan and print planned ops + placeholder id_map with zero gh mutations")
    p_ap.add_argument(
        "--no-auto-create-labels",
        action="store_true",
        help="Fail before creating any issue if any required plan label is missing instead of auto-creating it",
    )
    p_ap.add_argument(
        "--check-disjoint",
        action="store_true",
        help="Fail closed before creating any issue if sibling epics declare overlapping owned_globs",
    )
    p_ap.set_defaults(func=cmd_apply_plan)

    p_ms = sub.add_parser("milestone", help="Manage GitHub milestones (list, create, close, assign)")
    ms_sub = p_ms.add_subparsers(dest="milestone_action", required=True)

    p_ms_list = ms_sub.add_parser("list", help="List GitHub milestones")
    p_ms_list.add_argument("-R", "--repo", default="")
    p_ms_list.add_argument("--state", choices=["open", "closed", "all"], default="open")
    p_ms_list.add_argument("--json", action="store_true")
    p_ms_list.set_defaults(func=cmd_milestone)

    p_ms_create = ms_sub.add_parser("create", help="Create a GitHub milestone")
    p_ms_create.add_argument("-R", "--repo", default="")
    ms_create_title = p_ms_create.add_mutually_exclusive_group(required=True)
    ms_create_title.add_argument("--title", default=None)
    ms_create_title.add_argument("--title-file", default=None)
    ms_create_desc = p_ms_create.add_mutually_exclusive_group(required=False)
    ms_create_desc.add_argument("--description", default=None)
    ms_create_desc.add_argument("--body-file", default=None)
    p_ms_create.add_argument("--due-on", default="")
    p_ms_create.add_argument("--json", action="store_true")
    p_ms_create.set_defaults(func=cmd_milestone)

    p_ms_close = ms_sub.add_parser("close", help="Close a GitHub milestone")
    p_ms_close.add_argument("-R", "--repo", default="")
    ms_close_ref = p_ms_close.add_mutually_exclusive_group(required=True)
    ms_close_ref.add_argument("--number", type=int, default=None)
    ms_close_ref.add_argument("--title", default=None)
    p_ms_close.add_argument("--json", action="store_true")
    p_ms_close.set_defaults(func=cmd_milestone)

    p_ms_assign = ms_sub.add_parser("assign", help="Assign an issue to a GitHub milestone")
    p_ms_assign.add_argument("-R", "--repo", default="")
    p_ms_assign.add_argument("--issue", type=int, required=True)
    ms_assign_ref = p_ms_assign.add_mutually_exclusive_group(required=True)
    ms_assign_ref.add_argument("--number", type=int, default=None)
    ms_assign_ref.add_argument("--title", default=None)
    p_ms_assign.add_argument("--json", action="store_true")
    p_ms_assign.set_defaults(func=cmd_milestone)

    p_ps = sub.add_parser("project-sync", help="Synchronize milestones and issues into a GitHub Project v2")
    p_ps.add_argument("-R", "--repo", default="")
    p_ps.add_argument("--project-number", type=int, required=True)
    p_ps.add_argument("--owner", default="")
    p_ps.add_argument("--dry-run", action="store_true")
    p_ps.add_argument("--json", action="store_true")
    p_ps.set_defaults(func=cmd_project_sync)

    p_re = sub.add_parser("roadmap-export", help="Export deterministic Mermaid roadmap Markdown or check drift")
    p_re.add_argument("-R", "--repo", default="")
    p_re.add_argument("--out", default="docs/ROADMAP.md")
    p_re.add_argument("--check", action="store_true")
    p_re.add_argument("--json", action="store_true")
    p_re.set_defaults(func=cmd_roadmap_export)

    p_pc = sub.add_parser("pr-closes", help="Emit PR closing-keyword lines for an issue and its sub-issues")
    p_pc.add_argument("-R", "--repo", default="")
    p_pc.add_argument("--issue", type=int, required=True)
    p_pc.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    p_pc.add_argument("--json", action="store_true", help="Shorthand for --format json")
    p_pc.add_argument("--keyword", choices=list(VALID_CLOSING_KEYWORDS), default="Closes")
    p_pc.add_argument("--include-closed", action="store_true", default=False)
    p_pc.add_argument("--no-recursive", dest="recursive", action="store_false", default=True)
    p_pc.set_defaults(func=cmd_pr_closes)

    p_pe = sub.add_parser(
        "plan-epic",
        help="Plan (and optionally mint) a schema-valid MegaEpicPlanV1",
    )
    p_pe.add_argument(
        "--prompt",
        default=None,
        help="Inline architectural proposal / intent text",
    )
    p_pe.add_argument(
        "--input",
        default=None,
        help="Path to intent file or '-' for stdin",
    )
    p_pe.add_argument(
        "-R",
        "--repo",
        default="",
        help="Optional owner/repo slug",
    )
    p_pe.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Produce schema-valid MegaEpicPlanV1 JSON with zero GitHub mutations",
    )
    p_pe.add_argument(
        "--mint",
        action="store_true",
        default=False,
        help="Mint the planned epic and link native sub-issues via gh_portal; ignored when --dry-run is set",
    )
    p_pe.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Bypass atomicity gate when minting",
    )
    p_pe.add_argument(
        "--allow-non-atomic",
        action="store_true",
        default=False,
        help="Bypass atomicity gate when minting",
    )
    p_pe.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit schema-valid MegaEpicPlanV1 JSON on stdout",
    )
    p_pe.set_defaults(func=cmd_plan_epic)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        runner = _facade_attr("_run_self_test", None)
        if runner is None:
            from .self_test import _run_self_test as runner
        return runner()
    func = getattr(args, "func", None)
    if not func:
        ap.print_help()
        return 2
    handler = _facade_attr(func.__name__, func)
    rc = handler(args)
    emit_fn = getattr(_common, "emit_board_decision_receipt", None)
    if callable(emit_fn):
        cmd_name = str(getattr(args, "cmd", "") or "")
        producer_id = str(getattr(handler, "__module__", "") or "fractalpus.board_cells.cli")
        if producer_id == "fractalpus.board_cells.cli":
            producer_id = f"fractalpus.board_cells.{cmd_name or 'command'}"
        rc_int = int(rc) if rc is not None else 0
        ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
        is_crashed = (
            rc_int not in (0, 1)
            if cmd_name in {"audit", "apply-plan", "roadmap-export"}
            else rc_int != 0
        )
        emit_fn(
            producer_id=producer_id,
            consumer_id="fractalpus.board_cells.cli",
            activation_mechanism="fractalpus.board_cells.cli:main",
            provenance="dry_run" if bool(getattr(args, "dry_run", False)) else "live_execution",
            ops_dir=ops_dir_arg,
            event_type="invoked",
            behavioral_delta={
                "changed": False,
                "before": {"cmd": cmd_name, "dispatched": False},
                "after": {"cmd": cmd_name, "dispatched": True, "exit_code": rc_int},
                "receipt_id": f"board-cli:{cmd_name}:{rc_int}",
            },
            crashed=is_crashed,
        )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
