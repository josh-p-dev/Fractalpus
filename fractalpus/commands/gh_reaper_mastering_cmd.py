"""Drop-in CLI command cell: ``fractalpus gh-reaper-mastering``.

Self-registers via ``COMMAND_SPEC`` without modifying central CLI files.
Executes hardware-only REAPER orchestral mastering plan verification and
spectral WAV quality verification under Canon Law 1 and the Hard Privacy Rail.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.crucibles.reaper_orchestral_mastering import (
    execute_reaper_mastering_plan,
    verify_master_wav,
    verify_wav_directory,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _to_jsonable(obj: Any) -> Any:
    """Convert dataclasses, Paths, and objects with ``to_dict`` to JSON-safe data."""
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(dataclasses.asdict(obj))
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


def _result_ok(result: Any) -> bool:
    if hasattr(result, "ok"):
        return bool(result.ok)
    if hasattr(result, "passed"):
        return bool(result.passed)
    if hasattr(result, "chain_verified"):
        return bool(result.chain_verified)
    return True


def _emit_error(
    *,
    error_type: str,
    message: str,
    exit_code: int,
    as_json: bool,
) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_type": error_type,
                    "error": message,
                    "exit_code": exit_code,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"ERROR ({error_type}): {message}", file=sys.stderr)
    return exit_code


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-reaper-mastering",
        help="Run Canon Law 1 REAPER orchestral mastering plan & WAV spectral verification.",
    )
    parser.add_argument(
        "--verify-wav",
        default=None,
        help="Verify a single exported master WAV file for spectral and dynamic quality.",
    )
    parser.add_argument(
        "--wav-dir",
        default=None,
        help="Verify all exported WAV files in a directory.",
    )
    parser.add_argument(
        "--dry-run-plan",
        "--plan-only",
        dest="dry_run_plan",
        action="store_true",
        help="Generate and purity-verify the hardware-only REAPER action plan and receipt chain.",
    )
    parser.add_argument(
        "--backend",
        default="win32_sendinput",
        help="OS hardware input backend (default: win32_sendinput).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional output directory inside .ops/captures/ or a private external directory.",
    )
    parser.add_argument(
        "--no-write-receipt",
        action="store_true",
        help="Skip writing the purity receipt file during dry-run plan verification.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_reaper_mastering)
    return parser


def cmd_gh_reaper_mastering(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    verify_wav = getattr(args, "verify_wav", None)
    wav_dir = getattr(args, "wav_dir", None)
    dry_run_plan = bool(getattr(args, "dry_run_plan", False))

    # Default to dry-run-plan when no explicit mode flag is provided.
    if not verify_wav and not wav_dir and not dry_run_plan:
        dry_run_plan = True

    try:
        if verify_wav:
            result = verify_master_wav(verify_wav)
            ok = _result_ok(result)
            payload = _to_jsonable(result)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif ok:
                print(f"OK wav={verify_wav}")
            else:
                print(f"FAIL wav={verify_wav}", file=sys.stderr)
            return 0 if ok else 1

        if wav_dir:
            results = verify_wav_directory(wav_dir)
            all_ok = bool(results) and all(_result_ok(r) for r in results)
            payload = {
                "ok": all_ok,
                "wav_dir": str(wav_dir),
                "count": len(results),
                "results": [_to_jsonable(r) for r in results],
            }
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif all_ok:
                print(f"OK wav_dir={wav_dir} count={len(results)}")
            else:
                print(
                    f"FAIL wav_dir={wav_dir} count={len(results)}",
                    file=sys.stderr,
                )
            return 0 if all_ok else 1

        plan_result = execute_reaper_mastering_plan(
            input_backend=str(getattr(args, "backend", "win32_sendinput")),
            output_dir=getattr(args, "output_dir", None),
            write_receipt=not bool(getattr(args, "no_write_receipt", False)),
        )
        ok = _result_ok(plan_result)
        payload = _to_jsonable(plan_result)
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif ok:
            print(f"OK backend={getattr(args, 'backend', 'win32_sendinput')}")
        else:
            print("FAIL reaper mastering plan purity check", file=sys.stderr)
        return 0 if ok else 1

    except InputPurityViolationError as exc:
        return _emit_error(
            error_type="InputPurityViolationError",
            message=str(exc),
            exit_code=2,
            as_json=as_json,
        )
    except PrivatePathViolationError as exc:
        return _emit_error(
            error_type="PrivatePathViolationError",
            message=str(exc),
            exit_code=2,
            as_json=as_json,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _emit_error(
            error_type=type(exc).__name__,
            message=str(exc),
            exit_code=1,
            as_json=as_json,
        )


COMMAND_SPEC = CommandSpec(
    name="gh-reaper-mastering",
    help="Run Canon Law 1 REAPER orchestral mastering plan & WAV spectral verification.",
    register_parser=register_parser,
    handler=cmd_gh_reaper_mastering,
    group="ghost-hands",
)
