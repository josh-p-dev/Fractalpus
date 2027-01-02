"""Lazy MCP tool-group handlers for core organism status, doctor, vitals, and capabilities."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def tool_fractalpus_status(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.status_reader import read_status

    include_telemetry = bool(args.get("include_telemetry", True))
    return read_status(repo_root=repo_root, include_telemetry=include_telemetry)


def tool_fractalpus_doctor(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.doctor import run_doctor

    check = args.get("check")
    strict = bool(args.get("strict", False))
    return run_doctor(
        repo_root=repo_root,
        fix=False,
        dry_run=True,
        strict=strict,
        check=str(check) if check else None,
        verify_live=False,
    )


def tool_fractalpus_capabilities(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.capability_discovery import (
        build_action_time_capability_index,
        get_organ_activation_summary,
    )

    task_context = args.get("task_context")
    max_hints = int(args.get("max_hints", 6))
    index = build_action_time_capability_index(
        repo_root=repo_root,
        task_context=str(task_context) if task_context is not None else None,
        max_hints=max_hints,
    )
    activation = get_organ_activation_summary(repo_root)
    return {
        "repo_root": str(repo_root),
        "capability_index": index,
        "organ_activation": activation,
    }


def tool_fractalpus_vitals(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.vitals import run_vitals

    fast_local_only = bool(args.get("fast_local_only", True))
    include_friction_radar = bool(args.get("include_friction_radar", False))
    return run_vitals(
        repo_root=repo_root,
        fast_local_only=fast_local_only,
        include_friction_radar=include_friction_radar,
    )
