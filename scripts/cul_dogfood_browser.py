"""CLI entrypoint for the Fractalpus Ghost Hands browser dogfood gauntlet."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

# Ensure repository root is importable when invoked as a standalone script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.cul.dogfood_browser_swarm import (
    EXIT_CHAOS_BREACH,
    EXIT_DISK_FAIL_CLOSED,
    EXIT_JEV_COST_CAP,
    EXIT_MISSING_PREREQ,
    EXIT_OK,
    EXIT_POLICY_BLOCK,
    EXIT_WORKLOAD_ERROR,
    ChaosBreachError,
    DiskFailClosedError,
    JevCostCapError,
    MissingPrereqError,
    PolicyBlockError,
    run_browser_dogfood_gauntlet,
    run_public_surface_audit,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the browser dogfood CLI."""
    parser = argparse.ArgumentParser(
        prog="cul_dogfood_browser",
        description="Run the Fractalpus Ghost Hands isolated browser dogfood gauntlet.",
    )
    parser.add_argument(
        "--mode",
        default="persistent_profile",
        help="Browser isolation mode (must be 'persistent_profile'; validated at runtime).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help="Optional isolated dogfood browser profile directory.",
    )
    parser.add_argument(
        "--max-tabs",
        type=int,
        default=16,
        help="Maximum number of gauntlet tabs (default: 16).",
    )
    parser.add_argument(
        "--heavy-spa-cap",
        type=int,
        default=8,
        help="Maximum concurrent heavy SPA tabs (default: 8).",
    )
    parser.add_argument(
        "--ax-depth",
        type=int,
        default=8,
        help="Accessibility tree extraction depth limit (default: 8).",
    )
    parser.add_argument(
        "--codec",
        type=str,
        default="jpeg:75",
        help="Capture codec setting; JPEG only, no video (default: jpeg:75).",
    )
    parser.add_argument(
        "--max-bundle-mb",
        type=int,
        default=500,
        help="Maximum artifact bundle size in MiB (default: 500).",
    )
    parser.add_argument(
        "--ttl-hours",
        type=float,
        default=24.0,
        help="Artifact retention TTL in hours (default: 24.0).",
    )
    parser.add_argument(
        "--jev-max-cost-usd",
        type=float,
        default=0.50,
        help="Maximum allowed hosted Jev spend in USD (default: 0.50).",
    )
    parser.add_argument(
        "--artifact-root",
        type=Path,
        default=None,
        help="Directory where run_manifest.json and redacted artifacts are written.",
    )
    parser.add_argument(
        "--audit-public-surface",
        action="store_true",
        help="Also run the public GitHub surface audit after or alongside the gauntlet.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit valid JSON only to stdout.",
    )
    return parser


def _write_run_manifest(artifact_root: Path, manifest: Mapping[str, Any]) -> Path:
    artifact_root.mkdir(parents=True, exist_ok=True)
    manifest_path = artifact_root / "run_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def _emit_error(
    *,
    exit_code: int,
    error_type: str,
    message: str,
    as_json: bool,
) -> int:
    payload = {
        "status": "ERROR",
        "exit_code": exit_code,
        "error_type": error_type,
        "message": message,
    }
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"ERROR ({exit_code}) [{error_type}]: {message}", file=sys.stderr)
    return exit_code


def _format_human_summary(manifest: Mapping[str, Any], manifest_path: Path | None) -> str:
    lines = [
        f"status: {manifest.get('status', 'OK')}",
        f"exit_code: {manifest.get('exit_code', EXIT_OK)}",
        f"mode: {manifest.get('mode', 'persistent_profile')}",
        f"max_tabs: {manifest.get('max_tabs')}",
        f"heavy_spa_cap: {manifest.get('heavy_spa_cap')}",
        f"ax_depth: {manifest.get('ax_depth')}",
        f"codec: {manifest.get('codec')}",
    ]
    if "measured_speedup_x" in manifest:
        lines.append(f"measured_speedup_x: {manifest['measured_speedup_x']}")
    if "lingering_chrome_pids" in manifest:
        lines.append(f"lingering_chrome_pids: {manifest['lingering_chrome_pids']}")
    if manifest_path is not None:
        lines.append(f"run_manifest: {manifest_path}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the browser dogfood gauntlet CLI and return a canonical exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        manifest = dict(
            run_browser_dogfood_gauntlet(
                mode=args.mode,
                profile_dir=args.profile_dir,
                max_tabs=args.max_tabs,
                heavy_spa_cap=args.heavy_spa_cap,
                ax_depth=args.ax_depth,
                codec=args.codec,
                max_bundle_mb=args.max_bundle_mb,
                ttl_hours=args.ttl_hours,
                jev_max_cost_usd=args.jev_max_cost_usd,
                artifact_root=args.artifact_root,
                audit_public_surface=args.audit_public_surface,
            )
        )

        if args.audit_public_surface and "public_surface_audit" not in manifest:
            manifest["public_surface_audit"] = run_public_surface_audit(
                artifact_root=args.artifact_root,
                mode=args.mode,
                max_cost_usd=args.jev_max_cost_usd,
            )

        manifest_path: Path | None = None
        if args.artifact_root is not None:
            manifest_path = _write_run_manifest(args.artifact_root, manifest)
            manifest.setdefault("run_manifest_path", str(manifest_path))

        exit_code = int(manifest.get("exit_code", EXIT_OK))
        if args.as_json:
            print(json.dumps(manifest, indent=2, sort_keys=True))
        else:
            print(_format_human_summary(manifest, manifest_path))
        return exit_code

    except PolicyBlockError as exc:
        return _emit_error(
            exit_code=EXIT_POLICY_BLOCK,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except ValueError as exc:
        return _emit_error(
            exit_code=EXIT_POLICY_BLOCK,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except ChaosBreachError as exc:
        return _emit_error(
            exit_code=EXIT_CHAOS_BREACH,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except DiskFailClosedError as exc:
        return _emit_error(
            exit_code=EXIT_DISK_FAIL_CLOSED,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except MissingPrereqError as exc:
        return _emit_error(
            exit_code=EXIT_MISSING_PREREQ,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except JevCostCapError as exc:
        return _emit_error(
            exit_code=EXIT_JEV_COST_CAP,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )
    except Exception as exc:
        return _emit_error(
            exit_code=EXIT_WORKLOAD_ERROR,
            error_type=type(exc).__name__,
            message=str(exc),
            as_json=args.as_json,
        )


if __name__ == "__main__":
    raise SystemExit(main())
