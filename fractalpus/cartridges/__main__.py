"""CLI entry point for ``python -m fractalpus.cartridges`` / ``fractalpus cartridge``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from .composer import compose_cartridges, import_cartridge, list_cartridges
from .packager import export_cartridge
from .verifier import verify_cartridge

_MERGE_STRATEGIES = ("union", "prefer_imported", "prefer_existing", "prefer_higher_score")


def _split_csv_items(values: Sequence[str] | None) -> tuple[str, ...]:
    items: list[str] = []
    for raw in values or ():
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return tuple(items)


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _emit_error(exc: Exception, *, as_json: bool) -> int:
    if as_json:
        _print_json({"ok": False, "error": str(exc)})
    else:
        print(f"error: {exc}", file=sys.stderr)
    return 1


def _handle_export(args: argparse.Namespace) -> int:
    try:
        cartridge = export_cartridge(
            args.repo,
            args.out,
            name=args.name,
            version=args.version,
            domain_tags=_split_csv_items(args.domain),
            source_stack=_split_csv_items(args.stack),
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(cartridge.to_dict())
    else:
        print(
            f"exported cartridge '{cartridge.cartridge_id}' ({cartridge.version}) "
            f"to {args.out} [sha256={cartridge.bundle_sha256}]"
        )
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    try:
        result = verify_cartridge(args.bundle)
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(result.to_dict())
    elif result.ok:
        print(f"OK: {args.bundle} [sha256={result.bundle_sha256}]")
    else:
        print(f"INVALID: {args.bundle} ({len(result.violations)} violation(s))")
        for violation in result.violations:
            if isinstance(violation, dict):
                code = violation.get("code", "")
                path = violation.get("path", "")
                detail = violation.get("detail", "")
            else:
                code = violation.code
                path = violation.path
                detail = violation.detail
            print(f"  - [{code}] {path}: {detail}")
    return 0 if result.ok else 1


def _handle_import(args: argparse.Namespace) -> int:
    try:
        report = import_cartridge(
            args.bundle,
            args.repo,
            strategy=args.strategy,
            verify_first=True,
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(report.to_dict())
    elif report.ok:
        print(
            f"imported cartridge '{report.cartridge_id}' into {report.target_repo_root} "
            f"[strategy={report.strategy}, overlays=+{report.overlays_added}/~{report.overlays_updated}/={report.overlays_skipped}, "
            f"squads=+{report.squads_added}/~{report.squads_updated}/={report.squads_skipped}, "
            f"smartscripts=+{report.smartscripts_added}/~{report.smartscripts_updated}/={report.smartscripts_skipped}, "
            f"probes=+{report.probes_added}/~{report.probes_updated}/={report.probes_skipped}]"
        )
    else:
        print(f"import failed for {args.bundle} ({len(report.violations)} violation(s))", file=sys.stderr)
        for violation in report.violations:
            print(
                f"  - [{violation.get('code', '')}] {violation.get('path', '')}: {violation.get('detail', '')}",
                file=sys.stderr,
            )
    return 0 if report.ok else 1


def _handle_compose(args: argparse.Namespace) -> int:
    try:
        cartridge = compose_cartridges(
            args.bundles,
            args.out,
            name=args.name,
            version=args.version,
            strategy=args.strategy,
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(cartridge.to_dict())
    else:
        print(
            f"composed {len(args.bundles)} cartridge(s) into '{cartridge.cartridge_id}' "
            f"({cartridge.version}) at {args.out} [sha256={cartridge.bundle_sha256}]"
        )
    return 0


def _handle_list(args: argparse.Namespace) -> int:
    try:
        listing = list_cartridges(repo_root=args.repo, search_dir=args.dir)
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(listing)
    else:
        imported = listing.get("imported", [])
        discovered = listing.get("discovered", [])
        print(f"Imported ({len(imported)}):")
        for item in imported:
            print(f"  - {item.get('cartridge_id', '')} [{item.get('bundle_sha256', '')}]")
        print(f"Discovered ({len(discovered)}):")
        for item in discovered:
            if isinstance(item, dict):
                print(f"  - {item.get('path', item.get('cartridge_id', ''))}")
            else:
                print(f"  - {item}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.cartridges",
        description="Export, verify, import, compose, and list portable domain cartridges.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_export = subparsers.add_parser("export", help="Export a privacy-scrubbed domain cartridge.")
    p_export.add_argument("--repo", required=True, help="Source repository root path.")
    p_export.add_argument("--out", required=True, help="Output cartridge bundle path.")
    p_export.add_argument("--name", default="", help="Optional cartridge display name.")
    p_export.add_argument("--version", default="1.0.0", help="Cartridge semantic version.")
    p_export.add_argument(
        "--domain",
        action="append",
        default=[],
        help="Domain tag (repeatable or comma-separated).",
    )
    p_export.add_argument(
        "--stack",
        action="append",
        default=[],
        help="Source stack item (repeatable or comma-separated).",
    )
    p_export.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_export.set_defaults(func=_handle_export)

    p_verify = subparsers.add_parser("verify", help="Verify a domain cartridge bundle.")
    p_verify.add_argument("bundle", help="Path to the cartridge bundle JSON file.")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(func=_handle_verify)

    p_import = subparsers.add_parser("import", help="Verify and import a domain cartridge into a repo.")
    p_import.add_argument("bundle", help="Path to the cartridge bundle JSON file.")
    p_import.add_argument("--repo", required=True, help="Target repository root path.")
    p_import.add_argument(
        "--strategy",
        choices=_MERGE_STRATEGIES,
        default="union",
        help="Merge strategy for conflicting records.",
    )
    p_import.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_import.set_defaults(func=_handle_import)

    p_compose = subparsers.add_parser("compose", help="Compose multiple cartridges into a single bundle.")
    p_compose.add_argument("bundles", nargs="+", help="Input cartridge bundle paths.")
    p_compose.add_argument("--out", required=True, help="Output composed cartridge bundle path.")
    p_compose.add_argument("--name", default="", help="Optional composed cartridge display name.")
    p_compose.add_argument("--version", default="1.0.0", help="Composed cartridge semantic version.")
    p_compose.add_argument(
        "--strategy",
        choices=_MERGE_STRATEGIES,
        default="prefer_higher_score",
        help="Merge strategy for conflicting records.",
    )
    p_compose.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_compose.set_defaults(func=_handle_compose)

    p_list = subparsers.add_parser("list", help="List imported and discovered domain cartridges.")
    p_list.add_argument("--repo", default=None, help="Optional repository root path.")
    p_list.add_argument("--dir", default=None, help="Optional directory to scan for bundles.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(func=_handle_list)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
