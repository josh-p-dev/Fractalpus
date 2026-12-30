#!/usr/bin/env python3
"""Standalone CLI wrapper for incremental native Blood builds."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any


def _load_incremental_build() -> Callable[..., Any]:
    try:
        from fractalpus.blood_build_cache import incremental_build

        return incremental_build
    except ImportError:
        repo_root = Path(__file__).resolve().parent.parent.parent
        module_path = repo_root / "fractalpus" / "blood_build_cache.py"
        if module_path.is_file():
            module_name = "_fractalpus_blood_build_cache"
            existing = sys.modules.get(module_name)
            if existing is not None:
                return existing.incremental_build
            spec = importlib.util.spec_from_file_location(module_name, module_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = mod
                spec.loader.exec_module(mod)
                return mod.incremental_build
        repo_root_str = str(repo_root)
        if repo_root_str not in sys.path:
            sys.path.insert(0, repo_root_str)
        from fractalpus.blood_build_cache import incremental_build

        return incremental_build


def _load_cellular_registry_helpers() -> tuple[Callable[..., Any], Callable[..., Any], Callable[..., Any]]:
    try:
        from fractalpus.native_cutover.manifest import (
            check_blood_registry_drift,
            discover_blood_crates,
            synthesize_blood_registries,
        )

        return (
            check_blood_registry_drift,
            discover_blood_crates,
            synthesize_blood_registries,
        )
    except ImportError:
        repo_root = Path(__file__).resolve().parent.parent.parent
        module_path = repo_root / "fractalpus" / "native_cutover" / "manifest.py"
        if module_path.is_file():
            module_name = "_fractalpus_native_cutover_manifest"
            existing = sys.modules.get(module_name)
            if existing is not None:
                return (
                    existing.check_blood_registry_drift,
                    existing.discover_blood_crates,
                    existing.synthesize_blood_registries,
                )
            spec = importlib.util.spec_from_file_location(module_name, module_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = mod
                spec.loader.exec_module(mod)
                return (
                    mod.check_blood_registry_drift,
                    mod.discover_blood_crates,
                    mod.synthesize_blood_registries,
                )
        repo_root_str = str(repo_root)
        if repo_root_str not in sys.path:
            sys.path.insert(0, repo_root_str)
        from fractalpus.native_cutover.manifest import (
            check_blood_registry_drift,
            discover_blood_crates,
            synthesize_blood_registries,
        )

        return (
            check_blood_registry_drift,
            discover_blood_crates,
            synthesize_blood_registries,
        )


def _resolve_native_root(workspace_root: Path | None) -> Path:
    if workspace_root is not None:
        candidate = workspace_root / "fractalpus-native"
        return candidate if candidate.is_dir() else workspace_root
    return Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run incremental cached builds for native Blood targets"
    )
    parser.add_argument(
        "targets",
        nargs="*",
        default=None,
        help="Optional target names or paths to build (defaults to all targets)",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Repository or native workspace root directory",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Override incremental build cache directory",
    )
    parser.add_argument(
        "--profile",
        choices=("debug", "release"),
        default="debug",
        help="Build profile (default: debug)",
    )
    parser.add_argument(
        "--flag",
        action="append",
        default=[],
        dest="flags",
        help="Extra compiler flag to include in build/cache key (repeatable)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Inspect cache state without rebuilding targets",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Clear cached entries before evaluating targets",
    )
    parser.add_argument(
        "--sync-registry",
        action="store_true",
        help="Run deterministic Blood crate registry synthesis before building (or standalone with --registry-only)",
    )
    parser.add_argument(
        "--check",
        "--check-registry",
        action="store_true",
        dest="check_registry",
        help="Run build-time Blood registry drift detection and exit non-zero if out of sync",
    )
    parser.add_argument(
        "--registry-only",
        action="store_true",
        help="Run registry sync/check without invoking the Blood compiler",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print machine-readable JSON receipt",
    )
    return parser


def _format_summary(payload: dict[str, Any]) -> str:
    status = "ok" if payload.get("ok") else "failed"
    parts = [f"incremental_build {status}"]
    rebuilt = payload.get("targets_rebuilt")
    skipped = payload.get("targets_skipped")
    if isinstance(rebuilt, list):
        parts.append(f"rebuilt={len(rebuilt)}")
    elif isinstance(rebuilt, int):
        parts.append(f"rebuilt={rebuilt}")
    if isinstance(skipped, list):
        parts.append(f"skipped={len(skipped)}")
    elif isinstance(skipped, int):
        parts.append(f"skipped={skipped}")
    cache_hit = payload.get("cache_hit")
    if isinstance(cache_hit, bool):
        parts.append(f"cache_hit={cache_hit}")
    lines = ["  ".join(parts)]
    errors = payload.get("errors")
    if isinstance(errors, list):
        for err in errors:
            lines.append(f"  error: {err}")
    elif payload.get("error"):
        lines.append(f"  error: {payload['error']}")
    return "\n".join(lines)


def _format_registry_summary(payload: dict[str, Any]) -> str:
    reg = payload.get("cellular_registry") or {}
    in_sync = bool(reg.get("in_sync", payload.get("ok", False)))
    mode = payload.get("mode", "check")
    status = "ok" if payload.get("ok") else "failed"
    parts = [f"cellular_registry {mode} {status}", f"in_sync={in_sync}"]
    drifted = reg.get("drifted_files") or reg.get("out_of_sync") or []
    if isinstance(drifted, list) and drifted:
        parts.append(f"drifted={len(drifted)}")
    lines = ["  ".join(parts)]
    if isinstance(drifted, list):
        for item in drifted:
            lines.append(f"  drift: {item}")
    if payload.get("error"):
        lines.append(f"  error: {payload['error']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    check_blood_registry_drift, _discover_blood_crates, synthesize_blood_registries = (
        _load_cellular_registry_helpers()
    )
    native_root = _resolve_native_root(args.workspace_root)
    if args.sync_registry:
        reg_result = synthesize_blood_registries(native_root, write=True)
    else:
        reg_result = check_blood_registry_drift(native_root)

    if args.registry_only:
        ok = bool(reg_result.in_sync)
        payload: dict[str, Any] = {
            "ok": ok,
            "mode": "sync" if args.sync_registry else "check",
            "cellular_registry": reg_result.to_dict(),
        }
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(_format_registry_summary(payload))
        return 0 if ok else 1

    if args.check_registry and not reg_result.in_sync:
        payload = {
            "ok": False,
            "mode": "check",
            "error": "cellular_registry_drift",
            "cellular_registry": reg_result.to_dict(),
        }
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(_format_registry_summary(payload))
        return 1

    incremental_build = _load_incremental_build()
    receipt = incremental_build(
        workspace_root=args.workspace_root,
        targets=args.targets or None,
        cache_dir=args.cache_dir,
        profile=args.profile,
        flags=tuple(args.flags or ()),
        check_only=args.check_only,
        clean=args.clean,
    )
    payload = receipt.to_dict()
    payload["cellular_registry"] = reg_result.to_dict()
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_summary(payload))
    return 0 if receipt.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
