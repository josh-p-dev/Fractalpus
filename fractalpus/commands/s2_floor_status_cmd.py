"""Cellular CLI command: ``fractalpus s2-floor``."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from typing import Any

from fractalpus.cascade.s2_floor_router import (
    compress_tool_log,
    get_s2_floor_status,
    resolve_s2_floor_config,
)
from fractalpus.commands import CommandSpec


def _to_jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    return value


def _load_probe_text(raw: str) -> str:
    candidate = Path(raw)
    try:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return raw


def cmd_s2_floor_status(args: argparse.Namespace) -> int:
    """Display System-2 DeepSeek :floor router status and optional compression probe."""
    repo_root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd()
    config = resolve_s2_floor_config(repo_root=repo_root)
    status = get_s2_floor_status(repo_root=repo_root)

    payload: dict[str, Any] = {
        "repo_root": str(repo_root),
        "config": _to_jsonable(config),
        "status": _to_jsonable(status),
    }

    probe_arg = getattr(args, "probe_compress", None)
    if probe_arg is not None:
        log_text = _load_probe_text(str(probe_arg))
        probe_result = compress_tool_log(
            log_text,
            source="cli_probe",
            repo_root=repo_root,
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        payload["probe_compress"] = _to_jsonable(probe_result)

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(f"s2-floor status ({repo_root}):")
        if isinstance(config, dict):
            model = config.get("model", "")
            provider_sort = config.get("provider_sort", "")
            print(f"  model: {model} | provider_sort: {provider_sort}")
        if isinstance(status, dict):
            for key in ("total_routes", "cache_hits", "total_cost_usd", "total_saved_usd"):
                if key in status:
                    print(f"  {key}: {status[key]}")
        if "probe_compress" in payload:
            print(f"  probe_compress: {json.dumps(payload['probe_compress'])}")
    return 0


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``s2-floor`` CLI subparser."""
    parser = subparsers.add_parser(
        "s2-floor",
        help="Show System-2 DeepSeek :floor router status and run compression probes.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Repository root to inspect (default: cwd).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON.",
    )
    parser.add_argument(
        "--probe-compress",
        type=str,
        default=None,
        help="Raw log text or file path to compress via compress_tool_log.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run --probe-compress without calling a live transport.",
    )
    parser.set_defaults(func=cmd_s2_floor_status)
    return parser


COMMAND_SPEC = CommandSpec(
    name="s2-floor",
    help="Show System-2 DeepSeek :floor router status and run compression probes.",
    register_parser=register_parser,
    handler=cmd_s2_floor_status,
    group="cascade",
)
