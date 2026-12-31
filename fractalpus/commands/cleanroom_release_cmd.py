"""Cellular CLI command: ``fractalpus cleanroom-release``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_COMMAND_HELP = (
    "Run the cross-OS cleanroom release crucible against a wheel or package root."
)


class _CleanroomReleaseParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _build_parser() -> _CleanroomReleaseParser:
    parser = _CleanroomReleaseParser(
        prog="fractalpus cleanroom-release",
        description=_COMMAND_HELP,
    )
    parser.add_argument(
        "--wheel",
        default=None,
        help="Path to built .whl archive to verify.",
    )
    parser.add_argument(
        "--package-root",
        dest="package_root",
        default=None,
        help="Path to staged package root directory to verify.",
    )
    parser.add_argument(
        "--upgrade-wheel",
        dest="upgrade_wheel",
        default=None,
        help="Optional vN+1 .whl archive to verify zero-drift upgrade convergence from --wheel.",
    )
    parser.add_argument(
        "--profiles",
        default="windows,linux,macos",
        help="Comma-separated target OS profiles (default: windows,linux,macos).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional path to write the JSON receipt atomically.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON receipt to stdout.",
    )
    return parser


def _parse_profiles(raw: str) -> tuple[str, ...]:
    profiles = tuple(p.strip().lower() for p in raw.split(",") if p.strip())
    if not profiles:
        raise ValueError("--profiles must specify at least one target OS profile.")
    return profiles


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
        return
    status = "PASS" if payload.get("ok") is True else "FAIL"
    digest = payload.get("sha256_digest", "")
    print(f"cleanroom-release: status={status} sha256={digest}")


def _dispatch_cleanroom_release(forwarded: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(forwarded)
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2

    if not args.wheel and not args.package_root:
        print(
            "fractalpus cleanroom-release: error: at least one of --wheel or --package-root is required.",
            file=sys.stderr,
        )
        return 2

    if args.upgrade_wheel and not args.wheel:
        print(
            "fractalpus cleanroom-release: error: --upgrade-wheel requires --wheel.",
            file=sys.stderr,
        )
        return 2

    try:
        from fractalpus.release_train.cross_os_cleanroom_release import (
            run_cross_os_cleanroom_crucible,
        )

        profiles = _parse_profiles(args.profiles)
        receipt = run_cross_os_cleanroom_crucible(
            wheel_path=Path(args.wheel) if args.wheel else None,
            package_root=Path(args.package_root) if args.package_root else None,
            upgrade_wheel_path=Path(args.upgrade_wheel) if args.upgrade_wheel else None,
            profiles=profiles,
        )
    except (ValueError, KeyError, OSError, TypeError) as exc:
        print(f"cleanroom-release error: {exc}", file=sys.stderr)
        return 2

    payload = receipt.to_dict()
    if args.out:
        try:
            from fractalpus.release_train.receipts import _atomic_write_json

            _atomic_write_json(Path(args.out), payload)
        except OSError as exc:
            print(f"cleanroom-release failed to write receipt: {exc}", file=sys.stderr)
            return 2

    _emit(payload, bool(args.json))
    return 0 if receipt.ok is True else 1


def cmd_cleanroom_release(args: argparse.Namespace) -> int:
    return _dispatch_cleanroom_release(
        list(getattr(args, "cleanroom_release_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "cleanroom-release",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("cleanroom_release_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_cleanroom_release)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="cleanroom-release",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_cleanroom_release,
    passthrough=True,
    dispatch=_dispatch_cleanroom_release,
    group="ops",
)

__all__ = ["COMMAND_SPEC", "cmd_cleanroom_release", "register_parser"]
