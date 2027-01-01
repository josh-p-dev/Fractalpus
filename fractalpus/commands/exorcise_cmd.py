"""Cellular CLI command: ``fractalpus exorcise`` (with ``reap`` / ``--reap-cruft`` and passthrough)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autophagy.exorcise_cruft_reaper import reap_cruft
from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module
from fractalpus.commands.recover_intent_cmd import (
    add_scope_flags,
    collect_scoped_files,
    scope_from_args,
)

_SCOPED_FLAG_NAMES: frozenset[str] = frozenset(
    {
        "--path",
        "--subdir",
        "--since",
        "--changed",
        "--diff-only",
        "--timeout-sec",
        "--include-archives",
    }
)


def _has_scoped_flag(tokens: list[str]) -> bool:
    for tok in tokens:
        head = tok.split("=", 1)[0]
        if head in _SCOPED_FLAG_NAMES:
            return True
    return False


def _build_reap_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus exorcise reap", add_help=True)
    parser.add_argument("--dry-run", action="store_true", help="Inspect cruft without mutating disk (default).")
    parser.add_argument("--apply", action="store_true", help="Archive originals and purge/prune non-protected cruft.")
    parser.add_argument("--repo-root", default=".", help="Repository root to scan (default: current directory).")
    parser.add_argument("--archive-dir", default=None, help="Override archive directory for byte-for-byte backups.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON receipt.")
    add_scope_flags(parser)
    return parser


def _dispatch_reap(args_list: list[str]) -> int:
    parser = _build_reap_parser()
    ns = parser.parse_args(args_list)
    repo_root = Path(ns.repo_root).resolve()
    scope = scope_from_args(ns)

    if scope.has_active_scope():
        scope_receipt = collect_scoped_files(repo_root, scope)
        allowed = {p.replace("\\", "/") for p in scope_receipt["files"]}
        if scope_receipt["timed_out"]:
            payload = {
                "ok": True,
                "mode": "scoped_partial",
                "partial": True,
                "timed_out": True,
                "elapsed_sec": scope_receipt["elapsed_sec"],
                "files_scanned": scope_receipt["files_scanned"],
                "files_skipped": scope_receipt["files_skipped"],
                "heartbeats": scope_receipt["heartbeats"],
                "scope": scope_receipt["scope"],
                "candidates": sorted(allowed),
                "purged_files": [],
                "pruned_files": [],
                "skipped_protected": [],
            }
            if ns.as_json:
                print(json.dumps(payload, indent=2))
            else:
                print(
                    f"[exorcise reap] status=PARTIAL timed_out=True "
                    f"scanned={scope_receipt['files_scanned']} skipped={scope_receipt['files_skipped']} "
                    f"elapsed_sec={scope_receipt['elapsed_sec']}"
                )
            return 0

        apply_mode = bool(ns.apply) and not bool(ns.dry_run)
        receipt = reap_cruft(
            repo_root,
            apply=apply_mode,
            archive_dir=Path(ns.archive_dir) if ns.archive_dir else None,
        )
        data = receipt.to_dict()
        raw_candidates = data.get("candidates") or []
        filtered_candidates = [
            c
            for c in raw_candidates
            if str(c.get("path", c) if isinstance(c, dict) else c).replace("\\", "/") in allowed
        ]
        data["candidates"] = filtered_candidates
        data["files_scanned"] = scope_receipt["files_scanned"]
        data["files_skipped"] = scope_receipt["files_skipped"]
        data["partial"] = False
        data["timed_out"] = False
        data["elapsed_sec"] = scope_receipt["elapsed_sec"]
        data["heartbeats"] = scope_receipt["heartbeats"]
        data["scope"] = scope_receipt["scope"]
        if ns.as_json:
            print(json.dumps(data, indent=2))
        else:
            status = "OK" if receipt.ok else "ROLLED_BACK" if receipt.rolled_back else "FAILED"
            print(
                f"[exorcise reap] status={status} mode={receipt.mode} "
                f"candidates={len(filtered_candidates)} scanned={scope_receipt['files_scanned']} "
                f"skipped={scope_receipt['files_skipped']}"
            )
        return 0 if receipt.ok else 1

    apply_mode = bool(ns.apply) and not bool(ns.dry_run)
    receipt = reap_cruft(
        repo_root,
        apply=apply_mode,
        archive_dir=Path(ns.archive_dir) if ns.archive_dir else None,
    )
    if ns.as_json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        status = "OK" if receipt.ok else "ROLLED_BACK" if receipt.rolled_back else "FAILED"
        print(
            f"[exorcise reap] status={status} mode={receipt.mode} "
            f"candidates={len(receipt.candidates)} purged={len(receipt.purged_files)} "
            f"pruned={len(receipt.pruned_files)} protected={len(receipt.skipped_protected)}"
        )
        if receipt.archive_dir:
            print(f"[exorcise reap] archive={receipt.archive_dir}")
        if receipt.error:
            print(f"[exorcise reap] error={receipt.error}")
    return 0 if receipt.ok else 1


def _dispatch_exorcise(forwarded: list[str]) -> int:
    if forwarded and forwarded[0] == "reap":
        return _dispatch_reap(forwarded[1:])
    if "--reap-cruft" in forwarded:
        rest = [tok for tok in forwarded if tok != "--reap-cruft"]
        return _dispatch_reap(rest)
    if _has_scoped_flag(forwarded):
        return _dispatch_reap(forwarded)

    cli = get_cli_module()
    from fractalpus.exorcist import main as exorcist_main

    try:
        return cli._normalize_exit_code(exorcist_main(forwarded))
    except SystemExit as exc:
        return cli._normalize_exit_code(exc.code)


def cmd_exorcise(args: argparse.Namespace) -> int:
    return _dispatch_exorcise(list(getattr(args, "exorcise_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_exorcise = subparsers.add_parser(
        "exorcise",
        add_help=False,
        help="Forward commands verbatim to fractalpus.exorcist.",
    )
    p_exorcise.add_argument("exorcise_args", nargs=argparse.REMAINDER)
    p_exorcise.set_defaults(func=cmd_exorcise)
    return p_exorcise


COMMAND_SPEC = CommandSpec(
    name="exorcise",
    help="Forward commands verbatim to fractalpus.exorcist.",
    register_parser=register_parser,
    handler=cmd_exorcise,
    passthrough=True,
    dispatch=_dispatch_exorcise,
    group="hygiene",
)
