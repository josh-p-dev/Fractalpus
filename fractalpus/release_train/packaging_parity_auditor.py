# cli-only-intentional: reason=packaging_parity_auditor is invoked by precut_hard_gate and release_train CLI commands; runner seam wiring tracked separately expiry=2027-06-30
"""Zero-Drift Release Packaging Parity Auditor.

Audits 100% file-list, version, SHA-256 content hash, and clean-room import
parity across four packaging surfaces:

1. ``wheel``: ``pyproject.toml`` package discovery / built ``.whl`` ZIP entries
   and clean-room importability vs. live repository ``fractalpus/`` sources.
2. ``plugin_mirror``: installed plugin mirror directory vs. repository plugin
   files (``plugin.json``, ``hooks.json``, ``mcp_config.json``,
   ``fractalpus.config.json``, ``hooks/``, ``rules/``, ``pcp/``, ``skills/``,
   ``scripts/``).
3. ``native_manifest``: ``fractalpus-native`` binary manifest JSON.
4. ``lockfile``: ``.ops/fractalpus.lock.json`` version, file hashes, and
   optional git commit SHA parity.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

PLUGIN_TOP_LEVEL_FILES: tuple[str, ...] = (
    "plugin.json",
    "hooks.json",
    "mcp_config.json",
    "fractalpus.config.json",
)

PLUGIN_DIRECTORIES: tuple[str, ...] = (
    "hooks",
    "rules",
    "pcp",
    "skills",
    "scripts",
)

_IGNORED_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git", ".pytest_cache"})
_IGNORED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")
_IGNORED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store", "Thumbs.db"})

_CLEAN_ROOM_PROBE_SCRIPT = """
import importlib
import json
import pathlib
import sys
import warnings

tmp_dir = str(pathlib.Path(sys.argv[1]).resolve())
modules = json.loads(sys.argv[2])

# Isolate sys.path so the wheel extraction directory comes first and cwd/repo
# entries are not accidentally searched.
cleaned_path = [tmp_dir]
for entry in sys.path:
    if not entry or entry == ".":
        continue
    if entry not in cleaned_path:
        cleaned_path.append(entry)
sys.path[:] = cleaned_path

findings = []
for mod_name in modules:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            msg = str(exc)
            if "scripts" in msg:
                findings.append(f"missing_scripts_import:{mod_name}:{msg}")
            else:
                findings.append(f"clean_room_import_error:{mod_name}:{msg}")
            continue
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if "scripts." in msg or "No module named 'scripts" in msg:
                findings.append(f"missing_scripts_import:{mod_name}:{msg}")
            else:
                findings.append(f"clean_room_import_error:{mod_name}:{msg}")
            continue

        for warn in caught:
            wmsg = str(warn.message)
            if issubclass(warn.category, RuntimeWarning) and (
                "scripts." in wmsg or "No module named 'scripts" in wmsg
            ):
                findings.append(f"missing_scripts_import:{mod_name}:{wmsg}")

print(json.dumps(findings))
""".strip()


@dataclass(frozen=True)
class SurfaceAuditResult:
    """Audit result for a single packaging surface."""

    surface: str
    ok: bool
    checked: bool
    missing_files: list[str] = field(default_factory=list)
    extra_files: list[str] = field(default_factory=list)
    drift_details: list[str] = field(default_factory=list)
    expected_version: str = ""
    actual_version: str = ""
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True)
class PackagingParityReport:
    """Aggregated parity audit report across all packaging surfaces."""

    ok: bool
    repo_root: str
    expected_version: str
    surfaces: dict[str, SurfaceAuditResult] = field(default_factory=dict)
    missing_files: dict[str, list[str]] = field(default_factory=dict)
    extra_files: dict[str, list[str]] = field(default_factory=dict)
    drift_details: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "repo_root": self.repo_root,
            "expected_version": self.expected_version,
            "surfaces": {name: result.to_dict() for name, result in self.surfaces.items()},
            "missing_files": {name: list(items) for name, items in self.missing_files.items()},
            "extra_files": {name: list(items) for name, items in self.extra_files.items()},
            "drift_details": {name: list(items) for name, items in self.drift_details.items()},
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


_S0_DISABLED_ENV_VALUES: frozenset[str] = frozenset({"0", "off", "false", "disabled"})


def resolve_release_verify_s0_binary(repo_root: Path | None = None) -> Path | None:
    """Resolve the optional native ``release_verify_s0`` binary path."""
    env_val = os.environ.get("FRACTALPUS_RELEASE_VERIFY_S0_BIN")
    if env_val is not None:
        stripped = env_val.strip()
        if stripped.lower() in _S0_DISABLED_ENV_VALUES:
            return None
        if stripped:
            candidate = Path(stripped)
            if candidate.is_file():
                return candidate

    exe_name = "release_verify_s0.exe" if os.name == "nt" else "release_verify_s0"
    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root).resolve())
    module_root = Path(__file__).resolve().parents[2]
    if module_root not in roots:
        roots.append(module_root)

    for root in roots:
        crate_dir = root / "fractalpus-native" / "release_verify_s0"
        direct_candidate = crate_dir / exe_name
        if direct_candidate.is_file():
            return direct_candidate
        for profile in ("release", "debug"):
            candidate = crate_dir / "target" / profile / exe_name
            if candidate.is_file():
                return candidate
    return None


def _run_release_verify_s0(
    subcommand: str,
    payload: dict[str, Any],
    *,
    repo_root: Path | None = None,
    force_python_fallback: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Invoke ``release_verify_s0 <subcommand>`` via stdin/stdout JSON."""
    if force_python_fallback:
        return None, "forced_python_fallback"
    binary = resolve_release_verify_s0_binary(repo_root)
    if binary is None:
        return None, "binary_not_available"
    try:
        proc = subprocess.run(
            [str(binary), subcommand],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}"
    if proc.returncode not in (0, 1):
        return None, f"native_exit_{proc.returncode}"
    try:
        parsed = json.loads((proc.stdout or "").strip())
    except json.JSONDecodeError:
        return None, "native_invalid_json"
    if not isinstance(parsed, dict):
        return None, "native_non_object_json"
    return parsed, ""


def compute_manifest_sha256_s0(
    entries: list[dict[str, str]],
    *,
    repo_root: Path | None = None,
    force_python_fallback: bool = False,
) -> dict[str, Any]:
    """Compute a deterministic manifest SHA-256 via S0 native binary or Python fallback."""
    native_res, reason = _run_release_verify_s0(
        "manifest-hash",
        {"entries": entries},
        repo_root=repo_root,
        force_python_fallback=force_python_fallback,
    )
    if native_res is not None:
        native_res["used_native"] = True
        native_res["fallback_reason"] = ""
        return native_res

    computed: list[dict[str, str]] = []
    errors: list[str] = []
    for raw in entries:
        rel_path = str(raw.get("path") or "")
        file_path = str(raw.get("file_path") or "")
        digest = str(raw.get("sha256") or "").strip().lower()
        if not digest:
            if not file_path:
                errors.append(f"missing_file_path:{rel_path}")
                continue
            target = Path(file_path)
            if not target.is_file():
                errors.append(f"file_not_found:{file_path}")
                continue
            try:
                digest = _sha256_file(target).lower()
            except OSError as exc:
                errors.append(f"read_error:{file_path}:{exc}")
                continue
        computed.append({"path": rel_path, "sha256": digest})

    computed.sort(key=lambda item: item["path"])
    canonical = "".join(f"{item['path']}:{item['sha256']}\n" for item in computed)
    manifest_sha256 = _sha256_bytes(canonical.encode("utf-8"))
    return {
        "ok": len(errors) == 0,
        "entry_count": len(computed),
        "manifest_sha256": manifest_sha256,
        "entries": computed,
        "errors": errors,
        "used_native": False,
        "fallback_reason": reason,
    }


def verify_packaging_parity_s0(
    surface: str,
    expected_version: str,
    actual_version: str,
    expected_files: list[dict[str, str]],
    actual_files: list[dict[str, str]],
    *,
    repo_root: Path | None = None,
    force_python_fallback: bool = False,
) -> dict[str, Any]:
    """Verify packaging surface parity via S0 native binary or deterministic Python fallback."""
    payload = {
        "surface": surface,
        "expected_version": expected_version,
        "actual_version": actual_version,
        "expected_files": expected_files,
        "actual_files": actual_files,
    }
    native_res, reason = _run_release_verify_s0(
        "parity-verify",
        payload,
        repo_root=repo_root,
        force_python_fallback=force_python_fallback,
    )
    if native_res is not None:
        native_res["used_native"] = True
        native_res["fallback_reason"] = ""
        return native_res

    exp_map: dict[str, str] = {}
    for entry in expected_files:
        p = str(entry.get("path") or "")
        h = str(entry.get("sha256") or "").strip().lower()
        exp_map[p] = h

    act_map: dict[str, str] = {}
    for entry in actual_files:
        p = str(entry.get("path") or "")
        h = str(entry.get("sha256") or "").strip().lower()
        act_map[p] = h

    missing_files = sorted(k for k in exp_map if k not in act_map)
    extra_files = sorted(k for k in act_map if k not in exp_map)
    drift_details: list[str] = []

    if expected_version and not actual_version:
        drift_details.append("version_missing")
    elif expected_version and actual_version and expected_version != actual_version:
        drift_details.append(
            f"version_mismatch:expected={expected_version},actual={actual_version}"
        )

    for rel_path in sorted(set(exp_map) & set(act_map)):
        if exp_map[rel_path] != act_map[rel_path]:
            drift_details.append(
                f"sha256_mismatch:{rel_path}:expected={exp_map[rel_path]},actual={act_map[rel_path]}"
            )

    drift_details.sort()

    canonical_lines = [f"{surface}\n{expected_version}\n{actual_version}\n"]
    for rel_path in sorted(exp_map):
        canonical_lines.append(f"E:{rel_path}:{exp_map[rel_path]}\n")
    for rel_path in sorted(act_map):
        canonical_lines.append(f"A:{rel_path}:{act_map[rel_path]}\n")
    receipt_sha256 = _sha256_bytes("".join(canonical_lines).encode("utf-8"))

    ok = not (missing_files or extra_files or drift_details)
    return {
        "ok": ok,
        "surface": surface,
        "expected_version": expected_version,
        "actual_version": actual_version,
        "missing_files": missing_files,
        "extra_files": extra_files,
        "drift_details": drift_details,
        "receipt_sha256": receipt_sha256,
        "used_native": False,
        "fallback_reason": reason,
    }


def _load_pyproject(pyproject_path: Path) -> dict[str, Any]:
    raw_bytes = pyproject_path.read_bytes()
    if tomllib is not None:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed
    return {}


def _extract_version_from_pyproject_text(text: str) -> str:
    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            match = re.match(r'^version\s*=\s*["\']([^"\']+)["\']', line)
            if match:
                return match.group(1).strip()
    return ""


def read_expected_version(repo_root: Path) -> str:
    """Read the canonical expected version dynamically from ``pyproject.toml`` or ``plugin.json``."""
    root = Path(repo_root).resolve()
    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        if tomllib is not None:
            try:
                data = _load_pyproject(pyproject_path)
                project = data.get("project")
                if isinstance(project, dict):
                    version = project.get("version")
                    if isinstance(version, str) and version.strip():
                        return version.strip()
            except (OSError, ValueError):
                version = ""
        try:
            text = pyproject_path.read_text(encoding="utf-8")
            version = _extract_version_from_pyproject_text(text)
            if version:
                return version
        except OSError:
            pass

    plugin_json_path = root / "plugin.json"
    if plugin_json_path.is_file():
        try:
            payload = json.loads(plugin_json_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                version = payload.get("version")
                if isinstance(version, str) and version.strip():
                    return version.strip()
        except (OSError, json.JSONDecodeError):
            pass

    raise ValueError(f"Unable to determine expected version from {root}")


def _is_ignored_path(rel_parts: tuple[str, ...]) -> bool:
    for part in rel_parts[:-1]:
        if part in _IGNORED_DIR_NAMES:
            return True
    if not rel_parts:
        return True
    name = rel_parts[-1]
    if name in _IGNORED_FILE_NAMES or name in _IGNORED_DIR_NAMES:
        return True
    return name.endswith(_IGNORED_SUFFIXES)


def _collect_repo_package_py_files(repo_root: Path) -> dict[str, Path]:
    pkg_root = repo_root / "fractalpus"
    files: dict[str, Path] = {}
    if not pkg_root.is_dir():
        return files
    for path in sorted(pkg_root.rglob("*.py")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if _is_ignored_path(rel.parts):
            continue
        files[rel.as_posix()] = path
    return files


def _matches_any_pattern(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def _discover_packages_from_pyproject(repo_root: Path) -> tuple[set[str], list[str]]:
    """Simulate setuptools package discovery from ``pyproject.toml``."""
    pyproject_path = repo_root / "pyproject.toml"
    notes: list[str] = []
    if not pyproject_path.is_file():
        return set(), [f"pyproject_missing:{pyproject_path}"]

    data: dict[str, Any] = {}
    if tomllib is not None:
        try:
            data = _load_pyproject(pyproject_path)
        except (OSError, ValueError) as exc:
            return set(), [f"pyproject_parse_error:{exc}"]

    tool_setuptools = (
        data.get("tool", {}).get("setuptools", {})
        if isinstance(data.get("tool"), dict)
        else {}
    )
    explicit_packages = tool_setuptools.get("packages")
    if isinstance(explicit_packages, list):
        return {str(p) for p in explicit_packages}, notes

    find_cfg = {}
    if isinstance(explicit_packages, dict) and isinstance(explicit_packages.get("find"), dict):
        find_cfg = explicit_packages["find"]

    where_dirs = find_cfg.get("where") or ["."]
    include_patterns = [str(p) for p in (find_cfg.get("include") or ["*"])]
    exclude_patterns = [str(p) for p in (find_cfg.get("exclude") or [])]

    discovered: set[str] = set()
    for where_entry in where_dirs:
        base = (repo_root / str(where_entry)).resolve()
        if not base.is_dir():
            continue
        for init_file in sorted(base.rglob("__init__.py")):
            rel_dir = init_file.parent.relative_to(base)
            if not rel_dir.parts or _is_ignored_path(rel_dir.parts):
                continue
            pkg_name = ".".join(rel_dir.parts)
            if _matches_any_pattern(pkg_name, include_patterns) and not _matches_any_pattern(
                pkg_name, exclude_patterns
            ):
                discovered.add(pkg_name)
    return discovered, notes


def audit_wheel_clean_room_imports(wheel_path: Path) -> list[str]:
    """Extract ``wheel_path`` into a clean temp dir and verify packaged command imports."""
    wheel = Path(wheel_path).resolve()
    if not wheel.is_file():
        return [f"wheel_missing:{wheel}"]

    try:
        with tempfile.TemporaryDirectory(prefix="fractalpus_clean_room_") as tmp_name:
            tmp_dir = Path(tmp_name).resolve()
            with zipfile.ZipFile(wheel, "r") as zf:
                zf.extractall(tmp_dir)

            cmd_dir = tmp_dir / "fractalpus" / "commands"
            if not cmd_dir.is_dir():
                return []

            modules: list[str] = []
            for py_file in sorted(cmd_dir.glob("*_cmd.py")):
                if py_file.is_file():
                    modules.append(f"fractalpus.commands.{py_file.stem}")

            if not modules:
                return []

            env = os.environ.copy()
            env["PYTHONPATH"] = str(tmp_dir)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    _CLEAN_ROOM_PROBE_SCRIPT,
                    str(tmp_dir),
                    json.dumps(modules),
                ],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit_code={proc.returncode}"
                return [f"clean_room_probe_failed:{detail}"]

            try:
                parsed = json.loads(proc.stdout.strip() or "[]")
                if isinstance(parsed, list):
                    return sorted(str(item) for item in parsed)
            except json.JSONDecodeError as exc:
                return [f"clean_room_probe_invalid_json:{exc}"]
            return []
    except zipfile.BadZipFile as exc:
        return [f"wheel_corrupt:{exc}"]
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"clean_room_io_error:{exc}"]


def _extract_wheel_metadata_version(zf: zipfile.ZipFile) -> str:
    for name in zf.namelist():
        if name.endswith(".dist-info/METADATA"):
            text = zf.read(name).decode("utf-8", errors="replace")
            for line in text.splitlines():
                if line.startswith("Version:"):
                    return line.split(":", 1)[1].strip()
    return ""


def audit_wheel_surface(
    repo_root: Path,
    wheel_path: Path | None = None,
    *,
    expected_version: str | None = None,
) -> SurfaceAuditResult:
    """Audit ``pyproject.toml`` wheel discovery or a built ``.whl`` against repo sources."""
    root = Path(repo_root).resolve()
    exp_version = expected_version if expected_version is not None else read_expected_version(root)
    repo_files = _collect_repo_package_py_files(root)

    if wheel_path is None:
        discovered_pkgs, drift_details = _discover_packages_from_pyproject(root)
        missing_files: list[str] = []
        for rel_posix in sorted(repo_files):
            parts = Path(rel_posix).parts
            pkg_name = ".".join(parts[:-1])
            if pkg_name not in discovered_pkgs:
                missing_files.append(rel_posix)

        actual_version = ""
        pyproject_path = root / "pyproject.toml"
        if pyproject_path.is_file():
            try:
                actual_version = read_expected_version(root)
            except ValueError:
                actual_version = ""
        if exp_version and actual_version and actual_version != exp_version:
            drift_details.append(f"version_mismatch:expected={exp_version},actual={actual_version}")

        missing_files = sorted(set(missing_files))
        drift_details = sorted(set(drift_details))
        ok = not (missing_files or drift_details)
        summary = (
            f"wheel discovery ok ({len(repo_files)} modules across {len(discovered_pkgs)} packages)"
            if ok
            else f"wheel discovery drift ({len(missing_files)} missing, {len(drift_details)} issues)"
        )
        return SurfaceAuditResult(
            surface="wheel",
            ok=ok,
            checked=True,
            missing_files=missing_files,
            extra_files=[],
            drift_details=drift_details,
            expected_version=exp_version,
            actual_version=actual_version,
            summary=summary,
        )

    wheel = Path(wheel_path)
    if not wheel.is_file():
        return SurfaceAuditResult(
            surface="wheel",
            ok=False,
            checked=True,
            drift_details=[f"wheel_missing:{wheel}"],
            expected_version=exp_version,
            summary=f"wheel not found: {wheel}",
        )

    try:
        with zipfile.ZipFile(wheel, "r") as zf:
            wheel_py_entries: dict[str, bytes] = {}
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = info.filename.replace("\\", "/")
                if not norm.startswith("fractalpus/") or not norm.endswith(".py"):
                    continue
                rel_parts = tuple(norm.split("/"))
                if _is_ignored_path(rel_parts):
                    continue
                wheel_py_entries[norm] = zf.read(info.filename)

            actual_version = _extract_wheel_metadata_version(zf)
    except zipfile.BadZipFile as exc:
        return SurfaceAuditResult(
            surface="wheel",
            ok=False,
            checked=True,
            drift_details=[f"wheel_corrupt:{exc}"],
            expected_version=exp_version,
            summary=f"wheel archive corrupt: {wheel}",
        )

    repo_keys = set(repo_files.keys())
    wheel_keys = set(wheel_py_entries.keys())
    expected_digests = [
        {"path": rel_posix, "sha256": _sha256_file(repo_files[rel_posix])}
        for rel_posix in sorted(repo_keys)
    ]
    actual_digests = [
        {"path": rel_posix, "sha256": _sha256_bytes(wheel_py_entries[rel_posix])}
        for rel_posix in sorted(wheel_keys)
    ]
    s0_res = verify_packaging_parity_s0(
        "wheel",
        exp_version,
        actual_version,
        expected_digests,
        actual_digests,
        repo_root=root,
    )
    missing_files = sorted(repo_keys - wheel_keys)
    extra_files = sorted(wheel_keys - repo_keys)
    drift_details: list[str] = []

    if not actual_version:
        drift_details.append("metadata_version_missing")
    elif exp_version and actual_version != exp_version:
        drift_details.append(f"version_mismatch:expected={exp_version},actual={actual_version}")

    for rel_posix in sorted(repo_keys & wheel_keys):
        repo_hash = _sha256_file(repo_files[rel_posix])
        wheel_hash = _sha256_bytes(wheel_py_entries[rel_posix])
        if repo_hash != wheel_hash:
            drift_details.append(
                f"sha256_mismatch:{rel_posix}:repo={repo_hash[:12]},wheel={wheel_hash[:12]}"
            )

    if not s0_res.get("ok", False) and not (missing_files or extra_files or drift_details):
        drift_details.extend(str(d) for d in s0_res.get("drift_details", []))

    clean_room_findings = audit_wheel_clean_room_imports(wheel)
    drift_details.extend(clean_room_findings)
    drift_details = sorted(set(drift_details))

    ok = not (missing_files or extra_files or drift_details)
    summary = (
        f"wheel ok ({len(wheel_keys)} modules, version={actual_version})"
        if ok
        else (
            f"wheel drift ({len(missing_files)} missing, {len(extra_files)} extra, "
            f"{len(drift_details)} issues)"
        )
    )
    return SurfaceAuditResult(
        surface="wheel",
        ok=ok,
        checked=True,
        missing_files=missing_files,
        extra_files=extra_files,
        drift_details=drift_details,
        expected_version=exp_version,
        actual_version=actual_version,
        summary=summary,
    )


def _collect_plugin_files(base_dir: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for top_file in PLUGIN_TOP_LEVEL_FILES:
        candidate = base_dir / top_file
        if candidate.is_file():
            files[top_file] = candidate

    for dirname in PLUGIN_DIRECTORIES:
        subdir = base_dir / dirname
        if not subdir.is_dir():
            continue
        for path in sorted(subdir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(base_dir)
            if _is_ignored_path(rel.parts):
                continue
            files[rel.as_posix()] = path
    return files


def audit_plugin_mirror_surface(
    repo_root: Path,
    plugin_dir: Path | None = None,
    *,
    expected_version: str | None = None,
) -> SurfaceAuditResult:
    """Audit an installed plugin mirror directory against repository plugin assets."""
    root = Path(repo_root).resolve()
    exp_version = expected_version if expected_version is not None else read_expected_version(root)

    if plugin_dir is None:
        return SurfaceAuditResult(
            surface="plugin_mirror",
            ok=True,
            checked=False,
            expected_version=exp_version,
            summary="skipped (no plugin_dir supplied)",
        )

    mirror = Path(plugin_dir)
    if not mirror.is_dir():
        return SurfaceAuditResult(
            surface="plugin_mirror",
            ok=False,
            checked=True,
            drift_details=[f"plugin_dir_missing:{mirror}"],
            expected_version=exp_version,
            summary=f"plugin mirror directory not found: {mirror}",
        )

    repo_files = _collect_plugin_files(root)
    mirror_files = _collect_plugin_files(mirror)
    repo_keys = set(repo_files.keys())
    mirror_keys = set(mirror_files.keys())

    missing_files = sorted(repo_keys - mirror_keys)
    extra_files = sorted(mirror_keys - repo_keys)
    drift_details: list[str] = []

    expected_digests: list[dict[str, str]] = []
    actual_digests: list[dict[str, str]] = []
    for rel_posix in sorted(repo_keys & mirror_keys):
        repo_hash = _sha256_file(repo_files[rel_posix])
        mirror_hash = _sha256_file(mirror_files[rel_posix])
        expected_digests.append({"path": rel_posix, "sha256": repo_hash})
        actual_digests.append({"path": rel_posix, "sha256": mirror_hash})
        if repo_hash != mirror_hash:
            drift_details.append(
                f"sha256_mismatch:{rel_posix}:repo={repo_hash[:12]},mirror={mirror_hash[:12]}"
            )

    actual_version = ""
    mirror_plugin_json = mirror / "plugin.json"
    if mirror_plugin_json.is_file():
        try:
            payload = json.loads(mirror_plugin_json.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("version"), str):
                actual_version = payload["version"].strip()
        except (OSError, json.JSONDecodeError) as exc:
            drift_details.append(f"plugin_json_corrupt:{exc}")
    else:
        drift_details.append("plugin_json_missing")

    if actual_version and exp_version and actual_version != exp_version:
        drift_details.append(f"version_mismatch:expected={exp_version},actual={actual_version}")
    elif not actual_version and mirror_plugin_json.is_file():
        drift_details.append("plugin_json_version_missing")

    s0_res = verify_packaging_parity_s0(
        "plugin_mirror",
        exp_version,
        actual_version,
        expected_digests,
        actual_digests,
        repo_root=root,
    )
    if not s0_res.get("ok", False) and not (missing_files or extra_files or drift_details):
        drift_details.extend(str(d) for d in s0_res.get("drift_details", []))

    drift_details = sorted(set(drift_details))
    ok = not (missing_files or extra_files or drift_details)
    summary = (
        f"plugin mirror ok ({len(mirror_keys)} files, version={actual_version})"
        if ok
        else (
            f"plugin mirror drift ({len(missing_files)} missing, {len(extra_files)} extra, "
            f"{len(drift_details)} issues)"
        )
    )
    return SurfaceAuditResult(
        surface="plugin_mirror",
        ok=ok,
        checked=True,
        missing_files=missing_files,
        extra_files=extra_files,
        drift_details=drift_details,
        expected_version=exp_version,
        actual_version=actual_version,
        summary=summary,
    )


def _resolve_manifest_artifact_path(
    manifest_dir: Path,
    repo_root: Path,
    raw_path: str,
) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    relative_to_manifest = manifest_dir / candidate
    if relative_to_manifest.is_file():
        return relative_to_manifest
    relative_to_repo = repo_root / candidate
    if relative_to_repo.is_file():
        return relative_to_repo
    return relative_to_manifest


def audit_native_manifest_surface(
    repo_root: Path,
    native_manifest: Path | None = None,
    *,
    expected_version: str | None = None,
) -> SurfaceAuditResult:
    """Audit a ``fractalpus-native`` binary manifest JSON."""
    root = Path(repo_root).resolve()
    exp_version = expected_version if expected_version is not None else read_expected_version(root)

    if native_manifest is None:
        return SurfaceAuditResult(
            surface="native_manifest",
            ok=True,
            checked=False,
            expected_version=exp_version,
            summary="skipped (no native_manifest supplied)",
        )

    manifest_path = Path(native_manifest)
    if not manifest_path.is_file():
        return SurfaceAuditResult(
            surface="native_manifest",
            ok=False,
            checked=True,
            drift_details=[f"native_manifest_missing:{manifest_path}"],
            expected_version=exp_version,
            summary=f"native manifest not found: {manifest_path}",
        )

    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return SurfaceAuditResult(
            surface="native_manifest",
            ok=False,
            checked=True,
            drift_details=[f"native_manifest_corrupt:{exc}"],
            expected_version=exp_version,
            summary=f"native manifest corrupt: {manifest_path}",
        )

    if not isinstance(payload, dict):
        return SurfaceAuditResult(
            surface="native_manifest",
            ok=False,
            checked=True,
            drift_details=["native_manifest_invalid_root"],
            expected_version=exp_version,
            summary="native manifest root must be a JSON object",
        )

    actual_version = str(payload.get("version") or "").strip()
    missing_files: list[str] = []
    drift_details: list[str] = []

    if not actual_version:
        drift_details.append("version_missing")
    elif exp_version and actual_version != exp_version:
        drift_details.append(f"version_mismatch:expected={exp_version},actual={actual_version}")

    manifest_dir = manifest_path.resolve().parent
    entries_checked = 0
    expected_digests: list[dict[str, str]] = []
    actual_digests: list[dict[str, str]] = []

    artifacts = payload.get("artifacts")
    if "artifacts" in payload and artifacts is not None and not isinstance(artifacts, dict):
        drift_details.append("native_manifest_invalid_artifacts")
    elif isinstance(artifacts, dict):
        for name, spec in sorted(artifacts.items()):
            entries_checked += 1
            if not isinstance(spec, dict):
                drift_details.append(f"artifact_invalid_spec:{name}")
                continue
            raw_path = str(spec.get("path") or name)
            expected_hash = str(spec.get("sha256") or "").strip().lower()
            artifact_file = _resolve_manifest_artifact_path(manifest_dir, root, raw_path)
            if not artifact_file.is_file():
                missing_files.append(raw_path)
                continue
            if not expected_hash:
                drift_details.append(f"sha256_missing:{name}")
                continue
            actual_hash = _sha256_file(artifact_file).lower()
            expected_digests.append({"path": name, "sha256": expected_hash})
            actual_digests.append({"path": name, "sha256": actual_hash})
            if actual_hash != expected_hash:
                drift_details.append(
                    f"sha256_mismatch:{name}:expected={expected_hash[:12]},actual={actual_hash[:12]}"
                )

    files_map = payload.get("files")
    if "files" in payload and files_map is not None and not isinstance(files_map, dict):
        drift_details.append("native_manifest_invalid_files")
    elif isinstance(files_map, dict):
        for rel_path, spec in sorted(files_map.items()):
            entries_checked += 1
            expected_hash = (
                str(spec.get("sha256") or "").strip().lower()
                if isinstance(spec, dict)
                else str(spec or "").strip().lower()
            )
            artifact_file = _resolve_manifest_artifact_path(manifest_dir, root, str(rel_path))
            if not artifact_file.is_file():
                missing_files.append(str(rel_path))
                continue
            if not expected_hash:
                drift_details.append(f"sha256_missing:{rel_path}")
                continue
            actual_hash = _sha256_file(artifact_file).lower()
            expected_digests.append({"path": str(rel_path), "sha256": expected_hash})
            actual_digests.append({"path": str(rel_path), "sha256": actual_hash})
            if actual_hash != expected_hash:
                drift_details.append(
                    f"sha256_mismatch:{rel_path}:expected={expected_hash[:12]},actual={actual_hash[:12]}"
                )

    s0_res = verify_packaging_parity_s0(
        "native_manifest",
        exp_version,
        actual_version,
        expected_digests,
        actual_digests,
        repo_root=root,
    )
    if not s0_res.get("ok", False) and not (missing_files or drift_details):
        drift_details.extend(str(d) for d in s0_res.get("drift_details", []))

    if entries_checked == 0:
        drift_details.append("native_manifest_no_artifacts")

    missing_files = sorted(set(missing_files))
    drift_details = sorted(set(drift_details))
    ok = not (missing_files or drift_details)
    summary = (
        f"native manifest ok ({entries_checked} artifacts, version={actual_version})"
        if ok
        else f"native manifest drift ({len(missing_files)} missing, {len(drift_details)} issues)"
    )
    return SurfaceAuditResult(
        surface="native_manifest",
        ok=ok,
        checked=True,
        missing_files=missing_files,
        extra_files=[],
        drift_details=drift_details,
        expected_version=exp_version,
        actual_version=actual_version,
        summary=summary,
    )


def _read_git_head(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def audit_lockfile_surface(
    repo_root: Path,
    lockfile_path: Path | None = None,
    *,
    expected_version: str | None = None,
) -> SurfaceAuditResult:
    """Audit ``.ops/fractalpus.lock.json`` version, file SHA-256s, and optional git SHA."""
    root = Path(repo_root).resolve()
    exp_version = expected_version if expected_version is not None else read_expected_version(root)

    explicit = lockfile_path is not None
    target = Path(lockfile_path) if lockfile_path is not None else (root / ".ops" / "fractalpus.lock.json")

    if not target.is_file():
        if explicit:
            return SurfaceAuditResult(
                surface="lockfile",
                ok=False,
                checked=True,
                drift_details=[f"lockfile_missing:{target}"],
                expected_version=exp_version,
                summary=f"lockfile not found: {target}",
            )
        return SurfaceAuditResult(
            surface="lockfile",
            ok=True,
            checked=False,
            expected_version=exp_version,
            summary="skipped (no .ops/fractalpus.lock.json present)",
        )

    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return SurfaceAuditResult(
            surface="lockfile",
            ok=False,
            checked=True,
            drift_details=[f"lockfile_corrupt:{exc}"],
            expected_version=exp_version,
            summary=f"lockfile corrupt: {target}",
        )

    if not isinstance(payload, dict):
        return SurfaceAuditResult(
            surface="lockfile",
            ok=False,
            checked=True,
            drift_details=["lockfile_invalid_root"],
            expected_version=exp_version,
            summary="lockfile root must be a JSON object",
        )

    actual_version = str(payload.get("version") or "").strip()
    missing_files: list[str] = []
    drift_details: list[str] = []

    if not actual_version:
        drift_details.append("version_missing")
    elif exp_version and actual_version != exp_version:
        drift_details.append(f"version_mismatch:expected={exp_version},actual={actual_version}")

    hashes_map: dict[str, Any] = {}
    if "files" in payload and payload["files"] is not None:
        if isinstance(payload["files"], dict):
            hashes_map.update(payload["files"])
        else:
            drift_details.append("lockfile_invalid_files")
    if "hashes" in payload and payload["hashes"] is not None:
        if isinstance(payload["hashes"], dict):
            hashes_map.update(payload["hashes"])
        else:
            drift_details.append("lockfile_invalid_hashes")

    expected_digests: list[dict[str, str]] = []
    actual_digests: list[dict[str, str]] = []
    for rel_path, spec in sorted(hashes_map.items()):
        expected_hash = (
            str(spec.get("sha256") or "").strip().lower()
            if isinstance(spec, dict)
            else str(spec or "").strip().lower()
        )
        file_path = root / rel_path
        if not file_path.is_file():
            missing_files.append(str(rel_path))
            continue
        if not expected_hash:
            drift_details.append(f"sha256_missing:{rel_path}")
            continue
        actual_hash = _sha256_file(file_path).lower()
        expected_digests.append({"path": str(rel_path), "sha256": expected_hash})
        actual_digests.append({"path": str(rel_path), "sha256": actual_hash})
        if actual_hash != expected_hash:
            drift_details.append(
                f"sha256_mismatch:{rel_path}:expected={expected_hash[:12]},actual={actual_hash[:12]}"
            )

    s0_res = verify_packaging_parity_s0(
        "lockfile",
        exp_version,
        actual_version,
        expected_digests,
        actual_digests,
        repo_root=root,
    )
    if not s0_res.get("ok", False) and not (missing_files or drift_details):
        drift_details.extend(str(d) for d in s0_res.get("drift_details", []))

    lock_commit = str(payload.get("commit") or payload.get("git_sha") or "").strip()
    if lock_commit:
        head_sha = _read_git_head(root)
        if not head_sha:
            drift_details.append(f"git_head_unavailable:lock={lock_commit}")
        elif head_sha.lower() != lock_commit.lower():
            drift_details.append(f"commit_mismatch:head={head_sha},lock={lock_commit}")

    missing_files = sorted(set(missing_files))
    drift_details = sorted(set(drift_details))
    ok = not (missing_files or drift_details)
    summary = (
        f"lockfile ok ({len(hashes_map)} files, version={actual_version})"
        if ok
        else f"lockfile drift ({len(missing_files)} missing, {len(drift_details)} issues)"
    )
    return SurfaceAuditResult(
        surface="lockfile",
        ok=ok,
        checked=True,
        missing_files=missing_files,
        extra_files=[],
        drift_details=drift_details,
        expected_version=exp_version,
        actual_version=actual_version,
        summary=summary,
    )


def audit_packaging_parity(
    repo_root: Path,
    *,
    wheel_path: Path | None = None,
    plugin_dir: Path | None = None,
    native_manifest: Path | None = None,
    lockfile_path: Path | None = None,
) -> PackagingParityReport:
    """Run zero-drift packaging parity audit across all 4 packaging surfaces."""
    root = Path(repo_root).resolve()
    expected_version = read_expected_version(root)

    wheel_res = audit_wheel_surface(root, wheel_path, expected_version=expected_version)
    plugin_res = audit_plugin_mirror_surface(root, plugin_dir, expected_version=expected_version)
    native_res = audit_native_manifest_surface(
        root, native_manifest, expected_version=expected_version
    )
    lock_res = audit_lockfile_surface(root, lockfile_path, expected_version=expected_version)

    surfaces = {
        "wheel": wheel_res,
        "plugin_mirror": plugin_res,
        "native_manifest": native_res,
        "lockfile": lock_res,
    }

    missing_files = {name: list(s.missing_files) for name, s in surfaces.items() if s.missing_files}
    extra_files = {name: list(s.extra_files) for name, s in surfaces.items() if s.extra_files}
    drift_details = {name: list(s.drift_details) for name, s in surfaces.items() if s.drift_details}
    overall_ok = all(s.ok for s in surfaces.values())

    return PackagingParityReport(
        ok=overall_ok,
        repo_root=str(root),
        expected_version=expected_version,
        surfaces=surfaces,
        missing_files=missing_files,
        extra_files=extra_files,
        drift_details=drift_details,
    )


def format_parity_report(report: PackagingParityReport) -> str:
    """Format a ``PackagingParityReport`` for human-readable CLI output."""
    status = "PASS" if report.ok else "FAIL"
    lines = [
        f"packaging-parity: {status} (expected_version={report.expected_version})",
        f"repo_root: {report.repo_root}",
    ]
    for name in ("wheel", "plugin_mirror", "native_manifest", "lockfile"):
        surface = report.surfaces.get(name)
        if surface is None:
            continue
        state = "SKIP" if not surface.checked else ("OK" if surface.ok else "DRIFT")
        lines.append(f"  [{state}] {name}: {surface.summary}")
        for item in surface.missing_files:
            lines.append(f"    - missing: {item}")
        for item in surface.extra_files:
            lines.append(f"    - extra: {item}")
        for item in surface.drift_details:
            lines.append(f"    - drift: {item}")
    return "\n".join(lines)


__all__ = [
    "PackagingParityReport",
    "SurfaceAuditResult",
    "audit_lockfile_surface",
    "audit_native_manifest_surface",
    "audit_packaging_parity",
    "audit_plugin_mirror_surface",
    "audit_wheel_assets_parity",
    "audit_wheel_clean_room_imports",
    "audit_wheel_surface",
    "compute_manifest_sha256_s0",
    "format_parity_report",
    "list_tracked_assets",
    "read_expected_version",
    "resolve_release_verify_s0_binary",
    "verify_packaging_parity_s0",
]

DEFAULT_ASSET_PREFIXES: tuple[str, ...] = (
    "skills/",
    "pcp/",
    "rules/",
    "smartscripts/packs/",
)

WHEEL_ASSET_ROOTS: tuple[str, ...] = (
    "fractalpus/_plugin_root/",
    "share/fractalpus/",
)


def list_tracked_assets(
    repo_root: Path,
    prefixes: tuple[str, ...] = DEFAULT_ASSET_PREFIXES,
) -> list[str]:
    """Return sorted git-tracked POSIX paths matching any prefix in ``prefixes``."""
    norm_prefixes = tuple(p.replace("\\", "/").lstrip("./") for p in prefixes)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--", *norm_prefixes],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return sorted(
        {
            line.strip().replace("\\", "/")
            for line in proc.stdout.splitlines()
            if line.strip()
        }
    )


def extract_wheel_asset_paths(
    wheel_path: Path,
    asset_roots: tuple[str, ...] = WHEEL_ASSET_ROOTS,
) -> set[str]:
    """Extract normalized relative asset paths from a built wheel zip."""
    found: set[str] = set()
    with zipfile.ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            norm = info.filename.replace("\\", "/")
            for root in asset_roots:
                if norm.startswith(root):
                    found.add(norm[len(root) :])
                elif "/data/" in norm and f"/{root}" in norm:
                    idx = norm.index(f"/{root}") + len(root) + 1
                    found.add(norm[idx:])
    return found


def audit_wheel_assets_parity(
    wheel_path: Path,
    repo_root: Path | None = None,
    prefixes: tuple[str, ...] = DEFAULT_ASSET_PREFIXES,
) -> dict[str, Any]:
    """Audit a built wheel zip against git-tracked plugin assets.

    Returns a dict with ``ok: bool``, ``missing: list[str]``,
    ``expected_count: int``, ``present_count: int``, ``wheel_path: str``.
    """
    resolved_root = (
        repo_root.resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    resolved_wheel = wheel_path.resolve()
    expected = list_tracked_assets(resolved_root, prefixes=prefixes)
    present = extract_wheel_asset_paths(resolved_wheel)
    missing = [rel for rel in expected if rel not in present]
    return {
        "ok": not missing,
        "wheel_path": str(resolved_wheel),
        "expected_count": len(expected),
        "present_count": len(expected) - len(missing),
        "missing": missing,
        "prefixes": list(prefixes),
    }


def _main_wheel_assets(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.release_train.packaging_parity_auditor",
        description="Verify a built wheel includes all tracked Fractalpus plugin assets.",
    )
    parser.add_argument("--wheel", required=True, type=Path, help="Path to built .whl archive.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Optional repo root.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    result = audit_wheel_assets_parity(args.wheel, repo_root=args.repo_root)
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(
            f"OK: {result['present_count']}/{result['expected_count']} tracked assets present in {result['wheel_path']}"
        )
    else:
        print(
            f"FAIL: {len(result['missing'])}/{result['expected_count']} tracked assets missing from {result['wheel_path']}",
            file=sys.stderr,
        )
        for rel in result["missing"]:
            print(f"  MISSING: {rel}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main_wheel_assets())
