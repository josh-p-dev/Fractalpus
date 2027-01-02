"""CLI for deterministic Blood registry validation and additive 3-way reconciliation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Literal, cast

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path = [str(_REPO_ROOT), *sys.path]

from fractalpus.merge_train_cells.blood_registry_reconciler import (
    RegistryKind,
    RegistryReconcileError,
    reconcile_registry,
    validate_registry,
)

KindArg = RegistryKind | Literal["auto"]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate or deterministically reconcile Blood workspace/package registries.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="Validate one or more Blood registry files.",
    )
    mode.add_argument(
        "--reconcile",
        action="store_true",
        help="Perform deterministic additive 3-way reconciliation.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Registry file path(s) to validate when using --check.",
    )
    parser.add_argument("--base", type=Path, help="Base version file for --reconcile.")
    parser.add_argument("--ours", type=Path, help="Ours version file for --reconcile.")
    parser.add_argument("--theirs", type=Path, help="Theirs version file for --reconcile.")
    parser.add_argument(
        "--out",
        type=Path,
        help="Optional output path for --reconcile (prints content when omitted without --json).",
    )
    parser.add_argument(
        "--kind",
        choices=("auto", "workspace", "package"),
        default="auto",
        help="Registry kind override (default: auto).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    return parser


def _emit_error(payload: dict[str, object], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        reason = payload.get("reason_code", "error")
        message = payload.get("message", "Unknown error")
        print(f"[{reason}] {message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    kind = cast(KindArg, args.kind)

    try:
        if args.check:
            if not args.paths:
                return _emit_error(
                    {"ok": False, "reason_code": "missing_paths", "message": "--check requires at least one file path"},
                    args.json,
                )
            results: list[dict[str, object]] = []
            for raw_path in args.paths:
                target = Path(raw_path)
                if not target.is_file():
                    return _emit_error(
                        {
                            "ok": False,
                            "reason_code": "file_not_found",
                            "message": f"Registry file not found: {target}",
                            "details": {"path": str(target)},
                        },
                        args.json,
                    )
                res = validate_registry(
                    target.read_text(encoding="utf-8"),
                    kind=kind,
                    path=target,
                    label=str(target),
                )
                results.append({"path": str(target), **res.to_dict()})
            if args.json:
                print(json.dumps({"ok": True, "results": results}, sort_keys=True))
            else:
                for item in results:
                    print(f"OK {item['path']} ({item['kind']}, entries={item['entry_count']})")
            return 0

        if not (args.base and args.ours and args.theirs):
            return _emit_error(
                {
                    "ok": False,
                    "reason_code": "missing_reconcile_inputs",
                    "message": "--reconcile requires --base, --ours, and --theirs",
                },
                args.json,
            )
        for label, file_path in (("base", args.base), ("ours", args.ours), ("theirs", args.theirs)):
            if not file_path.is_file():
                return _emit_error(
                    {
                        "ok": False,
                        "reason_code": "file_not_found",
                        "message": f"{label} file not found: {file_path}",
                        "details": {"label": label, "path": str(file_path)},
                    },
                    args.json,
                )

        result = reconcile_registry(
            args.base.read_text(encoding="utf-8"),
            args.ours.read_text(encoding="utf-8"),
            args.theirs.read_text(encoding="utf-8"),
            kind=kind,
            path=args.base,
        )
        if args.out is not None:
            args.out.write_text(result.content, encoding="utf-8")

        if args.json:
            payload = result.to_dict()
            if args.out is not None:
                payload["out"] = str(args.out)
            print(json.dumps(payload, sort_keys=True))
        elif args.out is None:
            sys.stdout.write(result.content)
        else:
            print(
                f"RECONCILED {args.out} ({result.kind}, "
                f"base={result.base_count}, added={len(result.added_entries)}, merged={result.merged_count})"
            )
        return 0
    except RegistryReconcileError as exc:
        return _emit_error(exc.to_dict(), args.json)


if __name__ == "__main__":
    raise SystemExit(main())
