"""Drop-in CLI command cell: ``fractalpus gh-cc0-acquire``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.cc0_browser_acquisition import (
    DEFAULT_CC0_CATALOG_SAMPLES,
    AssetChecksumError,
    CC0ProvenanceError,
    InputPurityViolationError,
    PrivatePathViolationError,
    build_acquisition_plan,
    execute_acquisition_plan,
    load_asset_manifest,
    verify_acquisition_receipt,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE

VALIDATION_EXIT_CODE = 2
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")


def _validate_output_path(raw_output: str) -> Path:
    """Ensure ``--output`` stays strictly inside ``.ops/captures/``."""
    cleaned = raw_output.strip()
    if not cleaned:
        raise PrivatePathViolationError("Output path must not be empty.")
    if cleaned.startswith(("\\\\", "//")) or cleaned.upper().startswith(("\\\\?\\", "\\\\.\\")):
        raise PrivatePathViolationError(f"UNC or device output path is forbidden: {raw_output!r}")
    if ".." in _TRAVERSAL_SPLIT_RE.split(cleaned) or ".." in Path(cleaned).parts:
        raise PrivatePathViolationError(f"Path traversal ('..') is forbidden in output path: {raw_output!r}")

    candidate = Path(cleaned).expanduser()
    resolved = candidate.resolve(strict=False)
    captures_root = (Path.cwd() / ".ops" / "captures").resolve(strict=False)

    norm_cand = Path(os.path.normcase(os.path.normpath(str(resolved))))
    norm_root = Path(os.path.normcase(os.path.normpath(str(captures_root))))
    try:
        norm_cand.relative_to(norm_root)
    except ValueError as exc:
        raise PrivatePathViolationError(
            f"Output path must stay strictly inside '{captures_root}': got '{resolved}'"
        ) from exc

    return resolved


def _parse_asset_filter(raw_assets: str) -> list[str]:
    """Parse ``--assets`` as either a JSON array of asset IDs or comma-separated IDs."""
    text = raw_assets.strip()
    if not text:
        raise CC0ProvenanceError("--assets filter must not be empty.")

    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CC0ProvenanceError(f"Invalid JSON array for --assets: {exc.msg}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise CC0ProvenanceError("--assets JSON value must be a non-empty array of asset IDs.")
        ids: list[str] = []
        for item in parsed:
            if not isinstance(item, str) or not item.strip():
                raise CC0ProvenanceError("--assets JSON array must contain non-empty string asset IDs.")
            ids.append(item.strip())
        return ids

    ids = [part.strip() for part in text.split(",") if part.strip()]
    if not ids:
        raise CC0ProvenanceError("--assets filter must specify at least one asset ID.")
    return ids


def _select_assets(assets: Sequence[Any], raw_assets: str | None) -> list[Any]:
    if raw_assets is None:
        return list(assets)

    requested_ids = _parse_asset_filter(raw_assets)
    by_id = {getattr(asset, "asset_id", ""): asset for asset in assets}
    missing = [asset_id for asset_id in requested_ids if asset_id not in by_id]
    if missing:
        raise CC0ProvenanceError(f"Unknown asset ID(s) in --assets: {', '.join(missing)}")
    return [by_id[asset_id] for asset_id in requested_ids]


def _write_json_output(output_path: Path, payload: dict[str, Any]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _emit_error(exc: Exception, *, exit_code: int, as_json: bool) -> int:
    if as_json:
        payload = {
            "ok": False,
            "exit_code": exit_code,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"FAIL (exit {exit_code}) {type(exc).__name__}: {exc}", file=sys.stderr)
    return exit_code


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-cc0-acquire",
        help="Plan, execute, or verify multi-seat parallel private Chrome CC0 asset acquisition.",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Path to JSON manifest of CC0 assets (defaults to built-in CC0 catalog samples).",
    )
    parser.add_argument(
        "--assets",
        default=None,
        help="Comma-separated asset IDs or JSON array string to filter assets.",
    )
    parser.add_argument(
        "--seats",
        type=int,
        default=None,
        help="Requested parallel Chrome seats (governed strictly by live OS headroom).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write JSON summary/plan output (must be inside .ops/captures/).",
    )
    parser.add_argument(
        "--capture-dir",
        default=None,
        help="Optional capture directory path (enforced inside .ops/captures/).",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="Build and emit the multi-seat acquisition plan without executing.",
    )
    parser.add_argument(
        "--verify-receipt",
        default=None,
        help="Path to an existing cc0_acquisition_receipt.json to verify.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_cc0_acquire)
    return parser


def cmd_gh_cc0_acquire(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        output_path: Path | None = None
        if args.output is not None:
            output_path = _validate_output_path(args.output)

        if args.verify_receipt is not None:
            receipt_path = Path(args.verify_receipt).expanduser()
            verdict = verify_acquisition_receipt(receipt_path)
            ok = bool(verdict.get("ok", True)) if isinstance(verdict, dict) else False
            payload = verdict if isinstance(verdict, dict) else {"ok": ok, "result": verdict}
            if output_path is not None:
                _write_json_output(output_path, payload)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif ok:
                print(f"OK receipt_verified={receipt_path}")
            else:
                reason = payload.get("reason") or payload.get("error") or "invalid receipt"
                print(f"FAIL (exit {VALIDATION_EXIT_CODE}): {reason}", file=sys.stderr)
            return 0 if ok else VALIDATION_EXIT_CODE

        if args.seats is not None and args.seats < 1:
            raise ValueError(f"--seats must be a positive integer, got {args.seats}")

        assets = (
            load_asset_manifest(Path(args.manifest).expanduser())
            if args.manifest is not None
            else list(DEFAULT_CC0_CATALOG_SAMPLES)
        )
        selected_assets = _select_assets(assets, args.assets)

        plan = build_acquisition_plan(
            selected_assets,
            requested_seats=args.seats,
            capture_dir=args.capture_dir,
        )

        if args.plan_only:
            payload = plan.to_dict()
            if output_path is not None:
                _write_json_output(output_path, payload)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(
                    f"PLAN seats={len(plan.seats)} "
                    f"assets={len(plan.assets)} "
                    f"capture_dir={plan.capture_dir}"
                )
            return 0

        receipt = execute_acquisition_plan(plan)
        payload = receipt.to_dict()
        if output_path is not None:
            _write_json_output(output_path, payload)
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"OK seats={len(plan.seats)} "
                f"assets={len(receipt.acquired_assets)} "
                f"receipt_sha256={receipt.receipt_sha256} "
                f"capture_dir={plan.capture_dir}"
            )
        return 0

    except InputPurityViolationError as exc:
        return _emit_error(exc, exit_code=INPUT_PURITY_EXIT_CODE, as_json=as_json)
    except (
        PrivatePathViolationError,
        CC0ProvenanceError,
        AssetChecksumError,
        ValueError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        return _emit_error(exc, exit_code=VALIDATION_EXIT_CODE, as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-cc0-acquire",
    help="Plan, execute, or verify multi-seat parallel private Chrome CC0 asset acquisition.",
    register_parser=register_parser,
    handler=cmd_gh_cc0_acquire,
    group="ghost-hands",
)
