"""Deterministic reconcile facade for the release train package.

Provides non-mutating dry-run reconcile planning and unified execution
entry points while lazily delegating to the legacy FSM implementation
in ``fractalpus._release_train_legacy`` to avoid circular imports.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from .policy import ReleaseTrainPolicy, load_policy
from .runner import (
    generate_changelog,
    get_status,
    plan_release,
    run_release,
    verify_published_release_assets,
)

_LEGACY_MODULE_NAME = "fractalpus._release_train_legacy"
_LEGACY_FILE_PATH = Path(__file__).resolve().parent.parent / "release_train.py"


def _load_legacy_module() -> Any:
    """Lazily retrieve the legacy ``release_train.py`` module without cycles."""
    mod = sys.modules.get(_LEGACY_MODULE_NAME)
    if mod is not None:
        return mod
    if _LEGACY_FILE_PATH.is_file():
        spec = importlib.util.spec_from_file_location(
            _LEGACY_MODULE_NAME,
            _LEGACY_FILE_PATH,
        )
        if spec is not None and spec.loader is not None:
            loaded = importlib.util.module_from_spec(spec)
            sys.modules.setdefault(_LEGACY_MODULE_NAME, loaded)
            spec.loader.exec_module(loaded)
            return loaded
    raise ImportError(
        f"Unable to load legacy release_train module from {_LEGACY_FILE_PATH}"
    )


def _coerce_config(
    legacy: Any,
    config: Any | None,
    *,
    version: str | None,
    base_ref: str,
    repo_root: Path | str | None,
    dist_dir: Path | str | None,
    ops_dir: Path | str | None,
    dry_run: bool,
    draft_notes: bool,
    skip_canary: bool,
    command_timeout: float | None,
) -> Any:
    if config is not None:
        return config
    if not version:
        raise ValueError("Either 'config' or 'version' must be provided.")
    kwargs: dict[str, Any] = {
        "version": version,
        "base_ref": base_ref,
        "repo_root": Path(repo_root) if repo_root is not None else Path("."),
        "dist_dir": Path(dist_dir) if dist_dir is not None else None,
        "ops_dir": Path(ops_dir) if ops_dir is not None else None,
        "dry_run": dry_run,
        "draft_notes": draft_notes,
        "skip_canary": skip_canary,
    }
    if command_timeout is not None:
        kwargs["command_timeout"] = command_timeout
    return legacy.ReleaseTrainConfig(**kwargs)


def build_dry_run_reconcile_plan(
    config: Any | None = None,
    *,
    version: str | None = None,
    base_ref: str = "origin/main",
    repo_root: Path | str | None = None,
    dist_dir: Path | str | None = None,
    ops_dir: Path | str | None = None,
    draft_notes: bool = False,
    skip_canary: bool = False,
    command_timeout: float | None = None,
) -> dict[str, Any]:
    """Return a deterministic, non-mutating dry-run reconcile plan."""
    legacy = _load_legacy_module()
    cfg = _coerce_config(
        legacy,
        config,
        version=version,
        base_ref=base_ref,
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
        dry_run=True,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
        command_timeout=command_timeout,
    )
    plan: dict[str, Any] = legacy.ReleaseTrainController(cfg).dry_run_plan()
    plan.setdefault("mutates_state", False)
    return plan


def reconcile_release_train(
    config: Any | None = None,
    *,
    dry_run: bool = True,
    version: str | None = None,
    base_ref: str = "origin/main",
    repo_root: Path | str | None = None,
    dist_dir: Path | str | None = None,
    ops_dir: Path | str | None = None,
    draft_notes: bool = False,
    skip_canary: bool = False,
    command_timeout: float | None = None,
    runner: Any | None = None,
    gh_runner: Any | None = None,
) -> dict[str, Any]:
    """Reconcile the release train in dry-run (default) or execute mode."""
    if dry_run:
        return build_dry_run_reconcile_plan(
            config,
            version=version,
            base_ref=base_ref,
            repo_root=repo_root,
            dist_dir=dist_dir,
            ops_dir=ops_dir,
            draft_notes=draft_notes,
            skip_canary=skip_canary,
            command_timeout=command_timeout,
        )
    legacy = _load_legacy_module()
    cfg = _coerce_config(
        legacy,
        config,
        version=version,
        base_ref=base_ref,
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
        dry_run=False,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
        command_timeout=command_timeout,
    )
    legacy.validate_semver(cfg.version)
    result = legacy.ReleaseTrainController(
        cfg,
        runner=runner,
        gh_runner=gh_runner,
    ).run()
    return result.to_dict()


__all__ = [
    "ReleaseTrainPolicy",
    "build_dry_run_reconcile_plan",
    "generate_changelog",
    "get_status",
    "load_policy",
    "plan_release",
    "reconcile_release_train",
    "run_release",
    "verify_published_release_assets",
]
