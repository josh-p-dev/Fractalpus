"""Cellular CLI command: ``fractalpus feedback`` (interview, draft, verify, list, submit)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus feedback <subcommand> [options]

Collect, redact, verify, and submit downstream feedback to Fractalpus.

subcommands:
  interview   Run the emergent skill-preference interview.
  draft       Generate a redacted feedback draft under .ops/.
  verify      Verify a feedback draft passes fail-closed redaction checks.
  list        List existing feedback drafts under .ops/.
  submit      Submit a verified feedback draft with explicit consent.

Run `fractalpus feedback <subcommand> --help` for subcommand options.
"""


def _get_interview_module() -> Any | None:
    try:
        from fractalpus.skill_prefs import emergent_interview  # type: ignore[import-not-found]
    except ImportError:
        return None
    return emergent_interview


def _get_collector_module() -> Any | None:
    try:
        from fractalpus.feedback import collector  # type: ignore[import-not-found]
    except ImportError:
        return None
    return collector


def _emit(payload: dict[str, Any], *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(text)


def _cmd_interview(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mod = _get_interview_module()
    if mod is None:
        msg = "Emergent interview module (fractalpus.skill_prefs.emergent_interview) is not available."
        _emit({"status": "unavailable", "message": msg}, as_json=args.json, text=msg)
        return 1

    inspect_fn = getattr(mod, "inspect_project_context", None)
    generate_fn = getattr(mod, "generate_emergent_interview", None)
    render_fn = getattr(mod, "render_ask_question_payload", None)
    if not (callable(inspect_fn) and callable(generate_fn) and callable(render_fn)):
        msg = "Emergent interview module does not expose a runnable interview entrypoint."
        _emit({"status": "unavailable", "message": msg}, as_json=args.json, text=msg)
        return 1

    ctx = inspect_fn(repo_root)
    interview = generate_fn("fractalpus-feedback", ctx)
    rounds = getattr(interview, "rounds", None) or []
    ask_question_payload = render_fn(rounds[0]) if rounds else []
    payload = {
        "status": "ok",
        "context": ctx.to_dict(),
        "interview": interview.to_dict(),
        "ask_question_payload": ask_question_payload,
    }
    _emit(payload, as_json=args.json, text=json.dumps(payload, indent=2))
    return 0


def _cmd_draft(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mod = _get_collector_module()
    if mod is None:
        msg = "Feedback collector module (fractalpus.feedback.collector) is not available."
        _emit({"status": "unavailable", "message": msg}, as_json=args.json, text=msg)
        return 1

    build_fn = getattr(mod, "build_feedback_draft", None)
    save_fn = getattr(mod, "save_feedback_draft", None)
    if not (callable(build_fn) and callable(save_fn)):
        msg = "Feedback collector module does not expose a draft entrypoint."
        _emit({"status": "unavailable", "message": msg}, as_json=args.json, text=msg)
        return 1

    focus_items: list[str] = []
    for item in args.focus or []:
        cleaned = str(item).strip()
        if cleaned and cleaned not in focus_items:
            focus_items.append(cleaned)
    if args.focus_areas:
        for part in str(args.focus_areas).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in focus_items:
                focus_items.append(cleaned)

    raw_gearing = args.gearing.strip() if isinstance(args.gearing, str) and args.gearing.strip() else None
    if args.swarm:
        if raw_gearing is not None and raw_gearing.lower() != "swarm":
            msg = (
                f"--swarm conflicts with --gearing {args.gearing!r}. "
                "Pass --swarm alone or with --gearing swarm."
            )
            _emit({"status": "error", "error": msg}, as_json=args.json, text=f"Error: {msg}")
            return 2
        effective_gearing: str | None = "swarm"
    else:
        effective_gearing = raw_gearing

    answers: dict[str, Any] = {"depth": args.depth}
    if focus_items:
        answers["focus_areas"] = ", ".join(focus_items)
    if args.notes and str(args.notes).strip():
        answers["notes"] = str(args.notes).strip()
    focus_notes = {f"focus_{i}": note for i, note in enumerate(focus_items, 1)} if focus_items else None

    try:
        draft = build_fn(
            repo_root,
            answers=answers,
            focus_notes=focus_notes,
            system_specs_level=args.specs_level,
            redaction_tier=args.tier,
            custom_terms=args.custom_term or None,
            depth=args.depth,
            title=args.title,
            gearing=effective_gearing,
            focus_areas=focus_items or None,
            notes=args.notes,
        )
    except ValueError as exc:
        _emit({"status": "error", "error": str(exc)}, as_json=args.json, text=f"Error: {exc}")
        return 2

    md_path, json_path = save_fn(repo_root, draft)
    out_path: Path | None = None
    if args.output:
        raw_out = Path(args.output).expanduser()
        out_path = raw_out if raw_out.is_absolute() else (repo_root / raw_out)
        if out_path.exists() and out_path.is_dir():
            msg = f"--output path is an existing directory, expected a file path: {out_path}"
            _emit({"status": "error", "error": msg}, as_json=args.json, text=f"Error: {msg}")
            return 2
        out_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_text = str(draft.get("markdown", "")).replace("\r\n", "\n").replace("\r", "\n")
        if out_path.resolve() != Path(md_path).resolve():
            out_path.write_text(markdown_text, encoding="utf-8", newline="\n")

    raw_metadata = draft.get("raw_metadata") if isinstance(draft.get("raw_metadata"), dict) else {}
    markdown_str = str(draft.get("markdown", ""))
    resolved_title = str(raw_metadata.get("title") or "").strip()
    if not resolved_title:
        for line in markdown_str.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                resolved_title = stripped[2:].strip()
                if resolved_title:
                    break
    ops_signals = (
        raw_metadata.get("ops_signals") if isinstance(raw_metadata.get("ops_signals"), dict) else {}
    )
    deep_synthesis_included = bool(ops_signals.get("deep_synthesis"))

    payload = {
        "status": "ok",
        "draft_path": str(out_path or md_path),
        "saved_path": str(md_path),
        "receipt_path": str(json_path),
        "output_path": str(out_path) if out_path else None,
        "title": resolved_title,
        "deep_synthesis_included": deep_synthesis_included,
        "depth": args.depth,
        "gearing": effective_gearing,
        "focus_areas": focus_items,
        "notes": args.notes,
        "redaction_tier": args.tier,
        "system_specs_level": args.specs_level,
        "audit": draft.get("audit", {}),
        "verification": draft.get("verification", {}),
        "raw_metadata": raw_metadata,
        "markdown": markdown_str,
    }
    _emit(payload, as_json=args.json, text=json.dumps(payload, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from fractalpus.feedback.redactor import (
        VALID_REDACTION_TIERS,
        detect_draft_redaction_tier,
    )
    from fractalpus.feedback.submitter import verify_redacted

    draft_path = Path(args.file)
    if not draft_path.is_file():
        msg = f"Feedback draft not found: {draft_path}"
        _emit({"passed": False, "error": msg}, as_json=args.json, text=msg)
        return 2

    text = draft_path.read_text(encoding="utf-8")
    effective_tier = args.tier
    if effective_tier is None:
        companion_metadata: dict[str, Any] | None = None
        companion_path = draft_path.with_suffix(".json")
        if companion_path.is_file():
            try:
                loaded = json.loads(companion_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    companion_metadata = loaded
            except (OSError, json.JSONDecodeError, ValueError):
                companion_metadata = None
        effective_tier = detect_draft_redaction_tier(text, companion_metadata=companion_metadata)
    elif effective_tier not in VALID_REDACTION_TIERS:
        msg = f"Unknown redaction tier {effective_tier!r}. Valid tiers: {', '.join(VALID_REDACTION_TIERS)}"
        _emit({"passed": False, "error": msg}, as_json=args.json, text=f"Error: {msg}")
        return 2

    verification = verify_redacted(text, tier=effective_tier, custom_terms=args.custom_term or None)
    passed = bool(getattr(verification, "passed", False))
    raw_findings = list(getattr(verification, "findings", None) or [])
    findings = [f.to_dict() if hasattr(f, "to_dict") else str(f) for f in raw_findings]
    payload = {
        "file": str(draft_path),
        "tier": effective_tier,
        "passed": passed,
        "findings": findings,
    }
    summary = (
        f"PASS: {draft_path} passed redaction verification (tier={effective_tier})."
        if passed
        else f"FAIL: {draft_path} failed redaction verification ({', '.join(str(f) for f in findings)})."
    )
    _emit(payload, as_json=args.json, text=summary)
    return 0 if passed else 1


def _cmd_list(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mod = _get_collector_module()
    drafts: list[str] = []
    list_fn = (
        getattr(mod, "list_feedback_drafts", None) or getattr(mod, "list_drafts", None)
        if mod is not None
        else None
    )
    if callable(list_fn):
        items = list_fn(repo_root)
        drafts = [str(item) for item in items]
    else:
        ops_dir = repo_root / ".ops" / "feedback"
        if ops_dir.is_dir():
            drafts = sorted(str(p) for p in ops_dir.glob("*.md"))

    payload = {"repo_root": str(repo_root), "drafts": drafts}
    text = "\n".join(drafts) if drafts else "No feedback drafts found."
    _emit(payload, as_json=args.json, text=text)
    return 0


def _cmd_submit(args: argparse.Namespace) -> int:
    from fractalpus.feedback.submitter import (
        DEFAULT_TARGET_REPO,
        ConsentError,
        RedactionLeakError,
        SparsityGateError,
        SubmissionError,
        submit_feedback,
    )

    target_repo = args.repo if args.repo is not None else DEFAULT_TARGET_REPO
    try:
        receipt = submit_feedback(
            Path(args.file),
            consent_phrase=args.consent_phrase,
            repo=target_repo,
            tier=args.tier,
            custom_terms=args.custom_term or None,
            title=args.title,
            dry_run=bool(args.dry_run),
        )
    except (ConsentError, RedactionLeakError, SparsityGateError) as exc:
        _emit(
            {"status": "error", "error": str(exc), "receipt": getattr(exc, "receipt", None)},
            as_json=args.json,
            text=f"Error: {exc}",
        )
        return 2
    except (FileNotFoundError, SubmissionError) as exc:
        _emit(
            {"status": "error", "error": str(exc)},
            as_json=args.json,
            text=f"Error: {exc}",
        )
        return 1

    payload = receipt.to_dict()
    if receipt.dry_run:
        summary = f"DRY RUN: {receipt.title!r} ready for {receipt.repo}."
    else:
        summary = f"SUBMITTED ({receipt.channel}): {receipt.url or receipt.title}"
    _emit(payload, as_json=args.json, text=summary)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus feedback",
        description="Collect, redact, verify, and submit downstream feedback.",
    )
    sub = parser.add_subparsers(dest="feedback_subcommand")

    p_interview = sub.add_parser("interview", help="Run the emergent skill-preference interview.")
    p_interview.add_argument("--repo-root", default=".", help="Repository root path.")
    p_interview.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_interview.set_defaults(_handler=_cmd_interview)

    p_draft = sub.add_parser("draft", help="Generate a redacted feedback draft.")
    p_draft.add_argument("--repo-root", default=".", help="Repository root path.")
    p_draft.add_argument("--depth", default="standard", help="Draft depth.")
    p_draft.add_argument("--tier", "--redaction", dest="tier", default="standard", help="Redaction tier.")
    p_draft.add_argument(
        "--specs-level", "--specs", dest="specs_level", default="none", help="Spec inclusion level."
    )
    p_draft.add_argument("--output", default=None, help="Optional output markdown file path.")
    p_draft.add_argument("--custom-term", action="append", help="Custom term to redact (repeatable).")
    p_draft.add_argument("--focus", action="append", help="Focus topic (repeatable).")
    p_draft.add_argument("--focus-areas", default=None, help="Comma-separated focus areas.")
    p_draft.add_argument("--gearing", default=None, help="Model gearing profile label.")
    p_draft.add_argument("--swarm", action="store_true", help="Shorthand for --gearing swarm.")
    p_draft.add_argument("--notes", default=None, help="Qualitative user notes to include.")
    p_draft.add_argument("--title", default=None, help="Explicit feedback title.")
    p_draft.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_draft.set_defaults(_handler=_cmd_draft)

    p_verify = sub.add_parser("verify", help="Verify a feedback draft passes redaction checks.")
    p_verify.add_argument("--file", required=True, help="Path to feedback draft markdown file.")
    p_verify.add_argument(
        "--tier",
        "--redaction",
        dest="tier",
        default=None,
        help="Redaction tier override (defaults to the draft's embedded tier).",
    )
    p_verify.add_argument("--custom-term", action="append", help="Custom term to check (repeatable).")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(_handler=_cmd_verify)

    p_list = sub.add_parser("list", help="List feedback drafts under .ops/.")
    p_list.add_argument("--repo-root", default=".", help="Repository root path.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(_handler=_cmd_list)

    p_submit = sub.add_parser("submit", help="Submit a verified feedback draft to GitHub.")
    p_submit.add_argument("--file", required=True, help="Path to feedback draft markdown file.")
    p_submit.add_argument("--consent-phrase", default=None, help="Exact required consent phrase.")
    p_submit.add_argument(
        "--repo",
        default=None,
        help="Target GitHub repository (defaults to josh-p-dev/Fractalpus).",
    )
    p_submit.add_argument("--tier", default="standard", help="Redaction tier.")
    p_submit.add_argument("--custom-term", action="append", help="Custom term to check (repeatable).")
    p_submit.add_argument("--title", default=None, help="Explicit feedback title.")
    p_submit.add_argument("--dry-run", action="store_true", help="Validate without submitting.")
    p_submit.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_submit.set_defaults(_handler=_cmd_submit)

    return parser


def _dispatch_feedback(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help"):
        print(_UNIFIED_HELP, end="")
        return 0

    parser = _build_parser()
    try:
        args = parser.parse_args(forwarded)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1

    handler = getattr(args, "_handler", None)
    if handler is None:
        print(_UNIFIED_HELP, end="", file=sys.stderr)
        return 2
    return int(handler(args))


def cmd_feedback(args: argparse.Namespace) -> int:
    return _dispatch_feedback(list(getattr(args, "feedback_args", []) or []))


class _FeedbackHelpAction(argparse.Action):
    """Print unified feedback help and exit 0 without swallowing subcommand ``--help``."""

    def __init__(
        self,
        option_strings: list[str],
        dest: str = argparse.SUPPRESS,
        default: str = argparse.SUPPRESS,
        help: str | None = None,
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        print(_UNIFIED_HELP, end="")
        parser.exit(0)


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_feedback = subparsers.add_parser(
        "feedback",
        add_help=False,
        help="Collect, redact, verify, and submit downstream feedback.",
    )
    p_feedback.add_argument(
        "-h",
        "--help",
        action=_FeedbackHelpAction,
        help="Show this help message and exit.",
    )
    p_feedback.add_argument("feedback_args", nargs=argparse.REMAINDER)
    p_feedback.set_defaults(func=cmd_feedback)
    return p_feedback


COMMAND_SPEC = CommandSpec(
    name="feedback",
    help="Collect, redact, verify, and submit downstream feedback.",
    register_parser=register_parser,
    handler=cmd_feedback,
    passthrough=True,
    dispatch=_dispatch_feedback,
    group="feedback",
)
