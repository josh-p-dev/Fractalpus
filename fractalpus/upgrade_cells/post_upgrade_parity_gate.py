"""Post-upgrade parity gate: subpackage __init__.py audit, isolated multi-Python imports, and SHA-384 manifest check."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.multi_python_parity_verifier import (
    MultiPythonParityReport,
    PythonInterpreterProbe,
    verify_multi_python_parity,
)

SCHEMA_VERSION = "fractalpus.post_upgrade_parity_gate.v1"

VIOLATION_MISSING_INIT = "missing_subpackage_init"
VIOLATION_PACKAGE_ROOT_MISSING = "package_root_missing"
VIOLATION_IMPORT_FAILED = "isolated_import_failed"
VIOLATION_MANIFEST_MISSING = "manifest_missing"
VIOLATION_MANIFEST_MALFORMED = "manifest_malformed"
VIOLATION_MANIFEST_PATH_TRAVERSAL = "manifest_path_traversal"
VIOLATION_MANIFEST_INVALID_DIGEST = "manifest_invalid_digest"
VIOLATION_MANIFEST_FILE_MISSING = "manifest_artifact_missing"
VIOLATION_MANIFEST_DIGEST_MISMATCH = "manifest_sha384_mismatch"

_HASH_CHUNK_BYTES = 1024 * 1024
_SHA384_HEX_RE = re.compile(r"^[0-9a-fA-F]{96}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CANDIDATE_PYTHON_NAMES: tuple[str, ...] = (
    "python",
    "python3",
    "python3.10",
    "python3.11",
    "python3.12",
    "python3.13",
    "python3.14",
)


def _should_skip_dir(name: str) -> bool:
    return (
        name == "__pycache__"
        or name.startswith(".")
        or name.endswith((".egg-info", ".dist-info"))
    )


def _normalize_sha384_hex(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if val.lower().startswith("sha384:"):
        val = val[7:].strip()
    return val.lower() if _SHA384_HEX_RE.match(val) else ""


def _is_traversal_path(raw_path: str) -> bool:
    if not raw_path or "\x00" in raw_path:
        return True
    normalized = raw_path.replace("\\", "/")
    if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized):
        return True
    return any(part == ".." for part in PurePosixPath(normalized).parts)


def check_subpackage_init_parity(package_root: Path | str) -> list[str]:
    """Return sorted relative POSIX paths of subdirs containing ``.py`` files without ``__init__.py``."""
    root = Path(package_root)
    if not root.is_dir():
        return []
    missing: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _should_skip_dir(d))
        current = Path(dirpath)
        if current == root:
            continue
        has_py = any(fname.endswith(".py") for fname in filenames)
        if has_py and "__init__.py" not in filenames:
            missing.append(current.relative_to(root).as_posix())
    missing.sort()
    return missing


def discover_host_pythons(extra_executables: Sequence[str] | None = None) -> list[str]:
    """Discover distinct existing Python interpreters on the host without artificial caps."""
    candidates: list[str] = [sys.executable]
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
        key = os.path.normcase(os.path.realpath(exe))
        if key not in seen_keys:
            seen_keys.add(key)
            discovered.append(str(path_obj))
    return discovered


def compute_file_sha384(path: Path | str) -> str:
    """Stream-hash *path* in 1 MiB chunks using SHA-384 and return lowercase 96-char hex digest."""
    hasher = hashlib.sha384()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def check_isolated_multi_python_imports(
    package_name: str,
    *,
    subpackages: Sequence[str] | None = None,
    python_executables: Sequence[str] | None = None,
    sys_path_entries: Sequence[Path | str] | None = None,
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """Import *package_name* and *subpackages* in isolated ``-I -B`` subprocesses."""
    executables = list(python_executables) if python_executables is not None else [sys.executable]
    modules: list[str] = []
    for mod in [package_name, *(subpackages or ())]:
        cleaned = str(mod or "").strip()
        if cleaned and cleaned not in modules:
            modules.append(cleaned)

    payload = json.dumps(
        {
            "sys_path_entries": [str(entry) for entry in (sys_path_entries or ())],
            "modules": modules,
        }
    )
    probe_code = (
        "import importlib, json, sys\n"
        "cfg = json.loads(sys.argv[1])\n"
        "for entry in reversed(cfg['sys_path_entries']):\n"
        "    sys.path.insert(0, entry)\n"
        "imported = []\n"
        "for mod in cfg['modules']:\n"
        "    importlib.import_module(mod)\n"
        "    imported.append(mod)\n"
        "print(json.dumps(imported))\n"
    )
    kwargs = windows_silent_subprocess_kwargs()
    temp_cwd = tempfile.gettempdir()
    results: list[dict[str, Any]] = []

    for py in executables:
        py_str = str(py)
        try:
            proc = subprocess.run(
                [py_str, "-I", "-B", "-c", probe_code, payload],
                cwd=temp_cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                check=False,
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "python": py_str,
                    "ok": False,
                    "returncode": -1,
                    "error": f"{type(exc).__name__}: {exc}",
                    "imported_modules": [],
                }
            )
            continue

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:500]
            results.append(
                {
                    "python": py_str,
                    "ok": False,
                    "returncode": int(proc.returncode),
                    "error": err,
                    "imported_modules": [],
                }
            )
            continue

        imported: list[str] = []
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        if lines:
            try:
                parsed = json.loads(lines[-1])
                if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
                    imported = parsed
            except ValueError:
                imported = []
        results.append(
            {
                "python": py_str,
                "ok": True,
                "returncode": 0,
                "error": "",
                "imported_modules": imported,
            }
        )
    return results


def _manifest_error(path: str, reason: str) -> dict[str, Any]:
    return {
        "path": path,
        "reason": reason,
        "expected": "",
        "actual": "",
    }


def load_sha384_manifest(
    manifest: Path | str | Mapping[str, str],
) -> tuple[dict[str, str] | None, list[dict[str, Any]]]:
    """Load a SHA-384 artifact manifest from a mapping, JSON file, or line-based sums file."""
    if isinstance(manifest, Mapping):
        entries: dict[str, str] = {}
        for k, v in manifest.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return None, [_manifest_error(str(k), VIOLATION_MANIFEST_MALFORMED)]
            entries[k] = v
        return entries, []

    manifest_path = Path(manifest)
    manifest_label = str(manifest)
    if not manifest_path.is_file():
        return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MISSING)]

    try:
        raw_text = manifest_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]

    stripped = raw_text.lstrip()
    if manifest_path.suffix.lower() == ".json" or stripped.startswith("{"):
        try:
            data = json.loads(raw_text)
        except ValueError:
            return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]
        if not isinstance(data, dict):
            return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]
        source_map: Any = data
        if "artifacts" in data and isinstance(data["artifacts"], dict):
            source_map = data["artifacts"]
        elif "files" in data and isinstance(data["files"], dict):
            source_map = data["files"]
        entries = {}
        for k, v in source_map.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]
            entries[k] = v
        return entries, []

    entries = {}
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]
        digest_part = parts[0].strip()
        path_part = parts[1].strip()
        if path_part.startswith("*"):
            path_part = path_part[1:].strip()
        if not path_part:
            return None, [_manifest_error(manifest_label, VIOLATION_MANIFEST_MALFORMED)]
        entries[path_part] = digest_part
    return entries, []


def check_sha384_manifest(
    artifact_root: Path | str,
    manifest: Path | str | Mapping[str, str],
) -> list[dict[str, Any]]:
    """Verify artifacts under *artifact_root* against a SHA-384 *manifest*."""
    entries, load_errors = load_sha384_manifest(manifest)
    if entries is None:
        return load_errors

    root_resolved = Path(artifact_root).resolve()
    mismatches: list[dict[str, Any]] = []

    for raw_rel, raw_digest in sorted(entries.items()):
        rel_str = str(raw_rel)
        if _is_traversal_path(rel_str):
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_PATH_TRAVERSAL,
                    "expected": str(raw_digest),
                    "actual": "",
                }
            )
            continue

        rel_posix = rel_str.replace("\\", "/")
        target = (root_resolved / rel_posix).resolve()
        if target != root_resolved and not target.is_relative_to(root_resolved):
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_PATH_TRAVERSAL,
                    "expected": str(raw_digest),
                    "actual": "",
                }
            )
            continue

        expected_hex = _normalize_sha384_hex(raw_digest)
        if not expected_hex:
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_INVALID_DIGEST,
                    "expected": str(raw_digest),
                    "actual": "",
                }
            )
            continue

        if not target.is_file():
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_FILE_MISSING,
                    "expected": expected_hex,
                    "actual": "",
                }
            )
            continue

        try:
            actual_hex = compute_file_sha384(target)
        except OSError:
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_FILE_MISSING,
                    "expected": expected_hex,
                    "actual": "",
                }
            )
            continue

        if not hmac.compare_digest(actual_hex, expected_hex):
            mismatches.append(
                {
                    "path": rel_str,
                    "reason": VIOLATION_MANIFEST_DIGEST_MISMATCH,
                    "expected": expected_hex,
                    "actual": actual_hex,
                }
            )

    return mismatches


def run_post_upgrade_parity_gate(
    package_root: Path | str,
    *,
    package_name: str = "fractalpus",
    subpackages: Sequence[str] | None = None,
    python_executables: Sequence[str] | None = None,
    sys_path_entries: Sequence[Path | str] | None = None,
    manifest: Path | str | Mapping[str, str] | None = None,
    artifact_root: Path | str | None = None,
    enforce_manifest: bool = False,
    verify_parity: bool = False,
    expected_version: str | None = None,
    expected_origin_root: Path | str | None = None,
    require_same_origin: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run the full post-upgrade parity gate and return a structured receipt."""
    pkg_root = Path(package_root)
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    violations: set[str] = set()
    missing_init_dirs: list[str] = []
    import_results: list[dict[str, Any]] = []
    manifest_mismatches: list[dict[str, Any]] = []

    if not pkg_root.exists() or not pkg_root.is_dir():
        violations.add(VIOLATION_PACKAGE_ROOT_MISSING)
        return {
            "schema": SCHEMA_VERSION,
            "passed": False,
            "violation_codes": sorted(violations),
            "missing_init_dirs": missing_init_dirs,
            "import_results": import_results,
            "manifest_mismatches": manifest_mismatches,
            "checked_package_root": str(pkg_root),
            "timestamp_utc": timestamp,
        }

    missing_init_dirs = check_subpackage_init_parity(pkg_root)
    if missing_init_dirs:
        violations.add(VIOLATION_MISSING_INIT)

    import_results = check_isolated_multi_python_imports(
        package_name,
        subpackages=subpackages,
        python_executables=python_executables,
        sys_path_entries=sys_path_entries,
        timeout=timeout,
    )
    if any(not item.get("ok") for item in import_results):
        violations.add(VIOLATION_IMPORT_FAILED)

    if manifest is not None or enforce_manifest:
        if manifest is None:
            violations.add(VIOLATION_MANIFEST_MISSING)
            manifest_mismatches.append(_manifest_error("", VIOLATION_MANIFEST_MISSING))
        else:
            effective_artifact_root = artifact_root if artifact_root is not None else pkg_root
            manifest_mismatches = check_sha384_manifest(effective_artifact_root, manifest)
            for mismatch in manifest_mismatches:
                reason = str(mismatch.get("reason") or "")
                if reason:
                    violations.add(reason)

    multi_python_parity_report: MultiPythonParityReport | None = None
    if (
        verify_parity
        or expected_version is not None
        or expected_origin_root is not None
        or require_same_origin
    ):
        multi_python_parity_report = verify_multi_python_parity(
            package_name,
            required_modules=subpackages,
            expected_version=expected_version,
            python_executables=python_executables,
            sys_path_entries=sys_path_entries,
            expected_origin_root=expected_origin_root,
            require_same_origin=require_same_origin,
            timeout=timeout,
        )
        if not multi_python_parity_report.ok:
            for code in multi_python_parity_report.violation_codes:
                violations.add(code)

    violation_codes = sorted(violations)
    receipt: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "passed": len(violation_codes) == 0,
        "violation_codes": violation_codes,
        "missing_init_dirs": missing_init_dirs,
        "import_results": import_results,
        "manifest_mismatches": manifest_mismatches,
        "checked_package_root": str(pkg_root),
        "timestamp_utc": timestamp,
    }
    if multi_python_parity_report is not None:
        receipt["multi_python_parity"] = multi_python_parity_report.to_dict()
    return receipt


__all__ = [
    "SCHEMA_VERSION",
    "VIOLATION_IMPORT_FAILED",
    "VIOLATION_MANIFEST_DIGEST_MISMATCH",
    "VIOLATION_MANIFEST_FILE_MISSING",
    "VIOLATION_MANIFEST_INVALID_DIGEST",
    "VIOLATION_MANIFEST_MALFORMED",
    "VIOLATION_MANIFEST_MISSING",
    "VIOLATION_MANIFEST_PATH_TRAVERSAL",
    "VIOLATION_MISSING_INIT",
    "VIOLATION_PACKAGE_ROOT_MISSING",
    "MultiPythonParityReport",
    "PythonInterpreterProbe",
    "check_isolated_multi_python_imports",
    "check_sha384_manifest",
    "check_subpackage_init_parity",
    "compute_file_sha384",
    "discover_host_pythons",
    "load_sha384_manifest",
    "run_post_upgrade_parity_gate",
    "verify_multi_python_parity",
]
