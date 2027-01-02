#!/usr/bin/env python3
"""Run the Fractalpus downstream transfer crucible from the command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if (_REPO_ROOT / "fractalpus").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path = [str(_REPO_ROOT), *sys.path]

from fractalpus.quality.downstream_crucible import (
    SUPPORTED_STACKS,
    run_downstream_transfer_crucible,
)


def _parse_stacks(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _write_outputs(output_dir: str, receipt: Any) -> Path:
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    (target / "receipt.json").write_text(receipt.to_json(), encoding="utf-8")
    (target / "receipt.md").write_text(receipt.to_markdown(), encoding="utf-8")
    return target


def build_parser() -> argparse.ArgumentParser:
    default_stacks = ",".join(SUPPORTED_STACKS)
    parser = argparse.ArgumentParser(
        description="Run the Fractalpus downstream transfer crucible.",
    )
    parser.add_argument(
        "--stacks",
        default=default_stacks,
        help=f"Comma-separated target stacks (default: {default_stacks}).",
    )
    parser.add_argument("--json", action="store_true", help="Emit receipt JSON output.")
    parser.add_argument("--markdown", action="store_true", help="Emit receipt Markdown output.")
    parser.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Directory to write receipt.json and receipt.md.",
    )
    parser.add_argument(
        "--keep-temp",
        dest="keep_temp",
        action="store_true",
        help="Retain temporary workspace directories after execution.",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=None,
        help="Timeout in seconds for crucible execution.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        stacks = _parse_stacks(args.stacks)
        if not stacks:
            raise ValueError("At least one stack must be provided via --stacks.")
        kwargs: dict[str, Any] = {
            "stacks": stacks,
            "keep_temp": bool(args.keep_temp),
        }
        if args.timeout is not None:
            kwargs["timeout_seconds"] = args.timeout
        receipt = run_downstream_transfer_crucible(**kwargs)
        written_dir: Path | None = None
        if args.output_dir:
            written_dir = _write_outputs(str(args.output_dir), receipt)

        if args.json:
            print(receipt.to_json())
        elif args.markdown:
            print(receipt.to_markdown())
        else:
            status = "OK" if receipt.ok else "FAIL"
            line = f"transfer-crucible: {status} (stacks={','.join(stacks)})"
            if written_dir is not None:
                line += f" artifacts={written_dir / 'receipt.json'},{written_dir / 'receipt.md'}"
            print(line)
        return 0 if receipt.ok else 1
    except (ValueError, RuntimeError) as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            sys.stderr.write(f"error: {type(exc).__name__}: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
