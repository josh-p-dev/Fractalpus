"""Cellular CLI command: ``fractalpus gh-portal`` (composable 3-gear GitHub issues organ)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.board.gh_portal import (
    compute_dedup_candidates,
    gh_create_issue,
    gh_link_sub_issue,
    gh_list_open_issues,
    plan_mega_epic,
    score_atomicity_and_priority_jev,
    screen_duplicates_jev,
    scrub_issue_payload,
    validate_mega_epic_plan,
)
from fractalpus.commands import CommandSpec


def _read_text_input(inline: str | None, input_path: str | None) -> str:
    if inline is not None:
        return inline
    if input_path == "-":
        return sys.stdin.read()
    if input_path:
        return Path(input_path).read_text(encoding="utf-8")
    return ""


def _emit(payload: Any, *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(summary)


def _cmd_plan(args: argparse.Namespace) -> int:
    raw_intent = _read_text_input(args.prompt, args.input)
    existing = gh_list_open_issues(args.repo) if args.repo else []
    plan = plan_mega_epic(raw_intent, existing_issues=existing)
    payload = plan.to_dict()
    _emit(
        payload,
        as_json=args.json,
        summary=(
            f"Planned {plan.epic_title} ({len(plan.sub_issues)} sub-issue(s), gear={plan.gear_used})"
        ),
    )
    return 0


def _cmd_screen(args: argparse.Namespace) -> int:
    body = _read_text_input(args.body, args.input)
    scrubbed = scrub_issue_payload(args.title, body)
    existing = gh_list_open_issues(args.repo) if args.repo else []
    top_candidates = compute_dedup_candidates(scrubbed.title, scrubbed.body, existing)
    dedup = screen_duplicates_jev(scrubbed.title, scrubbed.body, top_candidates)
    quality = score_atomicity_and_priority_jev(scrubbed.title, scrubbed.body)
    payload = {
        "scrub": scrubbed.to_dict(),
        "dedup": dedup.to_dict(),
        "quality": quality.to_dict(),
    }
    _emit(
        payload,
        as_json=args.json,
        summary=(
            f"screen: duplicate={dedup.is_duplicate} (p={dedup.probability:.2f}, gear={dedup.gear_used}) "
            f"| priority={quality.priority} atomic={quality.is_atomic}"
        ),
    )
    return 0


def _resolve_default_repo(explicit_repo: str | None) -> str | None:
    if explicit_repo and explicit_repo.strip():
        return explicit_repo.strip()
    try:
        from fractalpus.board_cells._common import resolve_repo

        resolved = resolve_repo("")
        return resolved.strip() if isinstance(resolved, str) and resolved.strip() else None
    except Exception:
        return None


def _cmd_file_issue(args: argparse.Namespace) -> int:
    body = _read_text_input(args.body, args.input)
    labels = [x.strip() for x in (args.label or []) if x.strip()]
    scrubbed = scrub_issue_payload(args.title, body)
    quality = score_atomicity_and_priority_jev(
        scrubbed.title,
        scrubbed.body,
        dry_run=bool(args.dry_run),
    )
    bypass_atomicity = bool(getattr(args, "force", False) or getattr(args, "allow_non_atomic", False))
    bypass_dedup = bool(
        getattr(args, "force", False)
        or getattr(args, "no_dedup", False)
        or getattr(args, "allow_duplicate", False)
    )
    if quality.split_recommended and not bypass_atomicity:
        _emit(
            {
                "ok": False,
                "blocked_by": "atomicity_gate",
                "quality": quality.to_dict(),
                "split_recommendation": quality.split_recommendation,
            },
            as_json=args.json,
            summary=(
                f"file-issue blocked by atomicity_gate: issue is non-atomic "
                f"(priority={quality.priority}); split recommended or pass --force/--allow-non-atomic"
            ),
        )
        return 2
    effective_repo = _resolve_default_repo(getattr(args, "repo", None))
    if not args.dry_run and not effective_repo:
        _emit(
            {
                "ok": False,
                "error": "repo_resolution_failed",
                "detail": "could not resolve target GitHub repository; pass --repo owner/name",
            },
            as_json=args.json,
            summary="file-issue failed: could not resolve target GitHub repository (pass --repo owner/name)",
        )
        return 1
    if not bypass_dedup and not args.dry_run:
        existing = gh_list_open_issues(effective_repo) if effective_repo else gh_list_open_issues(None)
        top_candidates = compute_dedup_candidates(scrubbed.title, scrubbed.body, existing)
        dedup = screen_duplicates_jev(scrubbed.title, scrubbed.body, top_candidates)
        if dedup.is_duplicate:
            _emit(
                {
                    "ok": False,
                    "blocked_by": "dedup_gate",
                    "dedup": dedup.to_dict(),
                    "quality": quality.to_dict(),
                },
                as_json=args.json,
                summary=(
                    f"file-issue blocked by dedup_gate: duplicate detected "
                    f"(p={dedup.probability:.2f}, gear={dedup.gear_used}); pass --force or --no-dedup to bypass"
                ),
            )
            return 2
    created = gh_create_issue(
        scrubbed.title,
        scrubbed.body,
        labels=labels,
        repo=effective_repo,
        dry_run=args.dry_run,
    )
    if scrubbed.redactions:
        merged_redactions = list(
            dict.fromkeys([*scrubbed.redactions, *(created.get("redactions") or ())])
        )
        created = {**created, "redactions": merged_redactions}
    link_result: dict[str, Any] | None = None
    overall_ok = bool(created.get("ok"))
    if args.epic is not None:
        child_num = created.get("number")
        if args.dry_run:
            link_result = gh_link_sub_issue(
                args.epic,
                int(child_num) if isinstance(child_num, int) and child_num > 0 else 999999,
                repo=effective_repo,
                dry_run=True,
            )
        elif overall_ok and isinstance(child_num, int) and child_num > 0:
            link_result = gh_link_sub_issue(
                args.epic,
                int(child_num),
                repo=effective_repo,
                dry_run=False,
            )
            if not link_result.get("ok"):
                overall_ok = False
        else:
            overall_ok = False
    payload = {"ok": overall_ok, "issue": created, "link": link_result, "quality": quality.to_dict()}
    _emit(
        payload,
        as_json=args.json,
        summary=(
            f"file-issue: ok={overall_ok} dry_run={created.get('dry_run')} "
            f"url={created.get('url', '<dry-run>')}"
        ),
    )
    return 0 if overall_ok else 1


def _cmd_mint_epic(args: argparse.Namespace) -> int:
    raw_json = _read_text_input(None, args.input)
    try:
        plan_dict = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        _emit(
            {"ok": False, "error": f"Invalid plan JSON: {exc}"},
            as_json=args.json,
            summary=f"mint-epic failed: invalid JSON ({exc})",
        )
        return 2

    errors = validate_mega_epic_plan(plan_dict)
    if errors:
        _emit(
            {"ok": False, "validation_errors": errors},
            as_json=args.json,
            summary="mint-epic blocked by S0 schema validator: " + "; ".join(errors),
        )
        return 2

    bypass = bool(getattr(args, "force", False) or getattr(args, "allow_non_atomic", False))
    atomicity_blocked: list[dict[str, Any]] = []
    for idx, sub in enumerate(plan_dict["sub_issues"]):
        scrubbed_sub = scrub_issue_payload(sub["title"], sub["body"])
        quality = score_atomicity_and_priority_jev(
            scrubbed_sub.title,
            scrubbed_sub.body,
            disjoint_files=sub.get("disjoint_files"),
            dry_run=bool(args.dry_run),
        )
        if quality.split_recommended:
            atomicity_blocked.append(
                {
                    "index": idx,
                    "title": scrubbed_sub.title,
                    "split_recommendation": quality.split_recommendation,
                }
            )
    if atomicity_blocked and not bypass:
        _emit(
            {
                "ok": False,
                "blocked_by": "atomicity_gate",
                "atomicity_blocked": atomicity_blocked,
            },
            as_json=args.json,
            summary=(
                f"mint-epic blocked by atomicity_gate: {len(atomicity_blocked)} sub-issue(s) "
                "flagged as non-atomic; split or pass --force/--allow-non-atomic"
            ),
        )
        return 2

    effective_repo = _resolve_default_repo(getattr(args, "repo", None))
    epic_res = gh_create_issue(
        plan_dict["epic_title"],
        plan_dict["epic_body"],
        labels=plan_dict.get("labels") or ("type:mega-epic", "level:L0", "status:ready"),
        repo=effective_repo,
        dry_run=args.dry_run,
    )
    epic_num = epic_res.get("number")
    epic_valid = bool(epic_res.get("ok")) and (args.dry_run or (isinstance(epic_num, int) and epic_num > 0))
    if not epic_valid:
        payload = {
            "ok": False,
            "epic": epic_res,
            "sub_issues": [],
            "error": "parent_epic_creation_failed",
        }
        _emit(
            payload,
            as_json=args.json,
            summary="mint-epic failed: parent epic creation failed or returned no issue number; aborted before creating child issues",
        )
        return 1

    sub_results: list[dict[str, Any]] = []
    all_ok = True
    for idx, sub in enumerate(plan_dict["sub_issues"], start=1):
        sub_res = gh_create_issue(
            sub["title"],
            sub["body"],
            labels=sub.get("labels") or (),
            repo=effective_repo,
            dry_run=args.dry_run,
        )
        sub_num = sub_res.get("number")
        sub_valid = bool(sub_res.get("ok")) and (args.dry_run or (isinstance(sub_num, int) and sub_num > 0))
        if not sub_valid:
            all_ok = False
        link_res: dict[str, Any] | None = None
        if args.dry_run:
            link_res = gh_link_sub_issue(
                epic_num or 1,
                sub_num or (idx + 1),
                repo=effective_repo,
                dry_run=True,
            )
        elif sub_valid and isinstance(epic_num, int) and isinstance(sub_num, int):
            link_res = gh_link_sub_issue(
                epic_num,
                sub_num,
                repo=effective_repo,
                dry_run=False,
            )
            if not link_res.get("ok"):
                all_ok = False
        sub_results.append({"issue": sub_res, "link": link_res})

    payload = {"ok": all_ok, "epic": epic_res, "sub_issues": sub_results}
    _emit(
        payload,
        as_json=args.json,
        summary=(
            f"mint-epic: ok={payload['ok']} dry_run={args.dry_run} "
            f"sub_issues={len(sub_results)}"
        ),
    )
    return 0 if payload["ok"] else 1


def cmd_gh_portal(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "gh_portal_subcmd", None)
    if subcmd == "plan":
        return _cmd_plan(args)
    if subcmd == "screen":
        return _cmd_screen(args)
    if subcmd == "file-issue":
        return _cmd_file_issue(args)
    if subcmd == "mint-epic":
        return _cmd_mint_epic(args)
    print("usage: fractalpus gh-portal {plan,screen,file-issue,mint-epic} [options]")
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-portal",
        help="Composable 3-gear GitHub Issues & Mega-Epics organ (Blood S0 + Jev S1 + DeepSeek S2).",
    )
    sub = p.add_subparsers(dest="gh_portal_subcmd", metavar="<subcommand>")

    p_plan = sub.add_parser("plan", help="Plan a MegaEpicPlanV1 from intent.")
    p_plan.add_argument("--prompt", default=None, help="Inline intent text.")
    p_plan.add_argument("--input", default=None, help="Path to intent file or '-' for stdin.")
    p_plan.add_argument("--repo", default=None, help="Optional owner/repo slug.")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON.")

    p_screen = sub.add_parser("screen", help="Scrub, dedup-screen, and score an issue.")
    p_screen.add_argument("--title", required=True, help="Candidate issue title.")
    p_screen.add_argument("--body", default=None, help="Inline issue body.")
    p_screen.add_argument("--input", default=None, help="Path to body file or '-' for stdin.")
    p_screen.add_argument("--repo", default=None, help="Optional owner/repo slug.")
    p_screen.add_argument("--json", action="store_true", help="Emit JSON.")

    p_file = sub.add_parser("file-issue", help="Scrub and file a single GitHub issue.")
    p_file.add_argument("--title", required=True, help="Issue title.")
    p_file.add_argument("--body", default=None, help="Inline issue body.")
    p_file.add_argument("--input", default=None, help="Path to body file or '-' for stdin.")
    p_file.add_argument("--label", action="append", default=[], help="Allowlisted label (repeatable).")
    p_file.add_argument("--repo", default=None, help="Optional owner/repo slug.")
    p_file.add_argument("--epic", type=int, default=None, help="Optional parent epic number.")
    p_file.add_argument("--dry-run", action="store_true", help="Print scrubbed argv without mutating GitHub.")
    p_file.add_argument("--force", action="store_true", help="Bypass atomicity/dedup blocking gates.")
    p_file.add_argument("--allow-non-atomic", action="store_true", help="Allow filing a non-atomic issue without splitting.")
    p_file.add_argument("--no-dedup", action="store_true", help="Skip duplicate screening before filing.")
    p_file.add_argument("--json", action="store_true", help="Emit JSON.")

    p_mint = sub.add_parser("mint-epic", help="Validate and mint a MegaEpicPlanV1 JSON.")
    p_mint.add_argument("--input", required=True, help="Path to MegaEpicPlanV1 JSON or '-' for stdin.")
    p_mint.add_argument("--repo", default=None, help="Optional owner/repo slug.")
    p_mint.add_argument("--dry-run", action="store_true", help="Validate and preview without mutating GitHub.")
    p_mint.add_argument("--force", action="store_true", help="Bypass atomicity blocking gate.")
    p_mint.add_argument("--allow-non-atomic", action="store_true", help="Allow minting sub-issues flagged as non-atomic.")
    p_mint.add_argument("--json", action="store_true", help="Emit JSON.")

    p.set_defaults(func=cmd_gh_portal)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-portal",
    help="Composable 3-gear GitHub Issues & Mega-Epics organ.",
    register_parser=register_parser,
    handler=cmd_gh_portal,
    group="org",
)
