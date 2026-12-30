"""Self-registering CLI cell for ``fractalpus transfer-crucible``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.quality.downstream_crucible import run_downstream_transfer_crucible

DEFAULT_STACKS = "python,typescript,rust"


def _parse_stacks(raw: str | None) -> list[str]:
    text = DEFAULT_STACKS if raw is None else str(raw)
    return [part.strip() for part in text.split(",") if part.strip()]


def _write_outputs(output_dir: str, receipt: Any) -> Path:
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    (target / "receipt.json").write_text(receipt.to_json(), encoding="utf-8")
    (target / "receipt.md").write_text(receipt.to_markdown(), encoding="utf-8")
    return target


def _format_summary(receipt: Any, stacks: list[str], output_dir: Path | None) -> str:
    status = "OK" if receipt.ok else "FAIL"
    lines = [
        f"transfer-crucible: {status} (stacks={','.join(stacks)})",
    ]
    if output_dir is not None:
        lines.append(f"artifacts: {output_dir / 'receipt.json'}, {output_dir / 'receipt.md'}")
    return "\n".join(lines)


def cmd_transfer_crucible(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    as_markdown = bool(getattr(args, "markdown", False))
    subcmd = str(getattr(args, "transfer_crucible_command", "run"))
    raw_stacks = getattr(args, "stacks", DEFAULT_STACKS)
    output_dir_arg = getattr(args, "output_dir", None)
    keep_temp = bool(getattr(args, "keep_temp", False))
    timeout_seconds = getattr(args, "timeout", None)

    if subcmd != "run":
        return 2

    try:
        stacks = _parse_stacks(raw_stacks)
        if not stacks:
            raise ValueError("At least one stack must be provided via --stacks.")
        kwargs: dict[str, Any] = {
            "stacks": stacks,
            "keep_temp": keep_temp,
        }
        if timeout_seconds is not None:
            kwargs["timeout_seconds"] = timeout_seconds
        receipt = run_downstream_transfer_crucible(**kwargs)
        written_dir: Path | None = None
        if output_dir_arg:
            written_dir = _write_outputs(str(output_dir_arg), receipt)

        if as_json:
            print(receipt.to_json())
        elif as_markdown:
            print(receipt.to_markdown())
        else:
            print(_format_summary(receipt, stacks, written_dir))
        return 0 if receipt.ok else 1
    except (ValueError, RuntimeError) as exc:
        err_payload = {
            "ok": False,
            "command": f"transfer-crucible {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            sys.stderr.write(f"error (transfer-crucible {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus transfer-crucible`` subparser."""
    skip = set(skip_cmds or ())
    if "transfer-crucible" in skip:
        return

    p_tc = subparsers.add_parser(
        "transfer-crucible",
        help="Run the downstream transfer crucible across target language stacks.",
    )
    tc_sub = p_tc.add_subparsers(dest="transfer_crucible_command", required=True)

    p_run = tc_sub.add_parser(
        "run",
        help="Execute the downstream transfer crucible and emit receipts.",
    )
    p_run.add_argument(
        "--stacks",
        default=DEFAULT_STACKS,
        help="Comma-separated list of target stacks (default: python,typescript,rust).",
    )
    p_run.add_argument(
        "--json",
        action="store_true",
        help="Emit receipt JSON output.",
    )
    p_run.add_argument(
        "--markdown",
        action="store_true",
        help="Emit receipt Markdown output.",
    )
    p_run.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Directory to write receipt.json and receipt.md.",
    )
    p_run.add_argument(
        "--keep-temp",
        dest="keep_temp",
        action="store_true",
        help="Retain temporary workspace directories after execution.",
    )
    p_run.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=None,
        help="Timeout in seconds for crucible execution.",
    )
    p_run.set_defaults(func=cmd_transfer_crucible)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_transfer_crucible",
    "register_parser",
)
