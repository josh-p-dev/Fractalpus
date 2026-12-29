"""Self-registering CLI command cell: ``fractalpus catalog``.

Sterile Import Gate: all internal library imports are kept lazy inside handlers.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from fractalpus.commands import CommandSpec


def _parse_typed_value(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _parse_inputs(pairs: Sequence[str] | None, input_json: str | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if input_json:
        parsed = json.loads(input_json)
        if not isinstance(parsed, dict):
            raise ValueError("--input-json must decode to a JSON object")
        merged.update(parsed)
    for item in pairs or ():
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, val = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        merged[key.strip()] = _parse_typed_value(val)
    return merged


def _emit(payload: Any, *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text)


def _cmd_list(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import discover_library_packs

    packs = discover_library_packs(category=args.category, tag=args.tag)
    lines = [
        f"{p['id']} [{p['category']}] ({p['cost_tier']}) - {p['description']}"
        for p in packs
    ]
    text = "\n".join(lines) if lines else "No SmartScript packs found."
    _emit({"ok": True, "count": len(packs), "packs": packs}, as_json=bool(args.json), text=text)
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import discover_library_packs

    packs = discover_library_packs(query=args.query)
    lines = [
        f"{p['id']} [{p['category']}] - {p['description']}"
        for p in packs
    ]
    text = "\n".join(lines) if lines else f"No SmartScript packs matching {args.query!r}."
    _emit(
        {"ok": True, "query": args.query, "count": len(packs), "packs": packs},
        as_json=bool(args.json),
        text=text,
    )
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import inspect_library_pack

    try:
        spec = inspect_library_pack(args.pack_id)
    except KeyError as exc:
        err = {"ok": False, "error": str(exc)}
        _emit(err, as_json=bool(args.json), text=f"error: {exc}")
        return 1
    text = (
        f"{spec['id']} ({spec['name']}) [{spec['category']}]\n"
        f"Description: {spec['description']}\n"
        f"Entrypoint: {spec.get('entrypoint') or 'none'} (callable={spec['callable_available']})\n"
        f"Example: {spec['example_cli']}"
    )
    _emit({"ok": True, "pack": spec}, as_json=bool(args.json), text=text)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import run_library_pack

    try:
        inputs = _parse_inputs(args.input, args.input_json)
        receipt = run_library_pack(
            args.pack_id,
            repo_root=args.repo_root,
            inputs=inputs,
            dry_run=bool(args.dry_run),
        )
    except (KeyError, ValueError, TypeError, PermissionError, RuntimeError, OSError) as exc:
        err = {"ok": False, "pack_id": args.pack_id, "error": f"{type(exc).__name__}: {exc}"}
        _emit(err, as_json=bool(args.json), text=f"error: {exc}")
        return 1
    _emit(receipt, as_json=bool(args.json), text=receipt.get("markdown") or receipt.get("summary") or "")
    return 0 if receipt.get("ok") else 1


def _cmd_materialize(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import materialize_library_packs

    pack_ids = list(args.pack) if args.pack else None
    result = materialize_library_packs(
        repo_root=args.repo_root,
        pack_ids=pack_ids,
        category=args.category,
    )
    text = (
        f"Materialized {result['materialized_count']} pack(s) into {result['store_dir']} "
        f"(ok={result['ok']})"
    )
    _emit(result, as_json=bool(args.json), text=text)
    return 0 if result.get("ok") else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import doctor_library_packs

    report = doctor_library_packs()
    text = (
        f"catalog doctor: checked={report['checked_count']} "
        f"errors={len(report['errors'])} ok={report['ok']}"
    )
    _emit(report, as_json=bool(args.json), text=text)
    return 0 if report.get("ok") else 1


def cmd_catalog(args: argparse.Namespace) -> int:
    handler = getattr(args, "catalog_handler", None)
    if callable(handler):
        return int(handler(args))
    print("usage: fractalpus catalog {list,search,inspect,run,materialize,doctor}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "catalog",
        help="Discover, inspect, run, materialize, and verify SmartScript library packs.",
    )
    p.set_defaults(func=cmd_catalog)
    sub = p.add_subparsers(dest="catalog_action")

    p_list = sub.add_parser("list", help="List discovered SmartScript packs.")
    p_list.add_argument("--category", default=None, help="Filter by category.")
    p_list.add_argument("--tag", default=None, help="Filter by tag.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(catalog_handler=_cmd_list)

    p_search = sub.add_parser("search", help="Search SmartScript packs by substring query.")
    p_search.add_argument("query", help="Case-insensitive search query.")
    p_search.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_search.set_defaults(catalog_handler=_cmd_search)

    p_inspect = sub.add_parser("inspect", help="Inspect a SmartScript pack.")
    p_inspect.add_argument("pack_id", help="Pack ID to inspect.")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_inspect.set_defaults(catalog_handler=_cmd_inspect)

    p_run = sub.add_parser("run", help="Run a SmartScript pack locally.")
    p_run.add_argument("pack_id", help="Pack ID to run.")
    p_run.add_argument("--repo-root", default=".", help="Target repository root.")
    p_run.add_argument("--input", action="append", default=[], metavar="K=V", help="Input key=value pair.")
    p_run.add_argument("--input-json", default=None, help="JSON object of inputs.")
    p_run.add_argument("--dry-run", action="store_true", help="Preview execution without side effects.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_run.set_defaults(catalog_handler=_cmd_run)

    p_mat = sub.add_parser("materialize", help="Materialize SHA-256-sealed packs into .ops/smartscripts/.")
    p_mat.add_argument("--repo-root", default=".", help="Target repository root.")
    p_mat.add_argument("--category", default=None, help="Filter by category.")
    p_mat.add_argument("--pack", action="append", default=[], help="Specific pack ID (repeatable).")
    p_mat.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_mat.set_defaults(catalog_handler=_cmd_materialize)

    p_doc = sub.add_parser("doctor", help="Validate all SmartScript pack manifests and entrypoints.")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_doc.set_defaults(catalog_handler=_cmd_doctor)

    return p


COMMAND_SPEC = CommandSpec(
    name="catalog",
    help="Discover, inspect, run, materialize, and verify SmartScript library packs.",
    register_parser=register_parser,
    handler=cmd_catalog,
    group="automation",
)
