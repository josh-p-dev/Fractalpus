"""Verify every .py-bearing subpackage under fractalpus/ is discovered by setuptools."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from setuptools import find_packages

DEFAULT_EXCLUDE = ("benchmarks*", "tests*")
DEFAULT_INCLUDE = ("fractalpus*",)


def _discover_py_packages(pkg_root: Path) -> set[str]:
    """Return dotted names of every directory under pkg_root containing >=1 .py file."""
    packages: set[str] = set()
    for path in pkg_root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        rel_dir = path.parent.relative_to(pkg_root.parent)
        packages.add(".".join(rel_dir.parts))
    return packages


def check_wheel_packaging(repo_root: Path) -> dict[str, Any]:
    """Compare .py-bearing directories under fractalpus/ against setuptools.find_packages."""
    resolved_root = repo_root.resolve()
    pkg_root = resolved_root / "fractalpus"
    if not pkg_root.is_dir():
        return {
            "ok": False,
            "repo_root": str(resolved_root),
            "package_root": str(pkg_root),
            "expected_count": 0,
            "found_count": 0,
            "missing_packages": [],
            "error": f"Package root directory not found: {pkg_root}",
        }

    expected = _discover_py_packages(pkg_root)
    found = set(
        find_packages(
            where=str(resolved_root),
            include=list(DEFAULT_INCLUDE),
            exclude=list(DEFAULT_EXCLUDE),
        )
    )
    missing = sorted(expected - found)
    return {
        "ok": len(missing) == 0,
        "repo_root": str(resolved_root),
        "package_root": str(pkg_root),
        "expected_count": len(expected),
        "found_count": len(found),
        "missing_packages": missing,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Check that every .py-bearing directory under fractalpus/ is discovered "
            "by setuptools.find_packages()."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root containing fractalpus/ (default: inferred from script location).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit a structured JSON report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    report = check_wheel_packaging(args.repo_root)

    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
    elif report["ok"]:
        print(
            f"OK: all {report['expected_count']} .py-bearing subpackages under "
            f"{report['package_root']} are discovered by setuptools.find_packages() "
            f"(found={report['found_count']})."
        )
    else:
        print(
            f"FAIL: {len(report['missing_packages'])} .py-bearing subpackage(s) under "
            f"{report['package_root']} are NOT discovered by setuptools.find_packages():"
        )
        for pkg in report["missing_packages"]:
            print(f"  - {pkg}")
        print(
            "Action: add a minimal __init__.py (module docstring only) to each missing "
            "package and any missing parent directory so setuptools packages it in the wheel."
        )

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
