"""Cellular CLI command cell for ``fractalpus prompt`` (Prompt Vault & PCP anchors)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.prompts.vault import (
    PromptVault,
    format_token_estimate,
)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json_lf(path: Path, data: dict[str, Any]) -> None:
    """Write BOM-less UTF-8 JSON with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _read_json_file(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from *path*, returning None if missing or invalid."""
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _build_vault(args: Any) -> PromptVault:
    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    raw_global = getattr(args, "global_dir", None)
    global_dir = Path(raw_global).expanduser().resolve() if raw_global else None
    return PromptVault(repo_root=repo_root, global_dir=global_dir)


def _add_vault_args(parser: Any) -> None:
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory",
    )
    parser.add_argument(
        "--global-dir",
        default=None,
        help="Override global prompt vault directory",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON output",
    )


def register_parser(subparsers: Any) -> Any:
    """Register the ``prompt`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "prompt",
        help="Manage reusable Prompt Vault entries and PCP anchors.",
    )
    prompt_sub = parser.add_subparsers(dest="prompt_action", metavar="<action>")

    # list
    p_list = prompt_sub.add_parser("list", help="List available prompts.")
    _add_vault_args(p_list)
    p_list.set_defaults(func=_cmd_list)

    # save
    p_save = prompt_sub.add_parser("save", help="Save a prompt to the vault.")
    p_save.add_argument("name", help="Prompt name")
    p_save.add_argument(
        "positional_text",
        nargs="?",
        default=None,
        metavar="text",
        help="Optional inline prompt text",
    )
    p_save.add_argument("--text", default=None, help="Inline prompt text")
    p_save.add_argument(
        "--file",
        dest="file_path",
        default=None,
        help="Read prompt text from file (use '-' for stdin)",
    )
    p_save.add_argument(
        "--stdin",
        action="store_true",
        default=False,
        help="Read prompt text from standard input",
    )
    p_save.add_argument(
        "--raw",
        action="store_true",
        default=False,
        help="Disable auto-invoke normalization of /<cmd> tokens",
    )
    p_save.add_argument(
        "--scope",
        choices=("repo", "global"),
        default="repo",
        help="Target vault scope (default: repo)",
    )
    p_save.add_argument("--summary", default="", help="Short summary for the prompt")
    _add_vault_args(p_save)
    p_save.set_defaults(func=_cmd_save)

    # show & get
    for alias in ("show", "get"):
        p_show = prompt_sub.add_parser(alias, help=f"{alias.capitalize()} a prompt by name.")
        p_show.add_argument("name", help="Prompt name")
        _add_vault_args(p_show)
        p_show.set_defaults(func=_cmd_show)

    # delete
    p_del = prompt_sub.add_parser("delete", help="Delete a prompt from the vault.")
    p_del.add_argument("name", help="Prompt name")
    p_del.add_argument(
        "--scope",
        choices=("repo", "global"),
        default="repo",
        help="Target vault scope (default: repo)",
    )
    _add_vault_args(p_del)
    p_del.set_defaults(func=_cmd_delete)

    # import
    p_imp = prompt_sub.add_parser("import", help="Import prompts from a folder.")
    p_imp.add_argument("folder", help="Folder containing prompt files")
    p_imp.add_argument(
        "--scope",
        choices=("repo", "global"),
        default="repo",
        help="Target vault scope (default: repo)",
    )
    p_imp.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing prompts with the same name",
    )
    p_imp.add_argument(
        "--raw",
        action="store_true",
        default=False,
        help="Disable auto-invoke normalization of /<cmd> tokens",
    )
    _add_vault_args(p_imp)
    p_imp.set_defaults(func=_cmd_import)

    # resolve
    p_res = prompt_sub.add_parser("resolve", help="Resolve @prompt:<name> references in text.")
    p_res.add_argument("text", help="Input text containing @prompt:<name> references")
    _add_vault_args(p_res)
    p_res.set_defaults(func=_cmd_resolve)

    # pcp
    p_pcp = prompt_sub.add_parser("pcp", help="Manage PCP anchor files (show|arm|pause|resume|clear).")
    p_pcp.add_argument(
        "pcp_action",
        choices=("show", "arm", "pause", "resume", "clear"),
        help="PCP anchor action",
    )
    p_pcp.add_argument(
        "--scope",
        choices=("repo", "conversation"),
        default="repo",
        help="Anchor scope (default: repo)",
    )
    p_pcp.add_argument(
        "--conversation-id",
        default=None,
        help="Conversation ID (required for conversation scope, or FRACTALPUS_CONVERSATION_ID)",
    )
    p_pcp.add_argument(
        "--prompt",
        dest="prompt_ref",
        default=None,
        help="Prompt reference name (or @prompt:<name>) for arm",
    )
    p_pcp.add_argument(
        "--text",
        dest="inline_text",
        default="",
        help="Inline anchor text for arm",
    )
    p_pcp.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory",
    )
    p_pcp.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON output",
    )
    p_pcp.set_defaults(func=_cmd_pcp)

    # telemetry
    p_tel = prompt_sub.add_parser(
        "telemetry",
        help="Show zero-leak Prompt Vault usage and /pcp compounding telemetry.",
    )
    p_tel.add_argument(
        "--repo",
        "--repo-root",
        dest="repo_root",
        default=".",
        help="Repository root directory",
    )
    p_tel.add_argument(
        "--global-dir",
        default=None,
        help="Override global prompt vault directory",
    )
    p_tel.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON output",
    )
    p_tel.set_defaults(func=_cmd_telemetry)

    # budget
    p_budget = prompt_sub.add_parser(
        "budget",
        help="Analyze per-layer prompt budget and pre-dispatch hygiene.",
    )
    p_budget.add_argument(
        "--file",
        dest="file_path",
        default=None,
        help="Read prompt text from file (use '-' for stdin).",
    )
    p_budget.add_argument(
        "--stdin",
        action="store_true",
        default=False,
        help="Read prompt text from standard input.",
    )
    p_budget.add_argument(
        "--text",
        default=None,
        help="Inline prompt text to analyze.",
    )
    _add_vault_args(p_budget)
    p_budget.set_defaults(func=_cmd_budget)

    parser.set_defaults(func=cmd_prompt)
    return parser


def cmd_prompt(args: Any) -> int:
    """Dispatch ``fractalpus prompt`` subcommands."""
    handler = getattr(args, "func", None)
    if handler is not None and handler is not cmd_prompt:
        return int(handler(args))
    print(
        "Usage: fractalpus prompt {list,save,show,get,delete,import,resolve,pcp,telemetry} ... "
        "(chat shortcuts: [pp](slashCommand;pp), [pcp](slashCommand;pcp))"
    )
    return 1


def _cmd_list(args: Any) -> int:
    vault = _build_vault(args)
    entries = vault.list_prompts()
    if getattr(args, "json_output", False):
        print(json.dumps([e.to_dict() for e in entries], indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("No prompts found in vault.")
        return 0
    for entry in entries:
        tok = format_token_estimate(entry.tokens)
        summary = f" — {entry.summary}" if entry.summary else ""
        print(f"  {entry.name} [{entry.scope}] ({tok}){summary}")
    return 0


def _cmd_save(args: Any) -> int:
    text = getattr(args, "text", None)
    positional_text = getattr(args, "positional_text", None)
    file_path = getattr(args, "file_path", None)
    use_stdin = bool(getattr(args, "stdin", False)) or file_path == "-"

    if not use_stdin and not file_path and text is None and positional_text is None:
        msg = "Error: provide --text, --file <path>, --stdin, or positional text when saving a prompt."
        if getattr(args, "json_output", False):
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(msg)
        return 1

    if use_stdin:
        content = sys.stdin.read().lstrip("\ufeff")
    elif file_path:
        src = Path(file_path)
        if not src.is_file():
            msg = f"Error: file not found: {file_path}"
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg)
            return 1
        content = src.read_text(encoding="utf-8-sig")
    elif text is not None:
        content = str(text)
    else:
        content = str(positional_text)

    vault = _build_vault(args)
    entry = vault.save(
        args.name,
        content,
        scope=getattr(args, "scope", "repo"),
        summary=getattr(args, "summary", "") or "",
        normalize_auto_invoke=not bool(getattr(args, "raw", False)),
    )
    if getattr(args, "json_output", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "prompt": entry.to_dict(),
                    "auto_invoke_normalized_count": entry.auto_invoke_normalized_count,
                    "auto_invoke_commands": list(entry.auto_invoke_commands),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        tok = format_token_estimate(entry.tokens)
        suffix = ""
        if entry.auto_invoke_normalized_count > 0:
            cmds = ", ".join(entry.auto_invoke_commands)
            suffix = (
                f" — auto-invoked {entry.auto_invoke_normalized_count} "
                f"slash command(s): {cmds}"
            )
        print(f"Saved prompt '{entry.name}' [{entry.scope}] ({tok}) -> {entry.path}{suffix}")
    return 0


def _cmd_show(args: Any) -> int:
    vault = _build_vault(args)
    entry = vault.get(args.name)
    if entry is None:
        suggestions = vault.suggest(args.name)
        if getattr(args, "json_output", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"Prompt '{args.name}' not found.",
                        "name": args.name,
                        "suggestions": suggestions,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            if suggestions:
                print(
                    f"Prompt '{args.name}' not found. Did you mean: {', '.join(suggestions)}?"
                )
            else:
                print(f"Prompt '{args.name}' not found.")
        return 1

    if getattr(args, "json_output", False):
        print(json.dumps(entry.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(entry.content)
    return 0


def _cmd_delete(args: Any) -> int:
    vault = _build_vault(args)
    scope = getattr(args, "scope", "repo")
    deleted = vault.delete(args.name, scope=scope)
    if getattr(args, "json_output", False):
        print(
            json.dumps(
                {"ok": deleted, "name": args.name, "scope": scope, "deleted": deleted},
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        if deleted:
            print(f"Deleted prompt '{args.name}' from scope '{scope}'.")
        else:
            print(f"Prompt '{args.name}' not found in scope '{scope}'.")
    return 0 if deleted else 1


def _cmd_import(args: Any) -> int:
    vault = _build_vault(args)
    report = vault.import_folder(
        args.folder,
        scope=getattr(args, "scope", "repo"),
        overwrite=bool(getattr(args, "overwrite", False)),
        normalize_auto_invoke=not bool(getattr(args, "raw", False)),
    )
    if getattr(args, "json_output", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "scope": report.scope,
                    "imported": list(report.imported),
                    "skipped": list(report.skipped),
                    "total_tokens": report.total_tokens,
                    "token_estimate": format_token_estimate(report.total_tokens),
                    "auto_invoke_normalized_count": report.auto_invoke_normalized_count,
                    "auto_invoke_commands": list(report.auto_invoke_commands),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        tok = format_token_estimate(report.total_tokens)
        suffix = ""
        if report.auto_invoke_normalized_count > 0:
            cmds = ", ".join(report.auto_invoke_commands)
            suffix = (
                f" — auto-invoked {report.auto_invoke_normalized_count} "
                f"slash command(s): {cmds}"
            )
        print(
            f"Imported {len(report.imported)} prompt(s) into '{report.scope}' "
            f"(skipped {len(report.skipped)}, {tok}).{suffix}"
        )
    return 0


def _cmd_resolve(args: Any) -> int:
    vault = _build_vault(args)
    res = vault.resolve_text(args.text)
    if getattr(args, "json_output", False):
        resolved_items = [
            item.to_dict() if hasattr(item, "to_dict") else item for item in res.resolved
        ]
        print(
            json.dumps(
                {
                    "original_text": res.original_text,
                    "expanded_text": res.expanded_text,
                    "resolved": resolved_items,
                    "missing": list(res.missing),
                    "total_tokens": res.total_tokens,
                    "token_estimate": format_token_estimate(res.total_tokens),
                    "receipt": res.receipt,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        if res.receipt:
            print(res.receipt)
        print(res.expanded_text)
    return 0


def _resolve_pcp_anchor_path(
    repo_root: Path,
    scope: str,
    conversation_id: str | None,
) -> tuple[Path | None, str | None, str | None]:
    """Return ``(anchor_path, resolved_cid, error_message)``."""
    if scope == "repo":
        return repo_root / ".ops" / "pcp_anchor.json", None, None

    cid = (conversation_id or os.environ.get("FRACTALPUS_CONVERSATION_ID") or "").strip()
    if not cid:
        return (
            None,
            None,
            "Error: --conversation-id (or FRACTALPUS_CONVERSATION_ID) is required for conversation scope.",
        )
    return repo_root / ".ops" / "pcp_anchors" / f"{cid}.json", cid, None


def _normalize_prompt_ref(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("@prompt:"):
        cleaned = cleaned[len("@prompt:") :].strip()
    return cleaned or None


def _cmd_pcp(args: Any) -> int:
    action = str(getattr(args, "pcp_action", "show"))
    scope = str(getattr(args, "scope", "repo"))
    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    json_output = bool(getattr(args, "json_output", False))

    anchor_path, cid, err = _resolve_pcp_anchor_path(
        repo_root, scope, getattr(args, "conversation_id", None)
    )
    if err or anchor_path is None:
        if json_output:
            print(json.dumps({"ok": False, "error": err}, indent=2))
        else:
            print(err)
        return 1

    if action == "show":
        anchor = _read_json_file(anchor_path)
        if json_output:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "armed": anchor is not None,
                        "path": str(anchor_path),
                        "anchor": anchor,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            if anchor is None:
                print(f"No PCP anchor configured at {anchor_path}.")
            else:
                status = "paused" if anchor.get("paused") else (
                    "active" if anchor.get("active") else "inactive"
                )
                ref = anchor.get("prompt_ref") or "(inline)"
                print(
                    f"PCP anchor [{anchor.get('scope')}] status={status} "
                    f"prompt_ref={ref} compactions_survived={anchor.get('compactions_survived', 0)}"
                )
        return 0

    if action == "arm":
        prompt_ref = _normalize_prompt_ref(getattr(args, "prompt_ref", None))
        inline_text = str(getattr(args, "inline_text", "") or "")
        if prompt_ref is None and not inline_text.strip():
            msg = "Error: 'pcp arm' requires --prompt <name> and/or --text <inline_text>."
            if json_output:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg)
            return 1

        now = _utc_now_iso()
        anchor_data: dict[str, Any] = {
            "schema_version": 1,
            "scope": scope,
            "conversation_id": cid if scope == "conversation" else None,
            "active": True,
            "paused": False,
            "prompt_ref": prompt_ref,
            "inline_text": inline_text,
            "compactions_survived": 0,
            "armed_at": now,
            "updated_at": now,
            "last_injected_at": None,
        }
        _write_json_lf(anchor_path, anchor_data)
        if json_output:
            print(
                json.dumps(
                    {"ok": True, "path": str(anchor_path), "anchor": anchor_data},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(f"Armed PCP anchor [{scope}] -> {anchor_path}")
        return 0

    if action in ("pause", "resume"):
        anchor = _read_json_file(anchor_path)
        if anchor is None:
            msg = f"Error: no PCP anchor found at {anchor_path}."
            if json_output:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg)
            return 1
        anchor["paused"] = action == "pause"
        if action == "resume":
            anchor["active"] = True
        anchor["updated_at"] = _utc_now_iso()
        _write_json_lf(anchor_path, anchor)
        if json_output:
            print(
                json.dumps(
                    {"ok": True, "path": str(anchor_path), "anchor": anchor},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            verb = "Paused" if action == "pause" else "Resumed"
            print(f"{verb} PCP anchor [{scope}] at {anchor_path}")
        return 0

    if action == "clear":
        existed = anchor_path.is_file()
        if existed:
            anchor_path.unlink(missing_ok=True)
        if json_output:
            print(
                json.dumps(
                    {"ok": True, "cleared": existed, "path": str(anchor_path)},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            if existed:
                print(f"Cleared PCP anchor [{scope}] at {anchor_path}")
            else:
                print(f"No PCP anchor present at {anchor_path}")
        return 0

    return 1


def _cmd_telemetry(args: Any) -> int:
    from fractalpus.prompts.vault_telemetry import (
        collect_vault_telemetry,
        render_vault_telemetry_summary,
    )

    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    raw_global = getattr(args, "global_dir", None)
    global_dir = Path(raw_global).expanduser().resolve() if raw_global else None
    report = collect_vault_telemetry(repo_root=repo_root, global_dir=global_dir)
    if getattr(args, "json_output", False):
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(render_vault_telemetry_summary(report))
    return 0


def _cmd_budget(args: Any) -> int:
    from fractalpus.commands.prompt_audit_cmd import (
        analyze_prompt_assembly,
        format_prompt_assembly_report,
    )

    text = getattr(args, "text", None)
    file_path = getattr(args, "file_path", None)
    use_stdin = bool(getattr(args, "stdin", False)) or file_path == "-"
    json_output = bool(getattr(args, "json_output", False))

    if use_stdin:
        content = sys.stdin.read().lstrip("\ufeff")
    elif file_path:
        src = Path(file_path)
        if not src.is_file():
            msg = f"Error: file not found: {file_path}"
            if json_output:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg)
            return 1
        content = src.read_text(encoding="utf-8-sig")
    elif text is not None:
        content = str(text)
    else:
        msg = "Error: provide --text, --file <path> (or '-'), or --stdin."
        if json_output:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(msg)
        return 1

    report = analyze_prompt_assembly(content)
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_prompt_assembly_report(report))
    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="prompt",
    help="Manage reusable Prompt Vault entries and PCP anchors.",
    register_parser=register_parser,
    handler=cmd_prompt,
    group="prompts",
)
