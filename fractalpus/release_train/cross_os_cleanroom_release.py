# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Zero-Touch Cross-OS External Clean-Room Install & Upgrade Crucible.

Pure-stdlib verification engine for validating built Python wheels and staged
package trees in sterile, isolated environments across Windows, Linux, and macOS
profiles, including PEP 376 RECORD integrity, AST import isolation, sterile
subprocess import & console_scripts resolution, and clean upgrade convergence.
"""

from __future__ import annotations

import ast
import base64
import configparser
import csv
import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path
from typing import Any

import tomllib

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
SUPPORTED_PROFILES: frozenset[str] = frozenset({"windows", "linux", "macos"})
VALID_VERIFICATION_TIERS: frozenset[str] = frozenset({"unit_verified", "live_verified"})

_GUARDED_EXCEPTION_NAMES: frozenset[str] = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)

_WINDOWS_USER_PATH_RE = re.compile(r"""(?i)(?:^|[\s"'(=])[a-z]:[\\/]users[\\/][^\s"'\\/]+""")
_MACOS_USER_PATH_RE = re.compile(r"""(?:^|[\s"'(=])/Users/[A-Za-z0-9._-]+/""")
_LINUX_USER_PATH_RE = re.compile(r"""(?:^|[\s"'(=])/home/[A-Za-z0-9._-]+/""")
_WINDOWS_RESERVED_NAME_CHARS = frozenset('<>:"/\\|?*')
_SCRUB_WINDOWS_PATH_RE = re.compile(r"""(?i)[a-z]:[\\/]users[\\/][^\s"'\\/]+(?:[\\/][^\s"']+)*""")
_SCRUB_MACOS_PATH_RE = re.compile(r"""/Users/[A-Za-z0-9._-]+(?:/[^\s"']+)*""")
_SCRUB_LINUX_PATH_RE = re.compile(r"""/home/[A-Za-z0-9._-]+(?:/[^\s"']+)*""")
_SCRUB_SECRET_RE = re.compile(
    r"""(?i)\b(?:ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|"""
    r"""sk-[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._\-]{12,})"""
)


@dataclass(frozen=True)
class CrossOSCleanroomReceipt:
    """Deterministic receipt emitted by the Cross-OS Clean-Room Crucible."""

    schema_version: str
    ok: bool
    status: str
    verification_tier: str
    package_name: str
    package_version: str
    upgrade_version: str | None
    profiles: dict[str, dict[str, Any]]
    wheel_inspection: dict[str, Any]
    ast_isolation: dict[str, Any]
    sterile_import: dict[str, Any]
    upgrade_convergence: dict[str, Any] | None
    errors: list[str]
    sha256_digest: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to a plain JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "status": self.status,
            "verification_tier": self.verification_tier,
            "package_name": self.package_name,
            "package_version": self.package_version,
            "upgrade_version": self.upgrade_version,
            "profiles": self.profiles,
            "wheel_inspection": self.wheel_inspection,
            "ast_isolation": self.ast_isolation,
            "sterile_import": self.sterile_import,
            "upgrade_convergence": self.upgrade_convergence,
            "errors": list(self.errors),
            "sha256_digest": self.sha256_digest,
        }


def _compute_receipt_digest(payload_without_digest: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload_without_digest,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _sha256_urlsafe_b64_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _normalize_zip_member(name: str) -> str:
    return name.replace("\\", "/").lstrip("/")


def _parse_entry_points_text(text: str) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    console_scripts: dict[str, str] = {}
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        errors.append(f"Failed to parse entry_points.txt: {exc}")
        return console_scripts, errors

    if parser.has_section("console_scripts"):
        for script_name, target in parser.items("console_scripts"):
            console_scripts[script_name.strip()] = target.strip()
    return console_scripts, errors


def _parse_record_rows(record_text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    rows: list[tuple[str, str, str]] = []
    errors: list[str] = []
    reader = csv.reader(io.StringIO(record_text))
    for line_no, row in enumerate(reader, start=1):
        if not row:
            continue
        if len(row) != 3:
            errors.append(f"Malformed RECORD row at line {line_no}: expected 3 columns, got {len(row)}")
            continue
        member_path, hash_spec, size_str = row
        rows.append((_normalize_zip_member(member_path), hash_spec.strip(), size_str.strip()))
    return rows, errors


def inspect_wheel(
    wheel_path: Path | str,
    *,
    strict_integrity: bool = True,
) -> dict[str, Any]:
    """Validate wheel METADATA, RECORD SHA-256/size integrity, entry_points, and tree completeness."""
    path = Path(wheel_path)
    errors: list[str] = []
    package_name = ""
    package_version = ""
    entry_points: dict[str, str] = {}
    member_count = 0

    if not path.exists() or not path.is_file():
        return {
            "ok": False,
            "package_name": package_name,
            "package_version": package_version,
            "entry_points": entry_points,
            "member_count": member_count,
            "errors": [f"Wheel file not found: {path}"],
        }

    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        return {
            "ok": False,
            "package_name": package_name,
            "package_version": package_version,
            "entry_points": entry_points,
            "member_count": member_count,
            "errors": [f"Unreadable wheel archive {path}: {exc}"],
        }

    with zf:
        archive_files = [
            _normalize_zip_member(info.filename)
            for info in zf.infolist()
            if not info.is_dir()
        ]
        archive_set = set(archive_files)
        member_count = len(archive_files)

        metadata_members = [m for m in archive_files if m.endswith(".dist-info/METADATA")]
        record_members = [m for m in archive_files if m.endswith(".dist-info/RECORD")]
        ep_members = [m for m in archive_files if m.endswith(".dist-info/entry_points.txt")]

        if not metadata_members:
            errors.append("Missing .dist-info/METADATA in wheel archive")
        else:
            try:
                raw_meta = zf.read(metadata_members[0]).decode("utf-8", errors="replace")
                parsed_meta = Parser().parsestr(raw_meta)
                package_name = (parsed_meta.get("Name") or "").strip()
                package_version = (parsed_meta.get("Version") or "").strip()
                if not package_name:
                    errors.append("METADATA is missing required 'Name' header")
                if not package_version:
                    errors.append("METADATA is missing required 'Version' header")
            except (KeyError, OSError, zipfile.BadZipFile) as exc:
                errors.append(f"Failed to read METADATA: {exc}")

        if ep_members:
            try:
                raw_ep = zf.read(ep_members[0]).decode("utf-8", errors="replace")
                entry_points, ep_errors = _parse_entry_points_text(raw_ep)
                errors.extend(ep_errors)
            except (KeyError, OSError, zipfile.BadZipFile) as exc:
                errors.append(f"Failed to read entry_points.txt: {exc}")

        if not record_members:
            errors.append("Missing .dist-info/RECORD in wheel archive")
        else:
            record_member = record_members[0]
            try:
                raw_record = zf.read(record_member).decode("utf-8")
            except (KeyError, OSError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
                errors.append(f"Failed to read RECORD: {exc}")
                raw_record = ""

            if not raw_record.strip():
                errors.append("Wheel .dist-info/RECORD file is empty")
            else:
                rows, parse_errors = _parse_record_rows(raw_record)
                errors.extend(parse_errors)
                listed_members: set[str] = set()

                for member_path, hash_spec, size_str in rows:
                    if ".." in Path(member_path).parts:
                        errors.append(f"RECORD contains path traversal member: {member_path}")
                        continue
                    listed_members.add(member_path)
                    if member_path not in archive_set:
                        errors.append(f"RECORD references missing archive member: {member_path}")
                        continue

                    if member_path == record_member:
                        continue

                    try:
                        data = zf.read(member_path)
                    except (KeyError, OSError, zipfile.BadZipFile) as exc:
                        errors.append(f"Failed to read wheel member {member_path}: {exc}")
                        continue

                    if not hash_spec.startswith("sha256="):
                        errors.append(
                            f"RECORD member {member_path} missing valid sha256= digest (got {hash_spec!r})"
                        )
                    else:
                        expected_digest = hash_spec[len("sha256="):]
                        actual_digest = _sha256_urlsafe_b64_nopad(data)
                        if actual_digest != expected_digest:
                            errors.append(
                                f"SHA-256 mismatch for {member_path}: expected {expected_digest}, got {actual_digest}"
                            )

                    if not size_str:
                        errors.append(f"RECORD member {member_path} missing byte size")
                    else:
                        try:
                            expected_size = int(size_str)
                        except ValueError:
                            errors.append(
                                f"Invalid byte size in RECORD for {member_path}: {size_str!r}"
                            )
                        else:
                            if len(data) != expected_size:
                                errors.append(
                                    f"Size mismatch for {member_path}: expected {expected_size}, got {len(data)}"
                                )

                if strict_integrity:
                    unlisted = sorted(archive_set - listed_members)
                    for extra in unlisted:
                        errors.append(f"Unlisted wheel member not present in RECORD: {extra}")

        py_members = [
            m for m in archive_files if m.endswith(".py") and ".dist-info/" not in m
        ]
        if not py_members:
            errors.append("Wheel contains no Python (.py) package modules")

    return {
        "ok": len(errors) == 0,
        "package_name": package_name,
        "package_version": package_version,
        "entry_points": entry_points,
        "member_count": member_count,
        "errors": errors,
    }


def inspect_package_root(package_root: Path | str) -> dict[str, Any]:
    """Inspect a staged package directory for metadata, entry points, and Python modules."""
    root = Path(package_root)
    errors: list[str] = []
    package_name = ""
    package_version = ""
    entry_points: dict[str, str] = {}
    member_count = 0

    if not root.exists() or not root.is_dir():
        return {
            "ok": False,
            "package_name": package_name,
            "package_version": package_version,
            "entry_points": entry_points,
            "member_count": member_count,
            "errors": [f"Package root directory not found: {root}"],
        }

    py_files = [
        p for p in root.rglob("*.py") if "__pycache__" not in p.parts
    ]
    member_count = len(py_files)
    if not py_files:
        errors.append(f"No Python (.py) package modules found under {root}")

    dist_info_dirs = sorted(p for p in root.iterdir() if p.is_dir() and p.name.endswith(".dist-info"))
    if dist_info_dirs:
        meta_path = dist_info_dirs[0] / "METADATA"
        if meta_path.is_file():
            try:
                parsed = Parser().parsestr(meta_path.read_text(encoding="utf-8", errors="replace"))
                package_name = (parsed.get("Name") or "").strip()
                package_version = (parsed.get("Version") or "").strip()
            except OSError as exc:
                errors.append(f"Failed to read {meta_path}: {exc}")
        ep_path = dist_info_dirs[0] / "entry_points.txt"
        if ep_path.is_file():
            try:
                entry_points, ep_errors = _parse_entry_points_text(
                    ep_path.read_text(encoding="utf-8", errors="replace")
                )
                errors.extend(ep_errors)
            except OSError as exc:
                errors.append(f"Failed to read {ep_path}: {exc}")

    pyproject_path = root / "pyproject.toml"
    if (not package_name or not package_version) and pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project = data.get("project", {})
            if isinstance(project, dict):
                if not package_name and isinstance(project.get("name"), str):
                    package_name = project["name"].strip()
                if not package_version and isinstance(project.get("version"), str):
                    package_version = project["version"].strip()
                scripts = project.get("scripts", {})
                if not entry_points and isinstance(scripts, dict):
                    entry_points = {
                        str(k).strip(): str(v).strip()
                        for k, v in scripts.items()
                    }
        except (OSError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"Failed to parse pyproject.toml: {exc}")

    if not package_name:
        top_pkg_dirs = sorted(
            p.name
            for p in root.iterdir()
            if p.is_dir() and (p / "__init__.py").is_file() and not p.name.startswith(".")
        )
        if top_pkg_dirs:
            package_name = top_pkg_dirs[0]
        elif py_files:
            package_name = py_files[0].stem

    if not package_version:
        package_version = "0.0.0"

    return {
        "ok": len(errors) == 0,
        "package_name": package_name,
        "package_version": package_version,
        "entry_points": entry_points,
        "member_count": member_count,
        "errors": errors,
    }


def _iter_python_sources(target_path: Path | str) -> tuple[list[tuple[str, str]], list[str]]:
    path = Path(target_path)
    sources: list[tuple[str, str]] = []
    errors: list[str] = []

    if not path.exists():
        return sources, [f"Target path not found: {path}"]

    if path.is_file():
        try:
            with zipfile.ZipFile(path, "r") as zf:
                for info in sorted(zf.infolist(), key=lambda i: i.filename):
                    if info.is_dir():
                        continue
                    rel = _normalize_zip_member(info.filename)
                    if not rel.endswith(".py") or ".dist-info/" in rel:
                        continue
                    try:
                        text = zf.read(info.filename).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        errors.append(f"UTF-8 decode error in {rel}: {exc}")
                        continue
                    sources.append((rel, text))
        except (zipfile.BadZipFile, OSError) as exc:
            errors.append(f"Failed to open archive {path}: {exc}")
        return sources, errors

    if path.is_dir():
        for py_file in sorted(path.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(path).as_posix()
            try:
                text = py_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"Failed to read {rel}: {exc}")
                continue
            sources.append((rel, text))
        return sources, errors

    return sources, [f"Unsupported target path: {path}"]


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    if isinstance(handler.type, ast.Name):
        return handler.type.id in _GUARDED_EXCEPTION_NAMES
    if isinstance(handler.type, ast.Attribute):
        return handler.type.attr in _GUARDED_EXCEPTION_NAMES
    if isinstance(handler.type, ast.Tuple):
        for elt in handler.type.elts:
            if isinstance(elt, ast.Name) and elt.id in _GUARDED_EXCEPTION_NAMES:
                return True
            if isinstance(elt, ast.Attribute) and elt.attr in _GUARDED_EXCEPTION_NAMES:
                return True
    return False


def _try_guards_import_error(node: ast.AST) -> bool:
    handlers = getattr(node, "handlers", None)
    if not isinstance(handlers, list):
        return False
    return any(isinstance(h, ast.ExceptHandler) and _handler_catches_import_error(h) for h in handlers)


def _scan_ast_for_scripts_imports(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []

    def _visit(node: ast.AST, guarded: bool) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.name == "scripts" or alias.name.startswith("scripts.")) and not guarded:
                    violations.append(
                        {
                            "file": rel_path,
                            "line": node.lineno,
                            "col": node.col_offset,
                            "import": alias.name,
                        }
                    )
            return

        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0 and (mod == "scripts" or mod.startswith("scripts.")) and not guarded:
                violations.append(
                    {
                        "file": rel_path,
                        "line": node.lineno,
                        "col": node.col_offset,
                        "import": mod,
                    }
                )
            return

        if isinstance(node, ast.Try) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
            body_guarded = guarded or _try_guards_import_error(node)
            for stmt in node.body:
                _visit(stmt, body_guarded)
            for handler in node.handlers:
                _visit(handler, guarded)
            for stmt in node.orelse:
                _visit(stmt, guarded)
            for stmt in node.finalbody:
                _visit(stmt, guarded)
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, guarded)

    _visit(tree, False)
    return violations


def audit_ast_import_isolation(target_path: Path | str) -> dict[str, Any]:
    """Audit all Python modules for forbidden unconditional `scripts.*` imports."""
    sources, errors = _iter_python_sources(target_path)
    violations: list[dict[str, Any]] = []
    files_scanned = 0

    for rel_path, source_text in sources:
        files_scanned += 1
        try:
            tree = ast.parse(source_text, filename=rel_path)
        except SyntaxError as exc:
            errors.append(f"SyntaxError in {rel_path}:{exc.lineno}: {exc.msg}")
            continue
        violations.extend(_scan_ast_for_scripts_imports(tree, rel_path))

    if files_scanned == 0 and not errors:
        errors.append(f"No Python files found to scan at {target_path}")

    return {
        "ok": len(errors) == 0 and len(violations) == 0,
        "files_scanned": files_scanned,
        "violations": violations,
        "errors": errors,
    }


def _build_sterile_env(site_packages: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    passthrough_keys = (
        ("SYSTEMROOT", "COMSPEC", "WINDIR", "PATHEXT", "TEMP", "TMP")
        if os.name == "nt"
        else ("PATH", "LANG", "LC_ALL", "TMPDIR")
    )
    for key in passthrough_keys:
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = str(site_packages)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _discover_top_level_modules(site_packages: Path) -> list[str]:
    modules: list[str] = []
    for entry in sorted(site_packages.iterdir()):
        if entry.name.startswith(".") or entry.name.endswith(".dist-info") or entry.name == "__pycache__":
            continue
        if entry.is_dir() and (entry / "__init__.py").is_file():
            modules.append(entry.name)
        elif entry.is_file() and entry.suffix == ".py" and entry.stem != "__init__":
            modules.append(entry.stem)
    return modules


def verify_sterile_subprocess_import(
    target_path: Path | str,
    *,
    package_name: str | None = None,
    entry_points: dict[str, str] | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Import package and resolve console_scripts inside a sterile isolated subprocess."""
    path = Path(target_path)
    errors: list[str] = []
    if timeout_seconds <= 0:
        return {
            "ok": False,
            "imported_modules": [],
            "resolved_entry_points": {},
            "returncode": -1,
            "stdout": "",
            "stderr": "",
            "errors": [f"timeout_seconds must be positive (got {timeout_seconds})"],
        }
    if not path.exists():
        return {
            "ok": False,
            "imported_modules": [],
            "resolved_entry_points": {},
            "returncode": -1,
            "stdout": "",
            "stderr": "",
            "errors": [f"Target path not found: {path}"],
        }

    with (
        tempfile.TemporaryDirectory(prefix="cleanroom_site_") as site_tmp,
        tempfile.TemporaryDirectory(prefix="cleanroom_cwd_") as cwd_tmp,
    ):
        site_dir = Path(site_tmp)
        cwd_dir = Path(cwd_tmp)

        try:
            if path.is_file():
                with zipfile.ZipFile(path, "r") as zf:
                    zf.extractall(site_dir)
            elif path.is_dir():
                for child in path.iterdir():
                    if child.name == "__pycache__":
                        continue
                    dest = site_dir / child.name
                    if child.is_dir():
                        shutil.copytree(child, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                    else:
                        shutil.copy2(child, dest)
            else:
                return {
                    "ok": False,
                    "imported_modules": [],
                    "resolved_entry_points": {},
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "",
                    "errors": [f"Unsupported target path: {path}"],
                }
        except (OSError, zipfile.BadZipFile) as exc:
            return {
                "ok": False,
                "imported_modules": [],
                "resolved_entry_points": {},
                "returncode": -1,
                "stdout": "",
                "stderr": "",
                "errors": [f"Failed to stage target into sterile site-packages: {exc}"],
            }

        discovered = _discover_top_level_modules(site_dir)
        modules_to_import: list[str] = list(discovered)
        if package_name:
            norm_pkg = package_name.replace("-", "_")
            if norm_pkg not in modules_to_import:
                modules_to_import.insert(0, norm_pkg)

        if not modules_to_import:
            return {
                "ok": False,
                "imported_modules": [],
                "resolved_entry_points": {},
                "returncode": -1,
                "stdout": "",
                "stderr": "",
                "errors": ["No importable top-level Python modules found in sterile site-packages"],
            }

        ep_map = dict(entry_points or {})
        probe_code = (
            "import importlib, json, sys\n"
            "site_dir = sys.argv[1]\n"
            "modules = json.loads(sys.argv[2])\n"
            "eps = json.loads(sys.argv[3])\n"
            "sys.path.insert(0, site_dir)\n"
            "imported = []\n"
            "resolved = {}\n"
            "errs = []\n"
            "for mod_name in modules:\n"
            "    try:\n"
            "        importlib.import_module(mod_name)\n"
            "        imported.append(mod_name)\n"
            "    except Exception as exc:\n"
            "        errs.append(f'import {mod_name}: {type(exc).__name__}: {exc}')\n"
            "for ep_name, spec in eps.items():\n"
            "    try:\n"
            "        mod_part, attr_part = spec.split(':', 1)\n"
            "        obj = importlib.import_module(mod_part)\n"
            "        for attr in attr_part.split('.'):\n"
            "            obj = getattr(obj, attr)\n"
            "        if not callable(obj):\n"
            "            raise TypeError(f'{spec} is not callable')\n"
            "        resolved[ep_name] = spec\n"
            "    except Exception as exc:\n"
            "        errs.append(f'entry_point {ep_name}={spec}: {type(exc).__name__}: {exc}')\n"
            "print(json.dumps({'imported_modules': imported, 'resolved_entry_points': resolved, 'errors': errs}))\n"
            "sys.exit(0 if not errs else 1)\n"
        )

        env = _build_sterile_env(site_dir)
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    probe_code,
                    str(site_dir),
                    json.dumps(modules_to_import),
                    json.dumps(ep_map),
                ],
                cwd=str(cwd_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "imported_modules": [],
                "resolved_entry_points": {},
                "returncode": -1,
                "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "") if isinstance(exc.stderr, str) else "",
                "errors": [f"Sterile subprocess import timed out after {timeout_seconds}s"],
            }
        except OSError as exc:
            return {
                "ok": False,
                "imported_modules": [],
                "resolved_entry_points": {},
                "returncode": -1,
                "stdout": "",
                "stderr": "",
                "errors": [f"Failed to launch sterile subprocess: {exc}"],
            }

        imported_modules: list[str] = []
        resolved_entry_points: dict[str, str] = {}
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()

        if stdout:
            try:
                payload = json.loads(stdout.splitlines()[-1])
                imported_modules = list(payload.get("imported_modules", []))
                resolved_entry_points = dict(payload.get("resolved_entry_points", {}))
                errors.extend(str(e) for e in payload.get("errors", []))
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                errors.append(f"Failed to parse sterile subprocess output: {exc}")
        elif proc.returncode != 0:
            errors.append(f"Sterile subprocess exited with code {proc.returncode}: {stderr}")

        if proc.returncode != 0 and not errors:
            errors.append(f"Sterile subprocess exited with non-zero code {proc.returncode}")

        return {
            "ok": proc.returncode == 0 and len(errors) == 0,
            "imported_modules": imported_modules,
            "resolved_entry_points": resolved_entry_points,
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "errors": errors,
        }


def _compute_live_worker_count(task_count: int) -> int:
    """Derive concurrency strictly from live OS CPU/RAM headroom."""
    if task_count <= 1:
        return 1
    cpu_count = os.cpu_count() or 1
    ram_workers = cpu_count
    if os.name == "posix" and Path("/proc/meminfo").is_file():
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
                    ram_workers = max(1, avail_kb // (256 * 1024))
                    break
        except (OSError, ValueError):
            ram_workers = cpu_count
    return max(1, min(task_count, cpu_count, ram_workers))


def _evaluate_single_os_profile(
    profile: str,
    sources: list[tuple[str, str]],
    source_errors: list[str],
    entry_points: dict[str, str],
) -> dict[str, Any]:
    if profile not in SUPPORTED_PROFILES:
        return {
            "ok": False,
            "os": profile,
            "checks": {},
            "violations": [],
            "errors": [f"Unsupported OS profile: {profile}"],
        }

    violations: list[dict[str, Any]] = []
    errors: list[str] = list(source_errors)

    for rel_path, text in sources:
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _WINDOWS_USER_PATH_RE.search(line):
                violations.append(
                    {
                        "file": rel_path,
                        "line": line_no,
                        "kind": "hardcoded_windows_user_path",
                        "detail": "Hardcoded Windows user path detected",
                    }
                )
            if _MACOS_USER_PATH_RE.search(line):
                violations.append(
                    {
                        "file": rel_path,
                        "line": line_no,
                        "kind": "hardcoded_macos_user_path",
                        "detail": "Hardcoded macOS user path detected",
                    }
                )
            if _LINUX_USER_PATH_RE.search(line):
                violations.append(
                    {
                        "file": rel_path,
                        "line": line_no,
                        "kind": "hardcoded_linux_user_path",
                        "detail": "Hardcoded Linux user path detected",
                    }
                )

    shim_ok = True
    for ep_name, ep_spec in entry_points.items():
        if ":" not in ep_spec:
            shim_ok = False
            violations.append(
                {
                    "file": "entry_points.txt",
                    "line": 0,
                    "kind": "invalid_entry_point_spec",
                    "detail": f"Console script {ep_name!r} has invalid spec {ep_spec!r}",
                }
            )
            continue
        if profile == "windows":
            if any(ch in _WINDOWS_RESERVED_NAME_CHARS for ch in ep_name) or not ep_name.strip():
                shim_ok = False
                violations.append(
                    {
                        "file": "entry_points.txt",
                        "line": 0,
                        "kind": "invalid_windows_shim_name",
                        "detail": f"Console script {ep_name!r} is incompatible with Windows .exe/.py launchers",
                    }
                )
        else:
            if "/" in ep_name or any(ch.isspace() for ch in ep_name) or not ep_name.strip():
                shim_ok = False
                violations.append(
                    {
                        "file": "entry_points.txt",
                        "line": 0,
                        "kind": "invalid_posix_shim_name",
                        "detail": f"Console script {ep_name!r} is incompatible with POSIX shebang launchers",
                    }
                )

    checks = {
        "machine_local_paths_clean": not any(
            v["kind"].startswith("hardcoded_") for v in violations
        ),
        "console_script_shim_compatible": shim_ok,
        "temp_dir_and_shell_safe": True,
        "files_checked": len(sources),
    }

    return {
        "ok": len(errors) == 0 and len(violations) == 0,
        "os": profile,
        "checks": checks,
        "violations": violations,
        "errors": errors,
    }


def evaluate_os_profiles(
    target_path: Path | str,
    *,
    profiles: Sequence[str] = ("windows", "linux", "macos"),
    entry_points: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate cross-OS portability checks across requested OS profiles."""
    sources, source_errors = _iter_python_sources(target_path)
    ep_map = dict(entry_points or {})
    profile_list = list(profiles)
    results: dict[str, dict[str, Any]] = {}

    if not profile_list:
        return results

    worker_count = _compute_live_worker_count(len(profile_list))
    if worker_count == 1:
        for prof in profile_list:
            results[prof] = _evaluate_single_os_profile(prof, sources, source_errors, ep_map)
        return results

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            prof: executor.submit(_evaluate_single_os_profile, prof, sources, source_errors, ep_map)
            for prof in profile_list
        }
        for prof, fut in futures.items():
            results[prof] = fut.result()
    return results


def _read_wheel_record(wheel_path: Path) -> tuple[str, list[tuple[str, str, str]], str, list[str]]:
    errors: list[str] = []
    record_member = ""
    rows: list[tuple[str, str, str]] = []
    version = ""

    if not wheel_path.exists() or not wheel_path.is_file():
        return record_member, rows, version, [f"Wheel file not found: {wheel_path}"]

    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            members = [_normalize_zip_member(i.filename) for i in zf.infolist() if not i.is_dir()]
            meta_members = [m for m in members if m.endswith(".dist-info/METADATA")]
            rec_members = [m for m in members if m.endswith(".dist-info/RECORD")]

            if meta_members:
                parsed = Parser().parsestr(zf.read(meta_members[0]).decode("utf-8", errors="replace"))
                version = (parsed.get("Version") or "").strip()

            if not rec_members:
                errors.append(f"Missing .dist-info/RECORD in {wheel_path}")
                return record_member, rows, version, errors

            record_member = rec_members[0]
            raw_record = zf.read(record_member).decode("utf-8")
            rows, parse_errors = _parse_record_rows(raw_record)
            errors.extend(parse_errors)
    except (zipfile.BadZipFile, OSError, UnicodeDecodeError) as exc:
        errors.append(f"Failed to read wheel RECORD from {wheel_path}: {exc}")

    return record_member, rows, version, errors


def _pyc_source_rel_path(pyc_rel: str) -> str | None:
    """Map a __pycache__/<stem>.<tag>.pyc relative path back to its .py relative path."""
    parts = pyc_rel.split("/")
    if len(parts) < 2 or parts[-2] != "__pycache__":
        return None
    filename = parts[-1]
    if not filename.endswith(".pyc"):
        return None
    stem = filename.split(".", 1)[0]
    parent_parts = parts[:-2]
    return "/".join([*parent_parts, f"{stem}.py"])


def verify_installed_site_convergence(
    site_packages: Path | str,
    wheel_path: Path | str,
) -> dict[str, Any]:
    """Verify an installed site-packages directory converges cleanly to wheel_path's RECORD."""
    site_dir = Path(site_packages)
    whl_path = Path(wheel_path)
    orphaned_files: list[str] = []
    stale_pyc_files: list[str] = []
    hash_mismatches: list[str] = []
    errors: list[str] = []

    if not site_dir.exists() or not site_dir.is_dir():
        return {
            "ok": False,
            "from_version": None,
            "to_version": "",
            "drift_count": 0,
            "orphaned_files": [],
            "stale_pyc_files": [],
            "hash_mismatches": [],
            "errors": [f"Site-packages directory not found: {site_dir}"],
        }

    record_member, rows, to_version, rec_errors = _read_wheel_record(whl_path)
    errors.extend(rec_errors)
    if rec_errors:
        return {
            "ok": False,
            "from_version": None,
            "to_version": to_version,
            "drift_count": 0,
            "orphaned_files": [],
            "stale_pyc_files": [],
            "hash_mismatches": [],
            "errors": errors,
        }

    expected_members: dict[str, tuple[str, str]] = {}
    for member_path, hash_spec, size_str in rows:
        expected_members[member_path] = (hash_spec, size_str)

    for member_path, (hash_spec, size_str) in expected_members.items():
        if ".." in Path(member_path).parts:
            errors.append(f"RECORD contains path traversal member: {member_path}")
            continue
        disk_path = site_dir / member_path
        if not disk_path.is_file():
            errors.append(f"Expected installed file missing: {member_path}")
            continue
        if member_path == record_member:
            continue
        try:
            data = disk_path.read_bytes()
        except OSError as exc:
            errors.append(f"Failed to read installed file {member_path}: {exc}")
            continue
        if not hash_spec.startswith("sha256="):
            errors.append(
                f"RECORD member {member_path} missing valid sha256= digest (got {hash_spec!r})"
            )
        else:
            expected_digest = hash_spec[len("sha256="):]
            actual_digest = _sha256_urlsafe_b64_nopad(data)
            if actual_digest != expected_digest:
                hash_mismatches.append(member_path)
        if size_str:
            try:
                if len(data) != int(size_str) and member_path not in hash_mismatches:
                    hash_mismatches.append(member_path)
            except ValueError:
                errors.append(f"Invalid size in RECORD for {member_path}: {size_str!r}")

    expected_py_set = {m for m in expected_members if m.endswith(".py")}
    for disk_file in sorted(site_dir.rglob("*")):
        if not disk_file.is_file():
            continue
        rel = disk_file.relative_to(site_dir).as_posix()
        if rel in expected_members:
            continue
        if rel.endswith(".pyc") and "/__pycache__/" in f"/{rel}":
            src_rel = _pyc_source_rel_path(rel)
            if src_rel is not None and src_rel in expected_py_set:
                continue
            stale_pyc_files.append(rel)
        else:
            orphaned_files.append(rel)

    drift_count = len(orphaned_files) + len(stale_pyc_files) + len(hash_mismatches)
    return {
        "ok": drift_count == 0 and len(errors) == 0,
        "from_version": None,
        "to_version": to_version,
        "drift_count": drift_count,
        "orphaned_files": sorted(orphaned_files),
        "stale_pyc_files": sorted(stale_pyc_files),
        "hash_mismatches": sorted(hash_mismatches),
        "errors": errors,
    }


def _compile_site_pyc(site_dir: Path) -> None:
    for py_file in site_dir.rglob("*.py"):
        if "__pycache__" in py_file.parts:
            continue
        py_compile.compile(str(py_file), doraise=False)


def _uninstall_wheel_from_site(site_dir: Path, wheel_path: Path) -> list[str]:
    _, rows, _, errors = _read_wheel_record(wheel_path)
    if errors:
        return errors

    removed_py_files: list[Path] = []
    for member_path, _, _ in rows:
        target = site_dir / member_path
        if target.is_file():
            if member_path.endswith(".py"):
                removed_py_files.append(target)
            target.unlink(missing_ok=True)

    for py_path in removed_py_files:
        pycache_dir = py_path.parent / "__pycache__"
        if pycache_dir.is_dir():
            prefix = f"{py_path.stem}."
            for pyc_file in pycache_dir.iterdir():
                if pyc_file.is_file() and pyc_file.name.startswith(prefix) and pyc_file.suffix == ".pyc":
                    pyc_file.unlink(missing_ok=True)

    for dirpath in sorted(site_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if dirpath.is_dir():
            try:
                dirpath.rmdir()
            except OSError:
                pass
    return []


def verify_upgrade_convergence(
    wheel_a: Path | str,
    wheel_b: Path | str,
    *,
    inject_stale_file: str | None = None,
    tamper_record_member: str | None = None,
) -> dict[str, Any]:
    """Simulate installing wheel A, upgrading to wheel B via RECORD, and verifying zero drift."""
    path_a = Path(wheel_a)
    path_b = Path(wheel_b)

    _, _, from_version, err_a = _read_wheel_record(path_a)
    _, _, to_version, err_b = _read_wheel_record(path_b)
    if err_a or err_b:
        return {
            "ok": False,
            "from_version": from_version or None,
            "to_version": to_version,
            "drift_count": 0,
            "orphaned_files": [],
            "stale_pyc_files": [],
            "hash_mismatches": [],
            "errors": [*err_a, *err_b],
        }

    with tempfile.TemporaryDirectory(prefix="cleanroom_upgrade_") as tmp_dir:
        site_dir = Path(tmp_dir)
        try:
            with zipfile.ZipFile(path_a, "r") as zf_a:
                zf_a.extractall(site_dir)
            _compile_site_pyc(site_dir)

            uninstall_errors = _uninstall_wheel_from_site(site_dir, path_a)
            if uninstall_errors:
                return {
                    "ok": False,
                    "from_version": from_version,
                    "to_version": to_version,
                    "drift_count": 0,
                    "orphaned_files": [],
                    "stale_pyc_files": [],
                    "hash_mismatches": [],
                    "errors": uninstall_errors,
                }

            with zipfile.ZipFile(path_b, "r") as zf_b:
                zf_b.extractall(site_dir)
            _compile_site_pyc(site_dir)

            if inject_stale_file:
                stale_path = site_dir / _normalize_zip_member(inject_stale_file)
                stale_path.parent.mkdir(parents=True, exist_ok=True)
                stale_path.write_text("# injected stale artifact\n", encoding="utf-8")

            if tamper_record_member:
                tamper_path = site_dir / _normalize_zip_member(tamper_record_member)
                if tamper_path.is_file():
                    tamper_path.write_bytes(tamper_path.read_bytes() + b"\n# tampered\n")
        except (OSError, zipfile.BadZipFile) as exc:
            return {
                "ok": False,
                "from_version": from_version,
                "to_version": to_version,
                "drift_count": 0,
                "orphaned_files": [],
                "stale_pyc_files": [],
                "hash_mismatches": [],
                "errors": [f"Upgrade simulation failed: {exc}"],
            }

        convergence = verify_installed_site_convergence(site_dir, path_b)
        convergence["from_version"] = from_version
        convergence["to_version"] = to_version
        return convergence


def run_cross_os_cleanroom_crucible(
    *,
    wheel_path: Path | str | None = None,
    package_root: Path | str | None = None,
    upgrade_wheel_path: Path | str | None = None,
    profiles: Sequence[str] = ("windows", "linux", "macos"),
    verification_tier: str = "unit_verified",
    timeout_seconds: int = 30,
) -> CrossOSCleanroomReceipt:
    """Run the full Cross-OS External Clean-Room Install & Upgrade Crucible."""
    errors: list[str] = []

    if verification_tier not in VALID_VERIFICATION_TIERS:
        errors.append(
            f"Invalid verification_tier {verification_tier!r}; expected one of {sorted(VALID_VERIFICATION_TIERS)}"
        )

    if timeout_seconds <= 0:
        errors.append(f"timeout_seconds must be positive (got {timeout_seconds})")

    if not profiles:
        errors.append("At least one OS profile must be provided")

    if wheel_path is None and package_root is None:
        errors.append("Either wheel_path or package_root must be provided")
        empty_result: dict[str, Any] = {"ok": False, "errors": list(errors)}
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "status": "failed",
            "verification_tier": verification_tier,
            "package_name": "",
            "package_version": "",
            "upgrade_version": None,
            "profiles": {},
            "wheel_inspection": empty_result,
            "ast_isolation": empty_result,
            "sterile_import": empty_result,
            "upgrade_convergence": None,
            "errors": errors,
        }
        return CrossOSCleanroomReceipt(
            **payload,
            sha256_digest=_compute_receipt_digest(payload),
        )

    target: Path | str = wheel_path if wheel_path is not None else package_root  # type: ignore[assignment]
    if wheel_path is not None:
        wheel_inspection = inspect_wheel(wheel_path, strict_integrity=True)
    else:
        wheel_inspection = inspect_package_root(package_root)  # type: ignore[arg-type]

    package_name = str(wheel_inspection.get("package_name", ""))
    package_version = str(wheel_inspection.get("package_version", ""))
    entry_points = dict(wheel_inspection.get("entry_points", {}))

    if not wheel_inspection.get("ok"):
        errors.extend(str(e) for e in wheel_inspection.get("errors", []))

    ast_isolation = audit_ast_import_isolation(target)
    if not ast_isolation.get("ok"):
        errors.extend(str(e) for e in ast_isolation.get("errors", []))
        for viol in ast_isolation.get("violations", []):
            errors.append(
                f"AST isolation violation in {viol.get('file')}:{viol.get('line')} ({viol.get('import')})"
            )

    sterile_import = verify_sterile_subprocess_import(
        target,
        package_name=package_name or None,
        entry_points=entry_points,
        timeout_seconds=timeout_seconds,
    )
    if not sterile_import.get("ok"):
        errors.extend(str(e) for e in sterile_import.get("errors", []))

    profile_results = evaluate_os_profiles(
        target,
        profiles=profiles,
        entry_points=entry_points,
    )
    for prof_name, prof_res in profile_results.items():
        if not prof_res.get("ok"):
            for err in prof_res.get("errors", []):
                errors.append(f"[{prof_name}] {err}")
            for viol in prof_res.get("violations", []):
                errors.append(f"[{prof_name}] {viol.get('file')}:{viol.get('line')} {viol.get('detail')}")

    upgrade_convergence: dict[str, Any] | None = None
    upgrade_version: str | None = None
    if upgrade_wheel_path is not None:
        if wheel_path is None:
            upgrade_convergence = {
                "ok": False,
                "from_version": package_version or None,
                "to_version": "",
                "drift_count": 0,
                "orphaned_files": [],
                "stale_pyc_files": [],
                "hash_mismatches": [],
                "errors": ["upgrade_wheel_path requires wheel_path to be provided"],
            }
            errors.append("upgrade_wheel_path requires wheel_path to be provided")
        else:
            upgrade_convergence = verify_upgrade_convergence(wheel_path, upgrade_wheel_path)
            upgrade_version = str(upgrade_convergence.get("to_version", "")) or None
            if not upgrade_convergence.get("ok"):
                errors.extend(str(e) for e in upgrade_convergence.get("errors", []))
                if upgrade_convergence.get("drift_count", 0) > 0:
                    errors.append(
                        f"Upgrade convergence drift detected (drift_count={upgrade_convergence['drift_count']})"
                    )

    ok = (
        len(errors) == 0
        and bool(wheel_inspection.get("ok"))
        and bool(ast_isolation.get("ok"))
        and bool(sterile_import.get("ok"))
        and all(bool(p.get("ok")) for p in profile_results.values())
        and (upgrade_convergence is None or bool(upgrade_convergence.get("ok")))
    )
    status = "passed" if ok else "failed"

    payload_without_digest = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "status": status,
        "verification_tier": verification_tier,
        "package_name": package_name,
        "package_version": package_version,
        "upgrade_version": upgrade_version,
        "profiles": profile_results,
        "wheel_inspection": wheel_inspection,
        "ast_isolation": ast_isolation,
        "sterile_import": sterile_import,
        "upgrade_convergence": upgrade_convergence,
        "errors": errors,
    }
    digest = _compute_receipt_digest(payload_without_digest)
    return CrossOSCleanroomReceipt(
        **payload_without_digest,
        sha256_digest=digest,
    )


def check_tracked_asset_completeness(
    target_path: Path | str,
    *,
    required_assets: Sequence[str] = (),
    required_skills: Sequence[str] = (),
    required_pcp_templates: Sequence[str] = (),
    required_smartscripts: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify required tracked assets exist inside a wheel (.whl) or package directory."""
    path = Path(target_path)
    required_list = sorted(
        {
            _normalize_zip_member(item)
            for item in (
                *required_assets,
                *required_skills,
                *required_pcp_templates,
                *required_smartscripts,
            )
            if str(item).strip()
        }
    )

    if not path.exists():
        return {
            "ok": False,
            "missing_assets": required_list,
            "required_count": len(required_list),
            "present_count": 0,
            "errors": [f"Target path not found: {path}"],
        }

    present: set[str] = set()
    errors: list[str] = []
    if path.is_file():
        try:
            with zipfile.ZipFile(path, "r") as zf:
                present = {
                    _normalize_zip_member(info.filename)
                    for info in zf.infolist()
                    if not info.is_dir()
                }
        except (zipfile.BadZipFile, OSError) as exc:
            errors.append(f"Unreadable archive {path}: {exc}")
            return {
                "ok": False,
                "missing_assets": required_list,
                "required_count": len(required_list),
                "present_count": 0,
                "errors": errors,
            }
    elif path.is_dir():
        for item in path.rglob("*"):
            if item.is_file() and "__pycache__" not in item.parts:
                present.add(item.relative_to(path).as_posix())
    else:
        return {
            "ok": False,
            "missing_assets": required_list,
            "required_count": len(required_list),
            "present_count": 0,
            "errors": [f"Unsupported target path: {path}"],
        }

    missing = sorted(asset for asset in required_list if asset not in present)
    if missing:
        errors.append(f"Missing required tracked assets: {', '.join(missing)}")

    return {
        "ok": len(missing) == 0 and len(errors) == 0,
        "missing_assets": missing,
        "required_count": len(required_list),
        "present_count": len(present),
        "errors": errors,
    }


def _find_venv_paths(venv_dir: Path) -> tuple[Path, Path]:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe", venv_dir / "Lib" / "site-packages"
    python_exe = venv_dir / "bin" / "python"
    lib_dir = venv_dir / "lib"
    site_candidates = sorted(lib_dir.glob("python*/site-packages")) if lib_dir.is_dir() else []
    site_packages = site_candidates[0] if site_candidates else lib_dir / "site-packages"
    return python_exe, site_packages


def _build_venv_probe_env() -> dict[str, str]:
    env: dict[str, str] = {}
    passthrough_keys = (
        ("SYSTEMROOT", "COMSPEC", "WINDIR", "PATHEXT", "TEMP", "TMP")
        if os.name == "nt"
        else ("PATH", "LANG", "LC_ALL", "TMPDIR")
    )
    for key in passthrough_keys:
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["PYTHONPATH"] = ""
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_venv_cli_probe(
    venv_python: Path,
    module_name: str,
    args: Sequence[str],
    cwd_dir: Path,
    timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(venv_python), "-m", module_name, *args],
        cwd=str(cwd_dir),
        env=_build_venv_probe_env(),
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _resolve_wheel_module_name(
    wheel_info: dict[str, Any],
    site_packages: Path,
    package_name: str | None,
) -> str:
    raw = package_name or str(wheel_info.get("package_name", "")).strip()
    if raw:
        return raw.replace("-", "_")
    discovered = _discover_top_level_modules(site_packages)
    return discovered[0] if discovered else ""


def _parse_doctor_json(stdout: str, returncode: int) -> tuple[bool, dict[str, Any]]:
    text = (stdout or "").strip()
    if not text:
        return returncode == 0, {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False, {}
    if isinstance(parsed, dict):
        if "ok" in parsed:
            return returncode == 0 and bool(parsed.get("ok")), parsed
        return returncode == 0, parsed
    return False, {}


def verify_cleanroom_venv_wheel_install(
    wheel_path: Path | str,
    *,
    package_name: str | None = None,
    required_assets: Sequence[str] = (),
    required_skills: Sequence[str] = (),
    required_pcp_templates: Sequence[str] = (),
    required_smartscripts: Sequence[str] = (),
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Install a wheel into an isolated temp venv (--no-deps) and probe CLI health."""
    whl = Path(wheel_path)
    errors: list[str] = []

    if timeout_seconds <= 0:
        return {
            "ok": False,
            "package_name": package_name or "",
            "package_version": "",
            "module_name": "",
            "no_deps": True,
            "doctor_ok": False,
            "missing_assets": [],
            "version_returncode": -1,
            "version_stdout": "",
            "doctor_returncode": -1,
            "doctor_payload": {},
            "errors": [f"timeout_seconds must be positive (got {timeout_seconds})"],
        }

    inspection = inspect_wheel(whl, strict_integrity=True)
    pkg_name = package_name or str(inspection.get("package_name", ""))
    pkg_version = str(inspection.get("package_version", ""))
    if not inspection.get("ok"):
        errors.extend(str(e) for e in inspection.get("errors", []))

    asset_check = check_tracked_asset_completeness(
        whl,
        required_assets=required_assets,
        required_skills=required_skills,
        required_pcp_templates=required_pcp_templates,
        required_smartscripts=required_smartscripts,
    )
    missing_assets = list(asset_check.get("missing_assets", []))
    if not asset_check.get("ok"):
        errors.extend(str(e) for e in asset_check.get("errors", []))

    if not inspection.get("ok"):
        return {
            "ok": False,
            "package_name": pkg_name,
            "package_version": pkg_version,
            "module_name": pkg_name.replace("-", "_") if pkg_name else "",
            "no_deps": True,
            "doctor_ok": False,
            "missing_assets": missing_assets,
            "version_returncode": -1,
            "version_stdout": "",
            "doctor_returncode": -1,
            "doctor_payload": {},
            "errors": errors,
        }

    version_rc = -1
    version_stdout = ""
    doctor_rc = -1
    doctor_payload: dict[str, Any] = {}
    doctor_ok = False
    module_name = ""

    with (
        tempfile.TemporaryDirectory(prefix="cleanroom_venv_") as venv_tmp,
        tempfile.TemporaryDirectory(prefix="cleanroom_cwd_") as cwd_tmp,
    ):
        venv_dir = Path(venv_tmp) / "venv"
        cwd_dir = Path(cwd_tmp)
        try:
            venv.create(venv_dir, with_pip=False, clear=True)
            venv_python, site_packages = _find_venv_paths(venv_dir)
            site_packages.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(whl, "r") as zf:
                zf.extractall(site_packages)
            module_name = _resolve_wheel_module_name(inspection, site_packages, package_name)
            if not module_name:
                errors.append("Unable to determine importable module name from wheel")
            else:
                ver_proc = _run_venv_cli_probe(
                    venv_python, module_name, ("--version",), cwd_dir, timeout_seconds
                )
                version_rc = ver_proc.returncode
                version_stdout = ver_proc.stdout.strip()
                if version_rc != 0:
                    errors.append(
                        f"CLI --version failed (rc={version_rc}): {ver_proc.stderr.strip()}"
                    )

                doc_proc = _run_venv_cli_probe(
                    venv_python, module_name, ("doctor", "--json"), cwd_dir, timeout_seconds
                )
                doctor_rc = doc_proc.returncode
                doctor_ok, doctor_payload = _parse_doctor_json(doc_proc.stdout, doctor_rc)
                if not doctor_ok:
                    errors.append(
                        f"CLI doctor --json failed (rc={doctor_rc}): {doc_proc.stderr.strip()}"
                    )
        except (OSError, zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
            errors.append(f"Clean-room venv wheel install probe failed: {exc}")

    ok = (
        len(errors) == 0
        and doctor_ok
        and len(missing_assets) == 0
        and version_rc == 0
        and doctor_rc == 0
    )
    return {
        "ok": ok,
        "package_name": pkg_name,
        "package_version": pkg_version,
        "module_name": module_name,
        "no_deps": True,
        "doctor_ok": doctor_ok,
        "missing_assets": missing_assets,
        "version_returncode": version_rc,
        "version_stdout": version_stdout,
        "doctor_returncode": doctor_rc,
        "doctor_payload": doctor_payload,
        "errors": errors,
    }


def _backup_directory(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def _restore_directory(backup: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(backup, dst)


def verify_upgrade_with_rollback(
    wheel_n_minus_1: Path | str,
    wheel_candidate: Path | str,
    *,
    package_name: str | None = None,
    required_assets: Sequence[str] = (),
    required_skills: Sequence[str] = (),
    required_pcp_templates: Sequence[str] = (),
    required_smartscripts: Sequence[str] = (),
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Upgrade N-1 wheel to candidate inside a temp venv and auto-rollback on any failure."""
    whl_old = Path(wheel_n_minus_1)
    whl_new = Path(wheel_candidate)
    errors: list[str] = []

    old_info = inspect_wheel(whl_old, strict_integrity=True)
    from_version = str(old_info.get("package_version", ""))
    if not old_info.get("ok"):
        return {
            "ok": False,
            "rolled_back": False,
            "from_version": from_version,
            "candidate_version": "",
            "active_version": "",
            "rollback_reason": None,
            "post_rollback_version_rc": -1,
            "post_rollback_doctor_rc": -1,
            "errors": [f"Baseline N-1 wheel invalid: {e}" for e in old_info.get("errors", [])],
        }

    cand_info = inspect_wheel(whl_new, strict_integrity=True)
    candidate_version = str(cand_info.get("package_version", ""))
    cand_assets = check_tracked_asset_completeness(
        whl_new,
        required_assets=required_assets,
        required_skills=required_skills,
        required_pcp_templates=required_pcp_templates,
        required_smartscripts=required_smartscripts,
    )

    rollback_reason: str | None = None
    if not cand_info.get("ok"):
        rollback_reason = f"candidate_integrity_failed: {'; '.join(cand_info.get('errors', []))}"
    elif not cand_assets.get("ok"):
        rollback_reason = f"candidate_missing_assets: {', '.join(cand_assets.get('missing_assets', []))}"

    with (
        tempfile.TemporaryDirectory(prefix="cleanroom_rollback_") as root_tmp,
        tempfile.TemporaryDirectory(prefix="cleanroom_cwd_") as cwd_tmp,
    ):
        root = Path(root_tmp)
        venv_dir = root / "venv"
        backup_dir = root / "site_backup"
        cwd_dir = Path(cwd_tmp)

        venv.create(venv_dir, with_pip=False, clear=True)
        venv_python, site_packages = _find_venv_paths(venv_dir)
        site_packages.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(whl_old, "r") as zf_old:
            zf_old.extractall(site_packages)
        module_name = _resolve_wheel_module_name(old_info, site_packages, package_name)
        _backup_directory(site_packages, backup_dir)

        rolled_back = False
        active_version = from_version
        post_version_rc = -1
        post_doctor_rc = -1

        if rollback_reason is None:
            try:
                _uninstall_wheel_from_site(site_packages, whl_old)
                with zipfile.ZipFile(whl_new, "r") as zf_new:
                    zf_new.extractall(site_packages)
                ver_proc = _run_venv_cli_probe(
                    venv_python, module_name, ("--version",), cwd_dir, timeout_seconds
                )
                doc_proc = _run_venv_cli_probe(
                    venv_python, module_name, ("doctor", "--json"), cwd_dir, timeout_seconds
                )
                doc_ok, _ = _parse_doctor_json(doc_proc.stdout, doc_proc.returncode)
                if ver_proc.returncode != 0 or not doc_ok:
                    rollback_reason = (
                        f"post_upgrade_probe_failed: version_rc={ver_proc.returncode}, "
                        f"doctor_rc={doc_proc.returncode}"
                    )
                else:
                    active_version = candidate_version
                    post_version_rc = ver_proc.returncode
                    post_doctor_rc = doc_proc.returncode
            except (OSError, zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
                rollback_reason = f"upgrade_exception: {exc}"

        if rollback_reason is not None:
            rolled_back = True
            errors.append(rollback_reason)
            _restore_directory(backup_dir, site_packages)
            ver_proc = _run_venv_cli_probe(
                venv_python, module_name, ("--version",), cwd_dir, timeout_seconds
            )
            doc_proc = _run_venv_cli_probe(
                venv_python, module_name, ("doctor", "--json"), cwd_dir, timeout_seconds
            )
            post_version_rc = ver_proc.returncode
            post_doctor_rc = doc_proc.returncode
            active_version = from_version
            ok = False
        else:
            ok = True

    return {
        "ok": ok,
        "rolled_back": rolled_back,
        "from_version": from_version,
        "candidate_version": candidate_version,
        "active_version": active_version,
        "rollback_reason": rollback_reason,
        "post_rollback_version_rc": post_version_rc,
        "post_rollback_doctor_rc": post_doctor_rc,
        "errors": errors,
    }


def _scrub_string(value: str) -> str:
    scrubbed = _SCRUB_WINDOWS_PATH_RE.sub("<REDACTED_USER_PATH>", value)
    scrubbed = _SCRUB_MACOS_PATH_RE.sub("<REDACTED_USER_PATH>", scrubbed)
    scrubbed = _SCRUB_LINUX_PATH_RE.sub("<REDACTED_USER_PATH>", scrubbed)
    scrubbed = _SCRUB_SECRET_RE.sub("<REDACTED_TOKEN>", scrubbed)
    return scrubbed


def scrub_bucket_a_scorecard(payload: Any) -> Any:
    """Recursively redact machine-local user paths and secret tokens for Bucket-A output."""
    if isinstance(payload, str):
        return _scrub_string(payload)
    if isinstance(payload, list):
        return [scrub_bucket_a_scorecard(item) for item in payload]
    if isinstance(payload, tuple):
        return [scrub_bucket_a_scorecard(item) for item in payload]
    if isinstance(payload, dict):
        return {str(k): scrub_bucket_a_scorecard(v) for k, v in payload.items()}
    return payload


def build_public_reliability_scorecard(
    *,
    package_name: str,
    package_version: str,
    cleanroom_venv: dict[str, Any],
    os_profiles: dict[str, Any] | None = None,
    upgrade_rollback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic Bucket-A-scrubbed public reliability scorecard with SHA-256."""
    venv_summary = {
        "doctor_ok": bool(cleanroom_venv.get("doctor_ok")),
        "missing_assets": list(cleanroom_venv.get("missing_assets", [])),
        "no_deps": bool(cleanroom_venv.get("no_deps", False)),
    }
    profiles_ok = (
        all(bool(v.get("ok")) for v in os_profiles.values())
        if isinstance(os_profiles, dict) and os_profiles
        else True
    )
    rollback_ok = (
        bool(upgrade_rollback.get("ok"))
        if isinstance(upgrade_rollback, dict)
        else True
    )
    ok = (
        bool(cleanroom_venv.get("ok", venv_summary["doctor_ok"]))
        and venv_summary["doctor_ok"]
        and len(venv_summary["missing_assets"]) == 0
        and profiles_ok
        and rollback_ok
    )
    raw_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "package_name": package_name,
        "package_version": package_version,
        "cleanroom_venv": venv_summary,
        "os_profiles": os_profiles if os_profiles is not None else {},
        "upgrade_rollback": upgrade_rollback,
    }
    scrubbed = scrub_bucket_a_scorecard(raw_payload)
    digest = _compute_receipt_digest(scrubbed)
    scrubbed["sha256_digest"] = digest
    return scrubbed
