"""Self-registering CLI command cell: ``fractalpus smartscripts-preflight``.

Fast local timing and integrity preflight for SmartScript manifests and core
``fractalpus.smartscripts`` module imports. Keeps all ``fractalpus.smartscripts``
imports lazy inside handlers to preserve the sterile import gate.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

_DEFAULT_MANIFEST_CANDIDATES: tuple[str, ...] = (
    "fractalpus/smartscripts/library",
    "fractalpus/smartscripts",
    ".ops/smartscripts",
)

_DEFAULT_IMPORT_TARGETS: tuple[str, ...] = (
    "fractalpus.smartscripts",
    "fractalpus.smartscripts.base",
    "fractalpus.smartscripts.runtime",
    "fractalpus.smartscripts.pack_loader",
)

_MANIFEST_SUFFIXES: tuple[str, ...] = (".json", ".toml")


def _safe_duration_ms(start: float, end: float) -> float:
    elapsed_ms = (end - start) * 1000.0
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
        return 0.0
    return round(elapsed_ms, 3)


def _discover_manifest_dirs(repo_root: Path, override_dir: str | None) -> list[Path]:
    if override_dir:
        return [Path(override_dir)]
    found: list[Path] = []
    for rel in _DEFAULT_MANIFEST_CANDIDATES:
        candidate = repo_root / rel
        if candidate.is_dir():
            found.append(candidate)
    return found


def _collect_manifest_files(dirs: list[Path]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in _MANIFEST_SUFFIXES:
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(path)
    return files


def _check_manifest_file(path: Path, repo_root: Path) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        rel_label = str(path.relative_to(repo_root))
    except ValueError:
        rel_label = str(path)

    status = "pass"
    detail = "valid manifest"
    remediation = ""

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return {
            "kind": "manifest",
            "target": rel_label,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": f"unreadable file: {exc}",
            "remediation": f"Verify read permissions and path for {rel_label}.",
        }

    if not raw_bytes.strip():
        return {
            "kind": "manifest",
            "target": rel_label,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": "manifest file is empty",
            "remediation": f"Populate {rel_label} with valid manifest content or remove it.",
        }

    suffix = path.suffix.lower()
    parsed: Any = None
    if suffix == ".json":
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            status = "fail"
            detail = f"invalid JSON: {exc}"
            remediation = f"Fix JSON syntax errors in {rel_label}."
    elif suffix == ".toml":
        if tomllib is None:
            status = "warn"
            detail = "tomllib unavailable on Python < 3.11; skipped TOML parse"
            remediation = "Run on Python 3.11+ to validate TOML manifests."
        else:
            try:
                parsed = tomllib.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                status = "fail"
                detail = f"invalid TOML: {exc}"
                remediation = f"Fix TOML syntax errors in {rel_label}."

    if status == "pass" and isinstance(parsed, dict):
        has_identity = bool(parsed.get("name") or parsed.get("id"))
        if not has_identity:
            status = "warn"
            detail = "parsed successfully, missing 'name' or 'id' key"
            remediation = f"Add a 'name' or 'id' field to {rel_label}."

    return {
        "kind": "manifest",
        "target": rel_label,
        "status": status,
        "duration_ms": _safe_duration_ms(start, time.perf_counter()),
        "detail": detail,
        "remediation": remediation,
    }


def check_manifests(
    repo_root: Path,
    manifests_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Discover and validate SmartScript manifest files under ``repo_root``."""
    dirs = _discover_manifest_dirs(repo_root, manifests_dir)
    if not dirs:
        return [
            {
                "kind": "manifest",
                "target": str(manifests_dir or repo_root),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "no SmartScript manifest directory found",
                "remediation": "Pass --manifests-dir PATH or add SmartScript manifests.",
            }
        ]

    if manifests_dir and not dirs[0].is_dir():
        return [
            {
                "kind": "manifest",
                "target": str(dirs[0]),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "manifest directory does not exist",
                "remediation": f"Create {dirs[0]} or pass a valid --manifests-dir.",
            }
        ]

    files = _collect_manifest_files(dirs)
    if not files:
        return [
            {
                "kind": "manifest",
                "target": str(dirs[0]),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "no .json or .toml manifest files found",
                "remediation": f"Add SmartScript manifests to {dirs[0]}.",
            }
        ]

    return [_check_manifest_file(path, repo_root) for path in files]


def check_imports(
    targets: tuple[str, ...] = _DEFAULT_IMPORT_TARGETS,
) -> list[dict[str, Any]]:
    """Probe lazy import health and measured load time for target modules."""
    results: list[dict[str, Any]] = []
    for module_name in targets:
        start = time.perf_counter()
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - report any import failure cleanly
            results.append(
                {
                    "kind": "import",
                    "target": module_name,
                    "status": "fail",
                    "duration_ms": _safe_duration_ms(start, time.perf_counter()),
                    "detail": f"{type(exc).__name__}: {exc}",
                    "remediation": f"Fix import error in {module_name}.",
                }
            )
        else:
            results.append(
                {
                    "kind": "import",
                    "target": module_name,
                    "status": "pass",
                    "duration_ms": _safe_duration_ms(start, time.perf_counter()),
                    "detail": "imported cleanly",
                    "remediation": "",
                }
            )
    return results


def _compute_overall_verdict(checks: list[dict[str, Any]]) -> str:
    statuses = {c.get("status") for c in checks}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "pass"


def run_preflight(
    *,
    repo_root: Path | None = None,
    manifests_dir: str | None = None,
    skip_imports: bool = False,
    import_targets: tuple[str, ...] = _DEFAULT_IMPORT_TARGETS,
) -> dict[str, Any]:
    """Run SmartScripts preflight checks and return a structured report."""
    root = (repo_root or Path.cwd()).resolve()
    total_start = time.perf_counter()

    manifest_checks = check_manifests(root, manifests_dir=manifests_dir)
    import_checks = [] if skip_imports else check_imports(targets=import_targets)
    checks = [*manifest_checks, *import_checks]

    verdict = _compute_overall_verdict(checks)
    total_duration_ms = _safe_duration_ms(total_start, time.perf_counter())

    return {
        "schema_version": "1.0",
        "command": "smartscripts-preflight",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(root),
        "verdict": verdict,
        "skip_imports": bool(skip_imports),
        "total_duration_ms": total_duration_ms,
        "manifest_count": len(manifest_checks),
        "import_count": len(import_checks),
        "counts": {
            "pass": sum(1 for c in checks if c["status"] == "pass"),
            "warn": sum(1 for c in checks if c["status"] == "warn"),
            "fail": sum(1 for c in checks if c["status"] == "fail"),
        },
        "checks": checks,
    }


def _format_human(report: dict[str, Any]) -> str:
    verdict = str(report["verdict"]).upper()
    lines = [
        (
            f"smartscripts-preflight: {verdict} "
            f"({report['total_duration_ms']:.3f} ms)"
        ),
        (
            f"manifests={report['manifest_count']} imports={report['import_count']} "
            f"pass={report['counts']['pass']} warn={report['counts']['warn']} "
            f"fail={report['counts']['fail']}"
        ),
    ]
    remediations: list[str] = []
    for check in report["checks"]:
        st = str(check["status"]).upper()
        lines.append(
            f"  [{st}] {check['kind']}:{check['target']} "
            f"({check['duration_ms']:.3f} ms) - {check['detail']}"
        )
        rem = str(check.get("remediation") or "").strip()
        if rem and check["status"] in {"warn", "fail"}:
            remediations.append(f"  - {rem}")
    if remediations:
        lines.append("Remediation:")
        lines.extend(remediations)
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smartscripts-preflight`` CLI subcommand."""
    parser = subparsers.add_parser(
        "smartscripts-preflight",
        help="Run fast local timing and integrity preflight checks for SmartScripts.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional override repository root directory (defaults to cwd).",
    )
    parser.add_argument(
        "--manifests-dir",
        default=None,
        help="Optional override directory to scan for SmartScript manifests.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warn verdicts as exit code 1.",
    )
    parser.add_argument(
        "--skip-imports",
        action="store_true",
        help="Skip lazy import health probes.",
    )
    parser.set_defaults(func=cmd_smartscripts_preflight)
    return parser


def cmd_smartscripts_preflight(args: argparse.Namespace) -> int:
    """Execute ``fractalpus smartscripts-preflight``."""
    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    report = run_preflight(
        repo_root=repo_root,
        manifests_dir=args.manifests_dir,
        skip_imports=bool(args.skip_imports),
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_human(report))

    verdict = report["verdict"]
    if verdict == "fail":
        return 1
    if verdict == "warn" and args.strict:
        return 1
    return 0


COMMAND_SPEC = CommandSpec(
    name="smartscripts-preflight",
    help="Run fast local timing and integrity preflight checks for SmartScripts.",
    register_parser=register_parser,
    handler=cmd_smartscripts_preflight,
    group="smartscripts",
)
