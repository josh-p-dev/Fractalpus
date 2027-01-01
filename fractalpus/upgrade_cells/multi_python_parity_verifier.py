"""Cross-OS multi-Python site-packages and isolated ``-I`` import parity verifier.

Pure Python 3.10+ stdlib (zero third-party runtime dependencies).
Probes discovered or caller-supplied Python interpreters in isolated ``-I -B``
mode from a neutral temp working directory to detect split-brain installs,
version drift, missing required modules, failed imports, and origin drift.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.wheel_subpackage_parity_crucible import (
    SubpackageParityReport,
    run_wheel_subpackage_parity_crucible,
)

SCHEMA_VERSION = "fractalpus.multi_python_parity_verifier.v1"

VIOLATION_NO_INTERPRETERS = "no_python_interpreters_found"
VIOLATION_INTERPRETER_MISSING = "python_interpreter_missing"
VIOLATION_IMPORT_FAILED = "isolated_import_failed"
VIOLATION_MISSING_MODULE = "missing_required_module"
VIOLATION_VERSION_MISMATCH = "package_version_mismatch"
VIOLATION_VERSION_DRIFT = "split_brain_version_drift"
VIOLATION_ORIGIN_MISMATCH = "module_origin_mismatch"
VIOLATION_ORIGIN_DRIFT = "module_origin_drift"
VIOLATION_PROBE_ERROR = "interpreter_probe_error"
VIOLATION_WHEEL_SUBPACKAGE_PARITY = "wheel_subpackage_parity_failed"

_CANDIDATE_PYTHON_NAMES: tuple[str, ...] = (
    "python",
    "python3",
    "python3.10",
    "python3.11",
    "python3.12",
    "python3.13",
    "python3.14",
)

_ENV_PYTHON_SUBPATHS: tuple[tuple[str, ...], ...] = (
    ("Scripts", "python.exe"),
    ("bin", "python3"),
    ("bin", "python"),
    ("python.exe",),
)

_PROBE_SCRIPT = (
    "import importlib, importlib.metadata, importlib.util, json, site, sys, sysconfig\n"
    "cfg = json.loads(sys.argv[1])\n"
    "for entry in reversed(cfg['sys_path_entries']):\n"
    "    sys.path.insert(0, entry)\n"
    "site_roots = []\n"
    "seen_roots = set()\n"
    "candidates = []\n"
    "for getter in (site.getsitepackages,):\n"
    "    try:\n"
    "        candidates.extend(getter() or [])\n"
    "    except Exception:\n"
    "        pass\n"
    "try:\n"
    "    user_site = site.getusersitepackages()\n"
    "    if user_site:\n"
    "        candidates.append(user_site)\n"
    "except Exception:\n"
    "    pass\n"
    "try:\n"
    "    paths = sysconfig.get_paths() or {}\n"
    "    for key in ('purelib', 'platlib'):\n"
    "        val = paths.get(key)\n"
    "        if val:\n"
    "            candidates.append(val)\n"
    "except Exception:\n"
    "    pass\n"
    "for root in candidates:\n"
    "    if isinstance(root, str) and root and root not in seen_roots:\n"
    "        seen_roots.add(root)\n"
    "        site_roots.append(root)\n"
    "imported = []\n"
    "missing = []\n"
    "errors = []\n"
    "pkg_mod = None\n"
    "pkg_name = cfg['package_name']\n"
    "for mod_name in cfg['modules']:\n"
    "    try:\n"
    "        loaded = importlib.import_module(mod_name)\n"
    "        imported.append(mod_name)\n"
    "        if mod_name == pkg_name:\n"
    "            pkg_mod = loaded\n"
    "    except ModuleNotFoundError as exc:\n"
    "        missing.append(mod_name)\n"
    "        errors.append(f'{mod_name}: {type(exc).__name__}: {exc}')\n"
    "    except Exception as exc:\n"
    "        errors.append(f'{mod_name}: {type(exc).__name__}: {exc}')\n"
    "pkg_version = ''\n"
    "if pkg_mod is not None:\n"
    "    raw_ver = getattr(pkg_mod, '__version__', '')\n"
    "    if isinstance(raw_ver, str) and raw_ver.strip():\n"
    "        pkg_version = raw_ver.strip()\n"
    "if not pkg_version and pkg_name in imported:\n"
    "    try:\n"
    "        meta_ver = importlib.metadata.version(pkg_name)\n"
    "        if isinstance(meta_ver, str):\n"
    "            pkg_version = meta_ver.strip()\n"
    "    except Exception:\n"
    "        pass\n"
    "module_origin = ''\n"
    "if pkg_mod is not None:\n"
    "    mod_file = getattr(pkg_mod, '__file__', None)\n"
    "    if isinstance(mod_file, str) and mod_file:\n"
    "        module_origin = mod_file\n"
    "    else:\n"
    "        spec = getattr(pkg_mod, '__spec__', None)\n"
    "        if spec is not None:\n"
    "            spec_origin = getattr(spec, 'origin', None)\n"
    "            if isinstance(spec_origin, str) and spec_origin not in ('', 'namespace', 'built-in'):\n"
    "                module_origin = spec_origin\n"
    "            else:\n"
    "                locs = getattr(spec, 'submodule_search_locations', None)\n"
    "                if locs:\n"
    "                    module_origin = str(next(iter(locs)))\n"
    "result = {\n"
    "    'python_version': sys.version.split()[0],\n"
    "    'package_version': pkg_version,\n"
    "    'module_origin': module_origin,\n"
    "    'site_packages_roots': site_roots,\n"
    "    'imported_modules': imported,\n"
    "    'missing_modules': missing,\n"
    "    'errors': errors,\n"
    "}\n"
    "print(json.dumps(result))\n"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _is_within_root(target: Path | str, root: Path | str) -> bool:
    target_norm = Path(os.path.normcase(os.path.realpath(str(target))))
    root_norm = Path(os.path.normcase(os.path.realpath(str(root))))
    return target_norm == root_norm or target_norm.is_relative_to(root_norm)


def _dedupe_modules(package_name: str, required_modules: Sequence[str] | None) -> list[str]:
    modules: list[str] = []
    for raw in [package_name, *(required_modules or ())]:
        cleaned = str(raw or "").strip()
        if cleaned and cleaned not in modules:
            modules.append(cleaned)
    return modules


@dataclass
class PythonInterpreterProbe:
    """Structured parity probe result for a single Python interpreter."""

    interpreter: str
    normalized_key: str
    ok: bool
    returncode: int
    python_version: str = ""
    package_version: str = ""
    module_origin: str = ""
    site_packages_roots: list[str] = field(default_factory=list)
    imported_modules: list[str] = field(default_factory=list)
    error: str = ""
    violation_codes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "interpreter": self.interpreter,
            "normalized_key": self.normalized_key,
            "ok": self.ok,
            "returncode": self.returncode,
            "python_version": self.python_version,
            "package_version": self.package_version,
            "module_origin": self.module_origin,
            "site_packages_roots": list(self.site_packages_roots),
            "imported_modules": list(self.imported_modules),
            "error": self.error,
            "violation_codes": list(self.violation_codes),
        }


@dataclass
class MultiPythonParityReport:
    """Aggregated cross-OS multi-Python site-packages and isolated import parity report."""

    schema: str = SCHEMA_VERSION
    ok: bool = False
    expected_version: str | None = None
    package_name: str = "fractalpus"
    required_modules: list[str] = field(default_factory=list)
    interpreters: list[PythonInterpreterProbe] = field(default_factory=list)
    violations: list[dict[str, Any]] = field(default_factory=list)
    violation_codes: list[str] = field(default_factory=list)
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    wheel_subpackage_report: dict[str, Any] | None = None

    @property
    def parity_ok(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "ok": self.ok,
            "parity_ok": self.parity_ok,
            "expected_version": self.expected_version,
            "package_name": self.package_name,
            "required_modules": list(self.required_modules),
            "interpreters": [probe.to_dict() for probe in self.interpreters],
            "violations": [dict(v) for v in self.violations],
            "violation_codes": list(self.violation_codes),
            "timestamp_utc": self.timestamp_utc,
        }
        if self.wheel_subpackage_report is not None:
            payload["wheel_subpackage_report"] = dict(self.wheel_subpackage_report)
        return payload


def _record_violation(
    probe: PythonInterpreterProbe | None,
    violations: list[dict[str, Any]],
    code_set: set[str],
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> None:
    code_set.add(code)
    entry: dict[str, Any] = {
        "code": code,
        "message": message,
        "interpreter": probe.interpreter if probe is not None else "",
    }
    if details:
        entry.update(details)
    violations.append(entry)
    if probe is not None:
        probe.ok = False
        if code not in probe.violation_codes:
            probe.violation_codes.append(code)
        if not probe.error:
            probe.error = message


def discover_python_interpreters(
    extra_executables: Sequence[str] | None = None,
    *,
    include_current: bool = True,
    include_env: bool = True,
    include_path: bool = True,
) -> list[str]:
    """Discover deduplicated existing Python interpreters across OS without artificial caps."""
    candidates: list[str] = []
    if include_current and sys.executable:
        candidates.append(sys.executable)

    if include_env:
        for env_var in ("VIRTUAL_ENV", "CONDA_PREFIX"):
            raw_root = os.environ.get(env_var, "").strip()
            if not raw_root:
                continue
            env_root = Path(raw_root)
            for parts in _ENV_PYTHON_SUBPATHS:
                candidate = env_root.joinpath(*parts)
                if candidate.is_file():
                    candidates.append(str(candidate))

    if include_path:
        for name in _CANDIDATE_PYTHON_NAMES:
            found = shutil.which(name)
            if found:
                candidates.append(found)

    if extra_executables:
        for raw in extra_executables:
            if isinstance(raw, str) and raw.strip():
                candidates.append(raw.strip())

    discovered: list[str] = []
    seen_keys: set[str] = set()
    for exe in candidates:
        path_obj = Path(exe)
        if not path_obj.is_file():
            continue
        key = _normalize_path_key(path_obj)
        if key not in seen_keys:
            seen_keys.add(key)
            discovered.append(str(path_obj))
    return discovered


def _dedupe_requested_executables(
    python_executables: Sequence[str] | None,
    extra_executables: Sequence[str] | None,
) -> list[str]:
    if python_executables is None:
        return discover_python_interpreters(extra_executables=extra_executables)

    raw_items: list[str] = []
    for seq in (python_executables, extra_executables or ()):
        for item in seq:
            cleaned = str(item or "").strip()
            if cleaned:
                raw_items.append(cleaned)

    deduped: list[str] = []
    seen_keys: set[str] = set()
    for exe in raw_items:
        key = _normalize_path_key(exe)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(exe)
    return deduped


def _probe_single_interpreter(
    executable: str,
    *,
    package_name: str,
    modules: list[str],
    sys_path_entries: Sequence[Path | str] | None,
    timeout: float,
) -> tuple[PythonInterpreterProbe, list[str]]:
    """Run an isolated ``-I -B`` probe against *executable* and return ``(probe, missing_modules)``."""
    norm_key = _normalize_path_key(executable)
    exe_path = Path(executable)
    if not exe_path.is_file():
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=-1,
                error=f"Python interpreter does not exist: {executable}",
                violation_codes=[VIOLATION_INTERPRETER_MISSING],
            ),
            [],
        )

    payload = json.dumps(
        {
            "package_name": package_name,
            "modules": modules,
            "sys_path_entries": [str(entry) for entry in (sys_path_entries or ())],
        }
    )
    kwargs = windows_silent_subprocess_kwargs()
    temp_cwd = tempfile.gettempdir()

    try:
        proc = subprocess.run(
            [str(executable), "-I", "-B", "-c", _PROBE_SCRIPT, payload],
            cwd=temp_cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=-1,
                error=f"{type(exc).__name__}: {exc}",
                violation_codes=[VIOLATION_PROBE_ERROR],
            ),
            [],
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:500]
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=int(proc.returncode),
                error=err,
                violation_codes=[VIOLATION_IMPORT_FAILED],
            ),
            [],
        )

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=0,
                error="Isolated probe produced no JSON output.",
                violation_codes=[VIOLATION_PROBE_ERROR],
            ),
            [],
        )

    try:
        parsed = json.loads(lines[-1])
    except ValueError as exc:
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=0,
                error=f"Malformed JSON from isolated probe: {exc}",
                violation_codes=[VIOLATION_PROBE_ERROR],
            ),
            [],
        )

    if not isinstance(parsed, dict):
        return (
            PythonInterpreterProbe(
                interpreter=str(executable),
                normalized_key=norm_key,
                ok=False,
                returncode=0,
                error="Unexpected non-object JSON payload from isolated probe.",
                violation_codes=[VIOLATION_PROBE_ERROR],
            ),
            [],
        )

    imported = [str(m) for m in parsed.get("imported_modules", []) if isinstance(m, str)]
    missing = [str(m) for m in parsed.get("missing_modules", []) if isinstance(m, str)]
    errors = [str(e) for e in parsed.get("errors", []) if isinstance(e, str)]
    site_roots = [str(r) for r in parsed.get("site_packages_roots", []) if isinstance(r, str)]

    probe = PythonInterpreterProbe(
        interpreter=str(executable),
        normalized_key=norm_key,
        ok=len(errors) == 0 and len(missing) == 0,
        returncode=0,
        python_version=str(parsed.get("python_version") or ""),
        package_version=str(parsed.get("package_version") or ""),
        module_origin=str(parsed.get("module_origin") or ""),
        site_packages_roots=site_roots,
        imported_modules=imported,
        error="; ".join(errors)[:500],
        violation_codes=[],
    )
    return probe, missing


def verify_multi_python_parity(
    package_name: str = "fractalpus",
    *,
    required_modules: Sequence[str] | None = None,
    expected_version: str | None = None,
    python_executables: Sequence[str] | None = None,
    extra_executables: Sequence[str] | None = None,
    sys_path_entries: Sequence[Path | str] | None = None,
    expected_origin_root: Path | str | None = None,
    require_same_origin: bool = False,
    verify_wheel_subpackages: bool = False,
    wheel_package_root: Path | str | None = None,
    timeout: float = 30.0,
) -> MultiPythonParityReport:
    """Verify isolated ``-I`` import, version, and site-packages origin parity across interpreters.

    Fails closed when zero valid interpreters are found, any isolated import fails,
    any required module is missing, versions mismatch ``expected_version`` or drift
    across interpreters, or resolved module origins drift/escape ``expected_origin_root``.
    """
    timestamp = _utc_now_iso()
    modules = _dedupe_modules(package_name, required_modules)
    expected_ver = expected_version.strip() if isinstance(expected_version, str) and expected_version.strip() else None

    executables = _dedupe_requested_executables(python_executables, extra_executables)
    violations: list[dict[str, Any]] = []
    code_set: set[str] = set()

    if not executables:
        _record_violation(
            None,
            violations,
            code_set,
            VIOLATION_NO_INTERPRETERS,
            "Zero Python interpreters found for multi-Python parity verification.",
        )
        return MultiPythonParityReport(
            schema=SCHEMA_VERSION,
            ok=False,
            expected_version=expected_ver,
            package_name=package_name,
            required_modules=modules,
            interpreters=[],
            violations=violations,
            violation_codes=sorted(code_set),
            timestamp_utc=timestamp,
        )

    probes: list[PythonInterpreterProbe] = []
    for exe in executables:
        probe, missing = _probe_single_interpreter(
            exe,
            package_name=package_name,
            modules=modules,
            sys_path_entries=sys_path_entries,
            timeout=timeout,
        )
        probes.append(probe)

        if probe.violation_codes:
            for code in list(probe.violation_codes):
                _record_violation(
                    probe,
                    violations,
                    code_set,
                    code,
                    probe.error or f"Probe failed with {code}",
                )
            continue

        if missing:
            _record_violation(
                probe,
                violations,
                code_set,
                VIOLATION_MISSING_MODULE,
                f"Missing required modules: {', '.join(missing)}",
                details={"missing_modules": missing},
            )
        elif not probe.ok:
            _record_violation(
                probe,
                violations,
                code_set,
                VIOLATION_IMPORT_FAILED,
                probe.error or f"Isolated import failed for {package_name}",
            )

    imported_probes = [p for p in probes if p.returncode == 0 and package_name in p.imported_modules]

    if expected_ver is not None:
        for probe in imported_probes:
            if probe.package_version != expected_ver:
                _record_violation(
                    probe,
                    violations,
                    code_set,
                    VIOLATION_VERSION_MISMATCH,
                    (
                        f"Expected {package_name} version {expected_ver!r}, "
                        f"got {probe.package_version!r}."
                    ),
                    details={
                        "expected_version": expected_ver,
                        "actual_version": probe.package_version,
                    },
                )

    if len(imported_probes) > 1:
        distinct_versions = sorted({p.package_version for p in imported_probes})
        if len(distinct_versions) > 1:
            detail_msg = (
                f"Split-brain {package_name} versions detected across interpreters: "
                f"{', '.join(repr(v) for v in distinct_versions)}"
            )
            for probe in imported_probes:
                _record_violation(
                    probe,
                    violations,
                    code_set,
                    VIOLATION_VERSION_DRIFT,
                    detail_msg,
                    details={"observed_versions": distinct_versions},
                )

    if expected_origin_root is not None:
        root_str = str(expected_origin_root)
        for probe in imported_probes:
            if not probe.module_origin or not _is_within_root(probe.module_origin, root_str):
                _record_violation(
                    probe,
                    violations,
                    code_set,
                    VIOLATION_ORIGIN_MISMATCH,
                    (
                        f"Resolved module origin {probe.module_origin!r} is outside "
                        f"expected root {root_str!r}."
                    ),
                    details={
                        "expected_origin_root": root_str,
                        "actual_origin": probe.module_origin,
                    },
                )

    if require_same_origin and len(imported_probes) > 1:
        distinct_origins = sorted({_normalize_path_key(p.module_origin) if p.module_origin else "" for p in imported_probes})
        if len(distinct_origins) > 1:
            origin_msg = (
                f"Module origin drift detected across interpreters for {package_name}: "
                f"{', '.join(repr(o) for o in distinct_origins)}"
            )
            for probe in imported_probes:
                _record_violation(
                    probe,
                    violations,
                    code_set,
                    VIOLATION_ORIGIN_DRIFT,
                    origin_msg,
                    details={"observed_origins": distinct_origins},
                )

    wheel_report_dict: dict[str, Any] | None = None
    if verify_wheel_subpackages or wheel_package_root is not None:
        subpkg_report: SubpackageParityReport = run_wheel_subpackage_parity_crucible(
            package_root=wheel_package_root,
            package_name=package_name,
            verify_isolated_imports=True,
            python_executable=executables[0] if executables else None,
            timeout=timeout,
        )
        wheel_report_dict = subpkg_report.to_dict()
        if not subpkg_report.parity_ok:
            _record_violation(
                None,
                violations,
                code_set,
                VIOLATION_WHEEL_SUBPACKAGE_PARITY,
                (
                    f"Wheel subpackage parity crucible failed for {package_name}: "
                    f"missing_init={len(subpkg_report.missing_init_paths)}, "
                    f"failed_imports={len(subpkg_report.failed_imports)}"
                ),
                details={
                    "missing_init_paths": list(subpkg_report.missing_init_paths),
                    "failed_imports": list(subpkg_report.failed_imports),
                },
            )

    all_ok = len(violations) == 0 and all(probe.ok for probe in probes)
    return MultiPythonParityReport(
        schema=SCHEMA_VERSION,
        ok=all_ok,
        expected_version=expected_ver,
        package_name=package_name,
        required_modules=modules,
        interpreters=probes,
        violations=violations,
        violation_codes=sorted(code_set),
        timestamp_utc=timestamp,
        wheel_subpackage_report=wheel_report_dict,
    )


__all__ = [
    "SCHEMA_VERSION",
    "VIOLATION_IMPORT_FAILED",
    "VIOLATION_INTERPRETER_MISSING",
    "VIOLATION_MISSING_MODULE",
    "VIOLATION_NO_INTERPRETERS",
    "VIOLATION_ORIGIN_DRIFT",
    "VIOLATION_ORIGIN_MISMATCH",
    "VIOLATION_PROBE_ERROR",
    "VIOLATION_VERSION_DRIFT",
    "VIOLATION_VERSION_MISMATCH",
    "VIOLATION_WHEEL_SUBPACKAGE_PARITY",
    "MultiPythonParityReport",
    "PythonInterpreterProbe",
    "SubpackageParityReport",
    "discover_python_interpreters",
    "run_wheel_subpackage_parity_crucible",
    "verify_multi_python_parity",
]
