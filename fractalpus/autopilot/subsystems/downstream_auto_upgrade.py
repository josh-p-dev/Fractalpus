"""Drop-in autopilot subsystem for opt-in downstream Fractalpus auto-upgrades.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.downstream_auto_upgrade import run_downstream_auto_upgrade


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_call_kwargs(call_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter kwargs against ``run_downstream_auto_upgrade`` signature safely."""
    try:
        sig = inspect.signature(run_downstream_auto_upgrade)
    except (TypeError, ValueError):
        return call_kwargs

    params = sig.parameters.values()
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return call_kwargs

    allowed = {
        p.name
        for p in params
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return {k: v for k, v in call_kwargs.items() if k in allowed}


def run_downstream_auto_upgrade_tick(
    repo_root: Path | str | Mapping[str, Any] | None = None,
    dry_run: bool | Mapping[str, Any] = False,
    *,
    repo_dir: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute one autopilot tick for opt-in downstream auto-upgrade.

    Accepts ``(repo_dir, context)`` from ``AutopilotDaemonSupervisor``,
    positional/keyword ``(repo_root, dry_run)``, or a single context mapping.
    """
    resolved_repo: Path | str | None = repo_dir
    resolved_dry_run = False
    shifts_dir: Path | str | None = None

    if isinstance(repo_root, Mapping):
        if resolved_repo is None:
            resolved_repo = repo_root.get("repo_dir") or repo_root.get("repo_root")
        resolved_dry_run = bool(repo_root.get("dry_run", False))
        if repo_root.get("shifts_dir"):
            shifts_dir = repo_root.get("shifts_dir")
    elif resolved_repo is None and repo_root is not None:
        resolved_repo = repo_root

    if isinstance(dry_run, Mapping):
        if resolved_repo is None:
            resolved_repo = dry_run.get("repo_dir") or dry_run.get("repo_root")
        resolved_dry_run = bool(resolved_dry_run or dry_run.get("dry_run", False))
        if shifts_dir is None and dry_run.get("shifts_dir"):
            shifts_dir = dry_run.get("shifts_dir")
    else:
        resolved_dry_run = bool(resolved_dry_run or dry_run)

    call_kwargs: dict[str, Any] = {
        "repo_root": resolved_repo,
        "dry_run": resolved_dry_run,
        "quiet": True,
        "shifts_dirs": [shifts_dir] if shifts_dir else None,
        **kwargs,
    }
    filtered_kwargs = _build_call_kwargs(call_kwargs)

    try:
        raw_result = run_downstream_auto_upgrade(**filtered_kwargs)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": "error",
            "subsystem": "downstream_auto_upgrade",
            "action": "error",
            "reason": str(exc),
            "skipped_reason": "",
            "error": f"{type(exc).__name__}: {exc}",
            "active_shifts": 0,
            "installed_version": "",
            "latest_version": "",
            "target_ref": "",
            "result": {},
        }

    result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
    raw_status = result.get("status")
    status_str = str(raw_status) if raw_status is not None and str(raw_status) else ""
    ok = status_str not in {"error", "failed"}
    if not status_str:
        status_str = "ok" if ok else "error"

    return {
        "ok": ok,
        "status": status_str,
        "subsystem": "downstream_auto_upgrade",
        "action": str(result.get("action") or ""),
        "reason": str(result.get("reason") or ""),
        "skipped_reason": str(result.get("skipped_reason") or ""),
        "error": str(result.get("error") or ""),
        "active_shifts": _safe_int(result.get("active_shifts"), 0),
        "installed_version": str(result.get("installed_version") or ""),
        "latest_version": str(result.get("latest_version") or ""),
        "target_ref": str(result.get("target_ref") or ""),
        "wheel_sha256_verified": result.get("wheel_sha256_verified") is True,
        "wheel_sha256": str(result.get("wheel_sha256") or ""),
        "verified_wheel_path": str(result.get("verified_wheel_path") or ""),
        "result": result,
    }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": "downstream_auto_upgrade",
    "cadence_sec": 300.0,
    "timeout_sec": 180.0,
    "run": run_downstream_auto_upgrade_tick,
}

__all__ = ["SUBSYSTEM_SPEC", "run_downstream_auto_upgrade_tick"]
