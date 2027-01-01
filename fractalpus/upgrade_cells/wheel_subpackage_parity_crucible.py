"""Wheel-subpackage ``__init__.py`` and isolated ``-I`` import parity crucible.

Pure Python 3.10+ stdlib (zero third-party runtime dependencies).
Walks a Python package tree to verify every directory containing ``.py`` files
(and intermediate ancestor directories up to ``package_root``) declares an
explicit ``__init__.py`` file so wheel packaging never silently drops implicit
namespace subpackages, then optionally imports explicit packages in an isolated
``python -I -B`` subprocess from a neutral temp directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "fractalpus.wheel_subpackage_parity_crucible.v1"

_ISOLATED_IMPORT_SCRIPT = (
    "import importlib, json, sys\n"
    "cfg = json.loads(sys.argv[1])\n"
    "sys.path.insert(0, cfg['sys_path_entry'])\n"
    "failures = []\n"
    "for mod_name in cfg['modules']:\n"
    "    try:\n"
    "        importlib.import_module(mod_name)\n"
    "    except Exception as exc:\n"
    "        failures.append({'module': mod_name, 'error': f'{type(exc).__name__}: {exc}'})\n"
    "print(json.dumps({'failed_imports': failures}))\n"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SubpackageParityReport:
    """Immutable report from a wheel-subpackage ``__init__.py`` parity crucible run."""

    schema: str
    parity_ok: bool
    package_root: str
    checked_packages: tuple[str, ...]
    missing_init_paths: tuple[str, ...]
    failed_imports: tuple[dict[str, str], ...]
    checked_at_utc: str

    @property
    def ok(self) -> bool:
        return self.parity_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "parity_ok": self.parity_ok,
            "ok": self.ok,
            "package_root": self.package_root,
            "checked_packages": list(self.checked_packages),
            "missing_init_paths": list(self.missing_init_paths),
            "failed_imports": [dict(item) for item in self.failed_imports],
            "checked_at_utc": self.checked_at_utc,
        }


def _discover_package_dirs(root: Path) -> list[Path]:
    """Return all package directories under *root* (including *root* if it contains ``.py``).

    Skips ``__pycache__`` and hidden directories (names starting with ``.``).
    Any directory containing at least one ``.py`` file directly, plus every
    intermediate directory between it and *root*, is included.
    """
    required: set[Path] = set()
    root_resolved = root.resolve()

    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = [
            name
            for name in dirnames
            if name != "__pycache__" and not name.startswith(".")
        ]
        current = Path(dirpath)
        has_py = any(fname.endswith(".py") for fname in filenames)
        if not has_py:
            continue
        cursor = current
        while True:
            required.add(cursor)
            if cursor == root_resolved:
                break
            parent = cursor.parent
            if parent == cursor:
                break
            cursor = parent

    return sorted(required)


def _dir_to_module_name(pkg_dir: Path, root_resolved: Path, package_name: str) -> str:
    if pkg_dir == root_resolved:
        return package_name
    rel_parts = pkg_dir.relative_to(root_resolved).parts
    return ".".join((package_name, *rel_parts))


def _run_isolated_import_check(
    *,
    executable: str,
    sys_path_entry: Path,
    modules: list[str],
    timeout: float,
) -> list[dict[str, str]]:
    if not modules:
        return []

    payload = json.dumps(
        {
            "sys_path_entry": str(sys_path_entry),
            "modules": modules,
        }
    )
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            [executable, "-I", "-B", "-c", _ISOLATED_IMPORT_SCRIPT, payload],
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return [
            {
                "module": "<subprocess>",
                "error": f"{type(exc).__name__}: {exc}",
            }
        ]

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:500]
        return [{"module": "<subprocess>", "error": err}]

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return [
            {
                "module": "<subprocess>",
                "error": "Isolated import probe produced no JSON output.",
            }
        ]

    try:
        parsed = json.loads(lines[-1])
    except ValueError as exc:
        return [
            {
                "module": "<subprocess>",
                "error": f"Malformed JSON from isolated import probe: {exc}",
            }
        ]

    if not isinstance(parsed, dict):
        return [
            {
                "module": "<subprocess>",
                "error": "Unexpected non-object JSON payload from isolated import probe.",
            }
        ]

    raw_failures = parsed.get("failed_imports", [])
    if not isinstance(raw_failures, list):
        return [
            {
                "module": "<subprocess>",
                "error": "Malformed failed_imports field in isolated import probe output.",
            }
        ]

    failures: list[dict[str, str]] = []
    for item in raw_failures:
        if isinstance(item, dict):
            failures.append(
                {
                    "module": str(item.get("module") or "<unknown>"),
                    "error": str(item.get("error") or "unknown error"),
                }
            )
    return failures


def run_wheel_subpackage_parity_crucible(
    package_root: Path | str | None = None,
    *,
    package_name: str = "fractalpus",
    verify_isolated_imports: bool = True,
    python_executable: str | None = None,
    timeout: float = 30.0,
) -> SubpackageParityReport:
    """Verify every Python subpackage under *package_root* has an explicit ``__init__.py``."""
    checked_at = _utc_now_iso()
    root_path = (
        Path(package_root).resolve()
        if package_root is not None
        else Path(__file__).resolve().parents[1]
    )

    if not root_path.is_dir():
        return SubpackageParityReport(
            schema=SCHEMA_VERSION,
            parity_ok=False,
            package_root=str(root_path),
            checked_packages=(),
            missing_init_paths=(),
            failed_imports=(
                {
                    "module": package_name,
                    "error": f"Package root directory does not exist: {root_path}",
                },
            ),
            checked_at_utc=checked_at,
        )

    pkg_dirs = _discover_package_dirs(root_path)
    checked_modules: list[str] = []
    explicit_modules: list[str] = []
    missing_inits: list[str] = []

    for pkg_dir in pkg_dirs:
        mod_name = _dir_to_module_name(pkg_dir, root_path, package_name)
        checked_modules.append(mod_name)
        init_file = pkg_dir / "__init__.py"
        if init_file.is_file():
            explicit_modules.append(mod_name)
        else:
            rel = "." if pkg_dir == root_path else pkg_dir.relative_to(root_path).as_posix()
            missing_inits.append(rel)

    failed_imports: list[dict[str, str]] = []
    if verify_isolated_imports and explicit_modules:
        exe = python_executable or sys.executable
        failed_imports = _run_isolated_import_check(
            executable=exe,
            sys_path_entry=root_path.parent,
            modules=explicit_modules,
            timeout=timeout,
        )

    checked_tuple = tuple(sorted(checked_modules))
    missing_tuple = tuple(sorted(missing_inits))
    failed_tuple = tuple(failed_imports)
    parity_ok = (
        len(missing_tuple) == 0
        and len(failed_tuple) == 0
        and len(checked_tuple) > 0
    )

    return SubpackageParityReport(
        schema=SCHEMA_VERSION,
        parity_ok=parity_ok,
        package_root=str(root_path),
        checked_packages=checked_tuple,
        missing_init_paths=missing_tuple,
        failed_imports=failed_tuple,
        checked_at_utc=checked_at,
    )


__all__ = [
    "SCHEMA_VERSION",
    "SubpackageParityReport",
    "run_wheel_subpackage_parity_crucible",
]
